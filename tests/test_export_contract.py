import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from samples.common.artifacts import (
    TRAINING_FIELDS,
    ArtifactError,
    check_serving_files,
    check_training_manifest,
    describe_files,
    publish_artifact,
    write_evaluation_manifest,
    write_export_manifest,
    write_training_manifest,
)
from samples.evaluation.evaluate import DECODING, build_messages, load_test_rows, score, summarize
from samples.evaluation.export_model import run_export
from samples.evaluation.submit_values import job_values
from scripts.lib.context import ConfigurationError, load_context
from scripts.render import render_manifest
from tests.test_artifacts import FakeContainer
from tests.test_bootstrap import FAKE
from tests.test_platform_manifests import SPOT_TOLERATION, admit, deployment, pod, queue_quota
from tests.test_training_contract import (
    DATASET_REVISION,
    MODEL_REVISION,
    RUN_ID,
    adapter_files,
    context,
    cpu_millis,
    gibibytes,
    run_record,
    templates,
)

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "samples/evaluation/rayjob.yaml.tmpl"
IMAGE = "example.azurecr.io/ai-platform/inference@sha256:" + "b" * 64
EXPORT_ID = "qwen-export-20261211-0001"
MODEL_FILES = ("config.json", "generation_config.json", "tokenizer.json", "tokenizer_config.json", "model.safetensors")
EXPECTED = "inform(name[The Sims], esrb[T (for Teen)], genres[simulation, strategy], platforms[PC])"


def entries(*paths):
    return [{"path": path, "sizeBytes": 1, "sha256": "0" * 64} for path in paths]


def training_manifest():
    return write_training_manifest(run_record(), adapter_files())


def write_model(root, chat_template=True):
    root.mkdir(parents=True)
    (root / "config.json").write_text('{"architectures": ["Qwen2ForCausalLM"]}')
    (root / "generation_config.json").write_text("{}")
    (root / "tokenizer.json").write_text("{}")
    (root / "tokenizer_config.json").write_text(json.dumps({"chat_template": "{{ messages }}"} if chat_template else {}))
    shards = ["model-00001-of-00002.safetensors", "model-00002-of-00002.safetensors"]
    for shard in shards:
        (root / shard).write_bytes(shard.encode())
    (root / "model.safetensors.index.json").write_text(
        json.dumps({"metadata": {}, "weight_map": {"embed": shards[0], "lm_head": shards[1]}})
    )
    return root


def write_dataset(directory, columns=None):
    directory.mkdir(parents=True)
    columns = columns or {"prompt": "instruction", "query": "input", "response": "output"}
    info = {"viggo-train": {"file_name": "train.jsonl", "formatting": "alpaca", "columns": columns}}
    (directory / "dataset_info.json").write_text(json.dumps(info))
    rows = [{"instruction": "Build the MR.", "input": "Is The Sims on PC?", "output": EXPECTED}]
    (directory / "test.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    return rows


# --- manifests of the export stages ---


def test_export_keeps_base_model_revision():
    training = training_manifest()
    original = json.loads(json.dumps(training))
    evaluation = write_evaluation_manifest(training, EXPORT_ID, entries("metrics.json", "predictions.jsonl"))
    export = write_export_manifest(training, EXPORT_ID, entries(*MODEL_FILES))
    for manifest in (evaluation, export):
        assert {field: manifest[field] for field in TRAINING_FIELDS} == {field: training[field] for field in TRAINING_FIELDS}
        assert manifest["baseModelRevision"] == MODEL_REVISION
        assert manifest["evaluationPrefix"] == f"evaluation/{EXPORT_ID}"
    assert evaluation["servingPrefix"] is None
    assert export["servingPrefix"] == f"serving/{EXPORT_ID}"
    assert [entry["path"] for entry in export["files"]] == sorted(MODEL_FILES)
    assert training == original
    with pytest.raises(ArtifactError):
        write_export_manifest(export, "qwen-export-again", entries(*MODEL_FILES))


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda manifest: manifest.update(evaluationPrefix="evaluation/x"), id="already-evaluated"),
        pytest.param(lambda manifest: manifest.update(servingPrefix="serving/x"), id="already-exported"),
        pytest.param(
            lambda manifest: manifest.update(
                files=[entry for entry in manifest["files"] if entry["path"] != "adapter_model.safetensors"]
            ),
            id="adapter-missing",
        ),
        pytest.param(lambda manifest: manifest.update(adapterPrefix="training/other-run"), id="other-run"),
        pytest.param(lambda manifest: manifest.update(baseModelRevision="main"), id="moving-base-revision"),
        pytest.param(lambda manifest: manifest.update(extra=1), id="unknown-field"),
        pytest.param(lambda manifest: manifest.pop("datasetRevision"), id="missing-field"),
    ],
)
def test_export_accepts_only_a_training_manifest(change):
    manifest = training_manifest()
    assert check_training_manifest(manifest, f"training/{RUN_ID}") == manifest
    change(manifest)
    with pytest.raises(ArtifactError):
        check_training_manifest(manifest, f"training/{RUN_ID}")


