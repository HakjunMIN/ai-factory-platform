"""Checks the deployment prerequisites without changing anything in Azure.

  scripts/preflight.sh --resource-group <rg> [--params <file.bicepparam>] [--certificate <serving.pem>]
  scripts/preflight.sh --context <outputs.json> [--certificate <serving.pem>]
      after deployment, from the management host

Before deployment it reads tool versions, the resolved Bicep parameters, provider registration, the deployer's role
assignments, the Entra groups, APIM Standard v2 and VM size availability, regional vCPU quota (Spot GPU pools against
the regional Spot quota), the operator IP ranges, Foundry model and quota, existing Private DNS zones and the serving
TLS certificate. With --context it also checks that this host resolves the private endpoints to private addresses
and reaches them on TCP 443, and reads whether Storage and Key Vault admit public traffic. When operatorIpRanges is
set, the AKS API and ACR are reached over their IP-restricted public endpoints and Storage and Key Vault through an
Enforced network security perimeter instead.

Every row is PASS, FAIL, UNVERIFIED (the information could not be read, never counted as passed) or N/A.
Exit codes: 0 nothing failed or unverified, 1 a check failed, 2 usage error, 3 a check is unverified.
"""

import argparse
import datetime as dt
import hashlib
import ipaddress
import json
import math
import re
import shutil
import socket
import subprocess
import sys
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from cryptography import x509
from cryptography.utils import CryptographyDeprecationWarning
from cryptography.hazmat.primitives import serialization
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError

from scripts.lib.context import ConfigurationError, DeploymentContext, load_context

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PARAMS = ROOT / "infra/parameters/example.bicepparam"
TOOLS = ("az", "kubectl", "kubelogin", "docker")
# k8s-extension 1.9.3 is the minimum for the managed Kueue extension; bootstrap.sh reads the extensions with it.
MINIMUM = {"az": (2, 86, 0), "bicep": (0, 49, 2), "k8s-extension": (1, 9, 3)}
PROVIDERS = (
    "Microsoft.ApiManagement", "Microsoft.CognitiveServices", "Microsoft.ContainerRegistry",
    "Microsoft.ContainerService", "Microsoft.Insights", "Microsoft.KeyVault", "Microsoft.KubernetesConfiguration",
    "Microsoft.ManagedIdentity", "Microsoft.Network", "Microsoft.OperationalInsights", "Microsoft.Storage",
)
PRIVATELINK_ZONES = (
    "privatelink.blob.core.windows.net", "privatelink.azurecr.io", "privatelink.vaultcore.azure.net",
    "privatelink.openai.azure.com", "privatelink.cognitiveservices.azure.com", "privatelink.services.ai.azure.com",
)
APIM_SKU = "StandardV2"
APIM_SKU_API = "2024-05-01"
APIM_REGIONS = "https://learn.microsoft.com/azure/api-management/api-management-region-availability"
PERIMETER_API = "2024-07-01"
# aks.bicep: the system pool scales to 3 nodes; system and CPU pools surge 33% during upgrades, GPU pools 0.
SYSTEM_MAX_COUNT = 3
SURGE_PERCENT = 33
# Spot VMs use the regional Spot vCPU quota instead of the VM family and total regional quotas.
SPOT_QUOTA = "lowPriorityCores"
EXPIRY_MARGIN = dt.timedelta(days=30)
LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", re.IGNORECASE)
VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
FINGERPRINTS = {40: hashlib.sha1, 64: hashlib.sha256, 128: hashlib.sha512}
OWNER_ROLES = {"Owner"}
WRITE_ROLES = {"Contributor"}
ACCESS_ROLES = {"Role Based Access Control Administrator", "User Access Administrator"}

Runner = Callable[..., subprocess.CompletedProcess]


def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, check=False, **kwargs)


def resolve_host(host: str) -> list[str]:
    return sorted({info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})


def connect_tcp(address: str, port: int) -> None:
    socket.create_connection((address, port), timeout=5).close()


def error_text(result: subprocess.CompletedProcess) -> str:
    for line in (result.stderr or result.stdout or "").splitlines():
        if line.strip():
            return line.strip()[:240]
    return f"exit {result.returncode}"


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def add(self, check: str, status: str, detail: str) -> None:
        self.rows.append((check, status, detail))

    def exit_code(self) -> int:
        found = {status for _, status, _ in self.rows}
        return 1 if "FAIL" in found else 3 if "UNVERIFIED" in found else 0


