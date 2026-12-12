import copy
import json
from pathlib import Path

import celpy
import pytest
import yaml
from celpy import celtypes

from scripts.bootstrap_values import quota_values
from scripts.lib.context import load_context
from scripts.render import render_manifest
from tests.test_context import outputs

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "platform"
VERSIONS = json.loads((ROOT / "config/versions.json").read_text())
# AKS adds this taint to every Spot node pool; tolerating it has no effect on regular pools.
SPOT_TOLERATION = {"key": "kubernetes.azure.com/scalesetpriority", "operator": "Equal", "value": "spot", "effect": "NoSchedule"}


def documents(relative):
    return [doc for doc in yaml.safe_load_all((PLATFORM / relative).read_text()) if doc]


def kind(relative, name):
    return [doc for doc in documents(relative) if doc["kind"] == name]


def quantity(value):
    return int(str(value).removesuffix("Gi"))


def deployment(tmp_path, **values):
    data = outputs()
    for name, value in values.items():
        data[name]["value"] = value
    path = tmp_path / "outputs.json"
    path.write_text(json.dumps(data))
    return load_context(path)


def rendered_kind(relative, name, context):
    rendered = render_manifest((PLATFORM / relative).read_text(), quota_values(context))
    return [doc for doc in yaml.safe_load_all(rendered) if doc and doc["kind"] == name]


def queue_quota(context):
    (queue,) = rendered_kind("queues/cluster-queues.yaml", "ClusterQueue", context)
    return {
        flavor["name"]: {item["name"]: item["nominalQuota"] for item in flavor["resources"]}
        for flavor in queue["spec"]["resourceGroups"][0]["flavors"]
    }


def namespace_gpu_quota(context):
    return {
        doc["metadata"]["namespace"]: int(doc["spec"]["hard"]["requests.nvidia.com/gpu"])
        for doc in rendered_kind("policies/quotas.yaml", "ResourceQuota", context)
    }


def test_training_flavor_excludes_serving_pool(tmp_path):
    flavors = {doc["metadata"]["name"]: doc["spec"] for doc in kind("queues/resource-flavors.yaml", "ResourceFlavor")}
    assert flavors["training-cpu"]["nodeLabels"] == {"workload": "cpu"}
    assert flavors["training-gpu"]["nodeLabels"] == {"workload": "training"}
    assert flavors["training-gpu"]["tolerations"] == [
        {"key": "workload", "operator": "Equal", "value": "training", "effect": "NoSchedule"},
        SPOT_TOLERATION,
    ]
    serialized = json.dumps(flavors)
    assert "serving" not in serialized

    (queue,) = rendered_kind("queues/cluster-queues.yaml", "ClusterQueue", deployment(tmp_path))
    assert queue["apiVersion"] == "kueue.x-k8s.io/v1beta2"
    assert "cohortName" not in queue["spec"]
    (group,) = queue["spec"]["resourceGroups"]
    assert [flavor["name"] for flavor in group["flavors"]] == ["training-cpu", "training-gpu"]
    assert queue_quota(deployment(tmp_path))["training-cpu"]["nvidia.com/gpu"] == 0
    assert all("borrowingLimit" not in item for flavor in group["flavors"] for item in flavor["resources"])


def test_serving_namespace_is_not_queued(tmp_path):
    (queue,) = rendered_kind("queues/cluster-queues.yaml", "ClusterQueue", deployment(tmp_path))
    assert queue["spec"]["namespaceSelector"] == {
        "matchLabels": {"kubernetes.io/metadata.name": "model-training"}
    }
    local_queues = kind("queues/local-queues.yaml", "LocalQueue")
    assert [(item["metadata"]["namespace"], item["metadata"]["name"], item["spec"]["clusterQueue"]) for item in local_queues] == [
        ("model-training", "training", "training")
    ]

    values = yaml.safe_load((PLATFORM / "operators/kueue-values.yaml").read_text())
    config = yaml.safe_load(values["managerConfig"]["controllerManagerConfigYaml"])
    assert config["apiVersion"] == "config.kueue.x-k8s.io/v1beta2"
    assert config["integrations"]["frameworks"] == ["ray.io/rayjob"]
    assert config.get("manageJobsWithoutQueueName", False) is False
    assert config["managedJobsNamespaceSelector"] == {
        "matchLabels": {"kubernetes.io/metadata.name": "model-training"}
    }
    # Operations queries GPU usage and quota through kueue_cluster_queue_* metrics, which Kueue reports only when enabled.
    assert config["metrics"]["enableClusterQueueResources"] is True


