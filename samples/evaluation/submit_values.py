"""Validates export submission inputs so samples/evaluation/submit.sh never parses JSON in shell."""

from __future__ import annotations

import argparse
import json
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

from samples.common.artifacts import RUN_ID, ArtifactError, check_export_id
from samples.training.submit_values import pinned_image
from scripts.lib.context import ConfigurationError, DeploymentContext, load_context


def default_export_id() -> str:
    return f"qwen-export-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{secrets.token_hex(2)}"


def job_values(
    context: DeploymentContext, image: str, training_run_id: str, export_id: str | None = None
) -> dict[str, str]:
    export_id = default_export_id() if export_id is None else export_id
    try:
        check_export_id(export_id)
    except ArtifactError as error:
        raise ConfigurationError(f"{error}; use a lowercase DNS label of at most 40 characters") from error
    if not RUN_ID.fullmatch(training_run_id):
        raise ConfigurationError("training run id must be the RUN_ID of a published training run")
    return {
        "EXPORT_ID": export_id,
        "TRAINING_RUN_ID": training_run_id,
        "INFERENCE_IMAGE": pinned_image(context, image),
        "AZURE_STORAGE_ACCOUNT_NAME": context.storageAccountName,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    values = commands.add_parser("values", help="JSON values for scripts.render")
    values.add_argument("outputs", type=Path)
    values.add_argument("--image", required=True)
    values.add_argument("--training-run-id", required=True)
    values.add_argument("--export-id", required=True)
    commands.add_parser("export-id", help="print a new export id")
    args = parser.parse_args()
    try:
        if args.command == "values":
            context = load_context(args.outputs)
            print(json.dumps(job_values(context, args.image, args.training_run_id, args.export_id)))
        else:
            print(default_export_id())
    except (OSError, ConfigurationError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
