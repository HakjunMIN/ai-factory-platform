import datetime as dt
import hashlib
import io
import json
import re
import subprocess
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from scripts import preflight

ROOT = Path(__file__).resolve().parents[1]
ROW = re.compile(r"^(?P<check>\S+)\s+(?P<status>PASS|FAIL|UNVERIFIED|N/A)\s+(?P<detail>.*)$")
NOW = dt.datetime(2027, 1, 15, tzinfo=dt.timezone.utc)
HOST = "llm.serving.contoso.com"
SUB = "11111111-2222-3333-4444-555555555555"
GROUPS = {"admin": "00000000-0000-0000-0000-0000000000a1", "dev": "00000000-0000-0000-0000-0000000000d1"}

PARAMS = {
    "location": "eastus2",
    "privateServingHostname": HOST,
    "privateServingIp": "10.40.3.250",
    "aksAdminGroupObjectId": GROUPS["admin"],
    "modelDeveloperGroupObjectId": GROUPS["dev"],
    "enableGpu": False,
    "deployFoundryModel": False,
}
DEFAULTS = {
    "systemVmSize": "Standard_D4ds_v5",
    "cpuVmSize": "Standard_D8ds_v5",
    "cpuMaxCount": 3,
    "trainVmSize": "Standard_NC24ads_A100_v4",
    "trainMaxCount": 4,
    "serveVmSize": "Standard_NC24ads_A100_v4",
    "serveMaxCount": 2,
    "availabilityZones": [],
    "gpuAvailabilityZones": [],
    "foundryModelFormat": "OpenAI",
    "foundryModelName": "",
    "foundryModelVersion": "",
    "foundryDeploymentSkuName": "",
    "foundryDeploymentCapacity": 0,
    "privateServingCaThumbprint": "",
    "gpuPriority": "Regular",
    "operatorIpRanges": [],
    "tenantId": "[tenant().tenantId]",
}
SPOT = {"enableGpu": True, "gpuPriority": "Spot", "trainMaxCount": 2, "serveMaxCount": 2}
OPERATOR_RANGES = ["20.30.40.50/32"]
FOUNDRY = {
    "deployFoundryModel": True,
    "foundryModelName": "gpt-4o-mini",
    "foundryModelVersion": "2024-07-18",
    "foundryDeploymentSkuName": "GlobalStandard",
    "foundryDeploymentCapacity": 50,
}


def build_params(**overrides):
    values = {**PARAMS, **overrides}
    template = {"parameters": {key: {"type": "string", "defaultValue": value} for key, value in DEFAULTS.items()}}
    for key in PARAMS:
        template["parameters"].setdefault(key, {"type": "string"})
    parameters = {"parameters": {key: {"value": value} for key, value in values.items()}}
    return json.dumps({"parametersJson": json.dumps(parameters), "templateJson": json.dumps(template)})


def vm_sku(name, family, vcpus, zones=("1", "2", "3"), restrictions=()):
    return {"name": name, "family": family, "resourceType": "virtualMachines",
            "capabilities": [{"name": "vCPUs", "value": str(vcpus)}],
            "locationInfo": [{"location": "eastus2", "zones": list(zones)}], "restrictions": list(restrictions)}


SKUS = [
    vm_sku("Standard_D4ds_v5", "standardDDSv5Family", 4),
    vm_sku("Standard_D8ds_v5", "standardDDSv5Family", 8),
    vm_sku("Standard_NC24ads_A100_v4", "standardNCADSA100v4Family", 24),
]


def usage(name, current, limit):
    return {"name": {"value": name, "localizedValue": name}, "currentValue": current, "limit": limit}


USAGE = [usage("cores", 0, 400), usage("standardDDSv5Family", 0, 100), usage("standardNCADSA100v4Family", 0, 144)]
PROVIDERS = [{"namespace": name, "state": "Registered"} for name in preflight.PROVIDERS]
MODELS = [{"kind": "OpenAI", "model": {"format": "OpenAI", "name": "gpt-4o-mini", "version": "2024-07-18",
                                       "skus": [{"name": "GlobalStandard"}, {"name": "Standard"}]}}]
APIM_SKUS = {"value": [{"resourceType": "service", "name": "StandardV2", "locations": ["East US 2"], "restrictions": []}]}
GROUP_ID = f"/subscriptions/{SUB}/resourceGroups/rg-ai"
STORAGE_ID = f"{GROUP_ID}/providers/Microsoft.Storage/storageAccounts/aifpst"
VAULT_ID = f"{GROUP_ID}/providers/Microsoft.KeyVault/vaults/aifp-kv"
PERIMETER_ID = f"{GROUP_ID}/providers/Microsoft.Network/networkSecurityPerimeters/aifp-nsp"


