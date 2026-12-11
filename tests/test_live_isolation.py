"""The live isolation checks expect the network state each deployment profile creates; see tests/live/test_isolation.py."""

import json

import pytest

from scripts.lib.context import load_context
from tests.live.test_isolation import (
    backend_settings,
    expected_backend_settings,
    grants_foundry_data_access,
    public_probe_expectation,
    worker_quota_shortfall,
)
from tests.test_context import outputs

OPERATOR = ["20.30.40.50/32", "20.31.0.0/16"]


def context(tmp_path, **values):
    data = outputs()
    for name, value in values.items():
        data[name]["value"] = value
    path = tmp_path / "deployment.json"
    path.write_text(json.dumps(data))
    return load_context(path)


def documents(ranges, *, storage_action="Deny", extra_rule=None):
    """az show output for a deployment with these operator ranges, in each CLI's own shape."""
    private = not ranges
    access = "Disabled" if private else "Enabled"
    # Storage and Key Vault admit operator ranges through the perimeter, not through their own IP rules.
    perimeter_access = "Disabled" if private else "SecuredByPerimeter"
    storage_rules = [{"action": "Allow", "ipAddressOrRange": extra_rule}] if extra_rule else []
    storage = {"publicNetworkAccess": perimeter_access, "allowSharedKeyAccess": False, "allowBlobPublicAccess": False,
               "networkRuleSet": {"defaultAction": storage_action, "bypass": "None", "ipRules": storage_rules}}
    vault = {"properties": {"publicNetworkAccess": perimeter_access, "networkAcls": {
        "defaultAction": "Deny", "bypass": "None", "ipRules": []}}}
    registry = {"publicNetworkAccess": access, "adminUserEnabled": False,
                "networkRuleSet": {"defaultAction": "Deny",
                                   "ipRules": [{"action": "Allow", "ipAddressOrRange": item} for item in ranges]},
                "policies": {"exportPolicy": {"status": "disabled" if private else "enabled"}}}
    foundry = {"properties": {"publicNetworkAccess": "Disabled", "disableLocalAuth": True}}
    profile = ({"enablePrivateCluster": True, "enablePrivateClusterPublicFqdn": False, "authorizedIpRanges": None}
               if private else {"enablePrivateCluster": False, "authorizedIpRanges": list(ranges)})
    aks = {"apiServerAccessProfile": profile, "disableLocalAccounts": True}
    return storage, vault, registry, foundry, aks


@pytest.mark.parametrize("ranges", [[], OPERATOR])
def test_each_profile_matches_the_state_it_deploys(tmp_path, ranges):
    found = backend_settings(*documents(ranges))
    assert found == expected_backend_settings(context(tmp_path, operatorIpRanges=ranges))


def test_private_profile_still_expects_every_backend_closed(tmp_path):
    expected = expected_backend_settings(context(tmp_path))
    assert {key: value for key, value in expected.items() if key.endswith(("publicNetworkAccess", "PrivateCluster"))} == {
        "storage.publicNetworkAccess": "Disabled", "keyVault.publicNetworkAccess": "Disabled",
        "acr.publicNetworkAccess": "Disabled", "foundry.publicNetworkAccess": "Disabled",
        "aks.enablePrivateCluster": True}


@pytest.mark.parametrize("change", [{"storage_action": "Allow"}, {"extra_rule": "20.99.0.0/16"}])
def test_operator_profile_rejects_an_open_default_or_an_unlisted_range(tmp_path, change):
    found = backend_settings(*documents(OPERATOR, **change))
    assert found != expected_backend_settings(context(tmp_path, operatorIpRanges=OPERATOR))


def test_operator_profile_rejects_a_public_foundry_or_private_cluster_settings(tmp_path):
    storage, vault, registry, foundry, aks = documents(OPERATOR)
    foundry["properties"]["publicNetworkAccess"] = "Enabled"
    expected = expected_backend_settings(context(tmp_path, operatorIpRanges=OPERATOR))
    assert backend_settings(storage, vault, registry, foundry, aks) != expected
    assert backend_settings(*documents([])) != expected


def test_public_probe_drops_only_the_endpoints_the_operator_is_allowed_to_reach(tmp_path):
    private = public_probe_expectation(context(tmp_path))
    operator = public_probe_expectation(context(tmp_path, operatorIpRanges=OPERATOR))
    assert private == {"storage": (403, "AuthorizationFailure"), "keyVault": (403, "ForbiddenByConnection"),
                       "acr": 403, "servingHostnamePublic": False}
    assert operator == {"servingHostnamePublic": False}


def role(*data_actions):
    return {"properties": {"permissions": [{"actions": [], "dataActions": list(data_actions)}]}}


@pytest.mark.parametrize(("definitions", "granted"), [
    ([role("Microsoft.CognitiveServices/*")], True),
    ([role(), role("*")], True),
    ([role()], False),
    ([role("Microsoft.CognitiveServices/accounts/OpenAI/*/read")], False),
    ([], False),
])
def test_foundry_probe_needs_a_data_role_so_only_the_network_can_refuse_it(definitions, granted):
    assert grants_foundry_data_access(definitions) is granted


@pytest.mark.parametrize(("messages", "reported"), [
    (["couldn't assign flavors to pod set gpu-workers: flavor training-cpu doesn't match node affinity, insufficient "
      "quota for nvidia.com/gpu in flavor training-gpu, previously considered podsets requests (0) + current podset "
      "request (3) > maximum capacity (2)"], True),
    (["couldn't assign flavors to pod set head: flavor training-gpu doesn't match node affinity",
      "couldn't assign flavors to pod set gpu-workers: flavor training-cpu doesn't match node affinity, insufficient "
      "quota for memory in flavor training-gpu, previously considered podsets requests (0) + current podset request "
      "(540Gi) > maximum capacity (360Gi)"], True),
    (["couldn't assign flavors to pod set head: flavor training-gpu doesn't match node affinity"], False),
    (["couldn't assign flavors to pod set head: insufficient quota for cpu in flavor training-gpu; couldn't assign "
      "flavors to pod set gpu-workers: flavor training-cpu doesn't match node affinity"], False),
    ([], False),
])
def test_queue_wait_is_read_from_the_gpu_worker_quota_shortfall(messages, reported):
    assert worker_quota_shortfall(messages) is reported
