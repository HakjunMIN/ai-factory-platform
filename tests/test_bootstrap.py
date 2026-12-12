import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.test_context import outputs

ROOT = Path(__file__).resolve().parents[1]

FAKE = """#!/usr/bin/env bash
line="$(basename "$0") $*"
echo "$line" >> "$CALL_LOG"
for arg in "$@"; do
  if [ "$arg" = "-" ]; then { echo '---'; cat; } >> "$CALL_LOG.stdin"; fi
done
if [ -n "${FAIL_ON:-}" ] && [[ "$line" == *"$FAIL_ON"* ]]; then
  echo "simulated failure: $line" >&2
  exit 1
fi
if [[ "$line" == "az k8s-extension show"* ]]; then
  echo "${EXTENSION_STATE-Succeeded}"
fi
"""


@pytest.fixture
def harness(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("az", "kubelogin", "kubectl", "helm"):
        path = bin_dir / name
        path.write_text(FAKE)
        path.chmod(0o755)
    context = tmp_path / "outputs.json"
    context.write_text(json.dumps(outputs()))
    log = tmp_path / "calls.log"

    def run(context_values=None, **extra_env):
        data = outputs()
        for name, value in (context_values or {}).items():
            data[name]["value"] = value
        context.write_text(json.dumps(data))
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CALL_LOG": str(log),
            "PYTHON": sys.executable,
            "MODEL_DEVELOPER_GROUP_OBJECT_ID": "44444444-4444-4444-4444-444444444444",
            **extra_env,
        }
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/bootstrap.sh"), str(context)],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
            check=False,
        )
        calls = log.read_text().splitlines() if log.exists() else []
        stdin = Path(f"{log}.stdin").read_text() if Path(f"{log}.stdin").exists() else ""
        return result, calls, stdin

    return run


def position(calls, *fragments):
    return next(index for index, call in enumerate(calls) if all(fragment in call for fragment in fragments))


def test_bootstrap_applies_platform_in_order(harness):
    result, calls, stdin = harness()
    assert result.returncode == 0, result.stderr
    order = [
        position(calls, "az aks get-credentials", "--resource-group rg-example", "--name aks-example"),
        position(calls, "kubelogin convert-kubeconfig", "-l azurecli"),
        position(calls, "kubectl get --raw /readyz"),
        position(calls, "az k8s-extension show", "--cluster-type managedClusters", "--name kuberay"),
        position(calls, "kubectl rollout status deployment/kuberay-operator", "--namespace kuberay-system"),
        position(calls, "kubectl wait", "--for=condition=Established", "crd/rayjobs.ray.io", "crd/rayservices.ray.io"),
        position(calls, "az k8s-extension show", "--cluster-type managedClusters", "--name aks-kueue"),
        position(calls, "kubectl rollout status deployment/kueue-controller-manager", "--namespace kueue-system"),
        position(calls, "kubectl rollout status deployment/kueue-extension", "--namespace kueue-system"),
        position(calls, "kubectl wait", "--for=condition=Established", "crd/clusterqueues.kueue.x-k8s.io"),
        position(calls, "kubectl apply", "platform/policies/namespaces.yaml"),
        position(calls, "kubectl apply", "platform/policies/admission.yaml"),
        position(calls, "kubectl apply", "platform/queues/resource-flavors.yaml"),
        position(calls, "kubectl apply", "platform/queues/local-queues.yaml"),
        position(calls, "kubectl get crd", "podmonitors.azmonitoring.coreos.com"),
        position(calls, "kubectl apply", "platform/monitoring/ama-metrics-settings.yaml"),
        position(calls, "kubectl apply", "platform/monitoring/metrics.yaml"),
    ]
    assert order == sorted(order)
    assert "11111111-1111-1111-1111-111111111111" in stdin
    assert "44444444-4444-4444-4444-444444444444" in stdin
    assert "$" not in stdin
    # The AKS extensions own the operators; bootstrap only checks them.
    assert not any(call.startswith("helm") for call in calls)


def test_bootstrap_renders_gpu_quotas_from_deployment_outputs(harness):
    result, calls, stdin = harness(context_values={"trainMaxCount": 2, "serveMaxCount": 3})
    assert result.returncode == 0, result.stderr
    applied = [doc for doc in yaml.safe_load_all(stdin) if doc]
    (queue,) = [doc for doc in applied if doc["kind"] == "ClusterQueue"]
    flavors = {flavor["name"]: flavor for flavor in queue["spec"]["resourceGroups"][0]["flavors"]}
    gpu = {item["name"]: item["nominalQuota"] for item in flavors["training-gpu"]["resources"]}
    assert gpu["nvidia.com/gpu"] == "2"
    quotas = {
        doc["metadata"]["namespace"]: doc["spec"]["hard"]["requests.nvidia.com/gpu"]
        for doc in applied
        if doc["kind"] == "ResourceQuota"
    }
    assert quotas == {"model-training": "2", "model-serving": "3"}
    applied_files = [call for call in calls if call.startswith("kubectl apply -f /")]
    assert not any("quotas.yaml" in call or "cluster-queues.yaml" in call for call in applied_files)


@pytest.mark.parametrize("state", ["Failed", "Creating", ""])
def test_bootstrap_stops_until_the_extensions_succeed(harness, state):
    result, calls, _ = harness(EXTENSION_STATE=state)
    assert result.returncode != 0
    assert "kuberay" in result.stderr
    assert not any("kueue" in call for call in calls)
    assert not any(call.startswith("kubectl apply") for call in calls)


@pytest.mark.parametrize(
    "failure",
    [
        "az k8s-extension show",
        "rollout status deployment/kuberay-operator",
        "crd/rayjobs.ray.io",
        "rollout status deployment/kueue-extension",
        "crd/clusterqueues.kueue.x-k8s.io",
    ],
)
def test_bootstrap_stops_when_an_extension_is_not_ready(harness, failure):
    result, calls, _ = harness(FAIL_ON=failure)
    assert result.returncode != 0
    assert not any(call.startswith("kubectl apply") for call in calls)


@pytest.mark.parametrize("group", ["", "model-developers"])
def test_bootstrap_requires_developer_group_before_touching_cluster(harness, group):
    result, calls, _ = harness(MODEL_DEVELOPER_GROUP_OBJECT_ID=group)
    assert result.returncode != 0
    assert "MODEL_DEVELOPER_GROUP_OBJECT_ID" in result.stderr
    assert calls == []


def test_bootstrap_explains_missing_managed_prometheus(harness):
    result, calls, _ = harness(FAIL_ON="kubectl get crd")
    assert result.returncode != 0
    assert "Managed Prometheus" in result.stderr
    assert not any("platform/monitoring" in call for call in calls)
