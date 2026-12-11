"""Live isolation checks on a deployed platform; see docs/guides/09-validation.md.

Spec checks: the AKS serving and data backends are not reachable from the public network, training cannot be
placed on the serving GPU pool, and training demand above the queue quota waits in the queue.

Run from the VNet-connected management host, signed in with az as a member of the AKS admin group. The public
network probe needs the opposite position: run it from a host outside the VNet with `-k public_network`; on the
management host it is skipped as not executed, because private DNS answers there. Nothing here uses a GPU: the
placement checks are server-side dry runs, and the over-quota RayJob asks for more GPUs than the queue has, so
Kueue never admits it. That RayJob is deleted afterwards.

With operatorIpRanges (the validation profile) run everything from a host inside those ranges. The settings check
then expects the AKS API and ACR public endpoints to be enabled but denied by default except for exactly those ranges,
Storage and Key Vault to be SecuredByPerimeter with an Enforced perimeter that admits exactly those ranges, and
Foundry to stay closed. The public probe still checks Foundry and the serving hostname; it cannot show the rules
rejecting others from an allowed address, so the settings checks carry that part. The Foundry probe needs a principal
with a Foundry data role (for example Cognitive Services User), because Foundry refuses a principal without one with
the same 401 it returns to the public network; without that role the probe is skipped as not executed.
"""

import base64
import ipaddress
import json
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

from samples.training.submit_values import job_values
from scripts import preflight
from scripts.render import render_manifest

ROOT = Path(__file__).resolve().parents[2]
TRAINING, SERVING, GATEWAY = "model-training", "model-serving", "platform-gateway"
GPU = "nvidia.com/gpu"
PLACEHOLDER_DIGEST = "sha256:" + "0" * 64
DATASET_REVISION = "viggo-000000000000"
QUEUE_WAIT_SECONDS = 180
SERVING_TOLERATION = {"key": "workload", "operator": "Equal", "value": "serving", "effect": "NoSchedule"}


