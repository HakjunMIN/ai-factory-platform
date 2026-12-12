import json
import os
import shutil
import subprocess
import sys
from email.message import Message
from pathlib import Path

import pytest

from tests.fixtures.stream_backend import StreamBackend, assert_streamed_incrementally, read_sse

ROOT = Path(__file__).resolve().parents[1]


# --- live guard (tests/live/conftest.py) ---


PROBE = """
LIVE_REQUIRED_ENV = ("PROBE_TOKEN",)


def test_probe(live_context):
    assert live_context.apimName == "apim-example"
"""


def context_outputs():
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
        "foundryEndpoint": "https://example.openai.azure.com/openai/v1/",
        "privateServingHostname": "models.internal.example.com",
        "privateServingIp": "10.40.0.100",
    }
    return {
        **{name: {"type": "String", "value": value} for name, value in strings.items()},
        "gpuEnabled": {"type": "Bool", "value": True},
        "foundryDeploymentName": {"type": "String", "value": None},
        "gpuPriority": {"type": "String", "value": "Regular"},
        "trainMaxCount": {"type": "Int", "value": 4},
        "serveMaxCount": {"type": "Int", "value": 2},
        "operatorIpRanges": {"type": "Array", "value": []},
    }


@pytest.fixture
def live_project(tmp_path):
    live = tmp_path / "tests" / "live"
    live.mkdir(parents=True)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    shutil.copy(ROOT / "tests/conftest.py", tmp_path / "tests" / "conftest.py")
    shutil.copy(ROOT / "tests/live/conftest.py", live / "conftest.py")
    (live / "test_probe.py").write_text(PROBE)
    context = tmp_path / "deployment.json"
    context.write_text(json.dumps(context_outputs()))
    environment = {key: value for key, value in os.environ.items() if key != "PROBE_TOKEN"}

    def run(*args, env=None, target="tests/live"):
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rs", target, *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            env={**environment, "PYTHONPATH": str(ROOT), **(env or {})},
            check=False,
        )

    return run, context


def test_live_tests_skip_without_run_live(live_project):
    run, _ = live_project
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 skipped" in result.stdout
    assert "not executed" in result.stdout


def test_run_live_without_context_is_an_error(live_project):
    run, _ = live_project
    result = run("--run-live")
    assert result.returncode == 4
    assert "--context" in result.stderr
    assert "passed" not in result.stdout


def test_run_live_is_accepted_from_the_project_root(live_project):
    run, _ = live_project
    result = run("--run-live", target="tests")
    assert "unrecognized arguments" not in result.stderr
    assert result.returncode == 4
    assert "--context" in result.stderr


def test_run_live_with_unreadable_context_is_an_error(live_project, tmp_path):
    run, _ = live_project
    broken = tmp_path / "broken.json"
    broken.write_text(
        json.dumps(
            {
                "resourceGroup": {"type": "String", "value": "rg"},
                "location": {"type": "String", "value": "eastus2"},
                "foundryDeploymentName": {"type": "String", "value": None},
            }
        )
    )
    result = run("--run-live", "--context", str(broken), env={"PROBE_TOKEN": "x"})
    assert result.returncode == 4
    assert "aksName" in result.stderr


def test_run_live_without_credentials_is_an_error(live_project):
    run, context = live_project
    result = run("--run-live", "--context", str(context))
    assert result.returncode == 4
    assert "PROBE_TOKEN" in result.stderr