@pytest.mark.parametrize(
    "files",
    [
        pytest.param([path for path in MODEL_FILES if path != name], id=f"no-{name}")
        for name in MODEL_FILES
    ]
    + [
        pytest.param([*MODEL_FILES, "pytorch_model.bin"], id="pickle-bin"),
        pytest.param([*MODEL_FILES, "nested/optimizer.pt"], id="pickle-pt"),
    ],
)
def test_export_manifest_requires_safe_serving_files(files):
    with pytest.raises(ArtifactError):
        write_export_manifest(training_manifest(), EXPORT_ID, entries(*files))


def test_evaluation_manifest_requires_metrics_and_predictions():
    for files in (["metrics.json"], ["predictions.jsonl"]):
        with pytest.raises(ArtifactError):
            write_evaluation_manifest(training_manifest(), EXPORT_ID, entries(*files))


@pytest.mark.parametrize("export_id", ["latest", "../escape", "Upper-Case", "a" * 41])
def test_export_id_must_be_an_explicit_revision(export_id):
    with pytest.raises(ArtifactError):
        write_export_manifest(training_manifest(), export_id, entries(*MODEL_FILES))


def test_serving_directory_must_have_every_indexed_shard(tmp_path):
    root = write_model(tmp_path / "merged")
    assert check_serving_files(root) == describe_files(root)
    (root / "model-00002-of-00002.safetensors").unlink()
    with pytest.raises(ArtifactError, match="model-00002-of-00002"):
        check_serving_files(root)


def test_serving_directory_needs_a_chat_template(tmp_path):
    root = write_model(tmp_path / "merged", chat_template=False)
    with pytest.raises(ArtifactError, match="chat template"):
        check_serving_files(root)
    (root / "chat_template.jinja").write_text("{{ messages }}")
    check_serving_files(root)


# --- evaluation prompt and metrics ---


def test_evaluation_prompt_matches_training_format(tmp_path):
    rows = write_dataset(tmp_path / "data")
    assert load_test_rows(tmp_path / "data") == rows
    assert build_messages(rows[0]) == [{"role": "user", "content": "Build the MR.\nIs The Sims on PC?"}]
    assert build_messages({"instruction": "Only this", "input": "", "output": "x"}) == [
        {"role": "user", "content": "Only this"}
    ]


def test_evaluation_refuses_a_dataset_mapped_differently_from_training(tmp_path):
    write_dataset(tmp_path / "data", columns={"prompt": "input", "query": "instruction", "response": "output"})
    with pytest.raises(ArtifactError):
        load_test_rows(tmp_path / "data")


