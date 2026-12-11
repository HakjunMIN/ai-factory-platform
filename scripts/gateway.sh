#!/usr/bin/env bash
# Applies the private HTTPS serving Gateway and its HTTPRoute. Rerun when the certificate name or hostname changes,
# from a VNet-connected management host as a member of the AKS admin group, after scripts/bootstrap.sh.
# The certificate must already exist in the platform Key Vault (docs/guides/05-serving.md).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

usage() {
  echo "usage: $0 <deployment-outputs.json> --certificate-name <key-vault-certificate> [--dry-run]" >&2
  exit 2
}

[[ $# -ge 1 && -f "$1" ]] || usage
OUTPUTS="$1"
shift
CERTIFICATE="" DRY_RUN=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --certificate-name) [[ $# -ge 2 ]] || usage; CERTIFICATE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    *) usage ;;
  esac
done
[[ -n "$CERTIFICATE" ]] || usage

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

# Validate every input and render before touching Azure or the cluster.
"$PYTHON" -m scripts.bootstrap_values gateway "$OUTPUTS" --certificate-name "$CERTIFICATE" > "$WORKDIR/values.json"
"$PYTHON" -m scripts.render "$ROOT/platform/gateway/gateway.yaml.tmpl" --values "$WORKDIR/values.json" \
  > "$WORKDIR/gateway.yaml"
"$PYTHON" -m scripts.render "$ROOT/platform/gateway/httproute.yaml.tmpl" --values "$WORKDIR/values.json" \
  > "$WORKDIR/httproute.yaml"

if $DRY_RUN; then
  cat "$WORKDIR/gateway.yaml"
  echo "---"
  cat "$WORKDIR/httproute.yaml"
  exit 0
fi

CLUSTER="$("$PYTHON" -m scripts.bootstrap_values cluster "$OUTPUTS")"
RESOURCE_GROUP="${CLUSTER%%$'\n'*}"
AKS_NAME="${CLUSTER#*$'\n'}"
k() { kubectl "$@" --context "$AKS_NAME"; }

az aks get-credentials --resource-group "$RESOURCE_GROUP" --name "$AKS_NAME" --overwrite-existing
kubelogin convert-kubeconfig -l azurecli --context "$AKS_NAME"
k -n platform-gateway apply -f - < "$WORKDIR/gateway.yaml"
# Accepted turns True only when the listener resolves its certificate synced from Key Vault; Istio reports
# Programmed as soon as the internal load balancer service exists, even with the certificate missing.
k -n platform-gateway wait gateway/serving --for=condition=Accepted --timeout=10m
k -n platform-gateway wait gateway/serving --for=condition=Programmed --timeout=10m
k -n model-serving apply -f - < "$WORKDIR/httproute.yaml"

echo "Gateway serving is programmed; next: docs/guides/05-serving.md verification steps." >&2