def az(*args):
    result = subprocess.run(["az", *args, "--output", "json"], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"az {' '.join(args[:3])} failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def kubectl(context, *args, stdin=None):
    command = ["kubectl", "--context", context.aksName, *args]
    return subprocess.run(command, input=stdin, capture_output=True, text=True, check=False)


def kubectl_json(context, *args):
    result = kubectl(context, *args, "-o", "json")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def cluster(live_context):
    az("aks", "get-credentials", "--resource-group", live_context.resourceGroup, "--name", live_context.aksName,
       "--overwrite-existing")
    subprocess.run(["kubelogin", "convert-kubeconfig", "-l", "azurecli", "--context", live_context.aksName], check=True)
    return live_context


def training_job(context, run_id):
    image = f"{context.acrLoginServer}/live-isolation@{PLACEHOLDER_DIGEST}"
    values = job_values(context, image, DATASET_REVISION, run_id)
    (job,) = yaml.safe_load_all(render_manifest((ROOT / "samples/training/rayjob.yaml.tmpl").read_text(), values))
    return job


def gpu_workers(job):
    (group,) = job["spec"]["rayClusterSpec"]["workerGroupSpecs"]
    return group


def dry_run(context, manifest):
    return kubectl(context, "create", "--dry-run=server", "-f", "-", stdin=yaml.safe_dump(manifest))


def suffix():
    return uuid.uuid4().hex[:6]


# --- public network ---


def networks(rules, key="ipAddressOrRange"):
    """IP rules as sorted CIDR strings; Storage drops /32 and Key Vault may add it, so both forms compare equal."""
    return tuple(sorted(str(ipaddress.ip_network(rule.get(key) or rule["value"])) for rule in rules or ()))


def backend_settings(storage, vault, registry, foundry, aks):
    """The network and authentication settings from `az ... show` output that decide who reaches each backend."""
    storage_rules, registry_rules = storage["networkRuleSet"], registry["networkRuleSet"]
    acls = vault["properties"]["networkAcls"]
    access = aks["apiServerAccessProfile"]
    return {
        "storage.publicNetworkAccess": storage["publicNetworkAccess"],
        "storage.defaultAction": storage_rules["defaultAction"],
        "storage.bypass": storage_rules["bypass"],
        "storage.ipRules": networks(storage_rules.get("ipRules")),
        "storage.allowSharedKeyAccess": storage["allowSharedKeyAccess"],
        "storage.allowBlobPublicAccess": storage["allowBlobPublicAccess"],
        "keyVault.publicNetworkAccess": vault["properties"]["publicNetworkAccess"],
        "keyVault.defaultAction": acls["defaultAction"],
        "keyVault.bypass": acls["bypass"],
        "keyVault.ipRules": networks(acls.get("ipRules"), "value"),
        "acr.publicNetworkAccess": registry["publicNetworkAccess"],
        "acr.defaultAction": registry_rules["defaultAction"],
        "acr.ipRules": networks(registry_rules.get("ipRules")),
        "acr.exportPolicy": registry["policies"]["exportPolicy"]["status"],
        "acr.adminUserEnabled": registry["adminUserEnabled"],
        "foundry.publicNetworkAccess": foundry["properties"]["publicNetworkAccess"],
        "foundry.disableLocalAuth": foundry["properties"]["disableLocalAuth"],
        "aks.enablePrivateCluster": access["enablePrivateCluster"],
        "aks.enablePrivateClusterPublicFqdn": access.get("enablePrivateClusterPublicFqdn") is True,
        "aks.authorizedIpRanges": tuple(sorted(str(ipaddress.ip_network(item))
                                               for item in access.get("authorizedIpRanges") or ())),
        "aks.disableLocalAccounts": aks["disableLocalAccounts"],
    }


def expected_backend_settings(context):
    """Private profile: every backend closed to the internet. Operator profile: only operatorIpRanges get in.

    Storage and Key Vault admit operator ranges through a network security perimeter (SecuredByPerimeter) and carry no
    IP rules of their own; test_storage_and_key_vault_admit_only_the_profile_public_access checks the perimeter.
    """
    ranges = tuple(sorted(str(ipaddress.ip_network(item)) for item in context.operatorIpRanges))
    access = "Enabled" if ranges else "Disabled"
    perimeter_access = "SecuredByPerimeter" if ranges else "Disabled"
    return {
        "storage.publicNetworkAccess": perimeter_access,
        "storage.defaultAction": "Deny",
        "storage.bypass": "None",
        "storage.ipRules": (),
        "storage.allowSharedKeyAccess": False,
        "storage.allowBlobPublicAccess": False,
        "keyVault.publicNetworkAccess": perimeter_access,
        "keyVault.defaultAction": "Deny",
        "keyVault.bypass": "None",
        "keyVault.ipRules": (),
        "acr.publicNetworkAccess": access,
        "acr.defaultAction": "Deny",
        "acr.ipRules": ranges,
        # ACR can disable export only while public network access is disabled.
        "acr.exportPolicy": "enabled" if ranges else "disabled",
        "acr.adminUserEnabled": False,
        "foundry.publicNetworkAccess": "Disabled",
        "foundry.disableLocalAuth": True,
        "aks.enablePrivateCluster": not ranges,
        "aks.enablePrivateClusterPublicFqdn": False,
        "aks.authorizedIpRanges": ranges,
        "aks.disableLocalAccounts": True,
    }


def foundry_account(context):
    subdomain = urlsplit(context.foundryEndpoint).hostname.split(".", 1)[0]
    (foundry,) = [
        account
        for account in az("cognitiveservices", "account", "list", "-g", context.resourceGroup)
        if account["properties"].get("customSubDomainName") == subdomain
    ]
    return foundry


def test_backend_settings_turn_off_public_access(live_context):
    group = live_context.resourceGroup
    storage = az("storage", "account", "show", "-g", group, "-n", live_context.storageAccountName)
    vault = az("keyvault", "show", "-g", group, "-n", live_context.keyVaultName)
    registry = az("acr", "show", "-g", group, "-n", live_context.acrLoginServer.split(".", 1)[0])
    foundry = foundry_account(live_context)
    aks = az("aks", "show", "-g", group, "-n", live_context.aksName)
    assert backend_settings(storage, vault, registry, foundry, aks) == expected_backend_settings(live_context)


def test_storage_and_key_vault_admit_only_the_profile_public_access(live_context):
    report = preflight.Report()
    preflight.check_data_access(report, live_context, preflight.Azure(preflight.run))
    assert {check: status for check, status, _ in report.rows} == {
        "access.storage": "PASS", "access.keyvault": "PASS"}, report.rows


def addresses(host):
    try:
        return {ipaddress.ip_address(info[4][0]) for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}
    except socket.gaierror:
        return set()


def access_token(resource):
    return az("account", "get-access-token", "--resource", resource)["accessToken"]


def probe(url, resource=None, token=None):
    headers = {"x-ms-version": "2023-11-03"}
    if resource or token:
        headers["Authorization"] = f"Bearer {token or access_token(resource)}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - URL from the deployment
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.headers, error.read()


def public_probe_expectation(context):
    """Rejections by network rule, not by missing RBAC (AuthorizationPermissionMismatch) or missing auth (401).

    With operatorIpRanges this host is meant to be inside those ranges, so Storage, Key Vault and ACR admit it and
    only the serving hostname is probed here; the settings checks pin the IP and perimeter rules instead. Foundry has
    its own probe below.
    """
    expected = {"servingHostnamePublic": False}
    if not context.operatorIpRanges:
        expected = {"storage": (403, "AuthorizationFailure"), "keyVault": (403, "ForbiddenByConnection"),
                    "acr": 403, **expected}
    return expected


def test_public_network_cannot_reach_data_or_serving_backends(live_context):
    storage_host = f"{live_context.storageAccountName}.blob.core.windows.net"
    if any(address.is_private for address in addresses(storage_host)):
        pytest.skip("not executed: this host resolves private endpoints; run -k public_network outside the VNet")

    expected = public_probe_expectation(live_context)
    found = {}
    if "storage" in expected:
        status, headers, _ = probe(f"https://{storage_host}/?comp=list", "https://storage.azure.com/")
        found["storage"] = (status, headers.get("x-ms-error-code"))
        status, _, body = probe(f"https://{live_context.keyVaultName}.vault.azure.net/secrets?api-version=7.4",
                                "https://vault.azure.net")
        found["keyVault"] = (status, json.loads(body or b"{}").get("error", {}).get("innererror", {}).get("code"))
        found["acr"], _, _ = probe(f"https://{live_context.acrLoginServer}/v2/")
    serving = addresses(live_context.privateServingHostname)
    found["servingHostnamePublic"] = any(not address.is_private for address in serving)
    assert found == expected


FOUNDRY_RESOURCE = "https://cognitiveservices.azure.com"
# What a Foundry (AIServices) account returns to a public-network request when public access is disabled. Verified
# live: the same token and GET /models returned 200 through the private endpoint and this from the public network.
FOUNDRY_PUBLIC_REJECTION = (401, "PermissionDenied")
FOUNDRY_DATA_ACTIONS = {"*", "Microsoft.CognitiveServices/*"}


def grants_foundry_data_access(definitions):
    """Whether a role definition lets the probe principal call any Foundry data-plane operation.

    Foundry answers a principal without a data role with the same 401 PermissionDenied it uses for a public-network
    request, so the probe only shows a network rejection when the principal holds such a role (for example Cognitive
    Services User on the account). Narrower roles are not accepted, because the probe path's data action is not pinned.
    """
    return any(
        FOUNDRY_DATA_ACTIONS & set(permission.get("dataActions") or ())
        for definition in definitions
        for permission in definition["properties"]["permissions"]
    )


def token_object_id(token):
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["oid"]


def test_public_network_cannot_reach_foundry(live_context):
    host = urlsplit(live_context.foundryEndpoint).hostname
    if any(address.is_private for address in addresses(host)):
        pytest.skip("not executed: this host resolves private endpoints; run -k public_network outside the VNet")

    token = access_token(FOUNDRY_RESOURCE)
    assignments = az("role", "assignment", "list", "--assignee", token_object_id(token),
                     "--scope", foundry_account(live_context)["id"], "--include-inherited", "--include-groups")
    definitions = [az("rest", "--method", "get", "--uri",
                      f"https://management.azure.com{assignment['roleDefinitionId']}?api-version=2022-04-01")
                   for assignment in assignments]
    if not grants_foundry_data_access(definitions):
        pytest.skip("not executed: the probe principal has no Foundry data role, so a 401 would not show the network "
                    "rule; grant it Cognitive Services User on the Foundry account to run this probe")

    status, _, body = probe(f"{live_context.foundryEndpoint.rstrip('/')}/models", token=token)
    assert (status, json.loads(body or b"{}").get("error", {}).get("code")) == FOUNDRY_PUBLIC_REJECTION


def test_only_the_serving_gateway_has_a_load_balancer_address_and_it_is_private(cluster):
    services = kubectl_json(cluster, "get", "services", "-A")["items"]
    balanced = {
        f"{svc['metadata']['namespace']}/{svc['metadata']['name']}": {
            ingress.get("ip") for ingress in svc.get("status", {}).get("loadBalancer", {}).get("ingress") or []
        }
        for svc in services
        if svc["spec"]["type"] == "LoadBalancer"
    }
    assert [name for name in balanced if name.startswith(f"{GATEWAY}/")] == list(balanced), balanced
    assert {ip for ips in balanced.values() for ip in ips} == {cluster.privateServingIp}, balanced
    ray_exposed = [
        f"{svc['metadata']['namespace']}/{svc['metadata']['name']}"
        for svc in services
        if svc["metadata"]["namespace"] in (TRAINING, SERVING) and svc["spec"]["type"] in ("LoadBalancer", "NodePort")
    ]
    assert ray_exposed == []


# --- training placement ---


def test_unchanged_training_rayjob_passes_admission(cluster):
    result = dry_run(cluster, training_job(cluster, f"live-control-{suffix()}"))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("change", ["nodeSelector", "toleration"])
def test_training_rayjob_cannot_target_the_serving_pool(cluster, change):
    job = training_job(cluster, f"live-placement-{suffix()}")
    spec = gpu_workers(job)["template"]["spec"]
    if change == "nodeSelector":
        spec["nodeSelector"] = {"workload": "serving"}
    else:
        spec["tolerations"] = [SERVING_TOLERATION]
    result = dry_run(cluster, job)
    assert result.returncode != 0
    assert "ai-platform-rayjob-queue" in result.stderr, result.stderr


def test_training_pod_cannot_be_placed_on_the_serving_pool(cluster):
    image = f"{cluster.acrLoginServer}/live-isolation@{PLACEHOLDER_DIGEST}"
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": f"live-placement-{suffix()}", "namespace": TRAINING},
        "spec": {
            "nodeSelector": {"workload": "serving"},
            "tolerations": [SERVING_TOLERATION],
            "containers": [{"name": "probe", "image": image}],
        },
    }
    result = dry_run(cluster, pod)
    assert result.returncode != 0
    assert "ai-platform-pod-placement" in result.stderr, result.stderr