def test_run_live_runs_with_context_and_credentials(live_project):
    run, context = live_project
    result = run("--run-live", "--context", str(context), env={"PROBE_TOKEN": "x"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


END_TO_END_INPUTS = (
    "LIVE_TRAINING_IMAGE",
    "LIVE_EVALUATION_IMAGE",
    "LIVE_SERVING_IMAGE",
    "LIVE_DATASET_REVISION",
    "MODEL_API_TOKEN",
    "MODEL_API_SUBSCRIPTION_KEY",
)


@pytest.fixture
def end_to_end(live_project, tmp_path):
    run, context = live_project
    (tmp_path / "tests/live/test_probe.py").unlink()
    shutil.copy(ROOT / "tests/live/test_training_to_serving.py", tmp_path / "tests/live")
    unset = {name: "" for name in END_TO_END_INPUTS}

    def run_with(gpu_enabled):
        outputs = context_outputs()
        outputs["gpuEnabled"]["value"] = gpu_enabled
        context.write_text(json.dumps(outputs))
        return run("--run-live", "--context", str(context), env=unset)

    return run_with


def test_training_to_serving_without_gpus_is_reported_not_executed(end_to_end):
    result = end_to_end(gpu_enabled=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 skipped" in result.stdout
    assert "not executed: the deployment has gpuEnabled false" in result.stdout


def test_training_to_serving_with_gpus_fails_on_missing_inputs_instead_of_skipping(end_to_end):
    result = end_to_end(gpu_enabled=True)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "skipped" not in result.stdout
    assert all(name in result.stdout for name in END_TO_END_INPUTS), result.stdout


# --- streaming test backend ---


def chat(content="hello", stream=True):
    return {"model": "qwen-finetuned", "stream": stream, "messages": [{"role": "user", "content": content}]}


def test_stream_backend_spaces_three_events():
    with StreamBackend(interval=0.5) as backend:
        status, _, events = read_sse(f"{backend.url}/chat/completions", chat())
    assert status == 200
    data = [payload for _, payload in events]
    assert data[-1] == "[DONE]"
    chunks = [(seen, json.loads(payload)) for seen, payload in events[:-1]]
    assert len(chunks) == 3
    assert chunks[-1][0] - chunks[0][0] >= 0.8
    assert {chunk["model"] for _, chunk in chunks} == {"qwen-finetuned"}
    assert backend.requests == [
        {
            "path": "/v1/chat/completions",
            "model": "qwen-finetuned",
            "stream": True,
            "authorization": False,
            "subscriptionKey": False,
            "tools": False,
            "lastRole": "user",
            "includeUsage": False,
            "maxCompletionTokens": None,
        }
    ]


def test_incremental_check_rejects_a_buffered_stream():
    buffered = [
        (5.0, json.dumps({"choices": [{"delta": {"content": "a"}}]})),
        (5.001, json.dumps({"choices": [{"delta": {"content": "b"}}]})),
        (5.001, "[DONE]"),
    ]
    with pytest.raises(AssertionError, match="buffered"):
        assert_streamed_incrementally(buffered)


def test_incremental_check_accepts_spaced_events():
    with StreamBackend(interval=0.1) as backend:
        _, _, events = read_sse(f"{backend.url}/chat/completions", chat())
    assert_streamed_incrementally(events)


def test_stream_backend_can_fail_mid_stream():
    with StreamBackend(interval=0.1) as backend:
        status, _, events = read_sse(f"{backend.url}/chat/completions", chat("fail-mid-stream"))
    assert status == 200
    first, failure = (json.loads(payload) for _, payload in events)
    assert first["model"] == "qwen-finetuned"
    assert failure["error"]["code"] == "backend_interrupted"
    assert len(backend.requests) == 1


def test_stream_backend_records_forwarded_credentials():
    with StreamBackend(interval=0.0) as backend:
        read_sse(
            f"{backend.url}/chat/completions",
            chat(stream=False),
            headers={"Authorization": "Bearer caller", "Ocp-Apim-Subscription-Key": "key"},
        )
    (request,) = backend.requests
    assert (request["authorization"], request["subscriptionKey"], request["stream"]) == (True, True, False)


def gateway_responses(*items):
    from tests.live.test_gateway import Response

    responses = [Response(status, Message(), body.encode()) for status, body in items]
    calls = []

    def fetch(url, key=None):
        calls.append((url, key))
        return responses.pop(0)

    return fetch, calls


def test_gateway_wait_returns_once_the_new_api_and_key_are_served():
    from tests.live.test_gateway import wait_until_served

    fetch, calls = gateway_responses(
        (404, '{ "statusCode": 404, "message": "Resource not found" }'),
        (401, '{ "statusCode": 401, "message": "Access denied due to invalid subscription key." }'),
        (401, '{"error": {"code": "invalid_token"}}'),
    )
    wait_until_served("https://gw/api/v1/models", "key", fetch=fetch, sleep=lambda _: None, clock=iter(range(100)).__next__)
    assert calls == [("https://gw/api/v1/models", "key")] * 3


def test_gateway_wait_fails_when_the_api_is_never_served():
    from tests.live.test_gateway import wait_until_served

    fetch, _ = gateway_responses(*[(404, "Resource not found")] * 5)
    with pytest.raises(AssertionError, match="not served"):
        wait_until_served(
            "https://gw/api/v1/models", "key", timeout=3, fetch=fetch, sleep=lambda _: None, clock=iter(range(100)).__next__
        )


def jwt_expiring_at(exp):
    import base64

    claims = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"header.{claims}.signature"


def test_caller_token_is_kept_while_it_has_time_left():
    from tests.live.test_training_to_serving import caller_token

    token = jwt_expiring_at(1_000)
    acquired = []
    assert caller_token(token, "aud", now=lambda: 800, acquire=acquired.append) == token
    assert acquired == []


def test_caller_token_is_reacquired_for_the_api_audience_when_it_nearly_expired():
    from tests.live.test_training_to_serving import caller_token

    scopes = []

    def acquire(scope):
        scopes.append(scope)
        return "fresh"

    assert caller_token(jwt_expiring_at(1_000), "api-app-id", now=lambda: 950, acquire=acquire) == "fresh"
    assert scopes == ["api-app-id/.default"]
