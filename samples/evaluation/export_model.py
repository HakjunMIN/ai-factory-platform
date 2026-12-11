"""Evaluate a LoRA training run and export it as an immutable, versioned serving model.

Runs as the RayJob entrypoint on the Ray head, which has no storage identity. The head starts one Ray task on the
GPU worker, the only pod with the training workload identity, and that task:

1. refuses an export id that is already published in ``artifacts/evaluation`` or ``models/serving``
2. downloads and verifies ``artifacts/training/<runId>`` (adapter and training manifest)
3. downloads and verifies the dataset revision recorded in that manifest
4. downloads the base model at the manifest's ``baseModelRevision`` and merges the adapter with PEFT (bf16, CPU)
5. checks that the merged directory is servable: safetensors only, every shard, tokenizer and chat template
6. evaluates the merged model on the viggo test split with vLLM (greedy decoding)
7. publishes ``artifacts/evaluation/<exportId>`` and then ``models/serving/<exportId>``

Any failure exits non-zero before the serving manifest exists, so an incomplete model is never published.
"""

from __future__ import annotations

import gc
import json
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from samples.common.artifacts import (
    MANIFEST_NAME,
    RUN_ID,
    ArtifactError,
    ArtifactManifest,
    check_export_id,
    check_serving_files,
    check_training_manifest,
    describe_files,
    download_artifact,
    publish_artifact,
    write_evaluation_manifest,
    write_export_manifest,
)
from samples.common.runtime import container_client, required_env, wait_for_gpu_nodes
from samples.evaluation.evaluate import DECODING, generate, load_test_rows, score, summarize

DATASET = "viggo"
WORK_DIR = Path("/tmp/ai-platform")
BASE_MODEL_FILES = ["*.json", "*.safetensors", "merges.txt", "LICENSE"]
NODE_WAIT_SECONDS = 900


def log(message: str) -> None:
    print(f"[export] {message}", flush=True)


def run_export(
    export_id: str,
    training_run_id: str,
    image: str,
    containers: Mapping[str, Any],
    work_dir: Path,
    *,
    fetch_base: Callable[[str, str, Path], None],
    merge: Callable[[Path, Path, Path], None],
    generate: Callable[[Path, Sequence[Mapping[str, str]]], list[str]],
) -> ArtifactManifest:
    export_id = check_export_id(export_id)
    if not isinstance(training_run_id, str) or not RUN_ID.fullmatch(training_run_id):
        raise ArtifactError(f"training run id is invalid: {training_run_id!r}")
    artifacts, datasets, models = containers["artifacts"], containers["datasets"], containers["models"]
    evaluation_prefix, serving_prefix = f"evaluation/{export_id}", f"serving/{export_id}"
    for name, container, prefix in (("artifacts", artifacts, evaluation_prefix), ("models", models, serving_prefix)):
        if container.get_blob_client(f"{prefix}/{MANIFEST_NAME}").exists():
            raise ArtifactError(f"{name}/{prefix} is already published; submit with a new export id")

    work_dir = Path(work_dir)
    adapter_dir, data_dir, base_dir, merged_dir, evaluation_dir = (
        work_dir / name for name in ("adapter", "data", "base", "merged", "evaluation")
    )
    training_prefix = f"training/{training_run_id}"
    log(f"Downloading and verifying artifacts/{training_prefix}")
    training = check_training_manifest(download_artifact(artifacts, training_prefix, adapter_dir), training_prefix)
    log(f"Downloading and verifying datasets/{DATASET}/{training['datasetRevision']}")
    download_artifact(datasets, f"{DATASET}/{training['datasetRevision']}", data_dir)
    rows = load_test_rows(data_dir)

    log(f"Merging the adapter into {training['baseModelId']}@{training['baseModelRevision']}")
    fetch_base(training["baseModelId"], training["baseModelRevision"], base_dir)
    merge(base_dir, adapter_dir, merged_dir)
    model_files = check_serving_files(merged_dir)

    log(f"Evaluating {len(rows)} test examples with vLLM")
    generated = generate(merged_dir, rows)
    if len(generated) != len(rows):
        raise ArtifactError(f"Expected {len(rows)} generations, got {len(generated)}")
    scores = [score(row["output"], text) for row, text in zip(rows, generated)]
    summary = summarize(scores)
    metrics = {
        "exportId": export_id,
        "trainingRunId": training_run_id,
        "baseModelRevision": training["baseModelRevision"],
        "datasetRevision": training["datasetRevision"],
        "exportImage": image,
        "decoding": DECODING,
        **summary,
    }
    log(f"Metrics: {json.dumps(summary)}")
    evaluation_dir.mkdir(parents=True)
    (evaluation_dir / "metrics.json").write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n")
    with open(evaluation_dir / "predictions.jsonl", "w", encoding="utf-8") as stream:
        for row, text, item in zip(rows, generated, scores):
            record = {"input": row["input"], "expected": row["output"], "generated": text, **item}
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    evaluation = write_evaluation_manifest(training, export_id, describe_files(evaluation_dir))
    publish_artifact(artifacts, evaluation_prefix, evaluation_dir, evaluation)
    log(f"Published artifacts/{evaluation_prefix}/{MANIFEST_NAME}")
    export = write_export_manifest(training, export_id, model_files)
    publish_artifact(models, serving_prefix, merged_dir, export)
    log(f"Published models/{serving_prefix}/{MANIFEST_NAME} with {len(export['files'])} files")
    return export


