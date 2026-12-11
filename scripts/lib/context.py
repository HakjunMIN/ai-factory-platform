import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict


class ConfigurationError(ValueError):
    pass


class Capabilities(TypedDict):
    chat: bool
    streaming: bool
    tools: bool


class ModelEntry(TypedDict):
    alias: str
    backend: Literal["foundry", "aks"]
    backendModel: str
    requiredRole: str
    capabilities: Capabilities
    published: bool
    artifactRevision: str | None


class AuthSettings(TypedDict):
    tenantId: str
    audience: str
    allowedOrigins: list[str]


class BackendReadiness(TypedDict):
    ready: bool
    backendModel: str
    artifactRevision: str | None


@dataclass(frozen=True)
class DeploymentContext:
    resourceGroup: str
    location: str
    aksName: str
    acrLoginServer: str
    storageAccountName: str
    trainingIdentityClientId: str
    servingIdentityClientId: str
    tlsIdentityClientId: str
    keyVaultName: str
    apimName: str
    apimGatewayUrl: str
    apimPortalUrl: str
    foundryEndpoint: str
    privateServingHostname: str
    privateServingIp: str
    gpuEnabled: bool
    foundryDeploymentName: str | None
    gpuPriority: Literal["Regular", "Spot"]
    trainMaxCount: int
    serveMaxCount: int
    operatorIpRanges: tuple[str, ...]


def _string(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{key} must be a non-empty string")
    return value


def _boolean(data: dict, key: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise ConfigurationError(f"{key} must be a boolean")
    return value


def _positive(data: dict, key: str) -> int:
    value = data.get(key)
    if type(value) is not int or value < 1:
        raise ConfigurationError(f"{key} must be a positive integer")
    return value


def _priority(data: dict) -> Literal["Regular", "Spot"]:
    value = data.get("gpuPriority")
    if value == "Regular":
        return "Regular"
    if value == "Spot":
        return "Spot"
    raise ConfigurationError("gpuPriority must be Regular or Spot")


def _ranges(data: dict) -> tuple[str, ...]:
    value = data.get("operatorIpRanges")
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ConfigurationError("operatorIpRanges must be an array of non-empty strings")
    return tuple(value)


def load_context(path: Path) -> DeploymentContext:
    envelope = json.loads(path.read_text())
    if not isinstance(envelope, dict):
        raise ConfigurationError("Expected the ARM properties.outputs object")
    values = {}
    for key, output in envelope.items():
        if not isinstance(output, dict) or "type" not in output or "value" not in output:
            raise ConfigurationError(f"Invalid ARM output envelope: {key}")
        values[key] = output["value"]
    if "foundryDeploymentName" not in values:
        raise ConfigurationError("Missing foundryDeploymentName output")
    deployment = values["foundryDeploymentName"]
    if deployment is not None:
        deployment = _string(values, "foundryDeploymentName")
    return DeploymentContext(
        resourceGroup=_string(values, "resourceGroup"),
        location=_string(values, "location"),
        aksName=_string(values, "aksName"),
        acrLoginServer=_string(values, "acrLoginServer"),
        storageAccountName=_string(values, "storageAccountName"),
        trainingIdentityClientId=_string(values, "trainingIdentityClientId"),
        servingIdentityClientId=_string(values, "servingIdentityClientId"),
        tlsIdentityClientId=_string(values, "tlsIdentityClientId"),
        keyVaultName=_string(values, "keyVaultName"),
        apimName=_string(values, "apimName"),
        apimGatewayUrl=_string(values, "apimGatewayUrl"),
        apimPortalUrl=_string(values, "apimPortalUrl"),
        foundryEndpoint=_string(values, "foundryEndpoint"),
        privateServingHostname=_string(values, "privateServingHostname"),
        privateServingIp=_string(values, "privateServingIp"),
        gpuEnabled=_boolean(values, "gpuEnabled"),
        foundryDeploymentName=deployment,
        gpuPriority=_priority(values),
        trainMaxCount=_positive(values, "trainMaxCount"),
        serveMaxCount=_positive(values, "serveMaxCount"),
        operatorIpRanges=_ranges(values),
    )


def require_backend(context: DeploymentContext, backend: str) -> None:
    if backend not in ("aks", "foundry"):
        raise ConfigurationError("Unknown backend")
    if backend == "aks" and not context.gpuEnabled:
        raise ConfigurationError("AKS GPU execution is disabled")
    if backend == "foundry" and context.foundryDeploymentName is None:
        raise ConfigurationError("Foundry model deployment is disabled")


def load_models(path: Path) -> list[ModelEntry]:
    catalog = json.loads(path.read_text())
    if not isinstance(catalog, dict) or type(catalog.get("schemaVersion")) is not int or catalog["schemaVersion"] != 1:
        raise ConfigurationError("Expected model catalog schemaVersion 1")
    entries = catalog.get("models")
    if not isinstance(entries, list):
        raise ConfigurationError("models must be an array")
    result: list[ModelEntry] = []
    aliases: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ConfigurationError("Each model must be an object")
        alias = _string(entry, "alias")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", alias) or alias in aliases:
            raise ConfigurationError("Model aliases must be unique, valid identifiers")
        backend = entry.get("backend")
        if backend not in ("foundry", "aks"):
            raise ConfigurationError("backend must be foundry or aks")
        published = _boolean(entry, "published")
        if "artifactRevision" not in entry:
            raise ConfigurationError("artifactRevision must be explicit")
        revision = entry["artifactRevision"]
        if revision is not None:
            revision = _string(entry, "artifactRevision")
        if published and backend == "aks" and revision is None:
            raise ConfigurationError("A published AKS model requires artifactRevision")
        if backend == "foundry" and revision is not None:
            raise ConfigurationError("Foundry models do not use artifactRevision")
        caps = entry.get("capabilities")
        if not isinstance(caps, dict):
            raise ConfigurationError("capabilities must be an object")
        capabilities: Capabilities = {
            "chat": _boolean(caps, "chat"),
            "streaming": _boolean(caps, "streaming"),
            "tools": _boolean(caps, "tools"),
        }
        if not capabilities["chat"]:
            raise ConfigurationError("Only chat models are supported by this API")
        result.append(ModelEntry(
            alias=alias,
            backend="aks" if backend == "aks" else "foundry",
            backendModel=_string(entry, "backendModel"),
            requiredRole=_string(entry, "requiredRole"),
            capabilities=capabilities,
            published=published,
            artifactRevision=revision,
        ))
        aliases.add(alias)
    return result