def ok(value):
    return value if isinstance(value, str) else json.dumps(value)


class Fake:
    """Answers each command with the first rule whose fragments all occur in it; unmatched commands fail loudly."""

    def __init__(self, *rules, params=None):
        self.rules = [*rules,
                      (["az version"], 0, ok({"azure-cli": "2.86.0"})),
                      (["az bicep version"], 0, "Bicep CLI version 0.49.2 (0b5d4c1e2f)\n"),
                      (["az extension show", "k8s-extension"], 0, "1.9.4\n"),
                      (["az bicep build-params"], 0, params or build_params()),
                      (["az account show"], 0, ok({"id": SUB, "user": {"name": "ops@contoso.com", "type": "user"}})),
                      (["az provider list"], 0, ok(PROVIDERS)),
                      (["az group exists"], 0, "true\n"),
                      (["az role assignment list"], 0, ok(["Contributor", "Role Based Access Control Administrator"])),
                      (["az ad group show"], 0, "id\n"),
                      (["az rest", "Microsoft.ApiManagement/skus"], 0, ok(APIM_SKUS)),
                      (["az vm list-skus"], 0, ok(SKUS)),
                      (["az vm list-usage"], 0, ok(USAGE)),
                      (["az cognitiveservices model list"], 0, ok(MODELS)),
                      (["az cognitiveservices usage list"], 0,
                       ok([usage("OpenAI.GlobalStandard.gpt-4o-mini", 0, 100)])),
                      (["az network private-dns zone list"], 0, ok([])),
                      (["az aks show"], 0, "aifp-aks.privatelink.eastus2.azmk8s.io\n"),
                      (["az storage account show"], 0, ok({"id": STORAGE_ID, "access": "Disabled"})),
                      (["az keyvault show"], 0, ok({"id": VAULT_ID, "access": "Disabled"}))]
        self.calls: list[list[str]] = []

    def __call__(self, command, **kwargs):
        self.calls.append([str(part) for part in command])
        line = " ".join(self.calls[-1])
        for fragments, code, stdout in self.rules:
            if all(fragment in line for fragment in fragments):
                return subprocess.CompletedProcess(command, code, stdout if code == 0 else "", "" if code == 0 else stdout)
        raise AssertionError(f"unexpected command: {line}")


def fail(*fragments, stderr="ERROR: (AuthorizationFailed) The client does not have authorization"):
    return (list(fragments), 1, stderr)


def respond(*fragments, value):
    return (list(fragments), 0, ok(value))


def cert_name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def make_ca(name="Contoso Private Root"):
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder().subject_name(cert_name(name)).issuer_name(cert_name(name))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(NOW - dt.timedelta(days=365)).not_valid_after(NOW + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    return key, cert


def make_leaf(ca, names=(HOST,), days=365, self_signed=False):
    ca_key, ca_cert = ca
    key = ec.generate_private_key(ec.SECP256R1())
    issuer_key, issuer = (key, cert_name(HOST)) if self_signed else (ca_key, ca_cert.subject)
    builder = (x509.CertificateBuilder().subject_name(cert_name(HOST)).issuer_name(issuer)
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(NOW - dt.timedelta(days=1)).not_valid_after(NOW + dt.timedelta(days=days))
               .add_extension(x509.SubjectAlternativeName([x509.DNSName(name) for name in names]), critical=False)
               .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
               .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
                              critical=False))
    return builder.sign(issuer_key, hashes.SHA256())


def pem_file(tmp_path, *certs):
    path = tmp_path / "serving.pem"
    path.write_bytes(b"".join(cert.public_bytes(serialization.Encoding.PEM) for cert in certs))
    return path


def thumbprint(cert):
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest().upper()


def write_context(tmp_path, **overrides):
    values = {"resourceGroup": "rg-ai", "location": "eastus2", "aksName": "aifp-aks",
              "acrLoginServer": "aifpacr.azurecr.io", "storageAccountName": "aifpst",
              "trainingIdentityClientId": "t", "servingIdentityClientId": "s", "tlsIdentityClientId": "l",
              "keyVaultName": "aifp-kv", "apimName": "aifp-apim", "apimGatewayUrl": "https://g",
              "apimPortalUrl": "https://p", "foundryEndpoint": "https://f", "privateServingHostname": HOST,
              "privateServingIp": "10.40.3.250", "gpuEnabled": False, "foundryDeploymentName": None, "gpuPriority": "Regular",
              "trainMaxCount": 4, "serveMaxCount": 2, "operatorIpRanges": [], **overrides}
    path = tmp_path / "deployment.json"
    path.write_text(json.dumps({key: {"type": "string", "value": value} for key, value in values.items()}))
    return path


