#!/usr/bin/env bash
# Deletes one explicitly named platform resource: a RayJob, the RayService, a live-test APIM API, or one data prefix.
# Run from a VNet-connected management host after az aks get-credentials; see docs/guides/10-operations-and-cleanup.md.
# There is no target for a namespace, a resource group or a subscription. Use --dry-run to see the delete commands.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

exec "$PYTHON" -m scripts.cleanup "$@"
