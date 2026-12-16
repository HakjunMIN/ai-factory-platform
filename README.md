# Azure Hybrid AI Platform

APIM과 Foundry, AKS KubeRay 및 Kueue를 연결하는 AI 학습·서빙 플랫폼

## 목적

모델 개발자는 AKS에서 모델을 학습하고, 에이전트 개발자는 공통 APIM API로 Foundry와 AKS 모델을 호출함.
단일 AKS의 학습·서빙 GPU 풀을 분리함. 온프렘 GPU와 별도 웹 포털 개발은 범위 밖임.

* [승인된 설계](docs/design/2026-12-11-hybrid-ai-platform-design.md)
* [구현 계획](docs/plans/2026-12-11-hybrid-ai-platform.md)

![아키텍처](docs/architecture/hybrid-ai-platform-dark.png)

## 구현 상태

코드, 템플릿, 가이드 구현을 마침. 검증 프로필(`japaneast`, Spot A100, 운영자 IP 허용)로 Azure에 배포해 학습부터 APIM 호출까지 live 검증함.
KubeRay와 Kueue는 AKS 관리형 확장(`microsoft.kuberay`, `microsoft.kueue`, preview)으로 설치함. Helm으로 설치하던 이전 구성은 `oss-oriented` 브랜치와 태그 `oss-oriented-v1`에 있음.
기본 배포의 사설 전용 구성과 사설 API 서버 접속은 검증하지 않음. 설계나 코드 구현 승인이 비용 발생 작업의 승인은 아님.

| 영역 | 상태 | 문서 |
|------|------|------|
| 설정 계약, 렌더러, 모델 카탈로그 | 정적 검증 완료 | [구현 계획](docs/plans/2026-12-11-hybrid-ai-platform.md) |
| 사설 Azure 기반 인프라(Bicep) | 검증 프로필 배포 완료. 사설 전용 기본 배포는 미검증 | [01. 사전 준비](docs/guides/01-prerequisites.md) |
| AKS, KubeRay·Kueue 관리형 확장 부트스트랩 | 검증 배포에서 Helm 설치를 확장으로 전환, 부트스트랩·격리 검증 | [02. 플랫폼 부트스트랩](docs/guides/02-platform-bootstrap.md) |
| 데이터 준비, 분산 LoRA 학습 | Spot A100 2노드 학습 성공 | [03. 분산 LoRA 학습](docs/guides/03-training.md) |
| 평가, 병합, 서빙 모델 export | Spot A100 평가·export 성공 | [04. 평가와 서빙 모델 export](docs/guides/04-evaluation-and-export.md) |
| 사설 HTTPS 모델 서빙(RayService, Gateway) | Spot A100 서빙, revision 일치 확인 | [05. 사설 HTTPS 모델 서빙](docs/guides/05-serving.md) |
| 공통 모델 API(APIM, Entra, Foundry·AKS 라우팅) | 정책 적용, 관리형 확장 전환 후 게이트웨이 11건 중 8건 통과·3건 미실행 | [06. 공통 모델 API](docs/guides/06-model-api.md) |
| 모델 공개, 개발자 포털(Entra 로그인, 테스트 콘솔) | 모델 공개, 포털 가입·구독·콘솔 호출 확인 | [07. 개발자 포털과 모델 공개](docs/guides/07-developer-portal.md) |
| 에이전트 클라이언트 SDK 샘플(`samples/client`) | live 호출, 지연 측정 | [08. 에이전트 클라이언트](docs/guides/08-agent-client.md) |
| 정적 검증, 사전 점검, live 검증, 지연 측정 | 검증 프로필 실행 결과와 미실행 항목은 09에 기록 | [09. 검증](docs/guides/09-validation.md) |
| 관측, 기본 알림, 제한된 정리 | PromQL·KQL·알림 확인 | [10. 운영과 정리](docs/guides/10-operations-and-cleanup.md) |

## 빠른 시작

