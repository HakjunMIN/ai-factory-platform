"""Reports the platform state of a training RayJob or of the serving RayService.

Kueue admission only reserves quota; it does not mean GPU nodes exist. A RayJob that is admitted but whose
pods are Unschedulable is waiting for cluster autoscaler capacity, not running.

Serving is ready only when the active RayCluster serves every application on GPU workers that downloaded one
model revision. During a NewCluster upgrade the active cluster keeps serving the previous revision.
"""

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence

import yaml

from scripts.lib.context import BackendReadiness

BLOCKING_WAIT_REASONS = frozenset(
    {
        "ImagePullBackOff",
        "ErrImagePull",
        "InvalidImageName",
        "CreateContainerConfigError",
        "CreateContainerError",
        "CrashLoopBackOff",
        "RunContainerError",
    }
)
FAILED_JOB_STATUSES = frozenset({"FAILED", "STOPPED"})
FAILED_DEPLOYMENT_STATUSES = frozenset({"Failed", "ValidationFailed", "Complete"})
REVISION_LABEL = "ai-platform.io/serving-revision"
MODEL_INIT_CONTAINER = "prepare-model"

Kubectl = Callable[[list[str]], Mapping]


def _condition(resource: Mapping, kind: str) -> Mapping | None:
    for condition in resource.get("status", {}).get("conditions") or []:
        if condition.get("type") == kind:
            return condition
    return None


def _name(resource: Mapping) -> str:
    return resource.get("metadata", {}).get("name", "<unknown>")


def _blocking_reason(pod: Mapping) -> str | None:
    status = pod.get("status", {})
    for container in (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or []):
        waiting = container.get("state", {}).get("waiting") or {}
        if waiting.get("reason") in BLOCKING_WAIT_REASONS:
            detail = f"{_name(pod)}/{container.get('name')}: {waiting['reason']}"
            return f"{detail}: {waiting['message']}" if waiting.get("message") else detail
    return None


def describe_workload(rayjob: Mapping, workload: Mapping | None, pods: Sequence[Mapping]) -> tuple[str, str]:
    status = rayjob.get("status") or {}
    job_status = status.get("jobStatus", "")
    deployment_status = status.get("jobDeploymentStatus", "")

    if job_status == "SUCCEEDED":
        return "succeeded", ""
    # A finished RayJob that did not report SUCCEEDED is never counted as success.
    if job_status in FAILED_JOB_STATUSES or deployment_status in FAILED_DEPLOYMENT_STATUSES:
        reason = status.get("message") or f"jobStatus={job_status or 'unknown'} jobDeploymentStatus={deployment_status}"
        return "failed", reason

    if workload is None:
        return "queued", "Kueue Workload not created yet"
    if workload.get("spec", {}).get("active") is False:
        return "blocked", "Kueue Workload is deactivated"
    admitted = _condition(workload, "Admitted")
    if not admitted or admitted.get("status") != "True":
        reserved = _condition(workload, "QuotaReserved") or {}
        detail = reserved.get("message", "")
        if reserved.get("status") == "False" and reserved.get("reason") == "Inadmissible":
            return "blocked", detail
        return "queued", detail

    for pod in pods:
        reason = _blocking_reason(pod)
        if reason:
            return "blocked", reason
    for pod in pods:
        scheduled = _condition(pod, "PodScheduled") or {}
        if scheduled.get("status") == "False" and scheduled.get("reason") == "Unschedulable":
            return "waiting-for-capacity", f"{_name(pod)}: {scheduled.get('message', '')}"

    if job_status == "RUNNING":
        return "running", ""
    return "starting", deployment_status


def classify_workload(rayjob: Mapping, workload: Mapping | None, pods: Sequence[Mapping]) -> str:
    return describe_workload(rayjob, workload, pods)[0]


