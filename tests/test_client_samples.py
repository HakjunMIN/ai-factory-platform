import json
import time

import pytest
from azure.core.credentials import AccessToken
from azure.core.exceptions import ClientAuthenticationError

from samples.client import chat, measure, stream, tool_call
from tests.fixtures.stream_backend import StreamBackend

TOKEN = "token-DO-NOT-PRINT"
KEY = "subscription-key-DO-NOT-PRINT"
SCOPE = "api://ai-platform-api/.default"


class FakeCredential:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.scopes: list[tuple[str, ...]] = []

    def get_token(self, *scopes, **kwargs):
        self.scopes.append(scopes)
        if self.error:
            raise self.error
        return AccessToken(TOKEN, int(time.time()) + 3600)


class Output:
    def __init__(self):
        self.writes: list[tuple[float, str]] = []

    def write(self, text: str) -> int:
        self.writes.append((time.monotonic(), text))
        return len(text)

    def flush(self) -> None:
        pass

    @property
    def text(self) -> str:
        return "".join(text for _, text in self.writes)


def listing(alias: str, tools: bool) -> dict:
    return {"id": alias, "object": "model", "owned_by": "ai-factory", "capabilities": {"chat": True, "streaming": True, "tools": tools}}


@pytest.fixture
def gateway_env(monkeypatch):
    def configure(base_url: str) -> None:
        monkeypatch.setenv("AI_PLATFORM_BASE_URL", base_url)
        monkeypatch.setenv("AI_PLATFORM_SCOPE", SCOPE)
        monkeypatch.setenv("AI_PLATFORM_SUBSCRIPTION_KEY", KEY)

    return configure


def run(sample, argv, credential=None):
    out, err = Output(), Output()
    code = sample.main(argv, credential=credential or FakeCredential(), out=out, err=err)
    for text in (out.text, err.text):
        assert TOKEN not in text and KEY not in text
    return code, out, err


def test_chat_calls_each_alias_on_the_same_base_url(gateway_env):
    credential = FakeCredential()
    with StreamBackend(interval=0.0) as backend:
        gateway_env(backend.url)
        results = [run(chat, ["--model", alias, "--prompt", "hello"], credential) for alias in ("foundry-chat", "qwen-finetuned")]
    assert [code for code, _, _ in results] == [0, 0]
    assert [out.text for _, out, _ in results] == ["one two three\n"] * 2
    assert [(r["path"], r["model"], r["stream"], r["authorization"], r["subscriptionKey"]) for r in backend.requests] == [
        ("/v1/chat/completions", "foundry-chat", False, True, True),
        ("/v1/chat/completions", "qwen-finetuned", False, True, True),
    ]
    assert set(credential.scopes) == {(SCOPE,)}


def test_stream_prints_each_chunk_as_it_arrives(gateway_env):
    with StreamBackend(interval=0.5) as backend:
        gateway_env(backend.url)
        code, out, _ = run(stream, ["--model", "qwen-finetuned", "--prompt", "hello"])
    assert code == 0
    pieces = [(seen, text) for seen, text in out.writes if text.strip()]
    assert [text for _, text in pieces] == ["one", "two", "three"]
    assert pieces[-1][0] - pieces[0][0] >= 0.8
    assert [request["stream"] for request in backend.requests] == [True]


def test_stream_reports_a_mid_stream_failure(gateway_env):
    with StreamBackend(interval=0.0) as backend:
        gateway_env(backend.url)
        code, out, err = run(stream, ["--model", "qwen-finetuned", "--prompt", "fail-mid-stream"])
    assert code == 1
    assert out.text.startswith("one")
    assert "backend_interrupted" in err.text


@pytest.mark.parametrize(
    ("unset", "base_url"),
    [
        ("AI_PLATFORM_BASE_URL", None),
        ("AI_PLATFORM_SCOPE", None),
        ("AI_PLATFORM_SUBSCRIPTION_KEY", None),
        (None, "http://gateway.example.com/ai/v1"),
    ],
)
def test_configuration_errors_stop_before_any_call(gateway_env, monkeypatch, unset, base_url):
    credential = FakeCredential()
    with StreamBackend(interval=0.0) as backend:
        gateway_env(base_url or backend.url)
        if unset:
            monkeypatch.delenv(unset)
        code, _, err = run(chat, ["--model", "foundry-chat", "--prompt", "hello"], credential)
    assert code == 2
    assert (unset or "AI_PLATFORM_BASE_URL") in err.text
    assert (credential.scopes, backend.requests) == ([], [])


def test_token_failure_stops_before_the_gateway(gateway_env):
    credential = FakeCredential(ClientAuthenticationError("az login required"))
    with StreamBackend(interval=0.0) as backend:
        gateway_env(backend.url)
        code, _, err = run(chat, ["--model", "foundry-chat", "--prompt", "hello"], credential)
    assert code == 1
    assert "AI_PLATFORM_SCOPE" in err.text
    assert backend.requests == []


