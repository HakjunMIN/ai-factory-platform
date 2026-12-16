---
title: 01. 사전 준비와 기반 인프라 검증
description: 관리 호스트, 권한, 용량, DNS·TLS 전제조건과 Bicep 기반 인프라의 정적 검증 및 보안 검사 예외
---

## 적용 범위

* 대상: 플랫폼 운영자, 모델 개발자 환경을 준비하는 담당자
* 범위: `infra/main.bicep`의 네트워크, Private DNS·Endpoint, Storage, ACR, Key Vault, 관측, Foundry 계정, APIM 기반, AKS 클러스터
* 현재 상태: 정적 검증을 완료했다. 검증 프로필 매개변수로 Azure 배포와 배포 전후 사전 점검까지 실행했다([09. Azure live 검증 기록](09-validation.md#azure-live-검증-기록)). 기본 매개변수([example.bicepparam](../../infra/parameters/example.bicepparam))의 사설 전용 구성은 Azure에 배포하지 않았다.
* AKS 구성 상세, operator 설치, 격리 정책은 [02. 플랫폼 부트스트랩](02-platform-bootstrap.md)에서 다룬다.

## 필수 도구

| 도구 | 기준 | 용도 |
|------|------|------|
| Azure CLI | 2.86.0 이상 | AKS 관리형 Gateway API 문서의 최소 버전 |
| Bicep CLI | 0.49.2 이상(`az bicep`) | AKS API `2026-08-01` 형식 정보 포함, 템플릿 컴파일 |
| Python, uv | Python 3.11(`.python-version`), uv로 만든 프로젝트 `.venv` | 단위 테스트, 렌더링, 보안 검사 |
| kubectl | 클러스터 Kubernetes 버전과 마이너 버전 차이 1 이내 | 사설 AKS 운영 |
| kubelogin | `convert-kubeconfig -l azurecli` 지원 | Entra 인증 kubeconfig 변환 |
| Azure CLI `k8s-extension` | 1.9.3 이상(`az extension add --name k8s-extension`) | KubeRay·Kueue 관리형 확장 상태 확인 |

* 학습·서빙 이미지는 ACR Tasks(`az acr build`)로 원격 빌드하므로 로컬 Docker는 필요 없다.
* Python 의존성 설치: `uv sync`(`pyproject.toml`의 의존성과 dev 그룹을 `.venv`에 설치한다. Python 명령은 `uv run`으로 실행한다)
* kubectl, kubelogin 설치: `az aks install-cli`
* CLI 버전 확인: `az version --query '"azure-cli"' -o tsv`, `az bicep version`

## 관리 호스트와 네트워크 연결

* AKS API 서버, Storage, ACR, Key Vault, Foundry는 공용 네트워크 접근을 차단한다.
* 데이터셋 업로드, 인증서 등록, 이미지 빌드 요청, kubectl 작업은 VNet에 연결된 관리 호스트 또는 CI 실행 환경에서 수행한다.
* Bicep은 VM, Bastion, VPN Gateway를 만들지 않는다. 조직의 기존 연결 방식(허브 VNet 피어링, ExpressRoute, VPN)을 사용한다.
* 관리 호스트가 다른 VNet에 있으면 다음 Private DNS 영역을 해당 VNet에도 연결하거나 DNS Private Resolver로 전달한다.
  * `privatelink.blob.core.windows.net`
  * `privatelink.azurecr.io`
  * `privatelink.vaultcore.azure.net`
  * `privatelink.openai.azure.com`
  * `privatelink.cognitiveservices.azure.com`
  * `privatelink.services.ai.azure.com`
  * `privateServingHostname`의 상위 도메인 영역
  * 기본 배포에서 AKS가 노드 리소스 그룹에 만드는 API 서버용 Private DNS 영역(`privateDNSZone: system`)
* 같은 이름의 Private DNS 영역이 이미 해당 VNet에 연결되어 있으면 연결이 충돌한다. 기존 중앙 DNS 영역 사용 여부를 배포 전에 결정한다.
* 운영자 PC에서 단기 검증하려면 [검증 프로필](09-validation.md#검증-프로필)을 쓴다. [게이트웨이 전체 검사](09-validation.md#게이트웨이)에는 VNet 내 테스트 backend가 따로 필요하다.
  AKS API와 ACR은 IP 규칙으로, Storage와 Key Vault는 네트워크 보안 경계로 `operatorIpRanges`의 공용 IPv4에만 열고, Foundry와 서빙 Gateway는 사설 전용으로 유지한다.

기본 배포 후 부트스트랩 전에 배포 outputs의 `resourceGroup.value`, `aksName.value`를 각각 `RESOURCE_GROUP`, `AKS_NAME`으로 설정하고 다음 값을 조회한다. 공용 API 서버를 쓰는 검증 프로필은 이 단계를 생략한다.

```bash
az aks show -g "$RESOURCE_GROUP" -n "$AKS_NAME" --query '{host:privateFqdn,nodeRG:nodeResourceGroup}' -o table
```

다른 VNet에서 접속한다면 `nodeRG`에서 `host`와 일치하는 DNS 영역을 찾아 관리 VNet에 연결하거나 해당 영역을 해석할 수 있는 DNS로 조건부 전달한다. 피어링만으로는 충분하지 않다.
관리 호스트에서 `nslookup <host>`가 사설 주소를 반환하고 `nc -vz <host> 443`이 성공하는지 확인한다. [사설 AKS 연결](https://learn.microsoft.com/azure/aks/private-cluster-connect)

## 권한과 Entra 준비

| 대상 | 필요 권한 | 근거 |
|------|-----------|------|
| 배포 주체 | 대상 리소스 그룹의 Contributor와 Role Based Access Control Administrator, 또는 Owner | 템플릿이 관리 ID 역할 할당을 생성 |
| 인증서 등록자 | Key Vault의 Key Vault Certificates Officer | 사설 Key Vault에 serving TLS 인증서 등록 |
| 데이터 업로드 주체 | `datasets` 컨테이너의 Storage Blob Data Contributor | Shared Key 비활성, Entra 인증만 허용 |
| 이미지 빌드 주체 | ACR의 Container Registry Tasks Contributor, AcrPull | `az acr build`로 학습·서빙 이미지를 원격 빌드하고 digest 조회. push는 ACR Tasks가 수행. AKS kubelet은 AcrPull만 보유 |
| 학습 결과 확인자(선택) | `artifacts` 컨테이너의 Storage Blob Data Reader | 학습 manifest와 adapter 확인. 모델 개발자 그룹에는 기본 할당하지 않음 |
| AKS 관리자 | Entra 보안 그룹 object ID | AKS cluster-admin 그룹. 부트스트랩 실행자는 이 그룹 구성원이어야 하며 AKS 범위에서 두 확장을 읽을 Azure 권한도 필요(`Microsoft.KubernetesConfiguration/extensions/read`, 예: Reader) |
| 모델 개발자 | Entra 보안 그룹 object ID | AKS Cluster User Role과 namespace Role로 RayJob·RayService 작업만 허용 |
| API 앱 등록자 | Entra 앱 등록 권한 | [06](06-model-api.md)의 APIM API·클라이언트 앱 등록 |

* 구독에 다음 리소스 공급자가 등록되어 있어야 한다: `Microsoft.ApiManagement`, `Microsoft.CognitiveServices`, `Microsoft.ContainerRegistry`,
  `Microsoft.ContainerService`, `Microsoft.Insights`, `Microsoft.KeyVault`, `Microsoft.ManagedIdentity`, `Microsoft.Network`,
  `Microsoft.KubernetesConfiguration`, `Microsoft.OperationalInsights`, `Microsoft.Storage`, `Microsoft.Monitor`, `Microsoft.AlertsManagement`, `Microsoft.EventGrid`
* `Microsoft.KubernetesConfiguration`은 KubeRay·Kueue AKS 확장 설치에 필요하다. 확장은 Kubernetes 1.34 이상에서만 설치된다([02](02-platform-bootstrap.md#kuberaykueue-관리형-확장)).
* 모니터링·알림용 다음 세 공급자는 `preflight.sh`의 `providers` 검사에 포함되지 않는다. 배포 전에 각각 `Registered`인지 별도로 확인한다.

  ```bash
  for provider in Microsoft.Monitor Microsoft.AlertsManagement Microsoft.EventGrid; do
    az provider show --namespace "$provider" --query '{name:namespace,state:registrationState}' -o table
  done
  ```

## 리전과 용량 확인

* APIM Standard v2는 일부 리전에서만 제공된다. [v2 티어 리전 가용성](https://learn.microsoft.com/azure/api-management/api-management-region-availability)을 확인한다.
* `example.bicepparam`은 `enableGpu=false`로 GPU 풀을 만들지 않는다. 정규 가격 GPU를 켜면 노드당 GPU 1개 기준 학습 최대 4노드, 서빙 최소 1노드다. [Spot 검증 프로필](09-validation.md#검증-프로필)은 학습 최대 2노드, 서빙 최소 0노드다.
* NC A100 v4 크기(`Standard_NC24ads_A100_v4`: vCPU 24, A100 80GB 1개)는 존재하지만,
  Microsoft는 신규 용량을 NCads_H100_v5 시리즈에만 증설한다고 공지한다. GPU SKU는 배포 입력으로 두고 리전별 가용성과 quota를 확인한다.
* GPU SKU 제한 확인:

  ```bash
  az vm list-skus --location "$AZURE_LOCATION" --resource-type virtualMachines --size Standard_NC \
    --query "[].{name:name, restrictions:join(',', restrictions[].reasonCode)}" -o table
  ```

* vCPU quota 확인: `az vm list-usage --location "$AZURE_LOCATION" -o table`에서 선택한 GPU 패밀리의 잔여 vCPU를 확인한다.
  예: `Standard_NC24ads_A100_v4` 기본 최대 6노드(학습 4, 서빙 2)는 해당 패밀리 vCPU 144개가 필요하다.
  GPU 풀 업그레이드는 추가 노드를 만들지 않으므로(`maxSurge: 0`) 업그레이드용 여유 quota는 필요 없다.
* Spot GPU 풀(`gpuPriority=Spot`)은 VM 패밀리·리전 전체 quota가 아니라 리전 Spot vCPU quota(`lowPriorityCores`)를 쓴다.
  검증 프로필(학습 2, 서빙 2)은 96 vCPU가 필요하다. Spot quota는 용량을 보장하지 않고 Spot VM은 언제든 축출될 수 있다.
  근거: [AKS Spot 노드 풀](https://learn.microsoft.com/azure/aks/spot-node-pool), [Spot VM quota](https://learn.microsoft.com/azure/virtual-machines/spot-vms)
* Spot 용량 확인: quota가 있어도 Spot 용량이 없으면 노드 확장이 `SkuNotAvailable`로 실패한다. 배포·학습·서빙 직전에 Spot Placement Score를 조회한다.

  ```bash
  az compute-recommender spot-placement-score --location "$AZURE_LOCATION" \
    --subscription "$(az account show --query id -o tsv)" --availability-zones false --desired-count 1 \
    --desired-locations "[\"$AZURE_LOCATION\"]" --desired-sizes '[{"sku":"Standard_NC24ads_A100_v4"}]' \
    --query "placementScores[].{region:region, sku:sku, score:score}" -o table
  ```

  * `High`, `Medium`, `Low` 순으로 확보 가능성이 낮아진다. `RestrictedSkuNotAvailable`은 해당 위치에서 확보할 수 없다는 뜻이다.
  * GPU 풀은 기본적으로 zone을 지정하지 않으므로(`gpuAvailabilityZones = []`) `--availability-zones false` 결과를 본다. zone을 지정한 배포는 `true`로 zone별 점수를 본다.
  * 점수는 조회 시점에만 유효하고 확보를 보장하지 않는다. 조회 비용은 없다.
  * 근거: [Spot Placement Score](https://learn.microsoft.com/azure/virtual-machine-scale-sets/spot-placement-score)
* Foundry 모델 가용성 확인:

  ```bash
  az cognitiveservices model list --location "$AZURE_LOCATION" \
    --query "[?model.name=='<모델 이름>'].{version:model.version, skus:join(',', model.skus[].name)}" -o table
  az cognitiveservices usage list --location "$AZURE_LOCATION" -o table
  ```

* Kueue 할당량은 Azure quota나 실제 노드 확보를 보장하지 않는다. quota 부족은 `waiting-for-capacity` 상태로 나타난다.

## DNS와 TLS 인증서

* `privateServingHostname`은 조직이 관리하는 전용 하위 도메인으로 정한다. 예: `llm.serving.contoso.com`
* 템플릿은 호스트 이름의 첫 레이블을 제외한 영역을 Private DNS 영역으로 만들고, 첫 레이블을 `privateServingIp`의 A 레코드로 등록한다.
* 서빙 TLS 인증서 조건
  * SAN에 `privateServingHostname`을 포함한다.
  * 사설 Key Vault에 인증서로 등록한다. 등록은 관리 호스트에서 수행한다.
  * APIM이 신뢰하는 CA가 발급해야 한다. 조직 사설 CA를 쓰면 [06](06-model-api.md)에서 backend CA 신뢰 설정을 추가한다.
  * 인증서 검증을 끄는 구성은 허용하지 않는다.
* AKS 관리형 Gateway는 버전 없는 Key Vault 인증서 URI와 Gateway 네임스페이스의 서비스 계정을 사용한다.
  등록과 연결 절차는 [05. 관리자: 사설 HTTPS Gateway 구성](05-serving.md#관리자-사설-https-gateway-구성)에 있다.

## 매개변수 준비

* 예제 매개변수: [example.bicepparam](../../infra/parameters/example.bicepparam)
* 필수 환경 변수: `AZURE_LOCATION`, `PRIVATE_SERVING_HOSTNAME`, `APIM_PUBLISHER_EMAIL`, `AKS_ADMIN_GROUP_OBJECT_ID`, `MODEL_DEVELOPER_GROUP_OBJECT_ID`
  * `APIM_PUBLISHER_EMAIL`은 포털에 로그인하지 않는 팀 공용 주소를 쓴다. APIM 관리자 사용자의 이메일이 되므로, 같은 이메일의 Entra 사용자는 개발자 포털에 가입할 수 없다([07. 포털 로그인 구성](07-developer-portal.md#관리자-포털-로그인-구성)).
* 선택 환경 변수: `PLATFORM_PREFIX`(기본 `aifp`), `PLATFORM_ENVIRONMENT`(기본 `dev`), `APIM_PUBLISHER_NAME`
* 필수 환경 변수가 없으면 `az bicep build-params`가 BCP427 오류로 중단된다.
* 비용 발생 옵션 `enableGpu`, `deployFoundryModel`의 기본값은 `false`다.
* 주소 계획 규칙

| 항목 | 예제 값 | 규칙 |
|------|---------|------|
| VNet | `10.40.0.0/16` | 기존 네트워크와 겹치지 않음 |
| AKS subnet | `10.40.0.0/22` | 노드와 내부 LB 주소 수용 |
| Private Endpoint subnet | `10.40.4.0/24` | 다른 subnet과 겹치지 않음 |
| APIM subnet | `10.40.5.0/24` | 최소 /27, 권장 /24, APIM 전용, `Microsoft.Web/serverFarms` 위임 |
| 서빙 내부 IP | `10.40.3.250` | AKS subnet의 사용 가능 주소, 노드 할당 구간과 떨어진 상단 주소 |
| AKS Pod CIDR | `10.244.0.0/16`(`main.bicep` 기본값) | CNI Overlay 전용 주소. VNet, 연결된 네트워크, Service CIDR과 겹치지 않음 |
| AKS Service CIDR | `10.0.0.0/16`(`main.bicep` 기본값) | VNet, 연결된 네트워크, Pod CIDR과 겹치지 않음 |
| AKS DNS 서비스 IP | `10.0.0.10`(`main.bicep` 기본값) | Service CIDR 내부 주소 |

* Azure는 subnet마다 첫 주소 4개와 마지막 주소 1개를 예약한다.
  `network.bicep`은 서빙 IP가 이 범위를 벗어나면 배포 시점에 `fail()`로 중단한다.

## 정적 검증

```bash
export AZURE_LOCATION=<리전> PRIVATE_SERVING_HOSTNAME=<호스트 이름> APIM_PUBLISHER_EMAIL=<이메일>
export AKS_ADMIN_GROUP_OBJECT_ID=<그룹 object ID> MODEL_DEVELOPER_GROUP_OBJECT_ID=<그룹 object ID>
az bicep build --file infra/main.bicep --stdout > /dev/null
az bicep build-params --file infra/parameters/example.bicepparam --stdout > /dev/null
uv run python -m pytest tests --ignore=tests/live -q
```

* 예상 결과: 두 build 명령 exit 0, 정적 테스트 통과. [live 검증](09-validation.md)은 실행하지 않는다.

## IaC 보안 검사

* Checkov는 오프라인으로 실행하고 결과를 업로드하지 않는다.
* Checkov의 Bicep 파서는 `func`, 람다, `fail()`, `parseCidr()`, nullable output, 여러 줄 함수 인수를 해석하지 못해
  `main.bicep`, `network.bicep`, `foundry.bicep`, `apim.bicep`을 건너뛴다.
  컴파일된 ARM을 배포 단위 파일로 펼쳐 ARM 검사로 전체 리소스를 확인한다.

```bash
scan_dir="$(mktemp -d)"
az bicep build --file infra/main.bicep --outfile "$scan_dir/main.json"
uv run python -m scripts.flatten_arm "$scan_dir/main.json" --output-dir "$scan_dir/arm"
uv run checkov -d "$scan_dir/arm" --framework arm --skip-download --skip-results-upload --compact
uv run checkov -d infra --framework bicep --skip-download --skip-results-upload --compact
rm -rf "$scan_dir"
```

* 기준 결과(Checkov 3.4.14): ARM 74개 리소스 중 통과 97건, 실패 15건. Bicep 통과 23건, 실패 15건, 파싱 제외 4개 파일
  * 06 모델 API 단계에서 APIM 리소스 8개가 추가되었고 `apim.bicep`이 Bicep 파싱 제외로 바뀌었다.
    추가 리소스에 해당하는 Checkov 검사는 없으며 APIM 리소스는 ARM 검사에서 그대로 확인한다. ARM 통과·실패 건수는 변하지 않았다.
  * 07 개발자 포털 단계에서 Product 그룹 연결과 포털 로그인 설정 2개가 추가되었다. 해당 Checkov 검사는 없고 통과·실패 건수는 변하지 않았다.
  * 10 운영 단계에서 Azure Monitor 작업 영역, 데이터 수집 엔드포인트·규칙·연결, AKS 진단 설정, 경고 리소스 14개가 추가되었다.
    해당 Checkov 검사는 없고 통과·실패 건수는 변하지 않았다. `alerts.bicep`은 Bicep 검사에서 그대로 해석된다.
  * 검증 프로필(`operatorIpRanges`)로 ACR·Storage·Key Vault 공용 접근과 AKS API 서버 형태가 조건식이 되었다.
    검사기가 조건식을 평가하지 못해 결과가 다음과 같이 바뀌었다. 기본값 동작은 `tests/test_infra_contract.py`가 확인한다.
    * ARM: CKV_AZURE_139·CKV_AZURE_189는 통과에서 실패(오탐)로 바뀌고 CKV_AZURE_6은 보고되지 않는다.
    * Bicep: CKV_AZURE_139는 통과에서 실패(오탐)로 바뀌고 CKV_AZURE_189는 보고되지 않는다.
  * 검증 프로필의 Storage·Key Vault 공용 접근을 IP 규칙에서 네트워크 보안 경계(경계, 프로필, inbound 규칙, 리소스 연결)로 바꾸었다.
    해당 Checkov 검사는 없고 통과·실패 건수는 변하지 않았다.
* 실패 항목은 일괄 suppress하지 않고 아래와 같이 개별 판단한다.

| 검사 | 대상 | 판단 | 근거 |
|------|------|------|------|
| CKV_AZURE_174 | APIM 공개 접근 | 의도된 예외 | 승인 설계상 gateway와 개발자 포털은 공개한다. API 호출은 Entra 토큰과 구독 키를 모두 요구하고 backend는 사설이다. |
| CKV_AZURE_36 | Storage 신뢰 서비스 우회 | 의도된 예외 | `bypass: None`이 검사 기준보다 엄격하다. 모든 데이터 접근은 Private Endpoint와 Entra 인증으로 한정한다. |
| CKV_AZURE_206 | Storage 복제 | 오탐 | 기본값은 `Standard_ZRS`다. 검사기가 모듈 매개변수 값을 해석하지 못한다. `Standard_LRS`는 가용 영역이 없는 리전용 선택지다. |
| CKV_AZURE_43 | Storage 이름 규칙 | 오탐 | 이름은 소문자·숫자 3~8자 접두사와 `uniqueString`을 24자로 자른 값이다. 검사기가 식을 해석하지 못한다. |
| CKV_AZURE_166 | ACR 이미지 격리 | 미해결 | 격리 정책은 스캐너 연동 없이 켜면 모든 pull을 막는다. 현재는 digest 고정 이미지를 사용한다. Microsoft Defender for Containers 적용은 구독 보안 정책으로 결정한다. |
| CKV_AZURE_139 | ACR 공용 네트워크 | 오탐 | 기본값 `operatorIpRanges = []`이면 `publicNetworkAccess`는 `Disabled`다. 검사기가 조건식을 해석하지 못한다. 검증 프로필만 운영자 IP를 허용하고 기본 동작은 `Deny`다([09. 검증](09-validation.md)). |
| CKV_AZURE_189 | Key Vault 공용 네트워크 | 오탐 | 기본값 `operatorIpRanges = []`이면 `publicNetworkAccess`는 `Disabled`다. 검사기가 조건식을 해석하지 못한다. 검증 프로필은 `SecuredByPerimeter`로 두고 Enforced 네트워크 보안 경계가 운영자 IP만 허용한다. 리소스 IP 규칙은 없고 `bypass: None`, 기본 동작 `Deny`를 유지한다. |
| CKV_AZURE_172 | AKS 비밀 회전 | 오탐 | `enableSecretRotation: 'true'`를 설정했다. AKS 애드온 `config`는 문자열 맵인데 검사기는 boolean 값을 기대한다. |
| CKV_AZURE_8 | AKS 대시보드 비활성 | 오탐 | 검사기는 `kubeDashboard` 애드온 항목을 요구한다. AKS 대시보드 애드온은 제거되어 포털 Kubernetes 리소스 보기로 대체되었고, 템플릿은 대시보드를 설치하지 않는다. |
| CKV_AZURE_226 | AKS 임시 OS 디스크 | 오탐 | 검사기는 명시적 `osDiskType`만 확인한다. AKS는 VM 크기가 지원하고 임시 저장소가 128GiB 이상이며 OS 디스크 크기를 지정하지 않으면 임시 OS 디스크를 기본 사용한다. `Standard_D4ds_v5`는 150GiB다. system VM 크기를 바꾸면 관리 디스크로 바뀔 수 있다. |
| CKV_AZURE_6 | AKS API 허용 IP 범위 | 해당 없음 | 기본 private cluster에는 허용 IP 범위를 쓸 수 없고 API 서버는 사설 주소만 갖는다. 검증 프로필은 `operatorIpRanges`를 허용 IP 범위로 설정한다. 조건식이 된 뒤 ARM 검사에서 보고되지 않아 승인 목록에서 뺐다. Bicep 검사는 이전과 같이 실패로 보고한다. |
| CKV_AZURE_168 | 노드당 최대 Pod 수 | 오탐 | Bicep 검사에서 조건부 GPU 풀만 실패한다. `maxPods`는 110이며 ARM 검사는 통과한다. |
| CKV_AZURE_4 | AKS Azure Monitor 로깅 | 오탐 | 검사기는 `addonProfiles.omsagent` 애드온만 확인한다. Container Insights는 공식 AKS 템플릿과 같이 `azureMonitorProfile.containerInsights`와 데이터 수집 규칙 연결로 구성했다. 관리형 Prometheus와 `kube-audit-admin` 진단 로그도 켜져 있다([10. 운영](10-operations-and-cleanup.md)). |
| CKV_AZURE_227 | AKS 호스트 암호화 | 미해결 | 클러스터나 노드 풀 생성 시점에만 설정할 수 있다. `Microsoft.Compute/EncryptionAtHost` 기능 등록과 리전·VM 크기 지원이 필요하다. 첫 배포 전에 결정한다. |

* 스캐너가 검출하지 않은 설계상 결정
  * Log Analytics와 Application Insights는 공용 수집·조회를 허용하고 로컬 인증을 끈다. AMPLS는 VNet 전체의 Azure Monitor DNS를 바꾸므로 별도 결정으로 둔다.
  * Azure Monitor 작업 영역과 데이터 수집 엔드포인트도 같은 이유로 공용 수집을 허용한다. 수집 경로는 AKS 관리 ID 인증을 사용한다.
  * APIM v2는 TLS 암호 스위트 설정을 지원하지 않으므로 해당 속성을 설정하지 않는다.
  * Key Vault purge protection은 켜면 되돌릴 수 없다. 삭제한 Vault 이름은 보존 기간 90일 동안 재사용할 수 없다.

## 다음 단계

* [02. 플랫폼 부트스트랩](02-platform-bootstrap.md)에서 AKS, 노드 풀, KubeRay, Kueue와 Workload Identity를 구성한다.
