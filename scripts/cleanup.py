"""Deletes one explicitly named platform resource after checking that it belongs to this deployment.

  scripts/cleanup.sh <deployment-outputs.json> rayjob <name> [--dry-run]
  scripts/cleanup.sh <deployment-outputs.json> rayservice <name> [--dry-run]
  scripts/cleanup.sh <deployment-outputs.json> apim-live-test <suffix> [--dry-run]
  scripts/cleanup.sh <deployment-outputs.json> data <container>/<prefix> --delete-data --confirm <container>/<prefix>

Cluster targets use only the existing kube context named after the AKS cluster, and only after its API server
matches the cluster in the deployment outputs; the script never fetches or switches credentials. RayJobs and
RayServices must carry the platform label. `apim-live-test` removes the `ai-live-<suffix>` API, backend and
subscription left behind by an interrupted tests/live/test_gateway.py run. `data` deletes one dataset revision,
training run, evaluation or serving export, never a whole container, and refuses revisions that are published
or served. Blob versioning keeps the deleted blobs as previous versions; the script prints a note and leaves them.
There is no target for a namespace, a resource group or a subscription.

Exit codes: 0 deleted (or planned with --dry-run), 1 refused or a delete failed, 2 invalid input.
"""

import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from scripts.lib.apim import POLICY_API_VERSION
from scripts.lib.context import ConfigurationError, DeploymentContext, ModelEntry, load_context, load_models

ROOT = Path(__file__).resolve().parents[1]
PART_OF = "ai-platform"
REVISION_LABEL = "ai-platform.io/serving-revision"
NAMESPACES = {"rayjob": "model-training", "rayservice": "model-serving"}
NAME = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
SUFFIX = re.compile(r"[0-9a-f]{8}")
SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}"
DATA_PREFIXES = {
    "datasets": re.compile(rf"{SEGMENT}/{SEGMENT}"),
    "artifacts": re.compile(rf"(training|evaluation)/{SEGMENT}"),
    "models": re.compile(rf"serving/{SEGMENT}"),
}
APIM_KINDS = ("subscriptions", "apis", "backends")


class Refused(Exception):
    pass


def run(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, check=False)


def kubectl(context: DeploymentContext, *args: str) -> list[str]:
    return ["kubectl", *args, "--context", context.aksName]


def verify_cluster(context: DeploymentContext) -> None:
    server = run(kubectl(context, "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"))
    if server.returncode != 0 or not server.stdout.strip():
        raise Refused(
            f"kube context {context.aksName} not found; run az aks get-credentials --resource-group "
            f"{context.resourceGroup} --name {context.aksName} and kubelogin convert-kubeconfig first"
        )
    shown = run(["az", "aks", "show", "--resource-group", context.resourceGroup, "--name", context.aksName,
                 "--query", "{fqdn:fqdn,privateFqdn:privateFqdn}", "-o", "json"])
    if shown.returncode != 0:
        raise Refused(f"could not read AKS cluster {context.aksName}: {shown.stderr.strip()}")
    hosts = {host.lower() for host in json.loads(shown.stdout).values() if host}
    host = (urlsplit(server.stdout.strip()).hostname or "").lower()
    if host not in hosts:
        raise Refused(
            f"kube context {context.aksName} points at {host or 'no server'}, not at cluster {context.aksName} "
            f"({', '.join(sorted(hosts)) or 'no FQDN'}); nothing was deleted"
        )


def published_aks(models: list[ModelEntry]) -> list[ModelEntry]:
    return [entry for entry in models if entry["backend"] == "aks" and entry["published"]]


def plan_workload(context: DeploymentContext, models: list[ModelEntry], kind: str, name: str) -> list[list[str]]:
    namespace = NAMESPACES[kind]
    if kind == "rayservice" and (aliases := [entry["alias"] for entry in published_aks(models)]):
        raise Refused(
            f"AKS models {', '.join(aliases)} are published and route to the serving RayService; set published "
            "false in config/models.json and re-apply the policy with python -m scripts.model_api first"
        )
    verify_cluster(context)
    got = run(kubectl(context, "get", kind, name, "--namespace", namespace, "-o", "json"))
    if got.returncode != 0:
        raise Refused(f"{kind} {name} not found in {namespace}: {got.stderr.strip()}")
    labels = json.loads(got.stdout).get("metadata", {}).get("labels") or {}
    if labels.get("app.kubernetes.io/part-of") != PART_OF:
        raise Refused(f"{kind} {name} is not labelled app.kubernetes.io/part-of={PART_OF}")
    return [kubectl(context, "delete", kind, name, "--namespace", namespace) + ["--wait=false"]]


def management_url(context: DeploymentContext, path: str, query: str = "") -> str:
    return (
        "https://management.azure.com/subscriptions/{subscriptionId}"
        f"/resourceGroups/{context.resourceGroup}/providers/Microsoft.ApiManagement/service/{context.apimName}"
        f"/{path}?api-version={POLICY_API_VERSION}{query}"
    )


