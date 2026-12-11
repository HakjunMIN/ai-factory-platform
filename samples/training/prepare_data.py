"""Download, verify and publish the viggo dataset used by the AKS KubeRay LoRA sample.

The source files are the ones the AKS sample uses (GEM/viggo, CC-BY-SA-4.0). Every source file must match
its pinned SHA-256; the published revision is derived from the prepared content, so the same input always
yields the same ``datasets/viggo/<revision>/`` prefix.

    python -m samples.training.prepare_data --output .work/viggo                      # local only
    python -m samples.training.prepare_data --output .work/viggo --upload outputs/deployment.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import urllib.request
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from samples.common.artifacts import (
    MANIFEST_NAME,
    ArtifactError,
    describe_files,
    file_digest,
    publish_artifact,
)

DATASET = "viggo"
CONTAINER = "datasets"
SOURCE_URL = "https://viggo-ds.s3.amazonaws.com/"
ORIGIN = "GEM/viggo (Juraska et al., 2019)"
LICENSE = "CC-BY-SA-4.0"
SOURCE_SHA256 = {
    "train.jsonl": "a6def4655a053e4a6844c01d9c5cc78d6097a1f8b6870e3b3795dddb5ebb9678",
    "val.jsonl": "ef265629e60ab5cef84e574ed7d022379c0ff6568d7030d740d3361dc3af4ddf",
    "test.jsonl": "6bee97a2ca59bb1b54b0f0f5e8a4dafcbe458047cc28b7c8e7fd70c15d1c311d",
    "dataset_info.json": "dc3f020d20d8e6c665e392fbe343b856b0c4a996d77485b1ff582f1019aeab9a",
}
INFO_FILE = "dataset_info.json"


def prepare_dataset(source: Path, destination: Path, expected: Mapping[str, str] = SOURCE_SHA256) -> dict[str, Any]:
    source, destination = Path(source), Path(destination)
    if destination.exists():
        raise ArtifactError(f"{destination} already exists")
    for name, digest in expected.items():
        path = source / name
        if not path.is_file() or file_digest(path)[1] != digest:
            raise ArtifactError(f"{name} does not match the pinned SHA-256 {digest}")
    info = json.loads((source / INFO_FILE).read_text())
    for entry in info.values():
        if "file_name" in entry:
            name = PurePosixPath(entry["file_name"]).name
            if name not in expected or name == INFO_FILE:
                raise ArtifactError(f"dataset_info.json references an unpinned file: {entry['file_name']}")
            entry["file_name"] = name
    try:
        destination.mkdir(parents=True)
        for name in expected:
            if name != INFO_FILE:
                shutil.copyfile(source / name, destination / name)
        (destination / INFO_FILE).write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n")
        files = describe_files(destination)
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    fingerprint = "\n".join(f"{entry['path']}:{entry['sha256']}" for entry in files)
    return {
        "schemaVersion": 1,
        "dataset": DATASET,
        "revision": f"{DATASET}-{hashlib.sha256(fingerprint.encode()).hexdigest()[:12]}",
        "origin": ORIGIN,
        "license": LICENSE,
        "source": {"url": SOURCE_URL, "sha256": dict(expected)},
        "files": files,
    }


def download_source(directory: Path) -> None:
    for name in SOURCE_SHA256:
        with urllib.request.urlopen(SOURCE_URL + name, timeout=120) as response, open(directory / name, "wb") as out:
            shutil.copyfileobj(response, out)


def upload(manifest: dict[str, Any], root: Path, context_path: Path) -> str:
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import ContainerClient

    from scripts.lib.context import load_context

    context = load_context(context_path)
    container = ContainerClient(
        f"https://{context.storageAccountName}.blob.core.windows.net", CONTAINER, credential=DefaultAzureCredential()
    )
    prefix = f"{DATASET}/{manifest['revision']}"
    manifest_blob = f"{prefix}/{MANIFEST_NAME}"
    if container.get_blob_client(manifest_blob).exists():
        existing = json.loads(container.download_blob(manifest_blob).readall())
        if existing.get("files") != manifest["files"]:
            raise ArtifactError(f"{CONTAINER}/{manifest_blob} exists with different content")
        print(f"already published: {CONTAINER}/{manifest_blob}", file=sys.stderr)
        return prefix
    publish_artifact(container, prefix, root, manifest)
    print(f"published: {CONTAINER}/{manifest_blob}", file=sys.stderr)
    return prefix


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, required=True, help="New directory for the prepared files")
    parser.add_argument("--upload", type=Path, metavar="OUTPUTS_JSON", help="Deployment outputs; publish to Blob")
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory() as download_dir:
            download_source(Path(download_dir))
            manifest = prepare_dataset(Path(download_dir), args.output)
        (args.output.parent / f"{args.output.name}.manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        if args.upload:
            upload(manifest, args.output, args.upload)
    except (OSError, ArtifactError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(manifest["revision"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
