import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

from scripts.lib.apim import load_auth, render_policy
from scripts.lib.context import ConfigurationError, load_context

ROOT = Path(__file__).resolve().parents[1]
PORTAL = "https://example.developer.azure-api.net"
AUTH = {
    "tenantId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    "audience": "api://ai-factory-models",
    "allowedOrigins": [PORTAL],
}


def entry(alias="qwen-finetuned", **updates):
    base = {
        "alias": alias,
        "backend": "aks",
        "backendModel": "qwen-finetuned",
        "requiredRole": "Models.Aks.Invoke",
        "capabilities": {"chat": True, "streaming": True, "tools": False},
        "published": True,
        "artifactRevision": "run-001",
    }
    return {**base, **updates}


def foundry(**updates):
    return entry(
        "foundry-chat",
        backend="foundry",
        backendModel="gpt-4o-mini-prod",
        requiredRole="Models.Foundry.Invoke",
        artifactRevision=None,
        **updates,
    )


def policy(models=None, auth=AUTH, **options):
    return ET.fromstring(render_policy(models if models is not None else [entry(), foundry()], auth, **options))


def inbound(root):
    return root.find("inbound")


def conditions(element):
    return element.get("condition", "")


def route_choose(root):
    """The choose that resolves the requested alias to a backend; it exists even with nothing published."""
    return next(
        choose
        for choose in root.iter("choose")
        if choose.find("otherwise") is not None
        and any('"requested-model"' in conditions(when) for when in choose.findall("when"))
    )


def routes(root):
    result = {}
    for when in route_choose(root).findall("when"):
        match = re.search(r'== "([^"]+)"\)', conditions(when))
        if match:
            result[match.group(1)] = {item.get("name"): item.get("value") for item in when.findall("set-variable")}
    return result


def listed_roles(root):
    body = next(item.text for item in root.iter("set-body") if item.text and "new JArray()" in item.text)
    return dict(
        (alias, role)
        for role, alias in re.findall(r'if \(roles\.Contains\(" ([^" ]+) "\)\)\s*\{\s*data\.Add\(new JObject\(new JProperty\("id", "([^"]+)"\)', body)
    )


def status_of(response):
    return int(response.find("set-status").get("code"))


def responses_under(element):
    return [status_of(item) for item in element.iter("return-response")]


def test_unknown_model_has_no_default_backend():
    root = policy()
    choose = route_choose(root)
    otherwise = choose.find("otherwise")
    assert responses_under(otherwise) == [404]
    assert otherwise.find(".//set-backend-service") is None
    # Every backend selection sits behind an explicit backend kind resolved from a published alias.
    selections = [when for when in root.iter("when") if when.find("set-backend-service") is not None]
    assert {re.search(r'== "(\w+)"', conditions(when)).group(1) for when in selections} == {"foundry", "aks"}
    assert all('"model-backend"' in conditions(when) for when in selections)
    backend_choose = next(choose for choose in root.iter("choose") if selections[0] in list(choose))
    assert backend_choose.find("otherwise/set-backend-service") is None
    assert responses_under(backend_choose.find("otherwise")) == [500]
    assert sum(1 for _ in root.iter("set-backend-service")) == 2
    assert all(item.get("base-url") is None for item in root.iter("set-backend-service"))


def test_no_unpublished_model_is_exposed():
    text = render_policy([entry(published=False), foundry()], AUTH)
    assert "qwen-finetuned" not in text
    assert "Models.Aks.Invoke" not in text
    root = ET.fromstring(text)
    assert set(routes(root)) == {"foundry-chat"}
    assert listed_roles(root) == {"foundry-chat": "Models.Foundry.Invoke"}

    nothing = ET.fromstring(render_policy([entry(published=False), foundry(published=False)], AUTH))
    assert routes(nothing) == {}
    assert listed_roles(nothing) == {}
    assert responses_under(route_choose(nothing).find("otherwise")) == [404]


def test_model_permissions_apply_to_list_and_invoke():
    models = [entry(), foundry()]
    root = policy(models)
    expected = {model["alias"]: model["requiredRole"] for model in models}
    assert listed_roles(root) == expected
    assert {alias: values["model-role"] for alias, values in routes(root).items()} == expected

    steps = list(inbound(root))
    route_index = steps.index(route_choose(root))
    forbidden = next(
        item for item in steps[route_index + 1 :] if item.tag == "choose" and any(
            '"model-role"' in conditions(when) and '"caller-roles"' in conditions(when) and responses_under(when) == [403]
            for when in item.findall("when")
        )
    )
    backend = next(item for item in steps if item.tag == "choose" and item.find("when/set-backend-service") is not None)
    assert steps.index(forbidden) < steps.index(backend)

    scope = next(when for when in root.iter("when") if "Models.Invoke" in conditions(when))
    assert '"caller-is-delegated"' in conditions(scope)
    assert responses_under(scope) == [403]
    listing = next(when for when in root.iter("when") if '"is-model-list"' in conditions(when))
    assert steps.index(next(item for item in steps if scope in list(item))) < steps.index(next(item for item in steps if listing in list(item)))


