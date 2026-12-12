import json
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest
import yaml

import samples.serving.prepare_model as prepare
from samples.common.artifacts import ArtifactError, describe_files, publish_artifact, write_export_manifest
from samples.serving.deploy_values import check_capacity, service_values
from scripts.bootstrap_values import gateway_values
from scripts.lib.context import ConfigurationError, load_context, load_models
from scripts.render import render_manifest
from tests.test_artifacts import FakeContainer
from tests.test_bootstrap import FAKE
from tests.test_context import outputs
from tests.test_export_contract import training_manifest, write_model
from tests.test_platform_manifests import SPOT_TOLERATION, admit, deployment, documents, kind, namespace_gpu_quota, pod
from tests.test_training_contract import context

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "samples/serving/rayservice.yaml.tmpl"
GATEWAY = ROOT / "platform/gateway/gateway.yaml.tmpl"
ROUTE = ROOT / "platform/gateway/httproute.yaml.tmpl"
IMAGE = "example.azurecr.io/ai-platform/inference@sha256:" + "b" * 64
EXPORT_ID = "qwen-export-20261211-0001"
NEXT_EXPORT_ID = "qwen-export-20261212-0002"
SERVING_TOLERATION = {"key": "workload", "operator": "Equal", "value": "serving", "effect": "NoSchedule"}


def rendered_service(tmp_path, export_id=EXPORT_ID):
    values = service_values(load_context(context(tmp_path)), IMAGE, export_id)
    (service,) = yaml.safe_load_all(render_manifest(TEMPLATE.read_text(), values))
    return service


def serve_app(service):
    (app,) = yaml.safe_load(service["spec"]["serveConfigV2"])["applications"]
    return app


def llm_config(service):
    (config,) = serve_app(service)["args"]["llm_configs"]
    return config


def pod_templates(service):
    cluster = service["spec"]["rayClusterConfig"]
    return {
        "head": cluster["headGroupSpec"]["template"],
        **{group["groupName"]: group["template"] for group in cluster["workerGroupSpecs"]},
    }


def gpu_worker(service):
    (group,) = service["spec"]["rayClusterConfig"]["workerGroupSpecs"]
    return group


def init_container(service):
    (container,) = gpu_worker(service)["template"]["spec"]["initContainers"]
    return container


# --- RayService rendered from the serving template ---


def test_serving_uses_only_serving_gpu_pool(tmp_path):
    service = rendered_service(tmp_path)
    for name, template in pod_templates(service).items():
        assert admit("pods", pod("model-serving", template["spec"]), "model-serving"), name

    head = pod_templates(service)["head"]["spec"]
    assert head["nodeSelector"] == {"workload": "cpu"}
    assert "tolerations" not in head
    assert all("nvidia.com/gpu" not in container["resources"]["requests"] for container in head["containers"])

    group = gpu_worker(service)
    assert group["replicas"] == group["minReplicas"] == group["maxReplicas"] == 1
    assert group["rayStartParams"]["num-gpus"] == "1"
    spec = group["template"]["spec"]
    assert spec["nodeSelector"] == {"workload": "serving"}
    assert spec["tolerations"] == [SERVING_TOLERATION, SPOT_TOLERATION]
    (worker,) = spec["containers"]
    assert worker["resources"]["requests"] == worker["resources"]["limits"]
    gpus = int(worker["resources"]["requests"]["nvidia.com/gpu"])
    assert gpus == 1

    # NewCluster upgrades run the old and the new cluster side by side until the new one is ready.
    # The smallest supported serving pool (serveMaxCount 2) must fit both clusters.
    assert 2 * gpus <= namespace_gpu_quota(deployment(tmp_path, serveMaxCount=2))["model-serving"]
    assert service["spec"]["upgradeStrategy"] == {"type": "NewCluster"}


def test_serving_has_no_kueue_label(tmp_path):
    service = rendered_service(tmp_path)
    assert service["metadata"]["namespace"] == "model-serving"
    assert "kueue.x-k8s.io/queue-name" not in service["metadata"].get("labels", {})
    assert "suspend" not in service["spec"]["rayClusterConfig"]
    assert service["spec"]["rayClusterConfig"]["enableInTreeAutoscaling"] is False