class Azure:
    """Runs read-only az commands and returns (ok, parsed output or error text)."""

    def __init__(self, runner: Runner) -> None:
        self.runner = runner

    def text(self, *args: str) -> tuple[bool, str]:
        result = self.runner(["az", *args])
        return (True, result.stdout.strip()) if result.returncode == 0 else (False, error_text(result))

    def json(self, *args: str) -> tuple[bool, Any]:
        ok, value = self.text(*args, "-o", "json")
        if not ok:
            return False, value
        try:
            return True, json.loads(value)
        except json.JSONDecodeError:
            return False, f"unreadable az output: {value[:120]}"


def version_of(text: str) -> tuple[int, ...] | None:
    match = VERSION.search(text)
    return tuple(int(part) for part in match.groups()) if match else None


def check_version(report: Report, check: str, found: str | None, minimum: tuple[int, ...]) -> bool:
    wanted = ".".join(map(str, minimum))
    parsed = version_of(found or "")
    if parsed is None:
        report.add(check, "UNVERIFIED", f"could not read the version (need {wanted} or later)")
        return False
    if parsed < minimum:
        report.add(check, "FAIL", f"{'.'.join(map(str, parsed))} found, need {wanted} or later")
        return False
    report.add(check, "PASS", ".".join(map(str, parsed)))
    return True


def check_tools(report: Report, runner: Runner, which) -> None:
    azure = Azure(runner)
    for tool in TOOLS:
        path = which(tool)
        if not path:
            report.add(f"tools.{tool}", "FAIL", "not installed")
            continue
        if tool == "az":
            ok, data = azure.json("version")
            check_version(report, "tools.az", data.get("azure-cli") if ok else None, MINIMUM["az"])
            ok, text = azure.text("bicep", "version")
            check_version(report, "tools.bicep", text if ok else None, MINIMUM["bicep"])
            ok, text = azure.text("extension", "show", "--name", "k8s-extension", "--query", "version", "-o", "tsv")
            if ok:
                check_version(report, "tools.k8s-extension", text, MINIMUM["k8s-extension"])
            else:
                report.add("tools.k8s-extension", "FAIL", f"{text}; run az extension add --name k8s-extension")
        else:
            report.add(f"tools.{tool}", "PASS", path)


def load_parameters(azure: Azure, path: Path) -> tuple[dict | None, str]:
    ok, text = azure.text("bicep", "build-params", "--file", str(path), "--stdout")
    if not ok:
        return None, text
    try:
        data = json.loads(text)
        template = json.loads(data["templateJson"])["parameters"]
        # Defaults written as ARM expressions ("[tenant().tenantId]") are resolved only at deployment.
        values = {key: spec["defaultValue"] for key, spec in template.items() if "defaultValue" in spec
                  and not (isinstance(spec["defaultValue"], str) and spec["defaultValue"].startswith("["))}
        for key, spec in json.loads(data["parametersJson"])["parameters"].items():
            if "value" in spec:
                values[key] = spec["value"]
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        return None, f"unreadable build-params output: {error}"
    return values, f"{path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}, location {values.get('location')}"


def check_providers(report: Report, azure: Azure) -> None:
    ok, data = azure.json("provider", "list", "--query", "[].{namespace:namespace, state:registrationState}")
    if not ok:
        report.add("providers", "UNVERIFIED", data)
        return
    states = {entry["namespace"].lower(): entry["state"] for entry in data}
    missing = [f"{name} ({states.get(name.lower(), 'absent')})" for name in PROVIDERS
               if states.get(name.lower()) != "Registered"]
    if missing:
        report.add("providers", "FAIL", "not registered: " + ", ".join(missing))
    else:
        report.add("providers", "PASS", f"{len(PROVIDERS)} providers registered")


def check_roles(report: Report, azure: Azure, subscription: str, assignee: str, group: str) -> None:
    ok, exists = azure.text("group", "exists", "--name", group)
    if not ok:
        report.add("role.deployer", "UNVERIFIED", exists)
        return
    scope = f"/subscriptions/{subscription}"
    if exists.lower() == "true":
        scope += f"/resourceGroups/{group}"
    ok, roles = azure.json("role", "assignment", "list", "--assignee", assignee, "--scope", scope,
                           "--include-inherited", "--include-groups", "--query", "[].roleDefinitionName")
    if not ok:
        report.add("role.deployer", "UNVERIFIED", roles)
        return
    found = set(roles)
    if found & OWNER_ROLES or (found & WRITE_ROLES and found & ACCESS_ROLES):
        held = sorted(found & (OWNER_ROLES | WRITE_ROLES | ACCESS_ROLES))
        report.add("role.deployer", "PASS", f"{assignee}: {', '.join(held)} at {scope}")
        return
    report.add("role.deployer", "FAIL",
               f"{assignee} has {', '.join(sorted(found)) or 'no roles'} at {scope}; needs Owner, or Contributor with "
               "Role Based Access Control Administrator or User Access Administrator. Custom roles and eligible "
               "PIM roles are not evaluated")