PRIVATE_ADDRESSES = {HOST: ["10.40.3.250"], "aifp-aks.privatelink.eastus2.azmk8s.io": ["10.40.0.4"],
                     "aifpst.blob.core.windows.net": ["10.40.4.5"], "aifpacr.azurecr.io": ["10.40.4.6"],
                     "aifp-kv.vault.azure.net": ["10.40.4.7"]}


def run(argv=("--resource-group", "rg-ai"), runner=None, tools=("az", "kubectl", "kubelogin"),
        addresses=None, unreachable=(), public_roots=None):
    out = io.StringIO()
    runner = runner or Fake()
    addresses = PRIVATE_ADDRESSES if addresses is None else addresses
    connected = []

    def resolve(host):
        if host not in addresses:
            raise OSError(f"cannot resolve {host}")
        return addresses[host]

    def connect(address, port):
        connected.append((address, port))
        if address in unreachable:
            raise OSError("timed out")

    code = preflight.main(list(argv), runner=runner, which=lambda name: f"/bin/{name}" if name in tools else None,
                          resolve=resolve, connect=connect, now=NOW, public_roots=public_roots, out=out)
    rows = {}
    for line in out.getvalue().splitlines():
        if match := ROW.match(line):
            rows[match["check"]] = (match["status"], match["detail"])
    return code, rows, runner.calls, connected


def statuses(rows, status):
    return sorted(check for check, (value, _) in rows.items() if value == status)


@pytest.fixture
def ca():
    return make_ca()


@pytest.fixture
def good_certificate(tmp_path, ca):
    return pem_file(tmp_path, make_leaf(ca), ca[1])


def test_capable_subscription_with_verified_certificate_passes(tmp_path, ca, good_certificate):
    runner = Fake(params=build_params(privateServingCaThumbprint=thumbprint(ca[1])))
    code, rows, _, _ = run(["--resource-group", "rg-ai", "--certificate", str(good_certificate)], runner=runner)
    assert statuses(rows, "FAIL") == []
    assert statuses(rows, "UNVERIFIED") == []
    assert code == 0
    assert rows["certificate.issuer"][0] == "PASS"
    assert rows["foundry.model"][0] == "N/A"
    assert rows["host.storage"][0] == "N/A"


def test_preflight_only_reads_from_azure(tmp_path, ca):
    certificate = pem_file(tmp_path, make_leaf(ca), ca[1])
    runner = Fake(params=build_params(enableGpu=True, **FOUNDRY))
    run(["--certificate", str(certificate), "--context", str(write_context(tmp_path))], runner=runner)
    mutating = re.compile(r"\b(create|delete|update|set|register|import|deploy|put|patch|post)\b", re.IGNORECASE)
    assert [call for call in runner.calls if mutating.search(" ".join(call))] == []
    assert len(runner.calls) > 10


def test_unreadable_role_assignments_are_unverified_not_passed():
    code, rows, _, _ = run(runner=Fake(fail("az role assignment list")))
    assert rows["role.deployer"][0] == "UNVERIFIED"
    assert "AuthorizationFailed" in rows["role.deployer"][1]
    assert code == 3


def test_contributor_without_role_assignment_rights_fails():
    code, rows, _, _ = run(runner=Fake(respond("az role assignment list", value=["Contributor", "Reader"])))
    assert rows["role.deployer"][0] == "FAIL"
    assert "Role Based Access Control Administrator" in rows["role.deployer"][1]
    assert code == 1


@pytest.mark.parametrize("roles", [["Owner"], ["Contributor", "User Access Administrator"]])
def test_owner_or_contributor_with_access_administration_passes(roles):
    _, rows, _, _ = run(runner=Fake(respond("az role assignment list", value=roles)))
    assert rows["role.deployer"][0] == "PASS"


def test_missing_resource_group_checks_roles_at_subscription_scope():
    runner = Fake((["az group exists"], 0, "false\n"))
    _, rows, calls, _ = run(runner=runner)
    role_call = next(call for call in calls if call[:4] == ["az", "role", "assignment", "list"])
    assert role_call[role_call.index("--scope") + 1] == f"/subscriptions/{SUB}"
    assert rows["role.deployer"][0] == "PASS"


