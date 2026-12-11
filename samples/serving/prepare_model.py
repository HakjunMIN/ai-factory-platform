"""Init container for the serving RayService: downloads one exported model revision before the Ray worker starts.

A failure exits non-zero, so Kubernetes keeps the Ray worker and its Serve replica from starting and the
RayService never reports ready on an unverified model.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from samples.common.artifacts import (
    ArtifactError,
    ArtifactManifest,
    check_export_id,
    check_serving_files,
    download_artifact,
)
from samples.common.runtime import container_client, required_env

# Must match model_source in samples/serving/rayservice.yaml.tmpl (enforced by tests).
MODEL_ROOT = Path("/tmp/ai-platform/models")
MODEL_CONTAINER = "models"


def _serving_prefix(manifest_prefix: str) -> str:
    parts = PurePosixPath(manifest_prefix).parts
    if len(parts) != 2 or parts[0] != "serving" or str(PurePosixPath(*parts)) != manifest_prefix:
        raise ArtifactError(f"Serving revisions live under serving/<export-id>, not {manifest_prefix!r}")
    check_export_id(parts[1])
    return manifest_prefix


def prepare_model(manifest_prefix: str, local_dir: Path, *, container: Any = None) -> ArtifactManifest:
    """Download and verify ``serving/<export-id>`` into ``local_dir``; nothing is left behind on failure."""
    prefix = _serving_prefix(manifest_prefix)
    local_dir = Path(local_dir)
    if container is None:
        container = container_client(required_env("AZURE_STORAGE_ACCOUNT_NAME"), MODEL_CONTAINER)
    # A restarted init container finds the previous attempt; start clean instead of mixing files.
    shutil.rmtree(local_dir, ignore_errors=True)
    try:
        manifest = download_artifact(container, prefix, local_dir)
        if manifest.get("servingPrefix") != prefix:
            raise ArtifactError(f"Manifest servingPrefix {manifest.get('servingPrefix')!r} does not match {prefix!r}")
        check_serving_files(local_dir)
    except Exception:
        shutil.rmtree(local_dir, ignore_errors=True)
        raise
    return manifest


def main() -> int:
    try:
        export_id = required_env("EXPORT_ID")
        container = container_client(required_env("AZURE_STORAGE_ACCOUNT_NAME"), MODEL_CONTAINER)
        manifest = prepare_model(f"serving/{export_id}", MODEL_ROOT / export_id, container=container)
    except ArtifactError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(
        f"Prepared serving/{export_id}: {len(manifest['files'])} files, "
        f"base {manifest['baseModelId']}@{manifest['baseModelRevision']}, training run {manifest['runId']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