def collect(name: str, namespace: str, kubectl: Kubectl) -> tuple[Mapping, Mapping | None, list[Mapping]]:
    rayjob = kubectl(["get", "rayjob", name, "-n", namespace, "-o", "json"])
    uid = rayjob["metadata"]["uid"]
    workloads = kubectl(["get", "workloads.kueue.x-k8s.io", "-n", namespace, "-o", "json"])["items"]
    workload = next(
        (
            item
            for item in workloads
            if any(owner.get("uid") == uid for owner in item["metadata"].get("ownerReferences", []))
        ),
        None,
    )
    selectors = [f"batch.kubernetes.io/job-name={name}"]
    cluster = (rayjob.get("status") or {}).get("rayClusterName")
    if cluster:
        selectors.insert(0, f"ray.io/cluster={cluster}")
    pods = [
        pod
        for selector in selectors
        for pod in kubectl(["get", "pods", "-n", namespace, "-l", selector, "-o", "json"])["items"]
    ]
    return rayjob, workload, pods


def _labels(resource: Mapping) -> Mapping:
    return resource.get("metadata", {}).get("labels") or {}


def _cluster(status: Mapping, key: str) -> str:
    return (status.get(key) or {}).get("rayClusterName") or ""


def _serve_applications(rayservice: Mapping) -> list[Mapping]:
    try:
        config = yaml.safe_load(rayservice.get("spec", {}).get("serveConfigV2") or "") or {}
    except yaml.YAMLError:
        return []
    applications = config.get("applications") if isinstance(config, Mapping) else None
    return [app for app in applications or [] if isinstance(app, Mapping)]


def _backend_model(applications: Sequence[Mapping]) -> str:
    for app in applications:
        try:
            return app["args"]["llm_configs"][0]["model_loading_config"]["model_id"]
        except (KeyError, IndexError, TypeError):
            continue
    return ""


def _model_download_note(pod: Mapping) -> str | None:
    """Explain a prepare-model init container that has not finished; a retried success has no note."""
    for container in pod.get("status", {}).get("initContainerStatuses") or []:
        if container.get("name") != MODEL_INIT_CONTAINER:
            continue
        state = container.get("state") or {}
        terminated = state.get("terminated") or {}
        if terminated:
            exit_code = terminated.get("exitCode")
            return None if exit_code == 0 else f"{_name(pod)}: {MODEL_INIT_CONTAINER} failed (exit {exit_code})"
        if "running" in state:
            return f"{_name(pod)}: {MODEL_INIT_CONTAINER} is downloading the model"
        previous = (container.get("lastState") or {}).get("terminated") or {}
        if previous.get("exitCode") not in (None, 0):
            return f"{_name(pod)}: {MODEL_INIT_CONTAINER} failed (exit {previous['exitCode']}), retrying"
    return None


def describe_serving(rayservice: Mapping, pods: Sequence[Mapping]) -> tuple[BackendReadiness, list[str]]:
    status = rayservice.get("status") or {}
    applications = _serve_applications(rayservice)
    active, pending = _cluster(status, "activeServiceStatus"), _cluster(status, "pendingServiceStatus")
    notes: list[str] = []

    ready_condition = _condition(rayservice, "Ready") or {}
    if ready_condition.get("status") != "True" and ready_condition.get("reason"):
        message = ready_condition.get("message", "")
        notes.append(f"Ready=False {ready_condition['reason']}" + (f": {message}" if message else ""))
    if pending:
        notes.append(
            f"upgrade in progress: cluster {pending} replaces {active}, which keeps serving until {pending} is ready"
            if active
            else f"first deployment: cluster {pending} is starting"
        )

    served = (status.get("activeServiceStatus") or {}).get("applicationStatuses") or {}
    apps_running = bool(applications) and bool(active)
    for app in applications:
        app_status = (served.get(app.get("name")) or {}).get("status", "")
        if app_status != "RUNNING":
            apps_running = False
            if active:
                notes.append(f"application {app.get('name')} on {active} is {app_status or 'not deployed'}")

    for pod in pods:
        reason = _blocking_reason(pod)
        if reason:
            notes.append(reason)
        scheduled = _condition(pod, "PodScheduled") or {}
        if scheduled.get("status") == "False" and scheduled.get("reason") == "Unschedulable":
            notes.append(f"{_name(pod)}: Unschedulable: {scheduled.get('message', '')}")

    workers = [
        pod
        for pod in pods
        if _labels(pod).get("ray.io/cluster") == active and _labels(pod).get("ray.io/node-type") == "worker"
    ]
    # A Ready pod has completed every init container, so prepare-model verified the model it serves.
    # Without active workers there is no revision, so serving is not ready.
    workers_ready = all((_condition(pod, "Ready") or {}).get("status") == "True" for pod in workers)
    for pod in pods:
        note = _model_download_note(pod) if _labels(pod).get("ray.io/node-type") == "worker" else None
        if note:
            notes.append(note)

    revisions = {_labels(pod).get(REVISION_LABEL) for pod in workers}
    revision = next(iter(revisions)) if len(revisions) == 1 else None
    ready = ready_condition.get("status") == "True" and apps_running and workers_ready and revision is not None
    return BackendReadiness(ready=ready, backendModel=_backend_model(applications), artifactRevision=revision), notes