def check_groups(report: Report, azure: Azure, params: dict) -> None:
    groups = (("group.aks-admin", "aksAdminGroupObjectId"), ("group.model-developer", "modelDeveloperGroupObjectId"))
    for check, key in groups:
        group = params.get(key) or ""
        if not group:
            report.add(check, "FAIL", f"{key} is empty")
            continue
        ok, text = azure.text("ad", "group", "show", "--group", group, "--query", "id", "-o", "tsv")
        if ok:
            report.add(check, "PASS", group)
        elif "does not exist" in text or "ResourceNotFound" in text:
            report.add(check, "FAIL", f"{group}: {text}")
        else:
            report.add(check, "UNVERIFIED", f"{group}: {text}")


def region(name: str) -> str:
    return name.replace(" ", "").lower()


def restriction_codes(restrictions: list[dict]) -> str:
    return ", ".join(sorted({entry.get("reasonCode", entry.get("type", "?")) for entry in restrictions}))


def check_apim(report: Report, azure: Azure, subscription: str, location: str) -> None:
    url = (f"https://management.azure.com/subscriptions/{subscription}/providers/Microsoft.ApiManagement/skus"
           f"?api-version={APIM_SKU_API}")
    ok, data = azure.json("rest", "--method", "get", "--url", url)
    if not ok:
        report.add("apim.sku", "UNVERIFIED", data)
        return
    entries = [entry for entry in data.get("value", []) if entry.get("name") == APIM_SKU
               and entry.get("resourceType", "service") == "service"
               and region(location) in {region(name) for name in entry.get("locations", [])}]
    if not entries:
        report.add("apim.sku", "UNVERIFIED",
                   f"{APIM_SKU} is not listed for {location} by the SKU API; check {APIM_REGIONS}")
    elif entries[0].get("restrictions"):
        codes = restriction_codes(entries[0]["restrictions"])
        report.add("apim.sku", "FAIL", f"{APIM_SKU} restricted in {location}: {codes}")
    else:
        report.add("apim.sku", "PASS", f"{APIM_SKU} offered in {location}")


def node_pools(params: dict) -> list[tuple[str, str, int, int, list[str], bool]]:
    """(pool, VM size, maximum nodes, upgrade surge nodes, zones, Spot) for every pool the template creates."""
    def surge(count: int) -> int:
        return math.ceil(count * SURGE_PERCENT / 100)

    zones = [str(zone) for zone in params.get("availabilityZones", [])]
    gpu_zones = [str(zone) for zone in params.get("gpuAvailabilityZones", [])]
    cpu_max = int(params["cpuMaxCount"])
    spot = params.get("gpuPriority") == "Spot"
    pools = [("systempool", params["systemVmSize"], SYSTEM_MAX_COUNT, surge(SYSTEM_MAX_COUNT), zones, False),
             ("cpupool", params["cpuVmSize"], cpu_max, surge(cpu_max), zones, False)]
    if params.get("enableGpu"):
        pools += [("trainpool", params["trainVmSize"], int(params["trainMaxCount"]), 0, gpu_zones, spot),
                  ("servepool", params["serveVmSize"], int(params["serveMaxCount"]), 0, gpu_zones, spot)]
    return pools


