import json
import subprocess
import xml.etree.ElementTree as ET

import pytest

from scripts import publish_model
from scripts.lib.context import ConfigurationError, load_context, load_models
from scripts.publish_model import PublicationError, assert_publishable, observe_foundry, publish
from tests.test_apim_policy import AUTH, entry, foundry, outputs, routes, write
from tests.test_status import fake_serving_kubectl, healthy, rayservice


def observed(model="qwen-finetuned", revision="run-002", ready=True):
    return {"ready": ready, "backendModel": model, "artifactRevision": revision}


@pytest.mark.parametrize(
    ("candidate", "state"),
    [
        (entry(artifactRevision="run-002"), observed(revision="run-001")),
        (entry(artifactRevision="run-002"), observed(revision=None)),
        (entry(artifactRevision="run-002"), observed(ready=False)),
        (entry(artifactRevision="run-002"), observed(model="qwen-base")),
        (entry(artifactRevision=None), observed(revision=None)),
        (foundry(), observed("gpt-4o-mini-prod", None, ready=False)),
        (foundry(), observed("gpt-4o", None)),
    ],
    ids=["wrong-revision", "mixed-revisions", "not-ready", "other-model", "aks-without-revision", "foundry-not-ready", "foundry-other-deployment"],
)
def test_publish_requires_ready_matching_revision(candidate, state):
    with pytest.raises(PublicationError):
        assert_publishable(candidate, state)


def test_ready_matching_backends_are_publishable():
    assert_publishable(entry(artifactRevision="run-002"), observed())
    assert_publishable(foundry(), observed("gpt-4o-mini-prod", None))


@pytest.fixture
def deployment(tmp_path):
    context = load_context(write(tmp_path / "context.json", outputs()))
    catalog = write(
        tmp_path / "models.json",
        {"schemaVersion": 1, "models": [foundry(), entry(published=False, artifactRevision=None)]},
    )
    return context, catalog


def kubectl_failed(candidate):
    raise RuntimeError("kubectl: connection refused")


@pytest.mark.parametrize(
    ("observe", "apply_fails", "error"),
    [
        (lambda candidate: observed(revision="run-001"), False, PublicationError),
        (lambda candidate: observed(ready=False), False, PublicationError),
        (kubectl_failed, False, RuntimeError),
        (lambda candidate: observed(), True, RuntimeError),
    ],
    ids=["wrong-revision", "not-ready", "observe-failed", "policy-apply-failed"],
)
def test_publish_failure_keeps_previous_catalog(deployment, observe, apply_fails, error):
    context, catalog = deployment
    catalog_before = catalog.read_bytes()
    applied = []

    def apply(context, xml):
        applied.append(xml)
        if apply_fails:
            raise RuntimeError("az rest: 409 conflict")

    with pytest.raises(error):
        publish(catalog, "qwen-finetuned", "run-002", context, AUTH, observe, apply)
    catalog_after = catalog.read_bytes()
    assert catalog_after == catalog_before
    assert len(applied) == (1 if apply_fails else 0)
    assert sorted(path.name for path in catalog.parent.iterdir()) == ["context.json", "models.json"]


def test_catalog_is_saved_only_after_the_policy_is_applied(deployment):
    context, catalog = deployment
    during_apply = []

    def apply(context, xml):
        during_apply.append((load_models(catalog), xml))

    models = publish(catalog, "qwen-finetuned", "run-002", context, AUTH, lambda candidate: observed(), apply)
    ((saved, xml),) = during_apply
    assert [model["published"] for model in saved] == [True, False]
    assert set(routes(ET.fromstring(xml))) == {"foundry-chat", "qwen-finetuned"}
    assert load_models(catalog) == models
    qwen = models[1]
    assert (qwen["published"], qwen["artifactRevision"]) == (True, "run-002")
    assert json.loads(catalog.read_text())["schemaVersion"] == 1


@pytest.mark.parametrize(
    ("alias", "revision", "message"),
    [
        ("missing-model", "run-002", "missing-model"),
        ("qwen-finetuned", None, "--revision"),
        ("foundry-chat", "run-002", "--revision"),
    ],
)
def test_configuration_errors_stop_before_observing(deployment, alias, revision, message):
    context, catalog = deployment
    catalog_before = catalog.read_bytes()
    observed_calls = []
    with pytest.raises(ConfigurationError, match=message):
        publish(catalog, alias, revision, context, AUTH, observed_calls.append, lambda context, xml: None)
    assert observed_calls == []
    assert catalog.read_bytes() == catalog_before


def test_foundry_alias_must_name_the_deployed_model(tmp_path):
    context = load_context(write(tmp_path / "context.json", outputs(foundry_deployment="gpt-4o-prod")))
    catalog = write(tmp_path / "models.json", {"schemaVersion": 1, "models": [foundry(published=False)]})
    with pytest.raises(ConfigurationError, match="gpt-4o-prod"):
        publish(catalog, "foundry-chat", None, context, AUTH, lambda candidate: observed("gpt-4o-mini-prod", None), lambda c, x: None)


@pytest.mark.parametrize(("state", "ready"), [("Succeeded", True), ("Creating", False), ("Failed", False)])
def test_foundry_readiness_reads_the_deployment_state(tmp_path, state, ready):
    context = load_context(write(tmp_path / "context.json", outputs()))
    calls = []

    def az(args):
        calls.append(args)
        body = {"name": "gpt-4o-mini-prod", "properties": {"provisioningState": state}}
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(body), stderr="")

    assert observe_foundry(context, "gpt-4o-mini-prod", az=az) == observed("gpt-4o-mini-prod", None, ready)
    (command,) = calls
    assert command[:4] == ["cognitiveservices", "account", "deployment", "show"]
    options = dict(zip(command[4::2], command[5::2]))
    # foundry.bicep sets customSubDomainName to the account name, so the endpoint host names the account.
    assert options["--name"] == "example"
    assert options["--resource-group"] == "rg-example"
    assert options["--deployment-name"] == "gpt-4o-mini-prod"


@pytest.mark.parametrize(("revision", "code"), [("run-002", 0), ("run-003", 3)])
def test_cli_publishes_only_the_serving_revision(monkeypatch, capsys, tmp_path, revision, code):
    context = write(tmp_path / "context.json", outputs())
    catalog = write(tmp_path / "models.json", {"schemaVersion": 1, "models": [foundry(), entry(published=False, artifactRevision=None)]})
    auth = write(tmp_path / "auth.json", {"tenantId": AUTH["tenantId"], "audience": AUTH["audience"]})
    catalog_before = catalog.read_bytes()
    kubectl, kubectl_calls = fake_serving_kubectl(rayservice(), healthy(revision="run-002"))
    az_calls = []
    monkeypatch.setattr(publish_model, "run_kubectl", kubectl)
    monkeypatch.setattr(publish_model, "run_az", lambda args: az_calls.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    argv = ["publish_model", "--context", str(context), "--models", str(catalog), "--auth", str(auth)]
    monkeypatch.setattr("sys.argv", [*argv, "--alias", "qwen-finetuned", "--revision", revision])
    assert publish_model.main() == code
    output = capsys.readouterr()
    assert kubectl_calls and all(call[-2:] == ["--context", "aks-example"] for call in kubectl_calls)
    if code == 0:
        assert [call[:3] for call in az_calls] == [["rest", "--method", "put"]]
        assert load_models(catalog)[1]["artifactRevision"] == "run-002"
        assert "qwen-finetuned" in output.out
    else:
        assert az_calls == []
        assert catalog.read_bytes() == catalog_before
        assert "run-002" in output.err and "run-003" in output.err
