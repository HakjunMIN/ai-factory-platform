---
title: 02. 플랫폼 부트스트랩
description: 사설 AKS 클러스터, 학습·서빙 노드 풀 분리, KubeRay·Kueue AKS 관리형 확장, 격리 정책, 학습 큐와 상태 확인 절차
---

## 적용 범위

* 대상: 플랫폼 운영자(AKS 관리자 그룹 구성원)
* 범위
  * AKS 클러스터와 노드 풀: [aks.bicep](../../infra/modules/aks.bicep)
  * Workload Identity 페더레이션: [federation.bicep](../../infra/modules/federation.bicep)
  * KubeRay·Kueue: AKS 관리형 확장(`microsoft.kuberay`, `microsoft.kueue`), [aks.bicep](../../infra/modules/aks.bicep)에서 설치
  * 정책, 큐, 모니터링: [platform/](../../platform/)
  * 부트스트랩과 상태 확인: [bootstrap.sh](../../scripts/bootstrap.sh), [status.py](../../scripts/status.py)
* 현재 상태: 정적 검증을 완료했다. 검증 프로필 Azure 배포에서 Helm 설치 operator를 관리형 확장으로 전환하고 부트스트랩, 학습 큐, GPU 노드 확장까지 다시 실행했다(아래 [Azure live 검증 결과](#azure-live-검증-결과)).
  * Helm으로 KubeRay·Kueue를 설치하던 이전 구성은 `oss-oriented` 브랜치와 `oss-oriented-v1` 태그에 보존했다.
* 선행 조건: [01. 사전 준비](01-prerequisites.md)의 도구, 권한, 네트워크 연결, 정적 검증

## 구성 요약

### 클러스터

| 항목 | 설정 | 목적 |
|------|------|------|
| 티어 | AKS Standard | 업타임 SLA |
| API 서버 | Private cluster, 공용 FQDN 없음, system Private DNS 영역 | 관리 평면 비공개 |
| 인증·인가 | Microsoft Entra ID, Azure RBAC, 로컬 계정 비활성 | 정적 자격 증명 제거 |
| Workload Identity | OIDC issuer, Workload Identity 활성 | Pod별 관리 ID 사용 |
| 네트워크 | Azure CNI Overlay, Cilium 데이터 플레인·네트워크 정책 | Pod 주소와 VNet 주소 분리, NetworkPolicy 적용 |
| 자동 업그레이드 | Kubernetes `patch`, 노드 OS `NodeImage` | 보안 패치 적용 |
| 애드온 | Key Vault Secrets Store CSI(회전 활성), Azure Policy | 인증서·비밀 연동, 정책 감사 |
| 인그레스 | 관리형 Gateway API, App Routing Istio, 기본 NGINX ingress 미생성 | [05. 사설 HTTPS 모델 서빙](05-serving.md)의 서빙 게이트웨이 |
| 관측 | 관리형 Prometheus(Azure Monitor 작업 영역), Container Insights(로그·이벤트), `kube-audit-admin` 진단 로그 | 지표·로그·감사 수집([10. 운영과 정리](10-operations-and-cleanup.md)) |

* `kubernetesVersion`을 비우면 AKS 기본 버전을 사용한다. KubeRay·Kueue 관리형 확장은 Kubernetes 1.34 이상이 필요하다(ValidatingAdmissionPolicy는 1.30 이상).
* AKS API 버전은 `2026-08-01`이다. Bicep CLI 0.49.2 이상이 필요하다.

### 노드 풀

| 풀 | 모드 | OS | 기본 VM | 노드 수 | label | taint | 배치 대상 |
|------|------|------|------|------|------|------|------|
| `systempool` | System | AzureLinux | `Standard_D4ds_v5` | `systemMinCount`(2)~3 | 없음 | `CriticalAddonsOnly=true:NoSchedule` | AKS 시스템 구성 요소 |
| `cpupool` | User | AzureLinux | `Standard_D8ds_v5` | 1~`cpuMaxCount`(3) | `workload=cpu` | 없음 | Operator, Ray head, 작업 submitter |
| `trainpool` | User | Ubuntu | `Standard_NC24ads_A100_v4` | 0~`trainMaxCount`(4) | `workload=training` | `workload=training:NoSchedule` | 학습 Ray GPU worker |
| `servepool` | User | Ubuntu | `Standard_NC24ads_A100_v4` | `serveMinCount`(1)~`serveMaxCount`(2) | `workload=serving` | `workload=serving:NoSchedule` | 서빙 RayService |

* GPU 풀은 `enableGpu=true`일 때만 생성한다. 기본값은 `false`다.
* 학습 풀은 유휴 시 0노드까지 축소된다. 작업이 끝나도 노드가 해제될 때까지 비용이 발생할 수 있다. 서빙 풀은 정규 가격 구성에서 최소 1노드, 검증 프로필에서 최소 0노드다.
* `gpuPriority=Spot`([검증 프로필](09-validation.md#검증-프로필))이면 학습·서빙 풀을 Spot VM으로 만든다.
  * 축출 정책 `Delete`, 최대 가격 `-1`(정규 가격 이하에서 축출하지 않음). 정규 가격으로 대체하는 풀은 만들지 않는다.
  * AKS가 Spot 노드에 `kubernetes.azure.com/scalesetpriority=spot:NoSchedule` taint를 자동으로 붙인다.
    GPU 작업 템플릿과 `training-gpu` flavor는 이 toleration을 항상 포함한다. 정규 가격 풀에는 이 taint가 없으므로 영향이 없다.
  * Spot VM은 Azure가 용량을 회수하면 언제든 축출된다. 우선순위, 축출 정책, 최대 가격은 노드 풀 생성 후 바꿀 수 없다.
* 학습 풀과 서빙 풀은 label과 taint 값이 서로 다르다. 한 풀의 toleration으로 다른 풀에 배치되지 않는다.
* 같은 클러스터의 노드 풀 작업 충돌을 피하기 위해 `cpupool` → `trainpool` → `servepool` 순서로 생성한다.

### 관리형 GPU

* GPU 풀은 `gpuProfile.driver: Install`, `gpuProfile.nvidia.managementMode: Managed`를 사용한다.
* AKS가 NVIDIA 드라이버, device plugin, DCGM exporter를 설치하고 업그레이드한다. 별도 GPU Operator를 설치하지 않는다.
* 두 설정은 노드 풀 생성 후 변경할 수 없다. 변경하려면 새 노드 풀을 만들고 workload를 이전한다.
* GPU 풀 업그레이드는 `maxSurge: 0`, `maxUnavailable: 1`이다. 추가 GPU quota 없이 1노드씩 교체한다. 업그레이드 중 가용 GPU가 1개 줄어든다.
* Spot GPU 풀(`gpuPriority: Spot`)은 `upgradeSettings`를 지정하지 않는다. AKS는 Spot 풀의 `maxUnavailable`을 거부하고 Spot 풀 업그레이드에 surge 노드를 쓰지 않는다([공식 문서](https://learn.microsoft.com/azure/aks/spot-node-pool#upgrade-a-spot-node-pool)).

### KubeRay·Kueue 관리형 확장

| 확장 이름 | 확장 유형 | namespace | 검증 버전 | 주요 Deployment |
|------|------|------|------|------|
| `kuberay` | `microsoft.kuberay` | `kuberay-system` | `1.7.0-aks.0.1.3` | `kuberay-operator` |
| `aks-kueue` | `microsoft.kueue` | `kueue-system` | `0.19.10-aks.0.9.5` | `kueue-controller-manager`, `kueue-extension` |

* 근거 문서: [KubeRay 확장 개요](https://learn.microsoft.com/azure/aks/kuberay-overview), [관리형 Kueue 확장 개요](https://learn.microsoft.com/azure/aks/managed-kueue-extension-overview)
* Bicep 리소스는 `Microsoft.KubernetesConfiguration/extensions@2024-11-01`, cluster scope, release train `preview`, `autoUpgradeMinorVersion: true`다. 버전은 고정하지 않는다.
* 두 확장은 모든 노드 풀(`cpupool`, `trainpool`, `servepool`) 뒤에 만든다. GPU 풀을 만들지 않는 배포(`enableGpu=false`)에서도 `cpupool` 뒤에 만든다. Kueue 확장은 KubeRay 확장 뒤에 만든다. 노드 풀 작업과 확장 설치가 겹치지 않게 하기 위해서다.
* 제약
  * 미리 보기 기능이다. SLA가 없고 운영 환경 사용은 권장되지 않는다.
  * Kubernetes 1.34 이상, 관리 ID 클러스터, `Microsoft.KubernetesConfiguration` 공급자 등록, Azure CLI `k8s-extension` 1.9.3 이상이 필요하다.
  * Kueue 확장 이름은 `aks-kueue`, namespace는 `kueue-system`으로 고정이다. 클러스터당 하나만 설치할 수 있다.
  * Kueue 구성은 확장이 관리한다. 사용자 values 파일이 없으며 `waitForPodsReady`(기본 활성), `manageJobsWithoutQueueName` 등 Configuration을 바꿀 수 없다([운영 조정](#운영-조정)).
  * KubeRay operator는 namespace 제한 없이 모든 namespace를 감시한다. 이전 Helm 구성은 `model-training`, `model-serving`만 감시했다.
    RayCluster·RayJob·RayService 생성 권한은 Kubernetes RBAC로 계속 제한한다([권한 모델](#권한-모델)).
* 확장이 만드는 객체. 이름이 예약되어 있으며 수정하지 않는다. `kueue-extension-managed-object-guard` ValidatingAdmissionPolicy가 변경을 막는다.
  * ResourceFlavor `aks-cpu`. 클러스터 GPU 하드웨어에 맞춘 GPU flavor도 만들 수 있다.
  * WorkloadPriorityClass `aks-low-priority`(100), `aks-medium-priority`(500), `aks-high-priority`(1000)
  * ProvisioningRequestConfig `aks-provisioning-config`, AdmissionCheck `aks-provisioning-check`, Topology `aks-default`
* 플랫폼은 확장 객체를 쓰지 않고 자체 ResourceFlavor `training-cpu`, `training-gpu`와 큐를 적용한다([학습 큐](#학습-큐)).
* 확장을 제거하면 Kueue CRD와 모든 Kueue 객체가 삭제된다. 재설치 후 `bootstrap.sh`를 다시 실행해 큐를 복원한다.

### Identity

| namespace | service account | 관리 ID | Azure 권한 |
|------|------|------|------|
| `model-training` | `train-workload` | 학습 ID | `datasets`, `artifacts`, `models` 컨테이너 Storage Blob Data Contributor |
| `model-serving` | `serve-workload` | 서빙 ID | `models` 컨테이너 Storage Blob Data Reader |
| `platform-gateway` | `gateway-tls` | TLS ID | Key Vault Secrets User |
| 노드(kubelet) | 해당 없음 | kubelet ID | ACR AcrPull |

* 관리 ID 생성([identity.bicep](../../infra/modules/identity.bicep))과 federated credential 생성(`federation.bicep`)을 분리했다. AKS OIDC issuer가 생긴 뒤 credential을 만들기 때문에 순환 의존이 없다.
* Federated credential subject는 `system:serviceaccount:<namespace>:<service account>` 고정 문자열이다.
* Service account는 `automountServiceAccountToken: false`다. Workload Identity가 필요한 Pod는 다음 두 항목을 설정한다.
  * `serviceAccountName`: 위 표의 service account
  * Pod label `azure.workload.identity/use: "true"`

## 권한 모델

### Entra 그룹

| 그룹 | 환경 변수 | Azure 역할 | Kubernetes 권한 |
|------|------|------|------|
| AKS 관리자 | `AKS_ADMIN_GROUP_OBJECT_ID` | Azure Kubernetes Service Cluster User Role, AKS 관리자 그룹 지정 | cluster-admin |
| 모델 개발자 | `MODEL_DEVELOPER_GROUP_OBJECT_ID` | Azure Kubernetes Service Cluster User Role | namespace Role `model-developer` |

* [Cluster User Role](https://learn.microsoft.com/azure/role-based-access-control/built-in-roles/containers#azure-kubernetes-service-cluster-user-role)은 kubeconfig 발급에 쓰며 관리형 확장 조회 권한은 포함하지 않는다. 클러스터 내부 권한은 Kubernetes RBAC로 정한다.
* 배포자와 부트스트랩 실행자가 다르면 실행자가 AKS 범위에서 두 확장을 읽을 수 있는지 확인한다. 필요한 경우 Reader 등 `Microsoft.KubernetesConfiguration/extensions/read`를 포함한 역할을 별도로 부여한다.
* 모델 개발자에게 Azure RBAC Writer 역할을 주지 않는다. Writer는 Pod와 Job 생성을 허용해 Kueue 큐를 우회할 수 있다.
* Kubernetes RoleBinding은 Entra 그룹 object ID를 `Group` subject로 직접 지정한다.

### 모델 개발자 권한

| namespace | 허용 | 불허 |
|------|------|------|
| `model-training` | RayJob 생성·삭제·조회, RayCluster·Pod·로그·Service·Event·Job 조회, port-forward, ConfigMap 관리, Kueue Workload·LocalQueue 조회 | Pod·Job·RayCluster 직접 생성, RayJob 수정, exec, Secret 조회, Kueue 객체 변경 |
| `model-serving` | RayService 생성·수정·삭제·조회, RayCluster·Pod·로그·Service·Event·HTTPRoute 조회, port-forward | RayJob 생성, Pod 직접 생성, exec, Secret 조회 |

## 격리 정책

### 정책 구성

| 파일 | 내용 |
|------|------|
| [namespaces.yaml](../../platform/policies/namespaces.yaml) | `model-training`, `model-serving`, `platform-gateway`. Pod Security Admission `baseline` 강제·`restricted` 경고. `kuberay-system`, `kueue-system`은 확장이 소유 |
| [rbac.yaml](../../platform/policies/rbac.yaml) | 모델 개발자 Role, RoleBinding |
| [quotas.yaml](../../platform/policies/quotas.yaml) | namespace별 GPU 요청 상한, 기본 요청량(100m CPU, 128Mi 메모리) |
| [network-policies.yaml](../../platform/policies/network-policies.yaml) | 기본 ingress 차단, 같은 namespace·KubeRay operator 허용, 서빙은 `platform-gateway`의 TCP 8000 허용 |
| [admission.yaml](../../platform/policies/admission.yaml) | ValidatingAdmissionPolicy 2종 |

* Egress는 제한하지 않는다. 학습·서빙 Pod는 Storage, ACR, 모델 저장소에 접근해야 한다.

### ValidatingAdmissionPolicy

* RBAC는 RayJob 생성 권한을 줄 수 있지만 RayJob 안의 nodeSelector, toleration 값을 제한하지 못한다. 학습 작업이 서빙 풀을 지정하는 변조를 API 서버에서 거부한다.
* 두 정책 모두 `failurePolicy: Fail`, 바인딩 `validationActions: [Deny]`다.

| 정책 | 대상 | 거부 조건 |
|------|------|------|
| `ai-platform-pod-placement` | `model-training`, `model-serving`의 Pod CREATE | nodeSelector `workload`가 해당 namespace 풀 또는 `cpu`가 아님, 반대 풀 toleration, `nodeName` 지정, 전체 또는 `workload` 키 와일드카드 toleration |
| `ai-platform-rayjob-queue` | `model-training`의 RayJob CREATE·UPDATE | queue label 누락 또는 `training` 외 값, `rayClusterSpec` 없음(`clusterSelector` 재사용), K8sJobMode에서 `submitterPodTemplate` 없음, head·worker·submitter의 nodeSelector가 `cpu`·`training`이 아님, `nodeName` 지정, 와일드카드 또는 서빙 toleration |

* Kueue는 작업을 승인할 때 RayJob을 UPDATE해 flavor의 nodeSelector와 toleration을 주입한다. 정책은 UPDATE도 검사하며, 로컬 검증에서 이 UPDATE가 통과함을 확인했다.
* Pod 정책은 CREATE만 검사한다. 스케줄링 후 상태 갱신은 정책 대상이 아니다.

### GPU 상한 동기화

GPU 상한의 기준은 배포 outputs의 `trainMaxCount`, `serveMaxCount`(노드 풀 최대 노드 수)다.
부트스트랩이 이 값으로 namespace quota와 Kueue quota를 렌더링해 적용한다. 최대 노드 수를 바꾸면 재배포 후 부트스트랩을 다시 실행한다.

아래 값은 quota 상한이지 실행 중인 노드 수가 아니다. 기본 예제는 `enableGpu=false`로 GPU 풀을 생성하지 않는다.

| 위치 | 렌더링 값 | 기본 상한(4, 2) | 검증 프로필(2, 2) |
|------|------|------|------|
| [quotas.yaml](../../platform/policies/quotas.yaml) `requests.nvidia.com/gpu` | 학습 `trainMaxCount`, 서빙 `serveMaxCount` | 학습 4, 서빙 2 | 학습 2, 서빙 2 |
| [cluster-queues.yaml](../../platform/queues/cluster-queues.yaml) `training-gpu` | GPU `trainMaxCount`, CPU 20×`trainMaxCount`, 메모리 180Gi×`trainMaxCount` | GPU 4, CPU 80, 메모리 720Gi | GPU 2, CPU 40, 메모리 360Gi |

* 기준 VM은 노드당 A100 1개, vCPU 24, 메모리 220GiB다. Kueue CPU·메모리 quota는 노드 할당 가능량보다 작게 잡았다.
* 계산은 [bootstrap_values.py](../../scripts/bootstrap_values.py)의 `quota_values`다. 노드당 GPU 1개를 가정한다.
  노드당 GPU 수나 할당 가능량이 다른 VM 크기를 쓰면 `quota_values`와 `TRAINING_NODE_CPU`, `TRAINING_NODE_MEMORY_GI`를 함께 바꾼다.
* `test_gpu_quotas_follow_the_deployed_node_pool_ceilings`가 outputs 값별 렌더링 결과를,
  `test_bootstrap_renders_gpu_quotas_from_deployment_outputs`가 부트스트랩이 적용하는 quota를 검사한다.

## 학습 큐

| 객체 | 설정 |
|------|------|
| ResourceFlavor `training-cpu` | nodeLabel `workload=cpu` |
| ResourceFlavor `training-gpu` | nodeLabel `workload=training`, toleration `workload=training:NoSchedule`, `kubernetes.azure.com/scalesetpriority=spot:NoSchedule` |
| ClusterQueue `training` | `model-training` namespace 전용, `BestEffortFIFO`, 큐 내 선점 없음, cohort 없음 |
| LocalQueue `training` | `model-training` namespace |

* Flavor 순서는 `training-cpu` → `training-gpu`다. Ray head와 submitter는 CPU flavor, GPU worker는 GPU flavor에 배정된다.
* `training-cpu` quota: CPU 8, 메모리 32Gi, GPU 0
* Cohort가 없어 서빙 GPU를 학습 큐가 빌리지 않는다.
* Kueue는 queue label이 있는 작업만 관리한다. 관리형 구성의 `manageJobsWithoutQueueName`은 기본값 `false`다.
  * [관리형 Kueue](https://learn.microsoft.com/azure/aks/managed-kueue-extension-overview)는 RayJob, RayCluster, RayService 등을 포함한 지원 통합을 켠다. queue label이 없는 서빙 RayService와 Pod는 Kueue가 관리하지 않는다.
  * `model-training`에서 queue label이 없는 RayJob은 admission 정책이 거부한다.
* 확장의 `aks-cpu` flavor와 우선순위 클래스는 이 큐에서 쓰지 않는다.
* Kueue 승인은 quota 예약이다. GPU 노드 확보나 Azure vCPU quota를 보장하지 않는다.

### RayJob 작성 규칙

[03. 학습 샘플](03-training.md)은 다음 규칙을 따른다. 직접 작성하는 RayJob도 같은 규칙을 지켜야 정책을 통과한다.

* label `kueue.x-k8s.io/queue-name: training`
* `shutdownAfterJobFinishes: true`, `clusterSelector` 사용 금지
* head와 모든 worker group에 `rayStartParams: {}` 이상을 명시한다.
  Kueue webhook이 이 필드를 생략한 RayJob을 `null`로 직렬화하고, KubeRay CRD 스키마가 이를 거부한다(KubeRay 1.6.1에서 확인).
* head: nodeSelector `workload: cpu`
* GPU worker: nodeSelector `workload: training`, toleration `workload=training:NoSchedule`
  * Spot 학습 풀에서 실행하려면 toleration `kubernetes.azure.com/scalesetpriority=spot:NoSchedule`을 추가한다. 학습 샘플은 항상 포함한다.
* 기본 제출 방식(K8sJobMode): `submitterPodTemplate`에 nodeSelector `workload: cpu`
* `nodeName`, 와일드카드 toleration 사용 금지
* Storage 접근 Pod: `serviceAccountName: train-workload`, label `azure.workload.identity/use: "true"`

## 배포

> [!IMPORTANT]
> 배포는 비용이 발생한다. 승인 후 수행한다. `enableGpu=true`는 GPU quota와 비용 승인을 별도로 확인한 뒤 설정한다.

배포 전에 아래 두 설정 중 하나를 선택한다. [09. 사전 점검](09-validation.md#사전-점검)에서 사용한 `PARAMS`와 환경 변수 값을 유지한다.

* 기본: `PARAMS=infra/parameters/example.bicepparam`
* Spot: `PARAMS=infra/parameters/validation-spot.bicepparam` 및 [검증 프로필의 추가 환경 변수](09-validation.md#검증-프로필)

```bash
export AZURE_LOCATION='<리전>' PRIVATE_SERVING_HOSTNAME='<호스트 이름>' APIM_PUBLISHER_EMAIL='<이메일>'
export AKS_ADMIN_GROUP_OBJECT_ID='<AKS 관리자 그룹 object ID>'
export MODEL_DEVELOPER_GROUP_OBJECT_ID='<모델 개발자 그룹 object ID>'
export RESOURCE_GROUP='<리소스 그룹>' DEPLOYMENT=ai-platform

az deployment group what-if --resource-group "$RESOURCE_GROUP" --name "$DEPLOYMENT" \
  --parameters "$PARAMS"
az deployment group create --resource-group "$RESOURCE_GROUP" --name "$DEPLOYMENT" \
  --parameters "$PARAMS"

mkdir -p outputs
az deployment group show --resource-group "$RESOURCE_GROUP" --name "$DEPLOYMENT" \
  --query properties.outputs -o json > outputs/deployment.json
```

* `outputs/`는 `.gitignore` 대상이다. 배포 outputs를 커밋하지 않는다.
* 재배포 전 반드시 `what-if`를 확인한다.
  * 자동 확장 풀은 실제 노드 수가 템플릿 `count`와 다를 수 있다. `count` 차이가 표시되면 의도한 변경인지 확인한다.
  * VM 크기, OS SKU, OS 디스크 크기, 가용 영역, 관리형 GPU 설정은 노드 풀 생성 후 바꿀 수 없다. 새 노드 풀이 필요하다.
  * Encryption at host도 클러스터나 노드 풀 생성 시점에만 설정할 수 있다. [01. 사전 준비의 IaC 보안 검사](01-prerequisites.md#iac-보안-검사)를 참조한다.

## 부트스트랩

### 실행 조건

* VNet에 연결된 관리 호스트에서 실행한다. API 서버는 사설 주소만 갖는다.
  * [검증 프로필](09-validation.md#검증-프로필)은 `operatorIpRanges`에 포함된 운영자 PC에서 실행한다. API 서버는 공용 주소를 갖고 이 범위만 허용한다.
* 실행자는 AKS 관리자 그룹 구성원이고 `az login`을 완료한 상태다. `az k8s-extension show`에 필요한 [확장 조회 권한](#entra-그룹)과 [관리 호스트의 AKS DNS·443 연결](01-prerequisites.md#관리-호스트와-네트워크-연결)을 확인한다.
* 필요 도구: Azure CLI(`k8s-extension` 1.9.3 이상), kubectl, kubelogin, 프로젝트 `.venv`. Helm은 필요 없다.
* KubeRay·Kueue는 Bicep 배포에서 확장으로 설치된다. 부트스트랩은 설치하지 않고 확장 상태만 확인한다. operator 이미지는 `mcr.microsoft.com`에서 받는다.

### 실행

```bash
export MODEL_DEVELOPER_GROUP_OBJECT_ID=<모델 개발자 그룹 object ID>
PYTHON=.venv/bin/python scripts/bootstrap.sh outputs/deployment.json
```

### 처리 순서

1. outputs와 `MODEL_DEVELOPER_GROUP_OBJECT_ID`(GUID) 검증. 실패하면 Azure와 클러스터에 접근하지 않는다.
2. `az aks get-credentials`, `kubelogin convert-kubeconfig -l azurecli`
3. API 서버 `/readyz`와 ValidatingAdmissionPolicy API 확인
4. 확장 `kuberay` 확인: `az k8s-extension show`의 `provisioningState`가 `Succeeded`, `kuberay-operator` rollout(최대 10분), Ray CRD `Established`
5. 확장 `aks-kueue` 확인: `provisioningState` `Succeeded`, `kueue-controller-manager`·`kueue-extension` rollout(최대 10분), Kueue CRD `Established`
6. namespace 생성
7. service account와 RBAC를 outputs 값으로 렌더링해 적용
8. quota, NetworkPolicy, admission 정책 적용
9. ResourceFlavor, ClusterQueue, LocalQueue 적용. Kueue webhook 인증서 준비 지연에 대비해 10초 간격 6회 재시도
10. `clusterqueue/training`의 `Active` 조건 대기
11. 관리형 Prometheus CRD 확인 후 [ama-metrics-settings.yaml](../../platform/monitoring/ama-metrics-settings.yaml)과
    [metrics.yaml](../../platform/monitoring/metrics.yaml) 적용. DCGM GPU 지표, Ray PodMonitor, Kueue ServiceMonitor를 구성한다.

* 모든 kubectl 호출에 `--context`로 대상 클러스터를 지정한다. 실행 중 현재 context가 바뀌어도 다른 클러스터에 적용되지 않는다.
* 한 단계라도 실패하면 즉시 중단한다. 원인을 해결한 뒤 처음부터 다시 실행한다. 재실행은 안전하다.
* 확장이 `Succeeded`가 아니면 부트스트랩은 중단한다. `az k8s-extension show`의 상태 메시지를 확인하고 Bicep 배포를 다시 실행한다.
* Operator 버전은 확장이 정한다. `autoUpgradeMinorVersion: true`이므로 AKS가 부 버전을 자동 업그레이드한다.
* 검증 배포에서 `kuberay-operator`, `kueue-controller-manager`는 `cpupool`, `kueue-extension`은 `systempool`에 배치됐다. 배치는 확장이 정한다.

## 검증

### 설치 상태

```bash
export AKS_NAME=<AKS 이름>
kubectl --context "$AKS_NAME" get nodes -L workload,kubernetes.azure.com/agentpool
az k8s-extension list --resource-group "$RESOURCE_GROUP" --cluster-name "$AKS_NAME" --cluster-type managedClusters \
  --query "[].{name:name, type:extensionType, version:currentVersion, state:provisioningState}" -o table
kubectl --context "$AKS_NAME" -n kuberay-system rollout status deploy/kuberay-operator
kubectl --context "$AKS_NAME" -n kueue-system rollout status deploy/kueue-controller-manager
kubectl --context "$AKS_NAME" get resourceflavors
kubectl --context "$AKS_NAME" get clusterqueue training
kubectl --context "$AKS_NAME" get validatingadmissionpolicy \
  -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.typeChecking}{"\n"}{end}'
kubectl --context "$AKS_NAME" get podmonitors.azmonitoring.coreos.com,servicemonitors.azmonitoring.coreos.com -A
```

* 예상 결과: 두 확장 `Succeeded`, 두 operator rollout 완료, flavor `aks-cpu`·`training-cpu`·`training-gpu`, ClusterQueue `training` Active, 두 정책의 `typeChecking`은 `{}`(경고 없음),
  PodMonitor `ray-nodes` 2개와 ServiceMonitor `kueue-controller` 1개
* 수집 대상 상태와 지표 조회는 [10. 운영과 정리](10-operations-and-cleanup.md)에서 확인한다.

### 권한 격리

관리자 권한으로 모델 개발자 그룹을 가장해 확인한다.

```bash
G="$MODEL_DEVELOPER_GROUP_OBJECT_ID"
as_dev() { kubectl --context "$AKS_NAME" auth can-i "$@" --as=dev@example.com --as-group="$G"; }
as_dev create rayjobs.ray.io -n model-training
as_dev create pods -n model-training
as_dev create rayclusters.ray.io -n model-training
as_dev update workloads.kueue.x-k8s.io -n model-training
as_dev create rayservices.ray.io -n model-serving
as_dev create pods --subresource=exec -n model-training
as_dev create pods --subresource=portforward -n model-training
```

* 예상 결과: 순서대로 `yes`, `no`, `no`, `no`, `yes`, `no`, `yes`
* 하위 리소스는 `--subresource`로 지정한다. `pods/portforward` 형식은 다른 결과를 반환한다.

### 배치 격리

`--dry-run=server`는 객체를 만들지 않고 API 서버 admission까지 실행한다.

```bash
kubectl --context "$AKS_NAME" create --dry-run=server -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata:
  name: isolation-check
  namespace: model-training
spec:
  nodeSelector:
    workload: serving
  tolerations:
    - {key: workload, operator: Equal, value: serving, effect: NoSchedule}
  securityContext:
    runAsNonRoot: true
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: check
      image: mcr.microsoft.com/azurelinux/base/core:3.0
      securityContext:
        allowPrivilegeEscalation: false
        capabilities: {drop: [ALL]}
EOF
```

* `securityContext`는 Pod Security `restricted` 경고를 없애 정책 거부 메시지만 확인하기 위한 설정이다.

* 예상 결과

  ```text
  Error from server (Forbidden): error when creating "STDIN": pods "isolation-check" is forbidden: ValidatingAdmissionPolicy 'ai-platform-pod-placement' with binding 'ai-platform-pod-placement' denied request: Pods must set nodeSelector workload to their namespace pool (training or serving) or cpu.
  ```

```bash
kubectl --context "$AKS_NAME" create --dry-run=server -f - <<'EOF'
apiVersion: ray.io/v1
kind: RayJob
metadata:
  name: isolation-check
  namespace: model-training
spec:
  entrypoint: python -c "print(1)"
  shutdownAfterJobFinishes: true
  rayClusterSpec:
    headGroupSpec:
      rayStartParams: {}
      template:
        spec:
          nodeSelector: {workload: cpu}
          containers:
            - {name: ray-head, image: rayproject/ray:2.55.1}
EOF
```

* 예상 결과: `ValidatingAdmissionPolicy 'ai-platform-rayjob-queue' ... denied request: RayJobs must set label kueue.x-k8s.io/queue-name: training.`
* 이 RayJob은 `submitterPodTemplate`도 없다. 정책은 첫 번째로 실패한 규칙의 메시지만 반환하며, queue label 규칙이 첫 번째다.

### GPU 노드

GPU 풀을 배포한 경우에만 확인한다.

```bash
kubectl --context "$AKS_NAME" get nodes -l workload=serving \
  -o custom-columns='NAME:.metadata.name,GPU:.status.allocatable.nvidia\.com/gpu'
kubectl --context "$AKS_NAME" get pods -A -o wide | grep -i dcgm
```

* 정규 가격 GPU 활성화 시 초기 서빙 노드는 1대다. 검증 프로필은 최소 0대라 첫 RayService 배포 전에는 서빙 노드가 없어도 정상이다.
* GPU 노드가 준비된 뒤 노드당 GPU 할당 가능량 1과 DCGM exporter Pod 실행을 확인한다. 학습 풀은 작업이 없으면 0대까지 축소된다. [03. 학습 작업](03-training.md) 제출 후 학습 노드를 확인한다.

## 작업 상태 확인

```bash
.venv/bin/python -m scripts.status <RayJob 이름> -n model-training
.venv/bin/python -m scripts.status <RayJob 이름> -n model-training --json
```

* 출력 형식: `<namespace>/<RayJob>: <상태> (<상세>)`
* 조회 실패 시 exit code 2

| 상태 | 판정 기준 | 조치 |
|------|------|------|
| `queued` | Kueue Workload 없음, 또는 미승인이고 사유가 Inadmissible이 아님 | quota 사용량과 앞선 작업 확인 |
| `blocked` | Workload 비활성, 미승인 사유 Inadmissible(큐·flavor 설정으로 승인 불가), 또는 컨테이너 대기 사유가 이미지·설정 오류(`ImagePullBackOff`, `ErrImagePull`, `InvalidImageName`, `CreateContainerConfigError`, `CreateContainerError`, `CrashLoopBackOff`, `RunContainerError`) | 상세 메시지의 원인 수정 |
| `waiting-for-capacity` | 승인됐지만 Pod가 `Unschedulable` | GPU 노드 확장 대기. 지속되면 Azure vCPU quota와 autoscaler 이벤트 확인 |
| `starting` | 승인 후 Pod 초기화 중. 상세는 `jobDeploymentStatus` | 대기 |
| `running` | RayJob `jobStatus: RUNNING` | 로그 확인 |
| `succeeded` | RayJob `jobStatus: SUCCEEDED` | 산출물 확인 |
| `failed` | `jobStatus`가 `FAILED`·`STOPPED`, 또는 `jobDeploymentStatus`가 `Failed`·`ValidationFailed`·`Complete`(성공 아님) | 상세 메시지와 로그 확인 |

* 판정 우선순위는 표의 위에서 아래가 아니다. 종료 상태(`succeeded`, `failed`)를 먼저 판정하고, 이후 큐 → 차단 사유 → 용량 → 진행 순으로 판정한다.
* 차단 사유가 용량 부족보다 우선한다. head 이미지 오류와 GPU worker 대기가 함께 있으면 `blocked`다.
* `queued` 상세는 Kueue Workload 조건의 최근 메시지다. Kueue는 재시도마다 이 메시지를 덮어써 일부 pod set 사유만 남을 수 있다. 전체 사유는 이벤트로 확인한다.

  ```bash
  kubectl --context "$AKS_NAME" -n model-training get events \
    --field-selector involvedObject.kind=Workload --sort-by=.lastTimestamp
  ```

* Kueue 승인(`Admitted`)은 GPU 준비 완료가 아니다. CPU만으로 실행된 작업은 LLM 학습 성공으로 간주하지 않는다.

## 운영 조정

* `waitForPodsReady`는 켜져 있다. 확장의 Configuration에 해당 키가 없지만 Kueue v1beta2 Configuration은 이 기능을 기본으로 켠다([Kueue Configuration v1beta2](https://kueue.sigs.k8s.io/docs/reference/kueue-config.v1beta2/)).
  * 검증 배포에서 확인한 동작: Spot GPU 노드를 확보하지 못한 RayJob이 승인 후 30분(12:35:12 → 13:05:12 UTC)에 `Evicted`(`PodsReadyTimeout`)되고 suspend됐다. 60초 뒤 같은 ClusterQueue에 다시 승인되어 새 RayCluster로 재시작했다(`requeueState.count` 1).
  * 영향: GPU 확보가 30분을 넘으면 head Pod를 포함한 RayCluster가 다시 만들어진다. 작업은 실패하지 않으며 `scripts.status`는 `waiting-for-capacity`를 보고한다.
  * 관리형 확장은 Kueue Configuration 변경을 지원하지 않는다. Kueue 문서의 작업별 annotation `kueue.x-k8s.io/wait-for-pods-ready`(최대 2시간)는 이 저장소에서 사용하지 않았고 확인하지 않았다.
* Operator 버전은 확장의 자동 부 버전 업그레이드를 따른다. 업그레이드 후 [부트스트랩](#부트스트랩)과 [검증](#검증)을 다시 실행한다.
* `az k8s-extension update`로 버전을 고정하거나 자동 업그레이드를 끌 수 있다. 이 저장소는 Bicep에서 자동 업그레이드를 켠다.

## Helm 설치에서 관리형 확장으로 전환

Helm으로 KubeRay·Kueue를 설치한 기존 클러스터를 관리형 확장으로 바꾸는 절차다. 검증 배포에서 이 순서로 전환했다.

> [!IMPORTANT]
> 전환 중에는 Kueue가 없다. 실행 중이거나 대기 중인 RayJob이 없을 때 수행한다. 서빙 RayService는 중단되지 않지만 operator가 없는 동안 변경이 반영되지 않는다.

1. `kubectl config get-contexts "$AKS_NAME"`으로 대상 클러스터를 확인한다. `kubectl --context "$AKS_NAME" get rayjobs,workloads -A`에서 활성 작업이 없어야 한다.
2. 백업: Kueue 객체(ResourceFlavor, ClusterQueue, LocalQueue, Workload), Ray 객체(RayJob, RayService, RayCluster), CRD 목록, Helm values를 YAML로 저장한다. 백업에도 `kubectl --context "$AKS_NAME"`과 `helm --kube-context "$AKS_NAME"`을 사용한다.
3. Helm 제거

   ```bash
   helm --kube-context "$AKS_NAME" uninstall kuberay-operator -n kuberay-system
   helm --kube-context "$AKS_NAME" uninstall kueue -n kueue-system
   ```

   * KubeRay chart 제거는 Ray CRD와 RayJob·RayService를 남긴다. 관리형 확장이 같은 CRD를 이어받는다.
   * Kueue chart 제거는 Kueue CRD를 삭제한다. controller가 먼저 사라져 ClusterQueue, ResourceFlavor의 `kueue.x-k8s.io/resource-in-use` finalizer가 남고 CRD가 `Terminating`에서 멈출 수 있다.
     이때 남은 객체의 finalizer를 비운다.

     ```bash
     kubectl --context "$AKS_NAME" patch clusterqueue training --type=merge -p '{"metadata":{"finalizers":null}}'
     kubectl --context "$AKS_NAME" patch resourceflavor training-cpu training-gpu --type=merge -p '{"metadata":{"finalizers":null}}'
     ```

4. 다른 워크로드가 없는지 확인한 뒤 `kubectl --context "$AKS_NAME" delete namespace kuberay-system kueue-system`으로 삭제한다. 확장 설치 시 다시 생성된다.
5. 이전 Kueue 지표 수집 객체 삭제. 확장의 지표 서비스는 인증이 없어 token이 필요 없다.

   ```bash
   kubectl --context "$AKS_NAME" delete clusterrolebinding kueue-metrics-scraper
   kubectl --context "$AKS_NAME" -n platform-monitoring delete secret/kueue-metrics-scraper-token \
     serviceaccount/kueue-metrics-scraper role/ama-metrics-secrets-reader rolebinding/ama-metrics-secrets-reader
   ```

6. `what-if` 확인 후 Bicep 재배포. 확장 2개가 `Create`로 표시된다.
7. `bootstrap.sh` 실행. 큐와 ServiceMonitor가 다시 적용된다.
8. [검증](#검증)과 [09. 검증](09-validation.md)의 live 테스트 실행

* 이전 Helm Kueue 업그레이드는 AKS admissions enforcer와 MutatingWebhookConfiguration 필드 소유권이 충돌해 실패한 상태였다. 관리형 확장은 이 충돌이 없다.

## 검증 기록

### 정적 검증

* `pytest tests -q`: 74건 통과
* `az bicep build --file infra/main.bicep`: exit 0, 경고 없음
* Checkov 결과와 예외 판단: [01. 사전 준비의 IaC 보안 검사](01-prerequisites.md#iac-보안-검사)

### 로컬 kind 검증

Azure 비용 없이 Kubernetes API 서버 동작을 확인하기 위해 로컬 kind 클러스터에서 실행했다.
Helm으로 KubeRay 1.6.1, Kueue 0.17.1을 설치하던 이전 구성 기준이다. 관리형 확장은 AKS에서만 설치되므로 kind로 다시 검증하지 않았다.

* 환경: kind, Kubernetes v1.37.0, 4노드(control plane 1, `workload=cpu`·`training`·`serving` label을 부여한 worker 3, training·serving worker에는 같은 값의 taint 부여)
* `az`, `kubelogin`은 대체 스크립트로 바꾸고 나머지 `bootstrap.sh` 절차는 그대로 실행했다.

| 항목 | 결과 |
|------|------|
| 부트스트랩 | exit 0. 세 번째 재실행에서 변경 0건, `unchanged` 31건 |
| 정책 타입 검사 | 두 정책 `typeChecking` 경고 없음 |
| Admission | 단위 테스트의 정상·변조 RayJob과 Pod 21건을 `--dry-run=server`로 실행. 판정 21건 일치, 거부는 모두 의도한 정책 메시지 |
| 권한 | 위 권한 격리 명령의 예상 결과와 일치. 다른 그룹은 RayJob 생성 불가 |
| Kueue 승인 | 모델 개발자 권한으로 제출한 RayJob이 승인됨. head·submitter는 `training-cpu`, worker는 `training-gpu` 배정. 승인 시 UPDATE가 정책 통과 |
| 배치 | Operator와 Ray head가 `workload=cpu` 노드에 배치됨 |
| 상태 판정 | 실제 객체로 `blocked`(이미지 pull 실패, CrashLoopBackOff), `waiting-for-capacity`(`Insufficient nvidia.com/gpu`), `queued`(GPU quota 초과) 확인 |

* 검증 중 발견해 수정한 사항
  * admission 규칙에 `scope: Namespaced`를 명시했다. 생략하면 API 서버가 `*`로 채워 재실행마다 `configured`가 출력됐다.
  * RayJob 작성 규칙에 `rayStartParams` 명시를 추가했다.
* 로컬에서 확인할 수 없어 Azure 배포 후 확인할 항목
  * 사설 API 서버 접속, Entra 인증, kubelogin
  * Workload Identity 토큰 교환과 Storage·Key Vault 접근
  * 관리형 GPU 드라이버, device plugin, DCGM exporter
  * 관리형 Prometheus 단계(처리 순서 11). 10 운영 단계에서 추가했고 kind에는 `azmonitoring.coreos.com` CRD가 없어 이 단계에서 중단된다.
  * Cilium의 NetworkPolicy 적용
  * Cluster autoscaler의 GPU 노드 0 → N 확장

### Azure live 검증 결과

#### 관리형 확장 전환 전(Helm)

* 환경: [검증 프로필](09-validation.md#검증-프로필). AKS API 서버가 공용 엔드포인트와 IP 허용 목록이므로 사설 API 서버 접속은 확인하지 않았다. 전체 기록은 [09. Azure live 검증 기록](09-validation.md#azure-live-검증-기록)에 있다.
* `bootstrap.sh`: exit 0, 관리형 Prometheus CRD 확인과 수집 설정 적용 포함. 모든 Pod Running
  * Kueue ClusterQueue `training-gpu` CPU 40, 메모리 360Gi, GPU 2. `training-cpu` CPU 8, 메모리 32Gi(검증 프로필 `trainMaxCount` 2 기준)
* 확인한 항목
  * Entra 인증과 kubelogin(AKS 관리자 그룹 구성원)
  * Workload Identity 토큰 교환: 학습·export Pod의 Storage 읽기·쓰기, 서빙 Gateway의 Key Vault 인증서 동기화
  * 관리형 GPU 드라이버로 학습·export 실행. Cluster autoscaler의 Spot GPU 확장(학습 풀 0→2, 서빙 풀 0→1)과 유휴 후 축소
  * 관리형 Prometheus의 DCGM exporter·Kueue 지표 수집. Kueue ClusterQueue GPU quota·사용량 지표는 `enableClusterQueueResources` 설정을 추가한 뒤 수집됐다.
* 확인하지 않은 항목: 사설 API 서버 접속, Cilium NetworkPolicy 차단 동작

#### 관리형 확장 전환 후(2026-12-12 UTC)

* 전환: 11:37 UTC에 Kueue·Ray 객체와 CRD 목록, Helm values를 백업한 뒤 [전환 절차](#helm-설치에서-관리형-확장으로-전환) 순서로 Helm release를 지우고 Bicep으로 확장을 설치했다.
  * 설치된 확장: `kuberay` `1.7.0-aks.0.1.3`(이미지 `mcr.microsoft.com/oss/v2/kuberay/operator:v1.7.0-5`), `aks-kueue` `0.19.10-aks.0.9.5`(이미지 `mcr.microsoft.com/oss/v2/kueue/kueue:v0.19.10-1`). 둘 다 `Succeeded`, `autoUpgradeMinorVersion` True
* `bootstrap.sh`: exit 0. 확장 존재 확인 후 네임스페이스, 정책, 큐, 수집 설정을 적용했다. Helm을 호출하지 않는다.
* 격리 live 검사: 9 passed, 1 skipped(Foundry 공용망 검사, 위와 같은 이유)
* Kueue 승인: 학습 RayJob의 head·submitter가 `training-cpu`, worker가 `training-gpu`에 배정됐다. 관리형 Kueue 지표 `kueue_cluster_queue_nominal_quota`(`training-gpu` GPU 2)와 `resource_usage`가 수집됐다.
* `waitForPodsReady` 동작 확인: 확장 설정에 키가 없어도 30분 제한으로 동작했다.
  * Spot `SkuNotAvailable`로 학습 worker가 뜨지 못한 workload가 12:35:12 승인 후 13:05:12 UTC에 `PodsReadyTimeout`으로 evict됐다.
  * 60초 뒤 새 RayCluster로 다시 승인됐고 학습은 13:33:39 UTC에 `SUCCEEDED`로 끝났다.
  * 대기 중 `scripts.status`는 `waiting-for-capacity`를 출력했다.
* 확인하지 않은 항목: 사설 API 서버 접속, Cilium NetworkPolicy 차단 동작, `kueue.x-k8s.io/wait-for-pods-ready` 주석의 workload별 제한, 확장 자동 부 버전 업그레이드

## 다음 단계

* [03. 분산 LoRA 학습](03-training.md)에서 데이터 준비와 분산 LoRA 학습 RayJob을 제출한다. 샘플은 이 문서의 큐와 작성 규칙을 따른다.
