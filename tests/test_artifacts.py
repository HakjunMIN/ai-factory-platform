import json
from types import SimpleNamespace

import pytest

from samples.common.artifacts import (
    ArtifactError,
    describe_files,
    download_artifact,
    publish_artifact,
    validate_artifact,
)

PREFIX = "training/run-1"


class FakeContainer:
    """In-memory stand-in for the ContainerClient methods the artifact helpers call."""

    def __init__(self, fail_on=None, hidden=None):
        self.blobs = {}
        self.uploads = []
        self.fail_on = fail_on
        self.hidden = hidden

    def upload_blob(self, name, data, overwrite=False, **kwargs):
        if self.fail_on and name.endswith(self.fail_on):
            raise OSError("simulated network failure")
        if name in self.blobs and not overwrite:
            raise FileExistsError(name)
        self.blobs[name] = data if isinstance(data, bytes) else data.read()
        self.uploads.append(name)

    def list_blobs(self, name_starts_with=None):
        return [
            SimpleNamespace(name=name, size=len(content))
            for name, content in sorted(self.blobs.items())
            if name.startswith(name_starts_with or "") and not (self.hidden and name.endswith(self.hidden))
        ]

    def get_blob_client(self, blob):
        return SimpleNamespace(exists=lambda: blob in self.blobs)

    def download_blob(self, blob):
        if blob not in self.blobs:
            raise FileNotFoundError(blob)
        content = self.blobs[blob]
        return SimpleNamespace(readall=lambda: content, readinto=lambda stream: stream.write(content))


@pytest.fixture
def artifact(tmp_path):
    root = tmp_path / "adapter"
    (root / "nested").mkdir(parents=True)
    (root / "adapter_config.json").write_text('{"r": 8}')
    (root / "nested/weights.bin").write_bytes(b"\x00\x01" * 64)
    return root, {"schemaVersion": 1, "files": describe_files(root)}


def test_describe_files_lists_relative_paths_with_checksums(artifact):
    _, manifest = artifact
    assert [entry["path"] for entry in manifest["files"]] == ["adapter_config.json", "nested/weights.bin"]
    assert manifest["files"][1]["sizeBytes"] == 128
    assert all(len(entry["sha256"]) == 64 for entry in manifest["files"])


def test_describe_files_rejects_symlinks(artifact, tmp_path):
    root, _ = artifact
    (tmp_path / "secret").write_text("token")
    (root / "link").symlink_to(tmp_path / "secret")
    with pytest.raises(ArtifactError):
        describe_files(root)


def test_manifest_is_published_after_all_files(artifact):
    root, manifest = artifact
    container = FakeContainer()
    name = publish_artifact(container, PREFIX, root, manifest)
    assert name == f"{PREFIX}/manifest.json"
    assert container.uploads[-1] == name
    assert sorted(container.uploads[:-1]) == [f"{PREFIX}/adapter_config.json", f"{PREFIX}/nested/weights.bin"]
    assert json.loads(container.blobs[name]) == manifest


@pytest.mark.parametrize(
    "container",
    [
        pytest.param(FakeContainer(fail_on="weights.bin"), id="upload-fails"),
        pytest.param(FakeContainer(hidden="weights.bin"), id="uploaded-blob-missing-from-listing"),
    ],
)
def test_incomplete_upload_never_publishes_manifest(artifact, container):
    root, manifest = artifact
    with pytest.raises(ArtifactError):
        publish_artifact(container, PREFIX, root, manifest)
    assert f"{PREFIX}/manifest.json" not in container.blobs


def test_existing_manifest_is_never_overwritten(artifact):
    root, manifest = artifact
    container = FakeContainer()
    container.blobs[f"{PREFIX}/manifest.json"] = b"{}"
    with pytest.raises(ArtifactError):
        publish_artifact(container, PREFIX, root, manifest)
    assert container.uploads == []


def test_local_change_after_describe_blocks_publish(artifact):
    root, manifest = artifact
    (root / "adapter_config.json").write_text('{"r": 16}')
    container = FakeContainer()
    with pytest.raises(ArtifactError):
        publish_artifact(container, PREFIX, root, manifest)
    assert container.uploads == []


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda root, manifest: (root / "nested/weights.bin").unlink(), id="missing-file"),
        pytest.param(lambda root, manifest: (root / "adapter_config.json").write_text("{}"), id="size-and-sha"),
        pytest.param(lambda root, manifest: manifest["files"][0].update({"sha256": "0" * 64}), id="sha-mismatch"),
        pytest.param(lambda root, manifest: manifest["files"][0].update({"path": "../escape"}), id="escaping-path"),
        pytest.param(lambda root, manifest: manifest["files"][0].update({"path": "/abs"}), id="absolute-path"),
        pytest.param(lambda root, manifest: manifest.update({"files": []}), id="empty"),
    ],
)
def test_incomplete_or_escaping_artifact_is_rejected(artifact, tamper):
    root, manifest = artifact
    tamper(root, manifest)
    with pytest.raises(ArtifactError):
        validate_artifact(manifest, root)


def test_download_round_trip_verifies_every_file(artifact, tmp_path):
    root, manifest = artifact
    container = FakeContainer()
    publish_artifact(container, PREFIX, root, manifest)
    destination = tmp_path / "download/run-1"
    assert download_artifact(container, PREFIX, destination) == manifest
    assert (destination / "nested/weights.bin").read_bytes() == (root / "nested/weights.bin").read_bytes()


def test_checksum_mismatch_fails_without_leaving_partial_files(artifact, tmp_path):
    root, manifest = artifact
    container = FakeContainer()
    publish_artifact(container, PREFIX, root, manifest)
    container.blobs[f"{PREFIX}/nested/weights.bin"] = b"\xff" * 128
    destination = tmp_path / "download/run-1"
    with pytest.raises(ArtifactError):
        download_artifact(container, PREFIX, destination)
    assert not destination.exists()
    assert list((tmp_path / "download").iterdir()) == []


def test_download_rejects_escaping_manifest_and_existing_destination(artifact, tmp_path):
    root, manifest = artifact
    container = FakeContainer()
    publish_artifact(container, PREFIX, root, manifest)
    container.blobs[f"{PREFIX}/manifest.json"] = json.dumps(
        {"schemaVersion": 1, "files": [{"path": "../outside", "sizeBytes": 1, "sha256": "0" * 64}]}
    ).encode()
    with pytest.raises(ArtifactError):
        download_artifact(container, PREFIX, tmp_path / "download/run-1")
    assert not (tmp_path / "download/outside").exists()

    existing = tmp_path / "existing"
    existing.mkdir()
    with pytest.raises(ArtifactError):
        download_artifact(container, PREFIX, existing)