def test_missing_entra_group_fails_and_unreadable_group_is_unverified():
    runner = Fake(fail("az ad group show", GROUPS["admin"], stderr="ERROR: Resource 'x' does not exist"),
                  fail("az ad group show", GROUPS["dev"], stderr="ERROR: Insufficient privileges"))
    _, rows, _, _ = run(runner=runner)
    assert rows["group.aks-admin"][0] == "FAIL"
    assert rows["group.model-developer"][0] == "UNVERIFIED"


def test_unregistered_resource_provider_fails():
    providers = [{**entry, "state": "NotRegistered"} if entry["namespace"] == "Microsoft.ContainerService" else entry
                 for entry in PROVIDERS]
    _, rows, _, _ = run(runner=Fake(respond("az provider list", value=providers)))
    assert rows["providers"][0] == "FAIL"
    assert "Microsoft.ContainerService" in rows["providers"][1]


def test_gpu_pools_are_checked_only_when_gpu_is_enabled():
    _, rows, _, _ = run()
    assert "sku.trainpool" not in rows and "quota.standardNCADSA100v4Family" not in rows
    _, rows, _, _ = run(runner=Fake(params=build_params(enableGpu=True)))
    assert rows["sku.trainpool"][0] == "PASS"
    assert rows["quota.standardNCADSA100v4Family"][0] == "PASS"
    assert "144" in rows["quota.standardNCADSA100v4Family"][1]


def test_vcpu_quota_counts_maximum_nodes_plus_upgrade_surge():
    runner = Fake(respond("az vm list-usage", value=[usage("cores", 0, 400), usage("standardDDSv5Family", 10, 57)]))
    code, rows, _, _ = run(runner=runner)
    # systempool 4 vCPU x (3 + 1 surge) + cpupool 8 vCPU x (3 + 1 surge) = 48 needed, 47 available.
    assert rows["quota.standardDDSv5Family"][0] == "FAIL"
    assert "48" in rows["quota.standardDDSv5Family"][1] and "47" in rows["quota.standardDDSv5Family"][1]
    assert code == 1


@pytest.mark.parametrize("limit, status", [(96, "PASS"), (95, "FAIL")])
def test_spot_gpu_pools_count_against_the_spot_vcpu_quota(limit, status):
    runner = Fake(respond("az vm list-usage", value=[*USAGE, usage("lowPriorityCores", 0, limit)]),
                  params=build_params(**SPOT))
    _, rows, _, _ = run(runner=runner)
    # trainpool 24 vCPU x 2 + servepool 24 vCPU x 2, no surge for GPU pools.
    assert rows["quota.lowPriorityCores"][0] == status
    assert "96" in rows["quota.lowPriorityCores"][1]
    assert "does not guarantee Spot capacity" in rows["quota.lowPriorityCores"][1]
    assert "quota.standardNCADSA100v4Family" not in rows
    # Regular quota counts only the system and CPU pools: 4 x (3 + 1) + 8 x (3 + 1) = 48.
    assert "needs 48 vCPU" in rows["quota.cores"][1]


def test_unreadable_quota_is_unverified():
    _, rows, _, _ = run(runner=Fake(fail("az vm list-usage")))
    assert rows["quota.standardDDSv5Family"][0] == "UNVERIFIED"


def test_vm_size_not_available_to_subscription_fails():
    restricted = [vm_sku("Standard_NC24ads_A100_v4", "standardNCADSA100v4Family", 24,
                         restrictions=[{"type": "Location", "reasonCode": "NotAvailableForSubscription"}]), *SKUS[:2]]
    runner = Fake(respond("az vm list-skus", value=restricted), params=build_params(enableGpu=True))
    _, rows, _, _ = run(runner=runner)
    assert rows["sku.trainpool"][0] == "FAIL"
    assert "NotAvailableForSubscription" in rows["sku.trainpool"][1]


def test_vm_size_restricted_in_requested_zone_fails():
    zoned = [vm_sku("Standard_D4ds_v5", "standardDDSv5Family", 4, restrictions=[
        {"type": "Zone", "reasonCode": "NotAvailableForSubscription", "restrictionInfo": {"zones": ["3"]}}]), *SKUS[1:]]
    runner = Fake(respond("az vm list-skus", value=zoned), params=build_params(availabilityZones=["1", "2", "3"]))
    _, rows, _, _ = run(runner=runner)
    assert rows["sku.systempool"][0] == "FAIL"
    assert rows["sku.cpupool"][0] == "PASS"


