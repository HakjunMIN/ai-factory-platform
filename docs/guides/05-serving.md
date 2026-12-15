---
title: 05. 사설 HTTPS 모델 서빙
description: 선택한 export revision을 Ray Serve LLM RayService로 적재하고 AKS 관리형 Gateway의 사설 HTTPS로 노출하는 절차
---

## 적용 범위

* 대상: 서빙 revision을 배포·확인·롤백하는 모델 개발자, Gateway와 인증서를 관리하는 플랫폼 관리자, [06. APIM 연동](06-model-api.md) 담당자
* 범위
  * 서빙 workload: [rayservice.yaml.tmpl](../../samples/serving/rayservice.yaml.tmpl), [deploy.sh](../../samples/serving/deploy.sh),
    [deploy_values.py](../../samples/serving/deploy_values.py), [prepare_model.py](../../samples/serving/prepare_model.py)
  * 사설 HTTPS 진입점: [gateway.yaml.tmpl](../../platform/gateway/gateway.yaml.tmpl), [httproute.yaml.tmpl](../../platform/gateway/httproute.yaml.tmpl),
    [gateway.sh](../../scripts/gateway.sh), [bootstrap_values.py](../../scripts/bootstrap_values.py)의 `gateway` 명령
  * 서빙 상태 판정: [status.py](../../scripts/status.py)의 `--serving`
  * 인프라·정책 변경
    * [aks.bicep](../../infra/modules/aks.bicep): App Routing 기본 NGINX ingress 미생성
    * [network.bicep](../../infra/modules/network.bicep): 사설 서빙 IP의 NSG 규칙
    * [rbac.yaml](../../platform/policies/rbac.yaml): 모델 개발자의 `model-serving` ResourceQuota 조회
    * [workload-service-accounts.yaml](../../platform/policies/workload-service-accounts.yaml): `gateway-tls` Workload Identity 사용 label
