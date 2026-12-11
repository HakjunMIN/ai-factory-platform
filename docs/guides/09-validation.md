---
title: 09. 검증
description: Azure를 변경하지 않는 정적 검증, 배포 전후 사전 점검, 배포 환경 live 검증, 스트리밍 지연 측정 절차와 결과 해석
---

## 적용 범위

* 대상: 플랫폼 관리자, 배포 승인자, 플랫폼 변경을 검토하는 개발자
* 범위
  * 정적 검증: [validate.sh](../../scripts/validate.sh). Azure 변경 없음
  * 사전 점검: [preflight.sh](../../scripts/preflight.sh). Azure 읽기 전용 호출
  * live 검증: [tests/live](../../tests/live). 승인된 배포에서만 실행
  * 지연 측정: [measure.py](../../samples/client/measure.py). 측정값은 기준선이며 SLO가 아님
* 지표·로그 조회, 알림, 정리 절차는 [10. 운영과 정리](10-operations-and-cleanup.md)에 있다.

## 검증 단계

| 단계 | 명령 | Azure 영향 | 실행 위치 | 결과 상태 |
|------|------|------|------|------|
| 정적 검증 | `scripts/validate.sh` | 없음 | 개발 PC, CI | PASS, FAIL, NOT RUN, SKIPPED |
| 배포 전 점검 | `scripts/preflight.sh --resource-group <rg>` | 읽기 전용 | `az login` 가능한 PC | PASS, FAIL, UNVERIFIED, N/A |
| 배포 후 점검 | `scripts/preflight.sh --context <outputs.json>` | 읽기 전용 | VNet 연결 관리 호스트 | PASS, FAIL, UNVERIFIED, N/A |
| 게이트웨이 live | `tests/live/test_gateway.py` | 임시 API·backend·구독 생성 후 삭제 | 관리 호스트 | pytest 결과 |
| 격리 live | `tests/live/test_isolation.py` | GPU 미사용 RayJob 1개 생성 후 삭제 | 관리 호스트, 공용망 검사만 VNet 외부 | pytest 결과 |
| 학습-서빙 live | `tests/live/test_training_to_serving.py` | GPU 학습·export·서빙 변경, APIM 정책 변경 | 관리 호스트 | pytest 결과 |
| 지연 측정 | `python -m samples.client.measure` | 모델 호출만 | 에이전트 개발 환경 | 측정 보고서 |

* skip, NOT RUN, UNVERIFIED는 통과가 아니다. 실행하지 않은 검사는 결과 보고서에 별도 상태로 기록한다.
* GPU 없이 실행한 검사는 학습-서빙 검증을 대체하지 않는다.

## 정적 검증

```bash
scripts/validate.sh
```