def test_serve_config_serves_the_catalog_model_from_the_downloaded_revision(tmp_path):
    service = rendered_service(tmp_path)
    app = serve_app(service)
    assert app["import_path"] == "ray.serve.llm:build_openai_app"
    assert app["route_prefix"] == "/"
    config = llm_config(service)

    (catalog_entry,) = [entry for entry in load_models(ROOT / "config/models.json") if entry["backend"] == "aks"]
    assert config["model_loading_config"]["model_id"] == catalog_entry["backendModel"]
    model_source = PurePosixPath(config["model_loading_config"]["model_source"])
    assert model_source.name == EXPORT_ID

    # The GPU path is the only success path: no CPU fallback and no accelerator hint that could mismatch the pool.
    assert "use_cpu" not in config
    assert "accelerator_type" not in config
    assert config["engine_kwargs"]["dtype"] == "bfloat16"
    assert config["deployment_config"]["autoscaling_config"] == {"min_replicas": 1, "max_replicas": 1}
    assert "placement_group_bundles" not in config["deployment_config"]

    init = init_container(service)
    assert init["command"] == ["python3", "-m", "samples.serving.prepare_model"]
    init_mounts = {mount["name"]: PurePosixPath(mount["mountPath"]) for mount in init["volumeMounts"]}
    (worker,) = gpu_worker(service)["template"]["spec"]["containers"]
    worker_mounts = {mount["name"]: PurePosixPath(mount["mountPath"]) for mount in worker["volumeMounts"]}
    assert init_mounts["work"] == worker_mounts["work"]
    assert model_source.is_relative_to(worker_mounts["work"])
    assert model_source == prepare.MODEL_ROOT / EXPORT_ID


def test_serving_exports_engine_metrics_without_logging_prompts(tmp_path):
    config = llm_config(rendered_service(tmp_path))
    # The ServingRequestsWaiting alert reads ray_vllm_* metrics, which exist only with engine metrics on.
    assert config["log_engine_metrics"] is True
    assert config["engine_kwargs"].get("disable_log_stats", False) is False
    # Request logging would write prompts and generated text to the pod logs that Container Insights collects.
    assert config["engine_kwargs"].get("enable_log_requests", False) is False


def test_only_the_model_download_gets_the_storage_identity(tmp_path):
    service = rendered_service(tmp_path)
    head = pod_templates(service)["head"]
    assert "serviceAccountName" not in head["spec"]
    assert head["spec"]["automountServiceAccountToken"] is False
    assert "azure.workload.identity/use" not in head.get("metadata", {}).get("labels", {})

    template = gpu_worker(service)["template"]
    assert template["spec"]["serviceAccountName"] == "serve-workload"
    assert template["metadata"]["labels"]["azure.workload.identity/use"] == "true"
    # The webhook projects the token into every container unless skipped; only the init container downloads.
    assert template["metadata"]["annotations"]["azure.workload.identity/skip-containers"] == "ray-worker"
    env = {item["name"]: item["value"] for item in init_container(service)["env"]}
    assert env == {"EXPORT_ID": EXPORT_ID, "AZURE_STORAGE_ACCOUNT_NAME": "examplemodels"}


def test_serving_pods_are_pinned_offline_and_hardened(tmp_path):
    service = rendered_service(tmp_path)
    for name, template in pod_templates(service).items():
        spec = template["spec"]
        assert spec["securityContext"]["runAsNonRoot"] is True, name
        assert spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}, name
        for container in spec["containers"] + spec.get("initContainers", []):
            assert container["image"] == IMAGE, name
            assert container["securityContext"]["allowPrivilegeEscalation"] is False
            assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
        for container in spec["containers"]:
            env = {item["name"]: item["value"] for item in container.get("env", [])}
            assert env["HF_HUB_OFFLINE"] == "1", name


def test_new_export_id_creates_a_new_cluster_revision(tmp_path):
    current = rendered_service(tmp_path)
    updated = rendered_service(tmp_path, NEXT_EXPORT_ID)
    # KubeRay starts a new RayCluster only when rayClusterConfig changes; a serveConfigV2-only change would make the
    # running cluster look for a model directory its init container never downloaded.
    assert current["spec"]["rayClusterConfig"] != updated["spec"]["rayClusterConfig"]
    assert current["metadata"]["name"] == updated["metadata"]["name"]
    for service, export_id in ((current, EXPORT_ID), (updated, NEXT_EXPORT_ID)):
        assert service["metadata"]["labels"]["ai-platform.io/serving-revision"] == export_id
        assert gpu_worker(service)["template"]["metadata"]["labels"]["ai-platform.io/serving-revision"] == export_id


