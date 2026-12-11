#!/usr/bin/env bash
# Renders the LoRA training RayJob and submits it to the Kueue training queue.
# Run from a VNet-connected management host as a model developer (AKS Cluster User Role + model-developer Role).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON="${PYTHON:-python3}"
NAMESPACE="model-training"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

usage() {
  cat >&2 <<EOF
usage: $0 <deployment-outputs.json> --image <acr>/<repo>@sha256:<digest> --dataset-revision <revision>
          [--run-id <name>] [--dry-run]
EOF
  exit 2
}

[[ $# -ge 1 && -f "$1" ]] || usage
OUTPUTS="$1"
shift
IMAGE="" DATASET_REVISION="" RUN_ID="" DRY_RUN=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --image) [[ $# -ge 2 ]] || usage; IMAGE="$2"; shift 2 ;;
    --dataset-revision) [[ $# -ge 2 ]] || usage; DATASET_REVISION="$2"; shift 2 ;;
    --run-id) [[ $# -ge 2 ]] || usage; RUN_ID="$2"; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    *) usage ;;
  esac
done
[[ -n "$IMAGE" && -n "$DATASET_REVISION" ]] || usage
[[ -n "$RUN_ID" ]] || RUN_ID="$("$PYTHON" -m samples.training.submit_values run-id)"

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

# Validate every input and render before touching Azure or the cluster.
"$PYTHON" -m samples.training.submit_values values "$OUTPUTS" \
  --image "$IMAGE" --dataset-revision "$DATASET_REVISION" --run-id "$RUN_ID" > "$WORKDIR/values.json"
"$PYTHON" -m scripts.render "$ROOT/samples/training/rayjob.yaml.tmpl" --values "$WORKDIR/values.json" \
  > "$WORKDIR/rayjob.yaml"

if $DRY_RUN; then
  cat "$WORKDIR/rayjob.yaml"
  exit 0
fi

CLUSTER="$("$PYTHON" -m samples.training.submit_values cluster "$OUTPUTS")"
RESOURCE_GROUP="${CLUSTER%%$'\n'*}"
AKS_NAME="${CLUSTER#*$'\n'}"
k() { kubectl "$@" --context "$AKS_NAME"; }

az aks get-credentials --resource-group "$RESOURCE_GROUP" --name "$AKS_NAME" --overwrite-existing
kubelogin convert-kubeconfig -l azurecli --context "$AKS_NAME"
# create, not apply: run ids are single-use and model developers have no update permission on RayJobs.
k -n "$NAMESPACE" create -f - < "$WORKDIR/rayjob.yaml"

cat >&2 <<EOF
RayJob $RUN_ID created suspended; Kueue starts it when the training queue has quota.
  status:     python -m scripts.status $RUN_ID -n $NAMESPACE
  job logs:   kubectl --context $AKS_NAME -n $NAMESPACE logs -f job/$RUN_ID
  head logs:  kubectl --context $AKS_NAME -n $NAMESPACE logs -f -c ray-head -l ray.io/node-type=head,ray.io/cluster=\$(
                kubectl --context $AKS_NAME -n $NAMESPACE get rayjob $RUN_ID -o jsonpath='{.status.rayClusterName}')
  events:     kubectl --context $AKS_NAME -n $NAMESPACE get events --field-selector involvedObject.name=$RUN_ID
EOF
