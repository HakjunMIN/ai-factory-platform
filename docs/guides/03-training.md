---
title: 03. 분산 LoRA 학습
description: viggo 데이터셋 게시, 학습 이미지 빌드, Kueue 학습 큐로 KubeRay RayJob을 제출해 Qwen2.5-7B LoRA adapter를 게시하는 절차
---

## 적용 범위

* 대상: 모델 개발자, 학습 이미지 빌드 담당자
* 범위
  * 산출물 계약과 Blob 게시: [artifacts.py](../../samples/common/artifacts.py)
  * 데이터 준비: [prepare_data.py](../../samples/training/prepare_data.py)
  * 학습 이미지: [Dockerfile](../../samples/training/Dockerfile), [requirements.in](../../samples/training/requirements.in),
    [requirements.txt](../../samples/training/requirements.txt), [.dockerignore](../../.dockerignore)
  * 학습 작업: [train.py](../../samples/training/train.py), [rayjob.yaml.tmpl](../../samples/training/rayjob.yaml.tmpl),
    [submit.sh](../../samples/training/submit.sh), [submit_values.py](../../samples/training/submit_values.py)
* 현재 상태: 단위 테스트, 렌더링, 로컬 Blob 에뮬레이터(Azurite) 게시 검증을 완료했다. 검증 프로필 Azure 배포에서 이미지 build·push, 데이터 업로드, Spot A100 2 GPU 학습까지 실행했다(아래 [Azure live 검증 결과](#azure-live-검증-결과)). 4 GPU 학습은 실행하지 않았다.
* 선행 조건
  * [02. 플랫폼 부트스트랩](02-platform-bootstrap.md) 완료, `enableGpu=true` 배포
  * `outputs/deployment.json`([02. 배포](02-platform-bootstrap.md#배포)에서 생성)
  * 모델 개발자 그룹 구성원, VNet에 연결된 관리 호스트([검증 프로필](09-validation.md#검증-프로필)은 허용된 운영자 PC)

## 기준 예제

* 기준: Azure 공식 [Train an LLM with Ray on AKS](https://learn.microsoft.com/azure/aks/ray-train-llm)
  * Qwen2.5-7B-Instruct, viggo 데이터셋, LLaMA-Factory, Ray Train worker `trainMaxCount`개(기본 4, 검증 프로필 2, worker당 GPU 1개)
  * 상위 문서: [Ray on AKS 개요](https://learn.microsoft.com/azure/aks/ray-overview), [Kueue 큐 구성](https://learn.microsoft.com/azure/aks/configure-ray-kueue-queues)
* 학습 인자는 공식 예제 값을 유지한다. 운영 요건에 맞춰 다음을 변경했다.

| 항목 | 공식 예제 | 이 저장소 | 변경 이유 |
|------|------|------|------|
| 학습 코드 전달 | ConfigMap | 이미지에 포함, digest로 실행 | 코드와 의존성을 하나의 불변 식별자로 고정 |
| 입력 데이터 | `llm-pipeline/data/` | `datasets/viggo/<revision>/` + manifest | 내용 기반 revision, 파일별 SHA-256 검증 |
| 산출물 | `lora/<job>/`, `lora/latest.txt` 갱신 | `artifacts/training/<run-id>/` + manifest, 이동 포인터 없음 | 불변 prefix, 덮어쓰기 금지 |
| 산출물 수집 | 체크포인트 디렉터리 업로드 | adapter 파일이 있는 체크포인트 1개만 게시 | adapter 누락 게시 방지 |
| namespace, 큐 | `ray`, `default` | `model-training`, `training` | 02의 격리 정책과 학습 전용 quota |
| 제출 | `kubectl apply` | `kubectl create` | run id 재사용 금지, 모델 개발자는 RayJob 수정 권한 없음 |
| Storage 인증 | Workload Identity | Workload Identity, head Pod에만 부여 | 최소 권한 |
| 기본 모델 | 최신 revision | revision 고정, `trust_remote_code: false` | 재현성, 원격 코드 실행 차단 |
| 실험 기록 | 기본 reporter | `report_to: none` | 외부 전송 차단 |

## 출처와 라이선스

| 대상 | 출처 | 고정 값 | 라이선스 |
|------|------|------|------|
| 기본 모델 | Hugging Face `Qwen/Qwen2.5-7B-Instruct` | revision `a09a35458c702b33eeacc393d103063234e8bc28` | Apache-2.0 |
| 데이터셋 | viggo, GEM/viggo(Juraska et al., 2019), `https://viggo-ds.s3.amazonaws.com/` | revision `viggo-b0556a12678a` | CC-BY-SA-4.0 |

* 데이터셋 원본 파일 SHA-256

  | 파일 | SHA-256 |
  |------|------|
  | `train.jsonl` | `a6def4655a053e4a6844c01d9c5cc78d6097a1f8b6870e3b3795dddb5ebb9678` |
  | `val.jsonl` | `ef265629e60ab5cef84e574ed7d022379c0ff6568d7030d740d3361dc3af4ddf` |
  | `test.jsonl` | `6bee97a2ca59bb1b54b0f0f5e8a4dafcbe458047cc28b7c8e7fd70c15d1c311d` |
  | `dataset_info.json` | `dc3f020d20d8e6c665e392fbe343b856b0c4a996d77485b1ff582f1019aeab9a` |

* revision은 정규화한 파일 목록(경로와 SHA-256)의 해시 앞 12자리다. 내용이 같으면 같은 revision, 바뀌면 다른 revision이 된다.
* CC-BY-SA-4.0 데이터로 학습한 adapter의 배포 조건은 조직 법무 기준으로 확인한다.

## 고정 버전

| 구성 요소 | 값 |
|------|------|
| 기반 이미지 | `mcr.microsoft.com/aks/ai-runtime/ray@sha256:34af29dc0eeccb05269241c1753c48d4aa41eb5d5f67e9865c550e2a6c1889bc` |
| 기반 이미지 내용 | Azure Linux, Python 3.12, Ray 2.55.1, CUDA 13.0 toolkit, 사용자 `nonroot`(65532) |
| PyTorch | 2.10.0(CUDA 12.8 런타임 wheel) |
| LLaMA-Factory | 0.9.4 |
| transformers | 4.57.1 |
| Azure SDK | azure-identity 1.27.1, azure-storage-blob 12.31.1 |

* 전체 의존성 169개를 [requirements.txt](../../samples/training/requirements.txt)에 고정한다. 재생성 명령은 [requirements.in](../../samples/training/requirements.in) 상단에 있다.
* LLaMA-Factory 0.9.5는 Ray Train 대신 `ray.remote` worker를 쓰고 `MASTER_ADDR` 기본값이 head 주소다.
  head가 `num-cpus 0`이고 GPU가 없는 이 구성과 맞지 않아 공식 예제와 같은 0.9.4로 고정한다.
* transformers 4.57.1은 LLaMA-Factory 0.9.4 상한(4.57.1 이하)과 [05. 서빙](05-serving.md)의 vLLM 0.18.0 범위(4.56 이상 5 미만)를 함께 만족한다.
* 버전 변경 시 [versions.json](../../config/versions.json)과 `requirements.in`을 함께 바꾸고 lock을 재생성한 뒤 테스트한다.
  `test_training_image_uses_pinned_base_and_lock`이 기반 이미지, lock, RayJob `rayVersion`의 불일치를 검출한다.

## 권한

| 작업 | 주체 | 필요 권한 |
|------|------|------|
| 데이터셋 게시 | 데이터 업로드 주체 | `datasets` 컨테이너의 Storage Blob Data Contributor |
| 학습 이미지 빌드(`az acr build`) | 이미지 빌드 담당자 | ACR의 Container Registry Tasks Contributor(빌드 실행), AcrPull(digest 조회) |
| RayJob 제출·조회·삭제 | 모델 개발자 그룹 | [02. 모델 개발자 권한](02-platform-bootstrap.md#모델-개발자-권한) |
| 학습 중 Blob 읽기·쓰기 | `train-workload` service account(training 관리 ID) | `datasets`, `artifacts`, `models` 컨테이너의 Storage Blob Data Contributor(Bicep 할당) |
| 결과 확인(선택) | 결과 확인자 | `artifacts` 컨테이너의 Storage Blob Data Reader |

* 모델 개발자 그룹에는 Storage 역할을 할당하지 않는다. 결과 확인 권한이 필요하면 운영자가 별도로 할당한다.
* Storage와 ACR은 공용 네트워크 접근을 차단한다. 업로드, 빌드 요청, 결과 확인은 관리 호스트에서 수행한다.
  [검증 프로필](09-validation.md#검증-프로필)은 `operatorIpRanges`에 포함된 운영자 PC에서 수행한다.

## 처리 흐름

1. 관리 호스트에서 데이터셋을 내려받아 검증하고 `datasets/viggo/<revision>/`에 게시한다.
2. 학습 이미지를 빌드해 ACR에 push하고 digest를 확인한다.
3. `submit.sh`가 입력을 검증하고 RayJob을 `suspend: true`로 생성한다.
4. Kueue가 `training` 큐 quota를 확인한 뒤 작업을 시작한다. head와 submitter는 `cpupool`, GPU worker `trainMaxCount`개는 `trainpool`에 배치된다.
5. head에서 `train.py`가 실행된다.
   1. `artifacts/training/<run-id>/manifest.json`이 이미 있으면 즉시 실패한다.
   2. `datasets/viggo/<revision>/`를 내려받아 manifest의 크기·SHA-256과 대조한다.
   3. Ray object store로 GPU 노드(`--workers`개)에 데이터를 복사하고 노드별 SHA-256을 다시 확인한다.
   4. `llamafactory-cli train`을 Ray 모드(`USE_RAY=1`)로 실행한다. 각 worker가 Hugging Face에서 고정 revision 모델을 내려받는다.
   5. adapter 파일 2개(`adapter_config.json`, `adapter_model.safetensors`)가 모두 있는 체크포인트를 정확히 1개 찾는다.
   6. 파일 목록과 SHA-256으로 manifest를 만들고 `artifacts/training/<run-id>/`에 게시한다.
6. 작업이 끝나면 RayCluster가 바로 삭제된다. RayJob 객체, submitter 로그, Blob 산출물은 남는다.
   * Kueue는 작업 종료 시점에 큐 할당량을 반환한다. 클러스터가 남아 GPU를 계속 잡고 있으면 바로 다음에 승인된 작업(예: 내보내기)의 worker Pod가 namespace GPU ResourceQuota에 막힌다. 그래서 `ttlSecondsAfterFinished`를 0으로 둔다.

* 어느 단계든 실패하면 프로세스가 0이 아닌 값으로 종료하고 RayJob은 `FAILED`가 된다. 이때 manifest는 게시되지 않는다.

## 데이터 준비

```bash
uv run python -m samples.training.prepare_data --output build/viggo
```

* 출력: 마지막 줄에 revision(`viggo-b0556a12678a`), `build/viggo/`에 정규화한 파일, `build/viggo.manifest.json`에 manifest
* 처리
  * 원본 4개 파일의 SHA-256을 고정 값과 대조한다. 불일치하면 출력 디렉터리를 만들지 않고 종료한다.
  * `dataset_info.json`의 `file_name`을 파일 이름만 남기도록 바꾼다. 고정 목록에 없는 파일을 참조하면 거부한다.
  * `--output` 경로가 이미 있으면 거부한다.
* `build/`는 `.gitignore` 대상이다.

게시는 관리 호스트에서 수행한다.

```bash
az login
uv run python -m samples.training.prepare_data --output build/viggo-publish --upload outputs/deployment.json
```

* 인증: `DefaultAzureCredential`(Azure CLI 로그인 사용). Shared Key는 비활성이다.
* 같은 revision이 이미 게시되어 있고 파일 목록이 같으면 `already published`를 출력하고 정상 종료한다. 파일 목록이 다르면 오류로 종료한다.
* 내용 파일을 먼저 올리고, 업로드된 이름·크기가 manifest와 정확히 같을 때만 `manifest.json`을 마지막에 올린다.
  manifest가 없는 prefix는 학습이 읽지 않으므로, 업로드가 중간에 실패하면 같은 명령을 다시 실행한다.

## 학습 이미지 빌드

> [!IMPORTANT]
> 이미지 build·push는 승인 후 수행한다. PyTorch CUDA wheel을 포함해 이미지가 크므로 ACR Tasks 원격 빌드(`az acr build`)로 빌드한다.

```bash
ACR_LOGIN_SERVER=$(uv run python -m samples.training.submit_values registry outputs/deployment.json)
ACR_NAME=${ACR_LOGIN_SERVER%%.*}
TAG=$(date -u +%Y%m%d%H%M%S)

az acr build --registry "$ACR_NAME" --platform linux/amd64 \
  -f samples/training/Dockerfile \
  --build-arg "PIP_INDEX_URL=${PIP_INDEX_URL:-https://pypi.org/simple}" \
  -t "ai-platform/training:$TAG" .

DIGEST=$(az acr repository show --name "$ACR_NAME" --image "ai-platform/training:$TAG" --query digest -o tsv)
TRAINING_IMAGE="$ACR_LOGIN_SERVER/ai-platform/training@$DIGEST"
echo "$TRAINING_IMAGE"
```

* 빌드는 Azure의 `linux/amd64` 에이전트에서 실행하고 결과를 같은 레지스트리에 push한다. 로컬 Docker와 QEMU 에뮬레이션이 필요 없고, PyPI 다운로드가 사내 네트워크의 TLS 검사를 거치지 않는다.
  * 로컬 `docker build`의 `[3/6] RUN ... pip install` 단계가 `SSLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] ...'))`로 실패하는 문제가 이 TLS 검사 때문이다.
  * 검증 프로필 기준 소요 시간은 약 12분이다.
* ACR Tasks 에이전트가 레지스트리에 접근할 수 있어야 한다. 네트워크 설정은 [README의 네트워크 접근 참고 사항](../../README.md#네트워크-접근-참고-사항)을 따른다.
* 빌드 컨텍스트는 저장소 루트다. [.dockerignore](../../.dockerignore)가 허용 목록 방식으로 `samples/common/`, `samples/training/`만 포함한다. `.env*`, `*.pem`, `*.key`, 캐시는 제외한다. `az acr build`도 `.dockerignore`를 적용해 업로드한다(약 33KiB).
* `PIP_INDEX_URL`은 셸 환경변수 값을 쓰고, 없으면 `https://pypi.org/simple`을 쓴다. 사내 PyPI 미러는 `export PIP_INDEX_URL=<미러 URL>`로 지정하되 Azure 에이전트에서 접근할 수 있어야 한다.
  build arg는 이미지 이력과 ACR Tasks 실행 로그에 남으므로 자격 증명을 넣지 않는다.
* 실행 로그는 `az acr task logs --registry "$ACR_NAME" --run-id <Run ID>`로 다시 볼 수 있다.
* 빌드는 lock 파일을 `--only-binary=:all:`로 설치하고 `pip check`로 의존성 충돌을 확인한다.
* 실행 사용자는 65532이고 `PYTHONPATH=/opt/ai-platform`, `HF_HOME=/tmp/ai-platform/hf`, `RAY_TRAIN_V2_ENABLED=0`을 설정한다.
* 태그는 빌드마다 새 값을 쓰고 기존 태그를 옮기지 않는다.
  ACR 보존 정책은 태그 없는 manifest를 30일 후 삭제한다. 태그를 옮기면 이전 digest가 삭제되어 과거 학습을 같은 이미지로 재현할 수 없다.
* 재현에 쓰는 이미지는 잠금을 권장한다.

  ```bash
  az acr repository update --name "$ACR_NAME" --image "ai-platform/training:$TAG" \
    --write-enabled false --delete-enabled false
  ```

## 학습 제출

> [!IMPORTANT]
> 실제 제출은 GPU `trainMaxCount`개(기본 4, 검증 프로필 2)를 사용한다. GPU quota와 비용 승인을 확인한 뒤 수행한다. `--dry-run`은 Azure와 클러스터에 접근하지 않는다.

```bash
uv run samples/training/submit.sh outputs/deployment.json \
  --image "$TRAINING_IMAGE" --dataset-revision viggo-b0556a12678a --dry-run

uv run samples/training/submit.sh outputs/deployment.json \
  --image "$TRAINING_IMAGE" --dataset-revision viggo-b0556a12678a
```

* 입력 검증(위반 시 Azure·클러스터 접근 전에 종료)
  * `--image`: 배포 outputs의 `acrLoginServer`와 같은 레지스트리, `@sha256:<64자리>` digest. tag는 거부한다.
  * `--dataset-revision`: `<이름>-<12자리 16진수>` 형식. `latest`, `main` 같은 이동 값은 거부한다.
  * `--run-id`: 생략하면 `qwen-lora-<UTC 시각>-<4자리 16진수>`를 생성한다. 지정하면 소문자·숫자·하이픈 40자 이하
  * 배포 outputs의 GPU 비활성 시 `AKS GPU execution is disabled`로 거부한다.
* 제출 순서: outputs 검증 → 렌더링 → `az aks get-credentials` → `kubelogin convert-kubeconfig -l azurecli` → `kubectl create`
* 모든 kubectl 호출에 `--context <AKS 이름>`을 지정한다.
* 제출 후 상태·로그 확인 명령을 표준 오류로 출력한다.

### RayJob 구성

| 구성 | 값 |
|------|------|
| 큐 | label `kueue.x-k8s.io/queue-name: training`, `suspend: true` |
| 종료 | `shutdownAfterJobFinishes: true`, `ttlSecondsAfterFinished: 0`, `backoffLimit: 0`(실패 시 RayJob 재시도 없음) |
| submitter | `cpupool`, CPU 500m·메모리 1Gi, service account 토큰 미마운트 |
| head | `cpupool`, CPU 2·메모리 8Gi, `num-cpus: "0"`(학습 task 미배치), `train-workload` service account와 Workload Identity label |
| GPU worker | `gpu-workers` `trainMaxCount`개(replicas·최소·최대 동일), worker당 GPU 1·CPU 20·메모리 180Gi(request와 limit 동일), `trainpool` nodeSelector·toleration, Spot toleration, service account 토큰 미마운트 |
| 보안 컨텍스트 | 모든 Pod non-root(UID·GID 65532), seccomp `RuntimeDefault`, 권한 상승 금지, capability 전부 제거 |
| 작업 공간 | `/tmp/ai-platform` emptyDir(데이터, 모델 캐시, 체크포인트), `/dev/shm` 메모리 emptyDir |

* Workload Identity는 Storage에 접근하는 head에만 부여한다. worker는 Ray object store로 데이터를 받는다.
* worker 수는 제출 시 배포 outputs의 `trainMaxCount`로 정한다. 같은 값이 entrypoint 인수 `--workers`로 `train.py`에 전달되어 Ray Train worker 수가 된다.
  Kueue `training-gpu` quota도 같은 값으로 렌더링되므로([GPU 상한 동기화](02-platform-bootstrap.md#gpu-상한-동기화)) 한 번에 학습 1개만 승인된다.
* ephemeral-storage request는 지정하지 않는다. `training` ClusterQueue가 이 자원을 다루지 않아 지정하면 승인되지 않는다.
* worker 요청은 `Standard_NC24ads_A100_v4`(vCPU 24, 메모리 220GiB, A100 1개) 기준이다. 다른 GPU SKU를 쓰면 worker 요청과 [학습 큐](02-platform-bootstrap.md#학습-큐) quota를 함께 조정한다.
* `/dev/shm`에는 크기 제한을 두지 않는다. Ray object store 기본 크기가 Pod 메모리 limit의 30%이고, 메모리 emptyDir 사용량은 Pod 메모리 limit에 포함된다.

### 학습 설정

| 항목 | 값 |
|------|------|
| 방식 | SFT, LoRA rank 8, 대상 모듈 전체(`lora_target: all`) |
| 데이터 | `viggo-train` 최대 1,000건, 평가 `viggo-val`, template `qwen`, `cutoff_len` 2048 |
| 최적화 | 학습률 1.0e-4, cosine, warmup 0.1, epoch 5, bf16 |
| 배치 | GPU당 1, gradient accumulation 8, worker `--workers`(`PACK` 배치). 유효 배치 크기는 worker 4개 32, 2개 16 |
| 저장·평가 | 500 step마다, 학습 종료 시 저장 |

* 전체 설정은 [train.py](../../samples/training/train.py)의 `training_config()`이고 manifest의 `trainingConfig`에 그대로 기록한다.
* worker 수가 다르면 유효 배치 크기와 step 수가 달라지므로 결과를 비교할 때 manifest의 `trainingConfig.ray_num_workers`를 함께 확인한다.
* 같은 이미지 digest, 데이터 revision, 설정으로 다시 실행해도 GPU 연산의 비결정성 때문에 가중치가 비트 단위로 같지는 않다.

## 상태 확인

```bash
RUN_ID=<run id>
AKS_NAME=<AKS 이름>
uv run python -m scripts.status "$RUN_ID" -n model-training

kubectl --context "$AKS_NAME" -n model-training get rayjob "$RUN_ID" -w
kubectl --context "$AKS_NAME" -n model-training get workload -w
kubectl --context "$AKS_NAME" -n model-training logs -f "job/$RUN_ID"

CLUSTER=$(kubectl --context "$AKS_NAME" -n model-training get rayjob "$RUN_ID" -o jsonpath='{.status.rayClusterName}')
kubectl --context "$AKS_NAME" -n model-training logs -f -c ray-head -l "ray.io/node-type=head,ray.io/cluster=$CLUSTER"
```

* 상태 값과 조치는 [02. 작업 상태 확인](02-platform-bootstrap.md#작업-상태-확인)을 따른다.
* 정상 진행 순서: `queued` → `waiting-for-capacity`(GPU 노드 0 → `trainMaxCount` 확장) → `starting` → `running` → `succeeded`
* submitter 로그(`job/<run-id>`)에는 `train.py`의 `[train]` 진행 로그와 LLaMA-Factory 학습 로그가 포함된다.
* 클러스터에 Container insights가 없다. head와 worker 로그는 작업 종료와 함께 RayCluster가 삭제되면 사라지므로 실행 중에 확인하거나 저장한다.

### Ray Dashboard

```bash
RUN_ID=<run id>
AKS_NAME=<AKS 이름>
CLUSTER=$(kubectl --context "$AKS_NAME" -n model-training get rayjob "$RUN_ID" -o jsonpath='{.status.rayClusterName}')
kubectl --context "$AKS_NAME" -n model-training port-forward "svc/$CLUSTER-head-svc" 8265:8265
```

* port-forward를 실행한 터미널을 열어 둔 채 브라우저에서 `http://localhost:8265`에 접속한다. `Ctrl+C`로 종료한다.
* head Pod가 `Running`이 된 뒤 실행한다. RayCluster가 생성되기 전에는 head service가 없어 port-forward가 실패한다.
* 작업이 끝나면 RayCluster와 head service가 바로 삭제되므로(`ttlSecondsAfterFinished: 0`) port-forward도 끊긴다. 대시보드는 실행 중에만 볼 수 있다.
* 로컬 8265 포트가 사용 중이면 `18265:8265`처럼 로컬 포트를 바꾸고 `http://localhost:18265`에 접속한다.
* 모델 개발자 그룹은 `model-training` namespace에서 port-forward 권한이 있다([02. 모델 개발자 권한](02-platform-bootstrap.md#모델-개발자-권한)).

### 실패 유형

| 상황 | 결과 | 확인 위치 |
|------|------|------|
| image가 tag이거나 다른 레지스트리, 잘못된 revision·run id | 제출 전 거부 | `submit.sh` 표준 오류 |
| GPU 비활성 배포 | 제출 전 거부 | `submit.sh` 표준 오류 |
| 같은 run id의 RayJob 존재 | `kubectl create` 실패(`AlreadyExists`) | `submit.sh` 표준 오류 |
| 같은 run id의 산출물 존재 | 학습 시작 전 `FAILED` | submitter 로그 |
| 데이터 revision 미게시, 해시 불일치 | `FAILED`, 게시 없음 | submitter 로그 |
| GPU quota·노드 부족 | `waiting-for-capacity` 지속 | `scripts.status`, Workload 이벤트 |
| 이미지 pull 실패 | `blocked` | `scripts.status` 상세 |
| 승인 후 GPU worker Pod가 생성되지 않음(`exceeded quota: gpu`) | `starting` 지속, 이전 클러스터 삭제 후 KubeRay 재시도 간격(최대 약 16분)만큼 지연 | RayCluster 이벤트 `FailedToCreateWorkerPod`, 남아 있는 다른 RayCluster |
| head 기준 900초 안에 GPU 노드 `--workers`개 미합류 | `FAILED` | submitter 로그 |
| 학습 프로세스 오류 | `FAILED`, 게시 없음 | submitter·head 로그 |
| adapter 체크포인트가 1개가 아님 | `FAILED`, 게시 없음 | submitter 로그 |
| 업로드 실패 | `FAILED`, manifest 미게시 | submitter 로그 |

* worker Pod가 `exceeded quota: gpu`로 막혔다면 모델 개발자는 run id, RayCluster 이름과 이벤트를 플랫폼 관리자에게 전달한다. [모델 개발자 Role](../../platform/policies/rbac.yaml)은 RayCluster 조회만 허용한다.
* **플랫폼 관리자**는 GPU를 사용하던 다른 RayCluster가 삭제됐는지 확인한 뒤 `CLUSTER`에 대기 중인 RayCluster 이름을 설정한다. 다음 명령은 `patch` 권한으로 annotation을 갱신해 KubeRay가 바로 다시 조정하게 한다.

  ```bash
  kubectl --context "$AKS_NAME" -n model-training annotate raycluster "$CLUSTER" ai-platform/requeue="$(date -u +%s)" --overwrite
  ```

* 실패한 작업은 새 run id로 다시 제출한다. manifest가 없는 prefix의 내용 파일은 어떤 단계도 읽지 않는다.
* 실패 원인을 확인한 뒤 RayJob을 삭제한다.

  ```bash
  kubectl --context "$AKS_NAME" -n model-training delete rayjob "$RUN_ID"
  ```

## 산출물

```text
artifacts/training/<run-id>/
  manifest.json
  adapter_config.json
  adapter_model.safetensors
  ...                     체크포인트의 나머지 파일(optimizer·scheduler 상태, trainer_state.json 등)
```

* manifest 필드: `schemaVersion`(1), `runId`, `baseModelId`, `baseModelRevision`, `datasetRevision`, `imageDigest`, `trainingConfig`, `adapterPrefix`,
  `evaluationPrefix`(null), `servingPrefix`(null), `files[]`(`path`, `sizeBytes`, `sha256`)
* `files[].path`는 prefix 기준 상대 경로다. manifest는 덮어쓰지 않는다. 평가·export 단계는 별도 prefix에 새 manifest를 게시한다.
* 소비 측은 manifest를 먼저 읽고 파일 목록·크기·SHA-256이 모두 일치할 때만 사용한다. 불일치하면 사용하지 않는다.
* 결과 확인(관리 호스트, `artifacts` 읽기 권한 필요)

  ```bash
  STORAGE_ACCOUNT=<배포 outputs의 storageAccountName>
  az storage blob list --account-name "$STORAGE_ACCOUNT" --container-name artifacts \
    --prefix "training/$RUN_ID/" --auth-mode login -o table
  ```

## 검증 기록

### 로컬 검증

* `pytest tests -q`: 122건 통과(학습 계약 32건, 산출물 16건 포함)
* 렌더링: `submit.sh --dry-run`이 RayJob 1개를 출력하고 az·kubectl을 호출하지 않음. 정책 admission 모의 검사 통과
* 데이터: 실제 원본으로 `prepare_data`를 실행해 revision `viggo-b0556a12678a` 생성. 같은 출력 경로 재실행은 거부
* 의존성: `uv pip compile`로 lock을 다시 생성해 기존 결과와 169개 항목 일치
* Azurite(로컬 Blob 에뮬레이터)와 실제 `azure-storage-blob` SDK로 확인한 항목

| 항목 | 결과 |
|------|------|
| manifest 없는 prefix 다운로드 | 거부 |
| prefix에 manifest 외 blob 존재 | 게시 거부 |
| 부분 업로드 후 재시도 | 내용 파일 덮어쓰기 후 게시. manifest는 마지막에 생성 |
| 같은 prefix 재게시 | 거부 |
| 다운로드 왕복 | 모든 파일 바이트 일치 |
| `train.py` 전체 흐름(Ray와 `llamafactory-cli`는 대체 구현) | 데이터 검증, adapter 수집, `artifacts/training/<run-id>/` 게시 |
| 게시 후 adapter 변조 | 다운로드 시 SHA-256 불일치로 거부, 임시 디렉터리 정리 |

### Azure live 검증 결과

아래는 마지막의 관리형 확장 전환 후 기록을 제외하고 Helm 구성에서 얻은 결과다.

* 환경: [검증 프로필](09-validation.md#검증-프로필), 학습 worker 2개, 각 Spot `Standard_NC24ads_A100_v4`(A100 80GB 1개). 전체 기록은 [09. Azure live 검증 기록](09-validation.md#azure-live-검증-기록)에 있다.
* 흐름: 제출(suspend) → Kueue 승인 → autoscaler `TriggeredScaleUp` trainpool 0→2 → 실행 → `SUCCEEDED`
  * RayJob 시작부터 완료까지 24분(Spot 노드 2대 확보, 이미지 pull, 모델 다운로드 포함)
  * `artifacts/training/<run-id>/`에 manifest, adapter(`adapter_model.safetensors` 약 80MB), tokenizer 파일 게시
* 확인한 항목: 노드의 이미지 pull, AKS 관리형 GPU 드라이버와 PyTorch CUDA 12.8 wheel 호환, Ray job driver의 Workload Identity로 Storage 읽기·쓰기, 2노드 학습 완료
* 이미지 공개 사항: 빌드 호스트에서 `files.pythonhosted.org`에 접근할 수 없어 학습 이미지는 제3자 공개 PyPI 미러로 빌드했다. lock의 버전 고정과 `pip check`는 그대로 적용됐다. 운영 이미지는 사내 미러나 공식 PyPI로 다시 빌드한다.
* 운영 중 관찰
  * export 단계에서 Spot `Standard_NC24ads_A100_v4` 확장이 한 번 `SkuNotAvailable`로 실패했고 autoscaler 재시도로 확보됐다. Spot 용량은 quota와 별개다.
* 확인하지 않은 항목
  * 단계별 시간(이미지 pull, Hugging Face 모델 다운로드)과 egress 양
  * 체크포인트 파일 구성(학습 성공만 확인)
  * 4 GPU 학습
* 관리형 확장 전환 후(KubeRay `1.7.0-aks.0.1.3`, Kueue `0.19.10-aks.0.9.5`): 학습-서빙 자동 검사의 학습 RayJob이 두 번 `SUCCEEDED`였다. 2차는 14:04:38~14:32:23 UTC(27분 45초). 1차는 Spot 용량 부족으로 Kueue `PodsReadyTimeout` evict와 재승인을 거쳤다([09. 관리형 확장 전환 후 재검증](09-validation.md#관리형-확장-전환-후-재검증2026-12-12-utc)).

## 다음 단계

* [04. 평가와 서빙 모델 export](04-evaluation-and-export.md)에서 이 manifest를 입력으로 평가, adapter 병합, 서빙용 export를 수행한다.