* 수행 항목
  * unit: `pytest tests --ignore=tests/live`. 템플릿, Kubernetes 매니페스트, APIM 정책 렌더링 포함
  * bicep: `infra/main.bicep`과 예제 매개변수 파일 build. 값이 없는 매개변수 환경 변수는 build에만 임시 값을 넣는다.
  * checkov: build 결과 오프라인 검사. [01의 판단 목록](01-prerequisites.md#iac-보안-검사)에 있는 항목만 허용하고 나머지는 FAIL
  * live: `--live --context <outputs.json>`을 지정한 경우에만 실행
* 출력 예시(이 저장소 작성 시점)

```text
check     status   detail
unit      PASS     430 passed
bicep     PASS     infra/main.bicep, infra/parameters/example.bicepparam
checkov   PASS     99 passed, 14 accepted findings (docs/guides/01-prerequisites.md)
live      NOT RUN  needs approval and a deployment: --live --context <outputs.json>
```

* 상태 의미
  * NOT RUN: 도구가 없거나 선행 단계가 실패해 실행하지 못함. 예: `az` 미설치 시 bicep, checkov 모두 NOT RUN
  * SKIPPED: 실행된 pytest 중 skip 건수. 통과 건수에 포함하지 않는다.
* 종료 코드: 0 실행한 검사 모두 통과, 1 검사 실패, 2 사용법 오류, 3 `--live`를 요청했으나 live 테스트가 하나도 실행되지 않음

## 사전 점검

### 배포 전

```bash
scripts/preflight.sh --resource-group <rg> --params infra/parameters/example.bicepparam --certificate serving-chain.pem
```

| 점검 항목 | 내용 | 미확인 처리 |
|------|------|------|
| `tools.*` | az 2.86.0, Bicep 0.49.2, Helm 3.8 이상, kubectl, kubelogin, docker 설치 | 버전을 읽지 못하면 UNVERIFIED |
| `params`, `account` | 매개변수 build 결과, 로그인 계정 | build 실패는 FAIL이며 이후 점검 미실행. 로그인 실패는 `account` FAIL과 `azure` UNVERIFIED |
| `providers` | 필수 리소스 공급자 등록 | 목록 조회 실패 시 UNVERIFIED |
| `role.deployer` | Owner 또는 Contributor와 RBAC 관리 역할 | 조회 실패 시 UNVERIFIED. 사용자 지정 역할과 PIM 활성 전 역할은 평가하지 않음 |
| `group.*` | AKS 관리자, 모델 개발자 Entra 그룹 존재 | 권한 부족은 UNVERIFIED |
| `apim.sku` | 리전의 APIM Standard v2 제공 | 목록에 없으면 UNVERIFIED |
| `sku.*`, `quota.*` | 노드 풀 VM 크기 제한, 리전·패밀리 vCPU 잔여량 | 조회 실패 시 UNVERIFIED |
| `foundry.model`, `foundry.quota` | Foundry 모델 버전·SKU, 잔여 quota | 조회 실패 시 UNVERIFIED |
| `dns.hostname`, `dns.zones` | 서빙 호스트 이름 형식, 기존 Private DNS 영역 충돌 | 조회 실패 시 UNVERIFIED |
| `certificate*` | SAN, 체인, 유효 기간. 30일 이내 만료는 FAIL | 인증서 미지정 시 UNVERIFIED |

* `--certificate`는 PEM 인증서와 체인이다. Key Vault에 등록하는 PFX에서 개인 키 없이 추출한다.

```bash
openssl pkcs12 -in serving-tls.pfx -nokeys -out serving-chain.pem
```

* 종료 코드: 0 실패·미확인 없음, 1 실패 있음, 2 사용법 오류, 3 미확인 있음

### 배포 후

```bash
scripts/preflight.sh --context outputs/deployment.json --certificate serving-chain.pem
```

* 관리 호스트에서 실행한다. 배포 전 항목에 다음 항목을 더한다.
  * `dns.serving`: 서빙 호스트 이름이 `privateServingIp` 하나로만 해석되는지. Gateway는 APIM subnet만 허용하므로 연결은 시도하지 않는다.
  * `host.aks`, `host.storage`, `host.acr`, `host.keyvault`: 사설 주소로 해석되고 TCP 443 연결이 되는지
* `--context` 없이 실행하면 이 항목들은 N/A로 표시된다.

## live 검증

### 공통 조건

* `--run-live`와 `--context <outputs.json>`이 모두 있을 때만 실행한다. 없으면 모든 live 테스트가 "not executed" skip이다.
* `--run-live`에 `--context`가 없거나 outputs를 읽을 수 없으면 종료 코드 4로 시작하지 않는다.
* 운영자 계정으로 `az login`하고 AKS 관리자 그룹 구성원이어야 한다. 테스트가 `az aks get-credentials`와 `kubelogin convert-kubeconfig`를 실행한다.
* `scripts/validate.sh --live --context outputs/deployment.json`은 정적 검증과 live 테스트를 함께 실행한다.

### 게이트웨이

* 절차와 입력은 [06의 live 검증](06-model-api.md#live-검증)에 있다.

### 격리

```bash
.venv/bin/python -m pytest tests/live/test_isolation.py --run-live --context outputs/deployment.json -rs
```

| 테스트 | 기대 결과 |
|------|------|
| `test_backend_settings_turn_off_public_access` | Storage, Key Vault, ACR, Foundry 공용 네트워크 `Disabled`. Storage Shared Key와 Blob 공개 접근, ACR 관리자 계정, Foundry 로컬 인증, AKS 로컬 계정 비활성. AKS 사설 클러스터이며 공용 FQDN 없음 |
| `test_public_network_cannot_reach_data_or_serving_backends` | 공용망에서 Storage 403 `AuthorizationFailure`, Key Vault 403 `ForbiddenByConnection`, ACR 403, Foundry 403. 서빙 호스트 이름은 해석되지 않거나 사설 주소만 반환 |
| `test_only_the_serving_gateway_has_a_load_balancer_address_and_it_is_private` | LoadBalancer Service는 `platform-gateway`에만 있고 주소는 `privateServingIp` 하나. 학습·서빙 namespace에 LoadBalancer, NodePort 없음 |
| `test_unchanged_training_rayjob_passes_admission` | 수정하지 않은 학습 RayJob이 서버 dry-run 통과(대조군) |
| `test_training_rayjob_cannot_target_the_serving_pool` | 작업자에 serving nodeSelector 또는 serving toleration을 넣으면 `ai-platform-rayjob-queue` 정책이 거부 |
| `test_training_pod_cannot_be_placed_on_the_serving_pool` | 학습 namespace의 serving 배치 Pod를 `ai-platform-pod-placement` 정책이 거부 |
| `test_training_above_the_queue_quota_waits_and_never_reaches_serving_gpus` | ClusterQueue `training` GPU quota보다 작업자 1개 많은 RayJob이 `queued` 상태로 `nvidia.com/gpu` 부족을 보고하고, suspend 유지, Pod 미생성. 학습 Pod가 serving 노드에 없음 |

* GPU를 사용하지 않는다. 배치 검사는 서버 dry-run이고, quota 초과 RayJob은 Kueue가 승인하지 않는다.
* quota 초과 RayJob `live-over-quota-<임의값>`은 테스트 종료 시 삭제한다. 중단되어 남았으면 [10의 정리 절차](10-operations-and-cleanup.md#정리)로 삭제한다.
* 공용망 차단 검사는 VNet 외부 호스트에서 따로 실행한다. 관리 호스트에서는 Private DNS가 사설 주소를 반환하므로 "not executed"로 skip한다.

```bash
# VNet 외부 호스트에서 실행
.venv/bin/python -m pytest tests/live/test_isolation.py --run-live --context outputs/deployment.json -k public_network -rs
```

* 기대 오류 코드는 네트워크 규칙 거부를 뜻한다. 권한 부족(`AuthorizationPermissionMismatch`)이나 인증 누락(401)이면 실패로 보고한다.

### 학습-서빙 종단

* 실제 학습 성공, artifact 검증, export, RayService revision 일치, APIM 호출을 한 번에 확인한다. GPU 없는 실행은 이 검증을 대체하지 않는다.
* 비용과 변경
  * 학습 queue GPU 4개를 학습과 export 동안 사용하고, 서빙 전환 중 GPU 1개를 추가로 사용한다.
  * RayService `qwen-finetuned`가 새 revision으로 바뀌고 APIM 정책이 새 revision을 게시한다. 공개 중인 별칭의 revision 변경을 승인(`--allow-published-change`)한 상태로 배포한다.
  * 운영 배포가 아닌 검증용 배포에서 실행한다.
* 스트림 검사: 응답 이벤트가 한 번에 도착하지 않고 0.05초 이상에 걸쳐 도착해야 한다. 게이트웨이 live 검사는 테스트 backend를 쓰므로 AKS Gateway(Istio)와 Ray Serve 구간의 버퍼링은 이 검사만 확인한다.
* `gpuEnabled=false` 배포에서는 "not executed"로 skip한다. GPU 배포에서 입력이 없으면 skip하지 않고 실패한다.

| 환경 변수 | 내용 |
|------|------|
| `LIVE_TRAINING_IMAGE` | digest로 고정한 학습 이미지([03](03-training.md)) |
| `LIVE_EVALUATION_IMAGE` | digest로 고정한 평가·export 이미지([04](04-evaluation-and-export.md)) |
| `LIVE_SERVING_IMAGE` | digest로 고정한 서빙 이미지([05](05-serving.md)) |
| `LIVE_DATASET_REVISION` | `prepare_data.py`가 출력한 데이터셋 revision |
| `MODEL_API_TOKEN` | `Models.Aks.Invoke` role을 가진 토큰 |
| `MODEL_API_SUBSCRIPTION_KEY` | `ai-models` 제품 구독 키 |

* 실행 계정에 `artifacts`, `models` 컨테이너의 Storage Blob Data Reader가 필요하다. manifest와 adapter를 내려받아 검증한다.

```bash
.venv/bin/python -m pytest tests/live/test_training_to_serving.py --run-live --context outputs/deployment.json -rs
```

* 처리 순서
  1. 학습 RayJob 제출 후 `succeeded`까지 대기. `failed`, `blocked`, 3시간 초과는 실패
  2. 학습 manifest 내려받기와 SHA-256 검증. runId, 데이터셋 revision, 이미지 digest 일치
  3. 평가·export RayJob 제출 후 대기
  4. 평가 artifact 검증, serving manifest의 runId와 경로, 업로드된 파일 크기 일치
  5. 저장소 카탈로그의 임시 복사본으로 `deploy.sh --wait --allow-published-change` 실행, `status --serving --expect-revision`에서 ready와 revision 일치
  6. 같은 임시 복사본으로 `publish_model` 실행. 저장소 `config/models.json`은 바뀌지 않는다.
  7. APIM `/ai/v1/chat/completions` 일반 응답 200과 내용, 스트리밍 응답 chunk와 `[DONE]`, 이벤트 도착 간격 0.05초 이상
* 실행 후 원래 상태로 되돌리기
  * 서빙: 이전 export id로 `deploy.sh`를 다시 실행한다([05의 롤백](05-serving.md#revision-변경과-롤백)).
  * APIM: 저장소 카탈로그로 정책을 다시 적용한다(`python -m scripts.model_api --context outputs/deployment.json`).
  * 학습·export artifact: 보존이 필요 없으면 [10의 데이터 삭제](10-operations-and-cleanup.md#데이터-삭제)로 지운다.

## 지연 측정

* 에이전트 개발자가 자기 환경에서 TTFT, 종단 지연, 생성 속도를 측정한다. 환경 변수와 자격 증명은 [08](08-agent-client.md#환경-변수)과 같다.

```bash
.venv/bin/python -m samples.client.measure --model qwen-finetuned --prompt "Describe the game Portal 2." \
  --requests 20 --concurrency 4
```

| 옵션 | 기본값 | 내용 |
|------|------|------|
| `--requests` | 10 | 전체 요청 수 |
| `--concurrency` | 1 | 동시 요청 수 |
| `--max-completion-tokens` | 256 | 요청당 최대 출력 토큰 |
| `--json` | 없음 | JSON 보고서 출력 |

* 측정 정의
  * TTFT: 요청 시작부터 내용이 있는 첫 chunk까지
  * 지연: 요청 시작부터 스트림 종료까지
  * 생성 속도: (출력 토큰 수 - 1) / (지연 - TTFT). 출력 토큰 수는 backend의 usage chunk 값만 사용한다. usage가 없으면 추정하지 않고 null로 표시한다.
  * 백분위: 성공 요청에 대한 nearest-rank 방식
  * 실패 요청은 원인별(HTTP 상태와 오류 코드, 스트림 오류 코드, 연결 오류, 내용 없음)로 집계하고 시간 계산에서 제외한다.
* 로컬 테스트 backend(0.2초 간격 이벤트 3개, 요청 4건, 동시성 2) 출력 예시

```text
model qwen-finetuned: 4 requests, concurrency 2, 4 succeeded
time to first token (s): p50 0.001 p90 0.026 p99 0.026
latency (s): p50 0.416 p90 0.443 p99 0.443
generation rate (tokens/s): p50 4.826 p90 4.888 p99 4.888
output tokens: 12
failures: none
Baseline from this client, prompt and load; not an SLO.
```

* 값은 이 클라이언트, 네트워크 경로, prompt, 출력 길이, 동시 부하에서의 기준선이다. 측정 전에 SLO를 정하지 않고 측정 결과로 정한다.
* 응답 내용, 토큰, 구독 키는 출력하지 않는다.
* 종료 코드: 0 모든 요청 성공, 1 실패 요청 있음. 설정·토큰 오류는 08의 샘플과 같다.
* 서버 측 분포는 vLLM 지표로 확인한다([10의 지표 조회](10-operations-and-cleanup.md#지표-조회)).

## 검증 기록

### 로컬 검증

* `scripts/validate.sh`: unit 430건 통과, bicep PASS, checkov 99건 통과와 허용 항목 14건, live NOT RUN, 종료 코드 0
* live 테스트 수집 확인: `pytest tests/live -rs`에서 20건 모두 "not executed" skip
  * 게이트웨이 11건, 격리 8건(매개변수 포함), 학습-서빙 1건
  * `--run-live`만 지정하면 종료 코드 4, `--context` 요구 메시지
  * `-k public_network`는 공용망 검사 1건만 선택
* 학습-서빙 입력 처리: 임시 프로젝트에서 `gpuEnabled=false`는 skip, GPU 배포의 입력 누락은 실패와 입력 이름 6개 출력. 판정 코드를 제거하면 두 검사 모두 실패하는 것을 확인했다.
* 격리 검사의 RayJob 생성 함수가 실제 학습 템플릿을 렌더링하고 작업자 GPU 요청(작업자당 1개, 4개)을 읽는 것을 확인했다.
* 최종 검토 후 수정과 추가 테스트 6건. 각 테스트가 수정 전에 실패하는 것을 확인했다.
  * `deploy.sh`: 공개 중인 AKS 별칭의 revision 변경 거부, `--allow-published-change` 지정 시 허용, 같은 revision 재적용 허용
  * `cleanup.py`: 이전 revision label을 가진 Pod가 남아 있으면 데이터 삭제 거부
  * 스트림 도착 검사: 한 번에 도착한 이벤트 거부, 간격을 두고 도착한 이벤트 허용. 학습-서빙 종단 검사가 이 검사를 사용한다.
* `measure.py`: 7건 통과(usage 기반 생성 속도, usage 없음, 실패 원인 2종과 전체 실패 시 null, 보고서 문구, nearest-rank 백분위 2종)
* 작성 환경 az 2.71.0은 preflight 최소 버전 2.86.0 미만이므로 `tools.az`가 FAIL이다. 배포 전에 az를 업그레이드한다.

### Azure 배포 후 확인할 항목

* live 테스트는 이 저장소 작성 중 실행하지 않았다. 다음 결과를 배포 후 확인한다.
  * 격리 검사 8건과 VNet 외부 공용망 검사의 실제 오류 코드
  * quota 초과 RayJob에 대한 Kueue 메시지에 `nvidia.com/gpu`가 포함되는지
  * `az aks show`의 `enablePrivateClusterPublicFqdn` 필드 이름
  * GPU 배포에서 학습-서빙 종단 검사와 소요 시간
  * 실제 vLLM 스트림에서 0.05초 도착 간격 기준이 적절한지
  * 실제 gateway 경로의 `measure.py` 결과

## 다음 단계

* 지표, 로그, 알림, 정리: [10. 운영과 정리](10-operations-and-cleanup.md)
