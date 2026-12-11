#!/usr/bin/env bash
# Installs the KubeRay and Kueue operators, workload identities, isolation policies, the training queue and the
# managed Prometheus scrape targets on the private AKS cluster.
# Run from a VNet-connected management host as a member of the AKS admin group.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
KUBERAY_REPO="https://ray-project.github.io/kuberay-helm/"
KUEUE_CHART="oci://registry.k8s.io/kueue/charts/kueue"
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
KUBERAY_VERSION="$("$PYTHON" -m scripts.bootstrap_values version kuberayChart)"
KUEUE_VERSION="$("$PYTHON" -m scripts.bootstrap_values version kueueChart)"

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
  fail "ValidatingAdmissionPolicy API is unavailable; Kubernetes 1.30 or later is required"

apply_file "$ROOT/platform/policies/namespaces.yaml"

log "Installing KubeRay operator $KUBERAY_VERSION"
helm upgrade --install kuberay-operator kuberay-operator --repo "$KUBERAY_REPO" --version "$KUBERAY_VERSION" \
  --namespace kuberay-system --values "$ROOT/platform/operators/kuberay-values.yaml" \
  --wait --timeout 10m --kube-context "$AKS_NAME"

log "Installing Kueue $KUEUE_VERSION"
helm upgrade --install kueue "$KUEUE_CHART" --version "$KUEUE_VERSION" \
  --namespace kueue-system --values "$ROOT/platform/operators/kueue-values.yaml" \
  --wait --timeout 10m --kube-context "$AKS_NAME"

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
