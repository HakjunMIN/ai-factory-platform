---
title: 06. 공통 모델 API
description: APIM 한 곳에서 Entra 토큰, 구독 키, 모델별 app role로 Foundry 모델과 AKS 서빙 모델을 같은 /v1 API로 제공하는 구성과 운영 절차
---

## 적용 범위

* 대상: Entra API 앱과 APIM 정책을 관리하는 플랫폼 관리자, 모델 카탈로그를 바꾸는 모델 개발자, live 검증 담당자
* 범위
  * 인프라: [apim.bicep](../../infra/modules/apim.bicep)의 모델 API, Product, backend 2개, 요청 제한 named value, 진단 설정, Foundry 추론 역할
  * API 계약: [openapi.yaml](../../platform/apim/openapi.yaml)(`GET /v1/models`, `POST /v1/chat/completions`)
  * 정책: [policy.xml.tmpl](../../platform/apim/policy.xml.tmpl), [apim.py](../../scripts/lib/apim.py), [model_api.py](../../scripts/model_api.py)
  * 설정: [models.json](../../config/models.json)(모델 카탈로그), [api-auth.json](../../config/api-auth.json)(Entra tenant와 audience)
  * live 검증: [conftest.py](../../tests/live/conftest.py), [test_gateway.py](../../tests/live/test_gateway.py), [stream_backend.py](../../tests/fixtures/stream_backend.py)