def fetch_base_model(model_id: str, revision: str, destination: Path) -> None:
    from huggingface_hub import snapshot_download

    snapshot_download(repo_id=model_id, revision=revision, local_dir=destination, allow_patterns=BASE_MODEL_FILES)


def merge_adapter(base_dir: Path, adapter_dir: Path, output_dir: Path) -> None:
    """Fold the LoRA weights into the base model on CPU and save safetensors, tokenizer and generation config."""
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    model = AutoModelForCausalLM.from_pretrained(
        base_dir, dtype=torch.bfloat16, low_cpu_mem_usage=True, trust_remote_code=False
    )
    merged = PeftModel.from_pretrained(model, str(adapter_dir)).merge_and_unload()
    merged.save_pretrained(output_dir, safe_serialization=True, max_shard_size="5GB")
    AutoTokenizer.from_pretrained(base_dir, trust_remote_code=False).save_pretrained(output_dir)
    if (base_dir / "LICENSE").is_file():
        shutil.copyfile(base_dir / "LICENSE", output_dir / "LICENSE")
    # vLLM loads the model next in the same process; release the CPU copy first.
    del model, merged
    gc.collect()


def export_on_worker(export_id: str, training_run_id: str, image: str, account: str) -> ArtifactManifest:
    containers = {name: container_client(account, name) for name in ("artifacts", "datasets", "models")}
    return run_export(
        export_id,
        training_run_id,
        image,
        containers,
        WORK_DIR,
        fetch_base=fetch_base_model,
        merge=merge_adapter,
        generate=generate,
    )


def main() -> int:
    export_id = check_export_id(required_env("EXPORT_ID"))
    training_run_id = required_env("TRAINING_RUN_ID")
    image = required_env("INFERENCE_IMAGE")
    account = required_env("AZURE_STORAGE_ACCOUNT_NAME")

    import ray

    ray.init()
    wait_for_gpu_nodes(1, NODE_WAIT_SECONDS, log)
    # max_retries=0: a crashed export must fail the RayJob instead of silently repeating a long merge.
    task = ray.remote(num_gpus=1, max_retries=0)(export_on_worker)
    manifest = ray.get(task.remote(export_id, training_run_id, image, account))
    log(f"Serving revision {export_id}: models/{manifest['servingPrefix']} (evaluation: artifacts/{manifest['evaluationPrefix']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