# --- queue quota ---


def gpu_quota(cluster_queue):
    return sum(
        int(resource["nominalQuota"])
        for group in cluster_queue["spec"]["resourceGroups"]
        for flavor in group["flavors"]
        for resource in flavor["resources"]
        if resource["name"] == GPU
    )


@pytest.fixture
def over_quota_job(cluster):
    run_id = f"live-over-quota-{suffix()}"
    quota = gpu_quota(kubectl_json(cluster, "get", "clusterqueue", "training"))
    job = training_job(cluster, run_id)
    group = gpu_workers(job)
    (per_worker,) = [
        int(container["resources"]["requests"][GPU])
        for container in group["template"]["spec"]["containers"]
        if GPU in container.get("resources", {}).get("requests", {})
    ]
    replicas = quota // per_worker + 1
    group.update(replicas=replicas, minReplicas=replicas, maxReplicas=replicas)
    created = kubectl(cluster, "-n", TRAINING, "create", "-f", "-", stdin=yaml.safe_dump(job))
    assert created.returncode == 0, created.stderr
    try:
        yield run_id
    finally:
        deleted = kubectl(cluster, "-n", TRAINING, "delete", "rayjob", run_id, "--ignore-not-found", "--wait=false")
        assert deleted.returncode == 0, f"live test RayJob {TRAINING}/{run_id} left behind: {deleted.stderr}"