@pytest.mark.parametrize(
    "image, export_id",
    [
        pytest.param("example.azurecr.io/ai-platform/inference:v1", EXPORT_ID, id="tag"),
        pytest.param(IMAGE.replace("example.azurecr.io", "docker.io"), EXPORT_ID, id="foreign-registry"),
        pytest.param(IMAGE, "latest", id="latest-export-id"),
        pytest.param(IMAGE, "", id="missing-export-id"),
        pytest.param(IMAGE, "a" * 41, id="long-export-id"),
        pytest.param(IMAGE, "Qwen_Export", id="invalid-export-id"),
    ],
)
def test_serving_values_reject_unpinned_or_unsafe_inputs(tmp_path, image, export_id):
    with pytest.raises(ConfigurationError):
        service_values(load_context(context(tmp_path)), image, export_id)


# --- prepare_model (init container) ---


@pytest.fixture
def published(tmp_path):
    container = FakeContainer()
    model = write_model(tmp_path / "merged")
    manifest = write_export_manifest(training_manifest(), EXPORT_ID, describe_files(model))
    publish_artifact(container, f"serving/{EXPORT_ID}", model, manifest)
    return container, model


def test_prepare_model_downloads_the_verified_revision(published, tmp_path):
    container, model = published
    target = tmp_path / "models" / EXPORT_ID
    manifest = prepare.prepare_model(f"serving/{EXPORT_ID}", target, container=container)
    assert manifest["servingPrefix"] == f"serving/{EXPORT_ID}"
    assert (target / "config.json").read_bytes() == (model / "config.json").read_bytes()

    # A restarted init container starts again from a clean directory instead of failing on the old one.
    (target / "partial.tmp").write_text("left over")
    prepare.prepare_model(f"serving/{EXPORT_ID}", target, container=container)
    assert not (target / "partial.tmp").exists()


def test_prepare_model_refuses_a_manifest_published_for_another_revision(published, tmp_path):
    container, _ = published
    for name in list(container.blobs):
        container.blobs[name.replace(EXPORT_ID, NEXT_EXPORT_ID)] = container.blobs[name]
    target = tmp_path / "models" / NEXT_EXPORT_ID
    with pytest.raises(ArtifactError, match="servingPrefix"):
        prepare.prepare_model(f"serving/{NEXT_EXPORT_ID}", target, container=container)
    assert not target.exists()


@pytest.mark.parametrize("prefix", [f"adapters/{EXPORT_ID}", "serving/latest", f"serving/{EXPORT_ID}/../x"])
def test_prepare_model_accepts_only_serving_revisions(published, tmp_path, prefix):
    container, _ = published
    with pytest.raises(ArtifactError):
        prepare.prepare_model(prefix, tmp_path / "models" / "x", container=container)


def test_missing_artifact_blocks_readiness(tmp_path, monkeypatch, capsys):
    clients = []

    def fake_client(account, name):
        clients.append((account, name))
        return FakeContainer()

    monkeypatch.setattr(prepare, "MODEL_ROOT", tmp_path / "models")
    monkeypatch.setattr(prepare, "container_client", fake_client)
    monkeypatch.setenv("EXPORT_ID", EXPORT_ID)
    monkeypatch.setenv("AZURE_STORAGE_ACCOUNT_NAME", "examplemodels")
    assert prepare.main() != 0
    assert clients == [("examplemodels", "models")]
    assert not (tmp_path / "models" / EXPORT_ID).exists()
    assert "manifest.json" in capsys.readouterr().err

    # A failing init container keeps the Ray worker, and therefore the Serve replica, from starting.
    init = init_container(rendered_service(tmp_path))
    assert "restartPolicy" not in init


def test_prepare_model_fails_without_configuration(monkeypatch, capsys):
    monkeypatch.delenv("EXPORT_ID", raising=False)
    monkeypatch.setenv("AZURE_STORAGE_ACCOUNT_NAME", "examplemodels")
    assert prepare.main() != 0
    assert "EXPORT_ID" in capsys.readouterr().err


# --- GPU capacity pre-check ---


