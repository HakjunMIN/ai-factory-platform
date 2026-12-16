---
title: 04. 평가와 서빙 모델 export
description: 학습 adapter를 고정 base 모델에 병합하고 viggo test split으로 평가한 뒤 불변 serving revision으로 게시하는 절차
---

## 적용 범위

* 대상: 모델 개발자, 추론 이미지 빌드 담당자, 서빙 revision을 선택하는 운영자
* 범위
  * 산출물 계약 확장: [artifacts.py](../../samples/common/artifacts.py)(`check_training_manifest`, `check_serving_files`, `write_evaluation_manifest`, `write_export_manifest`)
  * 평가: [evaluate.py](../../samples/evaluation/evaluate.py)
  * 병합·평가·게시 작업: [export_model.py](../../samples/evaluation/export_model.py), [rayjob.yaml.tmpl](../../samples/evaluation/rayjob.yaml.tmpl),
    [submit.sh](../../samples/evaluation/submit.sh), [submit_values.py](../../samples/evaluation/submit_values.py)
  * 추론 이미지(평가와 [05. 서빙](05-serving.md) 공용): [Dockerfile](../../samples/serving/Dockerfile), [requirements.in](../../samples/serving/requirements.in),
    [requirements.txt](../../samples/serving/requirements.txt), [.dockerignore](../../.dockerignore)
  * RayJob 공통 실행 함수: [runtime.py](../../samples/common/runtime.py)