def test_operators_use_pinned_images_and_namespaced_scope():
    kueue = yaml.safe_load((PLATFORM / "operators/kueue-values.yaml").read_text())["controllerManager"]
    assert kueue["manager"]["image"] == {
        "repository": "registry.k8s.io/kueue/kueue",
        "tag": f"v{VERSIONS['kueueChart']}",
        "pullPolicy": "IfNotPresent",
    }
    assert kueue["nodeSelector"] == {"workload": "cpu"}

    kuberay = yaml.safe_load((PLATFORM / "operators/kuberay-values.yaml").read_text())
    assert kuberay["image"] == {
        "repository": "quay.io/kuberay/operator",
        "tag": f"v{VERSIONS['kuberayChart']}",
        "pullPolicy": "IfNotPresent",
    }
    assert kuberay["nodeSelector"] == {"workload": "cpu"}
    assert kuberay["singleNamespaceInstall"] is True
    assert kuberay["watchNamespace"] == ["model-training", "model-serving"]


@pytest.mark.parametrize("train_nodes, serve_nodes", [(4, 2), (2, 2), (1, 3)])
def test_gpu_quotas_follow_the_deployed_node_pool_ceilings(tmp_path, train_nodes, serve_nodes):
    context = deployment(tmp_path, trainMaxCount=train_nodes, serveMaxCount=serve_nodes)
    assert int(queue_quota(context)["training-gpu"]["nvidia.com/gpu"]) == train_nodes
    assert namespace_gpu_quota(context) == {"model-training": train_nodes, "model-serving": serve_nodes}


def test_developer_role_cannot_bypass_queue():
    roles = {doc["metadata"]["namespace"]: doc["rules"] for doc in kind("policies/rbac.yaml", "Role")}
    training_rules = roles["model-training"]
    granted = {
        (group, resource, verb)
        for rule in training_rules
        for group in rule["apiGroups"]
        for resource in rule["resources"]
        for verb in rule["verbs"]
    }
    assert ("ray.io", "rayjobs", "create") in granted
    for forbidden in (
        ("", "pods", "create"),
        ("ray.io", "rayclusters", "create"),
        ("ray.io", "rayjobs", "update"),
        ("ray.io", "rayjobs", "patch"),
        ("batch", "jobs", "create"),
        ("kueue.x-k8s.io", "workloads", "update"),
    ):
        assert forbidden not in granted
    assert all("*" not in rule["verbs"] and "*" not in rule["resources"] for rule in training_rules)


# --- ValidatingAdmissionPolicy behavior, evaluated with a CEL interpreter ---

def policies():
    docs = documents("policies/admission.yaml")
    by_name = {doc["metadata"]["name"]: doc for doc in docs if doc["kind"] == "ValidatingAdmissionPolicy"}
    bindings = [doc for doc in docs if doc["kind"] == "ValidatingAdmissionPolicyBinding"]
    return by_name, bindings


def matches(policy, resource, namespace, operation):
    constraints = policy["spec"]["matchConstraints"]
    selected = constraints["namespaceSelector"]["matchExpressions"]
    in_namespace = all(namespace in expr["values"] for expr in selected if expr["key"] == "kubernetes.io/metadata.name")
    return in_namespace and any(
        resource in rule["resources"] and operation in rule["operations"] for rule in constraints["resourceRules"]
    )


def admit(resource, obj, namespace, operation="CREATE"):
    env = celpy.Environment()
    by_name, _ = policies()
    for policy in by_name.values():
        if not matches(policy, resource, namespace, operation):
            continue
        variables = celtypes.MapType()
        activation = {
            "object": celpy.json_to_cel(obj),
            "request": celpy.json_to_cel({"namespace": namespace, "operation": operation}),
            "variables": variables,
        }

        def evaluate(expression):
            return env.program(env.compile(expression)).evaluate(activation)

        for variable in policy["spec"].get("variables", []):
            variables[celtypes.StringType(variable["name"])] = evaluate(variable["expression"])
        for validation in policy["spec"]["validations"]:
            try:
                allowed = evaluate(validation["expression"])
            except celpy.CELEvalError:
                allowed = False
            # failurePolicy: Fail turns evaluation errors into denials.
            if allowed is not True and allowed != celtypes.BoolType(True):
                return False
    return True


def pod_spec(workload, toleration=None):
    spec = {"nodeSelector": {"workload": workload}, "containers": [{"name": "ray", "image": "example"}]}
    if toleration:
        spec["tolerations"] = [{"key": "workload", "operator": "Equal", "value": toleration, "effect": "NoSchedule"}]
    return spec


def rayjob():
    return {
        "apiVersion": "ray.io/v1",
        "kind": "RayJob",
        "metadata": {"name": "train", "namespace": "model-training", "labels": {"kueue.x-k8s.io/queue-name": "training"}},
        "spec": {
            "entrypoint": "python train.py",
            "shutdownAfterJobFinishes": True,
            "submitterPodTemplate": {"spec": pod_spec("cpu")},
            "rayClusterSpec": {
                "headGroupSpec": {"rayStartParams": {}, "template": {"spec": pod_spec("cpu")}},
                "workerGroupSpecs": [
                    {"groupName": "gpu", "rayStartParams": {}, "template": {"spec": pod_spec("training", "training")}}
                ],
            },
        },
    }


