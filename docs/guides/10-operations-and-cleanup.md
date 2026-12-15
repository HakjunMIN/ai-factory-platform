---
title: 10. 운영과 정리
description: 관측 구성과 수집 상태 확인, 지표·로그 조회, 기본 알림, 실행 리소스와 데이터 정리, 데이터 보존과 전체 환경 삭제 절차
---

## 적용 범위

* 대상: 플랫폼 관리자, 운영 담당자
* 범위
  * 관측 구성과 수집 상태 확인
  * 지표(PromQL)와 로그(KQL) 조회
  * 기본 알림과 임계값 조정
  * RayJob, RayService, live 검사 잔여 API, 데이터 prefix 삭제: [cleanup.sh](../../scripts/cleanup.sh)
  * 데이터 보존 설정과 전체 환경 삭제
* 전제
  * [02. 배포](02-platform-bootstrap.md#배포) 완료, `outputs/deployment.json` 보유
  * 클러스터 명령은 VNet에 연결된 관리 호스트에서 `az aks get-credentials`, `kubelogin convert-kubeconfig -l azurecli` 실행 후 사용
    ([검증 프로필](09-validation.md#검증-프로필)은 `operatorIpRanges`에 포함된 운영자 PC)
* 알림 임계값은 초기값이며 SLO가 아니다. 측정 후 조정한다.

## 관측 구성

| 신호 | 수집 방식 | 저장 위치 | 정의 |
|------|------|------|------|
| Ray·vLLM, Kueue, GPU 지표 | AKS 관리형 Prometheus 추가 기능(`ama-metrics`) | Azure Monitor 작업 영역 `<namePrefix>-amw` | [monitoring.bicep](../../infra/modules/monitoring.bicep), [platform/monitoring](../../platform/monitoring) |
| 컨테이너 로그, Kubernetes 이벤트, Pod 목록 | Container Insights 데이터 수집 규칙 `MSCI-<지역>-<클러스터>`, 1분 간격 | Log Analytics `<namePrefix>-law`의 `ContainerLogV2`, `KubeEvents`, `KubePodInventory` | [monitoring.bicep](../../infra/modules/monitoring.bicep) |
| API 서버 감사 | AKS 진단 설정 `kube-audit-admin`, 리소스별 테이블 | `AKSAuditAdmin` | [aks.bicep](../../infra/modules/aks.bicep) |
| 모델 API 요청 | APIM 진단 → Application Insights `<namePrefix>-appi`(작업 영역 기반) | `AppRequests` | [apim.bicep](../../infra/modules/apim.bicep) |

* Log Analytics 보존 기간: 매개변수 `logRetentionInDays`, 기본 30일
* Container Insights는 네임스페이스 필터 없이 모든 네임스페이스를 수집한다.
* `kube-audit-admin`은 get, list 요청을 제외한 감사 기록이다.
* 모델 API 요청 기록
  * 샘플링 100%, 오류 항상 기록, W3C correlation
  * 헤더와 본문(프롬프트, 응답)은 기록하지 않는다.
* Foundry 리소스 진단 로그는 수집하지 않는다. Foundry 모델 호출과 토큰 수는 APIM 요청 기록과 Foundry 플랫폼 지표로 확인한다([Foundry 모델](#foundry-모델)).

### 지표 수집 대상

| 대상 | 리소스 | 네임스페이스 | 수집 경로 |
|------|------|------|------|
| Ray 노드(학습) | PodMonitor `ray-nodes` | `model-training` | Pod 포트 `metrics`(8080) |
| Ray 노드(서빙) | PodMonitor `ray-nodes` | `model-serving` | Pod 포트 `metrics`(8080) |
| Kueue controller | ServiceMonitor `kueue-controller` | `platform-monitoring` | 확장 지표 서비스 `kueue-controller-manager-metrics-service`의 HTTP `/metrics`(포트 `http`, 8080) |
| GPU | ConfigMap `ama-metrics-settings-configmap`의 `dcgmexporter = true` | `kube-system` | AKS가 설치한 DCGM exporter |

* NetworkPolicy는 Ray Pod의 8080 포트에 `ama-metrics` Pod만 허용한다.
* Kueue 확장은 `metrics-proxy` sidecar로 지표를 인증 없이 제공한다. 수집용 token, Secret, ClusterRoleBinding이 없다.
  클러스터 내부 Pod는 Kueue 지표(큐 이름, quota, 대기 수)를 읽을 수 있다. 민감 정보가 큐 이름에 들어가지 않게 한다.

### 수집 상태 확인

```bash
export AKS_NAME=<AKS 이름>
kubectl --context "$AKS_NAME" get podmonitors.azmonitoring.coreos.com,servicemonitors.azmonitoring.coreos.com -A
kubectl --context "$AKS_NAME" -n kube-system get pods | grep ama-metrics
```

* 예상 결과
  * PodMonitor `ray-nodes` 2개, ServiceMonitor `kueue-controller` 1개
  * `ama-metrics-*`, `ama-metrics-operator-targets-*`, `ama-metrics-ksm-*`, 노드별 `ama-metrics-node-*` Pod가 `Running`
* 수집 대상별 상태는 Prometheus 화면에서 확인한다. PodMonitor와 ServiceMonitor 대상은 `ama-metrics-node-*`가 아닌 replica Pod(`ama-metrics-<해시>-<해시>`)가 수집한다.

```bash
kubectl --context "$AKS_NAME" -n kube-system port-forward <ama-metrics replica Pod 이름> 9090
```

* `http://127.0.0.1:9090/targets`에서 `ray-nodes`, `kueue-controller` 대상의 마지막 수집 시각과 오류를 확인한다.
* Ray 대상은 RayJob 또는 RayService Pod가 실행 중일 때만 나타난다.
* 설정 오류 확인
  * `kubectl --context "$AKS_NAME" -n kube-system logs <ama-metrics-operator-targets Pod 이름> -c config-reader`
  * 같은 Pod의 `-c targetallocator`
* 근거: [관리형 Prometheus 문제 해결](https://learn.microsoft.com/azure/azure-monitor/containers/prometheus-metrics-troubleshoot)

## 지표 조회

* 조회 위치: Azure Monitor 작업 영역 `<namePrefix>-amw`의 Prometheus explorer
* 관리형 Prometheus는 모든 시계열에 `cluster` 레이블을 붙인다.
* Ray는 vLLM 지표를 OpenTelemetry로 기록하고, Prometheus로 내보낼 때 이름에 단위 `1`을 붙인다.
  * 예: vLLM `vllm:num_requests_waiting` → `ray_vllm_num_requests_waiting_1`
  * 히스토그램은 `_1_bucket`, `_1_sum`, `_1_count`, 카운터는 `_1_total`로 끝난다.
  * 모델은 `model_name` 레이블로 구분한다.
  * 확인 환경: Ray 2.55.1, vLLM 0.18.0. Ray 버전을 바꾸면 이름을 다시 확인한다.
* gauge(처리 중 요청, 대기 요청, KV 캐시 사용률)는 엔진이 요청을 처리하는 동안에만 시계열이 있다.
  * Ray는 수집할 때마다 gauge 값을 비우고, 엔진은 요청이 없으면 값을 다시 기록하지 않는다.
  * 지난 구간의 값은 `max_over_time`으로 조회한다.
* 히스토그램 p90은 버킷 경계 안에서 보간한 값이다.
  * 예: 엔진 대기열 시간의 첫 버킷 경계는 0.3초다. 모든 요청이 0.3초 안에 처리되면 p90은 0.27로 나온다.

### 서빙

| 목적 | PromQL |
|------|------|
| 첫 토큰 지연(TTFT) p90, 5분 | `histogram_quantile(0.9, sum by (le, model_name) (rate(ray_vllm_time_to_first_token_seconds_1_bucket[5m])))` |
| 토큰 간 지연 p90, 5분 | `histogram_quantile(0.9, sum by (le, model_name) (rate(ray_vllm_inter_token_latency_seconds_1_bucket[5m])))` |
| 엔진 대기열 시간 p90, 5분 | `histogram_quantile(0.9, sum by (le, model_name) (rate(ray_vllm_request_queue_time_seconds_1_bucket[5m])))` |
| 처리 중 요청, 최근 10분 최대 | `max by (model_name) (max_over_time(ray_vllm_num_requests_running_1[10m]))` |
| 대기 요청, 최근 10분 최대 | `max by (model_name) (max_over_time(ray_vllm_num_requests_waiting_1[10m]))` |
| KV 캐시 사용률(0~1), 최근 10분 최대 | `max by (model_name) (max_over_time(ray_vllm_kv_cache_usage_perc_1[10m]))` |
| 시간당 생성 토큰 | `sum by (model_name) (increase(ray_vllm_generation_tokens_1_total[1h]))` |
| 시간당 입력 토큰 | `sum by (model_name) (increase(ray_vllm_prompt_tokens_1_total[1h]))` |

* vLLM TTFT는 엔진에 요청이 도착한 시점부터 잰다. APIM과 Ray Serve 경유 시간을 포함한 지연은 [measure.py](../../samples/client/measure.py)로 확인한다([09. 지연 측정](09-validation.md#지연-측정)).

* 대기 요청이 계속 늘고 KV 캐시 사용률이 1에 가까우면 서빙 GPU 포화를 의심한다. 노드만 늘려도 처리량이 늘지는 않는다.
  * [RayService 템플릿](../../samples/serving/rayservice.yaml.tmpl)은 Ray Serve의 `min_replicas`·`max_replicas`와 GPU worker의 `replicas`·`minReplicas`·`maxReplicas`가 모두 1이다. 확장하려면 replica와 GPU worker 수를 함께 조정한다.
  * 기존·신규 revision이 동시에 쓸 GPU를 합산해 Azure vCPU quota와 `serveMaxCount`를 확인한다. 상한을 바꾸면 [02. 배포](02-platform-bootstrap.md#배포)와 부트스트랩으로 노드 풀과 namespace quota를 맞춘 뒤 [05. 서빙](05-serving.md) 절차를 따른다.
* 학습 GPU는 설계상 사용률이 100%에 가까우므로 서빙 포화는 대기 요청으로 판단한다.

### 학습 대기열

| 목적 | PromQL |
|------|------|
| 대기 workload | `sum by (cluster_queue, status) (kueue_pending_workloads)` |
| 실행 중 workload | `sum by (cluster_queue) (kueue_admitted_active_workloads)` |
| GPU 사용량 | `kueue_cluster_queue_resource_usage{resource="nvidia.com/gpu"}` |
| GPU quota | `kueue_cluster_queue_nominal_quota{resource="nvidia.com/gpu"}` |
| admission 대기 p90, 1시간 | `histogram_quantile(0.9, sum by (le, cluster_queue) (rate(kueue_admission_wait_time_seconds_bucket[1h])))` |

* GPU 사용량과 GPU quota 지표는 Kueue 설정 `metrics.enableClusterQueueResources: true`일 때만 수집된다. 관리형 Kueue 확장은 이 설정을 켠다.
  * `flavor` 레이블로 `training-gpu`와 `training-cpu`를 구분한다.
* `status`
  * `active`: admission 대기열에 있는 workload
  * `inadmissible`: admission을 시도했으나 실패했고, 클러스터 조건이 바뀔 때까지 재시도하지 않는 workload
* 대기 원인은 `kubectl --context "$AKS_NAME" -n model-training get workloads`와 `describe`의 조건 메시지로 확인한다([03. 학습](03-training.md)).

### GPU

| 지표 | 의미 |
|------|------|
| `DCGM_FI_DEV_GPU_UTIL` | GPU 사용률(%) |
| `DCGM_FI_DEV_FB_USED`, `DCGM_FI_DEV_FB_FREE` | GPU 메모리 사용량, 여유량(MiB) |
| `DCGM_FI_DEV_POWER_USAGE` | 전력(W) |
| `DCGM_FI_DEV_XID_ERRORS` | 마지막 XID 오류 코드. 0이 아니면 해당 노드 상태를 확인한다 |

### Foundry 모델

* Foundry 리소스의 플랫폼 지표로 조회한다. 진단 설정 없이 Azure Monitor에 기록된다.

| 지표 | 의미 | 주요 차원 |
|------|------|------|
| `ModelRequests` | 모델 호출 수 | `ModelDeploymentName`, `StatusCode`, `StreamType` |
| `ProcessedPromptTokens` | 입력 토큰 수 | `ModelDeploymentName` |
| `GeneratedTokens` | 생성 토큰 수 | `ModelDeploymentName` |
| `NormalizedTimeToFirstToken` | 토큰 수로 정규화한 첫 바이트 시간(ms) | `ModelDeploymentName`, `StreamType` |

```bash
az monitor metrics list --resource <Foundry 리소스 ID> --metric GeneratedTokens ProcessedPromptTokens \
  --aggregation Total --interval PT1H --offset 1d --filter "ModelDeploymentName eq '*'"
```

* 근거: [Microsoft.CognitiveServices/accounts 지표](https://learn.microsoft.com/azure/azure-monitor/reference/supported-metrics/microsoft-cognitiveservices-accounts-metrics)

## 로그 조회

* 조회 위치: Log Analytics `<namePrefix>-law`의 로그
* Application Insights가 작업 영역 기반이므로 모델 API 요청도 같은 작업 영역에서 조회한다.

### 학습·서빙 Pod 오류

```kusto
ContainerLogV2
| where TimeGenerated > ago(1h)
| where PodNamespace in ("model-training", "model-serving")
| where tostring(LogMessage) has_any ("Traceback", "ERROR", "CUDA out of memory")
| project TimeGenerated, PodNamespace, PodName, ContainerName, LogMessage
| order by TimeGenerated desc
```

### Kubernetes 경고 이벤트

```kusto
KubeEvents
| where TimeGenerated > ago(1h)
| where KubeEventType == "Warning"
| where Namespace in ("model-training", "model-serving", "kuberay-system", "kueue-system")
| project TimeGenerated, Namespace, ObjectKind, Name, Reason, Message, Count
| order by TimeGenerated desc
```

* GPU 노드 부족이나 배치 조건 불일치는 `Reason`이 `FailedScheduling`인 이벤트로 나타난다.

### 노드 확장 실패

* cluster autoscaler의 확장 실패는 `kube-system`의 ConfigMap `cluster-autoscaler-status`에 `FailedToScaleUpGroup` 경고로 기록된다. 위 경고 이벤트 쿼리의 네임스페이스 조건에는 나오지 않는다.
* 같은 실패가 반복되면 `Count`와 `LastSeen`만 바뀐 행이 다시 수집되고 `TimeGenerated`는 처음 수집 시각에 머문다. 반복 횟수와 마지막 실패 시각은 `max(Count)`, `max(LastSeen)`으로 구한다. 조회 기간도 `TimeGenerated` 기준이므로 오래 반복된 실패는 기간을 넉넉히 잡는다.

```kusto
KubeEvents
| where TimeGenerated > ago(1d)
| where Reason == "FailedToScaleUpGroup"
| summarize Failures = max(Count), FirstSeen = min(FirstSeen), LastSeen = max(LastSeen)
    by Pool = extract(@"aks-(\w+pool)-", 1, Message), Error = extract(@"ERROR CODE: (\w+)", 1, Message)
| order by LastSeen desc
```

* `Error`가 `SkuNotAvailable`이면 quota가 아니라 Spot 용량 부족이다. [01. 리전과 용량 확인](01-prerequisites.md#리전과-용량-확인)의 Spot Placement Score로 위치별 확보 가능성을 확인한다.

### Spot 노드 회수 이력

* Spot 회수 예고는 노드 이벤트 `SpotEvictionIncoming`, `PreemptScheduled`로 기록된다. 노드 이벤트는 `Namespace`가 비어 있어 위 경고 이벤트 쿼리에는 나오지 않는다.

```kusto
KubeEvents
| where TimeGenerated > ago(1d)
| where Reason in ("PreemptScheduled", "SpotEvictionIncoming")
| summarize First = min(TimeGenerated), Events = count() by Node = Name, Reason
| order by First asc
```

* 서빙 worker 교체 이력은 Pod 목록으로 확인한다. `Created`부터 `Running`까지가 노드 확보와 `prepare-model` 다운로드에 걸린 시간이다. `Running` 시각은 수집 간격(1분) 단위다.

```kusto
KubePodInventory
| where TimeGenerated > ago(1d)
| where Namespace == "model-serving" and Name has "gpu-workers" and isnotempty(Computer)
| summarize Created = min(PodCreationTimeStamp), Running = minif(TimeGenerated, PodStatus == "Running"),
    LastSeen = max(TimeGenerated) by Node = Computer, Pod = Name
| order by Created asc
```

### 학습·서빙 리소스 삭제 감사

```kusto
AKSAuditAdmin
| where TimeGenerated > ago(7d)
| where Verb == "delete"
| where tostring(ObjectRef.resource) in ("rayjobs", "rayservices", "workloads")
| project TimeGenerated, User = tostring(User.username), Namespace = tostring(ObjectRef.namespace),
    Name = tostring(ObjectRef.name), Resource = tostring(ObjectRef.resource), Code = toint(ResponseStatus.code)
| order by TimeGenerated desc
```

### 모델 API 요청

```kusto
AppRequests
| where TimeGenerated > ago(1h)
| where Url has "/ai/"
| summarize Requests = sum(ItemCount),
    ServerErrors = sumif(ItemCount, ResultCode startswith "5"),
    Throttled = sumif(ItemCount, ResultCode == "429"),
    P90DurationMs = percentile(DurationMs, 90)
    by bin(TimeGenerated, 5m)
| order by TimeGenerated asc
```

* `DurationMs`는 스트리밍 응답 전체 시간이다. 첫 토큰 지연은 vLLM 지표 또는 [measure.py](../../samples/client/measure.py)로 확인한다([09. 지연 측정](09-validation.md#지연-측정)).
* 사용자가 전달한 `correlation_id`(APIM `context.RequestId`)로 요청을 찾는다.
  * APIM은 이 값을 `Properties["Request Id"]`에 기록한다. `Properties["Subscription Name"]`은 호출자 구독 이름이다.
  * 수집 지연은 약 3분이다. 결과가 없으면 시각과 상태 코드로 범위를 좁힌다.

```kusto
AppRequests
| where TimeGenerated > ago(1d)
| where tostring(Properties["Request Id"]) == "<correlation_id>"
| project TimeGenerated, Name, ResultCode, DurationMs, OperationId, Caller = tostring(Properties["Subscription Name"])
```

## 기본 알림

* 정의: [alerts.bicep](../../infra/modules/alerts.bicep). 매개변수는 [main.bicep](../../infra/main.bicep)에 있다.
* 알림 수신: action group `<namePrefix>-platform-ag`
  * 메일 주소: `alertEmailReceivers`, 기본 빈 목록
  * 빈 목록이어도 발생한 알림은 Azure Monitor에 기록된다.

| 알림 | 조건 | 심각도 | 평가 | 매개변수(기본값) |
|------|------|------|------|------|
| `<namePrefix>-model-api-5xx` | APIM `Requests`, `GatewayResponseCode` 500~504 합계 초과 | 2 | 1분마다, 5분 창 | `alertServerErrorsPer5Minutes`(10) |
| `<namePrefix>-model-api-429` | APIM `Requests`, `GatewayResponseCode` 429 합계 초과 | 3 | 1분마다, 5분 창 | `alertThrottledPer5Minutes`(50) |
| `<namePrefix>-model-api-backend-latency` | APIM `BackendDuration` 평균 초과 | 3 | 5분마다, 15분 창 | `alertBackendDurationMs`(60000) |
| `ServingRequestsWaiting` | `max by (cluster, model_name) (ray_vllm_num_requests_waiting_1)` 초과 | 3 | 10분 지속 | `alertServingWaitingRequests`(10) |
| `TrainingWorkloadsPending` | `sum by (cluster, cluster_queue) (kueue_pending_workloads) > 0` | 3 | 지정 시간 지속 | `alertTrainingQueueMinutes`(60분) |
| 인증서 만료 | Key Vault `CertificateNearExpiry`, `CertificateExpired` 이벤트 | Sev2 | 이벤트 발생 시 | 없음 |

* 429는 APIM 호출자별 rate limit과 backend quota 응답을 함께 센다.
* `BackendDuration`은 스트리밍 생성 전체 시간이다. 첫 토큰 지연이 아니다.
* Prometheus 규칙 그룹 이름은 `<namePrefix>-platform-alerts`이고 1분마다 평가한다.
* 인증서 만료 알림
  * Event Grid 시스템 토픽 `<namePrefix>-kv-events`의 구독 `certificate-expiry`가 Azure Monitor 알림을 만든다.
  * `CertificateNearExpiry`는 만료 30일 전에 발생한다.
  * 서빙 인증서 갱신 절차: [05. 인증서 등록](05-serving.md#인증서-등록)

### 임계값 조정

* 매개변수 파일에 값을 추가하고 what-if 확인 후 재배포한다([02. 배포](02-platform-bootstrap.md#배포)).

```bicep
param alertEmailReceivers = ['platform-oncall@example.com']
param alertThrottledPer5Minutes = 100
```

* 조정 근거는 [09. 지연 측정](09-validation.md#지연-측정) 결과와 위 지표 조회 결과로 남긴다.

## 정리

* 대상: 이름을 지정한 리소스 1개
  * RayJob, RayService
  * 중단된 게이트웨이 live 검사가 남긴 APIM API, backend, 구독(`ai-live-<8자리 16진수>`)
  * 데이터 prefix 1개([데이터 삭제](#데이터-삭제))
* 네임스페이스, 리소스 그룹, 구독을 대상으로 하는 삭제는 없다.

| 형식 | 삭제 대상 | 거부 조건 |
|------|------|------|
| `scripts/cleanup.sh <outputs> rayjob <이름> [--dry-run]` | `model-training`의 RayJob | context 불일치, 리소스 없음, 플랫폼 레이블 없음 |
| `scripts/cleanup.sh <outputs> rayservice <이름> [--dry-run]` | `model-serving`의 RayService | 카탈로그에 공개된 AKS 모델 있음, context 불일치, 리소스 없음, 플랫폼 레이블 없음 |
| `scripts/cleanup.sh <outputs> apim-live-test <접미사> [--dry-run]` | `ai-live-<접미사>` API, backend, 구독 | 해당 리소스 없음, APIM 조회 실패 |
| `scripts/cleanup.sh <outputs> data <컨테이너>/<prefix> --delete-data --confirm <컨테이너>/<prefix>` | prefix 아래 blob | [데이터 삭제](#데이터-삭제) 참조 |

* 플랫폼 레이블: `app.kubernetes.io/part-of: ai-platform`. 저장소의 모든 RayJob, RayService 템플릿에 있다.
* 이름, 접미사, prefix 형식이 맞지 않으면 Azure나 클러스터를 호출하기 전에 종료 코드 2로 끝난다.
* 클러스터 대상은 AKS 이름과 같은 기존 kube context만 사용한다.
  * context의 API 서버가 outputs의 AKS와 일치해야 실행한다.
  * 자격 증명을 가져오거나 context를 바꾸지 않는다. 먼저 `az aks get-credentials`와 kubelogin 변환을 실행한다.
* `--models`의 기본값은 [config/models.json](../../config/models.json)이다. 공개 여부 판단에 사용한다.
* 종료 코드: 0 삭제 완료 또는 `--dry-run` 계획 출력, 1 거부 또는 삭제 실패, 2 입력 오류

```bash
RUN_ID=<run id>
scripts/cleanup.sh outputs/deployment.json rayjob "$RUN_ID" --dry-run
scripts/cleanup.sh outputs/deployment.json rayjob "$RUN_ID"
```

* `--dry-run` 출력 형식: `would run: kubectl delete rayjob <이름> --namespace model-training --context <AKS 이름> --wait=false`
  * `--wait=false`: 삭제 요청만 보내고 finalizer 처리를 기다리지 않는다.
* 실제 삭제 출력 형식: `deleted: <실행한 명령>`
* 거부 출력 형식: `cleanup refused: <사유>`
* AKS 모델이 공개 중이면 RayService를 삭제하지 않는다. 카탈로그에서 공개를 해제하고 정책을 다시 적용한 뒤 삭제한다([07. 공개 해제와 revision 변경](07-developer-portal.md#공개-해제와-revision-변경)).

## 데이터 삭제

* 허용 prefix

| 컨테이너 | prefix 형식 | 예 |
|------|------|------|
| `datasets` | `<데이터셋>/<revision>` | `datasets/viggo/<revision>` |
| `artifacts` | `training/<실행>`, `evaluation/<실행>` | `artifacts/training/run-1` |
| `models` | `serving/<revision>` | `models/serving/exp-1` |

* 컨테이너 전체, 상위 prefix, 와일드카드는 거부한다.
* `--delete-data`와, 대상과 정확히 같은 `--confirm` 값이 모두 있어야 삭제한다.
* 거부 조건
  * prefix 아래 blob이 없음
  * 카탈로그에 공개된 서빙 revision
  * RayService가 `ai-platform.io/serving-revision` 레이블로 사용 중인 revision
  * 같은 레이블의 Pod가 `model-serving`에 남아 있는 revision. upgrade 중에는 RayService 레이블이 새 revision을 가리키지만 이전 cluster Pod가 계속 응답한다.
* 권한: Storage Blob Data Contributor 이상. 삭제는 `az storage blob delete-batch --auth-mode login`으로 실행한다.

```bash
T=artifacts/training/run-1
scripts/cleanup.sh outputs/deployment.json data "$T" --delete-data --confirm "$T" --dry-run
scripts/cleanup.sh outputs/deployment.json data "$T" --delete-data --confirm "$T"
```

### 이전 버전 삭제

* blob 버전 관리가 켜져 있으므로 삭제한 blob은 이전 버전으로 남고, 명시적으로 지울 때까지 저장 비용이 발생한다.
* `cleanup.sh`는 이전 버전을 지우지 않는다. 데이터 삭제 시 stderr에 다음 안내를 출력한다.
  * `note: blob versioning keeps the deleted blobs as previous versions, billed until deleted explicitly; see docs/guides/10-operations-and-cleanup.md`
* 이전 버전까지 지워야 하면 다음을 실행한다.
  * 권한: Storage Blob Data Owner. Contributor에는 이전 버전 삭제 권한이 없다.
  * 지운 버전도 blob soft delete 기간(14일) 동안 보존된 뒤 영구 삭제된다.

```bash
ACCOUNT=<스토리지 계정 이름> CONTAINER=artifacts PREFIX=training/run-1/
az storage blob list --account-name "$ACCOUNT" --container-name "$CONTAINER" --prefix "$PREFIX" \
  --include v --num-results "*" --auth-mode login \
  --query '[?isCurrentVersion != `true`].[name, versionId]' -o tsv |
while IFS=$'\t' read -r NAME VERSION; do
  az storage blob delete --account-name "$ACCOUNT" --container-name "$CONTAINER" \
    --name "$NAME" --version-id "$VERSION" --auth-mode login
done
```

* 근거: [blob 버전 관리](https://learn.microsoft.com/azure/storage/blobs/versioning-overview)

## 데이터 보존

| 리소스 | 설정 | 효과 |
|------|------|------|
| Storage | blob 버전 관리 | 덮어쓰기, 삭제 시 이전 버전 보존 |
| Storage | blob soft delete 14일, 컨테이너 soft delete 14일 | 기간 내 복구 가능 |
| Key Vault | soft delete 90일, purge protection | 기간 내 영구 삭제 불가 |
| Container Registry | 보존 정책 30일 | 태그 없는 manifest를 30일 후 삭제 |
| Log Analytics | `logRetentionInDays`, 기본 30일 | 로그 보존 기간 |

* Storage에는 수명 주기 관리 정책이 없다. 이전 버전 정리는 위 절차로 수행한다.

## 검증 환경 일시 중지

[검증 프로필](09-validation.md#검증-프로필) 배포는 검증이 끝나면 데이터와 클러스터 상태를 남기고 고정 비용을 줄인다.

1. 실행 중인 RayJob과 RayService를 [정리](#정리) 절차로 삭제한다. RayService가 남아 있으면 AKS 시작 시 GPU 노드를 다시 요청한다.
2. GPU 노드가 0인지 확인한다. 학습·서빙 풀은 최소 0노드이므로 GPU Pod가 없으면 cluster autoscaler가 줄인다.

   ```bash
   az aks nodepool list --resource-group <리소스 그룹> --cluster-name <AKS 이름> \
     --query "[?name=='trainpool' || name=='servepool'].{name:name, count:count, priority:scaleSetPriority}" -o table
   ```

3. AKS를 중지한다. 제어 평면과 모든 노드를 내리고 클러스터 객체는 보존한다(최대 12개월). standalone Pod는 삭제된다.

   ```bash
   az aks stop --resource-group <리소스 그룹> --name <AKS 이름>
   az aks show --resource-group <리소스 그룹> --name <AKS 이름> --query powerState.code -o tsv  # Stopped
   ```

* AKS 중지로 APIM이 중지되지는 않는다. APIM을 유지하면 해당 요금과 ACR Premium, Storage, Private Endpoint, Log Analytics 보존, 공용 IP 등의 비용이 남는다. 중지 후 비용 관리에서 실제 일 비용을 확인한다.
* 재개
  * `az aks start`로 클러스터를 시작한다. 중지 후 15~30분 지나서 시작한다. API 서버 IP가 바뀔 수 있고, 노드 수는 autoscaler 범위가 아니라 실행 중인 작업에 맞춰 시작한다.
  * APIM을 유지했다면 다시 만들지 않는다. 삭제한 RayService는 [05](05-serving.md)에 따라 다시 배포하고 Ready를 확인한 뒤 [07](07-developer-portal.md)에서 공개를 해제했던 모델을 다시 게시한다.
* 리전에 용량이 부족하면 중지한 클러스터를 다시 시작하지 못할 수 있다. 근거: [AKS 클러스터 중지와 시작](https://learn.microsoft.com/azure/aks/start-stop-cluster)

### 선택 사항: APIM 삭제와 영구 삭제

> [!WARNING]
> AKS 일시 중지에 필요하지 않다. APIM 삭제 시 포털과 Foundry를 포함한 모든 모델 API 호출이 중단된다. 영구 삭제(purge)는 되돌릴 수 없다. 각 작업을 별도로 승인받는다.

1. 삭제 전에 포털 콘텐츠, 수동 구성한 IdP·OAuth 서버, 구독·승인 내역과 복원 방법을 보관한다. Bicep만으로 복구되지 않는다. 인증 정보와 구독 키는 저장소에 남기지 않는다.
2. APIM의 시스템 할당 관리 ID `principalId`와 [apim.bicep](../../infra/modules/apim.bicep)의 역할 할당 두 건을 기록한다. Application Insights의 `telemetryPublisher`와 Foundry 계정의 `foundryInvoker` 각각에 대해 **역할 할당 리소스 ID**, 범위, 역할, 주체를 보관한다.
3. 대상 구독·리소스 그룹·이름을 확인하고 삭제 승인 후에만 `az apim delete --resource-group <리소스 그룹> --name <APIM 이름> --yes`를 실행한다.
4. [soft delete 보존 기간](https://learn.microsoft.com/azure/api-management/soft-delete)은 48시간이다. 기존 인스턴스가 필요하면 이 기간에 복구한다. 보존 중에는 같은 이름으로 새 인스턴스를 만들 수 없다.
5. 보존 기간이 끝나기 전에 영구 삭제하기로 별도 승인한 경우에만 `az apim deletedservice purge --service-name <APIM 이름> --location <지역>`을 실행한다. 인스턴스 Contributor 외에 구독 범위의 `Microsoft.ApiManagement/deletedservices/read`와 `Microsoft.ApiManagement/locations/deletedservices/delete`가 필요하다. 리소스 그룹 권한만으로는 부족하다.

### 영구 삭제 후 같은 이름으로 새 APIM 생성

1. AKS를 시작한 뒤 기존 역할 할당 두 건이 남았는지 확인한다. [Bicep](../../infra/modules/apim.bicep)은 APIM 리소스 ID를 사용해 역할 할당 이름을 결정한다. 같은 이름으로 재생성하면 관리 ID 주체는 달라져도 할당 이름은 같을 수 있어 [RoleAssignmentUpdateNotPermitted](https://learn.microsoft.com/azure/role-based-access-control/troubleshooting?tabs=bicep)가 발생할 수 있다. 기록한 ID·범위·역할·기존 주체가 모두 일치하는 잔여 할당만 권한 있는 관리자가 제거한다.
2. `unset TEST_CONSOLE_AUTHORIZATION_SERVER`와 `export MODEL_API_PRODUCT_PUBLISHED=false`로 시작한다. 같은 구독과 배포 프로필에서 [02. 배포](02-platform-bootstrap.md#배포)의 `what-if`를 검토한 뒤 재배포하고 outputs를 갱신한다. 새 `principalId`와 두 역할 할당을 확인한다.
3. [05](05-serving.md)의 서빙 상태를 확인하고 [06](06-model-api.md)의 정책을 적용한다. [07](07-developer-portal.md)에 따라 IdP·OAuth 서버와 포털 콘텐츠를 복원한 뒤 콘솔 설정과 Product 공개를 반영한다. 구독·승인과 클라이언트 키를 다시 확인하고 실제 호출을 검증한다.

## 전체 환경 삭제

* 스크립트로 제공하지 않는다. 승인 후 관리자가 직접 실행한다.
* 리소스 그룹을 삭제하면 AKS, APIM, Foundry, Storage, Key Vault, 모니터링 리소스가 함께 삭제된다.

```bash
az group delete --name <리소스 그룹>
```

* 삭제 후 남는 항목
  * Entra 그룹, API 앱 등록, 클라이언트 앱 등록([01](01-prerequisites.md#권한과-entra-준비), [06](06-model-api.md), [07](07-developer-portal.md)에서 수동 생성)
  * soft delete된 Key Vault, APIM, Foundry 리소스
* 리소스 이름은 구독, 리소스 그룹, `namePrefix`로 결정된다. 같은 조합으로 재배포하면 soft delete된 리소스와 이름이 충돌한다.

| 리소스 | 보존 기간 | 같은 이름으로 재배포하려면 |
|------|------|------|
| Key Vault | 90일, purge protection | `az keyvault recover --name <이름>`으로 복구. 영구 삭제 불가 |
| APIM | 48시간 | 보존 기간 만료를 기다리거나 [별도 승인 후 영구 삭제](#선택-사항-apim-삭제와-영구-삭제) |
| Foundry | 48시간 | `az cognitiveservices account purge --name <이름> --resource-group <리소스 그룹> --location <지역>` |

* Key Vault를 복구하지 않으려면 다른 `namePrefix` 또는 다른 리소스 그룹으로 배포한다.
* 근거: [APIM soft delete](https://learn.microsoft.com/azure/api-management/soft-delete), [Foundry 리소스 복구·영구 삭제](https://learn.microsoft.com/azure/ai-services/recover-purge-resources)

## 검증 기록

### 로컬 검증

* `tests/test_cleanup.py`: 39건 통과
  * dry-run, 검증된 context만 사용, context 불일치·없음 거부, 미등록·레이블 없는 RayJob 거부, 공개 모델 RayService 거부
  * live 검사 잔여 APIM 리소스 삭제, 미등록 접미사 거부, 조회 실패를 부재로 처리하지 않음
  * 데이터 삭제 플래그·확인 값 요구, 허용 prefix만 허용, 빈 prefix 거부, 공개·사용 중 revision 거부, 전환 중 이전 Pod가 쓰는 revision 거부
  * 데이터 삭제와 dry-run 모두 이전 버전 안내 출력
  * 네임스페이스, 리소스 그룹, 구독 대상 없음
* 관측·알림 정의 검사
  * `tests/test_infra_contract.py`: Prometheus·로그 경로, AKS 지표·로그·감사 연결, 기본 알림 범위, 알림 값의 매개변수화
  * `tests/test_platform_manifests.py`: DCGM 수집, 두 네임스페이스의 Ray PodMonitor, 관리형 Kueue 지표 프록시의 HTTP `/metrics` 수집과 수집용 토큰·Secret·RBAC 객체가 없는지 확인, NetworkPolicy
* 실행 명령과 전체 결과는 [09. 정적 검증](09-validation.md#정적-검증)에 있다.

### Azure live 검증 결과

#### 관리형 확장 전환 전(Helm)

* 환경: [09. 검증 프로필](09-validation.md#검증-프로필). 전체 기록은 [09. Azure live 검증 기록](09-validation.md#azure-live-검증-기록)에 있다.
* 확인한 항목
  * 학습 대기열 PromQL: `training-gpu` GPU nominal quota 2, 사용량, 대기 workload, admission 대기 시간 조회. 당시 Helm 구성에서는 `enableClusterQueueResources` 설정을 추가한 뒤 ClusterQueue 지표가 수집됐다.
  * GPU PromQL: 학습 중 학습 풀 노드 2대의 `DCGM_FI_DEV_GPU_UTIL` 최대 100, `DCGM_FI_DEV_FB_USED` 최대 74,348MiB
  * 로그 KQL 4종(`ContainerLogV2`, `KubeEvents`, `AKSAuditAdmin`, `AppRequests`)을 이 문서의 쿼리 그대로 실행
    * `KubeEvents`: Spot 용량 부족 시 서빙 GPU Pod의 `FailedScheduling` 기록. autoscaler `FailedToScaleUpGroup`은 `kube-system`에 기록돼 이 쿼리에는 나오지 않았다.
    * `AKSAuditAdmin`: RayService, RayJob, Kueue workload 삭제 기록
  * 노드 확장 실패 KQL: 서빙 풀 `SkuNotAvailable` 14회(2026-12-11 18:09:46 ~ 2026-12-12 02:43:31 UTC), 학습 풀 1회
    * 재시도 간격은 5분, 10분, 20분, 30분으로 늘어난 뒤 30분을 유지했다. 2026-12-12 01:08:10 이후 실패 시각은 01:13:12, 01:23:17, 01:43:20, 02:13:22, 02:43:31이다.
    * 같은 데이터를 `max(TimeGenerated)`로 집계하면 마지막 실패가 01:08:10으로 나와 실제보다 이르다.
  * Spot 노드 회수 이력 KQL 2종: 서빙 풀 회수 4건(`PreemptScheduled`, `SpotEvictionIncoming`)과 노드에 배치된 서빙 worker Pod의 생성·`Running`·마지막 기록 시각을 받았다. 노드 이벤트의 `Namespace`는 비어 있었다.
  * `correlation_id` 기록 필드: `AppRequests`의 `Properties["Request Id"]`. 404 응답의 `correlation_id`로 요청 1건을 찾았다.
  * Prometheus 규칙의 `for` 값: `PT10M`, `PT60M`으로 적용
  * vLLM PromQL: 서빙 쿼리 8종을 이 문서의 쿼리 그대로 실행해 모두 값을 받았다.
    * 부하: 게이트웨이 경유 요청 96건, 동시 12, 96건 성공
    * 처리 중 요청 최대 12, 대기 요청 0, KV 캐시 사용률 최대 0.0045, 엔진 TTFT p90 0.039초
    * 처음 문서와 `ServingRequestsWaiting` 규칙에 쓴 이름(`_1` 없음)은 시계열이 없었다. 이름을 고쳤다([09. 결함과 수정](09-validation.md#azure-live-검증-기록)).
    * gauge 수집 간격: 부하 중에는 30초마다 값이 들어왔고, 부하가 끝난 뒤 값 0이 한 번 기록된 다음 시계열이 끊겼다. 대기 기간에는 순간 조회가 빈 결과를 반환한다.
  * `model-api-429` 알림 발생
    * 부하: 한 호출자가 `qwen-finetuned`에 동시 8로 150초 동안 요청. 200 응답 210건, 429 응답 3,135건
    * APIM `Requests` 지표에 429 3,135건이 기록됐고 알림이 Sev3 `Fired`로 기록됐다. 메일 수신자가 없는 구성이라 알림 목록에서 확인했다.
    * 부하가 끝나고 5분 창에서 429가 빠지자 알림이 자동으로 `Resolved`로 바뀌었다. 발생부터 해제까지 약 8분 반이 걸렸다.
  * 정리 명령: 완료된 RayJob의 `--dry-run` 계획 출력, 공개 중인 `qwen-finetuned`가 쓰는 RayService 삭제 거부(종료 코드 1)
* 확인하지 않은 항목
  * `ServingRequestsWaiting` 알림 발생: 동시 12 부하에서도 대기 요청이 0이어서 발생 조건을 만들지 못했다.
    * 한 호출자는 모델별 분당 60건 제한(`modelApiCallsPerMinute`)에 먼저 걸린다. 동시 8 부하에서도 처리 중 요청 최대 8, 대기 요청 0이었다.
    * 발생 조건을 만들려면 여러 호출자로 부하를 나누거나 클러스터 안에서 서빙 엔드포인트를 직접 호출해야 한다.
  * Event Grid `MonitorAlert` 대상의 인증서 만료 알림 생성: 만료 30일 전 이벤트가 필요하다.

#### 관리형 확장 전환 후(2026-12-12 UTC)

* Kueue 수집 대상: ServiceMonitor `kueue-controller`가 `kueue-controller-manager-metrics-service`의 `http` 포트(8080)를 수집했다. `up{job="kueue-controller-manager-metrics-service"}` 값 1
* 학습 대기열 PromQL: `kueue_cluster_queue_nominal_quota` `training-gpu` GPU 2, `kueue_admitted_active_workloads` 1, export 실행 중 `kueue_cluster_queue_resource_usage` `training-gpu` GPU 1
* GPU PromQL: DCGM 시계열이 있었다. 조회 시점에는 GPU 작업이 없어 값이 0이었고 결과에 `Hostname` label이 없었다.
* 로그 KQL: 이 문서의 쿼리 7종을 실행해 모두 행을 받았다. 확장도 `kuberay-system`, `kueue-system` 네임스페이스를 쓰므로 쿼리를 바꾸지 않았다.
  * 노드 확장 실패: 학습 풀 `SkuNotAvailable` 3회(마지막 2026-12-12 12:50:50 UTC), 서빙 풀 14회(전환 전 기록 포함)
* 알림: Prometheus 규칙 그룹(`ServingRequestsWaiting` `PT10M`, `TrainingWorkloadsPending` `PT60M`)과 지표 알림 3종(5xx Sev2, backend 지연 Sev3, 429 Sev3)이 사용 상태였다. 이번 전환 후에는 알림을 발생시키지 않았다.

## 다음 단계

* 검증 절차: [09. 검증](09-validation.md)
* 전체 구성: [README](../../README.md)