def test_token_validation_precedes_model_logic():
    root = policy()
    steps = list(inbound(root))
    assert [item.tag for item in steps[:3]] == ["cors", "base", "validate-azure-ad-token"]
    token = steps[2]
    assert token.get("tenant-id") == AUTH["tenantId"]
    assert token.get("failed-validation-httpcode") == "401"
    assert token.get("output-token-variable-name") == "caller-token"
    assert [item.text for item in token.findall("audiences/audience")] == [AUTH["audience"]]
    unidentified = next(when for when in root.iter("when") if '"caller-key"' in conditions(when) and responses_under(when))
    assert responses_under(unidentified) == [401]


def test_cors_allows_only_the_portal_origin():
    cors = inbound(policy()).find("cors")
    assert [item.text for item in cors.findall("allowed-origins/origin")] == [PORTAL]
    assert cors.get("allow-credentials") == "false"
    assert cors.get("terminate-unmatched-request") == "true"
    assert {item.text for item in cors.findall("allowed-methods/method")} == {"GET", "POST"}
    # The developer portal test console sends Cache-Control and x-ms-client-request-id on every request.
    assert {item.text for item in cors.findall("allowed-headers/header")} == {
        "Authorization",
        "Cache-Control",
        "Content-Type",
        "Ocp-Apim-Subscription-Key",
        "X-Ms-Client-Request-Id",
    }
    assert {item.text for item in cors.findall("expose-headers/header")} == {"x-correlation-id", "Retry-After"}


def test_backend_never_receives_caller_credentials():
    root = policy()
    steps = list(inbound(root))
    backend = next(item for item in steps if item.tag == "choose" and item.find("when/set-backend-service") is not None)
    deleted = {
        item.get("name")
        for item in steps[: steps.index(backend)]
        if item.tag == "set-header" and item.get("exists-action") == "delete"
    }
    assert {"Authorization", "Ocp-Apim-Subscription-Key"} <= deleted
    branches = {re.search(r'== "(\w+)"', conditions(when)).group(1): when for when in backend.findall("when")}
    (identity,) = branches["foundry"].findall("authentication-managed-identity")
    assert identity.get("resource") == "https://cognitiveservices.azure.com"
    assert branches["aks"].find("authentication-managed-identity") is None
    text = render_policy([entry(), foundry()], AUTH).lower()
    assert "api-key" not in text


def test_streaming_is_unbuffered_without_retry_cache_or_estimated_tokens():
    root = policy()
    (forward,) = root.iter("forward-request")
    assert forward.get("buffer-response") == "false"
    assert forward.get("fail-on-error-status-code") == "false"
    assert int(forward.get("timeout")) <= 240
    assert root.find("backend/base") is None
    tags = {item.tag for item in root.iter()}
    for forbidden in (
        "retry",
        "cache-lookup",
        "cache-store",
        "llm-semantic-cache-lookup",
        "azure-openai-semantic-cache-lookup",
        "llm-token-limit",
        "azure-openai-token-limit",
        "llm-emit-token-metric",
        "validate-content",
        "log-to-eventhub",
        "trace",
    ):
        assert forbidden not in tags


def test_capability_gates_reject_unsupported_requests():
    root = policy([entry(capabilities={"chat": True, "streaming": False, "tools": False})])
    values = routes(root)["qwen-finetuned"]
    assert (values["model-streaming"], values["model-tools"]) == ("@(false)", "@(false)")
    gates = {
        name: next(when for when in root.iter("when") if f'"{name}"' in conditions(when) and responses_under(when))
        for name in ("model-streaming", "model-tools")
    }
    assert '"request-streams"' in conditions(gates["model-streaming"])
    assert '"request-uses-tools"' in conditions(gates["model-tools"])
    assert all(responses_under(when) == [400] for when in gates.values())
    tools = next(item for item in root.iter("set-variable") if item.get("name") == "request-uses-tools").get("value")
    for field in ('"tools"', '"tool_choice"', '"functions"', '"function_call"'):
        assert field in tools


def test_rate_limit_is_per_model_and_caller():
    limits = list(policy().iter("rate-limit-by-key"))
    assert len(limits) == 2
    for limit in limits:
        assert limit.get("calls") == "{{model-api-calls-per-minute}}"
        assert limit.get("renewal-period") == "60"
        assert '"caller-key"' in limit.get("counter-key")
    invoke = next(limit for limit in limits if '"requested-model"' in limit.get("counter-key"))
    assert invoke.get("retry-after-header-name") == "Retry-After"
    key = next(item for item in policy().iter("set-variable") if item.get("name") == "caller-key").get("value")
    assert '"tid"' in key and '"oid"' in key
    assert {limit.get("calls") for limit in policy(calls_per_minute=5).iter("rate-limit-by-key")} == {"5"}


