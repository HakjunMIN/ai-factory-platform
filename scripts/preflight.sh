#!/usr/bin/env bash
# Checks deployment prerequisites read-only: tools, parameters, providers, roles, Entra groups, APIM and VM size
# availability, vCPU and Foundry quota, Private DNS zones and the serving certificate. --context <outputs.json> adds
# the management host checks after deployment. See docs/guides/09-validation.md.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  PATH="$ROOT/.venv/bin:$PATH"
fi
PYTHON="${PYTHON:-python3}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

exec "$PYTHON" -m scripts.preflight "$@"