def test_apim_standard_v2_restricted_fails_and_unlisted_is_unverified():
    restricted = {"value": [{"resourceType": "service", "name": "StandardV2", "locations": ["eastus2"],
                             "restrictions": [{"type": "Location", "reasonCode": "NotAvailableForSubscription"}]}]}
    _, rows, _, _ = run(runner=Fake(respond("az rest", "Microsoft.ApiManagement/skus", value=restricted)))
    assert rows["apim.sku"][0] == "FAIL"
    _, rows, _, _ = run(runner=Fake(respond("az rest", "Microsoft.ApiManagement/skus", value={"value": []})))
    assert rows["apim.sku"][0] == "UNVERIFIED"
    assert "api-management-region-availability" in rows["apim.sku"][1]


def test_foundry_model_missing_in_region_fails():
    runner = Fake(respond("az cognitiveservices model list", value=[]), params=build_params(**FOUNDRY))
    _, rows, _, _ = run(runner=runner)
    assert rows["foundry.model"][0] == "FAIL"


def test_foundry_capacity_above_remaining_quota_fails():
    runner = Fake(respond("az cognitiveservices usage list", value=[usage("OpenAI.GlobalStandard.gpt-4o-mini", 80, 100)]),
                  params=build_params(**FOUNDRY))
    _, rows, _, _ = run(runner=runner)
    assert rows["foundry.model"][0] == "PASS"
    assert rows["foundry.quota"][0] == "FAIL"
    assert "50" in rows["foundry.quota"][1] and "20" in rows["foundry.quota"][1]


def test_foundry_quota_matches_usage_name_without_model_hyphen():
    model = {"kind": "OpenAI", "model": {"format": "OpenAI", "name": "gpt-4.1-mini", "version": "2025-04-14",
                                         "skus": [{"name": "Standard"}]}}
    usages = [usage("OpenAI.GlobalBatch.gpt-4.1-mini", 0, 1000000), usage("OpenAI.Standard.gpt4.1-mini", 4990, 5000)]
    runner = Fake(respond("az cognitiveservices model list", value=[model]),
                  respond("az cognitiveservices usage list", value=usages),
                  params=build_params(**{**FOUNDRY, "foundryModelName": "gpt-4.1-mini",
                                         "foundryModelVersion": "2025-04-14", "foundryDeploymentSkuName": "Standard"}))
    _, rows, _, _ = run(runner=runner)
    assert rows["foundry.quota"] == ("FAIL", "capacity 50 requested, 10 available")


def test_missing_certificate_is_unverified():
    code, rows, _, _ = run()
    assert rows["certificate"][0] == "UNVERIFIED"
    assert code == 3


def test_certificate_without_serving_hostname_fails(tmp_path, ca):
    certificate = pem_file(tmp_path, make_leaf(ca, names=("other.contoso.com",)), ca[1])
    runner = Fake(params=build_params(privateServingCaThumbprint=thumbprint(ca[1])))
    _, rows, _, _ = run(["--resource-group", "rg-ai", "--certificate", str(certificate)], runner=runner)
    assert rows["certificate.name"][0] == "FAIL"


def test_wildcard_certificate_covers_one_label(tmp_path, ca):
    certificate = pem_file(tmp_path, make_leaf(ca, names=("*.serving.contoso.com",)), ca[1])
    runner = Fake(params=build_params(privateServingCaThumbprint=thumbprint(ca[1])))
    _, rows, _, _ = run(["--resource-group", "rg-ai", "--certificate", str(certificate)], runner=runner)
    assert rows["certificate.name"][0] == "PASS"


def test_certificate_expiring_within_30_days_fails(tmp_path, ca):
    certificate = pem_file(tmp_path, make_leaf(ca, days=20), ca[1])
    _, rows, _, _ = run(["--resource-group", "rg-ai", "--certificate", str(certificate)])
    assert rows["certificate.validity"][0] == "FAIL"


def test_self_signed_certificate_without_ca_thumbprint_fails(tmp_path, ca):
    certificate = pem_file(tmp_path, make_leaf(ca, self_signed=True))
    _, rows, _, _ = run(["--resource-group", "rg-ai", "--certificate", str(certificate)])
    assert rows["certificate.issuer"][0] == "FAIL"


def test_public_ca_chain_is_verified_against_public_roots(tmp_path, ca):
    certificate = pem_file(tmp_path, make_leaf(ca))
    _, rows, _, _ = run(["--resource-group", "rg-ai", "--certificate", str(certificate)], public_roots=[ca[1]])
    assert rows["certificate.issuer"][0] == "PASS"
    _, rows, _, _ = run(["--resource-group", "rg-ai", "--certificate", str(certificate)], public_roots=[make_ca()[1]])
    assert rows["certificate.issuer"][0] == "FAIL"