def plan_apim(context: DeploymentContext, suffix: str) -> list[list[str]]:
    resource_id = f"ai-live-{suffix}"
    plan = []
    for kind in APIM_KINDS:
        path = f"{kind}/{resource_id}"
        got = run(["az", "rest", "--method", "get", "--url", management_url(context, path)])
        if got.returncode == 0:
            query = "&deleteRevisions=true" if kind == "apis" else ""
            plan.append(["az", "rest", "--method", "delete", "--url", management_url(context, path, query)])
        elif "ResourceNotFound" not in got.stderr and "Not Found" not in got.stderr:
            raise Refused(f"could not read {path} in {context.apimName}: {got.stderr.strip()}")
    if not plan:
        raise Refused(f"no live-test API, backend or subscription named {resource_id} in {context.apimName}")
    return plan


def plan_data(context: DeploymentContext, models: list[ModelEntry], target: str, args) -> list[list[str]]:
    if not args.delete_data:
        raise Refused(f"deleting data needs --delete-data --confirm {target}")
    if args.confirm != target:
        raise Refused(f"--confirm must repeat the target exactly: --confirm {target}")
    container, prefix = target.split("/", 1)
    revision = prefix.split("/", 1)[1]
    if container in ("models", "artifacts") and not prefix.startswith("training/"):
        served = [entry["alias"] for entry in published_aks(models) if entry["artifactRevision"] == revision]
        if served:
            raise Refused(f"revision {revision} is published as {', '.join(served)}; publish another revision first")
    if container == "models":
        verify_cluster(context)
        selector = f"{REVISION_LABEL}={revision}"
        got = run(kubectl(context, "get", "rayservice", "--namespace", "model-serving", "--selector", selector, "-o", "name"))
        if got.returncode != 0:
            raise Refused(f"could not check which RayService serves {revision}: {got.stderr.strip()}")
        if got.stdout.strip():
            raise Refused(f"{got.stdout.strip()} serves revision {revision}; its pods download it on restart")
        # During an upgrade the RayService label already names the new revision while the old cluster keeps serving.
        got = run(kubectl(context, "get", "pods", "--namespace", "model-serving", "--selector", selector, "-o", "name"))
        if got.returncode != 0:
            raise Refused(f"could not check which pods serve {revision}: {got.stderr.strip()}")
        if got.stdout.strip():
            pods = ", ".join(got.stdout.split())
            raise Refused(f"{pods} still serve revision {revision}; wait until the RayService upgrade finishes")
    account = ["--account-name", context.storageAccountName]
    listed = run(["az", "storage", "blob", "list", *account, "--container-name", container, "--prefix", f"{prefix}/",
                  "--num-results", "1", "--auth-mode", "login", "-o", "json"])
    if listed.returncode != 0:
        raise Refused(f"could not list {target}: {listed.stderr.strip()}")
    if not json.loads(listed.stdout or "[]"):
        raise Refused(f"no blobs under {target}/")
    return [["az", "storage", "blob", "delete-batch", *account, "--source", container, "--pattern", f"{prefix}/*",
             "--auth-mode", "login"]]


def valid_target(kind: str, value: str) -> bool:
    if kind in NAMESPACES:
        return NAME.fullmatch(value) is not None
    if kind == "apim-live-test":
        return SUFFIX.fullmatch(value) is not None
    container, _, prefix = value.partition("/")
    pattern = DATA_PREFIXES.get(container)
    return pattern is not None and pattern.fullmatch(prefix) is not None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Delete one explicitly named platform resource")
    parser.add_argument("outputs", type=Path, help="deployment outputs JSON (ARM properties.outputs)")
    parser.add_argument("kind", choices=[*NAMESPACES, "apim-live-test", "data"])
    parser.add_argument("target", help="RayJob or RayService name, live-test suffix, or <container>/<prefix>")
    parser.add_argument("--dry-run", action="store_true", help="check and print the delete commands only")
    parser.add_argument("--delete-data", action="store_true", help="required for the data target")
    parser.add_argument("--confirm", help="repeat the data target exactly")
    parser.add_argument("--models", type=Path, default=ROOT / "config/models.json")
    args = parser.parse_args(argv)
    if not valid_target(args.kind, args.target):
        parser.error(f"invalid {args.kind} target: {args.target!r}")
    try:
        context = load_context(args.outputs)
        models = load_models(args.models)
    except (ConfigurationError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    try:
        if args.kind in NAMESPACES:
            plan = plan_workload(context, models, args.kind, args.target)
        elif args.kind == "apim-live-test":
            plan = plan_apim(context, args.target)
        else:
            plan = plan_data(context, models, args.target, args)
    except Refused as error:
        print(f"cleanup refused: {error}", file=sys.stderr)
        return 1
    if args.kind == "data":
        print("note: blob versioning keeps the deleted blobs as previous versions, billed until deleted explicitly; "
              "see docs/guides/10-operations-and-cleanup.md", file=sys.stderr)
    if args.dry_run:
        for command in plan:
            print(f"would run: {shlex.join(command)}")
        return 0
    failures = 0
    for command in plan:
        result = run(command)
        if result.returncode != 0:
            failures += 1
            print(f"cleanup failed: {shlex.join(command)}: {result.stderr.strip()}", file=sys.stderr)
        else:
            print(f"deleted: {shlex.join(command)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
