"""OpenAI-compatible test backend that streams three spaced SSE events, for gateway streaming checks.

`fail-mid-stream` as the last user message sends one chunk, an error event, then drops the connection without
`[DONE]`. A stream that asks for `stream_options.include_usage` ends with a usage chunk (`choices: []`) unless the
backend runs with `usage=False`. GET /requests lists what reached the backend (model, stream flag, whether caller
credentials were forwarded); DELETE /requests clears it. Run it standalone where APIM can reach it, for the live
gateway tests.
"""

import argparse
import http.client
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: "_Server"

    def log_message(self, format, *args):  # noqa: A002 - signature of BaseHTTPRequestHandler
        pass

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _chunk(self, data: str) -> None:
        payload = f"data: {data}\n\n".encode()
        self.wfile.write(f"{len(payload):x}\r\n".encode() + payload + b"\r\n")
        self.wfile.flush()

    def _gateway_error(self, status: int, code: str) -> None:
        body = json.dumps({"error": {"code": code, "message": "test error", "correlation_id": "test-correlation"}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("x-correlation-id", "test-correlation")
        self.end_headers()
        self.wfile.write(body)

    def _tool_reply(self, model: str, tools: list, last: dict) -> dict:
        if last.get("role") == "tool":
            message = {"role": "assistant", "content": f"tool said: {last.get('content')}"}
        else:
            name = self.server.tool_call_name or tools[0]["function"]["name"]
            call = {"id": "call_1", "type": "function", "function": {"name": name, "arguments": "{}"}}
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
        return {"object": "chat.completion", "model": model, "choices": [{"index": 0, "message": message}]}

    def do_GET(self):  # noqa: N802 - http.server naming
        if self.path.rstrip("/").endswith("/requests"):
            with self.server.lock:
                self._json(200, list(self.server.requests))
        elif self.path.rstrip("/").endswith("/models") and self.server.models is not None:
            self._json(200, {"object": "list", "data": self.server.models})
        else:
            self._json(404, {"error": {"code": "not_found"}})

    def do_DELETE(self):  # noqa: N802
        if self.path.rstrip("/").endswith("/requests"):
            with self.server.lock:
                self.server.requests.clear()
            self._json(200, [])
        else:
            self._json(404, {"error": {"code": "not_found"}})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json(400, {"error": {"code": "invalid_json"}})
            return
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._json(404, {"error": {"code": "not_found"}})
            return
        model = body.get("model")
        stream = body.get("stream") is True
        stream_options = body.get("stream_options")
        include_usage = isinstance(stream_options, dict) and stream_options.get("include_usage") is True
        tools = body.get("tools") or []
        messages = body.get("messages") or [{}]
        last = messages[-1] if isinstance(messages[-1], dict) else {}
        if self.server.models is not None and model not in {item.get("id") for item in self.server.models}:
            self._gateway_error(404, "model_not_found")
            return
        with self.server.lock:
            self.server.requests.append(
                {
                    "path": self.path,
                    "model": model,
                    "stream": stream,
                    "authorization": "Authorization" in self.headers,
                    "subscriptionKey": "Ocp-Apim-Subscription-Key" in self.headers,
                    "tools": bool(tools),
                    "lastRole": last.get("role"),
                    "includeUsage": include_usage,
                    "maxCompletionTokens": body.get("max_completion_tokens"),
                }
            )
        fail = last.get("content") == "fail-mid-stream"
        if tools and not stream:
            self._json(200, self._tool_reply(model, tools, last))
            return
        if not stream:
            message = {"role": "assistant", "content": "one two three"}
            self._json(200, {"object": "chat.completion", "model": model, "choices": [{"index": 0, "message": message}]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for index, word in enumerate(("one", "two", "three")):
            if index:
                time.sleep(self.server.interval)
            chunk = {"object": "chat.completion.chunk", "model": model, "choices": [{"index": 0, "delta": {"content": word}}]}
            self._chunk(json.dumps(chunk))
            if fail:
                self._chunk(json.dumps({"error": {"code": "backend_interrupted", "message": "test failure"}}))
                self.close_connection = True
                return
        if include_usage and self.server.usage:
            usage = {"prompt_tokens": 1, "completion_tokens": 3, "total_tokens": 4}
            self._chunk(json.dumps({"object": "chat.completion.chunk", "model": model, "choices": [], "usage": usage}))
        self._chunk("[DONE]")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address, interval: float, models: list[dict] | None, tool_call_name: str | None, usage: bool = True
    ):
        super().__init__(address, _Handler)
        self.interval = interval
        self.usage = usage
        self.models = models
        self.tool_call_name = tool_call_name
        self.lock = threading.Lock()
        self.requests: list[dict] = []


class StreamBackend:
    """Runs the backend on a free local port; `url` is the OpenAI base URL ending in /v1.

    With `models`, it also acts like the gateway for client tests: GET /models lists them and an unlisted model
    gets the gateway's 404 `model_not_found`. Requests with `tools` get a call to the first tool (or
    `tool_call_name`), then an answer that quotes the tool result.
    """

    def __init__(
        self,
        interval: float = 0.5,
        host: str = "127.0.0.1",
        port: int = 0,
        models: list[dict] | None = None,
        tool_call_name: str | None = None,
        usage: bool = True,
    ):
        self._server = _Server((host, port), interval, models, tool_call_name, usage)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    @property
    def requests(self) -> list[dict]:
        with self._server.lock:
            return list(self._server.requests)

    def __enter__(self) -> "StreamBackend":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()


def read_sse(url: str, body: dict, headers: dict | None = None, timeout: float = 30.0):
    """POSTs JSON and returns (status, headers, [(monotonic seconds, data)]) recording when each event arrived.

    A dropped connection ends the event list instead of raising, so a mid-stream failure stays observable.
    """
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        response = urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - test helper, caller picks URL
    except urllib.error.HTTPError as error:
        response = error
    events = []
    with response:
        while True:
            try:
                line = response.readline()
            except (http.client.IncompleteRead, ConnectionError):
                break
            if not line:
                break
            text = line.decode().strip()
            if text.startswith("data:"):
                events.append((time.monotonic(), text.removeprefix("data:").strip()))
    return response.status, dict(response.headers), events


def assert_streamed_incrementally(events, min_spread: float = 0.05) -> None:
    """Fails when the data events before [DONE] arrived together, i.e. a hop buffered the stream.

    A buffered response reaches the client in one read, so its events arrive within milliseconds of each other;
    generating even a few tokens on a GPU spreads them over more than `min_spread` seconds.
    """
    arrivals = [seen for seen, data in events if data != "[DONE]"]
    spread = arrivals[-1] - arrivals[0] if len(arrivals) > 1 else 0.0
    assert spread >= min_spread, f"the gateway buffered the stream: {len(arrivals)} events arrived within {spread:.3f}s"


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the streaming test backend for live gateway checks")
    parser.add_argument("--host", default="0.0.0.0")  # noqa: S104 - must be reachable from APIM's subnet
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--interval", type=float, default=0.5)
    args = parser.parse_args()
    backend = StreamBackend(args.interval, args.host, args.port)
    print(f"streaming test backend on {backend.url}", flush=True)
    with backend:
        backend._thread.join()


if __name__ == "__main__":
    main()