@pytest.mark.parametrize(
    "generated, exact, function, slots",
    [
        pytest.param(EXPECTED, True, True, True, id="identical"),
        pytest.param(f"  {EXPECTED}\n", True, True, True, id="surrounding-whitespace"),
        pytest.param(
            "inform(platforms[PC], name[The Sims], genres[simulation, strategy], esrb[T (for Teen)])",
            False,
            True,
            True,
            id="slot-order",
        ),
        pytest.param("inform(name[The Sims], esrb[T (for Teen)], platforms[PC])", False, True, False, id="missing-slot"),
        pytest.param(EXPECTED.replace("inform", "confirm"), False, False, False, id="other-function"),
        pytest.param("I think it is The Sims (on PC).", False, False, False, id="free-text"),
    ],
)
def test_score_counts_exact_function_and_slot_matches(generated, exact, function, slots):
    assert score(EXPECTED, generated) == {"exactMatch": exact, "functionMatch": function, "slotMatch": slots}


def test_summary_reports_match_rates():
    scores = [score(EXPECTED, EXPECTED), score(EXPECTED, "confirm(name[The Sims])"), score("request(rating[good])", "request(rating[good])")]
    assert summarize(scores) == {"examples": 3, "exactMatch": 0.6667, "functionMatch": 0.6667, "slotMatch": 0.6667}
    with pytest.raises(ArtifactError):
        summarize([])


# --- export orchestration with fake storage ---


class LoggedContainer(FakeContainer):
    def __init__(self, name, log):
        super().__init__()
        self.name = name
        self.log = log

    def upload_blob(self, name, data, overwrite=False, **kwargs):
        super().upload_blob(name, data, overwrite=overwrite, **kwargs)
        self.log.append(f"{self.name}/{name}")


class Steps:
    def __init__(self, break_merge=False):
        self.calls = []
        self.break_merge = break_merge

    def fetch_base(self, model_id, revision, destination):
        self.calls.append(("fetch_base", model_id, revision))
        destination.mkdir(parents=True)
        (destination / "config.json").write_text("{}")

    def merge(self, base_dir, adapter_dir, output_dir):
        self.calls.append(("merge", sorted(path.name for path in adapter_dir.iterdir())))
        write_model(output_dir)
        if self.break_merge:
            (output_dir / "tokenizer.json").unlink()

    def generate(self, model_dir, rows):
        self.calls.append(("generate", len(rows)))
        return [row["output"] for row in rows]


@pytest.fixture
def storage(tmp_path):
    log = []
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    (adapter / "adapter_config.json").write_text('{"r": 8}')
    (adapter / "adapter_model.safetensors").write_bytes(b"lora")
    artifacts = LoggedContainer("artifacts", log)
    publish_artifact(
        artifacts, f"training/{RUN_ID}", adapter, write_training_manifest(run_record(), describe_files(adapter))
    )
    datasets = LoggedContainer("datasets", log)
    write_dataset(tmp_path / "dataset")
    publish_artifact(
        datasets,
        f"viggo/{DATASET_REVISION}",
        tmp_path / "dataset",
        {"schemaVersion": 1, "files": describe_files(tmp_path / "dataset")},
    )
    log.clear()
    return {"artifacts": artifacts, "datasets": datasets, "models": LoggedContainer("models", log), "log": log}


def export(storage, tmp_path, steps):
    containers = {name: storage[name] for name in ("artifacts", "datasets", "models")}
    return run_export(
        EXPORT_ID,
        RUN_ID,
        IMAGE,
        containers,
        tmp_path / "work",
        fetch_base=steps.fetch_base,
        merge=steps.merge,
        generate=steps.generate,
    )