def training_status(context, run_id):
    result = subprocess.run(
        [sys.executable, "-m", "scripts.status", run_id, "--context", context.aksName, "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


SHORTFALL = re.compile(r"pod set gpu-workers: [^;]*insufficient quota for \S+ in flavor training-gpu")


def worker_quota_shortfall(messages):
    """Whether Kueue reported the GPU workers exceeding the training-gpu flavor quota.

    Kueue names the first short resource it checks (cpu, memory or the GPU, in map order), and a requeue resumes at
    the next flavor, so the Workload condition can end on the head pod set's flavor mismatch instead. The Workload's
    Pending events keep every attempt's message.
    """
    return any(SHORTFALL.search(message) for message in messages)


def pending_messages(context, run_id):
    workloads = {
        workload["metadata"]["name"]
        for workload in kubectl_json(context, "-n", TRAINING, "get", "workloads")["items"]
        if any(owner["kind"] == "RayJob" and owner["name"] == run_id
               for owner in workload["metadata"].get("ownerReferences", []))
    }
    events = kubectl_json(context, "-n", TRAINING, "get", "events", "--field-selector", "involvedObject.kind=Workload")
    return [event["message"] for event in events["items"]
            if event["involvedObject"]["name"] in workloads and event["reason"] == "Pending"]


def test_training_above_the_queue_quota_waits_and_never_reaches_serving_gpus(cluster, over_quota_job):
    deadline = time.monotonic() + QUEUE_WAIT_SECONDS
    while True:
        report = training_status(cluster, over_quota_job)
        assert report["state"] == "queued", report
        messages = pending_messages(cluster, over_quota_job)
        if worker_quota_shortfall(messages):
            break
        if time.monotonic() > deadline:
            pytest.fail(f"Kueue did not report the GPU worker quota shortfall within {QUEUE_WAIT_SECONDS}s: "
                        f"{report}, Pending events: {messages}")
        time.sleep(5)

    assert kubectl_json(cluster, "-n", TRAINING, "get", "rayjob", over_quota_job)["spec"]["suspend"] is True
    pods = kubectl_json(cluster, "-n", TRAINING, "get", "pods")["items"]
    assert [pod["metadata"]["name"] for pod in pods if pod["metadata"]["name"].startswith(over_quota_job)] == []
    pools = {node["metadata"]["name"]: node["metadata"]["labels"].get("workload")
             for node in kubectl_json(cluster, "get", "nodes")["items"]}
    on_serving = [pod["metadata"]["name"] for pod in pods if pools.get(pod["spec"].get("nodeName")) == "serving"]
    assert on_serving == []
