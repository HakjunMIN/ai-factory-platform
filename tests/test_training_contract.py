import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from samples.common.artifacts import ArtifactError, write_training_manifest
from samples.training.prepare_data import prepare_dataset
from samples.training.submit_values import job_values
from samples.training.train import parse_workers, select_checkpoint, training_config
from scripts.lib.context import ConfigurationError, load_context
from scripts.render import render_manifest
from tests.test_bootstrap import FAKE
from tests.test_context import outputs
from tests.test_platform_manifests import SPOT_TOLERATION, admit, deployment, pod, queue_quota

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "samples/training/rayjob.yaml.tmpl"
IMAGE = "example.azurecr.io/ai-platform/training@sha256:" + "a" * 64
MODEL_REVISION = "a09a35458c702b33eeacc393d103063234e8bc28"
RUN_ID = "qwen-lora-20261211-0001"
DATASET_REVISION = "viggo-0123456789ab"


def run_record(**overrides):
    record = {
        "runId": RUN_ID,
        "baseModelId": "Qwen/Qwen2.5-7B-Instruct",
        "baseModelRevision": MODEL_REVISION,
        "datasetRevision": DATASET_REVISION,
        "imageDigest": IMAGE,
        "trainingConfig": {"finetuning_type": "lora", "lora_rank": 8},
        "adapterPrefix": f"training/{RUN_ID}",
    }
    record.update(overrides)
    return record


def adapter_files():
    return [
        {"path": "adapter_model.safetensors", "sizeBytes": 20, "sha256": "c" * 64},
        {"path": "adapter_config.json", "sizeBytes": 10, "sha256": "b" * 64},
    ]


def test_training_manifest_records_provenance():
    manifest = write_training_manifest(run_record(), adapter_files())
    assert manifest["schemaVersion"] == 1
    assert manifest["baseModelRevision"] == MODEL_REVISION
    assert manifest["imageDigest"] == IMAGE
    assert manifest["evaluationPrefix"] is None and manifest["servingPrefix"] is None
    assert [entry["path"] for entry in manifest["files"]] == ["adapter_config.json", "adapter_model.safetensors"]


@pytest.mark.parametrize(
    "field, value",
    [
        pytest.param("baseModelRevision", None, id="missing-model-revision"),
        pytest.param("baseModelRevision", "main", id="branch-instead-of-commit"),
        pytest.param("datasetRevision", "latest", id="latest-dataset"),
        pytest.param("imageDigest", "example.azurecr.io/ai-platform/training:v1", id="tag-instead-of-digest"),
        pytest.param("runId", "Run_1", id="invalid-run-id"),
        pytest.param("trainingConfig", {}, id="empty-training-config"),
        pytest.param("adapterPrefix", "../training/x", id="escaping-prefix"),
    ],
)
def test_training_manifest_requires_provenance(field, value):
    record = run_record()
    if value is None:
        del record[field]
    else:
        record[field] = value
    with pytest.raises(ArtifactError):
        write_training_manifest(record, adapter_files())


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param({"path": "/etc/passwd", "sizeBytes": 1, "sha256": "d" * 64}, id="absolute"),
        pytest.param({"path": "../escape", "sizeBytes": 1, "sha256": "d" * 64}, id="parent"),
        pytest.param({"path": "a/../../b", "sizeBytes": 1, "sha256": "d" * 64}, id="nested-parent"),
        pytest.param({"path": "tokenizer.json", "sizeBytes": True, "sha256": "d" * 64}, id="bool-size"),
        pytest.param({"path": "tokenizer.json", "sizeBytes": 1, "sha256": "XYZ"}, id="bad-digest"),
        pytest.param({"path": "adapter_config.json", "sizeBytes": 1, "sha256": "d" * 64}, id="duplicate"),
    ],
)
def test_training_manifest_rejects_unsafe_file_entries(entry):
    with pytest.raises(ArtifactError):
        write_training_manifest(run_record(), [*adapter_files(), entry])


def test_training_manifest_requires_complete_adapter():
    with pytest.raises(ArtifactError):
        write_training_manifest(run_record(), adapter_files()[:1])


# --- RayJob rendered from the sample template ---


def context(tmp_path, gpu_enabled=True):
    data = outputs()
    data["gpuEnabled"]["value"] = gpu_enabled
    path = tmp_path / "outputs.json"
    path.write_text(json.dumps(data))
    return path