def test_export_publishes_evaluation_before_the_versioned_model(storage, tmp_path):
    steps = Steps()
    manifest = export(storage, tmp_path, steps)
    assert steps.calls == [
        ("fetch_base", "Qwen/Qwen2.5-7B-Instruct", MODEL_REVISION),
        ("merge", ["adapter_config.json", "adapter_model.safetensors"]),
        ("generate", 1),
    ]
    assert manifest == json.loads(storage["models"].blobs[f"serving/{EXPORT_ID}/manifest.json"])
    assert manifest["servingPrefix"] == f"serving/{EXPORT_ID}"
    assert manifest["baseModelRevision"] == MODEL_REVISION
    log = storage["log"]
    evaluation_manifest = f"artifacts/evaluation/{EXPORT_ID}/manifest.json"
    assert log.index(evaluation_manifest) < min(i for i, name in enumerate(log) if name.startswith("models/"))
    assert log[-1] == f"models/serving/{EXPORT_ID}/manifest.json"

    blobs = storage["artifacts"].blobs
    metrics = json.loads(blobs[f"evaluation/{EXPORT_ID}/metrics.json"])
    assert metrics["examples"] == 1 and metrics["exactMatch"] == 1.0
    assert metrics["exportId"] == EXPORT_ID
    assert metrics["trainingRunId"] == RUN_ID
    assert metrics["exportImage"] == IMAGE
    assert metrics["decoding"] == DECODING
    (prediction,) = [json.loads(line) for line in blobs[f"evaluation/{EXPORT_ID}/predictions.jsonl"].splitlines()]
    assert prediction["expected"] == prediction["generated"] == EXPECTED
    assert prediction["exactMatch"] is True


@pytest.mark.parametrize(
    "container, blob",
    [("artifacts", f"evaluation/{EXPORT_ID}/manifest.json"), ("models", f"serving/{EXPORT_ID}/manifest.json")],
)
def test_export_refuses_a_used_export_id_before_any_work(storage, tmp_path, container, blob):
    storage[container].blobs[blob] = b"{}"
    steps = Steps()
    with pytest.raises(ArtifactError, match="new export id"):
        export(storage, tmp_path, steps)
    assert steps.calls == []
    assert storage["log"] == []


def test_incomplete_merge_publishes_nothing(storage, tmp_path):
    steps = Steps(break_merge=True)
    with pytest.raises(ArtifactError):
        export(storage, tmp_path, steps)
    assert [call[0] for call in steps.calls] == ["fetch_base", "merge"]
    assert storage["log"] == []


# --- RayJob rendered from the export template ---


def rendered_job(tmp_path):
    values = job_values(load_context(context(tmp_path)), IMAGE, RUN_ID, EXPORT_ID)
    (job,) = yaml.safe_load_all(render_manifest(TEMPLATE.read_text(), values))
    return job


def test_export_job_requests_one_gpu_within_training_quota(tmp_path):
    job = rendered_job(tmp_path)
    (group,) = job["spec"]["rayClusterSpec"]["workerGroupSpecs"]
    assert group["replicas"] == group["minReplicas"] == group["maxReplicas"] == 1
    assert group["rayStartParams"]["num-gpus"] == "1"
    (worker,) = group["template"]["spec"]["containers"]
    requests = worker["resources"]["requests"]
    assert requests == worker["resources"]["limits"]
    assert requests["nvidia.com/gpu"] == "1"

    # The smallest training pool (one node) must still admit the export.
    quota = queue_quota(deployment(tmp_path, trainMaxCount=1))
    assert int(requests["nvidia.com/gpu"]) <= int(quota["training-gpu"]["nvidia.com/gpu"])
    assert cpu_millis(requests["cpu"]) <= cpu_millis(quota["training-gpu"]["cpu"])
    assert gibibytes(requests["memory"]) <= gibibytes(quota["training-gpu"]["memory"])
    cpu_pods = [templates(job)["head"], templates(job)["submitter"]]
    cpu_requests = [template["spec"]["containers"][0]["resources"]["requests"] for template in cpu_pods]
    assert sum(cpu_millis(item["cpu"]) for item in cpu_requests) <= cpu_millis(quota["training-cpu"]["cpu"])
    assert sum(gibibytes(item["memory"]) for item in cpu_requests) <= gibibytes(quota["training-cpu"]["memory"])
    assert all("nvidia.com/gpu" not in item for item in cpu_requests)