def test_errors_carry_a_correlation_id():
    root = policy()
    for response in root.iter("return-response"):
        headers = {item.get("name"): item for item in response.findall("set-header")}
        assert headers["x-correlation-id"].find("value").text == "@(context.RequestId.ToString())"
        if status_of(response) >= 400:
            assert "correlation_id" in response.find("set-body").text
    for section in ("outbound", "on-error"):
        assert any(item.get("name") == "x-correlation-id" for item in root.find(section).findall("set-header"))
    failures = {
        re.search(r'Reason == "(\w+)"', conditions(when)).group(1): responses_under(when)
        for when in root.find("on-error").iter("when")
    }
    assert failures == {"Timeout": [504], "BackendConnectionFailure": [502]}


def test_model_alias_is_rewritten_to_the_backend_model():
    root = policy([entry(), foundry()])
    assert routes(root)["foundry-chat"]["backend-model"] == "gpt-4o-mini-prod"
    assert routes(root)["qwen-finetuned"]["backend-model"] == "qwen-finetuned"
    rewrite = next(item for item in inbound(root).iter("set-body") if '"backend-model"' in (item.text or ""))
    assert 'body["model"]' in rewrite.text
    (uri,) = root.iter("rewrite-uri")
    assert (uri.get("template"), uri.get("copy-unmatched-params")) == ("/chat/completions", "false")


def test_backend_ids_can_be_redirected_for_isolated_tests():
    root = policy([entry()], backend_ids={"aks": "live-stream", "foundry": "foundry"})
    assert {item.get("backend-id") for item in root.iter("set-backend-service")} == {"live-stream", "foundry"}


@pytest.mark.parametrize(
    "models, auth, options",
    [
        ([entry()], {**AUTH, "tenantId": "common"}, {}),
        ([entry()], {**AUTH, "audience": 'api://x" onload="'}, {}),
        ([entry()], {**AUTH, "audience": "configure-api-audience"}, {}),
        ([entry()], {**AUTH, "allowedOrigins": ["*"]}, {}),
        ([entry()], {**AUTH, "allowedOrigins": ["http://portal.example.com"]}, {}),
        ([entry()], {**AUTH, "allowedOrigins": [PORTAL + "/signin"]}, {}),
        ([entry()], {**AUTH, "allowedOrigins": []}, {}),
        ([entry(requiredRole='Models") || true || ("')], AUTH, {}),
        ([entry(requiredRole="Models Aks")], AUTH, {}),
        ([entry(alias='qwen"); return null; //')], AUTH, {}),
        ([entry(backendModel="a<b")], AUTH, {}),
        ([entry(), entry()], AUTH, {}),
        ([entry(backend="openai")], AUTH, {}),
        ([entry()], AUTH, {"calls_per_minute": 0}),
        ([entry()], AUTH, {"backend_ids": {"aks": "bad id"}}),
    ],
)
def test_unsafe_values_are_rejected(models, auth, options):
    with pytest.raises(ConfigurationError):
        render_policy(models, auth, **options)


def test_rendered_policy_is_well_formed_and_stable():
    text = render_policy([entry(), foundry()], AUTH)
    assert text == render_policy([entry(), foundry()], AUTH)
    assert "${" not in text
    ET.fromstring(text)


# --- OpenAPI contract ---


def test_openapi_exposes_only_models_and_chat_completions():
    spec = yaml.safe_load((ROOT / "platform/apim/openapi.yaml").read_text())
    assert spec["openapi"].startswith("3.0")
    assert "servers" not in spec, "APIM import turns servers[0] into a default backend"
    assert {path: set(item) for path, item in spec["paths"].items()} == {
        "/v1/models": {"get"},
        "/v1/chat/completions": {"post"},
    }
    operation_ids = {item["operationId"] for path in spec["paths"].values() for item in path.values()}
    assert operation_ids == {"listModels", "createChatCompletion"}
    schemes = spec["components"]["securitySchemes"]
    assert schemes["entra"] == {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}


# --- configuration and CLI ---


