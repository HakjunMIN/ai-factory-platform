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
| 배포 전 점검 | `scripts/preflight.sh --resource-group "$RESOURCE_GROUP" --params "$PARAMS" --certificate serving-chain.pem` | 읽기 전용 | `az login` 가능한 PC | PASS, FAIL, UNVERIFIED, N/A |
| 배포 후 점검 | `scripts/preflight.sh --context outputs/deployment.json --params "$PARAMS" --certificate serving-chain.pem` | 읽기 전용 | VNet 연결 관리 호스트(검증 프로필: 운영자 PC) | PASS, FAIL, UNVERIFIED, N/A |
| 게이트웨이 live | `tests/live/test_gateway.py` | 임시 API·backend·구독 생성 후 삭제 | 테스트 호스트와 APIM 양쪽에서 접근 가능한 [테스트 backend](#게이트웨이) 필요 | pytest 결과 |
| 격리 live | `tests/live/test_isolation.py` | GPU 미사용 RayJob 1개 생성 후 삭제 | 관리 호스트, 공용망 검사만 VNet 외부(검증 프로필: 모두 운영자 PC) | pytest 결과 |
| 학습-서빙 live | `tests/live/test_training_to_serving.py` | GPU 학습·export·서빙 변경, APIM 정책 변경 | 관리 호스트(검증 프로필: 운영자 PC) | pytest 결과 |
| 지연 측정 | `python -m samples.client.measure` | 모델 호출만 | 에이전트 개발 환경 | 측정 보고서 |

* skip, NOT RUN, UNVERIFIED는 통과가 아니다. 실행하지 않은 검사는 결과 보고서에 별도 상태로 기록한다.
* GPU 없이 실행한 검사는 학습-서빙 검증을 대체하지 않는다.

## 검증 프로필

[validation-spot.bicepparam](../../infra/parameters/validation-spot.bicepparam)은 예산을 제한한 단기 Azure 검증용 매개변수 파일이다.
운영자 PC에서 배포와 live 테스트를 실행할 수 있다. 다만 게이트웨이 전체 검증에는 [VNet 내 테스트 backend와 연결 경로](#게이트웨이)가 별도로 필요하다. 운영 배포에는 사용하지 않는다.

| 항목 | 기본 배포([example.bicepparam](../../infra/parameters/example.bicepparam)) | 검증 프로필 |
|------|------|------|
| GPU 풀 | 기본 미생성(`enableGpu=false`). 활성화 시 정규 가격, 학습 0~4노드, 서빙 1~2노드 | Spot, 학습 0~2노드, 서빙 0~2노드 |
| 시스템·CPU 풀 | 시스템 2~3노드, CPU 1~3노드 | 시스템 1~3노드, CPU 1~2노드 |
| AKS 티어 | Standard | Free(가동 시간 SLA 없음) |
| Storage 중복 | `Standard_ZRS` | `Standard_LRS` |
| Log Analytics 일일 상한 | 없음 | 5GB |
| AKS API, ACR | 공용 접근 차단, Private Endpoint 전용 | 공용 엔드포인트 활성, IP 규칙으로 `operatorIpRanges`만 허용하고 나머지 거부. Private Endpoint와 Entra 인증 유지 |
| Storage, Key Vault | 공용 접근 차단(`Disabled`), Private Endpoint 전용 | `SecuredByPerimeter`. Enforced 모드 네트워크 보안 경계(NSP)가 `operatorIpRanges`만 허용. 리소스 IP 규칙 없음. Private Endpoint와 Entra 인증 유지 |
| Foundry, 서빙 Gateway | 사설 전용 | 사설 전용(변경 없음) |
| 작업 위치 | VNet 연결 관리 호스트 | `operatorIpRanges`에 포함된 운영자 PC |

* 학습 worker 수와 GPU quota는 배포 outputs의 `trainMaxCount`, `serveMaxCount`를 따른다. 검증 프로필은 학습 worker 2개, 학습 GPU quota 2, 서빙 GPU quota 2다.
  두 번째 서빙 노드는 RayService 새 클러스터 전환 중에만 사용한다.
* 입력 환경 변수. 값에 테넌트 object ID, 이메일, IP 주소가 들어가므로 저장소에 커밋하지 않는다.

| 환경 변수 | 내용 |
|------|------|
| `AZURE_LOCATION` | 배포 리전. A100 Spot 용량, APIM Standard v2, Foundry 모델을 모두 제공하는 리전 |
| `OPERATOR_IP_RANGES` | 운영자 PC의 공용 IPv4 CIDR, 쉼표 구분(예: `203.0.113.10/32`). 프록시·VPN을 쓰면 실제 송신 주소를 확인한다 |
| `AKS_ADMIN_GROUP_OBJECT_ID`, `MODEL_DEVELOPER_GROUP_OBJECT_ID` | Entra 그룹 object ID |
| `APIM_PUBLISHER_EMAIL`, `APIM_PUBLISHER_NAME` | APIM 게시자 정보. 이름 기본값 `AI Platform Team`. 이메일은 포털에 로그인하지 않는 팀 공용 주소(같은 이메일의 Entra 사용자는 포털 가입 실패) |
| `PRIVATE_SERVING_HOSTNAME`, `PRIVATE_SERVING_CA_THUMBPRINT` | 서빙 호스트 이름, 사설 CA 지문(공용 CA면 생략) |
| `FOUNDRY_DEPLOYMENT_NAME`, `FOUNDRY_MODEL_FORMAT`, `FOUNDRY_MODEL_NAME`, `FOUNDRY_MODEL_VERSION`, `FOUNDRY_DEPLOYMENT_SKU`, `FOUNDRY_DEPLOYMENT_CAPACITY` | Foundry 모델 배포. 형식 기본값 `OpenAI` |
| `PLATFORM_PREFIX` | 리소스 이름 접두사. 기본값 `aifpval` |

* 사전 점검이 다음을 추가로 확인한다.
  * `network.operator`: 공용 IPv4 CIDR인지. 사설·예약 주소, IPv6, 접두사 길이 누락, `/0`은 FAIL
  * `quota.lowPriorityCores`: Spot GPU 풀은 VM 패밀리 quota가 아니라 리전 Spot vCPU quota를 쓴다. 필요량은 (`trainMaxCount` + `serveMaxCount`) × 24 = 96 vCPU다.
    quota가 있어도 Spot 용량은 보장되지 않는다.
* Spot 축출 영향
  * 학습 중 축출되면 RayJob이 `FAILED`가 된다(`backoffLimit: 0`). 새 run id로 다시 제출한다. manifest가 게시되지 않으므로 평가·export가 그 run을 입력으로 받지 않는다.
  * 서빙 노드가 축출되면 노드가 다시 확보될 때까지 AKS 백엔드 호출이 실패한다. 정규 가격 대체 풀은 없다.
  * 서빙 풀 최소 노드가 0이므로 첫 RayService 배포 시 GPU 노드 확장 시간이 추가된다.
* 비용 기준(작성 시점 소매 가격, USD). 실제 단가는 [Azure 가격 계산기](https://azure.microsoft.com/pricing/calculator/)로 다시 확인한다.

| 항목 | 단가 | 일 비용 |
|------|------|------|
| APIM Standard v2 | 0.9589/시간 | 약 23.0 |
| 시스템 노드 `Standard_D4ds_v5` 1대 | 0.292/시간 | 약 7.0 |
| CPU 노드 `Standard_D8ds_v5` 1대 | 0.584/시간 | 약 14.0 |
| ACR Premium | 1.67/일 | 1.67 |
| `Standard_NC24ads_A100_v4` Spot | 0.984/시간(정규 5.326/시간), 리전과 시점에 따라 변동 | 사용 시간만 |

* GPU 외 고정 비용은 하루 약 USD 50(로그 수집량과 Private Endpoint 제외)이다. 3일 검증의 예상 비용은 USD 150~250이다.
* 리소스 그룹에 비용 예산과 50%, 80%, 100% 알림을 만든다. 예산은 알림만 보내고 지출을 막지 않는다.
* 검증이 끝나면 [10의 검증 환경 일시 중지](10-operations-and-cleanup.md#검증-환경-일시-중지)에 따라 GPU 노드를 0으로 줄이고 AKS를 중지한다. APIM 삭제·영구 삭제는 별도 승인이 필요한 선택 작업이다.

```bash
# 위 표의 나머지 환경 변수도 설정한다. 문서용 203.0.113.10/32는 점검을 통과하지 않는다.
export RESOURCE_GROUP='<리소스 그룹>' AZURE_LOCATION=japaneast OPERATOR_IP_RANGES='<실제 공용 송신 IPv4>/32'
PARAMS=infra/parameters/validation-spot.bicepparam
scripts/preflight.sh --resource-group "$RESOURCE_GROUP" --params "$PARAMS" --certificate serving-chain.pem
```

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
unit      PASS     505 passed
bicep     PASS     infra/main.bicep, infra/parameters/example.bicepparam, infra/parameters/validation-spot.bicepparam
checkov   PASS     97 passed, 15 accepted findings (docs/guides/01-prerequisites.md)
live      NOT RUN  needs approval and a deployment: --live --context <outputs.json>
```

* 상태 의미
  * NOT RUN: 도구가 없거나 선행 단계가 실패해 실행하지 못함. 예: `az` 미설치 시 bicep, checkov 모두 NOT RUN
  * SKIPPED: 실행된 pytest 중 skip 건수. 통과 건수에 포함하지 않는다.
* 종료 코드: 0 실행한 검사 모두 통과, 1 검사 실패, 2 사용법 오류, 3 `--live`를 요청했으나 live 테스트가 하나도 실행되지 않음

## 사전 점검

`RESOURCE_GROUP`에 대상 리소스 그룹 이름을 넣고 기본 배포는 `PARAMS=infra/parameters/example.bicepparam`, [검증 프로필](#검증-프로필)은 `PARAMS=infra/parameters/validation-spot.bicepparam`을 설정한다.
배포 전후 모두 [02. 배포](02-platform-bootstrap.md#배포)와 같은 파일과 환경 변수 값을 사용한다. `--context`는 리소스 그룹과 호스트 점검 정보를 제공하지만 매개변수 파일을 선택하지 않는다. `--params`를 생략하면 Spot 배포도 기본 예제의 quota·운영자 IP·Foundry 설정으로 점검한다.

### 배포 전

```bash
scripts/preflight.sh --resource-group "$RESOURCE_GROUP" --params "$PARAMS" --certificate serving-chain.pem
```

| 점검 항목 | 내용 | 미확인 처리 |
|------|------|------|
| `tools.*` | az 2.86.0, Bicep 0.49.2, Azure CLI `k8s-extension` 1.9.3 이상, kubectl, kubelogin 설치. Helm과 Docker는 점검하지 않음(이미지는 `az acr build`로 원격 빌드) | 버전을 읽지 못하면 UNVERIFIED. `k8s-extension` 미설치는 FAIL |
| `params`, `account` | 매개변수 build 결과, 로그인 계정 | build 실패는 FAIL이며 이후 점검 미실행. 로그인 실패는 `account` FAIL과 `azure` UNVERIFIED |
| `providers` | 스크립트에 정의된 공급자 등록. `Microsoft.Monitor`, `Microsoft.AlertsManagement`, `Microsoft.EventGrid`는 [01에서 별도 확인](01-prerequisites.md#권한과-entra-준비) | 목록 조회 실패 시 UNVERIFIED |
| `role.deployer` | Owner 또는 Contributor와 RBAC 관리 역할 | 조회 실패 시 UNVERIFIED. 사용자 지정 역할과 PIM 활성 전 역할은 평가하지 않음 |
| `group.*` | AKS 관리자, 모델 개발자 Entra 그룹 존재 | 권한 부족은 UNVERIFIED |
| `apim.sku` | 리전의 APIM Standard v2 제공 | 목록에 없으면 UNVERIFIED |
| `sku.*`, `quota.*` | 노드 풀 VM 크기 제한, 리전·패밀리 vCPU 잔여량. Spot GPU 풀은 `quota.lowPriorityCores` | 조회 실패 시 UNVERIFIED |
| `network.operator` | `operatorIpRanges`가 공용 IPv4 CIDR인지. 비어 있으면 N/A | 해당 없음 |
| `foundry.model`, `foundry.quota` | Foundry 모델 버전·SKU, 잔여 quota. quota 이름에서 모델 이름의 하이픈이 빠진 항목(예: `OpenAI.Standard.gpt4.1-mini`)도 찾는다 | 조회 실패 시 UNVERIFIED |
| `dns.hostname`, `dns.zones` | 서빙 호스트 이름 형식, 기존 Private DNS 영역 충돌. `operatorIpRanges`를 지정하면 관리 네트워크가 없으므로 `dns.zones`는 N/A | 조회 실패 시 UNVERIFIED |
| `certificate*` | SAN, 체인, 유효 기간. 30일 이내 만료는 FAIL | 인증서 미지정 시 UNVERIFIED |

* `--certificate`는 PEM 인증서와 체인이다. Key Vault에 등록하는 PFX에서 개인 키 없이 추출한다.

```bash
openssl pkcs12 -in serving-tls.pfx -nokeys -out serving-chain.pem
```

* 종료 코드: 0 실패·미확인 없음, 1 실패 있음, 2 사용법 오류, 3 미확인 있음

### 배포 후

```bash
scripts/preflight.sh --context outputs/deployment.json --params "$PARAMS" --certificate serving-chain.pem
```

* 관리 호스트에서 실행한다. 배포 전 항목에 다음 항목을 더한다.
  * `dns.serving`: 서빙 호스트 이름이 `privateServingIp` 하나로만 해석되는지. Gateway는 APIM subnet만 허용하므로 연결은 시도하지 않는다.
  * `host.aks`, `host.storage`, `host.acr`, `host.keyvault`: 사설 주소로 해석되고 TCP 443 연결이 되는지
  * `access.storage`, `access.keyvault`: 리소스의 `publicNetworkAccess`가 `Disabled`인지. TCP 연결은 공용 접근이 막혀 있어도 성공하므로 설정 값을 따로 읽는다.
* 검증 프로필(`operatorIpRanges` 있음)은 운영자 PC에서 실행한다.
  * `host.*`: 공용 엔드포인트(AKS는 `fqdn`)로 TCP 443 연결이 되는지. 주소가 공용이어도 FAIL로 보지 않는다.
  * `access.storage`, `access.keyvault`: `publicNetworkAccess`가 `SecuredByPerimeter`이고, 리소스 그룹의 네트워크 보안 경계가 리소스를 Enforced 모드로 연결하며, 그 프로필의 inbound 규칙이 `operatorIpRanges`와 정확히 같은 주소만 허용하는지. 구독·서비스 태그 규칙이 있으면 FAIL
  * `dns.serving`: N/A. 서빙 호스트 이름은 VNet 안에서만 해석된다.
* `access.*`가 `publicNetworkAccess is Disabled, expected SecuredByPerimeter`로 실패하면 배포 뒤 Azure Policy가 값을 바꾼 것이다. 아래 [테넌트 정책과 네트워크 보안 경계](#테넌트-정책과-네트워크-보안-경계)를 본다.
* `--context` 없이 실행하면 이 항목들은 N/A로 표시된다.

### 테넌트 정책과 네트워크 보안 경계

* 일부 테넌트는 관리 그룹에 Modify 효과 Azure Policy를 두고 Storage·Key Vault의 `publicNetworkAccess`를 `Disabled`로 바꾼다.
  * 이 경우 IP 규칙으로 연 공용 엔드포인트가 배포 직후 닫혀 운영자 PC의 인증서 등록과 데이터 업로드가 `PublicNetworkAccess is set to 'Disabled'`로 실패한다.
  * 이런 정책은 보통 `SecuredByPerimeter` 값을 허용 상태로 본다. 적용 중인 정책의 조건은 `az policy assignment list --disable-scope-strict-match`로 확인한다.
* 검증 프로필은 이 때문에 Storage·Key Vault를 IP 규칙 대신 [네트워크 보안 경계](https://learn.microsoft.com/azure/private-link/network-security-perimeter-concepts)로 연다.
  * [perimeter.bicep](../../infra/modules/perimeter.bicep): 경계, 프로필 `operator`, inbound 규칙(`operatorIpRanges`), Storage·Key Vault 연결(Enforced)
  * Enforced 모드에서는 경계의 access rule만 공용 inbound를 결정하고 리소스 방화벽과 신뢰 서비스 우회는 적용되지 않는다. Private Endpoint 트래픽은 영향을 받지 않으므로 AKS Pod 경로는 기본 배포와 같다.
  * `operatorIpRanges`가 비어 있으면 경계를 만들지 않고 `publicNetworkAccess`는 `Disabled`다.
* 정책 예외 태그로 정책을 우회하지 않는다. 보안 통제를 끄는 대신 정책이 허용하는 구성을 사용한다.

## live 검증

### 공통 조건

* `--run-live`와 `--context <outputs.json>`이 모두 있을 때만 실행한다. 없으면 모든 live 테스트가 "not executed" skip이다.
* `--run-live`에 `--context`가 없거나 outputs를 읽을 수 없으면 종료 코드 4로 시작하지 않는다.
* 운영자 계정으로 `az login`하고 AKS 관리자 그룹 구성원이어야 한다. 테스트가 `az aks get-credentials`와 `kubelogin convert-kubeconfig`를 실행한다.
* `scripts/validate.sh --live --context outputs/deployment.json`은 정적 검증과 live 테스트를 함께 실행한다.

### 게이트웨이

* [06의 live 검증](06-model-api.md#live-검증)에 있는 환경 변수 4개는 게이트웨이 테스트를 일부만 선택해도 필요하다. `MODEL_API_STREAM_BACKEND_URL` 등 필수 입력이 없으면 시작 전에 종료 코드 4로 중단한다.
* 전체 검사와 `scripts/validate.sh --live`에는 [테스트 backend](../../tests/fixtures/stream_backend.py)가 필요하다. APIM과 테스트 호스트 모두 VNet 내 backend의 TCP 8080에 연결할 수 있어야 한다. 운영자 IP 허용만으로 이 경로가 생기지 않는다.

### 격리

```bash
uv run python -m pytest tests/live/test_isolation.py --run-live --context outputs/deployment.json -rs
```

| 테스트 | 기대 결과 |
|------|------|
| `test_backend_settings_turn_off_public_access` | Storage, Key Vault, ACR, Foundry 공용 네트워크 `Disabled`. Storage·Key Vault·ACR 기본 동작 `Deny`, IP 규칙 없음, Storage·Key Vault 신뢰 서비스 우회 없음, ACR export 비활성. Storage Shared Key와 Blob 공개 접근, ACR 관리자 계정, Foundry 로컬 인증, AKS 로컬 계정 비활성. AKS 사설 클러스터이며 공용 FQDN 없음 |
| 같은 테스트(검증 프로필) | ACR 공용 네트워크 `Enabled`, 기본 동작 `Deny`, IP 규칙이 `operatorIpRanges`와 정확히 같음. Storage·Key Vault 공용 네트워크 `SecuredByPerimeter`, 기본 동작 `Deny`, IP 규칙 없음. AKS 공용 API 서버이며 허용 IP 범위가 `operatorIpRanges`와 같음. ACR export 활성(공용 접근 중에는 비활성 불가). Foundry와 나머지 인증 항목은 기본 배포와 같음 |
| `test_storage_and_key_vault_admit_only_the_profile_public_access` | 사전 점검의 `access.storage`, `access.keyvault`와 같은 검사가 둘 다 PASS. 기본 배포는 `Disabled`, 검증 프로필은 Enforced 경계가 `operatorIpRanges`만 허용 |
| `test_public_network_cannot_reach_data_or_serving_backends` | 공용망에서 Storage 403 `AuthorizationFailure`, Key Vault 403 `ForbiddenByConnection`, ACR 403. 서빙 호스트 이름은 해석되지 않거나 사설 주소만 반환. 검증 프로필은 실행 위치가 허용 범위 안이므로 서빙 호스트 이름만 확인하고, IP 규칙과 경계 규칙은 위 설정 검사가 확인한다 |
| `test_public_network_cannot_reach_foundry` | 공용망에서 Foundry `GET /models`가 401 `PermissionDenied`. 실행 주체에게 Foundry 데이터 역할(예: `Cognitive Services User`)이 없으면 "not executed"로 skip한다 |
| `test_only_the_serving_gateway_has_a_load_balancer_address_and_it_is_private` | LoadBalancer Service는 `platform-gateway`에만 있고 주소는 `privateServingIp` 하나. 학습·서빙 namespace에 LoadBalancer, NodePort 없음 |
| `test_unchanged_training_rayjob_passes_admission` | 수정하지 않은 학습 RayJob이 서버 dry-run 통과(대조군) |
| `test_training_rayjob_cannot_target_the_serving_pool` | 작업자에 serving nodeSelector 또는 serving toleration을 넣으면 `ai-platform-rayjob-queue` 정책이 거부 |
| `test_training_pod_cannot_be_placed_on_the_serving_pool` | 학습 namespace의 serving 배치 Pod를 `ai-platform-pod-placement` 정책이 거부 |
| `test_training_above_the_queue_quota_waits_and_never_reaches_serving_gpus` | ClusterQueue `training` GPU quota보다 작업자 1개 많은 RayJob이 `queued` 상태이고, Workload `Pending` 이벤트가 `gpu-workers` pod set의 `training-gpu` quota 부족을 보고. suspend 유지, Pod 미생성. 학습 Pod가 serving 노드에 없음 |

* GPU를 사용하지 않는다. 배치 검사는 서버 dry-run이고, quota 초과 RayJob은 Kueue가 승인하지 않는다.
* quota 초과 RayJob `live-over-quota-<임의값>`은 테스트 종료 시 삭제한다. 중단되어 남았으면 [10의 정리 절차](10-operations-and-cleanup.md#정리)로 삭제한다.
* 공용망 차단 검사는 VNet 외부 호스트에서 따로 실행한다. 관리 호스트에서는 Private DNS가 사설 주소를 반환하므로 "not executed"로 skip한다.

```bash
# VNet 외부 호스트에서 실행
uv run python -m pytest tests/live/test_isolation.py --run-live --context outputs/deployment.json -k public_network -rs
```

* 기대 오류 코드는 네트워크 규칙 거부를 뜻한다. 권한 부족(`AuthorizationPermissionMismatch`)이나 인증 누락(401)이면 실패로 보고한다.
* Foundry(AIServices)는 공용망 요청을 403이 아니라 401 `PermissionDenied`로 거부한다. 데이터 역할이 없는 주체도 같은 응답을 받으므로, Foundry 검사는 실행 주체의 역할 할당에서 데이터 역할을 먼저 확인한다. 2026-12-11 live 검증에서 같은 토큰으로 `GET /models`가 VNet 안(사설 엔드포인트)에서는 200, 공용망에서는 401 `PermissionDenied`였다.
* Kueue는 quota 초과 메시지에 먼저 확인한 부족 자원(`cpu`, `memory`, `nvidia.com/gpu` 중 하나)을 적는다. 재시도 때 다음 flavor부터 확인하므로 Workload 조건 메시지가 `head` pod set의 flavor 불일치(`flavor training-gpu doesn't match node affinity`)로 바뀔 수 있다. `scripts.status`의 `queued` 상세가 이 메시지이면 Workload 이벤트에서 실제 부족 자원을 확인한다.

```bash
kubectl --context "$AKS_NAME" -n model-training get events --field-selector involvedObject.kind=Workload
```

### 학습-서빙 종단

* 실제 학습 성공, artifact 검증, export, RayService revision 일치, APIM 호출을 한 번에 확인한다. GPU 없는 실행은 이 검증을 대체하지 않는다.
* 비용과 변경
  * 학습은 `trainMaxCount`개(정규 GPU 활성화 시 기본 4, 검증 프로필 2), 평가·export는 같은 큐에서 GPU 1개를 요청한다. 서빙은 정상 상태 1개, 기존 revision과 새 revision이 겹칠 때 2개를 사용한다. 노드 축소 지연으로 과금 노드 수는 GPU 요청 수보다 많을 수 있다.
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
| `MODEL_API_TOKEN` | `Models.Aks.Invoke` role을 가진 토큰. 만료 2분 전부터는 로그인한 az 계정으로 API audience 토큰을 새로 받아 호출한다 |
| `MODEL_API_SUBSCRIPTION_KEY` | `ai-models` 제품 구독 키 |

* 실행 계정에 `artifacts`, `models` 컨테이너의 Storage Blob Data Reader가 필요하다. manifest와 adapter를 내려받아 검증한다.
* 학습부터 서빙까지 Entra 토큰 수명(약 60~90분)보다 오래 걸린다. 처음 받은 토큰이 만료되므로 az 계정에도 `Models.Aks.Invoke` role이 있어야 한다.

```bash
uv run python -m pytest tests/live/test_training_to_serving.py --run-live --context outputs/deployment.json -rs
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
uv run python -m samples.client.measure --model qwen-finetuned --prompt "Describe the game Portal 2." \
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

* `scripts/validate.sh`(2026-12-12): unit 505건 통과, bicep PASS(매개변수 파일 2개 포함), checkov 97건 통과와 허용 항목 15건, live NOT RUN, 종료 코드 0
* live 테스트 수집 확인: `pytest tests/live -rs`에서 22건 모두 "not executed" skip
  * 게이트웨이 11건, 격리 10건(매개변수 포함), 학습-서빙 1건
  * `--run-live`만 지정하면 종료 코드 4, `--context` 요구 메시지
  * `-k public_network`는 공용망 검사 1건만 선택
* 학습-서빙 입력 처리: 임시 프로젝트에서 `gpuEnabled=false`는 skip, GPU 배포의 입력 누락은 실패와 입력 이름 6개 출력. 판정 코드를 제거하면 두 검사 모두 실패하는 것을 확인했다.
* 격리 검사의 RayJob 생성 함수가 실제 학습 템플릿을 렌더링하고 작업자 GPU 요청(작업자당 1개, 작업자 수는 `trainMaxCount`)을 읽는 것을 확인했다.
* 최종 검토 후 수정과 추가 테스트 6건. 각 테스트가 수정 전에 실패하는 것을 확인했다.
  * `deploy.sh`: 공개 중인 AKS 별칭의 revision 변경 거부, `--allow-published-change` 지정 시 허용, 같은 revision 재적용 허용
  * `cleanup.py`: 이전 revision label을 가진 Pod가 남아 있으면 데이터 삭제 거부
  * 스트림 도착 검사: 한 번에 도착한 이벤트 거부, 간격을 두고 도착한 이벤트 허용. 학습-서빙 종단 검사가 이 검사를 사용한다.
* `measure.py`: 7건 통과(usage 기반 생성 속도, usage 없음, 실패 원인 2종과 전체 실패 시 null, 보고서 문구, nearest-rank 백분위 2종)
* 작성 환경 az 2.71.0은 preflight 최소 버전 2.86.0 미만이므로 `tools.az`가 FAIL이다. 배포 전에 az를 업그레이드한다. Azure live 검증은 az 2.94.1로 실행했다.

### Azure live 검증 기록

#### 관리형 확장 전환 전(Helm)

* 일시: 2026-12-11 ~ 2026-12-12(UTC)
* 환경: [검증 프로필](#검증-프로필), 리소스 그룹 예산 USD 1,000(50·80·100% 알림)
  * 리전: `japaneast` 단일 리전. 검증 구독의 Korea Central에서 A100 SKU가 조회되지 않아 AKS를 GPU 노드와 같은 리전에 두었다.
  * GPU: Spot `Standard_NC24ads_A100_v4`(A100 80GB 1개). 정규 가격 대체 없음. 검증 구독의 `StandardNCADSA100v4Family` 정규 quota가 0이라 Spot(`lowPriorityCores` 한도 100)만 사용할 수 있었다.
* 사전 점검과 배포
  * 배포 전 점검: PASS 28, FAIL 0, UNVERIFIED 0, N/A 6, 종료 코드 0
  * what-if: Create 80건, Unsupported 7건(실행 시점에 이름이 정해지는 역할 할당)
  * 배포 후 점검(`--context`): PASS 35, N/A 2(`dns.zones`, `dns.serving`. 운영자 IP 범위가 관리 네트워크를 대신함)
  * 실행 중인 Spot GPU 노드가 `lowPriorityCores`를 사용하면 배포 전 점검의 `quota.lowPriorityCores`가 FAIL이 된다. 검증 중 Spot 노드 3대(72 vCPU, 한도 100)가 떠 있을 때 96 vCPU 요구 대비 28 vCPU 여유로 FAIL을 확인했다.
* live 테스트

| 대상 | 결과 | 비고 |
|------|------|------|
| 격리 `test_isolation.py` | 9 passed, 1 skipped | skip은 Foundry 공용망 검사. 실행 주체에 Foundry 데이터 역할이 없을 때의 정상 동작이며, 역할을 준 실행에서는 통과했다. 첫 실행의 실패 2건은 테스트 판정 결함으로 수정했다 |
| 게이트웨이 `test_gateway.py` | `-k cors` 2 passed | 나머지 9건은 APIM에서 접근 가능한 스트림 테스트 backend를 준비하지 않아 실행하지 않았다 |
| 학습-서빙 `test_training_to_serving.py` | 실행하지 않음 | 같은 단계(학습, export, 서빙 배포, 게시, SDK 호출)를 명령별로 실행했다 |

* 학습과 export
  * 1차: 학습 2노드 24분, export 10분 25초. 1,083건 `exactMatch` 0.8458, `functionMatch` 0.9501, `slotMatch` 0.8587([03](03-training.md#azure-live-검증-결과), [04](04-evaluation-and-export.md#azure-live-검증-결과))
  * 2차(재학습): RayJob `SUCCEEDED`, export 1,083건 `exactMatch` 0.8467, `functionMatch` 0.9501, `slotMatch` 0.8606. `models/serving/<export-id>/`에 파일 16개(safetensors 4개, 약 15.2GB)
* 서빙, 게시, SDK 호출(2차 export)
  * 서빙: Spot A100 노드가 03:17 UTC에 생긴 뒤 RayService가 03:29:51 UTC에 Ready가 됐다. 모델 다운로드와 vLLM 시작에 약 12분이 걸렸다([05](05-serving.md#azure-live-검증-결과)).
    * `scripts.status --serving --expect-revision <export-id>`: ready, 종료 코드 0
  * 게시: `publish_model` 후 `GET /v1/models`에 `qwen-finetuned`가 나타나기까지 2~9초 걸렸다([07](07-developer-portal.md#모델-개발자-모델-공개)).
  * SDK: ViGGO 평가 문장 1건에 대해 `qwen-finetuned` 출력이 기대 MR과 일치했다. 같은 프롬프트에 `foundry-chat`은 다른 형식과 속성으로 답했다. 스트리밍 응답도 확인했다.
  * 지연 측정([measure.py](../../samples/client/measure.py), 게이트웨이 경유, 단일 replica)

| 부하 | 결과 | TTFT p50 / p90 | 지연 p50 / p90 | 생성 속도 p50 |
|------|------|------|------|------|
| 10건, 동시 2 | 10건 성공 | 0.204 / 1.593초 | 1.754 / 2.870초 | 약 83 tokens/s |
| 96건, 동시 12, 최대 768 토큰 | 96건 성공 | 0.192 / 1.909초 | 8.192 / 16.028초 | 76.2 tokens/s |

* 같은 96건 구간의 vLLM 지표: 엔진 TTFT p90 0.039초, 처리 중 요청 최대 12, 대기 요청 0, KV 캐시 사용률 최대 0.0045
  * 클라이언트 TTFT와 엔진 TTFT의 차이는 엔진 지표에 포함되지 않는 경유 구간에서 생긴다. 구간별로 나눠 측정하지 않았다.
  * 이 값은 이 프롬프트와 부하의 기준값이며 SLO가 아니다.
* 개발자 포털: 익명 사용자 이동, 기본 인증 거부, Entra 가입, 구독 승인, 테스트 콘솔 호출을 확인했다([07](07-developer-portal.md#live-확인-결과)).
  * 콘솔에서 두 role 토큰은 두 모델 목록과 두 모델 호출 200, Foundry role만 있는 토큰은 `qwen-finetuned` 호출 403 `model_forbidden`
  * 콘솔의 authorization code 토큰 발급은 관리형 포털 callback의 URL 길이 제한(약 2,048자)으로 404가 나서 `Authorization` 헤더에 토큰을 직접 넣어 검증했다.
* 관측
  * 관리형 Prometheus: `kueue_pending_workloads`, `kueue_cluster_queue_nominal_quota`·`resource_usage`, DCGM 지표 수집 확인. 학습 노드 GPU 사용률 최대 100%, GPU 메모리 최대 74,348MiB
  * Log Analytics: [10. 로그 조회](10-operations-and-cleanup.md#로그-조회)의 KQL 4종 실행 확인. `correlation_id`는 `AppRequests`의 `Properties["Request Id"]`에 기록된다.
  * Prometheus 경고 규칙 2종이 `for` 값 `PT10M`, `PT60M`으로 적용됨
  * vLLM 지표: [10. 지표 조회](10-operations-and-cleanup.md#지표-조회)의 서빙 쿼리 8종이 값을 반환했다. Ray 2.55.1은 이름에 단위 접미사 `_1`을 붙여 내보낸다(`ray_vllm_num_requests_waiting_1`).
  * APIM 알림: 한 호출자가 `qwen-finetuned`에 동시 8로 150초 동안 요청했다. 200 응답 210건, 429 응답 3,135건(호출자·모델별 분당 60건 제한)이었고 `model-api-429` 알림이 Sev3 `Fired`로 기록된 뒤 부하가 끝나자 자동으로 `Resolved`로 바뀌었다([10. 기본 알림](10-operations-and-cleanup.md#기본-알림)).
* live 검증에서 발견해 수정한 결함

| 커밋 | 영역 | 내용 |
|------|------|------|
| `a69bdb0` | Bicep, 사전 점검 | 서빙 DNS 영역 중복 선언, Spot GPU 풀의 `upgradeSettings` 거부, StandardV2의 포털 로그인 설정 거부, Foundry quota 이름 불일치, 관리 네트워크 없는 경우의 `dns.zones` 판정 |
| `f9b669a` | Bicep, 사전 점검 | 테넌트 Modify 정책이 Storage·Key Vault 공용 접근을 닫는 문제를 네트워크 보안 경계로 해결. 사전 점검이 TCP 연결만으로 PASS하던 판정 수정 |
| `88176fb` | 서빙 Gateway | TLS 인증서가 없어 `Accepted=False`인 Gateway를 `Programmed`만 보고 통과하던 대기 조건 수정 |
| `6f8368a`, `74cc894` | 개발자 포털 | 검증 프로필의 포털 입력 누락, 포털 콘솔 요청 헤더의 CORS 거부 |
| `b1ba285`, `95983ce`, `69d3408`, `a009e77` | 추론 이미지 | nixl의 torch 버전 불일치, boto3 누락, FastAPI·Starlette pickle 실패, protobuf 디코딩 실패 |
| `60d29e1` | 학습·export | 작업 종료 후 남은 RayCluster가 GPU를 계속 잡아, Kueue가 다음에 승인한 작업의 worker Pod가 namespace GPU ResourceQuota(`exceeded quota: gpu`)에 막히던 문제. `ttlSecondsAfterFinished: 0` |
| `11b6592` | 운영 지표 | Kueue ClusterQueue GPU quota·사용량 지표 미수집. `enableClusterQueueResources: true` |
| `6b5613f` | 서빙 | 첫 배포가 `--wait` 시간을 넘기면 응답 중인 revision이 없는데도 "이전 revision이 계속 응답한다"고 출력하던 문제. apply 전 active cluster를 조회해 메시지를 구분 |
| `8003915` | 운영 지표 | `ServingRequestsWaiting` 규칙과 10의 vLLM PromQL이 Ray가 내보내지 않는 이름(`_1` 없음)을 조회해 시계열이 없던 문제. 규칙은 재배포로 반영 |
| `d6af1dc`, `8613d20` | 테스트 | 격리 검사의 Foundry·Kueue 결과 판정, 운영자 셸 환경 변수에 의존하던 Bicep 매개변수 테스트 |

* 운영 중 관찰
  * Spot `Standard_NC24ads_A100_v4` 확장이 `SkuNotAvailable`(Capacity Restrictions)로 여러 번 실패했다. quota와 별개인 용량 부족이며, cluster autoscaler가 해당 노드 그룹을 최대 약 30분 backoff한 뒤 재시도한다.
    * 서빙 풀 `FailedToScaleUpGroup` 14회(2026-12-11 18:09:46 ~ 2026-12-12 02:43:31 UTC). 재시도 간격은 5분, 10분, 20분, 30분으로 늘어난 뒤 30분을 유지했다. 쿼리는 [10. 노드 확장 실패](10-operations-and-cleanup.md#노드-확장-실패)에 있다.
    * 같은 시점(2026-12-12 02:17 UTC)의 [Spot Placement Score](01-prerequisites.md#리전과-용량-확인), 1대 기준: `japaneast` 지역 단위 `Low`, zone 1 `Low`, zone 2·3 `RestrictedSkuNotAvailable`. `koreacentral` 지역 단위 `RestrictedSkuNotAvailable`
    * 함께 조회한 다른 리전(`southeastasia`, `eastus2`, `westus3`)도 A100 Spot은 `Low` 또는 `RestrictedSkuNotAvailable`이어서 리전·zone 변경으로 나아지지 않았다.
  * 실행 중인 Spot 서빙 노드가 회수되면 RayService worker가 `Pending`으로 돌아가고 같은 backoff를 거친다.
    * 현재 RayService(2026-12-12 01:29:39 UTC 생성)에서 관찰한 회수 2건. 두 번 모두 단일 replica라 약 15분 동안 서빙이 응답하지 않았고, 운영자 개입 없이 복구됐다.
      * 05:38:54 `PreemptScheduled`, 05:40 `NodeNotReady`, 05:44 새 노드 생성, 05:45:37~05:53:05 모델 다운로드(약 15GB, 약 7.5분)
      * 07:55:40 `PreemptScheduled`, 07:55:45 새 worker Pod 생성, 08:10:50 `Running`
    * 이전 RayService에서도 2건(2026-12-11 23:19:52, 2026-12-12 01:06:33)이 있었다. 두 번째는 대체 worker가 `Pending`인 상태에서 RayService를 교체했다.
    * 근거는 Log Analytics `KubeEvents`(`PreemptScheduled`)와 `KubePodInventory`(worker Pod 생성·`Running` 시각, 1분 간격 수집)다.
    * 회수 동안 RayService의 `Ready` condition은 True로 남았다. [status.py](../../scripts/status.py)는 활성 worker Pod의 준비 상태도 확인하므로 이 구간을 not ready로 판정한다.
  * 모델 게시 후 APIM 정책이 게이트웨이에 반영되기까지 2~9초가 걸렸다. `publish_model`은 정책 적용 요청이 끝나면 반환하므로 직후 호출은 이전 모델 목록을 받을 수 있다.
* 확인하지 않은 항목
  * 기본 배포([example.bicepparam](../../infra/parameters/example.bicepparam))의 사설 전용 구성과 사설 API 서버 접속
  * 4 GPU 학습, 정규 가격 GPU 노드
  * 게이트웨이 live 9건과 학습-서빙 자동 검사. 전환 후에는 게이트웨이 11건 중 8건과 학습-서빙 자동 검사를 실행했다.
  * `ServingRequestsWaiting` 알림 발생: 동시 12 부하에서도 대기 요청이 0이었다. 한 호출자의 부하는 APIM rate limit에 먼저 걸려 엔진 대기열을 만들지 못한다.
  * 테스트 콘솔의 authorization code 로그인 성공 경로

#### 관리형 확장 전환 후 재검증(2026-12-12 UTC)

KubeRay·Kueue를 Helm 설치에서 AKS 관리형 확장(`kuberay` `1.7.0-aks.0.1.3`, `aks-kueue` `0.19.10-aks.0.9.5`)으로 바꾼 뒤 같은 클러스터에서 다시 검증했다. 전환 절차와 결과는 [02. 관리형 확장 전환 후](02-platform-bootstrap.md#관리형-확장-전환-후2026-12-12-utc)에 있다.
이전 Helm 구성은 `oss-oriented` 브랜치와 `oss-oriented-v1` 태그에 있다.

* 정적 검증과 사전 점검: `scripts/validate.sh` 종료 코드 0(unit 523건 통과), 배포 전 점검 FAIL 0. 사전 점검은 Azure CLI `k8s-extension` 확장과 `Microsoft.KubernetesConfiguration` 공급자 등록을 확인한다.
* 이미지: 학습·추론 이미지를 다시 빌드해 ACR에 push했다(태그 `20261212120351`).
  * 학습 `sha256:9f9d22ea6ae10853b2f5dcf3b87b738f2af5903891f95b5f130afcd4cbae23c3`
  * 추론 `sha256:732a6db204ff6a03986f6f1b4d262e22adafe449ba4652db3b1694d7493fbc44`

| 대상 | 결과 | 비고 |
|------|------|------|
| 격리 `test_isolation.py` | 9 passed, 1 skipped | skip 사유는 위와 같다 |
| 게이트웨이 `test_gateway.py` | 11건 중 8 passed | 7건 실행 후 만료 토큰 검사 1건을 따로 실행했다. 테스트 backend가 필요한 요청 제한, 스트림 순차 수신, 호출자 자격 증명 미전달 3건은 미실행 |
| 학습-서빙 `test_training_to_serving.py` 1차 | 실패 | 학습·export·서빙·게시는 통과했다. 87분 실행 중 시작 시 받은 `MODEL_API_TOKEN`이 만료돼 마지막 모델 호출이 401이었다 |
| 학습-서빙 `test_training_to_serving.py` 2차 | 1 passed(57분 42초) | 토큰 갱신을 추가한 뒤 실행 |

* 학습-서빙 1차(12:35~14:02 UTC)
  * Spot 학습 풀 확장이 `SkuNotAvailable`로 실패하는 동안 Kueue의 `waitForPodsReady`(30분)가 workload를 evict했다. 60초 뒤 다시 승인됐고 학습 풀 2노드가 13:15경 준비됐다.
  * 학습 13:33:39 `SUCCEEDED`, export 13:34:10~13:45:44 `SUCCEEDED`, RayService가 export revision으로 Ready가 된 뒤 게시까지 통과했다.
  * 토큰 만료 후 수동 확인: 새 토큰으로 `qwen-finetuned` chat 200, 스트림 200(이벤트 66개, 첫 이벤트와 마지막 이벤트의 도착 간격 0.722초), `scripts.status --serving` ready
* 학습-서빙 2차(14:04:35~15:02:18 UTC)
  * 학습 14:04:38~14:32:23(27분 45초), export 14:33:46~14:45:33(11분 47초)
  * 서빙 revision 전환: 이전 revision worker가 서빙 노드 1대를 쓰고 있어 cluster autoscaler가 서빙 풀을 1→2로 늘렸다(최대 2). 새 노드 준비 후 모델 다운로드와 vLLM 시작을 거쳐 15:02경 APIM 호출까지 통과했다.
  * 새 worker Pod는 노드가 생기기 전까지 `Insufficient nvidia.com/gpu`로 `Pending`이었다. revision 전환에는 서빙 GPU 1대가 더 필요하다. 서빙 풀 최대 노드 수가 1인 구성에서는 실행하지 않았다.
* 관측: 관리형 Kueue 지표 수집, KQL 7종, 알림 설정을 확인했다([10. 관리형 확장 전환 후](10-operations-and-cleanup.md#관리형-확장-전환-후2026-12-12-utc)).
* 이번 재검증에서 발견해 수정한 결함

| 영역 | 내용 |
|------|------|
| 학습-서빙 검사 | 실행 시간이 Entra 토큰 수명을 넘으면 마지막 호출이 401로 실패했다. `caller_token`이 만료 2분 전부터 `az account get-access-token --scope <audience>/.default`로 토큰을 다시 받는다 |
| 게이트웨이 검사 | 검사용 API와 구독을 만든 직후 게이트웨이에 반영되기 전에 호출하면 404나 구독 키 401로 실패할 수 있었다. `wait_until_served`가 이 두 응답이 사라질 때까지 최대 180초 기다린다 |
| 운영 지표 | 관리형 Kueue 지표 엔드포인트가 인증 없는 HTTP라 ServiceMonitor를 HTTP `http` 포트로 바꾸고 토큰 수집 권한을 지웠다 |

* 관찰
  * 만료 토큰: `exp` 203초 뒤 호출은 200, 368초 뒤 호출은 401이었다. `validate-azure-ad-token`의 시계 오차 허용(약 5분) 때문이다. 만료 토큰 검사는 `exp` 5분 이후에 실행한다.
* 확인하지 않은 항목: 확장 자동 부 버전 업그레이드 후 동작, 위 게이트웨이 검사 3건, 사설 API 서버 접속

## 다음 단계

* 지표, 로그, 알림, 정리: [10. 운영과 정리](10-operations-and-cleanup.md)