def rendered_job(tmp_path):
    values = job_values(load_context(context(tmp_path)), IMAGE, DATASET_REVISION, RUN_ID)
    (job,) = yaml.safe_load_all(render_manifest(TEMPLATE.read_text(), values))
    return job


def templates(job):
    cluster = job["spec"]["rayClusterSpec"]
    return {
        "head": cluster["headGroupSpec"]["template"],
        **{group["groupName"]: group["template"] for group in cluster["workerGroupSpecs"]},
        "submitter": job["spec"]["submitterPodTemplate"],
    }


def cpu_millis(value):
    text = str(value)
    return int(text[:-1]) if text.endswith("m") else int(float(text) * 1000)


def gibibytes(value):
    text = str(value)
    return int(text[:-2]) if text.endswith("Gi") else int(text[:-2]) / 1024


@pytest.mark.parametrize("train_nodes", [4, 2, 1])
def test_worker_count_follows_training_pool_and_fits_queue_resources(tmp_path, train_nodes):
    context = deployment(tmp_path, trainMaxCount=train_nodes)
    values = job_values(context, IMAGE, DATASET_REVISION, RUN_ID)
    (job,) = yaml.safe_load_all(render_manifest(TEMPLATE.read_text(), values))
    (group,) = job["spec"]["rayClusterSpec"]["workerGroupSpecs"]
    replicas = group["replicas"]
    assert replicas == train_nodes
    assert group["minReplicas"] == group["maxReplicas"] == replicas
    assert job["spec"]["entrypoint"] == f"python3 -m samples.training.train --workers {train_nodes}"
    (worker,) = group["template"]["spec"]["containers"]
    gpu_request = int(worker["resources"]["requests"]["nvidia.com/gpu"])
    assert gpu_request == 1
    assert worker["resources"]["limits"]["nvidia.com/gpu"] == worker["resources"]["requests"]["nvidia.com/gpu"]
    assert group["rayStartParams"]["num-gpus"] == "1"

    quota = queue_quota(context)
    gpu = quota["training-gpu"]
    assert replicas * gpu_request <= int(gpu["nvidia.com/gpu"])
    assert replicas * cpu_millis(worker["resources"]["requests"]["cpu"]) <= cpu_millis(gpu["cpu"])
    assert replicas * gibibytes(worker["resources"]["requests"]["memory"]) <= gibibytes(gpu["memory"])

    cpu_pods = [templates(job)["head"], templates(job)["submitter"]]
    requests = [pod_template["spec"]["containers"][0]["resources"]["requests"] for pod_template in cpu_pods]
    assert sum(cpu_millis(item["cpu"]) for item in requests) <= cpu_millis(quota["training-cpu"]["cpu"])
    assert sum(gibibytes(item["memory"]) for item in requests) <= gibibytes(quota["training-cpu"]["memory"])
    assert all("nvidia.com/gpu" not in item for item in requests)


def test_training_config_uses_the_requested_worker_count():
    assert parse_workers(["--workers", "2"]) == 2
    config = training_config(2)
    assert config["ray_num_workers"] == 2
    assert config["resources_per_worker"] == {"GPU": 1}


@pytest.mark.parametrize("argv", [[], ["--workers", "0"], ["--workers", "-1"], ["--workers", "two"]])
def test_training_requires_a_positive_worker_count(argv):
    with pytest.raises(SystemExit):
        parse_workers(argv)


def test_training_job_cannot_target_serving_pool(tmp_path):
    job = rendered_job(tmp_path)
    assert admit("rayjobs", job, "model-training")
    placement = {name: template["spec"] for name, template in templates(job).items()}
    assert placement["head"]["nodeSelector"] == {"workload": "cpu"}
    assert placement["submitter"]["nodeSelector"] == {"workload": "cpu"}
    assert placement["gpu-workers"]["nodeSelector"] == {"workload": "training"}
    assert placement["gpu-workers"]["tolerations"] == [
        {"key": "workload", "operator": "Equal", "value": "training", "effect": "NoSchedule"},
        SPOT_TOLERATION,
    ]
    assert "serving" not in json.dumps(placement)
    for spec in placement.values():
        assert admit("pods", pod("model-training", spec), "model-training")


