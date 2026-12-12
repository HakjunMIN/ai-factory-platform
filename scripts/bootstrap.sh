#!/usr/bin/env bash
# Checks the AKS managed KubeRay and Kueue extensions (infra/modules/aks.bicep), then applies workload identities,
# isolation policies, the training queue and the managed Prometheus scrape targets on the private AKS cluster.
# Run from a VNet-connected management host as a member of the AKS admin group.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

log() { printf '==> %s\n' "$*" >&2; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

if [[ $# -ne 1 || ! -f "$1" ]]; then
  echo "usage: $0 <deployment-outputs.json>" >&2
  exit 2
fi
OUTPUTS="$1"
[[ -n "${MODEL_DEVELOPER_GROUP_OBJECT_ID:-}" ]] ||
  fail "MODEL_DEVELOPER_GROUP_OBJECT_ID must be set to the model developer Entra group object ID"

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

# Validate every input before touching Azure or the cluster.
"$PYTHON" -m scripts.bootstrap_values values "$OUTPUTS" > "$WORKDIR/values.json"
CLUSTER="$("$PYTHON" -m scripts.bootstrap_values cluster "$OUTPUTS")"
RESOURCE_GROUP="${CLUSTER%%$'\n'*}"
AKS_NAME="${CLUSTER#*$'\n'}"

# Every call names the context so a context switch during the run cannot target another cluster.
k() { kubectl "$@" --context "$AKS_NAME"; }

apply_file() {
  log "Applying ${1#"$ROOT"/}"
  k apply -f "$1"
}

apply_rendered() {
  log "Rendering and applying ${1#"$ROOT"/}"
  "$PYTHON" -m scripts.render "$1" --values "$WORKDIR/values.json" > "$WORKDIR/rendered.yaml"
  k apply -f - < "$WORKDIR/rendered.yaml"
}

# Usage: require_extension <extension name> <namespace> <deployment>... -- <crd>...
require_extension() {
  local name="$1" namespace="$2" state deployment
  shift 2
  log "Checking AKS extension $name"
  state="$(az k8s-extension show --resource-group "$RESOURCE_GROUP" --cluster-name "$AKS_NAME" \
    --cluster-type managedClusters --name "$name" --query provisioningState --output tsv)" ||
    fail "cannot read AKS extension $name; deploy infra/main.bicep and install the k8s-extension Azure CLI extension"
  [[ "$state" == "Succeeded" ]] || fail "AKS extension $name is '${state:-missing}', expected Succeeded"
  while [[ "$1" != "--" ]]; do
    deployment="$1"
    shift
    k rollout status "deployment/$deployment" --namespace "$namespace" --timeout=10m
  done
  shift
  k wait --for=condition=Established --timeout=2m "${@/#/crd/}"
}

# Kueue's webhook certificate can lag the controller readiness for a short time after install.
# Usage: apply_queue apply_file|apply_rendered <manifest>
apply_queue() {
  local attempt
  for attempt in 1 2 3 4 5 6; do
    if "$1" "$2"; then
      return 0
    fi
    log "Kueue webhook not ready, retrying in 10s ($attempt/6)"
    sleep 10
  done
  fail "could not apply ${2#"$ROOT"/}"
}

log "Connecting to $RESOURCE_GROUP/$AKS_NAME"
az aks get-credentials --resource-group "$RESOURCE_GROUP" --name "$AKS_NAME" --overwrite-existing
kubelogin convert-kubeconfig -l azurecli --context "$AKS_NAME"
k get --raw /readyz > /dev/null
k get validatingadmissionpolicies.admissionregistration.k8s.io > /dev/null ||
  fail "ValidatingAdmissionPolicy API is unavailable; Kubernetes 1.34 or later is required"

# Kueue manages RayJobs, so KubeRay must be ready first.
require_extension kuberay kuberay-system kuberay-operator -- \
  rayclusters.ray.io rayjobs.ray.io rayservices.ray.io
require_extension aks-kueue kueue-system kueue-controller-manager kueue-extension -- \
  clusterqueues.kueue.x-k8s.io localqueues.kueue.x-k8s.io resourceflavors.kueue.x-k8s.io \
  workloadpriorityclasses.kueue.x-k8s.io workloads.kueue.x-k8s.io

apply_file "$ROOT/platform/policies/namespaces.yaml"

apply_rendered "$ROOT/platform/policies/workload-service-accounts.yaml"
apply_rendered "$ROOT/platform/policies/rbac.yaml"
apply_rendered "$ROOT/platform/policies/quotas.yaml"
apply_file "$ROOT/platform/policies/network-policies.yaml"
apply_file "$ROOT/platform/policies/admission.yaml"

apply_queue apply_file "$ROOT/platform/queues/resource-flavors.yaml"
apply_queue apply_rendered "$ROOT/platform/queues/cluster-queues.yaml"
apply_queue apply_file "$ROOT/platform/queues/local-queues.yaml"
k wait clusterqueue/training --for=condition=Active --timeout=2m

# The managed Prometheus add-on (Bicep azureMonitorProfile.metrics) installs these CRDs.
k get crd podmonitors.azmonitoring.coreos.com servicemonitors.azmonitoring.coreos.com > /dev/null ||
  fail "Managed Prometheus CRDs are missing; check azureMonitorProfile.metrics on the cluster"
apply_file "$ROOT/platform/monitoring/ama-metrics-settings.yaml"
apply_file "$ROOT/platform/monitoring/metrics.yaml"

log "Platform bootstrap complete. Next: docs/guides/02-platform-bootstrap.md verification steps."
