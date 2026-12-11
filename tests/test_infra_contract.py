import json
import os
import re
import subprocess
from dataclasses import fields
from functools import cache
from pathlib import Path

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


def test_private_data_access_defaults():
    by_type = {resource["type"]: resource for resource in resources(compiled())}
    for resource_type in (
        "Microsoft.Storage/storageAccounts",
        "Microsoft.ContainerRegistry/registries",
        "Microsoft.KeyVault/vaults",
        "Microsoft.CognitiveServices/accounts",
    ):
        assert by_type[resource_type]["properties"]["publicNetworkAccess"] == "Disabled"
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


def module(name):
    return next(
        resource["properties"]["template"]
        for resource in resources(compiled())
        if resource["type"] == "Microsoft.Resources/deployments" and resource["name"] == name
    )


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
    assert properties["apiServerAccessProfile"]["enablePrivateCluster"] is True
    assert properties["apiServerAccessProfile"]["enablePrivateClusterPublicFQDN"] is False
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
        assert literal(aks, pool["properties"]["upgradeSettings"])["maxSurge"] == "0"
        assert pool["properties"]["enableAutoScaling"] is True
    assert pools["training"]["properties"]["minCount"] == 0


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
    (signin,) = of_type(apim, "Microsoft.ApiManagement/service/portalsettings")
    assert child_name(signin) == "signin"
    assert signin["properties"] == {"enabled": True}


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


def test_example_parameters_pass_network_validation():
    env = {
        **os.environ,
        "AZURE_LOCATION": "eastus2",
        "PRIVATE_SERVING_HOSTNAME": "models.serving.example.internal",
        "APIM_PUBLISHER_EMAIL": "platform@example.com",
        "AKS_ADMIN_GROUP_OBJECT_ID": "00000000-0000-0000-0000-000000000001",
        "MODEL_DEVELOPER_GROUP_OBJECT_ID": "00000000-0000-0000-0000-000000000002",
    }
    result = subprocess.run(
        ["az", "bicep", "build-params", "--file", str(ROOT / "infra/parameters/example.bicepparam"), "--stdout"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    supplied = json.loads(json.loads(result.stdout)["parametersJson"])["parameters"]
    defaults = {name: spec.get("defaultValue") for name, spec in compiled()["parameters"].items()}
    values = {**defaults, **{name: item["value"] for name, item in supplied.items()}}
    validate_network({key: value for key, value in values.items() if isinstance(value, str)})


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
    assert "ray_vllm_num_requests_waiting" in expressions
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


def test_alert_levels_are_operator_inputs_not_slos():
    parameters = compiled()["parameters"]
    assert parameters["alertEmailReceivers"]["defaultValue"] == []
    levels = [name for name in parameters if name.startswith("alert") and name != "alertEmailReceivers"]
    assert len(levels) == 5
    for name in levels:
        assert parameters[name]["type"] == "int"
        assert "not an SLO" in parameters[name]["metadata"]["description"]