* 현재 상태: 단위 테스트, 렌더링, Bicep 컴파일, Checkov까지 검증했다. 검증 프로필 Azure 배포에서 인증서 등록, Gateway 구성, 추론 이미지 build·push, Spot A100 GPU 서빙, APIM 경유 호출까지 실행했다. 관리형 확장 전환 후 revision 변경도 확인했다. 전환 중 진행 중인 요청이 끊기지 않는지는 검증하지 않았다([Azure live 검증 결과](#azure-live-검증-결과)).
* 선행 조건
  * [04. 평가와 서빙 모델 export](04-evaluation-and-export.md) 완료: `models/serving/<export-id>/` manifest 게시, 추론 이미지 digest 확인
  * [02. 플랫폼 부트스트랩](02-platform-bootstrap.md) 완료
  * `outputs/deployment.json`, `enableGpu=true` 배포, VNet에 연결된 관리 호스트
  * [01. DNS와 TLS 인증서](01-prerequisites.md#dns와-tls-인증서) 조건을 만족하는 서빙 인증서

## 기준 예제

* 기준: Azure 공식 [Serve a model with Ray Serve on AKS](https://learn.microsoft.com/azure/aks/ray-online-serving)
  * 예제 위치: 공식 예제 저장소의 `AKS/examples/kueue-and-ray-on-aks/3-workloads/online-serving`
  * 학습한 Aurora LoRA checkpoint를 RayService로 적재하고 GPU 1개로 HTTP endpoint를 제공한다. 호출은 port-forward로 확인한다.
* 공식 예제의 구조를 유지한다. RayService를 사용하고 Kueue를 적용하지 않으며 GPU 1개로 serve service(`<RayService>-serve-svc`, 8000)를 노출한다.
  `--dry-run`으로 렌더링 결과를 먼저 확인한다.
* 서빙 대상과 운영 요건에 맞춰 다음을 변경했다.

| 항목 | 공식 예제 | 이 저장소 | 변경 이유 |
|------|------|------|------|
| 모델 | Aurora와 LoRA checkpoint(`checkpoints/<run-id>/last.safetensors`) | 04에서 병합한 Qwen 전체 가중치(`models/serving/<export-id>/`) | 서빙이 학습 산출물과 adapter에 의존하지 않음 |
| 서빙 코드 | ConfigMap에 넣은 사용자 Serve 앱 | Ray Serve LLM `build_openai_app`(이미지의 Ray 2.55.1) | APIM이 그대로 호출하는 OpenAI 호환 API 제공 |
| 모델 준비 | Serve 앱이 Blob에서 checkpoint를 읽음 | GPU worker의 init container `prepare-model`이 SHA-256과 서빙 파일을 검증한 뒤 로컬 경로에 준비 | 검증 실패 시 worker가 시작되지 않아 미검증 모델이 ready가 되지 않음 |
| 렌더링 | `envsubst` | [render.py](../../scripts/render.py)(미해결 변수 거부) | 셸 평가 없이 렌더링, 누락 값 차단 |
| 이미지 | 예제 이미지 | ACR digest 고정 추론 이미지(04와 동일) | 평가한 런타임과 같은 이미지로 서빙 |
| 노출 | port-forward | AKS 관리형 Gateway API(App Routing Istio), internal load balancer 고정 IP, Key Vault 인증서 | APIM이 사설 HTTPS로 호출 |
| 갱신 | 해당 내용 없음 | `NewCluster` upgrade, revision label, 적용 전 GPU 여유 확인 | 새 revision이 준비될 때까지 이전 revision이 응답 |
| 상태 확인 | `kubectl get rayservice -w`의 `Running` | `scripts.status --serving`(Ready 조건, 앱 상태, worker Ready, 단일 revision) | 실제 적재 revision을 운영 검증과 [07. 모델 공개](07-developer-portal.md)에 사용 |
| Storage 인증 | serving Pod의 Workload Identity | GPU worker Pod의 `prepare-model` 컨테이너에만 token 주입 | Blob 접근을 모델 다운로드로 한정 |

## 권한

| 작업 | 주체 | 필요 권한 |
|------|------|------|
| 서빙 인증서 등록 | 인증서 등록자 | Key Vault의 Key Vault Certificates Officer([01. 권한과 Entra 준비](01-prerequisites.md#권한과-entra-준비)) |
| Gateway·HTTPRoute 적용 | 플랫폼 관리자 | AKS 관리자 그룹(cluster-admin) |
| RayService 배포·삭제, 상태·로그 조회, port-forward | 모델 개발자 그룹 | [02. 모델 개발자 권한](02-platform-bootstrap.md#모델-개발자-권한), `model-serving` ResourceQuota 조회 |
| 서빙 모델 다운로드 | GPU worker의 `serve-workload` service account(serving 관리 ID) | `models` 컨테이너의 Storage Blob Data Reader(Bicep 할당) |
| 인증서 동기화 | `platform-gateway`의 `gateway-tls` service account(TLS 관리 ID) | Key Vault Secrets User(Bicep 할당) |

* 모델 개발자는 HTTPRoute를 조회만 한다. 라우팅과 인증서는 관리자만 바꾼다.
* `gateway-tls`는 Workload Identity client-id annotation과 `azure.workload.identity/use: "true"` label을 갖는다.
  App Routing 운영자는 이 조건을 만족하는 service account로만 인증서를 동기화한다([공식 문서](https://learn.microsoft.com/azure/aks/app-routing-gateway-api-dns-tls)).
* head Pod에는 service account token과 Workload Identity를 부여하지 않는다.

## 처리 흐름

관리자 작업(인증서·호스트 이름 변경 시에만 반복)

1. 서빙 인증서를 사설 Key Vault에 등록한다.
2. `gateway.sh`가 입력을 검증하고 Gateway와 HTTPRoute를 렌더링한다.
3. Gateway를 적용한다. App Routing Istio가 `gateway-tls` 관리 ID로 인증서를 동기화하고 `privateServingIp`에 internal load balancer를 만든다.
4. Gateway `Accepted`와 `Programmed` 조건을 각각 최대 10분 기다린 뒤 HTTPRoute를 적용한다.

모델 개발자 작업(revision마다 반복)

1. 04에서 검토한 export id와 추론 이미지 digest를 정한다.
2. `deploy.sh`가 입력을 검증하고 RayService를 렌더링한다. 여기까지 Azure와 클러스터에 접근하지 않는다.
3. 배포 outputs에서 GPU 활성 여부와 클러스터를 확인하고 kubeconfig를 받는다.
4. `model-serving` GPU quota에 1개 이상 여유가 있는지 확인한다. 없으면 적용하지 않는다.
5. RayService를 적용한다.
   * 첫 배포: KubeRay가 RayCluster를 만든다.
   * export id 변경: `rayClusterConfig`의 revision label과 환경 변수가 바뀌므로 KubeRay가 새 RayCluster(pending)를 만든다. 기존 cluster(active)는 계속 응답한다.
6. 새 GPU worker Pod가 serving 노드에 배치된다. 노드가 없으면 cluster autoscaler가 확장한다.
7. `prepare-model`이 `models/serving/<export-id>/`를 내려받아 검증한다.
   1. manifest의 SHA-256과 파일 목록을 대조한다.
   2. manifest의 `servingPrefix`가 `serving/<export-id>`와 같은지 확인한다.
   3. 서빙 파일(분할 index의 모든 shard, tokenizer, chat template, pickle 가중치 없음)을 확인한다.
   4. 실패하면 내려받은 파일을 지우고 0이 아닌 코드로 종료한다. Kubernetes가 재시도하고 Ray worker는 시작되지 않는다.
8. Ray worker가 시작되고 Ray Serve LLM이 vLLM으로 모델을 적재한다.
9. 앱이 `RUNNING`이 되면 KubeRay가 serve service를 새 cluster로 전환하고 이전 cluster를 60초 후 삭제한다.
10. `scripts.status --serving --expect-revision <export-id>`로 새 revision 응답을 확인한다.

## 관리자: 사설 HTTPS Gateway 구성

### 인증서 등록

> [!IMPORTANT]
> Key Vault는 공용 접근을 막았다. 등록은 VNet에 연결된 관리 호스트에서 Private Endpoint로 수행한다.
> [검증 프로필](09-validation.md#검증-프로필)은 `operatorIpRanges`에 포함된 운영자 PC에서 네트워크 보안 경계를 거쳐 등록한다.

```bash
KEY_VAULT=<배포 outputs의 keyVaultName>
CERTIFICATE_NAME=serving-tls

az keyvault certificate import --vault-name "$KEY_VAULT" --name "$CERTIFICATE_NAME" --file serving-tls.pfx
```

* 개인 키와 중간 CA 체인을 포함한 PFX 또는 PEM을 등록한다. PFX 암호가 있으면 `--password`를 추가한다.
* SAN에 `privateServingHostname`이 있어야 한다. APIM이 신뢰하는 CA가 발급한 인증서를 사용한다.
  사설 CA를 쓰면 [06. 사설 CA 인증서 신뢰](06-model-api.md#사설-ca-인증서-신뢰)에 따라 APIM backend에 발급 CA thumbprint를 지정한다.
* 자체 서명 인증서는 Gateway 동작 확인에만 사용한다. 생성 절차는 [공식 문서](https://learn.microsoft.com/azure/aks/app-routing-gateway-api-dns-tls)의 `az keyvault certificate create`를 따르고 SAN을 `privateServingHostname`으로 바꾼다.
  APIM 연동에는 사용하지 않는다.
* 인증서 이름은 Key Vault 객체 이름 규칙(영문자·숫자·하이픈 1~127자)을 따른다. 위반 시 `gateway.sh`가 클러스터 접근 전에 거부한다.

### Gateway 적용

```bash
export PYTHON=.venv/bin/python
scripts/gateway.sh outputs/deployment.json --certificate-name "$CERTIFICATE_NAME" --dry-run
scripts/gateway.sh outputs/deployment.json --certificate-name "$CERTIFICATE_NAME"
```

* `--dry-run`은 Gateway와 HTTPRoute를 `---`로 구분해 출력하고 az·kubectl을 호출하지 않는다.
* 실제 실행 순서: outputs 검증 → 렌더링 → `az aks get-credentials` → `kubelogin convert-kubeconfig -l azurecli` → Gateway 적용 → `Accepted`·`Programmed` 대기(각 10분) → HTTPRoute 적용
  * App Routing Istio는 인증서 Secret이 없어도 Gateway `Programmed=True`를 표시한다. 인증서 동기화 완료는 `Accepted=True`로 판단한다.
* 인증서 이름이나 `privateServingHostname`을 바꾸면 다시 실행한다. 같은 내용으로 다시 실행하면 변경이 없다.

| 구성 | 값 | 이유 |
|------|------|------|
| GatewayClass | `approuting-istio` | AKS 관리형 Gateway API 구현. 기본 NGINX ingress는 만들지 않는다(공용 load balancer 방지). |
| load balancer | `azure-load-balancer-internal: "true"`, `azure-load-balancer-ipv4: <privateServingIp>` | Private DNS A 레코드와 같은 고정 사설 IP |
| listener | `https`, 443, `privateServingHostname`, TLS 종료 | 호스트 이름이 다른 요청은 받지 않음 |
| 인증서 | 버전 없는 Key Vault 인증서 URI, `gateway-tls` service account | 새 버전 등록 시 Gateway 수정 불필요 |
| 허용 route | `model-serving` namespace의 HTTPRoute만 | 다른 namespace가 이 호스트에 route를 붙이지 못함 |
| HTTPRoute 경로 | `/v1/chat/completions`, `/v1/models` 정확 일치 | APIM이 호출하는 경로만 노출. Ray Serve 관리 경로(`/-/routes`, `/-/healthz`)와 Ray 관리 포트는 노출하지 않음 |
| backend | `qwen-finetuned-serve-svc:8000` | KubeRay가 준비된 cluster로 전환하는 service. upgrade 중에도 route 변경 불필요 |

* 네트워크 차단은 세 단계다.
  * NSG `AllowApimToPrivateServing`(우선순위 100): APIM 서브넷 → `privateServingIp` TCP 443만 허용
  * NSG `DenyVnetToPrivateServing`(우선순위 110): 그 밖의 VNet 주소(피어링 포함) → `privateServingIp` 전부 차단
  * NetworkPolicy `allow-serving-gateway`: `platform-gateway` namespace → `model-serving` TCP 8000만 허용
* load balancer health probe는 `AzureLoadBalancer` 출처라 NSG 기본 규칙으로 허용된다. VNet 차단 규칙의 영향을 받지 않는다.

### Gateway 확인

```bash
AKS_NAME=<AKS 이름>
HOST=<privateServingHostname>

kubectl --context "$AKS_NAME" -n platform-gateway get gateway serving
kubectl --context "$AKS_NAME" -n platform-gateway get gateway serving -o jsonpath='{.status.addresses[0].value}'
kubectl --context "$AKS_NAME" -n platform-gateway get secretproviderclass,secret
kubectl --context "$AKS_NAME" -n model-serving get httproute qwen-finetuned \
  -o jsonpath='{range .status.parents[0].conditions[*]}{.type}={.status} {.reason}{"\n"}{end}'
```

* Gateway `PROGRAMMED`가 `True`이고 주소가 `privateServingIp`와 같아야 한다. `PROGRAMMED`만으로는 인증서 적용을 알 수 없으므로 `Accepted=True`도 확인한다.
  * 인증서가 Key Vault에 없거나 동기화 전이면 Gateway `Accepted=False`(`ListenersNotValid`), listener `ResolvedRefs=False`(`InvalidCertificateRef`)이고 `kv-gw-cert-serving-https` Pod가 `ContainerCreating`에 머문다.
* App Routing 운영자가 `kv-gw-cert-serving-https` SecretProviderClass와 TLS Secret을 `platform-gateway`에 만든다.
* HTTPRoute `Accepted=True`여야 한다. RayService 배포 전에는 serve service가 없어 `ResolvedRefs=False`(`BackendNotFound`)가 정상이다.
* 인증서 체인 확인은 관리자가 Gateway service로 port-forward해 수행한다. 관리 호스트에서 `privateServingIp`로 직접 호출하면 NSG가 차단한다.
  * 사설 CA는 신뢰할 CA 인증서 묶음 `serving-ca-chain.pem`을 준비한다. [사전 점검](09-validation.md#사전-점검)에 쓰는 서버 인증서와 중간 인증서 체인 `serving-chain.pem`과 구분한다. 시스템이 신뢰하는 공용 CA는 아래 `--cacert serving-ca-chain.pem`을 생략한다.

  ```bash
  GATEWAY_SERVICE=$(kubectl --context "$AKS_NAME" -n platform-gateway get service \
    -l gateway.networking.k8s.io/gateway-name=serving -o name)
  kubectl --context "$AKS_NAME" -n platform-gateway port-forward "$GATEWAY_SERVICE" 8443:443
  # 다른 터미널에서 저장소 루트를 기준으로 실행
  HOST=$(.venv/bin/python -c 'import json; print(json.load(open("outputs/deployment.json"))["privateServingHostname"]["value"])')
  curl --resolve "$HOST:8443:127.0.0.1" --cacert serving-ca-chain.pem "https://$HOST:8443/v1/models"
  ```

* `-k`로 인증서 검증을 끄지 않는다. 검증 실패는 인증서 SAN 또는 체인 문제다.
* APIM 서브넷에서의 실제 호출은 [06. 공통 모델 API](06-model-api.md) 구성과 [07. 모델 공개](07-developer-portal.md) 후 [09. 학습-서빙 종단](09-validation.md#학습-서빙-종단)에서 확인한다.

## 모델 개발자: 서빙 배포

> [!IMPORTANT]
> 실제 배포는 GPU 1개를 사용하고, revision 변경 중에는 GPU 1개를 추가로 사용한다. GPU quota와 비용 승인을 확인한 뒤 수행한다.
> `--dry-run`은 Azure와 클러스터에 접근하지 않는다.

```bash
export PYTHON=.venv/bin/python
EXPORT_ID=<04에서 선택한 export id>

samples/serving/deploy.sh outputs/deployment.json \
  --image "$INFERENCE_IMAGE" --export-id "$EXPORT_ID" --dry-run

samples/serving/deploy.sh outputs/deployment.json \
  --image "$INFERENCE_IMAGE" --export-id "$EXPORT_ID" --wait 3600
```

* 입력 검증(위반 시 Azure·클러스터 접근 전에 exit 2로 종료)
  * `--image`: 배포 outputs의 `acrLoginServer`와 같은 레지스트리, `@sha256:<64자리>` digest. tag는 거부한다.
  * `--export-id`: 04의 export id. 소문자·숫자·하이픈 40자 이하이고 `latest`는 거부한다. 생략할 수 없다.
  * 배포 outputs의 GPU 비활성 시 `AKS GPU execution is disabled`로 거부한다.
* 공개 중인 AKS 별칭 확인(Azure·클러스터 접근 전, `--dry-run` 포함)
  * APIM은 AKS 별칭을 revision 구분 없이 이 RayService로 보낸다. 공개 중인 별칭은 새 revision이 준비되는 즉시 그 revision으로 응답한다.
  * `--models`(기본 `config/models.json`)에서 공개 중인 AKS 별칭의 `artifactRevision`이 `--export-id`와 다르면 exit 2로 거부한다.
  * 메시지: `error: qwen-finetuned is published at revision <기존>; deploying <새 값> changes what the model API serves. ...`
  * 공개 중 revision을 바꾸려면 `--allow-published-change`를 지정한다. 적용 후 표준 오류에 출력되는 `publish_model` 명령을 serving 판정이 Ready가 된 뒤 실행해 카탈로그를 갱신한다([07. 공개 해제와 revision 변경](07-developer-portal.md#공개-해제와-revision-변경)).
  * 같은 revision을 다시 적용하는 경우(이미지 교체 등)는 지정하지 않아도 된다.
* GPU 여유 확인
  * `model-serving`의 ResourceQuota `gpu`(`requests.nvidia.com/gpu: "2"`)에서 `hard - used`가 1 이상이어야 적용한다.
  * 부족하면 `error: model-serving GPU quota has <여유> of <상한> GPUs free; the new revision needs 1.`로 종료한다.
  * 대기 중(Pending)이거나 init 재시도 중인 Pod도 quota를 점유한다. 이전 revision 변경이 끝나지 않았으면 여유가 0이다.
* 적용 후 상태·이벤트·다운로드 로그 확인 명령을 표준 오류로 출력한다.
* `--wait <초>`
  * `SERVING_POLL_SECONDS`(기본 30초) 간격으로 `scripts.status --serving --expect-revision <export-id>`를 실행한다.
  * 새 revision이 응답하면 exit 0이다. 제한 시간이 지나면 exit 3이다. 이전 revision이 있으면 계속 응답하고, 첫 배포이거나 RayService를 다시 만든 경우에는 응답하는 revision이 없다. 상태 조회 오류는 exit 2다.
  * 제한 시간은 GPU 노드 확장, 대용량 이미지 pull, 약 15GB 모델 다운로드, vLLM 적재 시간을 합한 값보다 길게 잡는다.
* 모든 kubectl 호출에 `--context <AKS 이름>`을 지정한다.

### RayService 구성

| 항목 | 값 | 이유 |
|------|------|------|
| 이름 | `qwen-finetuned`(`model-serving`) | serve service `qwen-finetuned-serve-svc`, HTTPRoute backend와 일치 |
| 갱신 방식 | `upgradeStrategy.type: NewCluster` | 새 cluster가 준비될 때까지 이전 revision 응답 |
| revision 표시 | RayService와 GPU worker Pod label `ai-platform.io/serving-revision: <export-id>` | 실제 실행 중인 Pod 기준으로 revision 판정 |
| 서빙 앱 | `llm`, `ray.serve.llm:build_openai_app`, `route_prefix: /` | OpenAI 호환 `/v1/models`, `/v1/chat/completions` |
| 모델 id | `qwen-finetuned` | [models.json](../../config/models.json) aks 항목의 `backendModel`과 일치(테스트로 강제) |
| 모델 경로 | `/tmp/ai-platform/models/<export-id>` | `prepare_model.py`의 `MODEL_ROOT`와 일치(테스트로 강제) |
| vLLM 설정 | `dtype: bfloat16`, `max_model_len: 8192`, `gpu_memory_utilization: 0.9` | 평가는 2048 token으로 실행했다. 2048을 넘는 입력의 품질은 평가하지 않았다. |
| replica | 최소·최대 1, in-tree autoscaler 비활성 | GPU quota 2개 = 서빙 1개 + revision 변경 1개 |
| head | `workload: cpu` 노드, `num-cpus: "0"`, `num-gpus: "0"`, 2 CPU·8Gi | head에서 replica를 실행하지 않음 |
| GPU worker | 1개, `workload: serving` 노드와 toleration, GPU 1·20 CPU·180Gi(requests = limits) | `Standard_NC24ads_A100_v4` 1대에 1개 배치 |
| init container | `prepare-model`, 2 CPU·8Gi | 검증 실패 시 worker 미기동 |
| Workload Identity | worker Pod에 `serve-workload`, `azure.workload.identity/use: "true"`, `azure.workload.identity/skip-containers: ray-worker` | token은 `prepare-model`에만 주입 |
| 오프라인 실행 | `HF_HUB_OFFLINE=1` | 실행 중 Hugging Face에 접근하지 않음 |
| 보안 | 비 root 65532, seccomp `RuntimeDefault`, capability 전부 제거, 권한 상승 금지 | 학습·평가 Pod와 같은 기준 |
| Kueue | queue label 없음 | 공식 예제와 같다. `model-serving` ResourceQuota가 유일한 GPU 상한 |

* `model-serving` Pod도 배치 정책(serving 또는 cpu 노드만, 학습 노드 toleration 금지)을 따른다. 내용은 [02. 격리 정책](02-platform-bootstrap.md#격리-정책)과 같다.
* serving 노드 풀은 최대 2대(`serveMaxCount`)다. GPU quota를 바꾸면 노드 풀 최대 수도 함께 바꾼다.

## 서빙 확인

### 상태 확인

```bash
AKS_NAME=<AKS 이름>
.venv/bin/python -m scripts.status --serving --context "$AKS_NAME"
.venv/bin/python -m scripts.status --serving --context "$AKS_NAME" --output json
.venv/bin/python -m scripts.status --serving --context "$AKS_NAME" --expect-revision "$EXPORT_ID"
```

* 출력 형식
  * text: `model-serving/qwen-finetuned: ready (model qwen-finetuned, revision <export-id>)`
  * json: `{"ready": true, "backendModel": "qwen-finetuned", "artifactRevision": "<export-id>"}`([07. 모델 공개](07-developer-portal.md) 입력)
  * 진행·차단 사유는 표준 오류에 `note: ...`로 출력한다.
* exit code: 0 조회 성공, 2 조회 오류(RayService 없음 포함), 3 `--expect-revision`의 revision이 ready가 아님
* `ready` 판정 조건(모두 만족)
  * RayService `Ready` 조건이 `True`
  * spec의 모든 Serve 앱이 active cluster에서 `RUNNING`
  * active cluster의 GPU worker Pod가 모두 Ready. Ready는 `prepare-model` 검증 통과를 포함한다.
  * active cluster worker의 revision label이 하나로 일치. worker가 없거나 label이 섞이면 revision은 `unknown`이고 ready가 아니다.
* 주요 note

| note | 의미 |
|------|------|
| `upgrade in progress: cluster <새> replaces <기존>, which keeps serving until <새> is ready` | revision 변경 중. 기존 cluster가 응답 |
| `first deployment: cluster <이름> is starting` | 첫 배포 진행 중 |
| `Ready=False <reason>: <message>` | RayService가 보고한 미준비 사유 |
| `application llm on <cluster> is <상태>` | Serve 앱이 `RUNNING`이 아님(`DEPLOYING`, `DEPLOY_FAILED`, `UNHEALTHY` 등) |
| `<Pod>: Unschedulable: <message>` | GPU 노드 또는 자원 부족 |
| `<Pod>: prepare-model is downloading the model` | 모델 다운로드 중 |
| `<Pod>: prepare-model failed (exit <code>)`, `..., retrying` | 모델 검증 실패. 로그 확인 필요 |
| `<Pod>/<컨테이너>: ImagePullBackOff: <message>` 등 | 이미지·설정 오류, 반복 실패(`CrashLoopBackOff`). 사유 목록은 [02. 작업 상태 확인](02-platform-bootstrap.md#작업-상태-확인)의 `blocked`와 같음 |

### 응답 확인

```bash
kubectl --context "$AKS_NAME" -n model-serving port-forward svc/qwen-finetuned-serve-svc 8000:8000
# 다른 터미널
curl -s http://localhost:8000/v1/models
curl -s http://localhost:8000/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model": "qwen-finetuned", "messages": [{"role": "user", "content": "Describe the game Portal 2."}], "max_tokens": 128}'
```

* `/v1/models`에 `qwen-finetuned`가 있어야 한다.
* 성공 기준은 status `ready`, 기대 revision 일치, GPU worker에서의 응답이다. CPU 대체 응답은 LLM 서빙 성공으로 간주하지 않는다.
  worker는 GPU를 요청하므로 GPU 노드 없이 Ready가 될 수 없다.
* 응답 품질 판단은 04의 평가 결과를 기준으로 한다. 이 확인은 적재와 응답 경로만 검증한다.
* 모델 다운로드 로그

  ```bash
  kubectl --context "$AKS_NAME" -n model-serving logs -c prepare-model \
    -l ray.io/node-type=worker,ai-platform.io/serving-revision="$EXPORT_ID"
  ```

  * 성공 시 `Prepared serving/<export-id>: <파일 수> files, base <모델>@<revision>, training run <run-id>`를 출력한다.

### Ray Dashboard 확인

```bash
kubectl --context "$AKS_NAME" -n model-serving port-forward svc/qwen-finetuned-head-svc 8265:8265
```

* `http://localhost:8265`에서 확인한다. `qwen-finetuned-head-svc`는 KubeRay가 활성 cluster의 head로 연결하는 service다.
* `Serve` 탭
  * 앱 `llm`이 `RUNNING`이어야 한다.
  * 배포 `LLMServer:qwen-finetuned`와 `OpenAiIngress`가 `HEALTHY`여야 한다.
* `Cluster` 탭: GPU worker의 상태가 `ALIVE`이고 GRAM 열에 vLLM이 확보한 GPU 메모리가 표시된다.
* Spot 회수로 종료된 worker는 `DEAD`로 남고 State Message는 `Expected termination`이다. 새 worker가 `ALIVE`이면 정상이다.
* 대시보드는 참고용이다. 서빙 가능 여부는 [상태 확인](#상태-확인)의 `status.py` 결과로 판단한다.

## 실패 유형

| 상황 | 결과 | 확인 위치 | 조치 |
|------|------|------|------|
| image가 tag이거나 다른 레지스트리, 잘못된 export id, `latest` | 적용 전 거부(exit 2) | `deploy.sh` 표준 오류 | 입력 수정 |
| GPU 비활성 배포 | 적용 전 거부(exit 2) | `deploy.sh` 표준 오류 | `enableGpu=true` 배포 |
| 공개 중인 별칭의 revision 변경 | 적용 전 거부(exit 2) | `deploy.sh` 표준 오류 | 공개 해제 후 배포, 또는 `--allow-published-change` 지정 후 `publish_model` 재실행 |
| GPU quota 여유 없음 | 적용 전 거부(exit 2) | `deploy.sh` 표준 오류 | 진행 중 변경 확인(아래 진행 중 변경 교체) |
| GPU 노드 확보 지연 | `Unschedulable` note, 이전 revision 응답 유지 | status note, `kubectl describe rayservice` | autoscaler 확장 대기. 지속되면 Azure vCPU quota와 노드 풀 최대 수 확인 |
| export 미게시, 잘못된 export id | `prepare-model failed`, 재시도 반복 | `prepare-model` 로그 | 올바른 export id로 교체 |
| manifest 해시 불일치, `servingPrefix` 불일치, 서빙 파일 누락 | `prepare-model failed`, 재시도 반복 | `prepare-model` 로그 | 04에서 새 export id로 다시 게시 후 교체 |
| 이미지 pull 실패 | `<Pod>/<컨테이너>: ImagePullBackOff` note | status note | digest와 ACR 권한 확인 |
| vLLM 적재 실패(GPU 메모리, CUDA 호환) | 앱 `DEPLOY_FAILED` 또는 `Ready=False` | `kubectl describe rayservice qwen-finetuned`, worker 로그 | 이미지·설정 수정 후 새 revision 배포 |
| 앱 `DEPLOYING` 장기 지속 | ready 아님 | status note, worker 로그 | 모델 적재 시간 확인 후 대기 |
| 기대 revision과 실행 revision 불일치 | `--expect-revision` exit 3 | status 출력의 `revision` | 진행 중 변경 완료 대기, 다른 배포 여부 확인 |
| RayService 없음 | exit 2(`NotFound`) | status 표준 오류 | 첫 배포 수행 |

* 모델 불일치 진단
  * 모델 id: status의 `model`과 `/v1/models`가 `qwen-finetuned`여야 한다. 템플릿과 카탈로그 불일치는 테스트가 막는다.
  * revision: status의 `revision`은 active cluster worker Pod label이다. 같은 Pod의 `prepare-model`이 같은 export id로 검증한 모델을 적재한다.
  * 다운로드 로그의 base 모델 revision과 training run id로 학습 출처를 확인한다.

### 진행 중 변경 교체

* KubeRay v1.6.1 소스 기준 동작(미실행). 관리형 확장의 KubeRay 1.7.0에서는 다시 확인하지 않았다.
  * 진행 중인 `NewCluster` upgrade는 취소할 수 없다. spec을 이전 값으로 되돌려도 그 값으로 새 pending cluster를 만든다.
  * 진행 중에 spec을 바꾸면 새 pending cluster를 만들고 기존 pending cluster는 60초(`rayClusterDeletionDelaySeconds` 기본값) 후 삭제한다.
  * upgrade 중에는 active cluster를 수정하지 않는다.
  * pending RayCluster를 직접 삭제하면 KubeRay가 다시 만든다. 모델 개발자는 RayCluster 삭제 권한이 없다.
* 진행 중인 pending cluster가 GPU 1개를 점유하므로 `deploy.sh`는 여유 부족으로 거부한다. 원인별 조치는 다음과 같다.

| 원인 | 조치 | 영향 |
|------|------|------|
| GPU 노드 확보 지연 | 용량 확보 후 자동 진행 | 없음 |
| 잘못된 revision(모델 검증 실패, vLLM 적재 실패) | 렌더링 결과를 검토한 뒤 직접 적용: `deploy.sh ... --dry-run \| kubectl --context "$AKS_NAME" -n model-serving apply -f -` | 기존 pending cluster가 삭제될 때까지(60초 지연과 Pod 종료 시간) 새 worker Pod 생성이 quota로 거부되고 KubeRay가 재시도 |
| 위 방법으로 해결되지 않음 | `kubectl --context "$AKS_NAME" -n model-serving delete rayservice qwen-finetuned` 후 원하는 revision으로 `deploy.sh` 재실행 | 새 cluster가 준비될 때까지 서빙 중단 |

* 직접 적용은 GPU 여유 확인을 건너뛴다. pending cluster를 교체하는 경우에만 사용한다.
* RayService에 `ray.io/initializing-timeout` annotation을 쓰지 않는다. 시간 초과 시 종료 상태(`InitializingTimeout`)가 되어 RayService 삭제·재생성만 가능하기 때문이다.

## revision 변경과 롤백

* 서빙 revision은 export id다. 같은 RayService에 새 export id로 `deploy.sh`를 실행하면 revision이 바뀐다.
* 롤백은 이전 export id로 `deploy.sh`를 다시 실행하는 것이다. `models/serving/<export-id>/`는 불변이므로 다시 내려받아 검증한다.
* 별칭이 공개 중이면 변경과 롤백 모두 `--allow-published-change`가 필요하다. 전환 후 `publish_model`을 새 `--revision`으로 실행하기 전까지 카탈로그의 `artifactRevision`은 이전 값이다.
* 무중단을 보장하지 않는다.
  * 전환 시점에 진행 중인 요청과 streaming 연결이 끊길 수 있다.
  * GPU 여유가 없으면 변경을 시작하지 않는다. 시작 후 용량이 사라지면 이전 revision만 응답한다.
  * RayService 삭제·재생성은 서빙을 중단한다.
* 변경 중에는 GPU 2개(active 1, pending 1)를 사용한다. 이전 cluster는 전환 후 60초 뒤 삭제된다.

## 검증 기록

### 로컬 검증

* `pytest tests -q`: 221건 통과(서빙 manifest·스크립트 35건, 상태 판정 21건, 인프라 계약 10건 포함)
* `az bicep build --file infra/main.bicep`: exit 0
* Checkov 3.4.14: ARM 통과 99건, 실패 14건. Bicep 통과 27건, 실패 15건, 파싱 제외 3개 파일. [01. IaC 보안 검사](01-prerequisites.md#iac-보안-검사)의 기준 결과와 같고 NSG 규칙 추가로 생긴 실패는 없다.
* 렌더링: `deploy.sh --dry-run`이 RayService 1개를, `gateway.sh --dry-run`이 Gateway와 HTTPRoute를 출력하고 az·kubectl을 호출하지 않음
* 회귀 검출 확인: 다음 항목을 각각 일시 변경했을 때 테스트가 실패하는 것을 확인했다.
  * RayService: `NewCluster` 제거, revision label 제거, `skip-containers` 제거
  * 모델 준비: `servingPrefix` 검사 제거, 다운로드 전 디렉터리 정리 제거
  * 배포: GPU 여유 계산 변경, `deploy.sh`의 여유 확인 호출 제거
  * Gateway: `Programmed` 대기 제거, 경로 일치 방식 변경, 인증서 이름 검사 완화
  * 상태 판정: revision 판정 변경, exit 3 제거, pending cluster Pod 조회 제거
  * 정책·인프라: RBAC 동사 추가, NSG 허용·차단 출처 변경, NGINX 기본 ingress 생성
* 검증 중 발견해 수정한 사항
  * 공개 중인 AKS 별칭의 revision을 `deploy.sh`가 확인 없이 바꿀 수 있었다. 별칭 확인을 추가하고 거부, 승인 시 허용, 같은 revision 재적용 테스트 3건을 추가했다.
  * `prepare-model`이 한 번 실패한 뒤 재시도에서 성공해도 이전 종료 기록(`lastState`) 때문에 실패로 판정했다. 현재 상태만 보도록 고치고 재시도 성공·반복 실패 테스트를 추가했다.

### Azure live 검증 결과

아래는 마지막의 관리형 확장 전환 후 기록을 제외하고 Helm 구성에서 얻은 결과다.

* 환경: [09. 검증 프로필](09-validation.md#검증-프로필). 전체 기록은 [09. Azure live 검증 기록](09-validation.md#azure-live-검증-기록)에 있다.
* App Routing Istio Gateway
  * `kv-gw-cert-serving-https` Pod는 Key Vault에 인증서가 생기기 전까지 `ContainerCreating`이었다. 인증서 등록 뒤 `gateway-tls` Workload Identity로 secret이 동기화됐다.
  * 인증서가 없을 때 Gateway는 `Programmed=True`였지만 `Accepted=False`(`ListenersNotValid`), listener `ResolvedRefs=False`였다. `gateway.sh`가 `Accepted`를 먼저 기다리도록 고쳤다(`88176fb`).
  * LoadBalancer 주소는 `platform-gateway`에만 있고 `privateServingIp` 하나다([09. 격리](09-validation.md#격리)).
  * APIM이 사설 HTTPS endpoint를 인증서 체인·이름 검증을 켠 상태로 호출해 응답을 받았다([08](08-agent-client.md)의 SDK 호출).
* 추론 이미지: 서빙 시작을 막은 결함 3건을 고친 뒤 RayService가 Ready가 됐다.
  * `boto3` 누락(`95983ce`): Ray 2.55.1 `ray.serve.llm`이 S3 파일 시스템 모듈을 항상 import하는데 `ray[llm]` extra에 `boto3`가 없다.
  * FastAPI·Starlette pickle 실패(`69d3408`), Ray Serve 구성 protobuf 디코딩 실패(`a009e77`)
* 서빙(2차 export)
  * Spot `Standard_NC24ads_A100_v4` 확장이 `SkuNotAvailable`로 여러 번 실패했다. RayService를 만든 01:29:39 UTC 이후에도 01:43:20, 02:13:22, 02:43:31 UTC에 실패했다([10. 노드 확장 실패](10-operations-and-cleanup.md#노드-확장-실패)).
  * 노드가 생긴 03:17 UTC부터 RayService Ready(03:29:51 UTC)까지 약 12분 걸렸다.
  * `prepare-model`: Workload Identity로 `models` 컨테이너에서 파일 16개(약 15GB)를 받았다. 노드 회수 뒤 재시작에서는 약 7.5분 걸렸다.
  * vLLM 0.18.0 엔진이 AKS 관리형 GPU 드라이버로 A100 80GB에서 `max_model_len` 8192로 시작했다. 동시 12 요청에서 KV 캐시 사용률은 최대 0.0045였다.
  * `scripts.status --serving --expect-revision <export-id>`: ready, 종료 코드 0
  * 첫 배포가 `--wait` 시간을 넘겼을 때 출력 문구가 틀린 결함을 고쳤다(`6b5613f`).
* Spot 회수 2건(2026-12-12 UTC, 이 RayService 생성 01:29:39 이후)
  * 05:38:54 `PreemptScheduled` → 05:44 새 노드 → 05:53 새 worker `Running`(모델 다운로드 완료)
  * 07:55:40 `PreemptScheduled` → 07:55:45 새 worker Pod 생성 → 08:10:50 `Running`
  * 두 번 모두 단일 replica라 약 15분 동안 응답하지 않았고, 운영자 개입 없이 같은 revision으로 복구됐다.
  * 근거: Log Analytics `KubeEvents`(`PreemptScheduled`)와 `KubePodInventory`(worker Pod 생성·`Running` 시각, 1분 간격 수집)
  * 이전 export를 서빙하던 RayService도 servepool 회수가 2건 있었다.
    * 2026-12-11 23:19:52: 약 16분 뒤 새 worker `Running`
    * 2026-12-12 01:06:33: 대체 worker가 `Pending`인 상태에서 01:29 RayService를 교체하며 삭제
  * 회수 동안 RayService의 `Ready` condition은 True로 남았다. 서빙 가능 여부는 [상태 확인](#상태-확인)의 `status.py`로 판단한다. `status.py`는 활성 worker Pod의 준비 상태를 함께 확인한다.
* Ray Dashboard(`qwen-finetuned-head-svc` port-forward, 07:44 UTC 녹화로 두 번째 회수 전)
  * `Serve` 탭: Controller `HEALTHY`, Proxy `HEALTHY` ×2, 앱 `llm` `RUNNING`, `LLMServer:qwen-finetuned`와 `OpenAiIngress` 각 replica 1개 `HEALTHY`
  * `Cluster` 탭: 노드 3개 중 `ALIVE` 2개(head, GPU worker), `DEAD` 1개(회수된 Spot worker, `Expected termination: received SIGTERM`)
  * GPU worker: `NVIDIA A100 80GB PCIe`, GRAM 74834MiB/81920MiB
  * 두 번째 회수 뒤 head에서 `ray.nodes()`를 조회하면 회수된 worker 2개가 모두 `Alive=False`, `received SIGTERM`이다. 회수마다 `DEAD` 노드가 하나씩 늘어난다.
* 확인하지 않은 항목
  * Key Vault에 같은 이름으로 새 버전을 등록했을 때 Gateway 반영 시점
  * NSG: 관리 호스트에서 `privateServingIp` 직접 호출 차단
  * Cilium NetworkPolicy의 `platform-gateway` → `model-serving` 8000 외 차단
  * revision 변경 중 진행 중 요청 처리
* 관리형 확장 전환 후 revision 전환(2026-12-12 UTC, [09. 관리형 확장 전환 후 재검증](09-validation.md#관리형-확장-전환-후-재검증2026-12-12-utc))
  * 학습-서빙 자동 검사가 `live-export-bcab25`로 서빙 중인 RayService를 `live-export-897042`로 바꿨다.
  * 새 RayCluster worker는 서빙 노드가 생길 때까지 `Insufficient nvidia.com/gpu`로 `Pending`이었고 autoscaler가 서빙 풀을 1→2로 늘렸다. 전환 동안 서빙 GPU 노드 2대가 필요하다.
  * 새 cluster 준비 후 `qwen-finetuned-serve-svc` selector가 새 RayCluster로 바뀌고 이전 RayCluster가 삭제됐다(15:03 UTC경).

## 다음 단계

* [06. 공통 모델 API](06-model-api.md)에서 APIM이 이 사설 HTTPS endpoint와 Foundry 배포를 같은 `/v1` API로 노출한다.
  APIM의 backend 인증서 검증과 서브넷 호출을 이때 확인한다.
