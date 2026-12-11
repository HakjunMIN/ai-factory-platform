"""Manifest-gated artifact exchange through Azure Blob Storage.

A prefix is trusted only when ``manifest.json`` exists under it and every listed file matches its size
and SHA-256. Publishers upload content first and the manifest last; consumers verify every file before
exposing a download. The container argument is any object with the ``ContainerClient`` methods used
here, so the module does not import the Azure SDK.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Literal, TypedDict

MANIFEST_NAME = "manifest.json"
ADAPTER_FILES = ("adapter_config.json", "adapter_model.safetensors")
EVALUATION_FILES = ("metrics.json", "predictions.jsonl")
SERVING_FILES = ("config.json", "generation_config.json", "tokenizer.json", "tokenizer_config.json")
PICKLE_SUFFIXES = (".bin", ".pt", ".pth", ".pkl")
SHARD_INDEX = "model.safetensors.index.json"
CHAT_TEMPLATE_FILE = "chat_template.jinja"
TRAINING_FIELDS = (
    "runId",
    "baseModelId",
    "baseModelRevision",
    "datasetRevision",
    "imageDigest",
    "trainingConfig",
    "adapterPrefix",
)
MANIFEST_FIELDS = ("schemaVersion", *TRAINING_FIELDS, "evaluationPrefix", "servingPrefix", "files")
RESERVED_REVISIONS = frozenset({"latest"})

RUN_ID = re.compile(r"[a-z0-9]([-a-z0-9]{0,38}[a-z0-9])?")
HF_REPO_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
CONTENT_REVISION = re.compile(r"[a-z0-9][a-z0-9-]{0,40}-[0-9a-f]{12}")
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
IMAGE_DIGEST = re.compile(
    r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?(/[a-z0-9]+([._-][a-z0-9]+)*)+@sha256:[0-9a-f]{64}"
)
CHUNK = 8 * 1024 * 1024


class ArtifactError(ValueError):
    pass


class ArtifactFile(TypedDict):
    path: str
    sizeBytes: int
    sha256: str


class ArtifactManifest(TypedDict):
    schemaVersion: Literal[1]
    runId: str
    baseModelId: str
    baseModelRevision: str
    datasetRevision: str
    imageDigest: str
    trainingConfig: dict[str, Any]
    adapterPrefix: str
    evaluationPrefix: str | None
    servingPrefix: str | None
    files: list[ArtifactFile]


def safe_relative_path(value: object, label: str = "path") -> str:
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or any(ord(char) < 0x20 for char in value)
        or PurePosixPath(value).is_absolute()
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        raise ArtifactError(f"{label} must be a relative POSIX path without '.' or '..': {value!r}")
    return value


def _match(pattern: re.Pattern[str], value: object, label: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ArtifactError(f"{label} is invalid: {value!r}")
    return value


def file_digest(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as stream:
        while chunk := stream.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def describe_files(root: Path) -> list[ArtifactFile]:
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise ArtifactError(f"{root} is not a directory")
    files: list[ArtifactFile] = []
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ArtifactError(f"Symbolic links are not published: {path}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ArtifactError(f"Only regular files are published: {path}")
        size, digest = file_digest(path)
        files.append({"path": path.relative_to(root).as_posix(), "sizeBytes": size, "sha256": digest})
    return check_files(files)


def check_files(files: object) -> list[ArtifactFile]:
    if not isinstance(files, Sequence) or isinstance(files, str) or not files:
        raise ArtifactError("files must be a non-empty list")
    checked: dict[str, ArtifactFile] = {}
    for entry in files:
        if not isinstance(entry, Mapping) or set(entry) != {"path", "sizeBytes", "sha256"}:
            raise ArtifactError(f"File entries need exactly path, sizeBytes and sha256: {entry!r}")
        path = safe_relative_path(entry["path"])
        if path == MANIFEST_NAME:
            raise ArtifactError(f"{MANIFEST_NAME} is reserved for the manifest itself")
        if path in checked:
            raise ArtifactError(f"Duplicate file entry: {path}")
        size = entry["sizeBytes"]
        if type(size) is not int or size < 0:
            raise ArtifactError(f"sizeBytes must be a non-negative integer: {path}")
        checked[path] = {"path": path, "sizeBytes": size, "sha256": _match(SHA256_HEX, entry["sha256"], f"sha256 of {path}")}
    return [checked[path] for path in sorted(checked)]


def check_manifest(manifest: object) -> list[ArtifactFile]:
    if not isinstance(manifest, Mapping) or manifest.get("schemaVersion") != 1 or type(manifest.get("schemaVersion")) is not int:
        raise ArtifactError("Manifest must be an object with schemaVersion 1")
    return check_files(manifest.get("files"))


def check_training_run(run: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(run, Mapping):
        raise ArtifactError("Training run must be an object")
    missing = [field for field in TRAINING_FIELDS if field not in run]
    unknown = sorted(set(run) - set(TRAINING_FIELDS))
    if missing or unknown:
        raise ArtifactError(f"Training run fields missing {missing} or unknown {unknown}")
    config = run["trainingConfig"]
    if not isinstance(config, Mapping) or not config:
        raise ArtifactError("trainingConfig must be a non-empty object")
    try:
        config = json.loads(json.dumps(config))
    except (TypeError, ValueError) as error:
        raise ArtifactError(f"trainingConfig must be JSON serializable: {error}") from error
    return {
        "runId": _match(RUN_ID, run["runId"], "runId"),
        "baseModelId": _match(HF_REPO_ID, run["baseModelId"], "baseModelId"),
        "baseModelRevision": _match(COMMIT_SHA, run["baseModelRevision"], "baseModelRevision (40-hex commit)"),
        "datasetRevision": _match(CONTENT_REVISION, run["datasetRevision"], "datasetRevision"),
        "imageDigest": _match(IMAGE_DIGEST, run["imageDigest"], "imageDigest (registry/repo@sha256:...)"),
        "trainingConfig": config,
        "adapterPrefix": safe_relative_path(run["adapterPrefix"], "adapterPrefix"),
    }


def write_training_manifest(run: Mapping[str, Any], files: Sequence[Mapping[str, Any]]) -> ArtifactManifest:
    checked_run = check_training_run(run)
    checked_files = check_files(files)
    missing = sorted(set(ADAPTER_FILES) - {entry["path"] for entry in checked_files})
    if missing:
        raise ArtifactError(f"Adapter files missing: {missing}")
    return {
        "schemaVersion": 1,
        **checked_run,
        "evaluationPrefix": None,
        "servingPrefix": None,
        "files": checked_files,
    }


def check_export_id(export_id: object) -> str:
    """Export ids name immutable evaluation and serving revisions, so moving aliases such as ``latest`` are refused."""
    _match(RUN_ID, export_id, "export id")
    if export_id in RESERVED_REVISIONS:
        raise ArtifactError(f"export id must be an explicit revision, not {export_id!r}")
    return export_id


def check_training_manifest(manifest: object, prefix: str | None = None) -> ArtifactManifest:
    """Accept only a manifest written by the training stage, optionally published under ``prefix``."""
    if not isinstance(manifest, Mapping) or set(manifest) != set(MANIFEST_FIELDS):
        raise ArtifactError(f"A training manifest needs exactly the fields {list(MANIFEST_FIELDS)}")
    check_manifest(manifest)
    if manifest["evaluationPrefix"] is not None or manifest["servingPrefix"] is not None:
        raise ArtifactError("Not a training manifest: evaluationPrefix and servingPrefix must be null")
    checked = write_training_manifest({field: manifest[field] for field in TRAINING_FIELDS}, manifest["files"])
    if prefix is not None and checked["adapterPrefix"] != prefix:
        raise ArtifactError(f"Manifest adapterPrefix {checked['adapterPrefix']!r} does not match {prefix!r}")
    return checked


def _check_serving_names(files: list[ArtifactFile]) -> list[ArtifactFile]:
    paths = {entry["path"] for entry in files}
    missing = sorted(set(SERVING_FILES) - paths)
    if missing:
        raise ArtifactError(f"Serving files missing: {missing}")
    if not any(path.endswith(".safetensors") for path in paths):
        raise ArtifactError("A serving model needs safetensors weights")
    pickled = sorted(path for path in paths if path.endswith(PICKLE_SUFFIXES))
    if pickled:
        raise ArtifactError(f"Pickle-based files are not published for serving: {pickled}")
    return files


def _read_json(path: Path) -> Mapping[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise ArtifactError(f"Cannot read {path.name}: {error}") from error
    if not isinstance(data, Mapping):
        raise ArtifactError(f"{path.name} must contain a JSON object")
    return data


def check_serving_files(root: Path) -> list[ArtifactFile]:
    """Describe a merged model directory after checking that vLLM can serve it without pickle or missing shards."""
    root = Path(root)
    files = _check_serving_names(describe_files(root))
    paths = {entry["path"] for entry in files}
    if SHARD_INDEX in paths:
        weight_map = _read_json(root / SHARD_INDEX).get("weight_map")
        if not isinstance(weight_map, Mapping) or not weight_map:
            raise ArtifactError(f"{SHARD_INDEX} has no weight_map")
        missing = sorted({safe_relative_path(shard, "shard") for shard in weight_map.values()} - paths)
        if missing:
            raise ArtifactError(f"Shards listed in {SHARD_INDEX} are missing: {missing}")
    tokenizer_config = _read_json(root / "tokenizer_config.json")
    if CHAT_TEMPLATE_FILE not in paths and not tokenizer_config.get("chat_template"):
        raise ArtifactError(f"No chat template in tokenizer_config.json or {CHAT_TEMPLATE_FILE}")
    return files


def write_evaluation_manifest(
    training: Mapping[str, Any], export_id: str, files: Sequence[Mapping[str, Any]]
) -> ArtifactManifest:
    checked = check_training_manifest(training)
    checked_files = check_files(files)
    missing = sorted(set(EVALUATION_FILES) - {entry["path"] for entry in checked_files})
    if missing:
        raise ArtifactError(f"Evaluation files missing: {missing}")
    return {**checked, "evaluationPrefix": f"evaluation/{check_export_id(export_id)}", "files": checked_files}


def write_export_manifest(
    training: Mapping[str, Any], export_id: str, files: Sequence[Mapping[str, Any]]
) -> ArtifactManifest:
    checked = check_training_manifest(training)
    export_id = check_export_id(export_id)
    return {
        **checked,
        "evaluationPrefix": f"evaluation/{export_id}",
        "servingPrefix": f"serving/{export_id}",
        "files": _check_serving_names(check_files(files)),
    }


def validate_artifact(manifest: Mapping[str, Any], root: Path) -> list[ArtifactFile]:
    files = check_manifest(manifest)
    root = Path(root).resolve()
    for entry in files:
        target = root / entry["path"]
        if target.is_symlink() or not target.is_file() or not target.resolve().is_relative_to(root):
            raise ArtifactError(f"Missing or unsafe file: {entry['path']}")
        if file_digest(target) != (entry["sizeBytes"], entry["sha256"]):
            raise ArtifactError(f"Size or SHA-256 mismatch: {entry['path']}")
    return files


def publish_artifact(container: Any, prefix: str, root: Path, manifest: Mapping[str, Any]) -> str:
    prefix = safe_relative_path(prefix, "prefix")
    files = validate_artifact(manifest, root)
    manifest_blob = f"{prefix}/{MANIFEST_NAME}"
    if container.get_blob_client(manifest_blob).exists():
        raise ArtifactError(f"{manifest_blob} already exists; published artifacts are immutable")
    try:
        for entry in files:
            with open(Path(root) / entry["path"], "rb") as stream:
                # Content blobs may be retried after a partial failure: nothing trusts them before the manifest exists.
                container.upload_blob(
                    f"{prefix}/{entry['path']}",
                    stream,
                    overwrite=True,
                    validate_content=True,
                    metadata={"sha256": entry["sha256"]},
                )
        expected = {f"{prefix}/{entry['path']}": entry["sizeBytes"] for entry in files}
        listed = {blob.name: blob.size for blob in container.list_blobs(name_starts_with=f"{prefix}/")}
        if listed != expected:
            raise ArtifactError(f"Uploaded blobs under {prefix}/ do not match the manifest; not publishing")
        body = json.dumps(manifest, indent=2, sort_keys=True).encode()
        container.upload_blob(manifest_blob, body, overwrite=False, validate_content=True)
    except ArtifactError:
        raise
    except Exception as error:
        raise ArtifactError(f"Publishing {prefix} failed: {error}") from error
    return manifest_blob


def download_artifact(container: Any, prefix: str, destination: Path) -> ArtifactManifest:
    prefix = safe_relative_path(prefix, "prefix")
    destination = Path(destination)
    if destination.exists():
        raise ArtifactError(f"{destination} already exists; refusing to mix artifact versions")
    try:
        manifest = json.loads(container.download_blob(f"{prefix}/{MANIFEST_NAME}").readall())
    except Exception as error:
        raise ArtifactError(f"Cannot read {prefix}/{MANIFEST_NAME}: {error}") from error
    files = check_manifest(manifest)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}.", dir=destination.parent))
    try:
        for entry in files:
            target = staging / entry["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "xb") as stream:
                container.download_blob(f"{prefix}/{entry['path']}").readinto(stream)
        validate_artifact(manifest, staging)
        staging.rename(destination)
    except Exception as error:
        shutil.rmtree(staging, ignore_errors=True)
        if isinstance(error, ArtifactError):
            raise
        raise ArtifactError(f"Downloading {prefix} failed: {error}") from error
    return manifest
