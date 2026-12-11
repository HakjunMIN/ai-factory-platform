import json

import pytest
import yaml

import scripts.status as status_cli
from scripts.status import classify_workload, collect, collect_serving, describe_serving, describe_workload


def job(job_status="", deployment_status="Initializing"):
    return {
        "metadata": {"name": "train", "namespace": "model-training", "uid": "job-uid"},
        "status": {"jobStatus": job_status, "jobDeploymentStatus": deployment_status, "rayClusterName": "train-abc"},
    }


def workload(**conditions):
    return {
        "metadata": {"name": "rayjob-train-1", "ownerReferences": [{"kind": "RayJob", "uid": "job-uid"}]},
        "spec": {"active": True},
        "status": {
            "conditions": [
                {"type": name, "status": status, "reason": reason, "message": message}
                for name, (status, reason, message) in conditions.items()
            ]
        },
    }


admitted_workload = workload(QuotaReserved=("True", "QuotaReserved", ""), Admitted=("True", "Admitted", ""))
submitted_job = job()
failed_job = job("FAILED", "Failed")


def pending_pod(reason, message):
    return {
        "metadata": {"name": "train-abc-gpu-worker-0"},
        "status": {
            "phase": "Pending",
            "conditions": [{"type": "PodScheduled", "status": "False", "reason": reason, "message": message}],
        },
    }


gpu_unschedulable_pod = pending_pod("Unschedulable", "0/3 nodes are available: 3 Insufficient nvidia.com/gpu.")


def waiting_pod(reason, message):
    return {
        "metadata": {"name": "train-abc-head"},
        "status": {
            "phase": "Pending",
            "conditions": [{"type": "PodScheduled", "status": "True"}],
            "containerStatuses": [{"name": "ray-head", "state": {"waiting": {"reason": reason, "message": message}}}],
        },
    }


def test_admission_is_not_gpu_readiness():
    assert classify_workload(submitted_job, admitted_workload, [gpu_unschedulable_pod]) == "waiting-for-capacity"
    state, detail = describe_workload(submitted_job, admitted_workload, [gpu_unschedulable_pod])
    assert "nvidia.com/gpu" in detail


def test_failed_rayjob_is_not_success():
    assert classify_workload(failed_job, admitted_workload, []) == "failed"
    assert classify_workload(job("STOPPED", "Complete"), admitted_workload, []) == "failed"


def test_image_pull_failure_is_not_capacity_wait():
    pods = [waiting_pod("ImagePullBackOff", "Back-off pulling image"), gpu_unschedulable_pod]
    status, detail = describe_workload(submitted_job, admitted_workload, pods)
    assert status == "blocked"
    assert "ImagePullBackOff" in detail


def test_unadmitted_workload_is_queued():
    pending = workload(QuotaReserved=("False", "Pending", "couldn't assign flavors to pod set gpu"))
    assert describe_workload(job("", "Suspended"), pending, []) == ("queued", "couldn't assign flavors to pod set gpu")
    assert classify_workload(job("", "Suspended"), None, []) == "queued"


def test_inadmissible_workload_is_blocked():
    inadmissible = workload(QuotaReserved=("False", "Inadmissible", "LocalQueue training doesn't exist"))
    assert describe_workload(job("", "Suspended"), inadmissible, []) == ("blocked", "LocalQueue training doesn't exist")


def test_progress_states():
    scheduled = {"metadata": {"name": "head"}, "status": {"phase": "Running"}}
    assert classify_workload(job("", "Initializing"), admitted_workload, [scheduled]) == "starting"
    assert classify_workload(job("RUNNING", "Running"), admitted_workload, [scheduled]) == "running"
    assert classify_workload(job("SUCCEEDED", "Complete"), admitted_workload, []) == "succeeded"