각 단계의 권한, 비용, 전제조건은 연결된 가이드를 따름. Azure 배포, 이미지 빌드, GPU 실행은 별도 승인 후 수행함.
1단계 전에 `RESOURCE_GROUP`에 대상 리소스 그룹 이름을 설정하고 `PARAMS=infra/parameters/example.bicepparam`(기본, GPU·Foundry 모델 미배포) 또는 `PARAMS=infra/parameters/validation-spot.bicepparam`([검증 프로필](docs/guides/09-validation.md#검증-프로필))을 선택함.
GPU·Foundry 모델을 사용하는 단계에는 해당 리소스가 필요함. 배포 전후에 같은 매개변수 파일과 환경 변수 값을 사용함.

| 순서 | 담당 | 작업 | 주요 명령 | 가이드 |
|------|------|------|------|------|
| 1 | 관리자 | 도구, 권한, Entra 그룹, 인증서 준비 | `scripts/preflight.sh --resource-group "$RESOURCE_GROUP" --params "$PARAMS" --certificate serving-chain.pem` | [01](docs/guides/01-prerequisites.md), [09](docs/guides/09-validation.md#사전-점검) |
| 2 | 관리자 | Bicep 배포, outputs 저장, 클러스터 구성 | `az deployment group create ...`, `scripts/bootstrap.sh outputs/deployment.json` | [02](docs/guides/02-platform-bootstrap.md) |
| 3 | 모델 개발자 | 데이터 게시, LoRA 학습 제출 | `python -m samples.training.prepare_data`, `samples/training/submit.sh` | [03](docs/guides/03-training.md) |
| 4 | 모델 개발자 | 평가, 병합, 서빙 모델 export | `samples/evaluation/submit.sh` | [04](docs/guides/04-evaluation-and-export.md) |
| 5 | 관리자, 모델 개발자 | 사설 Gateway 구성, RayService 배포 | `scripts/gateway.sh`, `samples/serving/deploy.sh` | [05](docs/guides/05-serving.md) |
| 6 | 관리자 | 모델 API 정책 적용 | `python -m scripts.model_api --context outputs/deployment.json` | [06](docs/guides/06-model-api.md) |
| 7 | 모델 개발자, 관리자 | 모델 공개, 개발자 포털 게시 | `python -m scripts.publish_model --context outputs/deployment.json --alias <별칭>` | [07](docs/guides/07-developer-portal.md) |
| 8 | 에이전트 개발자 | SDK로 모델 호출 | `python -m samples.client.chat --model <별칭> --prompt "<질문>"` | [08](docs/guides/08-agent-client.md) |
| 9 | 관리자 | 배포 후 점검, live 검증, 지연 측정 | `scripts/preflight.sh --context outputs/deployment.json --params "$PARAMS" --certificate serving-chain.pem` | [09](docs/guides/09-validation.md) |
| 10 | 운영 담당자 | 지표·로그 조회, 알림 조정, 정리 | `scripts/cleanup.sh outputs/deployment.json <대상> <이름> --dry-run` | [10](docs/guides/10-operations-and-cleanup.md) |

* 수동 전제조건: Entra 그룹과 앱 등록, 서빙 TLS 인증서, VNet에 연결된 관리 호스트, GPU quota, 포털 콘텐츠 게시
* 클러스터 명령은 사설 AKS API 서버에 접근할 수 있는 관리 호스트에서 실행함.
* 운영자 PC에서 배포하는 [검증 프로필](docs/guides/09-validation.md#검증-프로필)은 Spot GPU와 운영자 IP 허용을 사용함. [게이트웨이 전체 검사](docs/guides/09-validation.md#게이트웨이)에는 VNet 내 테스트 backend가 별도로 필요함.

## 네트워크 접근 참고 사항

> [!NOTE]
> 아래 명령은 배포된 리소스의 방화벽을 직접 바꿈. 작업 전후 상태를 확인하고, 작업이 끝나면 원래 설정으로 되돌림.

```bash
RESOURCE_GROUP=<리소스 그룹>
ACR_NAME=<ACR 이름>
AKS_NAME=<AKS 이름>
NSP_NAME=$(az network perimeter list -g "$RESOURCE_GROUP" --query "[0].name" -o tsv)
```

### ACR 원격 빌드 시 방화벽 열고 닫기

* 학습·추론 이미지는 `az acr build`(ACR Tasks)로 빌드함([03](docs/guides/03-training.md#학습-이미지-빌드), [04](docs/guides/04-evaluation-and-export.md#추론-이미지-빌드)).
* ACR Tasks 에이전트는 빌드마다 송신 IP가 바뀌어 IP 규칙으로 허용할 수 없음. 기본 동작이 `Deny`이면 에이전트의 레지스트리 로그인이 `403 Forbidden`으로 실패함.
  * 신뢰 서비스 허용(`--allow-trusted-services`)은 ACR Tasks에 적용되지 않음([신뢰 서비스 목록](https://learn.microsoft.com/azure/container-registry/allow-access-trusted-services#trusted-services)).
  * VNet 전용 에이전트 풀은 preview이고 Japan East를 지원하지 않음([전용 에이전트 풀](https://learn.microsoft.com/azure/container-registry/tasks-agent-pools)).
* 빌드하는 동안만 기본 동작을 `Allow`로 열고, 끝나면 `Deny`로 닫음.

  ```bash
  az acr update --name "$ACR_NAME" --default-action Allow   # 열기
  # az acr build ...
  az acr update --name "$ACR_NAME" --default-action Deny    # 닫기
  az acr show --name "$ACR_NAME" --query networkRuleSet.defaultAction -o tsv
  ```

* 열려 있는 동안에도 관리자 계정과 익명 pull은 비활성이므로 Entra 인증이 필요함.
* `Allow`로 남겨 두면 live 격리 검사([test_isolation.py](tests/live/test_isolation.py))의 `acr.defaultAction`이 실패함.
* 공용 접근이 `Disabled`인 기본 배포(사설 전용)에서는 이 경로를 검증하지 않음.

### 운영자 IP 변경(검증 프로필)

운영자 PC의 공용 송신 IP가 바뀌면 AKS API, ACR, Storage, Key Vault 접근이 모두 막힘. 프록시·VPN을 쓰면 송신 IP가 바뀔 수 있으므로 실제 주소를 확인하고 필요하면 CIDR 대역으로 허용함.

| 대상 | 차단 증상 | 허용 방식 | 명령 |
|------|------|------|------|
| AKS API 서버 | `kubectl` 443 timeout | API 서버 허용 IP 범위 | `az aks update -g "$RESOURCE_GROUP" -n "$AKS_NAME" --api-server-authorized-ip-ranges "<CIDR1>,<CIDR2>"` |
| ACR | `az acr login`·`az acr repository` 거부 | 레지스트리 IP 규칙 | `az acr network-rule add --name "$ACR_NAME" --ip-address <CIDR>` |
| Storage, Key Vault | 데이터 평면 `403` | 네트워크 보안 경계(NSP) `operator` 프로필 inbound 규칙 | `az network perimeter profile access-rule update -g "$RESOURCE_GROUP" --perimeter-name "$NSP_NAME" --profile-name operator -n operator-inbound --address-prefixes "[<CIDR1>,<CIDR2>]"` |

* Storage와 Key Vault는 `SecuredByPerimeter`이므로 리소스 자체 IP 규칙이 아니라 NSP 규칙으로 허용함. 리소스 ACL은 `Deny`, `bypass: None`을 유지함.
* AKS `--api-server-authorized-ip-ranges`와 NSP `--address-prefixes`는 목록 전체를 바꿈. 기존 허용 범위를 함께 지정함.
* 확인 명령
  * AKS: `az aks show -g "$RESOURCE_GROUP" -n "$AKS_NAME" --query apiServerAccessProfile.authorizedIpRanges`
  * ACR: `az acr network-rule list --name "$ACR_NAME"`
  * NSP: `az network perimeter profile access-rule show -g "$RESOURCE_GROUP" --perimeter-name "$NSP_NAME" --profile-name operator -n operator-inbound --query addressPrefixes`
* 수동 변경은 다음 재배포 때 `OPERATOR_IP_RANGES`(`operatorIpRanges`) 값으로 덮어씀. 계속 쓰려면 재배포 시 같은 범위를 쉼표로 구분해 지정함.
* 배포 outputs의 `operatorIpRanges`와 실제 규칙이 다르면 사전 점검 `access.storage`, `access.keyvault`와 live 격리 검사가 실패함([09. 검증](docs/guides/09-validation.md)).

## 저장소 구성

| 경로 | 내용 |
|------|------|
| [infra](infra) | `main.bicep`, 모듈(network, identity, keyvault, storage, acr, monitoring, alerts, foundry, apim, aks, federation, private-endpoint), 예제 매개변수 |
| [platform](platform) | 네임스페이스·RBAC·quota·admission·NetworkPolicy, Kueue 큐, Gateway, APIM 정책·OpenAPI, 지표 수집 |
| [config](config) | 모델 카탈로그 `models.json`, API 인증 설정, 버전 고정 `versions.json` |
| [samples/training](samples/training) | 데이터 준비, Ray Train LoRA 학습, RayJob 템플릿, 학습 이미지 |
| [samples/evaluation](samples/evaluation) | 평가, LoRA 병합, 서빙 모델 export |
| [samples/serving](samples/serving) | 서빙 모델 준비, Ray Serve LLM(vLLM) RayService 템플릿, 서빙 이미지 |
| [samples/client](samples/client) | OpenAI SDK 기반 chat, stream, tool call, 지연 측정 |
| [samples/common](samples/common) | RayJob 공통 런타임 함수, manifest 기반 Blob 산출물 교환 |
| [scripts](scripts) | 부트스트랩, Gateway, 모델 API 정책, 모델 공개, 상태 조회, preflight, 정적 검증, 정리 |
| [tests](tests) | 단위·계약 검사, [tests/live](tests/live)의 승인 필요 live 검사 |
| [docs/guides](docs/guides) | 단계별 가이드 01~10 |

## 로컬 개발

Python 3.11(`.python-version`)과 [uv](https://docs.astral.sh/uv/), Azure CLI/Bicep를 사용함. GPU workload 컨테이너는 별도 고정 runtime을 사용함.

```bash
uv sync
uv run pytest tests --ignore=tests/live -q
uv run scripts/validate.sh
```

`uv sync`는 `pyproject.toml`의 의존성과 dev 그룹을 `.venv`에 설치함. `uv.lock`은 해석한 인덱스 URL(사내 미러 등)이 기록되므로 커밋하지 않음.
`tests/test_infra_contract.py`는 Azure CLI의 `az bicep build`로 템플릿을 컴파일함.
로컬 설정·YAML·Bicep 검사는 Azure 로그인이나 실제 리소스가 필요 없음.
`scripts/validate.sh`는 단위 검사, Bicep build, Checkov 검사를 실행하고 live 검사는 실행하지 않음([09. 검증](docs/guides/09-validation.md#정적-검증)).
`tests/live`는 `--run-live --context <outputs.json>` 없이 실행하면 모두 skip됨. skip은 통과가 아님.
API는 Entra 토큰과 APIM subscription key를 함께 요구함.
비밀 값, token, key 및 실제 배포 outputs는 저장소에 추가하지 않음.