def test_only_the_gpu_worker_gets_the_storage_identity(tmp_path):
    job = rendered_job(tmp_path)
    assert admit("rayjobs", job, "model-training")
    for name, template in templates(job).items():
        spec = template["spec"]
        labels = template.get("metadata", {}).get("labels", {})
        assert admit("pods", pod("model-training", spec), "model-training"), name
        if name == "gpu-worker":
            assert spec["nodeSelector"] == {"workload": "training"}
            assert spec["tolerations"] == [
                {"key": "workload", "operator": "Equal", "value": "training", "effect": "NoSchedule"},
                SPOT_TOLERATION,
            ]
            assert spec["serviceAccountName"] == "train-workload"
            assert labels["azure.workload.identity/use"] == "true"
        else:
            assert spec["nodeSelector"] == {"workload": "cpu"}, name
            assert "serviceAccountName" not in spec, name
            assert "azure.workload.identity/use" not in labels, name
            assert spec["automountServiceAccountToken"] is False, name


def test_export_job_is_queued_suspended_and_pinned(tmp_path):
    job = rendered_job(tmp_path)
    assert job["metadata"]["name"] == EXPORT_ID
    assert job["metadata"]["namespace"] == "model-training"
    assert job["metadata"]["labels"]["kueue.x-k8s.io/queue-name"] == "training"
    assert job["spec"]["suspend"] is True
    assert job["spec"]["shutdownAfterJobFinishes"] is True
    assert job["spec"].get("ttlSecondsAfterFinished", 0) == 0
    assert job["spec"]["backoffLimit"] == 0
    assert job["spec"]["entrypoint"] == "python3 -m samples.evaluation.export_model"
    for name, template in templates(job).items():
        spec = template["spec"]
        assert all(container["image"] == IMAGE for container in spec["containers"]), name
        assert spec["securityContext"]["runAsNonRoot"] is True
        for container in spec["containers"]:
            assert container["securityContext"]["allowPrivilegeEscalation"] is False
            assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    head_env = {item["name"]: item["value"] for item in templates(job)["head"]["spec"]["containers"][0]["env"]}
    assert head_env == {
        "EXPORT_ID": EXPORT_ID,
        "TRAINING_RUN_ID": RUN_ID,
        "INFERENCE_IMAGE": IMAGE,
        "AZURE_STORAGE_ACCOUNT_NAME": "examplemodels",
    }


@pytest.mark.parametrize(
    "image, run_id, export_id",
    [
        pytest.param("example.azurecr.io/ai-platform/inference:v1", RUN_ID, EXPORT_ID, id="tag"),
        pytest.param(IMAGE.replace("example.azurecr.io", "docker.io"), RUN_ID, EXPORT_ID, id="foreign-registry"),
        pytest.param(IMAGE, "bad\nrun", EXPORT_ID, id="newline-run-id"),
        pytest.param(IMAGE, RUN_ID, "latest", id="latest-export-id"),
        pytest.param(IMAGE, RUN_ID, "a" * 41, id="long-export-id"),
    ],
)
def test_export_values_reject_unpinned_or_unsafe_inputs(tmp_path, image, run_id, export_id):
    with pytest.raises(ConfigurationError):
        job_values(load_context(context(tmp_path)), image, run_id, export_id)