def outputs(gpu_enabled=True, foundry_deployment="gpt-4o-mini-prod"):
    strings = {
        "resourceGroup": "rg-example",
        "location": "eastus2",
        "aksName": "aks-example",
        "acrLoginServer": "example.azurecr.io",
        "storageAccountName": "examplemodels",
        "trainingIdentityClientId": "11111111-1111-1111-1111-111111111111",
        "servingIdentityClientId": "22222222-2222-2222-2222-222222222222",
        "tlsIdentityClientId": "33333333-3333-3333-3333-333333333333",
        "keyVaultName": "kv-example",
        "apimName": "apim-example",
        "apimGatewayUrl": "https://example.azure-api.net",
        "apimPortalUrl": PORTAL + "/",
        "foundryEndpoint": "https://example.openai.azure.com/openai/v1/",
        "privateServingHostname": "models.internal.example.com",
        "privateServingIp": "10.40.0.100",
    }
    return {
        **{name: {"type": "String", "value": value} for name, value in strings.items()},
        "gpuEnabled": {"type": "Bool", "value": gpu_enabled},
        "foundryDeploymentName": {"type": "String", "value": foundry_deployment},
        "gpuPriority": {"type": "String", "value": "Regular"},
        "trainMaxCount": {"type": "Int", "value": 4},
        "serveMaxCount": {"type": "Int", "value": 2},
        "operatorIpRanges": {"type": "Array", "value": []},
    }


def write(path, value):
    path.write_text(json.dumps(value))
    return path


def test_repository_auth_config_must_be_configured(tmp_path):
    context = load_context(write(tmp_path / "context.json", outputs()))
    with pytest.raises(ConfigurationError, match="tenantId"):
        load_auth(ROOT / "config/api-auth.json", context)


def test_cors_origin_comes_from_the_developer_portal(tmp_path):
    context = load_context(write(tmp_path / "context.json", outputs()))
    auth = load_auth(write(tmp_path / "auth.json", {"tenantId": AUTH["tenantId"], "audience": AUTH["audience"]}), context)
    assert auth == AUTH


FAKE_AZ = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$CALL_LOG"
previous=""
for arg in "$@"; do
  if [[ "$previous" == "--body" && "$arg" == @* ]]; then cp "${arg#@}" "$CALL_LOG.body"; fi
  previous="$arg"
done
"""


@pytest.fixture
def cli(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "az"
    fake.write_text(FAKE_AZ)
    fake.chmod(0o755)
    log = tmp_path / "calls.log"
    auth = write(tmp_path / "auth.json", {"tenantId": AUTH["tenantId"], "audience": AUTH["audience"]})

    def run(models, *extra, **context_options):
        context = write(tmp_path / "context.json", outputs(**context_options))
        catalog = write(tmp_path / "models.json", {"schemaVersion": 1, "models": models})
        result = subprocess.run(
            [sys.executable, "-m", "scripts.model_api", "--context", str(context), "--models", str(catalog), "--auth", str(auth), *extra],
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "CALL_LOG": str(log)},
            cwd=ROOT,
            check=False,
        )
        calls = log.read_text().splitlines() if log.exists() else []
        body = Path(f"{log}.body")
        return result, calls, json.loads(body.read_text()) if body.exists() else None

    return run


def test_cli_dry_run_prints_policy_without_azure_calls(cli):
    result, calls, _ = cli([entry(), foundry()], "--dry-run")
    assert result.returncode == 0, result.stderr
    assert calls == []
    assert set(routes(ET.fromstring(result.stdout))) == {"qwen-finetuned", "foundry-chat"}


@pytest.mark.parametrize(
    "models, context_options, message",
    [
        ([entry()], {"gpu_enabled": False}, "AKS GPU execution is disabled"),
        ([foundry()], {"foundry_deployment": None}, "Foundry model deployment is disabled"),
        ([foundry()], {"foundry_deployment": "other-deployment"}, "foundryDeploymentName"),
    ],
)
def test_cli_refuses_published_models_without_a_backend(cli, models, context_options, message):
    result, calls, _ = cli(models, **context_options)
    assert result.returncode == 2
    assert message in result.stderr
    assert calls == []


def test_cli_allows_unpublished_models_on_disabled_backends(cli):
    result, _, body = cli([entry(published=False), foundry(published=False)], gpu_enabled=False, foundry_deployment=None)
    assert result.returncode == 0, result.stderr
    assert routes(ET.fromstring(body["properties"]["value"])) == {}


def test_cli_replaces_the_model_api_policy(cli):
    result, calls, body = cli([entry(), foundry()])
    assert result.returncode == 0, result.stderr
    (call,) = calls
    assert call.startswith("rest --method put --url ")
    assert (
        "https://management.azure.com/subscriptions/{subscriptionId}/resourceGroups/rg-example/providers/"
        "Microsoft.ApiManagement/service/apim-example/apis/model-api/policies/policy?api-version=2024-05-01"
    ) in call
    assert body["properties"]["format"] == "xml"
    assert body["properties"]["value"] == render_policy([entry(), foundry()], AUTH)
    assert "qwen-finetuned" in result.stdout and "foundry-chat" in result.stdout