def test_collect_matches_workload_owner_and_ray_pods():
    other_workload = workload(Admitted=("True", "Admitted", ""))
    other_workload["metadata"]["ownerReferences"][0]["uid"] = "another-job"
    head = {"metadata": {"name": "train-abc-head"}, "status": {"phase": "Running"}}
    submitter = {"metadata": {"name": "train-xyz"}, "status": {"phase": "Running"}}
    responses = {
        "rayjob": job("RUNNING", "Running"),
        "workloads.kueue.x-k8s.io": {"items": [other_workload, admitted_workload]},
        "ray.io/cluster=train-abc": {"items": [head]},
        "batch.kubernetes.io/job-name=train": {"items": [submitter]},
    }
    calls = []

    def kubectl(args):
        calls.append(args)
        assert args[-2:] == ["-o", "json"] and "model-training" in args
        return next(value for key, value in responses.items() if key in args)

    rayjob, matched, pods = collect("train", "model-training", kubectl)
    assert rayjob["status"]["rayClusterName"] == "train-abc"
    assert matched is admitted_workload
    assert pods == [head, submitter]
    assert len(calls) == 4


# --- AKS serving readiness ---

SERVE_CONFIG = yaml.safe_dump(
    {
        "applications": [
            {
                "name": "llm",
                "import_path": "ray.serve.llm:build_openai_app",
                "route_prefix": "/",
                "args": {
                    "llm_configs": [
                        {"model_loading_config": {"model_id": "qwen-finetuned", "model_source": "/tmp/ai-platform/models/rev-b"}}
                    ]
                },
            }
        ]
    }
)


def rayservice(ready="True", app="RUNNING", active="qwen-a", pending=None, reason="NonZeroServeEndpoints", message=""):
    upgrading = ("True", "BothActivePendingClustersExist") if pending else ("False", "NoPendingCluster")
    state = {
        "conditions": [
            {"type": "Ready", "status": ready, "reason": reason, "message": message},
            {"type": "UpgradeInProgress", "status": upgrading[0], "reason": upgrading[1]},
        ],
        "activeServiceStatus": {"rayClusterName": active, "applicationStatuses": {"llm": {"status": app}}} if active else {},
    }
    if pending:
        state["pendingServiceStatus"] = {"rayClusterName": pending}
    return {"metadata": {"name": "qwen-finetuned", "namespace": "model-serving"}, "spec": {"serveConfigV2": SERVE_CONFIG}, "status": state}


def serving_pod(cluster, revision=None, ready=True, init_exit=0, node_type="worker", unschedulable=None):
    labels = {"ray.io/cluster": cluster, "ray.io/node-type": node_type}
    if revision:
        labels["ai-platform.io/serving-revision"] = revision
    conditions = [{"type": "Ready", "status": "True" if ready else "False"}]
    if unschedulable:
        conditions.append({"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": unschedulable})
    state = {"conditions": conditions}
    if node_type == "worker" and not unschedulable:
        if init_exit is None:
            init_state = {"running": {}}
        else:
            init_state = {"terminated": {"exitCode": init_exit, "reason": "Completed" if init_exit == 0 else "Error"}}
        state["initContainerStatuses"] = [{"name": "prepare-model", "state": init_state}]
    return {"metadata": {"name": f"{cluster}-{node_type}-{revision or 'x'}", "labels": labels}, "status": state}


def healthy(cluster="qwen-a", revision="rev-a"):
    return [serving_pod(cluster, node_type="head"), serving_pod(cluster, revision)]


def test_serving_ready_reports_active_revision():
    readiness, notes = describe_serving(rayservice(), healthy())
    assert readiness == {"ready": True, "backendModel": "qwen-finetuned", "artifactRevision": "rev-a"}
    assert notes == []


def test_upgrade_in_progress_keeps_reporting_the_serving_revision():
    pending = serving_pod("qwen-b", "rev-b", ready=False, unschedulable="0/4 nodes are available: 4 Insufficient nvidia.com/gpu.")
    readiness, notes = describe_serving(rayservice(pending="qwen-b"), [*healthy(), pending])
    assert readiness == {"ready": True, "backendModel": "qwen-finetuned", "artifactRevision": "rev-a"}
    assert any("qwen-b" in note and "upgrade" in note for note in notes)
    assert any("nvidia.com/gpu" in note for note in notes)


@pytest.mark.parametrize("ready", ["True", "False"])
def test_failed_model_download_is_not_ready(ready):
    pods = [serving_pod("qwen-a", node_type="head"), serving_pod("qwen-a", "rev-a", ready=False, init_exit=1)]
    readiness, notes = describe_serving(rayservice(ready=ready), pods)
    assert readiness["ready"] is False
    assert any("prepare-model" in note and "exit 1" in note for note in notes)


