---
title: 08. 에이전트 클라이언트
description: 에이전트 개발자가 OpenAI Python SDK와 Entra 토큰으로 같은 base URL의 Foundry 모델과 AKS 파인튜닝 모델을 호출하는 절차
---

## 적용 범위

* 대상: 플랫폼 API를 사용해 에이전트와 애플리케이션을 만드는 개발자
* 범위: [samples/client](../../samples/client) 샘플 3개
  * [chat.py](../../samples/client/chat.py): 일반 응답
  * [stream.py](../../samples/client/stream.py): SSE 스트리밍 응답
  * [tool_call.py](../../samples/client/tool_call.py): 도구 호출. 카탈로그에서 tools가 검증된 모델만 대상
  * 공통 설정과 오류 처리: [platform_client.py](../../samples/client/platform_client.py)
* 현재 상태: 로컬 테스트 backend와 검증 프로필의 실제 APIM 호출을 확인했다([Azure live 검증 결과](#azure-live-검증-결과)). 추가 live 검증은 승인 후 수행한다.
* 선행 조건
  * 플랫폼 관리자가 [07. 개발자 포털과 모델 공개](07-developer-portal.md)의 모델 공개, Product 공개, 포털 게시를 완료
  * 호출자에게 `ai-models` Product 구독 승인과 모델별 app role 할당 완료

## 호출 구조

| 항목 | 값 |
|------|------|
| base URL | `<apimGatewayUrl>/ai/v1`. 모든 모델이 같은 URL을 쓴다. |
| 모델 선택 | 요청 본문 `model`에 별칭 지정: `foundry-chat`, `qwen-finetuned` |
| 인증 | `Authorization: Bearer <Entra access token>`. SDK가 요청마다 credential에서 받는다. |
| 구독 | `Ocp-Apim-Subscription-Key: <구독 키>` |
| 모델 목록 | `GET /v1/models`. 호출자의 app role로 호출 가능한 공개 모델만 반환 |
| 응답 형식 | OpenAI Chat Completions 호환. 모든 응답에 `x-correlation-id` 헤더 |

* 개발자는 backend 위치(Foundry, AKS)를 알 필요가 없다. 모델 교체는 `model` 값만 바꾼다.
* 모델별 기능은 `GET /v1/models`의 `capabilities`로 확인한다. 현재 두 모델 모두 `chat`, `streaming`이 `true`이고 `tools`는 `false`다.

## 준비

### 패키지 설치

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r samples/client/requirements.txt
```

* 고정 버전: `openai==3.63.0`, `azure-identity==1.27.1`
* 저장소 개발 환경(`requirements-dev.txt`)에는 이미 포함되어 있다.

### 환경 변수

| 변수 | 값 | 출처 |
|------|------|------|
| `AI_PLATFORM_BASE_URL` | `https://<gateway host>/ai/v1` | 포털 "API 시작하기" 페이지 또는 플랫폼 관리자 |
| `AI_PLATFORM_SCOPE` | `api://<API 앱 client ID>/.default` | 플랫폼 관리자 |
| `AI_PLATFORM_SUBSCRIPTION_KEY` | 승인된 `ai-models` 구독 키 | 포털 Profile |

```bash
export AI_PLATFORM_BASE_URL="https://<gateway host>/ai/v1"
export AI_PLATFORM_SCOPE="api://<API 앱 client ID>/.default"
read -rs AI_PLATFORM_SUBSCRIPTION_KEY && export AI_PLATFORM_SUBSCRIPTION_KEY
```

* scope는 `/.default` 형식을 사용한다.
  * azure-identity의 `AzureCliCredential`은 scope를 `az account get-access-token --resource`의 resource로 바꾸고 `/.default`만 제거한다.
  * 관리 ID와 workload identity의 앱 토큰도 `/.default`가 필요하다.
* `AI_PLATFORM_BASE_URL`은 `https`만 허용한다. 토큰과 구독 키를 함께 보내기 때문이다. `http`는 `localhost`, `127.0.0.1`, `::1` 테스트에서만 허용한다.
* 구독 키는 `read -s`로 입력해 셸 기록에 남기지 않는다. 키와 토큰을 코드, 로그, 저장소에 넣지 않는다. 샘플은 두 값을 출력하지 않는다.

### 자격 증명

샘플은 `DefaultAzureCredential`을 사용한다. 실행 위치에 따라 아래 credential이 토큰을 발급한다.

| 실행 위치 | credential | 필요 설정 |
|------|------|------|
| 개발자 PC | `AzureCliCredential`(`az login`) | API 앱에 Azure CLI 사전 승인(07), 사용자에게 모델 app role 할당 |
| AKS 파드 | `WorkloadIdentityCredential` | 사용자 할당 관리 ID, federated credential, 관리 ID 서비스 주체에 app role 할당 |
| App Service, Container Apps, VM | `ManagedIdentityCredential` | 관리 ID 서비스 주체에 app role 할당. 사용자 할당 ID는 `AZURE_CLIENT_ID` 설정 |

* app role 할당 방법은 [07의 Entra 앱 구성](07-developer-portal.md#관리자-entra-앱-구성)을 따른다.
* 배포 환경에서는 credential 탐색 범위를 줄인다([공식 문서](https://learn.microsoft.com/azure/developer/python/sdk/authentication/credential-chains)).
  * `AZURE_TOKEN_CREDENTIALS=prod`: 환경 변수, workload identity, 관리 ID credential만 사용
  * `AZURE_TOKEN_CREDENTIALS=ManagedIdentityCredential`처럼 credential 하나를 지정할 수도 있다.
  * 공식 문서는 운영 코드에서 `DefaultAzureCredential` 대신 `ManagedIdentityCredential` 같은 특정 credential 사용을 권장한다.
    샘플의 `main(credential=...)`에 지정 credential을 넘겨 적용한다.
* 토큰은 `get_bearer_token_provider`가 만료 전까지 재사용하고 만료가 가까우면 갱신한다. SDK는 요청마다 이 함수를 호출한다.

## 샘플 실행

저장소 루트에서 실행한다.

### 모델 목록

```bash
.venv/bin/python - <<'EOF'
from samples.client.platform_client import create_client, read_settings
for model in create_client(read_settings()).models.list():
    print(model.id, model.capabilities)
EOF
```

* 기대 결과: 호출자의 app role이 허용하는 공개 모델만 출력된다. 목록이 비어 있으면 app role 할당 또는 모델 공개 상태를 확인한다.

### 일반 응답

```bash
.venv/bin/python -m samples.client.chat --model foundry-chat --prompt "KubeRay를 한 문장으로 설명해줘."
.venv/bin/python -m samples.client.chat --model qwen-finetuned --prompt "KubeRay를 한 문장으로 설명해줘."
```

* 두 명령은 같은 base URL, 같은 토큰, 같은 구독 키를 쓰고 `model` 값만 다르다.

### 스트리밍

```bash
.venv/bin/python -m samples.client.stream --model qwen-finetuned --prompt "KubeRay와 Kueue의 역할을 비교해줘."
```

* chunk가 도착할 때마다 바로 출력한다. gateway는 응답을 버퍼링하지 않는다.
* backend가 스트림 도중 실패하면 그때까지 받은 내용은 남고 오류를 출력한 뒤 종료 코드 1로 끝난다.
  gateway는 다른 모델로 재시도하거나 이어 붙이지 않는다.
* 4분 이상 이벤트가 없는 스트림은 네트워크 유휴 시간 제한으로 끊길 수 있다([06의 스트리밍](06-model-api.md#스트리밍과-요청-제한)).

### 도구 호출

```bash
.venv/bin/python -m samples.client.tool_call --model foundry-chat
```

* 실행 순서
  1. `GET /v1/models`에서 해당 별칭의 `capabilities.tools`가 `true`인지 확인한다. 아니면 모델을 호출하지 않고 종료 코드 3으로 끝난다.
  2. `get_utc_time` 도구 정의를 보내고, 모델이 요청한 도구를 로컬에서 실행해 결과를 돌려준다.
  3. 최종 답변을 출력한다. 도구 왕복은 최대 3회다.
* 샘플에 정의되지 않은 도구 이름을 모델이 요청하면 실행하지 않고 종료 코드 1로 끝난다.
* 현재 카탈로그는 두 모델 모두 `tools: false`이므로 종료 코드 3이 정상 결과다.
  모델별 tool calling을 검증하고 카탈로그를 바꾼 뒤 사용한다.
* `tools: false` 모델에 도구 정의를 보내면 gateway가 400 `unsupported_capability`를 반환한다.

## 종료 코드와 오류 출력

| 코드 | 의미 | 출력 예시 |
|------|------|------|
| 0 | 성공 | 모델 응답 |
| 1 | gateway 오류, 토큰 발급 실패, 스트림 중단, 허용되지 않은 도구 요청 | `error: HTTP 403 code=model_forbidden correlation_id=<값>` |
| 2 | 환경 변수 누락 또는 `https`가 아닌 base URL | `error: set AI_PLATFORM_SCOPE` |
| 3 | 모델이 이 샘플의 조건을 충족하지 않음(도구 호출) | `error: foundry-chat is not listed with capabilities.tools=true for this caller` |

* gateway 오류는 `error: HTTP <상태> code=<오류 코드> correlation_id=<x-correlation-id>` 형식이다.
  * 오류 코드 의미는 [06의 오류 응답](06-model-api.md#오류-응답)을 따른다.
  * 구독 키 오류, 토큰 검증 실패, 요청 제한(429)은 APIM 기본 본문이라 `code=unknown`으로 표시된다.
* 토큰 발급 실패: `error: could not get an access token for AI_PLATFORM_SCOPE (<예외 이름>)`. `az login` 상태, scope 값, Azure CLI 사전 승인을 확인한다.
* gateway 연결 실패: `error: could not reach the gateway at AI_PLATFORM_BASE_URL`
* 문의할 때는 `correlation_id`만 전달한다. 요청 본문, 토큰, 구독 키는 전달하지 않는다.

### 자주 발생하는 오류

| 출력 | 원인 | 조치 |
|------|------|------|
| `HTTP 401 code=unknown` | 구독 키 누락·오류, 토큰 audience·tenant 불일치 | 구독 키와 `AI_PLATFORM_SCOPE` 확인 |
| `HTTP 403 code=insufficient_scope` | 사용자 토큰에 `Models.Invoke` scope 없음 | API 앱의 Azure CLI 사전 승인 또는 admin consent 확인 |
| `HTTP 403 code=model_forbidden` | 해당 모델 app role 없음 | app role 할당 신청 |
| `HTTP 404 code=model_not_found` | 공개되지 않았거나 잘못된 별칭 | 모델 목록에서 별칭 확인 |
| `HTTP 400 code=unsupported_capability` | 지원하지 않는 streaming 또는 tool 사용 | `capabilities` 확인 |
| `HTTP 429 code=unknown` | 분당 요청 수 초과 | `Retry-After` 이후 재시도 |
| `HTTP 502 code=backend_unavailable`, `HTTP 504 code=backend_timeout` | backend 연결 실패 또는 240초 내 응답 헤더 없음 | `correlation_id`로 운영 담당자에게 문의 |

## 재시도와 시간 제한

* gateway(APIM)는 재시도하지 않는다. 재시도는 클라이언트가 결정한다.
* OpenAI Python SDK 기본값(3.63.0 설치본 기준)
  * `max_retries=2`: 연결 오류, 408, 409, 429, 5xx 응답에 재시도한다. `Retry-After` 헤더를 따른다.
  * `timeout=600`초, 연결 시간 제한 5초
* 504 `backend_timeout`은 이미 240초를 기다린 결과다. 기본값이면 한 요청이 최대 3회 실행된다.
  에이전트 응답 시간 목표에 맞춰 `max_retries`와 `timeout`을 지정한다.

```python
client = create_client(read_settings()).with_options(max_retries=0, timeout=300)
```

* 스트리밍 응답은 응답 헤더를 받은 뒤의 중단을 재시도하지 않는다. 받은 내용의 처리 방법은 애플리케이션이 정한다.

## 에이전트 프레임워크 연동

* OpenAI 호환 클라이언트를 받는 프레임워크는 `create_client()`가 만든 `openai.OpenAI` 객체나 같은 설정(base URL, 토큰 provider, 구독 키 헤더)을 사용한다.
* 고정 API 키 대신 토큰 provider 함수를 넘겨 요청마다 토큰을 받게 한다. 정적 토큰 문자열은 만료 후 401이 된다.
* 모델별 기능 차이는 `GET /v1/models`의 `capabilities`로 판단한다. 별칭 이름으로 기능을 추정하지 않는다.

## 검증 기록

### 로컬 검증

* `pytest tests/test_client_samples.py`: 14건 통과. 로컬 테스트 backend([stream_backend.py](../../tests/fixtures/stream_backend.py))가 gateway 역할을 한다.
  * 같은 base URL에서 두 별칭 호출, 요청마다 토큰과 구독 키 전송
  * 0.5초 간격 chunk가 0.8초 이상 간격을 두고 출력됨(버퍼링 없음)
  * 스트림 중간 실패 시 종료 코드 1과 `backend_interrupted`
  * 환경 변수 누락 3건과 loopback이 아닌 `http` 1건에서 토큰 요청 없이 종료 코드 2
  * 토큰 발급 실패 시 gateway 호출 없이 종료 코드 1
  * 404 `model_not_found`의 코드와 `correlation_id` 출력
  * tools 미검증·미표시 모델 3건에서 모델 호출 없이 종료 코드 3, 정의된 도구 실행 후 최종 답변, 정의되지 않은 도구 거부
  * 모든 경우 출력에 토큰과 구독 키 없음
* 회귀 검출 확인: 다음 항목을 각각 일시 변경했을 때 테스트가 실패하는 것을 확인했다(10건 중 10건 검출).
  * 구독 키 헤더 제거, 고정 API 키 사용, `https` 검사 제거, correlation ID 미출력, 오류에 구독 키 노출
  * 토큰 오류 미처리, chunk 즉시 출력 제거, tools 확인 생략, 목록 존재만으로 tools 허용, 정의되지 않은 도구 실행

### Azure live 검증 결과

* [09. Azure live 검증 기록](09-validation.md#azure-live-검증-기록): 관리형 확장 전환 전 SDK로 `qwen-finetuned`와 `foundry-chat`에 같은 ViGGO 문장을 보내 답변을 비교했고 스트리밍 응답도 확인했다.
* 게이트웨이를 경유한 단일 replica 부하 측정은 동시 2로 10건, 동시 12로 96건 모두 성공했다. 해당 조건에서의 기준값이며 SLO가 아니다.

### SDK에서 추가 확인할 항목

* 별칭별 `chat.py`, `stream.py` 응답의 `x-correlation-id`
* `az login` 사용자 토큰(Azure CLI 사전 승인, `/.default`)에 `scp`=`Models.Invoke`와 app role이 포함되는지
* AKS 파드 workload identity와 관리 ID 토큰의 `roles` 클레임
* app role이 없는 모델 호출의 403 `model_forbidden` 출력
* 두 별칭 각각의 SDK 스트림 chunk 도착 간격. [09. 학습-서빙 종단](09-validation.md#학습-서빙-종단)의 실제 AKS 스트림 검사는 두 별칭의 SDK 검사를 대체하지 않는다.

## 다음 단계

* 오류 코드와 정책 동작: [06. 공통 모델 API](06-model-api.md)
* 접근 신청과 포털 사용: [07. 개발자 포털과 모델 공개](07-developer-portal.md)
* 지연 측정과 운영 검증: [09. 검증](09-validation.md)
* 지표, 로그, 알림, 정리: [10. 운영과 정리](10-operations-and-cleanup.md)