def check_vm_sizes(report: Report, azure: Azure, params: dict, location: str) -> None:
    pools = node_pools(params)
    ok, skus = azure.json("vm", "list-skus", "--location", location, "--resource-type", "virtualMachines", "--all")
    if not ok:
        for pool, size, *_ in pools:
            report.add(f"sku.{pool}", "UNVERIFIED", f"{size}: {skus}")
        report.add("quota", "UNVERIFIED", f"VM sizes unreadable: {skus}")
        return
    by_name = {sku["name"].lower(): sku for sku in skus}
    needed: dict[str, int] = {}
    spot_vcpus = 0
    for pool, size, count, extra, zones, spot in pools:
        sku = by_name.get(size.lower())
        if sku is None:
            report.add(f"sku.{pool}", "FAIL", f"{size} is not offered in {location}")
            continue
        restrictions = sku.get("restrictions") or []
        offered = {str(zone) for info in sku.get("locationInfo", []) for zone in info.get("zones", [])}
        blocked = {str(zone) for entry in restrictions if entry.get("type") == "Zone"
                   for zone in (entry.get("restrictionInfo") or {}).get("zones", [])}
        location_blocks = [entry for entry in restrictions if entry.get("type") == "Location"]
        if location_blocks:
            report.add(f"sku.{pool}", "FAIL", f"{size} restricted in {location}: {restriction_codes(location_blocks)}")
        elif zones and (set(zones) - offered or set(zones) & blocked):
            unusable = sorted((set(zones) - offered) | (set(zones) & blocked))
            report.add(f"sku.{pool}", "FAIL", f"{size} unavailable in zones {', '.join(unusable)}")
        else:
            report.add(f"sku.{pool}", "PASS", f"{size}" + (f", zones {', '.join(zones)}" if zones else ", regional"))
        vcpus = next((int(cap["value"]) for cap in sku.get("capabilities", []) if cap.get("name") == "vCPUs"), None)
        if vcpus is None:
            report.add(f"quota.{pool}", "UNVERIFIED", f"{size}: vCPU count not listed")
            continue
        if spot:
            spot_vcpus += vcpus * (count + extra)
            continue
        family = sku.get("family") or size
        needed[family] = needed.get(family, 0) + vcpus * (count + extra)
    check_quota(report, azure, location, needed, spot_vcpus)


def check_quota(report: Report, azure: Azure, location: str, needed: dict[str, int], spot_vcpus: int = 0) -> None:
    if not needed and not spot_vcpus:
        return
    needed = {**needed, "cores": sum(needed.values())} if needed else {}
    if spot_vcpus:
        needed[SPOT_QUOTA] = spot_vcpus
    ok, usage = azure.json("vm", "list-usage", "--location", location)
    if not ok:
        for family in needed:
            report.add(f"quota.{family}", "UNVERIFIED", usage)
        return
    entries = {entry["name"]["value"].lower(): entry for entry in usage}
    for family, vcpus in needed.items():
        entry = entries.get(family.lower())
        if entry is None:
            report.add(f"quota.{family}", "UNVERIFIED", f"no usage entry for {family} in {location}")
            continue
        limit, used = int(entry["limit"]), int(entry["currentValue"])
        detail = (f"needs {vcpus} vCPU (maximum nodes plus upgrade surge), "
                  f"{limit - used} available (limit {limit}, used {used})")
        if family == SPOT_QUOTA:
            detail += "; quota does not guarantee Spot capacity and Spot nodes can be evicted at any time"
        if vcpus <= limit - used:
            report.add(f"quota.{family}", "PASS", detail)
        else:
            report.add(f"quota.{family}", "FAIL", detail + "; nodes of an existing deployment count as used")


def check_foundry(report: Report, azure: Azure, params: dict, location: str) -> None:
    if not params.get("deployFoundryModel"):
        report.add("foundry.model", "N/A", "deployFoundryModel is false")
        report.add("foundry.quota", "N/A", "deployFoundryModel is false")
        return
    model_format, name = params.get("foundryModelFormat", "OpenAI"), params.get("foundryModelName", "")
    version, sku = params.get("foundryModelVersion", ""), params.get("foundryDeploymentSkuName", "")
    capacity = int(params.get("foundryDeploymentCapacity") or 0)
    label = f"{model_format} {name} {version} ({sku})"
    ok, models = azure.json("cognitiveservices", "model", "list", "--location", location)
    if not ok:
        report.add("foundry.model", "UNVERIFIED", models)
    else:
        found = [entry["model"] for entry in models if entry.get("model", {}).get("name") == name
                 and entry["model"].get("version") == version and entry["model"].get("format") == model_format]
        if not found:
            report.add("foundry.model", "FAIL", f"{label} is not offered in {location}")
        elif sku not in {entry.get("name") for model in found for entry in model.get("skus", [])}:
            report.add("foundry.model", "FAIL", f"{label}: deployment type {sku} is not offered in {location}")
        else:
            report.add("foundry.model", "PASS", f"{label} offered in {location}")
    ok, usage = azure.json("cognitiveservices", "usage", "list", "--location", location)
    if not ok:
        report.add("foundry.quota", "UNVERIFIED", usage)
        return
    key = f"{model_format}.{sku}.{name}".lower()
    entries = {item.get("name", {}).get("value", "").lower(): item for item in usage}
    # Some quota names drop hyphens from the model name, for example OpenAI.Standard.gpt4.1-mini.
    entry = entries.get(key) or next((item for value, item in entries.items()
                                      if value.replace("-", "") == key.replace("-", "")), None)
    if entry is None:
        report.add("foundry.quota", "UNVERIFIED", f"no usage entry {model_format}.{sku}.{name} in {location}")
        return
    available = int(entry["limit"]) - int(entry["currentValue"])
    detail = f"capacity {capacity} requested, {available} available"
    report.add("foundry.quota", "PASS" if capacity <= available else "FAIL", detail)