def test_private_ca_thumbprint_must_match_the_issuer(tmp_path, ca):
    other = make_ca("Other Root")
    certificate = pem_file(tmp_path, make_leaf(ca), ca[1])
    runner = Fake(params=build_params(privateServingCaThumbprint=thumbprint(other[1])))
    _, rows, _, _ = run(["--resource-group", "rg-ai", "--certificate", str(certificate)], runner=runner)
    assert rows["certificate.issuer"][0] == "FAIL"


def test_private_ca_not_included_in_file_is_unverified(tmp_path, ca):
    certificate = pem_file(tmp_path, make_leaf(ca))
    runner = Fake(params=build_params(privateServingCaThumbprint=thumbprint(ca[1])))
    _, rows, _, _ = run(["--resource-group", "rg-ai", "--certificate", str(certificate)], runner=runner)
    assert rows["certificate.issuer"][0] == "UNVERIFIED"


def test_serving_hostname_needs_a_two_label_private_zone():
    _, rows, _, _ = run(runner=Fake(params=build_params(privateServingHostname="llm.internal")))
    assert rows["dns.hostname"][0] == "FAIL"


def test_existing_platform_dns_zone_in_another_resource_group_is_unverified():
    zones = [{"name": "privatelink.azurecr.io", "resourceGroup": "rg-hub-dns"},
             {"name": "privatelink.azurecr.io", "resourceGroup": "rg-ai"}]
    _, rows, _, _ = run(runner=Fake(respond("az network private-dns zone list", value=zones)))
    assert rows["dns.zones"][0] == "UNVERIFIED"
    assert "rg-hub-dns" in rows["dns.zones"][1] and "rg-ai" not in rows["dns.zones"][1]


def test_existing_dns_zones_do_not_apply_without_a_management_network():
    zones = [{"name": "privatelink.azurecr.io", "resourceGroup": "rg-hub-dns"}]
    runner = Fake(respond("az network private-dns zone list", value=zones),
                  params=build_params(operatorIpRanges=OPERATOR_RANGES))
    _, rows, _, _ = run(runner=runner)
    assert rows["dns.zones"][0] == "N/A"
    assert "operatorIpRanges" in rows["dns.zones"][1]


def test_private_profile_has_no_operator_ranges():
    _, rows, _, _ = run()
    assert rows["network.operator"][0] == "N/A"


@pytest.mark.parametrize("ranges", [["10.0.0.0/8"], ["2001:4898::/32"], ["20.30.40.0/16"],
                                    ["20.30.40.50"], ["not-an-ip"], ["0.0.0.0/0"]])
def test_operator_ranges_must_be_public_ipv4_networks_with_a_prefix(ranges):
    code, rows, _, _ = run(runner=Fake(params=build_params(operatorIpRanges=ranges)))
    assert rows["network.operator"][0] == "FAIL"
    assert ranges[0] in rows["network.operator"][1]
    assert code == 1


def test_public_operator_ranges_pass():
    _, rows, _, _ = run(runner=Fake(params=build_params(operatorIpRanges=[*OPERATOR_RANGES, "20.31.0.0/16"])))
    assert rows["network.operator"][0] == "PASS"


OPERATOR_ADDRESSES = {"aifp-aks-1a2b.hcp.eastus2.azmk8s.io": ["20.40.1.1"], "aifpst.blob.core.windows.net": ["20.60.1.2"],
                      "aifpacr.azurecr.io": ["20.40.1.3"], "aifp-kv.vault.azure.net": ["20.40.1.4"]}


def test_operator_profile_reaches_the_restricted_public_endpoints(tmp_path):
    runner = Fake((["az aks show", "--query fqdn"], 0, "aifp-aks-1a2b.hcp.eastus2.azmk8s.io\n"))
    context = write_context(tmp_path, operatorIpRanges=OPERATOR_RANGES)
    _, rows, _, connected = run(["--context", str(context)], runner=runner, addresses=OPERATOR_ADDRESSES)
    for check in ("host.aks", "host.storage", "host.acr", "host.keyvault"):
        assert rows[check][0] == "PASS", rows[check]
        assert "operatorIpRanges" in rows[check][1]
    assert ("20.40.1.1", 443) in connected
    assert rows["dns.serving"][0] == "N/A"