def test_gateway_errors_report_code_and_correlation_id(gateway_env):
    with StreamBackend(interval=0.0, models=[listing("foundry-chat", tools=False)]) as backend:
        gateway_env(backend.url)
        code, out, err = run(chat, ["--model", "not-published", "--prompt", "hello"])
    assert (code, out.text) == (1, "")
    assert "404" in err.text and "model_not_found" in err.text and "correlation_id=test-correlation" in err.text


@pytest.mark.parametrize(
    "models",
    [[listing("qwen-finetuned", tools=False)], [listing("foundry-chat", tools=True)], []],
    ids=["tools-not-verified", "model-not-listed", "empty-list"],
)
def test_tool_call_requires_a_verified_tools_capability(gateway_env, models):
    with StreamBackend(interval=0.0, models=models) as backend:
        gateway_env(backend.url)
        code, out, err = run(tool_call, ["--model", "qwen-finetuned"])
    assert (code, out.text) == (3, "")
    assert "qwen-finetuned" in err.text
    assert backend.requests == []


def test_tool_call_runs_the_local_tool_and_prints_the_answer(gateway_env):
    with StreamBackend(interval=0.0, models=[listing("foundry-chat", tools=True)]) as backend:
        gateway_env(backend.url)
        code, out, _ = run(tool_call, ["--model", "foundry-chat"])
    assert code == 0
    assert out.text.startswith("tool said: ")
    assert [(r["model"], r["tools"], r["lastRole"]) for r in backend.requests] == [
        ("foundry-chat", True, "user"),
        ("foundry-chat", True, "tool"),
    ]


def test_tool_call_refuses_a_tool_it_does_not_define(gateway_env):
    models = [listing("foundry-chat", tools=True)]
    with StreamBackend(interval=0.0, models=models, tool_call_name="delete_everything") as backend:
        gateway_env(backend.url)
        code, out, err = run(tool_call, ["--model", "foundry-chat"])
    assert (code, out.text) == (1, "")
    assert "delete_everything" in err.text
    assert len(backend.requests) == 1


def measured(argv):
    code, out, err = run(measure, ["--model", "qwen-finetuned", "--prompt", "hello", "--json", *argv])
    return code, json.loads(out.text), err


def test_measure_reports_ttft_latency_and_generation_rate_from_usage(gateway_env):
    with StreamBackend(interval=0.2) as backend:
        gateway_env(backend.url)
        code, report, _ = measured(["--requests", "4", "--concurrency", "2"])
    assert code == 0
    assert (report["requests"], report["succeeded"], report["failures"]) == (4, 4, {})
    assert report["ttft_seconds"]["p50"] < 0.2
    assert 0.35 < report["latency_seconds"]["p50"] < 1.0
    # Three completion tokens from the usage chunk: the two after the first arrive over the two 0.2 s gaps.
    assert 2 / 0.8 < report["generation_tokens_per_second"]["p50"] < 2 / 0.35
    assert report["output_tokens"] == 12
    sent = [(r["stream"], r["includeUsage"], r["maxCompletionTokens"]) for r in backend.requests]
    assert sent == [(True, True, 256)] * 4


def test_measure_does_not_estimate_tokens_when_the_backend_returns_no_usage(gateway_env):
    with StreamBackend(interval=0.0, usage=False) as backend:
        gateway_env(backend.url)
        code, report, _ = measured(["--requests", "2"])
    assert code == 0
    assert report["generation_tokens_per_second"] is None
    assert report["output_tokens"] is None
    assert report["ttft_seconds"]["p50"] is not None


@pytest.mark.parametrize(
    ("prompt", "models", "failure"),
    [
        ("fail-mid-stream", None, "stream error backend_interrupted"),
        ("hello", [], "HTTP 404 model_not_found"),
    ],
    ids=["mid-stream", "gateway-status"],
)
def test_measure_counts_failures_and_keeps_going(gateway_env, prompt, models, failure):
    with StreamBackend(interval=0.0, models=models) as backend:
        gateway_env(backend.url)
        code, out, _ = run(measure, ["--model", "qwen-finetuned", "--prompt", prompt, "--requests", "3", "--json"])
    report = json.loads(out.text)
    assert code == 1
    assert (report["succeeded"], report["failures"]) == (0, {failure: 3})
    assert report["latency_seconds"] == {"p50": None, "p90": None, "p99": None}
    # No successful request is not the same as a backend without usage chunks.
    assert report["generation_tokens_per_second"] == {"p50": None, "p90": None, "p99": None}
    assert len(backend.requests) == (3 if models is None else 0)


def test_measure_text_summary_states_it_is_not_an_slo_and_hides_the_reply(gateway_env):
    with StreamBackend(interval=0.0) as backend:
        gateway_env(backend.url)
        code, out, _ = run(measure, ["--model", "qwen-finetuned", "--prompt", "hello", "--requests", "2"])
    assert code == 0
    assert "not an SLO" in out.text
    assert "time to first token" in out.text and "p99" in out.text
    assert "three" not in out.text


@pytest.mark.parametrize(
    ("values", "expected"),
    [(list(range(1, 11)), {"p50": 5, "p90": 9, "p99": 10}), ([], {"p50": None, "p90": None, "p99": None})],
)
def test_percentiles_use_nearest_rank(values, expected):
    assert measure.percentiles(values, (50, 90, 99)) == expected