* 현재 상태: 정적 검증과 검증 프로필의 APIM 배포·정책 적용을 완료했다. 관리형 확장 전환 후 게이트웨이 검사 11건 중 8건을 통과했고 3건은 실행하지 않았다([Azure live 검증 결과](#azure-live-검증-결과)). 추가 배포와 live 검증은 승인 후 수행한다.
* 선행 조건
  * [02. 배포](02-platform-bootstrap.md#배포) 완료, `outputs/deployment.json`
  * AKS 모델: [05. 사설 HTTPS 모델 서빙](05-serving.md)의 Gateway와 RayService가 응답
  * Foundry 모델: `deployFoundryModel=true` 배포, outputs의 `foundryDeploymentName`
  * Entra API 앱 등록 권한([01. 권한과 Entra 준비](01-prerequisites.md#권한과-entra-준비)의 API 앱 등록자)

## 구성

| 구성 요소 | 생성 주체 | 내용 |
|------|------|------|
| API `model-api` | Bicep | 경로 `ai`, HTTPS만 허용, 구독 키 필수. 정책이 없으면 어떤 모델 요청도 backend에 도달하지 않는다. |
| Product `ai-models` | Bicep | 구독 필수, 승인 필수, `notPublished`. 공개 절차는 [07. 개발자 포털과 모델 공개](07-developer-portal.md#product-공개와-포털-게시-순서)를 따른다. |
| backend `foundry` | Bicep | `https://<Foundry 하위 도메인>.openai.azure.com/openai/v1`, 인증서 체인·이름 검증 |
| backend `aks` | Bicep | `https://<privateServingHostname>/v1`, 인증서 체인·이름 검증, 선택적 사설 CA 지정 |
| named value `model-api-calls-per-minute` | Bicep | 호출자·모델별 분당 요청 수. 기본 60 |
| Foundry 추론 역할 | Bicep | APIM 관리 ID에 Foundry 계정 범위로 부여. OpenAI 형식은 Cognitive Services OpenAI User, 그 외 형식은 Cognitive Services User |
| API 진단 | Bicep | Application Insights 로깅, 헤더·본문 0바이트, LLM 메시지 로그 비활성 |
| API 정책 | [model_api.py](../../scripts/model_api.py) | 카탈로그의 게시 모델만 목록과 라우팅에 반영 |

* 공개 base URL: `<apimGatewayUrl>/ai/v1`. 개발자는 같은 URL에서 `model` 값만 바꾼다.
* 정책은 Bicep가 아니라 스크립트가 소유한다. Bicep 배포 후에는 항상 다시 적용한다. 포털에서 수정한 정책은 다음 적용 때 덮어쓴다.
* APIM의 unified model API(preview)는 사용하지 않고 일반 API, backend, policy로 구성한다.

## 권한

| 작업 | 주체 | 필요 권한 |
|------|------|------|
| Entra API 앱 등록, app role·scope 정의 | API 앱 등록자 | Entra 앱 등록 권한 |
| app role 할당, admin consent | Entra 관리자 | Cloud Application Administrator 또는 Application Administrator(사용자 지정 API 기준) |
| 정책 적용(`model_api.py`) | 플랫폼 관리자 | APIM의 API Management Service Contributor |
| live 검증 API·backend·구독 생성과 삭제 | live 검증 담당자 | APIM의 API Management Service Contributor |
| Foundry 호출 | APIM 시스템 할당 관리 ID | Foundry 추론 역할(Bicep 할당) |

* 호출자에게 Foundry 키나 Foundry 역할을 주지 않는다. Foundry는 APIM 관리 ID 토큰만 받는다.
* 호출자의 `Authorization`과 `Ocp-Apim-Subscription-Key`는 backend로 전달하지 않는다.

## 요청 처리 흐름

1. CORS: 이 배포의 개발자 포털 origin만 허용한다. 다른 origin의 preflight에는 CORS 헤더를 주지 않는다.
2. 구독 키: API가 구독을 요구한다. 키가 없으면 정책 실행 전에 401이다.
3. 토큰 검증: `validate-azure-ad-token`이 tenant, audience, 서명, 만료를 확인한다. 실패하면 401이다.
4. 호출자 식별: `tid`와 `oid`가 없으면 401이다. delegated 토큰(`scp` 포함)은 `Models.Invoke` scope가 없으면 403이다.
5. 모델 목록: `GET /v1/models`는 backend를 호출하지 않는다. 호출자의 app role이 허용하는 게시 모델만 반환한다.
6. 라우팅: 요청 본문의 `model` 별칭을 게시 모델과 비교한다. 별칭이 없으면 400, 게시되지 않은 별칭이면 404다. 기본 backend는 없다.
7. 권한·기능 확인: 모델의 app role이 없으면 403이다. 지원하지 않는 `stream: true`나 tool 사용은 400이다.
8. 요청 제한: `<모델 별칭>:<tid>:<oid>` 기준으로 분당 요청 수를 센다. 초과하면 429와 `Retry-After`다.
9. 변환: 본문의 `model`을 backend 모델 이름으로 바꾸고 경로를 `/chat/completions`로 바꾼다. 호출자 인증 헤더를 지운다.
10. backend 선택: Foundry는 APIM 관리 ID 토큰(`https://cognitiveservices.azure.com`)을 붙인다. AKS는 사설 HTTPS로 호출한다.
11. 응답: 버퍼링 없이 그대로 전달하고 모든 응답에 `x-correlation-id`를 붙인다. 오류 응답을 다른 모델로 재시도하지 않는다.

## 관리자: Entra API 앱 준비

### app role과 scope

* API용 앱 등록을 하나 만든다. 클라이언트 앱과 분리한다.
* app role을 모델 접근 단위로 정의한다. 카탈로그의 `requiredRole` 값과 같아야 한다.

| app role | 용도 | 카탈로그 예 |
|------|------|------|
| `Models.Foundry.Invoke` | Foundry 모델 호출 | `foundry-chat` |
| `Models.Aks.Invoke` | AKS 파인튜닝 모델 호출 | `qwen-finetuned` |

* 사용자 로그인 기반 클라이언트(delegated)를 허용하려면 scope `Models.Invoke`를 노출한다.
  delegated 토큰은 scope와 app role을 모두 가져야 한다. app role은 사용자 또는 그룹에 할당한다.
* 서비스 간 호출(client credentials)은 app role을 애플리케이션 권한으로 부여하고 admin consent를 받는다. 이 토큰에는 `scp`가 없다.
* app role의 허용 유형(`User`, `Application`), 포털 로그인, 클라이언트 앱 등록은 [07. 개발자 포털과 모델 공개](07-developer-portal.md#관리자-entra-앱-구성)에서 다룬다.

### 토큰 버전과 audience

* Entra는 API 앱의 `requestedAccessTokenVersion`에 따라 토큰 버전을 정한다. 값이 없으면 v1이다([공식 문서](https://learn.microsoft.com/entra/identity-platform/reference-microsoft-graph-app-manifest)).
* 토큰의 `aud`는 버전에 따라 다르다([공식 문서](https://learn.microsoft.com/entra/identity-platform/access-token-claims-reference)).
  * v2: 항상 API 앱의 client ID
  * v1: 요청 방식에 따라 client ID 또는 Application ID URI
* 정책은 audience 하나만 허용한다. `requestedAccessTokenVersion=2`로 설정하고 audience에 client ID를 쓰는 구성을 권장한다.
  v1을 유지하면 audience에 Application ID URI(`api://...`)를 쓰고 클라이언트가 `<Application ID URI>/.default`로 토큰을 요청해야 한다.

### api-auth.json 설정

[api-auth.json](../../config/api-auth.json)에 tenant ID와 audience를 넣는다. 두 키 외의 값은 거부한다.

```json
{
  "tenantId": "<Entra tenant ID>",
  "audience": "<API 앱 client ID 또는 api:// Application ID URI>"
}
```

* 저장소의 기본값은 자리표시자다. 그대로 실행하면 Azure 호출 전에 다음 오류로 중단한다.

```text
error: tenantId must be the Entra tenant GUID
```

* CORS origin은 이 파일에 두지 않는다. 배포 outputs의 `apimPortalUrl`에서 `https://<host>`만 추출해 사용한다. 경로가 있는 포털 URL은 거부한다.
* tenant ID와 client ID는 비밀 값은 아니지만 tenant별 값이므로 공용 저장소에는 자리표시자로 유지한다.

## 관리자: 정책 적용

### 적용 시점

* Bicep 배포 직후: API는 정책 없이 생성되므로 적용 전에는 모델 요청이 backend에 도달하지 않는다.
* 카탈로그 변경 후: 별칭, 게시 여부, 권한, 기능, backend 모델 이름을 바꿨을 때
* `api-auth.json` 변경 후

### 실행

```bash
# 렌더링 결과만 확인한다. Azure를 호출하지 않는다.
.venv/bin/python -m scripts.model_api --context outputs/deployment.json --dry-run

# 정책 전체를 교체한다.
.venv/bin/python -m scripts.model_api --context outputs/deployment.json
```

* 성공 시 `applied model API policy to <APIM 이름>: <게시 별칭 목록>`을 출력한다. 게시 모델이 없으면 `no published models`다.
* 종료 코드: 0 적용(또는 `--dry-run` 출력), 1 Azure 호출 실패, 2 설정 오류
* 적용 전 검사(설정 오류, 종료 코드 2)
  * 카탈로그: 별칭 중복, 형식이 맞지 않는 별칭·role·backend 모델 이름, `chat`이 아닌 모델, Foundry 모델의 `artifactRevision`
  * 게시 모델의 backend: AKS 모델은 `gpuEnabled=true` 배포여야 한다. Foundry 모델은 `backendModel`이 outputs의 `foundryDeploymentName`과 같아야 한다.

```text
error: foundry-chat: backendModel must equal the foundryDeploymentName output (gpt-4o-mini-prod)
error: AKS GPU execution is disabled
```

* 저장소 카탈로그는 두 모델 모두 `published: false`다. 이 상태로 적용하면 라우팅 항목이 없어 모든 호출이 404 `model_not_found`이고 모델 목록은 비어 있다.
* `published: true` 변경은 backend 준비 상태를 확인하는 `python -m scripts.publish_model`로 수행한다([07의 모델 공개](07-developer-portal.md#모델-개발자-모델-공개)).

## 오류 응답

* 정책이 만드는 오류 본문: `{"error": {"code": "...", "message": "...", "correlation_id": "..."}}`
* `correlation_id`는 응답 헤더 `x-correlation-id`와 같다. 문의 시 이 값을 전달하고 요청 본문은 전달하지 않는다.

| 상태 | `code` | 원인 |
|------|------|------|
| 401 | (APIM 기본 본문) | 구독 키 없음 또는 잘못된 키 |
| 401 | (APIM 기본 본문, 정책의 오류 메시지) | 토큰 없음, 만료, 다른 audience·tenant |
| 401 | `invalid_token` | 토큰에 `tid` 또는 `oid` 없음 |
| 403 | `insufficient_scope` | delegated 토큰에 `Models.Invoke` scope 없음 |
| 403 | `model_forbidden` | 모델의 app role 없음 |
| 400 | `invalid_request` | JSON 본문 또는 `model` 별칭 없음 |
| 404 | `model_not_found` | 게시되지 않은 별칭 |
| 400 | `unsupported_capability` | 모델이 지원하지 않는 streaming 또는 tool 사용 |
| 429 | (APIM 기본 본문) | 분당 요청 수 초과. `Retry-After` 헤더 포함 |
| 500 | `routing_error` | 정책 오류로 backend가 정해지지 않음 |
| 502 | `backend_unavailable` | backend 연결 실패 |
| 504 | `backend_timeout` | backend가 240초 안에 응답 헤더를 보내지 않음 |

* 권한이 없는 호출자도 별칭이 게시되어 있으면 403, 게시되지 않았으면 404를 받는다. 게시 별칭은 모델 목록과 포털에서 이미 공개되는 정보다.
* backend가 반환한 4xx·5xx는 그대로 전달한다. APIM이 다른 backend나 모델로 재시도하지 않는다.

## 스트리밍과 요청 제한

* `forward-request`는 `buffer-response="false"`다. backend의 각 chunk를 즉시 호출자에게 전달한다([공식 문서](https://learn.microsoft.com/azure/api-management/forward-request-policy)).
* `timeout="240"`은 응답 헤더까지의 대기 시간이다. 240초를 넘는 값은 네트워크 유휴 연결 종료로 지켜지지 않을 수 있다.
* Azure Load Balancer의 유휴 시간 제한 4분이 적용된다. 4분 이상 이벤트가 없는 응답은 끊길 수 있다([공식 문서](https://learn.microsoft.com/azure/api-management/how-to-server-sent-events)).
* SSE를 버퍼링하는 정책(`validate-content`, 본문 로깅)을 이 API에 추가하지 않는다.
* 중간 오류: backend가 스트림 도중 실패하면 호출자는 backend가 보낸 이벤트까지 받고 연결이 끝난다. APIM은 재시도하거나 다른 모델로 이어 붙이지 않는다.
* 요청 제한은 호출자(`tid`·`oid`)와 모델별 분당 요청 수다. 모델 목록 조회는 별도 카운터를 쓴다.
  * v2 tier의 `rate-limit-by-key`는 token bucket 방식이다. 첫 429가 설정값보다 몇 건 늦게 나올 수 있다([공식 문서](https://learn.microsoft.com/azure/api-management/rate-limit-by-key-policy)).
  * 카운터는 APIM 인스턴스 전체에서 공유된다. 같은 별칭과 같은 호출자는 다른 API에서도 같은 카운터를 쓴다.
  * 값 변경: `modelApiCallsPerMinute` 매개변수(최소 1)로 재배포한다. named value만 바뀌므로 정책 재적용은 필요 없다.

## 사용량 측정과 로깅

* 토큰 기반 정책(`llm-token-limit`, `llm-emit-token-metric`)은 사용하지 않는다.
  * `stream: true` 요청에서 이 정책은 prompt와 completion 토큰을 항상 추정한다([공식 문서](https://learn.microsoft.com/azure/api-management/llm-token-limit-policy)).
  * Qwen 파인튜닝 모델의 토큰을 다른 tokenizer로 추정한 값을 실제 사용량처럼 제한·보고하지 않는다.
  * 토큰 사용량은 backend가 보고한 값(Foundry 지표, vLLM 지표)으로 측정한다. 조회 방법은 [10. 지표 조회](10-operations-and-cleanup.md#지표-조회)에 있다.
* 진단 설정은 요청·응답 헤더와 본문을 기록하지 않고 LLM 메시지 로그를 끈다. semantic cache는 구성하지 않는다.
* 기록되는 항목은 상태 코드, 지연 시간, 오류, W3C correlation이다. 오류는 항상 기록하고 샘플링은 100%다.

## 사설 CA 인증서 신뢰

* AKS backend는 인증서 체인과 이름을 항상 검증한다. 검증을 끄는 설정은 두지 않는다.
* 05의 서빙 인증서가 공용 CA 발급이면 추가 설정이 없다.
* 사설 CA 발급이면 Bicep 매개변수 `privateServingCaThumbprint`에 발급 CA 인증서의 thumbprint(SHA-1, SHA-256, SHA-512)를 넣는다.
  예제 매개변수 파일은 환경 변수 `PRIVATE_SERVING_CA_THUMBPRINT`를 읽는다.
  * APIM v2 tier는 CA 인증서를 서비스에 업로드하는 방식을 지원하지 않는다. backend의 `serverX509Names`에 호스트 이름과 발급자 thumbprint를 지정하는 방식만 사용한다([공식 문서](https://learn.microsoft.com/azure/api-management/backends)).
  * 이 속성은 backend API `2025-03-01-preview`에서 사용할 수 있다.
  * 자체 서명 인증서는 APIM 연동에 사용하지 않는다.

```bash
export PRIVATE_SERVING_CA_THUMBPRINT="$(openssl x509 -in private-ca.pem -noout -fingerprint -sha256 | cut -d= -f2 | tr -d :)"
```

## live 검증

### 격리 구성

* 운영 API를 바꾸지 않는다. 실행마다 별도 API `ai-live-<임의값>`, backend, 구독을 만들고 종료 후 삭제한다.
* 정책은 `model_api.py`와 같은 렌더러로 만들고 backend ID와 요청 제한(분당 5회)만 바꾼다.
* 모든 별칭이 테스트용 stream backend로 향한다. Foundry 관리 ID 토큰이 테스트 호스트로 전달되지 않는다.
* `qwen-finetuned` 외 별칭은 실행마다 이름이 다르다. 요청 제한 카운터가 운영 호출이나 이전 실행과 섞이지 않는다.

### 입력

| 환경 변수 | 내용 |
|------|------|
| `MODEL_API_TOKEN` | `Models.Aks.Invoke` role을 가진 유효한 토큰. delegated 토큰이면 `Models.Invoke` scope 포함 |
| `MODEL_API_RESTRICTED_TOKEN` | 같은 audience의 유효한 토큰. `Models.Aks.Invoke` role 없음 |
| `MODEL_API_EXPIRED_TOKEN` | 같은 audience로 발급되어 만료된 토큰 |
| `MODEL_API_STREAM_BACKEND_URL` | APIM과 테스트 호스트가 모두 접근 가능한 stream backend 주소(`http://<사설 IP>:8080/v1`) |

* 잘못된 audience 토큰은 테스트가 `az account get-access-token --resource https://management.azure.com/`으로 직접 받는다.
* 토큰은 환경 변수로만 전달하고 파일이나 셸 기록에 남기지 않는다. 테스트는 토큰과 구독 키를 출력하지 않는다.
* 서비스 주체 토큰은 운영자 `az` 로그인과 섞이지 않도록 임시 설정 디렉터리에서 받고, 받은 뒤 디렉터리를 삭제한다.
* 아래 예시를 실행할 셸에 다음 값을 설정한다. 테스트 앱에는 [07의 app role 할당](07-developer-portal.md)에 따라 `Models.Aks.Invoke` Application 권한과 관리자 동의를 준비한다.
  * `TENANT_ID`: API 앱이 속한 Entra 테넌트 ID. `TEST_CLIENT_ID`: 토큰을 요청할 테스트 클라이언트 앱의 client ID
  * `TEST_CLIENT_CERT`: 클라이언트 인증서와 개인 키가 함께 든 로컬 PEM 파일 경로. 저장소 밖에서 관리한다.
  * `API_AUDIENCE`: API 앱의 Application ID URI(예: `api://<API 앱 client ID>`). 명령에서 `/.default`를 붙인다. v2 토큰의 `aud`에 쓰는 client ID 단독 값과 구분한다.

```bash
cfg="$(mktemp -d)"
AZURE_CONFIG_DIR="$cfg" az login --service-principal --username "$TEST_CLIENT_ID" --certificate "$TEST_CLIENT_CERT" \
  --tenant "$TENANT_ID" --allow-no-subscriptions >/dev/null
export MODEL_API_TOKEN="$(AZURE_CONFIG_DIR="$cfg" az account get-access-token --scope "$API_AUDIENCE/.default" --query accessToken -o tsv)"
rm -rf "$cfg"
```

* `MODEL_API_RESTRICTED_TOKEN`은 `Models.Aks.Invoke` 없이 `Models.Foundry.Invoke`만 할당한 두 번째 클라이언트로 받는다. 위 명령에서 클라이언트 ID·인증서와 토큰을 저장할 변수명을 바꾼다. 할당 필수 설정에서도 토큰을 발급받을 수 있어야 한다.
* `MODEL_API_EXPIRED_TOKEN`은 같은 방법으로 받은 토큰을 만료 시각(`exp`)이 지난 뒤 사용한다.
  * `exp` 직후에는 아직 거부되지 않는다. 검증 배포에서 `exp` 203초 뒤 호출은 200, 368초 뒤 호출은 401이었다. `validate-azure-ad-token`의 시계 오차 허용(약 5분)으로 판단한다. `exp`에서 5분 이상 지난 뒤 실행한다.

### live 실행 절차

1. VNet에 연결된 관리 호스트에서 stream backend를 실행한다. APIM 서브넷과 테스트 호스트에서 이 호스트의 TCP 8080에 연결할 수 있도록 검증 시간 동안만 허용한다. 검증 프로필도 전체 실행에는 이 연결이 필요하다.

   ```bash
   .venv/bin/python -m tests.fixtures.stream_backend --port 8080 --interval 0.5
   ```

2. 운영자 계정으로 `az login` 후 live 테스트를 실행한다.

   ```bash
   .venv/bin/python -m pytest tests/live/test_gateway.py --run-live --context outputs/deployment.json -rs
   ```

3. 종료 후 stream backend를 멈추고 임시 NSG 허용 규칙을 삭제한다.

* `--run-live`가 없으면 live 테스트는 실행되지 않고 skip으로 표시된다. skip은 검증 성공이 아니다.
* `--run-live`가 있는데 `--context`, 읽을 수 있는 outputs, 필수 환경 변수 중 하나라도 없으면 테스트를 시작하지 않고 종료 코드 4로 중단한다.
* 정리 단계에서 삭제하지 못한 리소스가 있으면 테스트가 오류로 보고한다. `ai-live-` 접두사의 API, backend, 구독을 수동으로 삭제한다.

### 확인 항목

| 테스트 | 기대 결과 |
|------|------|
| `test_invalid_tokens_are_rejected_with_401` | 유효한 구독 키와 함께 토큰 없음, 만료, 다른 audience가 모두 401 |
| `test_valid_token_without_subscription_key_is_rejected` | 유효한 토큰만 있고 키가 없으면 401 |
| `test_model_list_and_invoke_follow_app_roles` | role이 없는 호출자의 목록에 `qwen-finetuned`가 없고 호출은 403 |
| `test_unknown_alias_is_404_with_correlation_id` | 404 `model_not_found`, 본문과 헤더의 correlation ID 일치 |
| `test_rate_limit_returns_429_with_retry_after` | 20회 안에 429와 `Retry-After` |
| `test_stream_is_incremental_and_never_falls_back` | 0.5초 간격 이벤트 3개 중 첫 이벤트와 마지막 이벤트 수신 간격 0.8초 이상, 중간 실패 시 모델 변경과 재요청 없음 |
| `test_backend_never_receives_caller_credentials` | backend가 `Authorization`과 구독 키를 받지 않음 |
| `test_cors_preflight_allows_only_the_portal` | 포털 origin만 `Access-Control-Allow-Origin`을 받음 |

## 검증 기록

### 로컬 검증

* `pytest tests -q`: 273건 통과, live 11건 skip(미실행)
  * 정책·OpenAPI·설정·CLI 37건, live 실행 guard와 stream backend 9건, 인프라 계약 16건(APIM 6건 추가), 배포 outputs 11건
* `az bicep build --file infra/main.bicep`: exit 0, 경고 없음
* Checkov 3.4.14: ARM 통과 99건, 실패 14건으로 [01. IaC 보안 검사](01-prerequisites.md#iac-보안-검사)의 판단 대상과 같다.
  Bicep 검사에서 `apim.bicep`이 파싱 제외로 바뀌었고 APIM 리소스는 ARM 검사로 확인했다.
* 렌더링: 게시 모델 2개 카탈로그로 `--dry-run` 시 별칭별 라우팅 2개와 포털 origin 1개를 출력하고 Azure를 호출하지 않음
* 회귀 검출 확인: 다음 항목을 각각 일시 변경했을 때 정책 테스트가 실패하는 것을 확인했다.
  * 모델 role 확인 제거, 목록의 role 필터 제거, delegated scope 확인 제거
  * 미게시 별칭의 404 제거, 기본 backend 추가, 미게시 모델 포함
  * `buffer-response="true"`로 변경
* 검증 중 발견해 수정한 사항
  * `--run-live` 옵션을 `tests/live/conftest.py`에만 등록하면 저장소 루트에서 `pytest tests --run-live` 실행 시 옵션을 인식하지 못했다.
    옵션 등록을 `tests/conftest.py`로 옮기고 루트 실행 테스트를 추가했다.

### Azure live 검증 결과

* [09. Azure live 검증 기록](09-validation.md#azure-live-검증-기록): Helm 구성에서는 CORS 2건, 관리형 확장 전환 후에는 게이트웨이 11건 중 8건이 통과했다. 두 실행의 건수는 합산하지 않는다.
* 포털 콘솔에서 두 모델 호출을 확인했다. 별도 학습-서빙 종단 검사에서는 APIM을 통해 실제 AKS 모델의 chat과 SSE 이벤트가 순차적으로 도착하는 것을 확인했다. 테스트 backend를 쓰는 검사와는 별개다.

### 추가 확인할 항목

* 테스트 backend가 필요한 미실행 3건: 요청 제한, 스트림 순차 수신과 fallback 방지, 호출자 자격 증명 미전달
* Foundry 경로의 비스트리밍·스트리밍 응답을 각각 확인하고 사용한 인증 경로 기록
* Application Insights에 요청 본문과 헤더가 기록되지 않음
* 4분 이상 이벤트가 없는 스트림의 연결 종료 동작

## 다음 단계

* 모델 공개와 개발자 포털 구성: [07. 개발자 포털과 모델 공개](07-developer-portal.md)
* SDK 클라이언트 샘플: [08. 에이전트 클라이언트](08-agent-client.md)