def quota(hard, used):
    return {"status": {"hard": {"requests.nvidia.com/gpu": hard}, "used": {"requests.nvidia.com/gpu": used}}}


def test_capacity_check_requires_a_spare_gpu_for_the_new_cluster():
    assert check_capacity(quota("2", "0")) == 2
    assert check_capacity(quota("2", "1")) == 1
    with pytest.raises(ConfigurationError, match="GPU"):
        check_capacity(quota("2", "2"))
    with pytest.raises(ConfigurationError):
        check_capacity({"status": {}})


# --- deploy.sh ---


def serving_fake():
    return FAKE + (
        'if [[ "$line" == *"get resourcequota"* ]]; then printf "%s" "$QUOTA_JSON"; fi\n'
        'if [[ "$line" == *"get rayservice"* && "$line" == *"jsonpath"* ]]; then printf "%s" "${ACTIVE_CLUSTER:-}"\n'
        'elif [[ "$line" == *"get rayservice"* ]]; then printf "%s" "$RAYSERVICE_JSON"; fi\n'
        'if [[ "$line" == *"get pods"* ]]; then printf \'{"items": []}\'; fi\n'
    )


@pytest.fixture
def deploy(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("az", "kubelogin", "kubectl"):
        path = bin_dir / name
        path.write_text(serving_fake())
        path.chmod(0o755)
    log = tmp_path / "calls.log"

    def run(*extra, gpu_enabled=True, used="1", active_cluster=""):
        args = [str(context(tmp_path, gpu_enabled)), "--image", IMAGE, "--export-id", EXPORT_ID, *extra]
        status = {"activeServiceStatus": {"rayClusterName": active_cluster}} if active_cluster else {}
        status["pendingServiceStatus"] = {"rayClusterName": "qwen-finetuned-new"}
        result = subprocess.run(
            ["bash", str(ROOT / "samples/serving/deploy.sh"), *args],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "CALL_LOG": str(log),
                "PYTHON": sys.executable,
                "QUOTA_JSON": json.dumps(quota("2", used)),
                "ACTIVE_CLUSTER": active_cluster,
                "RAYSERVICE_JSON": json.dumps({"metadata": {"name": "qwen-finetuned"}, "status": status}),
                "SERVING_POLL_SECONDS": "1",
            },
            cwd=tmp_path,
            check=False,
        )
        calls = log.read_text().splitlines() if log.exists() else []
        stdin = Path(f"{log}.stdin").read_text() if Path(f"{log}.stdin").exists() else ""
        return result, calls, stdin

    return run


def test_deploy_dry_run_prints_service_without_touching_cluster(deploy):
    result, calls, _ = deploy("--dry-run", gpu_enabled=False)
    assert result.returncode == 0, result.stderr
    assert calls == []
    (service,) = yaml.safe_load_all(result.stdout)
    assert service["kind"] == "RayService"


def test_deploy_checks_gpu_headroom_before_applying(deploy):
    result, calls, stdin = deploy()
    assert result.returncode == 0, result.stderr
    kubectl = [call for call in calls if call.startswith("kubectl")]
    assert all("--context aks-example" in call for call in kubectl)
    quota_call = next(index for index, call in enumerate(kubectl) if "get resourcequota gpu" in call)
    apply_call = next(index for index, call in enumerate(kubectl) if "apply -f -" in call)
    assert quota_call < apply_call
    assert "-n model-serving" in kubectl[apply_call]
    (service,) = yaml.safe_load_all(stdin)
    assert service["kind"] == "RayService"


def test_deploy_refuses_without_gpu_headroom(deploy):
    result, calls, _ = deploy(used="2")
    assert result.returncode != 0
    assert "GPU" in result.stderr
    assert not any("apply" in call for call in calls)


def test_deploy_timeout_on_a_first_deployment_says_nothing_is_serving(deploy):
    result, _, _ = deploy("--wait", "1")
    assert result.returncode == 3
    assert "no revision serves until the new cluster is ready" in result.stderr
    assert f"revision {EXPORT_ID} is not serving after 1s; no revision is serving" in result.stderr
    assert "previous revision keeps serving" not in result.stderr


def test_deploy_timeout_during_an_upgrade_says_the_previous_revision_keeps_serving(deploy):
    result, _, _ = deploy("--wait", "1", active_cluster="qwen-finetuned-old")
    assert result.returncode == 3
    assert "the current revision serves until the new cluster is ready" in result.stderr
    assert f"revision {EXPORT_ID} is not serving after 1s; the previous revision keeps serving" in result.stderr