def serving_zone(hostname: str) -> str:
    return hostname.split(".", 1)[1] if "." in hostname else ""


def check_hostname(report: Report, hostname: str) -> None:
    labels = hostname.split(".")
    if len(labels) < 3 or not all(LABEL.match(label) for label in labels):
        report.add("dns.hostname", "FAIL",
                   f"{hostname!r}: needs a record label and a private zone of two or more labels")
    else:
        report.add("dns.hostname", "PASS", f"record {labels[0]} in private zone {serving_zone(hostname)}")


def check_zones(report: Report, azure: Azure, hostname: str, group: str) -> None:
    ok, zones = azure.json("network", "private-dns", "zone", "list",
                           "--query", "[].{name:name, resourceGroup:resourceGroup}")
    if not ok:
        report.add("dns.zones", "UNVERIFIED", zones)
        return
    names = {*PRIVATELINK_ZONES, serving_zone(hostname)}
    existing = sorted(f"{zone['name']} ({zone['resourceGroup']})" for zone in zones
                      if zone["name"].lower() in names and zone["resourceGroup"].lower() != group.lower())
    if existing:
        report.add("dns.zones", "UNVERIFIED", "zones of the same name exist: " + ", ".join(existing)
                   + "; decide whether the management network uses them before linking new ones")
    else:
        report.add("dns.zones", "PASS", "no platform zone exists outside the target resource group")


def fingerprint(cert: x509.Certificate, digest) -> str:
    return digest(cert.public_bytes(serialization.Encoding.DER)).hexdigest().upper()


def name_matches(pattern: str, hostname: str) -> bool:
    pattern, hostname = pattern.lower(), hostname.lower()
    if pattern.startswith("*."):
        return "." in hostname and hostname.split(".", 1)[1] == pattern[2:]
    return pattern == hostname


def public_store() -> list[x509.Certificate] | None:
    try:
        import certifi
        with warnings.catch_warnings():
            # The certifi bundle carries a few legacy roots with non-positive serial numbers.
            warnings.simplefilter("ignore", CryptographyDeprecationWarning)
            return x509.load_pem_x509_certificates(Path(certifi.where()).read_bytes())
    except (ImportError, OSError, ValueError):
        return None


def verify_chain(report: Report, leaf, intermediates, anchors, hostname: str, now: dt.datetime, source: str) -> None:
    verifier = PolicyBuilder().store(Store(anchors)).time(now).build_server_verifier(x509.DNSName(hostname))
    try:
        chain = verifier.verify(leaf, intermediates)
    except VerificationError as error:
        report.add("certificate.issuer", "FAIL", f"does not chain to {source}: {error}")
        return
    report.add("certificate.issuer", "PASS", f"chains to {chain[-1].subject.rfc4514_string()} ({source})")