def test_training_job_is_queued_suspended_and_pinned(tmp_path):
    job = rendered_job(tmp_path)
    assert job["metadata"]["name"] == RUN_ID
    assert job["metadata"]["namespace"] == "model-training"
    assert job["metadata"]["labels"]["kueue.x-k8s.io/queue-name"] == "training"
    assert job["spec"]["suspend"] is True
    assert job["spec"]["shutdownAfterJobFinishes"] is True
    # Kueue frees the quota at completion; a lingering cluster would hold GPUs the next job was admitted for.
    assert job["spec"].get("ttlSecondsAfterFinished", 0) == 0
    assert "clusterSelector" not in job["spec"]
    cluster = job["spec"]["rayClusterSpec"]
    groups = [cluster["headGroupSpec"], *cluster["workerGroupSpecs"]]
    assert all(isinstance(group.get("rayStartParams"), dict) for group in groups)
    for name, template in templates(job).items():
        spec = template["spec"]
        assert all(container["image"] == IMAGE for container in spec["containers"]), name
        assert spec["securityContext"]["runAsNonRoot"] is True
        assert spec["securityContext"]["runAsUser"] == 65532
        for container in spec["containers"]:
            assert container["securityContext"]["allowPrivilegeEscalation"] is False
            assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
        labels = template.get("metadata", {}).get("labels", {})
        if name == "head":
            assert spec["serviceAccountName"] == "train-workload"
            assert labels["azure.workload.identity/use"] == "true"
        else:
            assert "serviceAccountName" not in spec, name
            assert "azure.workload.identity/use" not in labels, name
            assert spec["automountServiceAccountToken"] is False, name
    head_env = {item["name"]: item["value"] for item in templates(job)["head"]["spec"]["containers"][0]["env"]}
    assert head_env["RUN_ID"] == RUN_ID
    assert head_env["DATASET_REVISION"] == DATASET_REVISION
    assert head_env["TRAINING_IMAGE"] == IMAGE
    assert head_env["AZURE_STORAGE_ACCOUNT_NAME"] == "examplemodels"


@pytest.mark.parametrize(
    "image, revision, run_id",
    [
        pytest.param("example.azurecr.io/ai-platform/training:v1", DATASET_REVISION, RUN_ID, id="tag"),
        pytest.param(IMAGE.replace("example.azurecr.io", "docker.io"), DATASET_REVISION, RUN_ID, id="foreign-registry"),
        pytest.param(IMAGE, "latest", RUN_ID, id="latest-dataset"),
        pytest.param(IMAGE, DATASET_REVISION, "a" * 41, id="long-run-id"),
        pytest.param(IMAGE, DATASET_REVISION, "bad\nname", id="newline-run-id"),
    ],
)
def test_job_values_reject_unpinned_or_unsafe_inputs(tmp_path, image, revision, run_id):
    with pytest.raises(ConfigurationError):
        job_values(load_context(context(tmp_path)), image, revision, run_id)


def test_generated_run_id_is_a_valid_job_name(tmp_path):
    values = job_values(load_context(context(tmp_path)), IMAGE, DATASET_REVISION)
    assert values["RUN_ID"].startswith("qwen-lora-")
    write_training_manifest(run_record(runId=values["RUN_ID"]), adapter_files())


def test_registry_command_prints_the_platform_acr(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "samples.training.submit_values", "registry", str(context(tmp_path))],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "example.azurecr.io\n"


# --- submit.sh ---


@pytest.fixture
def submit(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("az", "kubelogin", "kubectl"):
        path = bin_dir / name
        path.write_text(FAKE)
        path.chmod(0o755)
    log = tmp_path / "calls.log"

    def run(*extra, gpu_enabled=True):
        args = [str(context(tmp_path, gpu_enabled)), "--image", IMAGE, "--dataset-revision", DATASET_REVISION]
        result = subprocess.run(
            ["bash", str(ROOT / "samples/training/submit.sh"), *args, "--run-id", RUN_ID, *extra],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "CALL_LOG": str(log),
                "PYTHON": sys.executable,
            },
            cwd=tmp_path,
            check=False,
        )
        calls = log.read_text().splitlines() if log.exists() else []
        stdin = Path(f"{log}.stdin").read_text() if Path(f"{log}.stdin").exists() else ""
        return result, calls, stdin

    return run


