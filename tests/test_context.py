import json

import pytest

from scripts.lib.context import ConfigurationError, load_context, load_models, require_backend


def outputs():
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
        "apimPortalUrl": "https://example.developer.azure-api.net",
        "foundryEndpoint": "https://example.openai.azure.com",
        "privateServingHostname": "models.internal.example.com",
        "privateServingIp": "10.40.0.100",
    }
    return {
        **{name: {"type": "String", "value": value} for name, value in strings.items()},
        "gpuEnabled": {"type": "Bool", "value": False},
        "foundryDeploymentName": {"type": "String", "value": None},
        "gpuPriority": {"type": "String", "value": "Regular"},
        "trainMaxCount": {"type": "Int", "value": 4},
        "serveMaxCount": {"type": "Int", "value": 2},
        "operatorIpRanges": {"type": "Array", "value": []},
    }


def save(tmp_path, value):
    path = tmp_path / "input.json"
    path.write_text(json.dumps(value))
    return path


def test_missing_required_output_fails(tmp_path):
    data = outputs()
    del data["storageAccountName"]
    with pytest.raises(ConfigurationError, match="storageAccountName"):
        load_context(save(tmp_path, data))


@pytest.mark.parametrize("backend", ["aks", "foundry"])
def test_disabled_backend_is_not_usable(tmp_path, backend):
    context = load_context(save(tmp_path, outputs()))
    with pytest.raises(ConfigurationError, match="disabled"):
        require_backend(context, backend)


def test_false_string_does_not_enable_gpu(tmp_path):
    data = outputs()
    data["gpuEnabled"]["value"] = "false"
    with pytest.raises(ConfigurationError, match="gpuEnabled"):
        load_context(save(tmp_path, data))


def test_context_reads_arm_envelope_and_enabled_backend(tmp_path):
    data = outputs()
    data["gpuEnabled"]["value"] = True
    data["foundryDeploymentName"]["value"] = "approved-deployment"
    context = load_context(save(tmp_path, data))
    require_backend(context, "aks")
    require_backend(context, "foundry")
    assert context.storageAccountName == "examplemodels"
    assert context.apimName == "apim-example"


def test_context_reads_the_validation_profile(tmp_path):
    data = outputs()
    data["gpuPriority"]["value"] = "Spot"
    data["trainMaxCount"]["value"] = 2
    data["operatorIpRanges"]["value"] = ["203.0.113.10/32"]
    context = load_context(save(tmp_path, data))
    assert (context.gpuPriority, context.trainMaxCount, context.serveMaxCount) == ("Spot", 2, 2)
    assert context.operatorIpRanges == ("203.0.113.10/32",)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("gpuPriority", "spot"),
        ("trainMaxCount", True),
        ("trainMaxCount", 0),
        ("serveMaxCount", "2"),
        ("operatorIpRanges", "203.0.113.10/32"),
        ("operatorIpRanges", [""]),
    ],
)
def test_invalid_profile_outputs_fail(tmp_path, key, value):
    data = outputs()
    data[key]["value"] = value
    with pytest.raises(ConfigurationError, match=key):
        load_context(save(tmp_path, data))


def model(**updates):
    return {
        "alias": "qwen-finetuned",
        "backend": "aks",
        "backendModel": "qwen-finetuned",
        "requiredRole": "Models.Aks.Invoke",
        "capabilities": {"chat": True, "streaming": True, "tools": False},
        "published": False,
        "artifactRevision": None,
        **updates,
    }


@pytest.mark.parametrize(
    "models",
    [
        [model(), model()],
        [model(published=True)],
        [model(backend="unregistered")],
        [model(requiredRole="")],
        [model(published="false")],
    ],
)
def test_invalid_model_catalog_fails_closed(tmp_path, models):
    with pytest.raises(ConfigurationError):
        load_models(save(tmp_path, {"schemaVersion": 1, "models": models}))


def test_valid_catalog_preserves_publication_permissions(tmp_path):
    entries = [model(published=True, artifactRevision="run-001")]
    assert load_models(save(tmp_path, {"schemaVersion": 1, "models": entries})) == entries