def worker(job):
    return job["spec"]["rayClusterSpec"]["workerGroupSpecs"][0]["template"]["spec"]


def test_valid_rayjob_is_admitted_on_create_and_update():
    assert admit("rayjobs", rayjob(), "model-training")
    assert admit("rayjobs", rayjob(), "model-training", "UPDATE")


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda job: job["metadata"]["labels"].clear(), id="missing-queue-label"),
        pytest.param(lambda job: job["metadata"]["labels"].update({"kueue.x-k8s.io/queue-name": "other"}), id="other-queue"),
        pytest.param(lambda job: job["spec"].pop("submitterPodTemplate"), id="missing-submitter-template"),
        pytest.param(lambda job: job["spec"]["submitterPodTemplate"]["spec"].pop("nodeSelector"), id="submitter-unplaced"),
        pytest.param(lambda job: worker(job)["nodeSelector"].update({"workload": "serving"}), id="worker-serving-selector"),
        pytest.param(
            lambda job: worker(job)["tolerations"].append(
                {"key": "workload", "operator": "Equal", "value": "serving", "effect": "NoSchedule"}
            ),
            id="worker-serving-toleration",
        ),
        pytest.param(lambda job: worker(job)["tolerations"].append({"operator": "Exists"}), id="wildcard-toleration"),
        pytest.param(
            lambda job: job["spec"]["rayClusterSpec"]["headGroupSpec"]["template"]["spec"].update({"nodeName": "aks-servepool-0"}),
            id="head-node-name",
        ),
        pytest.param(lambda job: job["spec"].pop("rayClusterSpec"), id="cluster-selector-instead-of-spec"),
    ],
)
def test_tampered_rayjob_is_denied(tamper):
    job = copy.deepcopy(rayjob())
    tamper(job)
    assert not admit("rayjobs", job, "model-training")


def test_http_mode_rayjob_does_not_need_submitter_template():
    job = rayjob()
    job["spec"]["submissionMode"] = "HTTPMode"
    job["spec"].pop("submitterPodTemplate")
    assert admit("rayjobs", job, "model-training")


def pod(namespace, spec):
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "p", "namespace": namespace}, "spec": spec}


@pytest.mark.parametrize(
    ("namespace", "spec"),
    [
        ("model-training", pod_spec("training", "training")),
        ("model-training", pod_spec("cpu")),
        ("model-serving", pod_spec("serving", "serving")),
        ("model-serving", pod_spec("cpu")),
    ],
)
def test_placed_pods_are_admitted(namespace, spec):
    assert admit("pods", pod(namespace, spec), namespace)


@pytest.mark.parametrize(
    ("namespace", "spec"),
    [
        pytest.param("model-training", pod_spec("serving", "serving"), id="training-on-serving-pool"),
        pytest.param("model-training", pod_spec("cpu", "serving"), id="training-tolerates-serving"),
        pytest.param("model-serving", pod_spec("training", "training"), id="serving-on-training-pool"),
        pytest.param("model-training", {"containers": [{"name": "c", "image": "x"}]}, id="no-node-selector"),
        pytest.param("model-training", {**pod_spec("training", "training"), "nodeName": "aks-servepool-0"}, id="node-name"),
        pytest.param(
            "model-training",
            {**pod_spec("training"), "tolerations": [{"key": "workload", "operator": "Exists"}]},
            id="workload-key-wildcard",
        ),
    ],
)
def test_misplaced_pods_are_denied(namespace, spec):
    assert not admit("pods", pod(namespace, spec), namespace)


def test_pod_policy_ignores_updates_of_bound_pods():
    bound = pod("model-training", {**pod_spec("training", "training"), "nodeName": "aks-trainpool-0"})
    assert admit("pods", bound, "model-training", "UPDATE")


def test_admission_policies_are_bound_with_deny():
    by_name, bindings = policies()
    assert {binding["spec"]["policyName"] for binding in bindings} == set(by_name)
    assert all(binding["spec"]["validationActions"] == ["Deny"] for binding in bindings)
    assert all(policy["spec"]["failurePolicy"] == "Fail" for policy in by_name.values())


def test_admission_rules_declare_namespaced_scope():
    # The API server defaults scope to "*", so omitting it makes every kubectl apply report drift.
    by_name, _ = policies()
    rules = [rule for policy in by_name.values() for rule in policy["spec"]["matchConstraints"]["resourceRules"]]
    assert rules and all(rule.get("scope") == "Namespaced" for rule in rules)