def check_certificate(report: Report, path: Path | None, params: dict, now: dt.datetime, public_roots) -> None:
    hostname = params.get("privateServingHostname", "")
    if path is None:
        report.add("certificate", "UNVERIFIED",
                   "no --certificate given; pass the serving certificate PEM before deployment")
        return
    try:
        certs = x509.load_pem_x509_certificates(path.read_bytes())
    except (OSError, ValueError) as error:
        report.add("certificate", "FAIL", f"{path}: {error}")
        return
    leaf, others = certs[0], certs[1:]
    report.add("certificate", "PASS", f"{path.name}: {leaf.subject.rfc4514_string()}, {len(certs)} certificate(s)")
    try:
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = san.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound:
        names = []
    if any(name_matches(name, hostname) for name in names):
        report.add("certificate.name", "PASS", f"SAN covers {hostname}")
    else:
        report.add("certificate.name", "FAIL", f"SAN {names or 'missing'} does not cover {hostname}")
    remaining, expires = leaf.not_valid_after_utc - now, f"{leaf.not_valid_after_utc:%Y-%m-%d}"
    if leaf.not_valid_before_utc > now:
        report.add("certificate.validity", "FAIL", f"not valid before {leaf.not_valid_before_utc:%Y-%m-%d}")
    elif remaining < EXPIRY_MARGIN:
        report.add("certificate.validity", "FAIL", f"expires {expires} ({remaining.days} days left, need 30 or more)")
    else:
        report.add("certificate.validity", "PASS", f"valid until {expires} ({remaining.days} days)")
    thumbprint = (params.get("privateServingCaThumbprint") or "").replace(":", "").strip().upper()
    if thumbprint:
        digest = FINGERPRINTS.get(len(thumbprint))
        if digest is None:
            report.add("certificate.issuer", "FAIL",
                       "privateServingCaThumbprint is not a SHA-1, SHA-256 or SHA-512 hex digest")
            return
        anchors = [cert for cert in others if fingerprint(cert, digest) == thumbprint]
        if not anchors:
            status = "FAIL" if others else "UNVERIFIED"
            report.add("certificate.issuer", status, "no certificate in the file matches privateServingCaThumbprint"
                       + ("" if others else "; append the issuing CA certificate to the PEM file"))
            return
        if anchors[0].subject != leaf.issuer:
            report.add("certificate.issuer", "FAIL",
                       "the certificate matching privateServingCaThumbprint is not the direct issuer")
            return
        intermediates = [cert for cert in others if cert not in anchors]
        verify_chain(report, leaf, intermediates, anchors, hostname, now, "the private CA")
        return
    if leaf.issuer == leaf.subject:
        report.add("certificate.issuer", "FAIL", "self-signed; use a public CA or set privateServingCaThumbprint")
        return
    roots = public_roots if public_roots is not None else public_store()
    if not roots:
        report.add("certificate.issuer", "UNVERIFIED", "no public root store available (certifi)")
        return
    verify_chain(report, leaf, others, roots, hostname, now, "a public root (certifi)")


def check_operator_ranges(report: Report, params: dict) -> None:
    """operatorIpRanges opens the AKS API and ACR firewalls and the Storage and Key Vault perimeter to these ranges only."""
    ranges = params.get("operatorIpRanges") or []
    if not ranges:
        report.add("network.operator", "N/A",
                   "operatorIpRanges is empty: the AKS API, Storage, ACR and Key Vault are reachable only privately")
        return
    problems = []
    for text in ranges:
        try:
            network = ipaddress.ip_network(str(text), strict=True)
        except ValueError:
            problems.append(f"{text}: not a network address in CIDR notation")
            continue
        if "/" not in str(text):
            problems.append(f"{text}: write the prefix length, e.g. {text}/32")
        elif network.version != 4:
            problems.append(f"{text}: the validation profile admits IPv4 ranges only")
        elif network.prefixlen == 0:
            problems.append(f"{text}: opens the endpoints to the whole internet")
        elif not (network.network_address.is_global and network.broadcast_address.is_global):
            problems.append(f"{text}: not a public range")
    if problems:
        report.add("network.operator", "FAIL", "; ".join(problems))
    else:
        report.add("network.operator", "PASS",
                   f"AKS API and ACR IP rules and the Storage and Key Vault perimeter admit only "
                   f"{', '.join(map(str, ranges))}")


def check_endpoint(report: Report, check: str, host: str, resolve, connect, private: bool = True) -> None:
    try:
        addresses = resolve(host)
    except OSError as error:
        report.add(check, "FAIL", f"{host} does not resolve: {error}")
        return
    public = [address for address in addresses if not ipaddress.ip_address(address).is_private]
    if public and private:
        report.add(check, "FAIL",
                   f"{host} resolves to public {', '.join(public)}; link the private DNS zone to this host's network")
        return
    try:
        connect(addresses[0], 443)
    except OSError as error:
        report.add(check, "FAIL", f"{host} -> {addresses[0]}: TCP 443 failed: {error}")
        return
    scope = "" if private else " (public endpoint; access is limited to operatorIpRanges and Entra ID)"
    report.add(check, "PASS", f"{host} -> {addresses[0]}, TCP 443 open{scope}")