def test_serve_application_must_be_running():
    readiness, _ = describe_serving(rayservice(app="DEPLOYING"), healthy())
    assert readiness["ready"] is False


def test_model_download_that_succeeded_on_retry_is_ready():
    worker = serving_pod("qwen-a", "rev-a")
    (init,) = worker["status"]["initContainerStatuses"]
    init["lastState"] = {"terminated": {"exitCode": 1, "reason": "Error"}}
    readiness, notes = describe_serving(rayservice(), [serving_pod("qwen-a", node_type="head"), worker])
    assert readiness == {"ready": True, "backendModel": "qwen-finetuned", "artifactRevision": "rev-a"}
    assert notes == []


def test_crash_looping_model_download_reports_the_last_exit_code():
    worker = serving_pod("qwen-a", "rev-a", ready=False)
    (init,) = worker["status"]["initContainerStatuses"]
    init["state"] = {"waiting": {"reason": "CrashLoopBackOff", "message": "back-off restarting failed container"}}
    init["lastState"] = {"terminated": {"exitCode": 1, "reason": "Error"}}
    readiness, notes = describe_serving(rayservice(), [serving_pod("qwen-a", node_type="head"), worker])
    assert readiness["ready"] is False
    assert any("prepare-model" in note and "exit 1" in note for note in notes)


def test_mixed_worker_revisions_have_no_revision():
    pods = [*healthy(), serving_pod("qwen-a", "rev-b")]
    readiness, _ = describe_serving(rayservice(), pods)
    assert readiness == {"ready": False, "backendModel": "qwen-finetuned", "artifactRevision": None}


def test_serving_without_workers_is_not_ready():
    readiness, _ = describe_serving(rayservice(), [serving_pod("qwen-a", node_type="head")])
    assert readiness == {"ready": False, "backendModel": "qwen-finetuned", "artifactRevision": None}


def test_initializing_timeout_is_reported():
    service = rayservice(ready="False", active=None, pending="qwen-a", reason="InitializingTimeout", message="exceeded 30m")
    readiness, notes = describe_serving(service, [])
    assert readiness["ready"] is False
    assert any("InitializingTimeout" in note for note in notes)


def fake_serving_kubectl(service, pods):
    calls = []

    def kubectl(args):
        calls.append(args)
        if "rayservice" in args:
            return service
        cluster = args[args.index("-l") + 1].removeprefix("ray.io/cluster=")
        return {"items": [pod for pod in pods if pod["metadata"]["labels"]["ray.io/cluster"] == cluster]}

    return kubectl, calls


def test_collect_serving_reads_active_and_pending_clusters():
    pending = serving_pod("qwen-b", "rev-b", ready=False, init_exit=None)
    kubectl, calls = fake_serving_kubectl(rayservice(pending="qwen-b"), [*healthy(), pending])
    service, pods = collect_serving("qwen-finetuned", "model-serving", kubectl)
    assert service["metadata"]["name"] == "qwen-finetuned"
    assert {pod["metadata"]["labels"]["ray.io/cluster"] for pod in pods} == {"qwen-a", "qwen-b"}
    assert all(call[-2:] == ["-o", "json"] and "model-serving" in call for call in calls)


@pytest.mark.parametrize(("expected", "code"), [("rev-a", 0), ("rev-b", 3)])
def test_serving_cli_gates_on_expected_revision(monkeypatch, capsys, expected, code):
    kubectl, calls = fake_serving_kubectl(rayservice(), healthy())
    monkeypatch.setattr(status_cli, "run_kubectl", kubectl)
    argv = ["status", "--serving", "--output", "json", "--context", "aks-example", "--expect-revision", expected]
    monkeypatch.setattr("sys.argv", argv)
    assert status_cli.main() == code
    assert json.loads(capsys.readouterr().out) == {
        "ready": True,
        "backendModel": "qwen-finetuned",
        "artifactRevision": "rev-a",
    }
    assert calls and all(call[-2:] == ["--context", "aks-example"] for call in calls)


def test_training_status_still_requires_a_rayjob(monkeypatch):
    monkeypatch.setattr("sys.argv", ["status"])
    with pytest.raises(SystemExit) as raised:
        status_cli.main()
    assert raised.value.code == 2