* 현재 상태: 단위 테스트, 렌더링, 실제 viggo test split 파싱을 검증했다. 검증 프로필 Azure 배포에서 이미지 build·push, Spot A100 GPU 병합·평가·게시까지 실행했다(아래 [Azure live 검증 결과](#azure-live-검증-결과)).
* 선행 조건
  * [03. 분산 LoRA 학습](03-training.md) 완료, `artifacts/training/<run-id>/manifest.json` 게시
  * `outputs/deployment.json`, `enableGpu=true` 배포, VNet에 연결된 관리 호스트, 모델 개발자 그룹 구성원

## 기준 예제

* 기준: Azure 공식 [Run batch inference with Ray on AKS](https://learn.microsoft.com/azure/aks/ray-batch-inference)
  * 예제 위치: 공식 예제 저장소의 `AKS/examples/kueue-and-ray-on-aks/3-workloads/batch-inference`
  * 학습 예제의 LoRA adapter와 viggo test split으로 vLLM 오프라인 추론을 GPU 1개에서 실행하고 `metrics.json`, `predictions.jsonl`을 게시한다.
* 공식 예제의 평가 지표와 decoding 값(temperature 0, 최대 250 token)을 유지한다. 서빙 revision을 만드는 목적에 맞춰 다음을 변경했다.

| 항목 | 공식 예제 | 이 저장소 | 변경 이유 |
|------|------|------|------|
| adapter 선택 | `lora/latest.txt` 자동 탐색 | `--training-run-id`로 명시 | 이동 포인터 없이 입력 고정 |
| adapter 적용 | vLLM 동적 LoRA(`enable_lora`) | base 모델에 병합한 전체 가중치 | 서빙이 학습 산출물과 Hugging Face에 의존하지 않음 |
| base 모델 | `Qwen/Qwen2.5-7B-Instruct` 최신 | 학습 manifest의 `baseModelRevision` | 학습과 같은 가중치에 병합 |
| 입력 검증 | 없음 | 학습 manifest와 데이터셋 manifest의 SHA-256 대조 | 변조·부분 파일 사용 방지 |
| prompt | instruction을 system, input을 user 메시지로 전송 | LLaMA-Factory 학습 형식(아래 평가 방식) | 학습과 평가 입력을 일치 |
| 지표 | exact match, function match(`(` 앞 문자열) | exact, function, slot match(속성 순서 무시) | function 이름 외 속성 정확도 확인 |
| 실행 방식 | Ray Data `build_processor` | Ray task 1개에서 vLLM `LLM.chat` | GPU 1개 단일 작업, 병합 결과를 바로 평가 |
| 결과 위치 | `llm-pipeline/inference/<job>/` | `artifacts/evaluation/<export-id>/`, `models/serving/<export-id>/` | 평가 기록과 서빙 모델을 분리, 불변 prefix |
| Storage 인증 | head Pod Workload Identity | GPU worker Pod에만 부여 | 실제 Blob을 읽고 쓰는 Pod로 한정 |

## 고정 버전

| 구성 요소 | 값 |
|------|------|
| 기반 이미지 | 학습 이미지와 같은 `mcr.microsoft.com/aks/ai-runtime/ray@sha256:34af29dc0eeccb05269241c1753c48d4aa41eb5d5f67e9865c550e2a6c1889bc` |
| Ray | 2.55.1(`ray[default,data,serve,llm]`) |
| vLLM | 0.18.0 |
| PyTorch | 2.10.0(CUDA 12.8 런타임 wheel) |
| transformers | 4.57.1 |
| PEFT | 0.17.1(학습 lock과 동일) |
| Azure SDK | azure-identity 1.27.1, azure-storage-blob 12.31.1 |

* 전체 의존성 229개를 [requirements.txt](../../samples/serving/requirements.txt)에 고정한다. 재생성 명령은 [requirements.in](../../samples/serving/requirements.in) 상단에 있다.
* vLLM 0.18.0은 `manylinux_2_31` wheel만 제공한다. 이 lock은 학습 lock(`manylinux_2_28`)과 달리 `manylinux_2_34`를 대상으로 생성한다.
* PEFT는 학습 lock과 같은 버전이어야 한다. adapter를 학습한 버전으로 병합하기 위해서다.
* `test_inference_image_uses_pinned_base_and_lock`이 기반 이미지, vLLM·Ray·PyTorch·transformers·PEFT 버전, RayJob `rayVersion`의 불일치를 검출한다.

## 권한

| 작업 | 주체 | 필요 권한 |
|------|------|------|
| 추론 이미지 빌드(`az acr build`) | 이미지 빌드 담당자 | ACR의 Container Registry Tasks Contributor(빌드 실행), AcrPull(digest 조회) |
| RayJob 제출·조회·삭제 | 모델 개발자 그룹 | [02. 모델 개발자 권한](02-platform-bootstrap.md#모델-개발자-권한) |
| 병합·평가 중 Blob 읽기·쓰기 | GPU worker의 `train-workload` service account(training 관리 ID) | `datasets`, `artifacts`, `models` 컨테이너의 Storage Blob Data Contributor(Bicep 할당) |
| 평가 결과 확인(선택) | 결과 확인자 | `artifacts` 컨테이너의 Storage Blob Data Reader |
| 서빙 모델 읽기(05) | serving 관리 ID | `models` 컨테이너의 Storage Blob Data Reader |

* head와 submitter Pod에는 service account 토큰과 Workload Identity를 부여하지 않는다. head는 driver만 실행하고 Blob 작업은 GPU worker의 Ray task가 수행한다.
* serving 관리 ID는 `models`만 읽는다. adapter와 평가 기록이 있는 `artifacts`에는 접근하지 않는다.

## 처리 흐름

1. 추론 이미지를 빌드해 ACR에 push하고 digest를 확인한다.
2. `submit.sh`가 입력을 검증하고 RayJob을 `suspend: true`로 생성한다.
3. Kueue가 `training` 큐 quota를 확인한 뒤 작업을 시작한다. 학습과 큐를 공유하지만 평가·export는 `trainMaxCount`와 무관하게 GPU 1개만 요청한다.
4. head의 `export_model.py`가 GPU 노드 합류를 기다린 뒤 GPU worker에서 Ray task 1개(`num_gpus=1`, 재시도 없음)를 실행한다.
   1. `artifacts/evaluation/<export-id>/` 또는 `models/serving/<export-id>/`에 manifest가 있으면 즉시 실패한다.
   2. `artifacts/training/<run-id>/`를 내려받아 SHA-256을 대조하고 학습 manifest 형식(평가·서빙 prefix가 null인 학습 결과)을 확인한다.
   3. 학습 manifest의 `datasetRevision`으로 `datasets/viggo/<revision>/`을 내려받아 검증하고, `viggo-train`과 같은 열 매핑인지 확인한 뒤 `test.jsonl`을 읽는다.
   4. 학습 manifest의 `baseModelRevision`으로 Hugging Face에서 base 모델(`*.json`, `*.safetensors`, `merges.txt`, `LICENSE`)을 내려받는다.
   5. CPU에서 bf16으로 adapter를 병합하고 safetensors(5GB 단위 분할), tokenizer, generation config를 저장한다.
   6. 병합 결과가 서빙 가능한지 확인한다. 필수 파일, 분할 index의 모든 shard, chat template이 있어야 하고 pickle 형식 가중치(`.bin`, `.pt`, `.pth`, `.pkl`)는 없어야 한다.
   7. vLLM으로 test split 전체를 생성하고 채점한다.
   8. `artifacts/evaluation/<export-id>/`를 게시한 뒤 `models/serving/<export-id>/`를 게시한다.
5. 작업이 끝나면 RayCluster가 바로 삭제된다. RayJob 객체, submitter 로그, Blob 산출물은 남는다. 이유는 [03. 학습](03-training.md#처리-흐름)과 같다.

* 어느 단계든 실패하면 RayJob은 `FAILED`가 되고 serving manifest는 게시되지 않는다.
* 평가 수치로 게시를 막지 않는다. 지표를 확인하고 서빙에 쓸 revision을 고르는 것은 사람의 결정이다(아래 revision 선택).

## 추론 이미지 빌드

> [!IMPORTANT]
> 이미지 build·push는 승인 후 수행한다. vLLM과 CUDA wheel을 포함해 이미지가 크므로 ACR Tasks 원격 빌드(`az acr build`)로 빌드한다.

```bash
ACR_LOGIN_SERVER=$(uv run python -m samples.training.submit_values registry outputs/deployment.json)
ACR_NAME=${ACR_LOGIN_SERVER%%.*}
TAG=$(date -u +%Y%m%d%H%M%S)

az acr build --registry "$ACR_NAME" --platform linux/amd64 \
  -f samples/serving/Dockerfile \
  --build-arg "PIP_INDEX_URL=${PIP_INDEX_URL:-https://pypi.org/simple}" \
  -t "ai-platform/inference:$TAG" .

DIGEST=$(az acr repository show --name "$ACR_NAME" --image "ai-platform/inference:$TAG" --query digest -o tsv)
INFERENCE_IMAGE="$ACR_LOGIN_SERVER/ai-platform/inference@$DIGEST"
echo "$INFERENCE_IMAGE"
```

* 빌드 방식, 레지스트리 네트워크 조건, 빌드 컨텍스트, 사내 PyPI 미러, 태그와 잠금 규칙은 [03. 학습 이미지 빌드](03-training.md#학습-이미지-빌드)와 같다.
* ACR Tasks 에이전트가 인덱스(`pypi.org`)와 wheel 다운로드 주소(`files.pythonhosted.org`)에서 직접 내려받는다. 사내 미러를 지정하면 미러가 wheel까지 제공하고 Azure 에이전트에서 접근할 수 있어야 한다.
  torch, vLLM 등 내려받는 wheel이 수 GB이므로 빌드 시간의 대부분이 다운로드다.
* 이미지에는 `samples/common/`, `samples/evaluation/`, `samples/serving/`만 포함한다. 학습 코드는 포함하지 않는다.
* 실행 사용자는 65532다. `HOME=/tmp/ai-platform`으로 지정해 vLLM·Triton 캐시가 컨테이너 파일 시스템이 아닌 Pod의 emptyDir에 생성되도록 한다.
* vLLM은 Ray task 안에서 실행되므로 `VLLM_WORKER_MULTIPROC_METHOD=spawn`을 설정한다. vLLM 사용 통계 전송(`VLLM_NO_USAGE_STATS`, `VLLM_DO_NOT_TRACK`)은 끈다.
* 같은 이미지를 [05. 서빙](05-serving.md)에서 사용한다. 평가에 쓴 이미지 digest는 `metrics.json`의 `exportImage`에 기록된다.

## 평가·export 제출

> [!IMPORTANT]
> 실제 제출은 GPU 1개를 사용한다. GPU quota와 비용 승인을 확인한 뒤 수행한다. `--dry-run`은 Azure와 클러스터에 접근하지 않는다.

```bash
uv run samples/evaluation/submit.sh outputs/deployment.json \
  --image "$INFERENCE_IMAGE" --training-run-id "$RUN_ID" --dry-run

uv run samples/evaluation/submit.sh outputs/deployment.json \
  --image "$INFERENCE_IMAGE" --training-run-id "$RUN_ID"
```

* 입력 검증(위반 시 Azure·클러스터 접근 전에 종료)
  * `--image`: 배포 outputs의 `acrLoginServer`와 같은 레지스트리, `@sha256:<64자리>` digest. tag는 거부한다.
  * `--training-run-id`: 03에서 게시한 run id. 소문자·숫자·하이픈 40자 이하
  * `--export-id`: 생략하면 `qwen-export-<UTC 시각>-<4자리 16진수>`를 생성한다. 지정하면 소문자·숫자·하이픈 40자 이하이고 `latest`는 거부한다.
  * 배포 outputs의 GPU 비활성 시 `AKS GPU execution is disabled`로 거부한다.
* 제출 순서와 kubectl context 지정은 [03. 학습 제출](03-training.md#학습-제출)과 같다. export id는 RayJob 이름이자 서빙 revision이다.

### RayJob 구성

| 구성 | 값 |
|------|------|
| 큐 | label `kueue.x-k8s.io/queue-name: training`, `suspend: true` |
| 종료 | `shutdownAfterJobFinishes: true`, `ttlSecondsAfterFinished: 0`, `backoffLimit: 0` |
| submitter | `cpupool`, CPU 500m·메모리 1Gi, service account 토큰 미마운트 |
| head | `cpupool`, CPU 2·메모리 8Gi, `num-cpus: "0"`, service account 토큰 미마운트, Workload Identity 없음 |
| GPU worker | `gpu-worker` 1개, GPU 1·CPU 20·메모리 180Gi(request와 limit 동일), `trainpool` nodeSelector·toleration, `train-workload` service account와 Workload Identity label |
| 보안 컨텍스트 | 모든 Pod non-root(UID·GID 65532), seccomp `RuntimeDefault`, 권한 상승 금지, capability 전부 제거 |
| 작업 공간 | `/tmp/ai-platform` emptyDir(adapter, 데이터, base 모델, 병합 모델, 캐시), worker `/dev/shm` 메모리 emptyDir |

* 7B 모델 기준 작업 공간 사용량은 base 모델과 병합 모델 각 약 15GB에 캐시를 더한 크기다. `trainpool` OS 디스크는 256GB다.
* 병합은 CPU 메모리에서 수행한다. bf16 7B 모델(약 15GB)을 적재하므로 worker 메모리 180Gi로 충분하다.

### 평가 방식

* 입력: 학습 manifest가 가리키는 데이터셋 revision의 `test.jsonl`(현재 revision `viggo-b0556a12678a`, 1,083건). 학습에 쓰지 않은 split이다.
* prompt: LLaMA-Factory가 학습 시 만든 형식과 같게 `instruction`과 `input`을 줄바꿈으로 이어 user 메시지 1개로 보낸다.
  병합 모델의 chat template이 Qwen 기본 system prompt를 추가하며, 학습에 쓴 `qwen` template의 기본 system prompt와 같다.
* 공식 예제는 instruction을 system 메시지로 보낸다. 학습 형식과 달라 같은 모델이라도 점수가 다르게 나올 수 있으므로 두 예제의 수치를 직접 비교하지 않는다.
* decoding: `temperature 0.0`, `top_p 1.0`, `max_tokens 250`, `seed 0`, `max_model_len 2048`(학습 `cutoff_len`과 동일). 병합 모델의 `generation_config` 기본값은 평가에 적용되지 않는다.
* 지표(0~1 비율, 소수 4자리)

| 지표 | 기준 |
|------|------|
| `exactMatch` | 앞뒤 공백 제거 후 생성 결과와 정답 문자열이 같음 |
| `functionMatch` | 생성 결과가 `<function>(`로 시작하고 function 이름이 정답과 같음 |
| `slotMatch` | function이 같고 `속성[값]` 집합이 정답과 같음(순서 무시) |

* 예: 정답 `request(specifier[shocking])`, 생성 `request_explanation`이면 세 지표 모두 불일치다. 공식 예제의 function match도 이 경우 불일치로 판정한다.

## 상태 확인

```bash
EXPORT_ID=<export id>
uv run python -m scripts.status "$EXPORT_ID" -n model-training
kubectl --context "$AKS_NAME" -n model-training logs -f "job/$EXPORT_ID"
```

* 상태 값, head 로그, Ray Dashboard 확인 방법은 [03. 상태 확인](03-training.md#상태-확인)과 같다.
* 정상 진행 순서: `queued` → `waiting-for-capacity`(GPU 노드 0 → 1 확장) → `starting` → `running` → `succeeded`
* submitter 로그에 `[export]` 진행 로그와 지표 요약(`Metrics: {...}`)이 출력된다.

### 실패 유형

| 상황 | 결과 | 확인 위치 |
|------|------|------|
| image가 tag이거나 다른 레지스트리, 잘못된 run id·export id, `latest` | 제출 전 거부 | `submit.sh` 표준 오류 |
| GPU 비활성 배포 | 제출 전 거부 | `submit.sh` 표준 오류 |
| 같은 export id의 RayJob 존재 | `kubectl create` 실패(`AlreadyExists`) | `submit.sh` 표준 오류 |
| 같은 export id의 평가 또는 서빙 manifest 존재 | 다운로드 전 `FAILED` | submitter 로그 |
| 학습 산출물 미게시, 해시 불일치, 학습 manifest가 아닌 manifest | `FAILED`, 게시 없음 | submitter 로그 |
| 데이터셋 열 매핑이 학습 형식과 다름 | `FAILED`, 게시 없음 | submitter 로그 |
| Hugging Face 다운로드 실패, 병합 오류 | `FAILED`, 게시 없음 | submitter 로그 |
| 병합 결과에 shard·tokenizer·chat template 누락 또는 pickle 가중치 | vLLM 실행 전 `FAILED` | submitter 로그 |
| vLLM 오류, 생성 건수 불일치 | `FAILED`, 게시 없음 | submitter 로그 |
| 평가 게시 후 서빙 게시 실패 | `FAILED`, 평가 기록만 존재 | submitter 로그 |

* 실패한 작업은 새 export id로 다시 제출한다. 평가 기록만 남은 export id는 재사용할 수 없다.
* 실패 원인을 확인한 뒤 RayJob을 삭제한다.

## 산출물

```text
artifacts/evaluation/<export-id>/
  manifest.json
  metrics.json            exportId, trainingRunId, baseModelRevision, datasetRevision, exportImage, decoding, examples, 지표 3개
  predictions.jsonl       건별 input, expected, generated, exactMatch, functionMatch, slotMatch

models/serving/<export-id>/
  manifest.json
  config.json, generation_config.json
  model-0000N-of-0000M.safetensors, model.safetensors.index.json
  tokenizer.json, tokenizer_config.json, vocab.json, merges.txt 등 tokenizer 파일
  LICENSE
```

* 두 manifest는 학습 manifest의 필드(`runId`, `baseModelRevision`, `datasetRevision`, 학습 `imageDigest`, `trainingConfig`, `adapterPrefix`)를 그대로 유지한다.
  * 평가 manifest: `evaluationPrefix`는 `evaluation/<export-id>`, `servingPrefix`는 null
  * 서빙 manifest: `evaluationPrefix`는 `evaluation/<export-id>`, `servingPrefix`는 `serving/<export-id>`
* 서빙 manifest만 보면 어떤 학습 run, base revision, 데이터 revision, 평가 기록에서 나온 모델인지 추적할 수 있다.
* 결과 확인(관리 호스트, `artifacts` 읽기 권한 필요)

  ```bash
  az storage blob download --account-name "$STORAGE_ACCOUNT" --container-name artifacts \
    --name "evaluation/$EXPORT_ID/metrics.json" --auth-mode login --file /tmp/metrics.json
  python3 -m json.tool /tmp/metrics.json
  ```

## revision 선택과 롤백

* 서빙 revision은 export id다. `latest`, `current` 같은 이동 포인터를 만들지 않는다.
* 운영자는 `metrics.json`과 `predictions.jsonl`을 검토한 뒤 [05. 서빙 배포](05-serving.md#모델-개발자-서빙-배포) 명령에 export id를 명시한다.
* 롤백은 이전 export id를 지정해 다시 배포하는 것이다. 이전 revision의 Blob은 그대로 남아 있으므로 재학습이나 재병합이 필요 없다.
* 같은 export id로 다시 게시할 수 없다. 모델을 바꾸려면 새 export id로 export를 다시 실행한다.
* 저장 공간 정리는 서빙에서 사용하지 않는 export id만 대상으로 운영자가 수행한다.

## 검증 기록

### 로컬 검증

* `pytest tests -q`: 170건 통과(export 계약 48건, 산출물 16건 포함)
* 회귀 검출 확인: 사용 중 export id 거부 제거, chat template 검사 제거, 공식 예제 prompt 형식으로 변경, 서빙 파일 검사 생략,
  head Pod에 identity 부여. 각각 일시 적용 시 테스트가 실패하는 것을 확인했다.
* 렌더링: `submit.sh --dry-run`이 RayJob 1개를 출력하고 az·kubectl을 호출하지 않음. 정책 admission 모의 검사 통과
* 실제 데이터: 고정 revision의 `test.jsonl`(SHA-256 `6bee97a2…c311d`)과 `dataset_info.json`으로 `load_test_rows` 실행
  * 1,083건 적재, 모든 정답의 function 파싱 성공, 정답끼리 채점 시 세 지표 모두 1.0
* 의존성: `uv pip compile`로 lock을 두 번 생성해 229개 항목 일치. `manylinux_2_28` 대상은 vLLM wheel이 없어 해석 실패
* 학습 코드 공통화: `required_env`, `container_client`, GPU 노드 대기를 [runtime.py](../../samples/common/runtime.py)로 이동. 학습 테스트 전체 통과

### Azure live 검증 결과

아래는 마지막의 관리형 확장 전환 후 기록을 제외하고 Helm 구성에서 얻은 결과다.

* 환경: [검증 프로필](09-validation.md#검증-프로필), Spot `Standard_NC24ads_A100_v4`(A100 80GB 1개). 전체 기록은 [09. Azure live 검증 기록](09-validation.md#azure-live-검증-기록)에 있다.
* 첫 export 실패와 수정
  * vLLM 엔진 초기화가 fp8 MoE 경로에서 nixl EP 모듈을 import하다 `ModuleNotFoundError: No module named 'nixl_ep_cu12.nixl_ep_cpp_torch210'`로 실패했다.
  * 원인: `ray[llm]`이 끌어온 nixl 1.5.2에는 torch 2.11 이상용 빌드만 있고 lock의 torch는 2.10.0이다. vLLM은 `nixl_ep` 모듈이 있을 때만 import하므로 패키지가 없으면 이 경로를 건너뛴다.
  * 수정: lock 생성 명령에 `--no-emit-package`로 nixl 3종을 제외하고 회귀 테스트를 추가했다.
* 두 번째 export 성공
  * RayJob 시작부터 완료까지 10분 25초(Spot 노드 확보 포함), vLLM 엔진 초기화 37.5초
  * Ray task 안에서 vLLM 0.18.0 엔진 기동(`spawn`), AKS 관리형 GPU 드라이버와 CUDA 12.8 wheel 호환 확인
  * 지표: 1,083건, `exactMatch` 0.8458, `functionMatch` 0.9501, `slotMatch` 0.8587
  * `artifacts/evaluation/<export-id>/manifest.json`, `models/serving/<export-id>/manifest.json`(파일 15개) 게시. GPU worker Pod의 Workload Identity로 세 컨테이너 읽기·쓰기 확인
* 이미지 관련 공개 사항
  * 빌드 호스트에서 `files.pythonhosted.org`에 접근할 수 없어 첫 이미지는 제3자 공개 PyPI 미러로 빌드했다. lock의 버전 고정과 `pip check`는 그대로 적용됐다.
  * 성공한 export는 그 이미지에서 nixl만 제거한 파생 이미지로 실행했다. 수정된 lock과 패키지 목록이 일치하는 것을 확인했다.
  * 서빙 검증 중 발견한 boto3 누락([05](05-serving.md#azure-live-검증-결과)) 수정 후에는 저장소 Dockerfile 그대로 사내 미러로 다시 빌드했다.
* 확인하지 않은 항목
  * 병합 시간과 최대 메모리, 작업 공간 디스크 사용량(단계별 측정 미실시)
* 관리형 확장 전환 후: export RayJob 두 번 `SUCCEEDED`(13:34:10~13:45:44, 14:33:46~14:45:33 UTC, 각 약 12분). 자동 검사는 평가 manifest의 `runId`·`evaluationPrefix` 일치만 확인했고 지표 값은 기록하지 않았다([09. 관리형 확장 전환 후 재검증](09-validation.md#관리형-확장-전환-후-재검증2026-12-12-utc)).

## 다음 단계

* [05. 사설 HTTPS 모델 서빙](05-serving.md)에서 선택한 export id의 서빙 manifest를 검증해 RayService로 적재한다.
