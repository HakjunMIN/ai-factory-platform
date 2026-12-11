"""Runtime helpers shared by the RayJob entrypoints (training and export).

Imports of Ray and the Azure SDK stay inside the functions so unit tests and management hosts need neither.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any

from samples.common.artifacts import ArtifactError


def required_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise ArtifactError(f"{name} must be set")
    return value


def container_client(account: str, container: str) -> Any:
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import ContainerClient

    return ContainerClient(
        f"https://{account}.blob.core.windows.net", container, credential=DefaultAzureCredential()
    )


def wait_for_gpu_nodes(expected: int, timeout_seconds: float, log: Callable[[str], None]) -> list[str]:
    """Return the ids of live Ray nodes with GPUs once ``expected`` have joined; fail after ``timeout_seconds``."""
    import ray

    deadline = time.monotonic() + timeout_seconds
    while True:
        nodes = sorted(
            node["NodeID"] for node in ray.nodes() if node["Alive"] and node.get("Resources", {}).get("GPU", 0) > 0
        )
        if len(nodes) >= expected:
            return nodes
        if time.monotonic() > deadline:
            raise RuntimeError(f"Only {len(nodes)} of {expected} GPU nodes joined the Ray cluster")
        log(f"{len(nodes)}/{expected} GPU nodes ready, waiting")
        time.sleep(15)
