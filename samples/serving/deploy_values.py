"""Validates serving deployment inputs so samples/serving/deploy.sh never parses JSON in shell."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from samples.common.artifacts import ArtifactError, check_export_id
from samples.training.submit_values import pinned_image
from scripts.lib.context import (
    ConfigurationError,
    DeploymentContext,
    ModelEntry,
    load_context,
    load_models,
    require_backend,
)

GPU_RESOURCE = "requests.nvidia.com/gpu"


def service_values(context: DeploymentContext, image: str, export_id: str) -> dict[str, str]:
    try:
        check_export_id(export_id)
    except ArtifactError as error:
        raise ConfigurationError(f"{error}; pass the export id printed by samples/evaluation/submit.sh") from error
    return {
        "EXPORT_ID": export_id,
        "INFERENCE_IMAGE": pinned_image(context, image),
        "AZURE_STORAGE_ACCOUNT_NAME": context.storageAccountName,
    }


def check_capacity(quota: Mapping[str, Any], needed: int = 1) -> int:
    """Return the free serving GPUs; a NewCluster upgrade needs one beside the GPU the active cluster holds."""
    try:
        hard = int(quota["status"]["hard"][GPU_RESOURCE])
        used = int(quota["status"]["used"][GPU_RESOURCE])
    except (KeyError, TypeError, ValueError) as error:
        raise ConfigurationError(f"model-serving ResourceQuota gpu has no {GPU_RESOURCE} status") from error
    headroom = hard - used
    if headroom < needed:
        raise ConfigurationError(
            f"model-serving GPU quota has {headroom} of {hard} GPUs free; the new revision needs {needed}. "
            "An earlier update may still be in progress (pending pods count against the quota): "
            "check python -m scripts.status --serving"
        )
    return headroom


def check_published_revision(models: list[ModelEntry], export_id: str, allow_change: bool) -> list[str]:
    """Return the published AKS aliases whose served revision this deploy changes; refuse unless acknowledged.

    APIM routes every AKS alias to the one RayService without a revision, so once the new cluster is ready the
    public alias serves the new export before publish_model has checked and recorded it.
    """
    changed = [m for m in models if m["backend"] == "aks" and m["published"] and m["artifactRevision"] != export_id]
    if changed and not allow_change:
        published = ", ".join(f"{m['alias']} is published at revision {m['artifactRevision']}" for m in changed)
        raise ConfigurationError(
            f"{published}; deploying {export_id} changes what the model API serves. Unpublish first, or pass "
            "--allow-published-change and run python -m scripts.publish_model once the new revision is ready"
        )
    return [m["alias"] for m in changed]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    values = commands.add_parser("values", help="JSON values for scripts.render")
    values.add_argument("outputs", type=Path)
    values.add_argument("--image", required=True)
    values.add_argument("--export-id", required=True)
    commands.add_parser("cluster", help="resource group and AKS name; fails when GPU is disabled").add_argument(
        "outputs", type=Path
    )
    commands.add_parser("capacity", help="read the gpu ResourceQuota JSON on stdin; fails without headroom")
    published = commands.add_parser("published", help="published AKS aliases this export changes, one per line")
    published.add_argument("models", type=Path)
    published.add_argument("--export-id", required=True)
    published.add_argument("--allow-published-change", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "values":
            print(json.dumps(service_values(load_context(args.outputs), args.image, args.export_id)))
        elif args.command == "cluster":
            context = load_context(args.outputs)
            require_backend(context, "aks")
            print(context.resourceGroup)
            print(context.aksName)
        elif args.command == "published":
            models = load_models(args.models)
            for alias in check_published_revision(models, args.export_id, args.allow_published_change):
                print(alias)
        else:
            print(f"model-serving GPU headroom: {check_capacity(json.load(sys.stdin))}", file=sys.stderr)
    except (OSError, ConfigurationError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