def collect_serving(name: str, namespace: str, kubectl: Kubectl) -> tuple[Mapping, list[Mapping]]:
    rayservice = kubectl(["get", "rayservice", name, "-n", namespace, "-o", "json"])
    status = rayservice.get("status") or {}
    clusters = [_cluster(status, key) for key in ("activeServiceStatus", "pendingServiceStatus")]
    pods = [
        pod
        for cluster in dict.fromkeys(cluster for cluster in clusters if cluster)
        for pod in kubectl(["get", "pods", "-n", namespace, "-l", f"ray.io/cluster={cluster}", "-o", "json"])["items"]
    ]
    return rayservice, pods


def run_kubectl(args: list[str]) -> Mapping:
    result = subprocess.run(["kubectl", *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"kubectl {' '.join(args)} failed")
    return json.loads(result.stdout)


def training_status(args: argparse.Namespace, kubectl: Kubectl) -> int:
    state, detail = describe_workload(*collect(args.rayjob, args.namespace, kubectl))
    if args.output == "json":
        print(json.dumps({"rayjob": args.rayjob, "namespace": args.namespace, "state": state, "detail": detail}))
    else:
        print(f"{args.namespace}/{args.rayjob}: {state}" + (f" ({detail})" if detail else ""))
    return 0


def serving_status(args: argparse.Namespace, kubectl: Kubectl) -> int:
    readiness, notes = describe_serving(*collect_serving(args.name, args.namespace, kubectl))
    if args.output == "json":
        print(json.dumps(readiness))
    else:
        state = "ready" if readiness["ready"] else "not ready"
        print(
            f"{args.namespace}/{args.name}: {state} "
            f"(model {readiness['backendModel'] or 'unknown'}, revision {readiness['artifactRevision'] or 'unknown'})"
        )
    for note in notes:
        print(f"note: {note}", file=sys.stderr)
    if args.expect_revision is not None and not (
        readiness["ready"] and readiness["artifactRevision"] == args.expect_revision
    ):
        return 3
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Show queue, capacity and run state for a training RayJob, or serving readiness with --serving",
        epilog="Exit codes: 0 ok, 2 error, 3 serving is not ready on --expect-revision.",
    )
    parser.add_argument("rayjob", nargs="?", help="training RayJob name (omit with --serving)")
    parser.add_argument("--serving", action="store_true", help="report the model-serving RayService instead")
    parser.add_argument("--name", default="qwen-finetuned", help="RayService name for --serving")
    parser.add_argument("-n", "--namespace", help="defaults to model-training, or model-serving with --serving")
    parser.add_argument("--context", help="kubeconfig context; deploy scripts pass the AKS cluster name")
    parser.add_argument("--output", choices=["text", "json"], default="text")
    parser.add_argument("--json", dest="output", action="store_const", const="json", help="same as --output json")
    parser.add_argument("--expect-revision", help="with --serving, exit 3 unless this export id is ready")
    args = parser.parse_args()
    if args.serving == bool(args.rayjob):
        parser.error("pass a RayJob name, or --serving without one")
    if args.expect_revision is not None and not args.serving:
        parser.error("--expect-revision requires --serving")
    args.namespace = args.namespace or ("model-serving" if args.serving else "model-training")

    def kubectl(command: list[str]) -> Mapping:
        return run_kubectl([*command, "--context", args.context] if args.context else command)

    try:
        return serving_status(args, kubectl) if args.serving else training_status(args, kubectl)
    except (RuntimeError, KeyError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