def published_catalog(tmp_path, revision):
    document = json.loads((ROOT / "config/models.json").read_text())
    for entry in document["models"]:
        if entry["backend"] == "aks":
            entry["published"], entry["artifactRevision"] = True, revision
    path = tmp_path / "published-models.json"
    path.write_text(json.dumps(document))
    return path


def test_deploy_refuses_to_change_what_a_published_alias_serves(deploy, tmp_path):
    result, calls, _ = deploy("--models", str(published_catalog(tmp_path, NEXT_EXPORT_ID)))
    assert result.returncode == 2
    assert f"qwen-finetuned is published at revision {NEXT_EXPORT_ID}" in result.stderr
    assert calls == []


def test_deploy_changes_a_published_revision_only_when_acknowledged(deploy, tmp_path):
    result, calls, _ = deploy("--models", str(published_catalog(tmp_path, NEXT_EXPORT_ID)), "--allow-published-change")
    assert result.returncode == 0, result.stderr
    assert any("apply -f -" in call for call in calls)
    assert f"--alias qwen-finetuned --revision {EXPORT_ID}" in result.stderr


def test_deploy_reapplies_the_published_revision_without_acknowledgement(deploy, tmp_path):
    result, calls, _ = deploy("--models", str(published_catalog(tmp_path, EXPORT_ID)))
    assert result.returncode == 0, result.stderr
    assert any("apply -f -" in call for call in calls)


def test_deploy_refuses_when_gpu_is_disabled(deploy):
    result, calls, _ = deploy(gpu_enabled=False)
    assert result.returncode != 0
    assert "GPU" in result.stderr
    assert not any(call.startswith("kubectl") for call in calls)


# --- Private HTTPS gateway (applied by a platform admin) ---


def rendered(path, tmp_path, certificate="serving-tls"):
    values = gateway_values(context(tmp_path), certificate)
    return list(yaml.safe_load_all(render_manifest(path.read_text(), values)))


def test_gateway_has_internal_https_listener(tmp_path):
    (gateway,) = rendered(GATEWAY, tmp_path)
    assert gateway["kind"] == "Gateway"
    assert gateway["metadata"]["namespace"] == "platform-gateway"
    assert gateway["spec"]["gatewayClassName"] == "approuting-istio"
    annotations = gateway["spec"]["infrastructure"]["annotations"]
    assert annotations["service.beta.kubernetes.io/azure-load-balancer-internal"] == "true"
    assert annotations["service.beta.kubernetes.io/azure-load-balancer-ipv4"] == "10.40.0.100"

    (listener,) = gateway["spec"]["listeners"]
    assert (listener["protocol"], listener["port"], listener["hostname"]) == ("HTTPS", 443, "models.internal.example.com")
    assert listener["tls"]["mode"] == "Terminate"
    assert listener["tls"]["options"] == {
        "kubernetes.azure.com/tls-cert-keyvault-uri": "https://kv-example.vault.azure.net/certificates/serving-tls",
        "kubernetes.azure.com/tls-cert-service-account": "gateway-tls",
    }
    assert listener["allowedRoutes"] == {
        "namespaces": {"from": "Selector", "selector": {"matchLabels": {"kubernetes.io/metadata.name": "model-serving"}}},
        "kinds": [{"kind": "HTTPRoute"}],
    }


def test_route_exposes_only_the_openai_endpoints(tmp_path):
    (gateway,) = rendered(GATEWAY, tmp_path)
    (route,) = rendered(ROUTE, tmp_path)
    service = rendered_service(tmp_path)
    assert route["metadata"]["namespace"] == service["metadata"]["namespace"] == "model-serving"
    (parent,) = route["spec"]["parentRefs"]
    assert parent == {
        "name": gateway["metadata"]["name"],
        "namespace": "platform-gateway",
        "sectionName": gateway["spec"]["listeners"][0]["name"],
    }
    assert route["spec"]["hostnames"] == ["models.internal.example.com"]
    (rule,) = route["spec"]["rules"]
    # Exact matches keep Ray's /-/routes and /-/healthz off the gateway.
    assert rule["matches"] == [
        {"path": {"type": "Exact", "value": "/v1/chat/completions"}},
        {"path": {"type": "Exact", "value": "/v1/models"}},
    ]
    (backend,) = rule["backendRefs"]
    assert backend["name"] == f"{service['metadata']['name']}-serve-svc"

    head = pod_templates(service)["head"]["spec"]["containers"][0]
    serve_port = next(port["containerPort"] for port in head["ports"] if port["name"] == "serve")
    allowed = next(doc for doc in kind("policies/network-policies.yaml", "NetworkPolicy") if doc["metadata"]["name"] == "allow-serving-gateway")
    assert backend["port"] == serve_port == allowed["spec"]["ingress"][0]["ports"][0]["port"]


