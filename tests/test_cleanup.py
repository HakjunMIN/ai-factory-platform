import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_context import outputs

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_FQDN = "aks-example-abc.privatelink.eastus2.azmk8s.io"
APIM = "Microsoft.ApiManagement/service/apim-example"

# Answers the first rule whose fragments all occur in the call line; unmatched calls succeed with no output.
FAKE = f"""#!{sys.executable}
import json, os, sys
line = " ".join([os.path.basename(sys.argv[0]), *sys.argv[1:]])
with open(os.environ["CALL_LOG"], "a") as log:
    log.write(line + "\\n")
for rule in json.load(open(os.environ["FAKE_RULES"])):
    if all(fragment in line for fragment in rule["match"]):
        sys.stdout.write(rule.get("stdout", ""))
        sys.stderr.write(rule.get("stderr", ""))
        sys.exit(rule.get("rc", 0))
"""

NOT_FOUND = {"rc": 1, "stderr": "ERROR: Not Found({\"error\":{\"code\":\"ResourceNotFound\"}})"}


def labelled(kind, name, part_of="ai-platform", revision=None):
    labels = {"app.kubernetes.io/part-of": part_of}
    if revision:
        labels["ai-platform.io/serving-revision"] = revision
    return json.dumps({"kind": kind, "metadata": {"name": name, "labels": labels}})


CLUSTER = [
    {"match": ["kubectl config view", "--context aks-example"], "stdout": f"https://{PRIVATE_FQDN}:443"},
    {"match": ["az aks show", "--name aks-example"], "stdout": json.dumps({"fqdn": None, "privateFqdn": PRIVATE_FQDN})},
    {"match": ["kubectl get rayjob train-1"], "stdout": labelled("RayJob", "train-1")},
    {"match": ["kubectl get rayservice qwen-finetuned"], "stdout": labelled("RayService", "qwen-finetuned", revision="exp-1")},
]


def catalog(tmp_path, published_aks=False):
    entries = json.loads((ROOT / "config/models.json").read_text())
    for entry in entries["models"]:
        if entry["backend"] == "aks" and published_aks:
            entry["published"], entry["artifactRevision"] = True, "exp-1"
    path = tmp_path / "models.json"
    path.write_text(json.dumps(entries))
    return path


@pytest.fixture
def cleanup(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("az", "kubectl"):
        path = bin_dir / name
        path.write_text(FAKE)
        path.chmod(0o755)
    context = tmp_path / "outputs.json"
    context.write_text(json.dumps(outputs()))
    log = tmp_path / "calls.log"

    def run(*args, rules=(), models=None):
        rules_path = tmp_path / "rules.json"
        rules_path.write_text(json.dumps([*rules, *CLUSTER]))
        log.unlink(missing_ok=True)
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CALL_LOG": str(log),
            "FAKE_RULES": str(rules_path),
            "PYTHON": sys.executable,
        }
        command = ["bash", str(ROOT / "scripts/cleanup.sh"), str(context), *args]
        command += ["--models", str(models or catalog(tmp_path))]
        result = subprocess.run(command, capture_output=True, text=True, env=env, cwd=tmp_path, check=False)
        calls = log.read_text().splitlines() if log.exists() else []
        return result, calls, [call for call in calls if " delete" in call]

    return run