def check_management_host(report: Report, context: DeploymentContext | None, azure: Azure | None,
                          resolve, connect) -> None:
    checks = ("dns.serving", "host.aks", "host.storage", "host.acr", "host.keyvault", "access.storage",
              "access.keyvault")
    if context is None:
        for check in checks:
            report.add(check, "N/A", "before deployment; rerun with --context <outputs.json> from the management host")
        return
    hostname, expected = context.privateServingHostname, context.privateServingIp
    # With operator ranges this host works over the restricted public endpoints and is outside the VNet.
    private = not context.operatorIpRanges
    if not private:
        report.add("dns.serving", "N/A", f"{hostname} resolves only inside the VNet; the operator profile does not "
                   "use it, the live gateway tests reach it through APIM")
    else:
        try:
            addresses = resolve(hostname)
        except OSError as error:
            report.add("dns.serving", "FAIL", f"{hostname} does not resolve: {error}")
        else:
            status = "PASS" if set(addresses) == {expected} else "FAIL"
            report.add("dns.serving", status, f"{hostname} -> {', '.join(addresses)} (expected {expected}; "
                       "the gateway accepts only the APIM subnet, so no connection is attempted)")
    fqdn_property = "privateFqdn" if private else "fqdn"
    if azure is None:
        report.add("host.aks", "UNVERIFIED", f"the AKS {fqdn_property} needs a signed-in Azure CLI")
    else:
        ok, fqdn = azure.text("aks", "show", "--resource-group", context.resourceGroup, "--name", context.aksName,
                              "--query", fqdn_property, "-o", "tsv")
        if ok and fqdn:
            check_endpoint(report, "host.aks", fqdn, resolve, connect, private)
        else:
            report.add("host.aks", "UNVERIFIED", fqdn or f"no {fqdn_property} returned")
    for check, host in (("host.storage", f"{context.storageAccountName}.blob.core.windows.net"),
                        ("host.acr", context.acrLoginServer),
                        ("host.keyvault", f"{context.keyVaultName}.vault.azure.net")):
        check_endpoint(report, check, host, resolve, connect, private)
    check_data_access(report, context, azure)


def check_data_access(report: Report, context: DeploymentContext, azure: Azure | None) -> None:
    """TCP 443 opens even when public access is disabled, so read who Storage and Key Vault actually admit.

    A tenant policy with the Modify effect can rewrite publicNetworkAccess after deployment; the operator profile
    expects SecuredByPerimeter, which such policies commonly exempt, and an Enforced perimeter with exactly the
    operator ranges.
    """
    group, ranges = context.resourceGroup, context.operatorIpRanges
    expected = "SecuredByPerimeter" if ranges else "Disabled"
    services = (("access.storage", ("storage", "account", "show", "--resource-group", group, "--name",
                                    context.storageAccountName, "--query", "{id:id,access:publicNetworkAccess}")),
                ("access.keyvault", ("keyvault", "show", "--resource-group", group, "--name", context.keyVaultName,
                                     "--query", "{id:id,access:properties.publicNetworkAccess}")))
    for check, args in services:
        if azure is None:
            report.add(check, "UNVERIFIED", "publicNetworkAccess needs a signed-in Azure CLI")
            continue
        ok, found = azure.json(*args)
        if not ok:
            report.add(check, "UNVERIFIED", found)
        elif found.get("access") != expected:
            report.add(check, "FAIL", f"publicNetworkAccess is {found.get('access')}, expected {expected}; an Azure "
                       "Policy with the Modify effect can rewrite it (docs/guides/09-validation.md)")
        elif not ranges:
            report.add(check, "PASS", "publicNetworkAccess Disabled: only the private endpoint admits traffic")
        else:
            report.add(check, *perimeter_access(azure, found["id"], ranges))


