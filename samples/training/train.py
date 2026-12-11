"""Distributed LoRA SFT of Qwen2.5-7B-Instruct on viggo with LLaMA-Factory and Ray Train.

Adapted from the AKS KubeRay LLM fine-tuning sample (llm_training.py). Runs as the RayJob entrypoint on the
Ray head, the only pod with the training workload identity:

1. download and verify the pinned dataset revision from the ``datasets`` container
2. copy it to every GPU node through the Ray object store and verify each copy
3. run ``llamafactory-cli train`` in Ray mode (``--workers`` TorchTrainer workers with 1 GPU each)
4. collect the adapter from the node that holds it and publish it with a manifest to ``artifacts``

Any failure exits non-zero, so the RayJob ends FAILED and no manifest is published.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from samples.common.artifacts import (
    ADAPTER_FILES,
    MANIFEST_NAME,
    ArtifactError,
    check_training_run,
    describe_files,
    download_artifact,
    publish_artifact,
    safe_relative_path,
    write_training_manifest,
)
from samples.common.runtime import container_client, required_env, wait_for_gpu_nodes

BASE_MODEL_ID = "Qwen/Qwen2.5-7B-Instruct"
BASE_MODEL_REVISION = "a09a35458c702b33eeacc393d103063234e8bc28"
DATASET = "viggo"
RAY_RUN_NAME = "lora_sft_ray"
WORK_DIR = Path("/tmp/ai-platform")
DATA_DIR = WORK_DIR / "data"
SAVES_DIR = WORK_DIR / "saves"
OUTPUT_DIR = WORK_DIR / "outputs"
ADAPTER_DIR = WORK_DIR / "adapter"
CHECKPOINT_DIR = re.compile(r"checkpoint_(\d+)")
NODE_WAIT_SECONDS = 900
REMOTE_TIMEOUT_SECONDS = 900


def log(message: str) -> None:
    print(f"[train] {message}", flush=True)


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def parse_workers(argv: list[str] | None = None) -> int:
    """Ray Train worker count; the RayJob passes its GPU worker replicas (one GPU each)."""
    parser = argparse.ArgumentParser(description="Distributed LoRA SFT on the Ray GPU workers")
    parser.add_argument("--workers", type=positive_int, required=True, help="GPU worker replicas of the RayJob")
    return parser.parse_args(argv).workers


def training_config(workers: int) -> dict[str, Any]:
    """LLaMA-Factory arguments of the AKS sample with the model pinned, remote code disabled and no reporters."""
    return {
        "model_name_or_path": BASE_MODEL_ID,
        "model_revision": BASE_MODEL_REVISION,
        "trust_remote_code": False,
        "stage": "sft",
        "do_train": True,
        "finetuning_type": "lora",
        "lora_rank": 8,
        "lora_target": "all",
        "dataset": "viggo-train",
        "eval_dataset": "viggo-val",
        "dataset_dir": str(DATA_DIR),
        "template": "qwen",
        "cutoff_len": 2048,
        "max_samples": 1000,
        "overwrite_cache": True,
        "preprocessing_num_workers": 16,
        "dataloader_num_workers": 4,
        "output_dir": str(OUTPUT_DIR),
        "logging_steps": 10,
        "save_steps": 500,
        "plot_loss": True,
        "overwrite_output_dir": True,
        "save_only_model": False,
        "report_to": "none",
        "ray_run_name": RAY_RUN_NAME,
        "ray_storage_path": str(SAVES_DIR),
        "ray_num_workers": workers,
        "resources_per_worker": {"GPU": 1},
        "placement_strategy": "PACK",
        "per_device_train_batch_size": 1,
        "gradient_accumulation_steps": 8,
        "learning_rate": 1.0e-4,
        "num_train_epochs": 5.0,
        "lr_scheduler_type": "cosine",
        "warmup_ratio": 0.1,
        "bf16": True,
        "ddp_timeout": 180000000,
        "per_device_eval_batch_size": 1,
        "eval_strategy": "steps",
        "eval_steps": 500,
    }


def select_checkpoint(run_dir: Path) -> Path | None:
    """Return the newest Ray Train checkpoint of the single trial under ``run_dir``, or None if there is none."""
    if not run_dir.is_dir():
        return None
    trials = sorted(path for path in run_dir.iterdir() if path.is_dir() and path.name.startswith("TorchTrainer_"))
    if len(trials) > 1:
        raise ArtifactError(f"Expected one Ray Train trial in {run_dir}, found {[path.name for path in trials]}")
    if not trials:
        return None
    checkpoints = [
        (int(match.group(1)), path)
        for path in trials[0].iterdir()
        if path.is_dir() and (match := CHECKPOINT_DIR.fullmatch(path.name))
    ]
    if not checkpoints:
        return None
    latest = max(checkpoints)[1]
    # RayTrainReportCallback stores the Hugging Face checkpoint in a "checkpoint" subdirectory.
    return latest / "checkpoint" if (latest / "checkpoint").is_dir() else latest


def write_files(directory: str, contents: dict[str, bytes]) -> dict[str, str]:
    root = Path(directory)
    digests = {}
    for name, data in contents.items():
        target = root / safe_relative_path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        digests[name] = hashlib.sha256(target.read_bytes()).hexdigest()
    return digests


def read_adapter(run_dir: str, output_dir: str) -> dict[str, Any] | None:
    # Every rank writes rng_state files, so only the node whose checkpoint has the adapter qualifies.
    checkpoint = select_checkpoint(Path(run_dir))
    if checkpoint is None or not all((checkpoint / name).is_file() for name in ADAPTER_FILES):
        return None
    files = {}
    for path in sorted(checkpoint.rglob("*")):
        if path.is_symlink():
            raise ArtifactError(f"Symbolic link in checkpoint: {path}")
        if path.is_file():
            files[path.relative_to(checkpoint).as_posix()] = path.read_bytes()
    results = Path(output_dir) / "all_results.json"
    return {"checkpoint": str(checkpoint), "files": files, "results": results.read_text() if results.is_file() else None}


def on_each_node(nodes: list[str], function: Callable[..., Any], *args: Any) -> dict[str, Any]:
    import ray
    from ray.util.scheduling_strategies import NodeAffinitySchedulingStrategy

    task = ray.remote(num_cpus=0.1, num_gpus=0)(function)
    refs = [
        task.options(scheduling_strategy=NodeAffinitySchedulingStrategy(node_id=node, soft=False)).remote(*args)
        for node in nodes
    ]
    return dict(zip(nodes, ray.get(refs, timeout=REMOTE_TIMEOUT_SECONDS)))


def main(argv: list[str] | None = None) -> int:
    workers = parse_workers(argv)
    run_id = required_env("RUN_ID")
    prefix = f"training/{run_id}"
    config = training_config(workers)
    run = check_training_run(
        {
            "runId": run_id,
            "baseModelId": BASE_MODEL_ID,
            "baseModelRevision": BASE_MODEL_REVISION,
            "datasetRevision": required_env("DATASET_REVISION"),
            "imageDigest": required_env("TRAINING_IMAGE"),
            "trainingConfig": config,
            "adapterPrefix": prefix,
        }
    )
    account = required_env("AZURE_STORAGE_ACCOUNT_NAME")
    artifacts = container_client(account, "artifacts")
    if artifacts.get_blob_client(f"{prefix}/{MANIFEST_NAME}").exists():
        raise ArtifactError(f"artifacts/{prefix} is already published; submit with a new run id")

    dataset_prefix = f"{DATASET}/{run['datasetRevision']}"
    log(f"Downloading and verifying datasets/{dataset_prefix}")
    download_artifact(container_client(account, "datasets"), dataset_prefix, DATA_DIR)

    import ray

    ray.init()
    nodes = wait_for_gpu_nodes(workers, NODE_WAIT_SECONDS, log)
    contents = {path.relative_to(DATA_DIR).as_posix(): path.read_bytes() for path in DATA_DIR.rglob("*") if path.is_file()}
    expected = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
    copies = on_each_node(nodes, write_files, str(DATA_DIR), contents)
    if any(digests != expected for digests in copies.values()):
        raise ArtifactError("Dataset copy on a GPU node does not match the verified download")
    # Ray Train checks that the driver's storage marker is visible to every worker when storage_path is local.
    on_each_node(nodes, write_files, str(SAVES_DIR / RAY_RUN_NAME), {".validate_storage_marker": b""})
    log(f"Dataset {run['datasetRevision']} verified on {len(nodes)} GPU nodes")

    config_path = WORK_DIR / f"{RAY_RUN_NAME}.yaml"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False))
    log(f"Starting llamafactory-cli train with {workers} Ray Train workers")
    subprocess.run(["llamafactory-cli", "train", str(config_path)], env={**os.environ, "USE_RAY": "1"}, check=True)

    nodes = wait_for_gpu_nodes(workers, NODE_WAIT_SECONDS, log)
    found = [
        result
        for result in on_each_node(nodes, read_adapter, str(SAVES_DIR / RAY_RUN_NAME), str(OUTPUT_DIR)).values()
        if result is not None
    ]
    if len(found) != 1:
        raise ArtifactError(f"Expected the adapter checkpoint on exactly one GPU node, found {len(found)}")
    (adapter,) = found
    log(f"Collected {adapter['checkpoint']} ({len(adapter['files'])} files)")
    if adapter["results"]:
        log(f"Training results: {adapter['results']}")
    write_files(str(ADAPTER_DIR), adapter["files"])

    manifest = write_training_manifest(run, describe_files(ADAPTER_DIR))
    manifest_blob = publish_artifact(artifacts, prefix, ADAPTER_DIR, manifest)
    log(f"Published artifacts/{manifest_blob} with {len(manifest['files'])} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
