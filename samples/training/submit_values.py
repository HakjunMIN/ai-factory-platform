"""Validates training submission inputs so samples/training/submit.sh never parses JSON in shell."""

from __future__ import annotations

import argparse
import json
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

from samples.common.artifacts import CONTENT_REVISION, IMAGE_DIGEST, RUN_ID
from scripts.lib.context import ConfigurationError, DeploymentContext, load_context, require_backend


def default_run_id() -> str:
    return f"qwen-lora-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{secrets.token_hex(2)}"


def pinned_image(context: DeploymentContext, image: str) -> str:
    if not IMAGE_DIGEST.fullmatch(image) or image.split("/", 1)[0] != context.acrLoginServer:
        raise ConfigurationError(f"image must be pinned by digest in {context.acrLoginServer}: <repo>@sha256:<digest>")
    return image


def job_values(
    context: DeploymentContext, image: str, dataset_revision: str, run_id: str | None = None
) -> dict[str, str | int]:
    """Values for rayjob.yaml.tmpl; the job uses one GPU worker per node of the training pool (trainMaxCount)."""
    run_id = default_run_id() if run_id is None else run_id
    if not RUN_ID.fullmatch(run_id):
        raise ConfigurationError("run id must be a lowercase DNS label of at most 40 characters")
    pinned_image(context, image)
    if not CONTENT_REVISION.fullmatch(dataset_revision):
        raise ConfigurationError("dataset revision must be the content revision printed by prepare_data, e.g. viggo-<12 hex>")
    return {
        "RUN_ID": run_id,
        "TRAINING_IMAGE": image,
        "DATASET_REVISION": dataset_revision,
        "AZURE_STORAGE_ACCOUNT_NAME": context.storageAccountName,
        "TRAIN_WORKERS": context.trainMaxCount,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    values = commands.add_parser("values", help="JSON values for scripts.render")
    values.add_argument("outputs", type=Path)
    values.add_argument("--image", required=True)
    values.add_argument("--dataset-revision", required=True)
    values.add_argument("--run-id", required=True)
    commands.add_parser("cluster", help="resource group and AKS name; fails when GPU is disabled").add_argument(
        "outputs", type=Path
    )
    commands.add_parser("registry", help="ACR login server for training images").add_argument("outputs", type=Path)
    commands.add_parser("run-id", help="print a new run id")
    args = parser.parse_args()
    try:
        if args.command == "values":
            context = load_context(args.outputs)
            print(json.dumps(job_values(context, args.image, args.dataset_revision, args.run_id)))
        elif args.command == "cluster":
            context = load_context(args.outputs)
            require_backend(context, "aks")
            print(context.resourceGroup)
            print(context.aksName)
        elif args.command == "registry":
            print(load_context(args.outputs).acrLoginServer)
        else:
            print(default_run_id())
    except (OSError, ConfigurationError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