def perimeter_access(azure: Azure, resource_id: str, ranges: list[str]) -> tuple[str, str]:
    group_id = resource_id.split("/providers/", 1)[0]
    ok, perimeters = azure.json("rest", "--method", "get", "--url",
                                f"{group_id}/providers/Microsoft.Network/networkSecurityPerimeters"
                                f"?api-version={PERIMETER_API}")
    if not ok:
        return "UNVERIFIED", perimeters
    for perimeter in perimeters.get("value", []):
        ok, associations = azure.json("rest", "--method", "get", "--url",
                                      f"{perimeter['id']}/resourceAssociations?api-version={PERIMETER_API}")
        if not ok:
            return "UNVERIFIED", associations
        for association in associations.get("value", []):
            properties = association.get("properties", {})
            if properties.get("privateLinkResource", {}).get("id", "").lower() != resource_id.lower():
                continue
            mode = properties.get("accessMode")
            if mode != "Enforced":
                return "FAIL", (f"{perimeter['name']} associates it in {mode} mode, which falls back to the resource "
                                "firewall; use Enforced")
            ok, rules = azure.json("rest", "--method", "get", "--url",
                                   f"{properties['profile']['id']}/accessRules?api-version={PERIMETER_API}")
            if not ok:
                return "UNVERIFIED", rules
            inbound = [rule.get("properties", {}) for rule in rules.get("value", [])
                       if rule.get("properties", {}).get("direction") == "Inbound"]
            admitted = sorted({str(ipaddress.ip_network(prefix)) for rule in inbound
                               for prefix in rule.get("addressPrefixes") or ()})
            others = [key for rule in inbound for key in ("subscriptions", "serviceTags") if rule.get(key)]
            wanted = sorted({str(ipaddress.ip_network(item)) for item in ranges})
            if admitted != wanted or others:
                extra = f" and {', '.join(sorted(set(others)))} rules" if others else ""
                return "FAIL", (f"{perimeter['name']} admits {', '.join(admitted) or 'no address'}{extra}; "
                                f"expected only {', '.join(wanted)}")
            return "PASS", f"SecuredByPerimeter, Enforced in {perimeter['name']}: inbound only from {', '.join(wanted)}"
    return "FAIL", ("publicNetworkAccess is SecuredByPerimeter but no perimeter in the resource group associates it, "
                    "so all public traffic is denied")


def main(argv=None, *, runner: Runner = run, which=shutil.which, resolve=resolve_host, connect=connect_tcp,
         now: dt.datetime | None = None, public_roots=None, out: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(prog="preflight.sh", description=__doc__.splitlines()[0])
    parser.add_argument("--resource-group", help="target resource group; taken from --context when omitted")
    parser.add_argument("--params", type=Path, default=DEFAULT_PARAMS, help="Bicep parameter file")
    parser.add_argument("--certificate", type=Path,
                        help="serving TLS certificate PEM, optionally followed by its chain")
    parser.add_argument("--context", type=Path, help="deployment outputs JSON; enables the management host checks")
    args = parser.parse_args(argv)
    out = out or sys.stdout
    now = now or dt.datetime.now(dt.timezone.utc)
    context = None
    if args.context:
        try:
            context = load_context(args.context)
        except (OSError, ValueError, ConfigurationError) as error:
            parser.error(f"--context: {error}")
    group = args.resource_group or (context.resourceGroup if context else None)
    if not group:
        parser.error("--resource-group or --context is required")

    report = Report()
    check_tools(report, runner, which)
    # An older CLI fails tools.az but can still read; only a missing CLI stops the Azure checks.
    azure = Azure(runner) if which("az") else None
    params = None
    if azure is None:
        report.add("azure", "UNVERIFIED", "not run: the Azure CLI is not installed")
    else:
        params, detail = load_parameters(azure, args.params)
        report.add("params", "PASS" if params else "FAIL", detail)
    signed_in = False
    if params is not None:
        ok, account = azure.json("account", "show")
        if not ok:
            report.add("account", "FAIL", f"az login required: {account}")
            report.add("azure", "UNVERIFIED", "not run: not signed in")
        else:
            signed_in = True
            subscription, assignee = account["id"], account["user"]["name"]
            location = params["location"]
            report.add("account", "PASS", f"{assignee} in subscription {subscription}")
            check_providers(report, azure)
            check_roles(report, azure, subscription, assignee, group)
            check_groups(report, azure, params)
            check_apim(report, azure, subscription, location)
            check_vm_sizes(report, azure, params, location)
            check_foundry(report, azure, params, location)
        check_hostname(report, params.get("privateServingHostname", ""))
        check_operator_ranges(report, params)
        if params.get("operatorIpRanges"):
            report.add("dns.zones", "N/A", "operatorIpRanges is set: no management network uses private DNS; "
                       "new zones link only to the platform VNet")
        elif signed_in:
            check_zones(report, azure, params.get("privateServingHostname", ""), group)
        check_certificate(report, args.certificate, params, now, public_roots)
    if params is not None or context is not None:
        check_management_host(report, context, azure if signed_in else None, resolve, connect)

    for check, status, detail in report.rows:
        print(f"{check:<34} {status:<10} {detail}", file=out)
    counts = {status: sum(1 for _, value, _ in report.rows if value == status)
              for status in ("PASS", "FAIL", "UNVERIFIED", "N/A")}
    print("summary: " + ", ".join(f"{status} {count}" for status, count in counts.items()), file=out)
    return report.exit_code()


if __name__ == "__main__":
    sys.exit(main())