def test_submit_dry_run_prints_job_without_touching_cluster(submit):
    result, calls, _ = submit("--dry-run", gpu_enabled=False)
    assert result.returncode == 0, result.stderr
    assert calls == []
    (job,) = yaml.safe_load_all(result.stdout)
    assert job["kind"] == "RayJob" and job["metadata"]["name"] == RUN_ID


def test_submit_creates_job_through_queue(submit):
    result, calls, stdin = submit()
    assert result.returncode == 0, result.stderr
    assert any("kubectl" in call and "create -f -" in call and "--context aks-example" in call for call in calls)
    assert not any(" apply " in call for call in calls)
    (job,) = yaml.safe_load_all(stdin)
    assert job["metadata"]["labels"]["kueue.x-k8s.io/queue-name"] == "training"


def test_submit_refuses_when_gpu_is_disabled(submit):
    result, calls, _ = submit(gpu_enabled=False)
    assert result.returncode != 0
    assert "GPU" in result.stderr
    assert not any("kubectl" in call for call in calls)


# --- dataset preparation and checkpoint selection ---


def write_source(directory):
    directory.mkdir()
    contents = {
        "train.jsonl": b'{"instruction": "a", "input": "b", "output": "c"}\n',
        "val.jsonl": b'{"instruction": "d", "input": "e", "output": "f"}\n',
        "test.jsonl": b'{"instruction": "g", "input": "h", "output": "i"}\n',
        "dataset_info.json": json.dumps(
            {
                "viggo-train": {"file_name": "/mnt/cluster_storage/viggo/train.jsonl"},
                "viggo-val": {"file_name": "/mnt/cluster_storage/viggo/val.jsonl"},
            }
        ).encode(),
    }
    for name, data in contents.items():
        (directory / name).write_bytes(data)
    return {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}


def test_dataset_preparation_pins_source_and_rewrites_paths(tmp_path):
    expected = write_source(tmp_path / "source")
    manifest = prepare_dataset(tmp_path / "source", tmp_path / "out", expected)
    info = json.loads((tmp_path / "out/dataset_info.json").read_text())
    assert info["viggo-train"]["file_name"] == "train.jsonl"
    assert manifest["revision"].startswith("viggo-")
    assert manifest["license"] == "CC-BY-SA-4.0"
    assert {entry["path"] for entry in manifest["files"]} == {"train.jsonl", "val.jsonl", "test.jsonl", "dataset_info.json"}
    again = prepare_dataset(tmp_path / "source", tmp_path / "again", expected)
    assert again["revision"] == manifest["revision"]


def test_dataset_preparation_rejects_changed_source(tmp_path):
    expected = write_source(tmp_path / "source")
    expected["train.jsonl"] = "0" * 64
    with pytest.raises(ArtifactError):
        prepare_dataset(tmp_path / "source", tmp_path / "out", expected)
    assert not (tmp_path / "out").exists()


def test_checkpoint_selection_is_deterministic(tmp_path):
    trial = tmp_path / "lora_sft_ray/TorchTrainer_abc"
    for index in (2, 10):
        (trial / f"checkpoint_{index:06d}/checkpoint").mkdir(parents=True)
    assert select_checkpoint(tmp_path / "lora_sft_ray") == trial / "checkpoint_000010/checkpoint"
    (tmp_path / "lora_sft_ray/TorchTrainer_def").mkdir()
    with pytest.raises(ArtifactError):
        select_checkpoint(tmp_path / "lora_sft_ray")


def test_training_image_uses_pinned_base_and_lock():
    versions = json.loads((ROOT / "config/versions.json").read_text())
    dockerfile = (ROOT / "samples/training/Dockerfile").read_text()
    assert f"ARG BASE_IMAGE={versions['trainingBaseImage']}\n" in dockerfile
    pins = dict(
        line.split("==", 1)
        for line in (ROOT / "samples/training/requirements.txt").read_text().splitlines()
        if line and not line.startswith("#")
    )
    assert pins["ray"] == versions["ray"]
    assert pins["torch"] == versions["torch"]
    assert pins["llamafactory"] == versions["llamaFactory"]
    assert pins["transformers"] == versions["transformers"]
    rayjob = yaml.safe_load(TEMPLATE.read_text())
    assert rayjob["spec"]["rayClusterSpec"]["rayVersion"] == versions["ray"]
