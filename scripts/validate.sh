#!/usr/bin/env bash
# Runs the checks that change nothing in Azure: unit tests (including template and policy rendering), Bicep build,
# and an offline Checkov scan. --live --context <outputs.json> also runs tests/live against an approved deployment.
# Prints PASS, FAIL, NOT RUN and SKIPPED separately; see docs/guides/09-validation.md.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  PATH="$ROOT/.venv/bin:$PATH"
fi
PYTHON="${PYTHON:-python3}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

exec "$PYTHON" -m scripts.validate "$@"
