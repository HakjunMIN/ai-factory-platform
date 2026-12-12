"""Live checks of the model API policy on a deployed APIM; see docs/guides/06-model-api.md.

Each run imports a separate API (`ai-live-<suffix>`) whose aliases all route to the streaming test backend, so
no Foundry managed identity token is ever sent to the test host. The API, backend and subscription are deleted
afterwards. The policy is the one scripts/model_api.py renders, with only the backend id and limit changed.
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from email.message import Message
from pathlib import Path
from typing import NamedTuple

import pytest

from scripts.lib.apim import apply_policy, load_auth, render_policy
from tests.fixtures.stream_backend import read_sse

LIVE_REQUIRED_ENV = (
    "MODEL_API_TOKEN",
    "MODEL_API_RESTRICTED_TOKEN",
    "MODEL_API_EXPIRED_TOKEN",
    "MODEL_API_STREAM_BACKEND_URL",
)
ROOT = Path(__file__).resolve().parents[2]
API_VERSION = "2024-05-01"
CALLS_PER_MINUTE = 5


def live_entry(alias, role="Models.Aks.Invoke", streaming=True):
    return {
        "alias": alias,
        "backend": "aks",
        "backendModel": alias,
        "requiredRole": role,
        "capabilities": {"chat": True, "streaming": streaming, "tools": False},
        "published": True,
        "artifactRevision": "live-test",
    }


def live_models(suffix):
    # rate-limit-by-key counters are shared by the whole APIM service, so the aliases that are called with a
    # valid token are unique per run; qwen-finetuned is only ever called by a caller without its role (403).
    return [
        live_entry("qwen-finetuned"),
        live_entry(f"live-foundry-role-{suffix}", role="Models.Foundry.Invoke"),
        live_entry(f"live-stream-{suffix}"),
        live_entry(f"live-rate-limit-{suffix}"),
    ]


class Response(NamedTuple):
    status_code: int
    headers: Message
    body: bytes


def az(*args, parse=True):
    result = subprocess.run(["az", *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"az {' '.join(args[:3])} failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if parse and result.stdout.strip() else None


def management_url(context, path, query=""):
    return (
        "https://management.azure.com/subscriptions/{subscriptionId}"
        f"/resourceGroups/{context.resourceGroup}/providers/Microsoft.ApiManagement/service/{context.apimName}"
        f"/{path}?api-version={API_VERSION}{query}"
    )


def put(context, path, properties):
    body = json.dumps({"properties": properties})
    return az("rest", "--method", "put", "--url", management_url(context, path), "--body", body)


def wait_until_served(url, key, timeout=180, interval=5, fetch=None, sleep=time.sleep, clock=time.monotonic):
    """Waits until the gateway serves a newly created API and subscription; both take seconds to propagate."""
    fetch = fetch or call
    deadline = clock() + timeout
    while True:
        response = fetch(url, key=key)
        if response.status_code != 404 and b"subscription key" not in response.body:
            return
        if clock() >= deadline:
            raise AssertionError(f"{url} not served after {timeout}s: {response.status_code} {response.body[:200]!r}")
        sleep(interval)


@pytest.fixture(scope="module")
def live_api(live_context):
    suffix = uuid.uuid4().hex[:8]
    api_id = backend_id = subscription_id = f"ai-live-{suffix}"
    backend_url = os.environ["MODEL_API_STREAM_BACKEND_URL"].rstrip("/")
    auth = load_auth(ROOT / "config/api-auth.json", live_context)
    cleanup = []
    try:
        put(live_context, f"backends/{backend_id}", {"protocol": "http", "url": backend_url, "description": "live test"})
        cleanup.append(f"backends/{backend_id}")
        az(
            "apim", "api", "import",
            "--resource-group", live_context.resourceGroup,
            "--service-name", live_context.apimName,
            "--api-id", api_id,
            "--path", api_id,
            "--display-name", f"AI Models live test {suffix}",
            "--protocols", "https",
            "--subscription-required", "true",
            "--specification-format", "OpenApi",
            "--specification-path", str(ROOT / "platform/apim/openapi.yaml"),
        )
        cleanup.insert(0, f"apis/{api_id}")
        policy = render_policy(
            live_models(suffix),
            auth,
            backend_ids={"aks": backend_id, "foundry": "foundry"},
            calls_per_minute=CALLS_PER_MINUTE,
        )
        apply_policy(live_context, policy, api_id=api_id)
        put(live_context, f"subscriptions/{subscription_id}", {"scope": f"/apis/{api_id}", "displayName": api_id, "state": "active"})
        cleanup.insert(0, f"subscriptions/{subscription_id}")
        secrets = az("rest", "--method", "post", "--url", management_url(live_context, f"subscriptions/{subscription_id}/listSecrets"))
        base = f"{live_context.apimGatewayUrl.rstrip('/')}/{api_id}/v1"
        wait_until_served(f"{base}/models", secrets["primaryKey"])
        yield {
            "base": base,
            "key": secrets["primaryKey"],
            "backend": backend_url,
            "portal": auth["allowedOrigins"][0],
            "stream_model": f"live-stream-{suffix}",
            "limited_model": f"live-rate-limit-{suffix}",
        }
    finally:
        failures = []
        for path in cleanup:
            query = "&deleteRevisions=true" if path.startswith("apis/") else ""
            try:
                az("rest", "--method", "delete", "--url", management_url(live_context, path, query), parse=False)
            except RuntimeError as error:
                failures.append(str(error))
        assert not failures, f"live test resources left behind: {failures}"


def call(url, method="GET", token=None, key=None, body=None, headers=None):
    request_headers = dict(headers or {})
    if token:
        request_headers["Authorization"] = f"Bearer {token}"
    if key:
        request_headers["Ocp-Apim-Subscription-Key"] = key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - URL from the deployment
            return Response(response.status, response.headers, response.read())
    except urllib.error.HTTPError as error:
        with error:
            return Response(error.code, error.headers, error.read())


def chat(model, content="Say hello.", stream=False):
    return {"model": model, "stream": stream, "messages": [{"role": "user", "content": content}]}


def backend_requests(live_api, method="GET"):
    request = urllib.request.Request(f"{live_api['backend']}/requests", method=method)
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - test backend URL
        return json.loads(response.read())


def management_token():
    token = az("account", "get-access-token", "--resource", "https://management.azure.com/")
    return token["accessToken"]


TOKENS = {
    "missing": lambda: None,
    "expired": lambda: os.environ["MODEL_API_EXPIRED_TOKEN"],
    "wrong-audience": management_token,
}


def models_url(live_api):
    return f"{live_api['base']}/models"


def chat_url(live_api):
    return f"{live_api['base']}/chat/completions"


@pytest.mark.parametrize("token", sorted(TOKENS))
def test_invalid_tokens_are_rejected_with_401(live_api, token):
    response = call(models_url(live_api), token=TOKENS[token](), key=live_api["key"])
    assert response.status_code == 401


def test_valid_token_without_subscription_key_is_rejected(live_api):
    response = call(models_url(live_api), token=os.environ["MODEL_API_TOKEN"])
    assert response.status_code == 401


def test_model_list_and_invoke_follow_app_roles(live_api):
    full = call(models_url(live_api), token=os.environ["MODEL_API_TOKEN"], key=live_api["key"])
    assert full.status_code == 200
    assert "qwen-finetuned" in {item["id"] for item in json.loads(full.body)["data"]}

    restricted = call(models_url(live_api), token=os.environ["MODEL_API_RESTRICTED_TOKEN"], key=live_api["key"])
    assert restricted.status_code == 200
    allowed_aliases = {item["id"] for item in json.loads(restricted.body)["data"]}
    assert "qwen-finetuned" not in allowed_aliases

    unauthorized_model_response = call(
        chat_url(live_api),
        "POST",
        token=os.environ["MODEL_API_RESTRICTED_TOKEN"],
        key=live_api["key"],
        body=chat("qwen-finetuned"),
    )
    assert unauthorized_model_response.status_code == 403


def test_unknown_alias_is_404_with_correlation_id(live_api):
    response = call(
        chat_url(live_api), "POST", token=os.environ["MODEL_API_TOKEN"], key=live_api["key"], body=chat("no-such-model")
    )
    assert response.status_code == 404
    error = json.loads(response.body)["error"]
    assert error["code"] == "model_not_found"
    assert error["correlation_id"] == response.headers["x-correlation-id"]


def test_rate_limit_returns_429_with_retry_after(live_api):
    # Standard v2 refills a token bucket, so the first 429 can arrive a few calls after the configured count.
    attempts = CALLS_PER_MINUTE * 4
    for _ in range(attempts):
        response = call(
            chat_url(live_api),
            "POST",
            token=os.environ["MODEL_API_TOKEN"],
            key=live_api["key"],
            body=chat(live_api["limited_model"]),
        )
        if response.status_code == 429:
            assert int(response.headers["Retry-After"]) > 0
            assert response.headers["x-correlation-id"]
            return
        assert response.status_code == 200
    pytest.fail(f"no 429 after {attempts} calls at {CALLS_PER_MINUTE} per minute")


def test_stream_is_incremental_and_never_falls_back(live_api):
    model = live_api["stream_model"]
    credentials = {"Authorization": f"Bearer {os.environ['MODEL_API_TOKEN']}", "Ocp-Apim-Subscription-Key": live_api["key"]}
    status, _, events = read_sse(chat_url(live_api), chat(model, stream=True), credentials)
    assert status == 200
    assert events[-1][1] == "[DONE]"
    chunks = events[:-1]
    assert len(chunks) == 3
    assert chunks[-1][0] - chunks[0][0] >= 0.8, "the gateway buffered the stream"

    backend_requests(live_api, "DELETE")
    status, _, events = read_sse(chat_url(live_api), chat(model, "fail-mid-stream", stream=True), credentials)
    assert status == 200
    payloads = [json.loads(data) for _, data in events if data != "[DONE]"]
    assert {payload["model"] for payload in payloads if "model" in payload} == {model}
    assert payloads[-1]["error"]["code"] == "backend_interrupted"
    received = backend_requests(live_api)
    assert [request["model"] for request in received] == [model], "the gateway retried or fell back mid-stream"


def test_backend_never_receives_caller_credentials(live_api):
    backend_requests(live_api, "DELETE")
    response = call(
        chat_url(live_api),
        "POST",
        token=os.environ["MODEL_API_TOKEN"],
        key=live_api["key"],
        body=chat(live_api["stream_model"]),
    )
    assert response.status_code == 200
    (received,) = backend_requests(live_api)
    assert (received["authorization"], received["subscriptionKey"]) == (False, False)


@pytest.mark.parametrize("allowed", [True, False])
def test_cors_preflight_allows_only_the_portal(live_api, allowed):
    origin = live_api["portal"] if allowed else "https://not-the-portal.example.com"
    response = call(
        chat_url(live_api),
        "OPTIONS",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": (
                "authorization,cache-control,content-type,ocp-apim-subscription-key,x-ms-client-request-id"
            ),
        },
    )
    if allowed:
        assert response.status_code == 200
        assert response.headers["Access-Control-Allow-Origin"] == origin
        allowed_headers = response.headers["Access-Control-Allow-Headers"].lower()
        assert {"cache-control", "x-ms-client-request-id"} <= set(allowed_headers.split(","))
    else:
        assert response.headers.get("Access-Control-Allow-Origin") is None