def test_operator_profile_still_fails_an_unreachable_endpoint(tmp_path):
    runner = Fake((["az aks show", "--query fqdn"], 0, "aifp-aks-1a2b.hcp.eastus2.azmk8s.io\n"))
    context = write_context(tmp_path, operatorIpRanges=OPERATOR_RANGES)
    _, rows, _, _ = run(["--context", str(context)], runner=runner, addresses=OPERATOR_ADDRESSES,
                        unreachable=("20.40.1.1",))
    assert rows["host.aks"][0] == "FAIL"


def perimeter(access="SecuredByPerimeter", vault_access=None, access_mode="Enforced",
              associated=(STORAGE_ID, VAULT_ID), prefixes=OPERATOR_RANGES, **rule):
    """az answers for Storage and Key Vault governed by a perimeter whose one profile has one inbound rule."""
    profile = f"{PERIMETER_ID}/profiles/operator"
    associations = [{"name": item.rsplit("/", 1)[-1], "properties": {
        "privateLinkResource": {"id": item}, "profile": {"id": profile}, "accessMode": access_mode}} for item in associated]
    rules = [{"name": "operator-inbound",
              "properties": {"direction": "Inbound", "addressPrefixes": list(prefixes), **rule}}]
    return [respond("az storage account show", value={"id": STORAGE_ID, "access": access}),
            respond("az keyvault show", value={"id": VAULT_ID, "access": vault_access or access}),
            respond("az rest", "networkSecurityPerimeters?api-version",
                    value={"value": [{"id": PERIMETER_ID, "name": "aifp-nsp"}]}),
            respond("az rest", "/resourceAssociations?api-version", value={"value": associations}),
            respond("az rest", "/accessRules?api-version", value={"value": rules})]


def operator_run(tmp_path, *rules):
    runner = Fake(*rules, (["az aks show", "--query fqdn"], 0, "aifp-aks-1a2b.hcp.eastus2.azmk8s.io\n"))
    context = write_context(tmp_path, operatorIpRanges=OPERATOR_RANGES)
    return run(["--context", str(context)], runner=runner, addresses=OPERATOR_ADDRESSES)


def test_operator_profile_reaches_data_services_only_through_an_enforced_perimeter(tmp_path):
    _, rows, _, _ = operator_run(tmp_path, *perimeter())
    for check in ("access.storage", "access.keyvault"):
        assert rows[check][0] == "PASS", rows[check]
        assert "Enforced" in rows[check][1] and "20.30.40.50/32" in rows[check][1]


def test_operator_profile_fails_data_access_a_policy_rewrote_to_disabled(tmp_path):
    # TCP 443 still opens when public network access is disabled, so only the resource setting shows the rewrite.
    code, rows, _, _ = operator_run(tmp_path, *perimeter(vault_access="Disabled"))
    assert rows["host.keyvault"][0] == "PASS"
    assert rows["access.keyvault"][0] == "FAIL"
    assert "publicNetworkAccess is Disabled" in rows["access.keyvault"][1] and "Modify" in rows["access.keyvault"][1]
    assert rows["access.storage"][0] == "PASS"
    assert code == 1


@pytest.mark.parametrize("change", [{"access_mode": "Learning"}, {"associated": (STORAGE_ID,)},
                                    {"prefixes": [*OPERATOR_RANGES, "20.99.0.0/16"]}, {"subscriptions": [{"id": SUB}]}])
def test_operator_profile_fails_a_perimeter_that_admits_more_or_less_than_the_operator_ranges(tmp_path, change):
    _, rows, _, _ = operator_run(tmp_path, *perimeter(**change))
    assert rows["access.keyvault"][0] == "FAIL", rows["access.keyvault"]


def test_unreadable_perimeter_is_unverified(tmp_path):
    _, rows, _, _ = operator_run(tmp_path, fail("az rest"), *perimeter())
    assert rows["access.storage"][0] == "UNVERIFIED"


@pytest.mark.parametrize(("access", "status"), [("Disabled", "PASS"), ("Enabled", "FAIL")])
def test_private_profile_expects_public_access_disabled(tmp_path, access, status):
    runner = Fake(respond("az keyvault show", value={"id": VAULT_ID, "access": access}))
    _, rows, calls, _ = run(["--context", str(write_context(tmp_path))], runner=runner)
    assert (rows["access.storage"][0], rows["access.keyvault"][0]) == ("PASS", status)
    assert not [call for call in calls if "networkSecurityPerimeters" in " ".join(call)]


def test_management_host_checks_need_a_deployment_context():
    _, rows, _, connected = run()
    for check in ("host.aks", "host.storage", "host.acr", "host.keyvault", "dns.serving", "access.storage",
                  "access.keyvault"):
        assert rows[check][0] == "N/A"
    assert connected == []