def test_generated_export_id_is_a_valid_revision(tmp_path):
    values = job_values(load_context(context(tmp_path)), IMAGE, RUN_ID)
    assert values["EXPORT_ID"].startswith("qwen-export-")
    write_export_manifest(training_manifest(), values["EXPORT_ID"], entries(*MODEL_FILES))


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
        args = [str(context(tmp_path, gpu_enabled)), "--image", IMAGE, "--training-run-id", RUN_ID]
        result = subprocess.run(
            ["bash", str(ROOT / "samples/evaluation/submit.sh"), *args, "--export-id", EXPORT_ID, *extra],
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


def test_submit_dry_run_prints_export_job_without_touching_cluster(submit):
    result, calls, _ = submit("--dry-run", gpu_enabled=False)
    assert result.returncode == 0, result.stderr
    assert calls == []
    (job,) = yaml.safe_load_all(result.stdout)
    assert job["kind"] == "RayJob" and job["metadata"]["name"] == EXPORT_ID


def test_submit_creates_export_job_through_queue(submit):
    result, calls, stdin = submit()
    assert result.returncode == 0, result.stderr
    assert any("kubectl" in call and "create -f -" in call and "--context aks-example" in call for call in calls)
    assert not any(" apply " in call for call in calls)
    (job,) = yaml.safe_load_all(stdin)
    assert job["metadata"]["labels"]["kueue.x-k8s.io/queue-name"] == "training"


def test_submit_export_refuses_when_gpu_is_disabled(submit):
    result, calls, _ = submit(gpu_enabled=False)
    assert result.returncode != 0
    assert "GPU" in result.stderr
    assert not any("kubectl" in call for call in calls)


# --- inference image ---


def lock(path):
    return dict(line.split("==", 1) for line in path.read_text().splitlines() if line and not line.startswith("#"))


def test_inference_image_uses_pinned_base_and_lock():
    versions = json.loads((ROOT / "config/versions.json").read_text())
    dockerfile = (ROOT / "samples/serving/Dockerfile").read_text()
    assert f"ARG BASE_IMAGE={versions['servingBaseImage']}\n" in dockerfile
    pins = lock(ROOT / "samples/serving/requirements.txt")
    assert pins["vllm"] == versions["vllm"]
    assert pins["ray"] == versions["ray"]
    assert pins["torch"] == versions["torch"]
    assert pins["transformers"] == versions["transformers"]
    # The adapter is merged with the PEFT release that trained it.
    assert pins["peft"] == lock(ROOT / "samples/training/requirements.txt")["peft"]
    assert yaml.safe_load(TEMPLATE.read_text())["spec"]["rayClusterSpec"]["rayVersion"] == versions["ray"]
    allowed = (ROOT / ".dockerignore").read_text().splitlines()
    assert "!samples/evaluation/" in allowed and "!samples/serving/" in allowed


def test_inference_lock_leaves_out_nixl_without_a_matching_torch_build():
    # ray[llm] pulls in nixl, whose nixl_ep extension has no build for the pinned torch; once installed, vLLM imports
    # it while starting the engine and the export and serving jobs fail.
    packages = ("nixl", "nixl-cu12", "nixl-cu13")
    assert not set(packages) & set(lock(ROOT / "samples/serving/requirements.txt"))
    compile_command = (ROOT / "samples/serving/requirements.in").read_text()
    for package in packages:
        assert f"--no-emit-package {package}" in compile_command


def test_inference_lock_includes_boto3_for_ray_serve_llm():
    # Ray 2.55.1 ray.serve.llm imports its S3 filesystem, which imports boto3 and botocore unconditionally, but
    # ray[llm] does not declare them; without them the Serve app fails with "No module named 'boto3'".
    pins = lock(ROOT / "samples/serving/requirements.txt")
    assert {"boto3", "botocore"} <= set(pins)
    assert "\nboto3==" in (ROOT / "samples/serving/requirements.in").read_text()


def test_inference_lock_keeps_the_fastapi_ray_serve_llm_is_tested_with():
    # serve.ingress pickles the OpenAI app after include_router; FastAPI 0.165.1 with Starlette 1.10.0 adds a router
    # holding a threading.Lock and the app fails with "Failed to serialize the ASGI app". Ray 2.55.1 locks vLLM 0.18.0
    # with FastAPI 0.121.0 and Starlette 0.49.1.
    pins = lock(ROOT / "samples/serving/requirements.txt")
    assert (pins["fastapi"], pins["starlette"]) == ("0.121.0", "0.49.1")
    compile_input = (ROOT / "samples/serving/requirements.in").read_text()
    assert "\nfastapi==0.121.0\n" in compile_input and "\nstarlette==0.49.1\n" in compile_input


def test_inference_lock_keeps_the_protobuf_ray_serve_is_tested_with():
    # Ray 2.55.1 reads FieldDescriptor.label when the Serve controller decodes a deployment config. protobuf 7 removed
    # that attribute and the application fails with "'FieldDescriptor' object has no attribute 'label'". Ray 2.55.1
    # locks vLLM 0.18.0 with protobuf 5.29.6.
    assert lock(ROOT / "samples/serving/requirements.txt")["protobuf"] == "5.29.6"
    assert "\nprotobuf==5.29.6\n" in (ROOT / "samples/serving/requirements.in").read_text()