def test_dry_run_plans_the_delete_without_deleting(cleanup):
    result, calls, delete_calls = cleanup("rayjob", "train-1", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert delete_calls == []
    assert "kubectl delete rayjob train-1 --namespace model-training --context aks-example" in result.stdout


def test_registered_rayjob_is_deleted_on_the_verified_context_only(cleanup):
    result, calls, delete_calls = cleanup("rayjob", "train-1")
    assert result.returncode == 0, result.stderr
    assert delete_calls == ["kubectl delete rayjob train-1 --namespace model-training --context aks-example --wait=false"]
    assert all("--context aks-example" in call for call in calls if call.startswith("kubectl"))
    assert not any("get-credentials" in call for call in calls)


def test_context_pointing_at_another_cluster_is_refused(cleanup):
    other = {"match": ["kubectl config view"], "stdout": "https://other-cluster.privatelink.eastus2.azmk8s.io:443"}
    result, _, delete_calls = cleanup("rayjob", "train-1", rules=[other])
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr
    assert "other-cluster" in result.stderr


def test_missing_kube_context_is_refused(cleanup):
    missing = {"match": ["kubectl config view"], "rc": 1, "stderr": "error: context was not found for specified context: aks-example"}
    result, _, delete_calls = cleanup("rayjob", "train-1", rules=[missing])
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr


def test_unregistered_rayjob_is_refused(cleanup):
    absent = {"match": ["kubectl get rayjob ghost"], "rc": 1, "stderr": 'Error from server (NotFound): rayjobs "ghost" not found'}
    result, _, delete_calls = cleanup("rayjob", "ghost", rules=[absent])
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr


def test_rayjob_without_the_platform_label_is_refused(cleanup):
    foreign = {"match": ["kubectl get rayjob train-1"], "stdout": labelled("RayJob", "train-1", part_of="someone-else")}
    result, _, delete_calls = cleanup("rayjob", "train-1", rules=[foreign])
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr


@pytest.mark.parametrize("name", ["", "-A", "train 1", "../x"])
def test_invalid_names_are_rejected_before_any_call(cleanup, name):
    result, calls, _ = cleanup("rayjob", name)
    assert result.returncode == 2
    assert calls == []


def test_rayservice_behind_a_published_aks_model_is_refused(cleanup, tmp_path):
    result, _, delete_calls = cleanup("rayservice", "qwen-finetuned", models=catalog(tmp_path, published_aks=True))
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr
    assert "scripts.model_api" in result.stderr


def test_unpublished_rayservice_is_deleted(cleanup):
    result, _, delete_calls = cleanup("rayservice", "qwen-finetuned")
    assert result.returncode == 0, result.stderr
    assert delete_calls == ["kubectl delete rayservice qwen-finetuned --namespace model-serving --context aks-example --wait=false"]


def apim_rules(present):
    rules = []
    for kind in ("subscriptions", "apis", "backends"):
        match = ["az rest --method get", f"{APIM}/{kind}/ai-live-0123abcd?"]
        rules.append({"match": match, "stdout": "{}"} if kind in present else {"match": match, **NOT_FOUND})
    return rules


def test_live_test_apim_resources_are_deleted_by_exact_id(cleanup):
    result, calls, delete_calls = cleanup("apim-live-test", "0123abcd", rules=apim_rules({"subscriptions", "apis", "backends"}))
    assert result.returncode == 0, result.stderr
    assert [call.split("/service/apim-example/")[1] for call in delete_calls] == [
        "subscriptions/ai-live-0123abcd?api-version=2024-05-01",
        "apis/ai-live-0123abcd?api-version=2024-05-01&deleteRevisions=true",
        "backends/ai-live-0123abcd?api-version=2024-05-01",
    ]
    assert not any(call.startswith("kubectl") for call in calls)


def test_unregistered_live_test_suffix_is_refused(cleanup):
    result, _, delete_calls = cleanup("apim-live-test", "0123abcd", rules=apim_rules(set()))
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr


def test_apim_lookup_failure_is_not_treated_as_absent(cleanup):
    denied = {"match": ["az rest --method get"], "rc": 1, "stderr": "ERROR: (AuthorizationFailed) no access"}
    result, _, delete_calls = cleanup("apim-live-test", "0123abcd", rules=[denied])
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr


@pytest.mark.parametrize("suffix", ["model-api", "0123ABCD", "0123abc", "../x"])
def test_live_test_suffix_must_be_eight_hex_characters(cleanup, suffix):
    result, calls, _ = cleanup("apim-live-test", suffix)
    assert result.returncode == 2
    assert calls == []


BLOBS = {"match": ["az storage blob list"], "stdout": json.dumps([{"name": "training/run-1/manifest.json"}])}
NO_RAYSERVICE = {"match": ["kubectl get rayservice", "--selector"], "stdout": ""}


def test_data_delete_requires_the_explicit_flag(cleanup):
    result, calls, delete_calls = cleanup("data", "artifacts/training/run-1", rules=[BLOBS])
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr
    assert "--delete-data" in result.stderr


def test_data_delete_requires_the_exact_confirmation(cleanup):
    result, _, delete_calls = cleanup(
        "data", "artifacts/training/run-1", "--delete-data", "--confirm", "artifacts/training", rules=[BLOBS]
    )
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr


def test_confirmed_data_prefix_is_deleted_with_a_trailing_slash_pattern(cleanup):
    target = "artifacts/training/run-1"
    result, _, delete_calls = cleanup("data", target, "--delete-data", "--confirm", target, rules=[BLOBS])
    assert result.returncode == 0, result.stderr
    assert delete_calls == [
        "az storage blob delete-batch --account-name examplemodels --source artifacts "
        "--pattern training/run-1/* --auth-mode login"
    ]


@pytest.mark.parametrize(
    "target",
    ["artifacts", "artifacts/training", "models/serving", "datasets/viggo", "logs/run-1/x", "artifacts/training/*", "models/other/x"],
)
def test_data_target_must_be_one_known_artifact_prefix(cleanup, target):
    result, calls, _ = cleanup("data", target, "--delete-data", "--confirm", target)
    assert result.returncode == 2
    assert calls == []


def test_empty_data_prefix_is_refused(cleanup):
    empty = {"match": ["az storage blob list"], "stdout": "[]"}
    target = "artifacts/training/run-1"
    result, _, delete_calls = cleanup("data", target, "--delete-data", "--confirm", target, rules=[empty])
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr


def test_published_serving_revision_is_refused(cleanup, tmp_path):
    target = "models/serving/exp-1"
    result, _, delete_calls = cleanup(
        "data", target, "--delete-data", "--confirm", target, rules=[BLOBS], models=catalog(tmp_path, published_aks=True)
    )
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr


def test_serving_revision_used_by_a_rayservice_is_refused(cleanup):
    target = "models/serving/exp-1"
    in_use = {"match": ["kubectl get rayservice", "--selector ai-platform.io/serving-revision=exp-1"], "stdout": "rayservice.ray.io/qwen-finetuned\n"}
    result, calls, delete_calls = cleanup("data", target, "--delete-data", "--confirm", target, rules=[in_use, BLOBS])
    assert result.returncode != 0
    assert delete_calls == []
    assert "cleanup refused:" in result.stderr
    assert any("--context aks-example" in call for call in calls if call.startswith("kubectl get rayservice"))


def test_serving_revision_still_on_pods_is_refused(cleanup):
    # During a RayService upgrade the label moves to the new revision while the old cluster's pods keep serving.
    target = "models/serving/exp-1"
    old_pod = "pod/qwen-finetuned-raycluster-abc-gpu-worker-1"
    on_pods = {"match": ["kubectl get pods", "--selector ai-platform.io/serving-revision=exp-1"], "stdout": f"{old_pod}\n"}
    result, _, delete_calls = cleanup(
        "data", target, "--delete-data", "--confirm", target, rules=[NO_RAYSERVICE, on_pods, BLOBS]
    )
    assert result.returncode != 0
    assert delete_calls == []
    assert old_pod in result.stderr


def test_unused_serving_revision_is_deleted(cleanup):
    target = "models/serving/exp-2"
    result, _, delete_calls = cleanup("data", target, "--delete-data", "--confirm", target, rules=[NO_RAYSERVICE, BLOBS])
    assert result.returncode == 0, result.stderr
    assert delete_calls == [
        "az storage blob delete-batch --account-name examplemodels --source models --pattern serving/exp-2/* --auth-mode login"
    ]


@pytest.mark.parametrize("mode", [[], ["--dry-run"]], ids=["delete", "dry-run"])
def test_data_delete_says_previous_versions_remain_billed(cleanup, mode):
    # Blob versioning turns deleted current versions into previous versions that persist until deleted explicitly.
    target = "artifacts/training/run-1"
    result, _, _ = cleanup("data", target, "--delete-data", "--confirm", target, *mode, rules=[BLOBS])
    assert result.returncode == 0, result.stderr
    assert "previous versions" in result.stderr
    assert "10-operations-and-cleanup.md" in result.stderr


@pytest.mark.parametrize("target", ["subscription", "namespace", "resource-group"])
def test_broad_targets_do_not_exist(cleanup, target):
    result, calls, _ = cleanup(target, "anything")
    assert result.returncode == 2
    assert calls == []