def test_management_host_reaches_private_endpoints(tmp_path):
    _, rows, _, connected = run(["--context", str(write_context(tmp_path))])
    for check in ("host.aks", "host.storage", "host.acr", "host.keyvault", "dns.serving"):
        assert rows[check][0] == "PASS", rows[check]
    assert ("10.40.4.5", 443) in connected
    assert all(address != "10.40.3.250" for address, _ in connected)


def test_endpoint_resolving_to_a_public_address_fails(tmp_path):
    addresses = {**PRIVATE_ADDRESSES, "aifpst.blob.core.windows.net": ["20.60.1.2"]}
    code, rows, _, connected = run(["--context", str(write_context(tmp_path))], addresses=addresses)
    assert rows["host.storage"][0] == "FAIL"
    assert "20.60.1.2" in rows["host.storage"][1]
    assert all(address != "20.60.1.2" for address, _ in connected)
    assert code == 1


def test_unreachable_private_endpoint_fails(tmp_path):
    _, rows, _, _ = run(["--context", str(write_context(tmp_path))], unreachable=("10.40.4.6",))
    assert rows["host.acr"][0] == "FAIL"


def test_serving_hostname_must_resolve_to_the_serving_ip(tmp_path):
    addresses = {**PRIVATE_ADDRESSES, HOST: ["10.40.3.9"]}
    _, rows, _, _ = run(["--context", str(write_context(tmp_path))], addresses=addresses)
    assert rows["dns.serving"][0] == "FAIL"


def test_aks_extensions_need_the_configuration_provider():
    providers = [{**entry, "state": "NotRegistered"} if entry["namespace"] == "Microsoft.KubernetesConfiguration" else entry
                 for entry in PROVIDERS]
    _, rows, _, _ = run(runner=Fake(respond("az provider list", value=providers)))
    assert rows["providers"][0] == "FAIL"
    assert "Microsoft.KubernetesConfiguration" in rows["providers"][1]


@pytest.mark.parametrize(
    "rule, detail",
    [
        (respond("az extension show", "k8s-extension", value="1.9.2\n"), "need 1.9.3"),
        (fail("az extension show", "k8s-extension", stderr="ERROR: The extension k8s-extension is not installed."),
         "az extension add --name k8s-extension"),
    ],
)
def test_k8s_extension_cli_must_manage_the_aks_extensions(rule, detail):
    _, rows, _, _ = run(runner=Fake(rule))
    assert rows["tools.k8s-extension"][0] == "FAIL"
    assert detail in rows["tools.k8s-extension"][1]


def test_helm_is_not_required():
    _, rows, _, _ = run()
    assert rows["tools.k8s-extension"] == ("PASS", "1.9.4")
    assert "tools.helm" not in rows


def test_docker_is_not_required():
    _, rows, _, _ = run()
    assert "tools.docker" not in rows


def test_missing_azure_cli_fails_and_leaves_azure_checks_unverified():
    code, rows, calls, _ = run(tools=("kubectl", "kubelogin"))
    assert rows["tools.az"][0] == "FAIL"
    assert rows["azure"][0] == "UNVERIFIED"
    assert [call for call in calls if call[0] == "az"] == []
    assert code == 1


def test_old_azure_cli_fails_but_still_runs_the_read_checks():
    _, rows, _, _ = run(runner=Fake(respond("az version", value={"azure-cli": "2.85.0"})))
    assert rows["tools.az"][0] == "FAIL"
    assert "2.86.0" in rows["tools.az"][1]
    assert rows["quota.standardDDSv5Family"][0] == "PASS"


def test_unbuildable_parameters_fail_before_azure_reads():
    runner = Fake(fail("az bicep build-params", stderr="Error BCP427: Environment variable AZURE_LOCATION"))
    code, rows, calls, _ = run(runner=runner)
    assert rows["params"][0] == "FAIL"
    assert "BCP427" in rows["params"][1]
    assert not any(call[:3] == ["az", "vm", "list-skus"] for call in calls)
    assert code == 1


def test_not_signed_in_fails_the_account_check():
    code, rows, calls, _ = run(runner=Fake(fail("az account show", stderr="ERROR: Please run 'az login'")))
    assert rows["account"][0] == "FAIL"
    assert rows["azure"][0] == "UNVERIFIED"
    assert not any(call[:3] == ["az", "vm", "list-skus"] for call in calls)
    assert code == 1


def test_wrapper_requires_a_resource_group_or_context():
    result = subprocess.run(["bash", str(ROOT / "scripts/preflight.sh")], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert "--resource-group" in result.stderr
