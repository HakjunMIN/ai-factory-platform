"""Derives bootstrap inputs from deployment outputs so scripts/bootstrap.sh never parses JSON in shell."""

import argparse
import json
import os
import re
import sys
import uuid
from pathlib import Path

from scripts.lib.context import ConfigurationError, DeploymentContext, load_context

ROOT = Path(__file__).resolve().parents[1]
GROUP_VARIABLE = "MODEL_DEVELOPER_GROUP_OBJECT_ID"
# Key Vault object names: https://learn.microsoft.com/azure/key-vault/general/about-keys-secrets-certificates
CERTIFICATE_NAME = re.compile(r"[0-9a-zA-Z-]{1,127}")
# Kueue capacity of one Standard_NC24ads_A100_v4 training node: the GPU worker request in samples/training/rayjob.yaml.tmpl.
TRAINING_NODE_CPU = 20
TRAINING_NODE_MEMORY_GI = 180


def developer_group() -> str:
    value = os.environ.get(GROUP_VARIABLE, "")
    try:
        return str(uuid.UUID(value))
    except ValueError as error:
        raise ConfigurationError(f"{GROUP_VARIABLE} must be an Entra group object ID (GUID)") from error


def quota_values(context: DeploymentContext) -> dict[str, str]:
    """GPU queue and namespace quotas sized to the deployed node pool ceilings, one GPU per node."""
    nodes = context.trainMaxCount
    return {
        "trainingGpuQuota": str(nodes),
        "trainingGpuCpuQuota": str(nodes * TRAINING_NODE_CPU),
        "trainingGpuMemoryQuota": f"{nodes * TRAINING_NODE_MEMORY_GI}Gi",
        "servingGpuQuota": str(context.serveMaxCount),
    }


def render_values(outputs: Path) -> dict[str, str]:
    context = load_context(outputs)
    return {
        "trainingIdentityClientId": context.trainingIdentityClientId,
        "servingIdentityClientId": context.servingIdentityClientId,
        "tlsIdentityClientId": context.tlsIdentityClientId,
        "modelDeveloperGroupObjectId": developer_group(),
        **quota_values(context),
    }


def gateway_values(outputs: Path, certificate_name: str) -> dict[str, str]:
    """Inputs for the private serving Gateway; the certificate must already be in the platform Key Vault."""
    if not CERTIFICATE_NAME.fullmatch(certificate_name):
        raise ConfigurationError("certificate name must be a Key Vault object name: 1-127 letters, digits or hyphens")
    context = load_context(outputs)
    return {
        "privateServingHostname": context.privateServingHostname,
        "privateServingIp": context.privateServingIp,
        "certificateUri": f"https://{context.keyVaultName}.vault.azure.net/certificates/{certificate_name}",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Print bootstrap inputs derived from deployment outputs")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("values", help="JSON values for scripts.render").add_argument("outputs", type=Path)
    commands.add_parser("cluster", help="resource group and AKS name, one per line").add_argument("outputs", type=Path)
    commands.add_parser("version", help="pinned version from config/versions.json").add_argument("key")
    gateway = commands.add_parser("gateway", help="JSON values for the private serving Gateway and HTTPRoute")
    gateway.add_argument("outputs", type=Path)
    gateway.add_argument("--certificate-name", required=True)
    args = parser.parse_args()
    try:
        if args.command == "values":
            print(json.dumps(render_values(args.outputs)))
        elif args.command == "gateway":
            print(json.dumps(gateway_values(args.outputs, args.certificate_name)))
        elif args.command == "cluster":
            context = load_context(args.outputs)
            print(context.resourceGroup)
            print(context.aksName)
        else:
            versions = json.loads((ROOT / "config/versions.json").read_text())
            if not isinstance(versions.get(args.key), str):
                raise ConfigurationError(f"config/versions.json has no string value for {args.key}")
            print(versions[args.key])
    except (OSError, ConfigurationError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