@pytest.mark.parametrize("certificate", ["", "bad name", "a/b", "x" * 128])
def test_gateway_values_reject_invalid_certificate_names(tmp_path, certificate):
    with pytest.raises(ConfigurationError):
        gateway_values(context(tmp_path), certificate)


def test_gateway_tls_identity_is_opted_in():
    accounts = {doc["metadata"]["name"]: doc for doc in documents("policies/workload-service-accounts.yaml")}
    tls = accounts["gateway-tls"]
    assert tls["metadata"]["namespace"] == "platform-gateway"
    assert tls["metadata"]["annotations"]["azure.workload.identity/client-id"] == "${tlsIdentityClientId}"
    assert tls["metadata"]["labels"]["azure.workload.identity/use"] == "true"


def test_model_developers_read_serving_quota_but_cannot_change_routing():
    roles = {doc["metadata"]["namespace"]: doc["rules"] for doc in kind("policies/rbac.yaml", "Role")}
    granted = {
        (group, resource, verb)
        for rule in roles["model-serving"]
        for group in rule["apiGroups"]
        for resource in rule["resources"]
        for verb in rule["verbs"]
    }
    assert ("", "resourcequotas", "get") in granted
    for verb in ("create", "update", "patch", "delete"):
        assert ("gateway.networking.k8s.io", "httproutes", verb) not in granted
        assert ("", "resourcequotas", verb) not in granted


@pytest.fixture
def gateway_script(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("az", "kubelogin", "kubectl"):
        path = bin_dir / name
        path.write_text(FAKE)
        path.chmod(0o755)
    outputs_path = tmp_path / "outputs.json"
    outputs_path.write_text(json.dumps(outputs()))
    log = tmp_path / "calls.log"

    def run(*extra):
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/gateway.sh"), str(outputs_path), *extra],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "CALL_LOG": str(log),
                "PYTHON": sys.executable,
            },
            cwd=tmp_path,
            check=False,
        )
        calls = log.read_text().splitlines() if log.exists() else []
        stdin = Path(f"{log}.stdin").read_text() if Path(f"{log}.stdin").exists() else ""
        return result, calls, stdin

    return run


def test_gateway_script_dry_run_renders_without_touching_cluster(gateway_script):
    result, calls, _ = gateway_script("--certificate-name", "serving-tls", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert calls == []
    assert [doc["kind"] for doc in yaml.safe_load_all(result.stdout)] == ["Gateway", "HTTPRoute"]


def test_gateway_script_waits_for_accepted_and_programmed_gateway_before_routing(gateway_script):
    result, calls, stdin = gateway_script("--certificate-name", "serving-tls")
    assert result.returncode == 0, result.stderr
    kubectl = [call for call in calls if call.startswith("kubectl")]
    assert all("--context aks-example" in call for call in kubectl)
    waits = [index for index, call in enumerate(kubectl) if "wait" in call and "gateway/serving" in call]
    applies = [index for index, call in enumerate(kubectl) if "apply -f -" in call]
    assert len(applies) == 2 and all(applies[0] < wait < applies[1] for wait in waits)
    # Istio reports Programmed once the service exists, even when the listener's Key Vault certificate is missing;
    # only Accepted turns False (ListenersNotValid) in that case.
    assert {condition for wait in waits for condition in ("Accepted", "Programmed")
            if f"condition={condition}" in kubectl[wait]} == {"Accepted", "Programmed"}
    assert stdin.index("kind: Gateway") < stdin.index("kind: HTTPRoute")


def test_gateway_script_requires_a_certificate_name(gateway_script):
    result, calls, _ = gateway_script("--dry-run")
    assert result.returncode != 0
    assert calls == []
