#!/usr/bin/env bash
# Renders the serving RayService for one exported model revision and applies it to the model-serving namespace.
# Run from a VNet-connected management host as a model developer (AKS Cluster User Role + model-serving Role).
# Applying a new export id starts a NewCluster upgrade: the current revision keeps serving until the new one is ready.
# A published AKS alias follows the RayService, so changing its revision needs --allow-published-change and a
# publish_model run afterwards; otherwise the model API would serve a revision the catalog does not record.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON="${PYTHON:-python3}"
NAMESPACE="model-serving"
SERVICE="qwen-finetuned"
POLL_SECONDS="${SERVING_POLL_SECONDS:-30}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

usage() {
  cat >&2 <<EOF
usage: $0 <deployment-outputs.json> --image <acr>/<repo>@sha256:<digest> --export-id <export-id>
          [--models <models.json>] [--allow-published-change] [--dry-run] [--wait <seconds>]
EOF
  exit 2
}

[[ $# -ge 1 && -f "$1" ]] || usage
OUTPUTS="$1"
shift
IMAGE="" EXPORT_ID="" DRY_RUN=false WAIT=0 MODELS="$ROOT/config/models.json" ALLOW_CHANGE=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --image) [[ $# -ge 2 ]] || usage; IMAGE="$2"; shift 2 ;;
    --export-id) [[ $# -ge 2 ]] || usage; EXPORT_ID="$2"; shift 2 ;;
    --wait) [[ $# -ge 2 && "$2" =~ ^[0-9]+$ ]] || usage; WAIT="$2"; shift 2 ;;
    --models) [[ $# -ge 2 ]] || usage; MODELS="$2"; shift 2 ;;
    --allow-published-change) ALLOW_CHANGE=(--allow-published-change); shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    *) usage ;;
  esac
done
[[ -n "$IMAGE" && -n "$EXPORT_ID" ]] || usage

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

# Validate every input and render before touching Azure or the cluster.
CHANGED_ALIASES="$("$PYTHON" -m samples.serving.deploy_values published "$MODELS" --export-id "$EXPORT_ID" \
  ${ALLOW_CHANGE[@]+"${ALLOW_CHANGE[@]}"})"
"$PYTHON" -m samples.serving.deploy_values values "$OUTPUTS" --image "$IMAGE" --export-id "$EXPORT_ID" \
  > "$WORKDIR/values.json"
"$PYTHON" -m scripts.render "$ROOT/samples/serving/rayservice.yaml.tmpl" --values "$WORKDIR/values.json" \
  > "$WORKDIR/rayservice.yaml"

if $DRY_RUN; then
  cat "$WORKDIR/rayservice.yaml"
  exit 0
fi

CLUSTER="$("$PYTHON" -m samples.serving.deploy_values cluster "$OUTPUTS")"
RESOURCE_GROUP="${CLUSTER%%$'\n'*}"
AKS_NAME="${CLUSTER#*$'\n'}"
k() { kubectl "$@" --context "$AKS_NAME"; }

az aks get-credentials --resource-group "$RESOURCE_GROUP" --name "$AKS_NAME" --overwrite-existing
kubelogin convert-kubeconfig -l azurecli --context "$AKS_NAME"
# The new RayCluster needs a GPU beside the one the serving cluster holds; refuse instead of leaving it Pending.
k -n "$NAMESPACE" get resourcequota gpu -o json > "$WORKDIR/quota.json"
"$PYTHON" -m samples.serving.deploy_values capacity < "$WORKDIR/quota.json"
# Without an active cluster (first deployment, or the RayService was recreated) nothing serves until this one is ready.
ACTIVE_CLUSTER="$(k -n "$NAMESPACE" get rayservice "$SERVICE" --ignore-not-found \
  -o jsonpath='{.status.activeServiceStatus.rayClusterName}')"
if [[ -n "$ACTIVE_CLUSTER" ]]; then
  MEANWHILE="the current revision serves until the new cluster is ready"
  ON_TIMEOUT="the previous revision keeps serving"
else
  MEANWHILE="no revision serves until the new cluster is ready"
  ON_TIMEOUT="no revision is serving"
fi
k -n "$NAMESPACE" apply -f - < "$WORKDIR/rayservice.yaml"

cat >&2 <<EOF
RayService $SERVICE applied with revision $EXPORT_ID; $MEANWHILE.
  status:    python -m scripts.status --serving --context $AKS_NAME --expect-revision $EXPORT_ID
  events:    kubectl --context $AKS_NAME -n $NAMESPACE describe rayservice $SERVICE
  download:  kubectl --context $AKS_NAME -n $NAMESPACE logs -c prepare-model \\
               -l ray.io/node-type=worker,ai-platform.io/serving-revision=$EXPORT_ID
EOF
for alias in $CHANGED_ALIASES; do
  cat >&2 <<EOF
Published alias $alias serves $EXPORT_ID once it is ready; record it after the status check reports Ready:
  python -m scripts.publish_model --context $OUTPUTS --alias $alias --revision $EXPORT_ID --models $MODELS
EOF
done

[[ "$WAIT" -gt 0 ]] || exit 0
DEADLINE=$((SECONDS + WAIT))
while true; do
  code=0
  "$PYTHON" -m scripts.status --serving --context "$AKS_NAME" --expect-revision "$EXPORT_ID" || code=$?
  case "$code" in
    0) echo "Revision $EXPORT_ID is serving." >&2; exit 0 ;;
    3) ;;
    *) echo "error: status check failed (exit $code)" >&2; exit "$code" ;;
  esac
  if (( SECONDS >= DEADLINE )); then
    echo "error: revision $EXPORT_ID is not serving after ${WAIT}s; $ON_TIMEOUT" >&2
    exit 3
  fi
  sleep "$POLL_SECONDS"
done