MONITORING = "monitoring/metrics.yaml"
SCRAPE_LIMITS = {"labelLimit": 63, "labelNameLengthLimit": 511, "labelValueLengthLimit": 1023}
RAY_PODS = {"matchExpressions": [{"key": "ray.io/node-type", "operator": "Exists"}]}


def test_gpu_exporter_is_scraped_and_monitors_cannot_read_collector_files():
    (settings,) = documents("monitoring/ama-metrics-settings.yaml")
    assert settings["kind"] == "ConfigMap"
    assert settings["metadata"] == {"name": "ama-metrics-settings-configmap", "namespace": "kube-system"}
    data = settings["data"]
    assert data["schema-version"] == "v2"
    targets = yaml.safe_load(data["cluster-metrics"])["default-targets-scrape-enabled"].splitlines()
    assert "dcgmexporter = true" in targets
    assert not [line for line in targets if line.endswith("false")], "keep the agent defaults for other targets"
    collector = data["prometheus-collector-settings"].splitlines()
    assert "deny_fs_access_through_sms = true" in collector
    assert 'secrets_access_namespaces = "platform-monitoring"' in collector


def test_ray_pods_in_both_workload_namespaces_are_scraped_on_the_kuberay_metrics_port():
    monitors = {doc["metadata"]["namespace"]: doc for doc in kind(MONITORING, "PodMonitor")}
    assert set(monitors) == {"model-training", "model-serving"}
    for monitor in monitors.values():
        spec = monitor["spec"]
        assert monitor["apiVersion"] == "azmonitoring.coreos.com/v1"
        assert {key: spec[key] for key in SCRAPE_LIMITS} == SCRAPE_LIMITS
        assert spec["selector"] == RAY_PODS
        assert "namespaceSelector" not in spec
        (endpoint,) = spec["podMetricsEndpoints"]
        assert endpoint["port"] == "metrics"


def test_kueue_metrics_are_scraped_with_a_token_that_only_reads_metrics():
    (monitor,) = kind(MONITORING, "ServiceMonitor")
    namespace = monitor["metadata"]["namespace"]
    spec = monitor["spec"]
    assert monitor["apiVersion"] == "azmonitoring.coreos.com/v1"
    assert {key: spec[key] for key in SCRAPE_LIMITS} == SCRAPE_LIMITS
    assert spec["namespaceSelector"] == {"matchNames": ["kueue-system"]}
    assert spec["selector"] == {
        "matchLabels": {"app.kubernetes.io/instance": "kueue", "app.kubernetes.io/component": "metrics-service"}
    }
    (endpoint,) = spec["endpoints"]
    assert (endpoint["port"], endpoint["scheme"]) == ("https", "https")
    assert "bearerTokenFile" not in endpoint
    assert endpoint["authorization"]["type"] == "Bearer"
    credentials = endpoint["authorization"]["credentials"]
    (secret,) = [doc for doc in kind(MONITORING, "Secret") if doc["metadata"]["name"] == credentials["name"]]
    assert secret["metadata"]["namespace"] == namespace
    assert (secret["type"], credentials["key"]) == ("kubernetes.io/service-account-token", "token")
    account = secret["metadata"]["annotations"]["kubernetes.io/service-account.name"]
    (binding,) = kind(MONITORING, "ClusterRoleBinding")
    # The Kueue chart names this role after the Helm release that bootstrap.sh installs.
    assert "helm upgrade --install kueue " in (ROOT / "scripts/bootstrap.sh").read_text()
    assert binding["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "kueue-metrics-reader"}
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": account, "namespace": namespace}]


def test_collector_reads_secrets_only_in_the_monitoring_namespace():
    (role,) = kind(MONITORING, "Role")
    (binding,) = kind(MONITORING, "RoleBinding")
    assert role["metadata"]["namespace"] == binding["metadata"]["namespace"] == "platform-monitoring"
    assert role["rules"] == [{"apiGroups": [""], "resources": ["secrets"], "verbs": ["get", "list", "watch"]}]
    assert binding["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": role["metadata"]["name"]}
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "ama-metrics-serviceaccount", "namespace": "kube-system"}
    ]
    assert {doc["metadata"]["namespace"] for doc in kind(MONITORING, "Secret")} == {"platform-monitoring"}


def test_metrics_collector_reaches_only_the_ray_metrics_port():
    policies = {
        (doc["metadata"]["namespace"], doc["metadata"]["name"]): doc["spec"]
        for doc in kind("policies/network-policies.yaml", "NetworkPolicy")
    }
    for namespace in ("model-training", "model-serving"):
        spec = policies[(namespace, "allow-azure-monitor-metrics")]
        assert spec["podSelector"] == RAY_PODS
        assert spec["ingress"] == [{
            "from": [{
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                "podSelector": {"matchLabels": {"rsName": "ama-metrics"}},
            }],
            "ports": [{"protocol": "TCP", "port": 8080}],
        }]
