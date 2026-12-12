import json
import os
import re
import subprocess
from dataclasses import fields
from functools import cache
from pathlib import Path

import pytest

from scripts.lib.context import DeploymentContext
from scripts.lib.network import validate_network

ROOT = Path(__file__).resolve().parents[1]
AKS_CLUSTER_USER_ROLE = "4abbcc35-e782-43d8-92c5-2d3f1bd2253f"


@cache
def compiled():
    result = subprocess.run(
        ["az", "bicep", "build", "--file", str(ROOT / "infra/main.bicep"), "--stdout"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def resources(template):
    items = template.get("resources", [])
    # ARM languageVersion 2.0 stores resources by symbolic name.
    if isinstance(items, dict):
        items = items.values()
    for resource in items:
        if resource.get("existing"):
            continue
        yield resource
        nested = resource.get("properties", {}).get("template")
        if nested:
            yield from resources(nested)


PRIVATE_UNLESS_OPERATOR_RANGES = "[if(empty(parameters('allowedIpRanges')), 'Disabled', 'Enabled')]"
PERIMETER_UNLESS_PRIVATE = "[if(empty(parameters('allowedIpRanges')), 'Disabled', 'SecuredByPerimeter')]"


def test_private_data_access_defaults():
    by_type = {resource["type"]: resource for resource in resources(compiled())}
    assert by_type["Microsoft.CognitiveServices/accounts"]["properties"]["publicNetworkAccess"] == "Disabled"
    # Operator ranges are an opt-in for validation from a workstation; the default empty list keeps them private.
    assert by_type["Microsoft.ContainerRegistry/registries"]["properties"]["publicNetworkAccess"] == PRIVATE_UNLESS_OPERATOR_RANGES
    for resource_type in ("Microsoft.Storage/storageAccounts", "Microsoft.KeyVault/vaults"):
        assert by_type[resource_type]["properties"]["publicNetworkAccess"] == PERIMETER_UNLESS_PRIVATE
    assert compiled()["parameters"]["operatorIpRanges"]["defaultValue"] == []
    for name in ("storage", "acr", "keyvault"):
        assert deployment(name)["properties"]["parameters"]["allowedIpRanges"] == {"value": "[parameters('operatorIpRanges')]"}
    storage = by_type["Microsoft.Storage/storageAccounts"]["properties"]
    assert storage["allowSharedKeyAccess"] is False
    assert storage["allowBlobPublicAccess"] is False
    assert by_type["Microsoft.ContainerRegistry/registries"]["properties"]["adminUserEnabled"] is False
    vault = by_type["Microsoft.KeyVault/vaults"]["properties"]
    assert vault["enablePurgeProtection"] is True
    assert vault["enableRbacAuthorization"] is True


def test_serving_record_rejects_ip_outside_aks_subnet():
    template = next(
        item["properties"]["template"]
        for item in resources(compiled())
        if any(
            nested["type"] == "Microsoft.Network/privateDnsZones/A"
            for nested in resources(item.get("properties", {}).get("template", {}))
        )
    )
    record = next(
        resource
        for resource in resources(template)
        if resource["type"] == "Microsoft.Network/privateDnsZones/A"
    )
    address = record["properties"]["aRecords"][0]["ipv4Address"]
    if address.startswith("[variables('"):
        address = template["variables"][address.removeprefix("[variables('").removesuffix("')]")]
    assert "parseCidr(" in json.dumps(template["variables"])
    assert "fail('privateServingIp" in address


def test_templates_do_not_redeclare_deployed_resources_as_existing():
    # ARM rejects a symbolic-name template whose existing reference resolves to the same resource as a deployed one
    # ("defined multiple times"); what-if does not report it, only the deployment does.
    templates = [compiled()] + [
        resource["properties"]["template"]
        for resource in resources(compiled())
        if resource["type"] == "Microsoft.Resources/deployments"
    ]
    for template in templates:
        items = template.get("resources", [])
        items = list(items.values() if isinstance(items, dict) else items)
        deployed = {item["type"] for item in items if not item.get("existing")}
        assert not [item["type"] for item in items if item.get("existing") and item["type"] in deployed]


def test_no_credentials_in_outputs():
    template = compiled()
    templates = [template] + [
        resource["properties"]["template"]
        for resource in resources(template)
        if resource["type"] == "Microsoft.Resources/deployments"
    ]
    for item in templates:
        serialized = json.dumps(item.get("outputs", {})).lower()
        for forbidden in ("listkeys(", "listsecrets(", "instrumentationkey", "connectionstring"):
            assert forbidden not in serialized
    assert template["parameters"]["enableGpu"]["defaultValue"] is False
    assert template["parameters"]["deployFoundryModel"]["defaultValue"] is False


def deployment(name):
    return next(
        resource
        for resource in resources(compiled())
        if resource["type"] == "Microsoft.Resources/deployments" and resource["name"] == name
    )


def module(name):
    return deployment(name)["properties"]["template"]


def of_type(template, resource_type):
    return [resource for resource in resources(template) if resource["type"] == resource_type]


def literal(template, value):
    """Resolves Bicep variables that ARM emits as expressions inside a module template."""
    if isinstance(value, str):
        for name, item in template.get("variables", {}).items():
            reference = f"variables('{name}')"
            if value == f"[{reference}]":
                return item
            if isinstance(item, str):
                value = value.replace(reference, f"'{item}'")
    return value


def test_aks_cluster_is_private_and_entra_only():
    aks = module("aks")
    (cluster,) = of_type(aks, "Microsoft.ContainerService/managedClusters")
    properties = cluster["properties"]
    assert properties["apiServerAccessProfile"] == (
        "[if(empty(parameters('authorizedIpRanges')), variables('privateApiServer'), variables('operatorApiServer'))]"
    )
    assert aks["variables"]["privateApiServer"] == {
        "enablePrivateCluster": True,
        "enablePrivateClusterPublicFQDN": False,
        "privateDNSZone": "system",
    }
    # Authorized IP ranges can't be combined with a private cluster, so operator ranges select a public API server.
    assert aks["variables"]["operatorApiServer"] == {
        "enablePrivateCluster": False,
        "authorizedIPRanges": "[parameters('authorizedIpRanges')]",
    }
    assert deployment("aks")["properties"]["parameters"]["authorizedIpRanges"] == {"value": "[parameters('operatorIpRanges')]"}
    assert cluster["sku"]["tier"] == "[parameters('tier')]"
    tier = compiled()["parameters"]["aksTier"]
    assert (tier["defaultValue"], tier["allowedValues"]) == ("Standard", ["Free", "Standard"])
    assert properties["disableLocalAccounts"] is True
    assert properties["aadProfile"]["managed"] is True
    assert properties["aadProfile"]["enableAzureRBAC"] is True
    assert properties["oidcIssuerProfile"]["enabled"] is True
    assert properties["securityProfile"]["workloadIdentity"]["enabled"] is True
    network = properties["networkProfile"]
    assert (network["networkPlugin"], network["networkPluginMode"], network["networkDataplane"], network["networkPolicy"]) == (
        "azure",
        "overlay",
        "cilium",
        "cilium",
    )
    (system,) = properties["agentPoolProfiles"]
    assert system["mode"] == "System"
    assert system["nodeTaints"] == ["CriticalAddonsOnly=true:NoSchedule"]
    assert system["count"] == system["minCount"] == "[parameters('systemMinCount')]"
    assert system["maxCount"] == 3
    minimum = compiled()["parameters"]["systemMinCount"]
    assert (minimum["defaultValue"], minimum["minValue"], minimum["maxValue"]) == (2, 1, 3)

    user_role_grants = [
        item
        for item in of_type(aks, "Microsoft.Authorization/roleAssignments")
        if AKS_CLUSTER_USER_ROLE in literal(aks, item["properties"]["roleDefinitionId"])
    ]
    assert {item["properties"]["principalType"] for item in user_role_grants} == {"Group"}
    principals = json.dumps([item["properties"]["principalId"] for item in user_role_grants])
    assert "parameters('adminGroupObjectId')" in principals
    assert "parameters('modelDeveloperGroupObjectId')" in principals


def test_node_pools_isolate_training_and_serving():
    aks = module("aks")
    pools = {
        pool["properties"]["nodeLabels"]["workload"]: pool
        for pool in of_type(aks, "Microsoft.ContainerService/managedClusters/agentPools")
    }
    assert set(pools) == {"cpu", "training", "serving"}
    assert "nodeTaints" not in pools["cpu"]["properties"]
    assert "condition" not in pools["cpu"]
    for workload in ("training", "serving"):
        pool = pools[workload]
        assert "enableGpu" in pool["condition"]
        assert pool["properties"]["nodeTaints"] == [f"workload={workload}:NoSchedule"]
        assert literal(aks, pool["properties"]["gpuProfile"]) == {"driver": "Install", "nvidia": {"managementMode": "Managed"}}
        # AKS rejects maxUnavailable on Spot pools and has no surge nodes for them, so only regular pools set it.
        assert pool["properties"]["upgradeSettings"] == "[if(equals(parameters('gpuPriority'), 'Spot'), null(), variables('gpuUpgrade'))]"
        assert pool["properties"]["enableAutoScaling"] is True
        # Evicted Spot nodes are deleted, so they never hold quota; -1 caps the price at the regular rate.
        assert pool["properties"]["scaleSetPriority"] == "[parameters('gpuPriority')]"
        assert pool["properties"]["scaleSetEvictionPolicy"] == "[if(equals(parameters('gpuPriority'), 'Spot'), 'Delete', null())]"
        assert pool["properties"]["spotMaxPrice"] == "[if(equals(parameters('gpuPriority'), 'Spot'), -1, null())]"
    assert aks["variables"]["gpuUpgrade"] == {"maxSurge": "0", "maxUnavailable": "1"}
    assert pools["training"]["properties"]["minCount"] == 0
    assert pools["serving"]["properties"]["count"] == pools["serving"]["properties"]["minCount"] == "[parameters('serveMinCount')]"
    parameters = compiled()["parameters"]
    assert (parameters["gpuPriority"]["defaultValue"], parameters["gpuPriority"]["allowedValues"]) == ("Regular", ["Regular", "Spot"])
    assert (parameters["serveMinCount"]["defaultValue"], parameters["serveMinCount"]["minValue"]) == (1, 0)


def test_kuberay_and_kueue_are_aks_managed_extensions():
    aks = module("aks")
    extensions = {
        item["properties"]["extensionType"]: item
        for item in of_type(aks, "Microsoft.KubernetesConfiguration/extensions")
    }
    assert set(extensions) == {"microsoft.kuberay", "microsoft.kueue"}
    for extension_type, (name, namespace) in {
        "microsoft.kuberay": ("kuberay", "kuberay-system"),
        "microsoft.kueue": ("aks-kueue", "kueue-system"),
    }.items():
        extension = extensions[extension_type]
        properties = extension["properties"]
        assert extension["name"] == name
        assert "Microsoft.ContainerService/managedClusters" in extension["scope"]
        assert properties["releaseTrain"] == "preview"
        assert properties["scope"] == {"cluster": {"releaseNamespace": namespace}}
        # Minor upgrades are automatic, so a pinned version would be overwritten.
        assert properties["autoUpgradeMinorVersion"] is True
        assert "version" not in properties
    # Managed Kueue builds flavors from user nodes and Kueue manages Ray workloads, so it follows the pools and KubeRay.
    # ARM drops dependencies on skipped conditional pools, so each pool is listed and the CPU pool still orders a CPU-only deployment.
    for extension_type in extensions:
        for pool in ("cpupool", "trainpool", "servepool"):
            assert any(f"'{pool}')" in item for item in extensions[extension_type]["dependsOn"]), (extension_type, pool)
    assert any("'kuberay')" in item for item in extensions["microsoft.kueue"]["dependsOn"])
    assert compiled()["parameters"]["kubernetesVersion"]["metadata"]["description"].endswith("Must be 1.34 or later for the managed KubeRay and Kueue extensions.")


EACH_RANGE = "parameters('allowedIpRanges')[copyIndex('ipRules')]"


def ip_rule(acls):
    (copy,) = acls["copy"]
    assert (copy["name"], copy["count"]) == ("ipRules", "[length(parameters('allowedIpRanges'))]")
    return copy["input"]


def test_operator_ranges_reach_key_vault_and_storage_only_through_an_enforced_perimeter():
    # A tenant policy can rewrite publicNetworkAccess Enabled to Disabled but exempts SecuredByPerimeter. The perimeter
    # rules then replace the resource firewall, so the resources carry no IP rules of their own.
    for name, resource_type in (("storage", "Microsoft.Storage/storageAccounts"), ("keyvault", "Microsoft.KeyVault/vaults")):
        (resource,) = of_type(module(name), resource_type)
        acls = resource["properties"]["networkAcls"]
        assert (acls["defaultAction"], acls["bypass"], acls["ipRules"], acls["virtualNetworkRules"]) == (
            "Deny", "None", [], [])

    perimeter = deployment("perimeter")
    assert perimeter["condition"] == "[not(empty(parameters('operatorIpRanges')))]"
    assert {key: value["value"] for key, value in perimeter["properties"]["parameters"].items()
            if key in ("allowedIpRanges", "resourceIds")} == {
        "allowedIpRanges": "[parameters('operatorIpRanges')]",
        "resourceIds": ["[reference('storage').outputs.id.value]", "[reference('keyVault').outputs.id.value]"],
    }
    template = module("perimeter")
    (rule,) = of_type(template, "Microsoft.Network/networkSecurityPerimeters/profiles/accessRules")
    assert rule["properties"] == {"direction": "Inbound", "addressPrefixes": "[parameters('allowedIpRanges')]"}
    (association,) = of_type(template, "Microsoft.Network/networkSecurityPerimeters/resourceAssociations")
    assert association["copy"]["count"] == "[length(parameters('resourceIds'))]"
    properties = association["properties"]
    assert (properties["accessMode"], properties["privateLinkResource"]) == (
        "Enforced", {"id": "[parameters('resourceIds')[copyIndex()]]"})


def test_operator_ranges_open_the_registry_only_to_the_listed_addresses():
    (registry,) = of_type(module("acr"), "Microsoft.ContainerRegistry/registries")
    properties = registry["properties"]
    assert properties["networkRuleBypassOptions"] == "None"
    assert properties["networkRuleSet"]["defaultAction"] == "Deny"
    assert ip_rule(properties["networkRuleSet"]) == {"action": "Allow", "value": f"[{EACH_RANGE}]"}
    # ACR can disable artifact export only while public network access is disabled.
    assert properties["policies"]["exportPolicy"]["status"] == "[if(empty(parameters('allowedIpRanges')), 'disabled', 'enabled')]"


def test_federated_subjects_match_service_accounts():
    federation = module("federation")
    credentials = of_type(federation, "Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials")
    assert {item["properties"]["subject"] for item in credentials} == {
        "system:serviceaccount:model-training:train-workload",
        "system:serviceaccount:model-serving:serve-workload",
        "system:serviceaccount:platform-gateway:gateway-tls",
    }
    assert all(literal(federation, item["properties"]["audiences"]) == ["api://AzureADTokenExchange"] for item in credentials)


def test_outputs_cover_deployment_context():
    assert {field.name for field in fields(DeploymentContext)} <= set(compiled()["outputs"])


def test_app_routing_creates_no_public_nginx_controller():
    (cluster,) = of_type(module("aks"), "Microsoft.ContainerService/managedClusters")
    routing = cluster["properties"]["ingressProfile"]["webAppRouting"]
    assert routing["enabled"] is True
    # Without this the add-on creates a default NGINX controller behind a public load balancer.
    assert routing["nginx"] == {"defaultIngressControllerType": "None"}
    assert routing["gatewayAPIImplementations"]["appRoutingIstio"]["mode"] == "Enabled"


def test_private_serving_ip_accepts_only_apim():
    network = module("network")
    nsg = next(item for item in of_type(network, "Microsoft.Network/networkSecurityGroups") if "-aks-nsg" in item["name"])
    rules = {rule["name"]: rule["properties"] for rule in nsg["properties"]["securityRules"]}
    assert set(rules) == {"AllowApimToPrivateServing", "DenyVnetToPrivateServing"}
    allow, deny = rules["AllowApimToPrivateServing"], rules["DenyVnetToPrivateServing"]
    assert (allow["direction"], allow["access"], allow["protocol"], allow["destinationPortRange"]) == (
        "Inbound",
        "Allow",
        "Tcp",
        "443",
    )
    assert allow["sourceAddressPrefix"] == "[parameters('apimSubnetPrefix')]"
    assert (deny["direction"], deny["access"], deny["protocol"], deny["destinationPortRange"], deny["sourceAddressPrefix"]) == (
        "Inbound",
        "Deny",
        "*",
        "*",
        "VirtualNetwork",
    )
    assert "ServingIp" in allow["destinationAddressPrefix"]
    assert allow["destinationAddressPrefix"] == deny["destinationAddressPrefix"]
    assert allow["priority"] < deny["priority"]


def child_name(resource):
    return re.findall(r"'([^']*)'", resource["name"])[-1]


def test_model_api_requires_a_subscription_and_has_no_default_backend():
    apim = module("apim")
    (api,) = of_type(apim, "Microsoft.ApiManagement/service/apis")
    assert child_name(api) == "model-api"
    properties = api["properties"]
    assert properties["subscriptionRequired"] is True
    assert properties["protocols"] == ["https"]
    assert properties["path"] == "ai"
    assert "serviceUrl" not in properties
    assert properties["format"] == "openapi"
    assert literal(apim, properties["value"]) == (ROOT / "platform/apim/openapi.yaml").read_text()
    # The policy is rendered from the model catalog; a Bicep redeploy must not reset what was published.
    assert of_type(apim, "Microsoft.ApiManagement/service/apis/policies") == []


def test_model_product_requires_approved_subscriptions():
    apim = module("apim")
    (product,) = of_type(apim, "Microsoft.ApiManagement/service/products")
    properties = product["properties"]
    assert (properties["subscriptionRequired"], properties["approvalRequired"]) == (True, True)
    # A redeploy keeps the published state only if the operator input carries it, not a manual portal toggle.
    assert properties["state"] == "[if(parameters('modelApiProductPublished'), 'published', 'notPublished')]"
    assert compiled()["parameters"]["modelApiProductPublished"]["defaultValue"] is False
    (link,) = of_type(apim, "Microsoft.ApiManagement/service/products/apis")
    assert child_name(link) == "model-api"


def test_portal_shows_the_model_product_only_to_signed_in_developers():
    apim = module("apim")
    (group,) = of_type(apim, "Microsoft.ApiManagement/service/products/groups")
    assert child_name(group) == "developers"
    # StandardV2 rejects the legacy portalsettings API (MethodNotAllowedInPricingTier).
    assert of_type(apim, "Microsoft.ApiManagement/service/portalsettings") == []
    (config,) = of_type(apim, "Microsoft.ApiManagement/service/portalconfigs")
    assert child_name(config) == "default"
    # PUT replaces the whole portal configuration, so every other setting is pinned to the service default.
    assert config["properties"] == {
        "enableBasicAuth": False,
        "signin": {"require": True},
        "signup": {"termsOfService": {"requireConsent": False}},
        "delegation": {"delegateRegistration": False, "delegateSubscription": False},
        "cors": {"allowedOrigins": []},
        "csp": {"mode": "disabled", "allowedSources": [], "reportUri": []},
    }


def test_test_console_authorization_server_is_an_operator_input():
    apim = module("apim")
    (api,) = of_type(apim, "Microsoft.ApiManagement/service/apis")
    settings = api["properties"]["authenticationSettings"]
    assert settings.startswith("[if(empty(parameters('testConsoleAuthorizationServer')), null(),")
    assert "'oAuth2AuthenticationSettings'" in settings
    assert "'authorizationServerId', parameters('testConsoleAuthorizationServer')" in settings
    assert compiled()["parameters"]["testConsoleAuthorizationServer"]["defaultValue"] == ""


def test_model_backends_keep_tls_validation():
    apim = module("apim")
    backends = {child_name(item): item["properties"] for item in of_type(apim, "Microsoft.ApiManagement/service/backends")}
    assert set(backends) == {"foundry", "aks"}
    assert {item["protocol"] for item in backends.values()} == {"http"}
    assert backends["foundry"]["tls"] == {"validateCertificateChain": True, "validateCertificateName": True}
    assert "openai.azure.com/openai/v1'" in backends["foundry"]["url"]
    aks_tls = backends["aks"]["tls"]
    for flag in ("'validateCertificateChain', true()", "'validateCertificateName', true()", "'serverX509Names'"):
        assert flag in aks_tls
    assert "false()" not in aks_tls
    assert "parameters('privateServingHostname')" in backends["aks"]["url"]
    assert "/v1'" in backends["aks"]["url"]
    assert "credentials" not in backends["aks"]
    assert "credentials" not in backends["foundry"]


def test_apim_identity_gets_the_foundry_inference_role():
    apim = module("apim")
    grants = [
        item
        for item in of_type(apim, "Microsoft.Authorization/roleAssignments")
        if "5e0bd9bd-7b93-4f28-af87-19fc36ad61bd" in literal(apim, item["properties"]["roleDefinitionId"])
    ]
    (grant,) = grants
    role = literal(apim, grant["properties"]["roleDefinitionId"])
    # Cognitive Services OpenAI User only covers OpenAI models; other Foundry models need Cognitive Services User.
    assert "a97b65f3-24c7-4388-baec-2e87135dc908" in role
    assert "parameters('foundryModelFormat')" in role
    assert grant["properties"]["principalType"] == "ServicePrincipal"
    assert "foundryAccountName" in grant["scope"]


def test_model_api_diagnostics_exclude_bodies_and_llm_messages():
    apim = module("apim")
    (diagnostic,) = of_type(apim, "Microsoft.ApiManagement/service/apis/diagnostics")
    properties = diagnostic["properties"]
    for side in ("frontend", "backend"):
        for direction in ("request", "response"):
            assert properties[side][direction] == {"headers": [], "body": {"bytes": 0}}
    assert properties["largeLanguageModel"] == {"logs": "disabled"}


def test_rate_limit_is_an_operator_input():
    apim = module("apim")
    (named,) = of_type(apim, "Microsoft.ApiManagement/service/namedValues")
    assert child_name(named) == "model-api-calls-per-minute"
    assert named["properties"]["secret"] is False
    parameter = compiled()["parameters"]["modelApiCallsPerMinute"]
    assert (parameter["defaultValue"], parameter["minValue"]) == (60, 1)


EXAMPLE_ENV = {
    "AZURE_LOCATION": "eastus2",
    "PRIVATE_SERVING_HOSTNAME": "models.serving.example.internal",
    "APIM_PUBLISHER_EMAIL": "platform@example.com",
    "AKS_ADMIN_GROUP_OBJECT_ID": "00000000-0000-0000-0000-000000000001",
    "MODEL_DEVELOPER_GROUP_OBJECT_ID": "00000000-0000-0000-0000-000000000002",
}
VALIDATION_ENV = {
    **EXAMPLE_ENV,
    "OPERATOR_IP_RANGES": "203.0.113.10/32,198.51.100.0/28",
    "FOUNDRY_DEPLOYMENT_NAME": "chat",
    "FOUNDRY_MODEL_NAME": "gpt-4.1-mini",
    "FOUNDRY_MODEL_VERSION": "2025-04-14",
    "FOUNDRY_DEPLOYMENT_SKU": "GlobalStandard",
    "FOUNDRY_DEPLOYMENT_CAPACITY": "10",
}


def parameter_file_inputs():
    text = "".join(path.read_text() for path in (ROOT / "infra/parameters").glob("*.bicepparam"))
    return set(re.findall(r"readEnvironmentVariable\('([A-Z0-9_]+)'", text))


def built_parameters(file_name, env):
    inherited = {key: value for key, value in os.environ.items() if key not in parameter_file_inputs()}
    result = subprocess.run(
        ["az", "bicep", "build-params", "--file", str(ROOT / "infra/parameters" / file_name), "--stdout"],
        capture_output=True,
        text=True,
        check=False,
        env={**inherited, **env},
    )
    assert result.returncode == 0, result.stderr
    supplied = json.loads(json.loads(result.stdout)["parametersJson"])["parameters"]
    defaults = {name: spec.get("defaultValue") for name, spec in compiled()["parameters"].items()}
    return {**defaults, **{name: item["value"] for name, item in supplied.items()}}


@pytest.mark.parametrize(("file_name", "env"), [("example.bicepparam", EXAMPLE_ENV), ("validation-spot.bicepparam", VALIDATION_ENV)])
def test_parameter_files_pass_network_validation(file_name, env):
    values = built_parameters(file_name, env)
    validate_network({key: value for key, value in values.items() if isinstance(value, str)})


def test_validation_profile_reads_every_operator_range():
    values = built_parameters("validation-spot.bicepparam", VALIDATION_ENV)
    assert values["operatorIpRanges"] == ["203.0.113.10/32", "198.51.100.0/28"]
    assert built_parameters("example.bicepparam", EXAMPLE_ENV)["operatorIpRanges"] == []


@pytest.mark.parametrize(("file_name", "env"), [("example.bicepparam", EXAMPLE_ENV), ("validation-spot.bicepparam", VALIDATION_ENV)])
def test_parameter_files_read_the_developer_portal_inputs(file_name, env, monkeypatch):
    # scripts/validate.sh runs in the operator shell, which exports the real deployment inputs.
    monkeypatch.setenv("MODEL_API_PRODUCT_PUBLISHED", "true")
    monkeypatch.setenv("TEST_CONSOLE_AUTHORIZATION_SERVER", "operator-shell-server")
    portal = {"MODEL_API_PRODUCT_PUBLISHED": "true", "TEST_CONSOLE_AUTHORIZATION_SERVER": "ai-platform-entra"}
    values = built_parameters(file_name, {**env, **portal})
    assert (values["modelApiProductPublished"], values["testConsoleAuthorizationServer"]) == (True, "ai-platform-entra")
    defaults = built_parameters(file_name, env)
    assert (defaults["modelApiProductPublished"], defaults["testConsoleAuthorizationServer"]) == (False, "")


def by_name_fragment(items, fragment):
    (match,) = [item for item in items if fragment in json.dumps(item["name"])]
    return match


def test_monitoring_routes_prometheus_to_a_workspace_and_container_logs_to_log_analytics():
    monitoring = module("monitoring")
    (account,) = of_type(monitoring, "Microsoft.Monitor/accounts")
    (endpoint,) = of_type(monitoring, "Microsoft.Insights/dataCollectionEndpoints")
    rules = of_type(monitoring, "Microsoft.Insights/dataCollectionRules")
    assert len(rules) == 2
    prometheus = next(rule for rule in rules if "prometheusForwarder" in rule["properties"].get("dataSources", {}))
    forwarder = prometheus["properties"]["dataSources"]["prometheusForwarder"]
    assert [source["streams"] for source in forwarder] == [["Microsoft-PrometheusMetrics"]]
    (target,) = prometheus["properties"]["destinations"]["monitoringAccounts"]
    assert "Microsoft.Monitor/accounts" in target["accountResourceId"]
    assert "Microsoft.Insights/dataCollectionEndpoints" in prometheus["properties"]["dataCollectionEndpointId"]
    assert account["properties"]["publicNetworkAccess"] == "Enabled"
    assert endpoint["properties"]["networkAcls"]["publicNetworkAccess"] == "Enabled"

    containers = next(rule for rule in rules if rule is not prometheus)
    (extension,) = containers["properties"]["dataSources"]["extensions"]
    assert extension["extensionName"] == "ContainerInsights"
    streams = literal(monitoring, extension["streams"])
    # The documented "Logs and events" preset for clusters that also send metrics to managed Prometheus.
    assert set(streams) == {"Microsoft-ContainerLogV2", "Microsoft-KubeEvents", "Microsoft-KubePodInventory"}
    assert extension["extensionSettings"]["dataCollectionSettings"]["enableContainerLogV2"] is True
    (flow,) = containers["properties"]["dataFlows"]
    assert literal(monitoring, flow["streams"]) == streams
    (workspace,) = containers["properties"]["destinations"]["logAnalytics"]
    assert "Microsoft.OperationalInsights/workspaces" in workspace["workspaceResourceId"]


def test_aks_sends_metrics_container_logs_and_admin_audit_to_azure_monitor():
    aks = module("aks")
    (cluster,) = of_type(aks, "Microsoft.ContainerService/managedClusters")
    profile = cluster["properties"]["azureMonitorProfile"]
    assert profile["metrics"]["enabled"] is True
    assert profile["containerInsights"]["enabled"] is True
    assert "parameters('logAnalyticsWorkspaceId')" in profile["containerInsights"]["logAnalyticsWorkspaceResourceId"]
    associations = of_type(aks, "Microsoft.Insights/dataCollectionRuleAssociations")
    assert len(associations) == 2
    containers = by_name_fragment(associations, "ContainerInsightsExtension")
    assert "parameters('containerInsightsRuleId')" in containers["properties"]["dataCollectionRuleId"]
    prometheus = by_name_fragment(associations, "MSProm-")
    assert "parameters('prometheusRuleId')" in prometheus["properties"]["dataCollectionRuleId"]
    assert all("Microsoft.ContainerService/managedClusters" in item["scope"] for item in associations)
    (audit,) = of_type(aks, "Microsoft.Insights/diagnosticSettings")
    assert audit["properties"]["logs"] == [{"category": "kube-audit-admin", "enabled": True}]
    assert audit["properties"]["logAnalyticsDestinationType"] == "Dedicated"
    assert "parameters('logAnalyticsWorkspaceId')" in audit["properties"]["workspaceId"]


def test_default_alerts_cover_serving_errors_latency_quota_gpu_queue_and_certificates():
    alerts = module("alerts")
    (group,) = of_type(alerts, "Microsoft.Insights/actionGroups")
    # A Bicep property loop compiles to an ARM copy block, so match the whole properties object.
    receivers = json.dumps(group["properties"])
    assert "parameters('emailReceivers')" in receivers and "emailAddress" in receivers

    metric_alerts = {
        criterion["metricName"] + ":" + ",".join(
            value for dimension in criterion.get("dimensions", []) for value in dimension["values"]
        ): item
        for item in of_type(alerts, "Microsoft.Insights/metricAlerts")
        for criterion in item["properties"]["criteria"]["allOf"]
    }
    assert set(metric_alerts) == {"Requests:500,501,502,503,504", "Requests:429", "BackendDuration:"}
    for item in metric_alerts.values():
        (criterion,) = item["properties"]["criteria"]["allOf"]
        assert criterion["metricNamespace"] == "Microsoft.ApiManagement/service"
        assert criterion["threshold"].startswith("[parameters('")
        assert "Microsoft.ApiManagement/service" in json.dumps(item["properties"]["scopes"])
        assert "Microsoft.Insights/actionGroups" in json.dumps(item["properties"]["actions"])

    (rule_group,) = of_type(alerts, "Microsoft.AlertsManagement/prometheusRuleGroups")
    expressions = " ".join(rule["expression"] for rule in rule_group["properties"]["rules"])
    assert "ray_vllm_num_requests_waiting_1" in expressions
    assert "kueue_pending_workloads" in expressions
    assert all("alert" in rule and "record" not in rule for rule in rule_group["properties"]["rules"])
    assert "Microsoft.Insights/actionGroups" in json.dumps(rule_group["properties"]["rules"])
    assert "parameters('monitorWorkspaceId')" in json.dumps(rule_group["properties"]["scopes"])

    (topic,) = of_type(alerts, "Microsoft.EventGrid/systemTopics")
    assert topic["properties"]["topicType"] == "Microsoft.KeyVault.vaults"
    (subscription,) = of_type(alerts, "Microsoft.EventGrid/systemTopics/eventSubscriptions")
    properties = subscription["properties"]
    assert properties["destination"]["endpointType"] == "MonitorAlert"
    assert "Microsoft.Insights/actionGroups" in json.dumps(properties["destination"]["properties"]["actionGroups"])
    assert properties["eventDeliverySchema"] == "CloudEventSchemaV1_0"
    assert set(properties["filter"]["includedEventTypes"]) == {
        "Microsoft.KeyVault.CertificateNearExpiry",
        "Microsoft.KeyVault.CertificateExpired",
    }


def test_vllm_metric_queries_use_the_names_ray_exports():
    # Ray 2.55 records every metric through OpenTelemetry with unit "1", and its Prometheus exporter
    # appends the unit: vllm:num_requests_waiting is scraped as ray_vllm_num_requests_waiting_1.
    (rule_group,) = of_type(module("alerts"), "Microsoft.AlertsManagement/prometheusRuleGroups")
    expressions = " ".join(rule["expression"] for rule in rule_group["properties"]["rules"])
    guide = (ROOT / "docs/guides/10-operations-and-cleanup.md").read_text()
    names = set(re.findall(r"\bray_vllm_\w+", expressions + guide))
    assert names
    assert [name for name in names if not re.fullmatch(r"ray_vllm_\w+?_1(_bucket|_sum|_count|_total)?", name)] == []


def test_alert_levels_are_operator_inputs_not_slos():
    parameters = compiled()["parameters"]
    assert parameters["alertEmailReceivers"]["defaultValue"] == []
    levels = [name for name in parameters if name.startswith("alert") and name != "alertEmailReceivers"]
    assert len(levels) == 5
    for name in levels:
        assert parameters[name]["type"] == "int"
        assert "not an SLO" in parameters[name]["metadata"]["description"]
