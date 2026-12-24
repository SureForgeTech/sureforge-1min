"""Upstream failures must reach the client as OpenAI-style errors.

The upstream is a local HTTP server, so that the real client library reads
the answers and the broken connections. The answers follow the public
documentation of 1min.ai where it gives a format.
"""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

import server

API_KEY = "fake-key-for-tests"
SSE = "text/event-stream"
RECORD_FAILURE = {
    "aiRecord": {
        "status": "FAILURE",
        "aiRecordDetail": {
            "promptObject": {"prompt": "a private prompt"},
            "resultObject": {
                "code": "TASK_RESPONSE_ERROR",
                "context": '{"service":"internal-service"}',
                "message": "The provider is busy.",
                "traceId": "trace-1234",
            },
        },
    }
}


def record(result: Any, status: str = "SUCCESS") -> dict[str, Any]:
    return {"aiRecord": {"status": status, "aiRecordDetail": {"resultObject": result}}}


def event(name: str, data: Any) -> str:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


class Upstream:
    """The stand-in for 1min.ai: one canned answer for every POST."""

    def __init__(self) -> None:
        self.status = 200
        self.body = b""
        self.content_type = "application/json"
        self.drop_after_body = False
        self.drop_at_once = False
        self.hang = threading.Event()
        self.hangs = False

    def answer(self, body: Any, status: int = 200, content_type: str = "") -> None:
        text = body if isinstance(body, str) else json.dumps(body)
        self.body = text.encode("utf-8")
        self.status = status
        self.content_type = content_type or (
            SSE if isinstance(body, str) else "application/json"
        )


@pytest.fixture
def upstream(monkeypatch):
    state = Upstream()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def send_all(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if body:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(body), body))

        def do_GET(self) -> None:
            models = {"models": [{"modelId": "gpt-4o"}, {"modelId": "flux"}]}
            self.send_all(200, "application/json", json.dumps(models).encode())
            self.wfile.write(b"0\r\n\r\n")

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if state.drop_at_once:
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.send_all(state.status, state.content_type, state.body)
            if state.hangs:
                self.wfile.flush()
                state.hang.wait(10)
            if state.drop_after_body or state.hangs:
                self.close_connection = True
                return
            self.wfile.write(b"0\r\n\r\n")

        def log_message(self, *_args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    monkeypatch.setattr(server.config, "ONE_MIN_API_BASE_URL", base)
    monkeypatch.setattr(server.config, "MAX_UPSTREAM_RETRIES", 0)
    server._catalog_states.clear()
    server.close_session()
    yield state
    state.hang.set()
    httpd.shutdown()
    httpd.server_close()
    server._catalog_states.clear()
    server.close_session()


def chat(stream: bool = False, **extra: Any) -> Any:
    body = {
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream,
        **extra,
    }
    return server.app.test_client().post(
        "/v1/chat/completions",
        json=body,
        headers={"Authorization": f"Bearer {API_KEY}"},
    )


def image(**extra: Any) -> Any:
    return server.app.test_client().post(
        "/v1/images/generations",
        json={"model": "flux", "prompt": "a cat", **extra},
        headers={"Authorization": f"Bearer {API_KEY}"},
    )


def frames(response: Any) -> list[Any]:
    lines = response.get_data(as_text=True).split("\n\n")
    data = [line[len("data: ") :] for line in lines if line]
    return [item if item == "[DONE]" else json.loads(item) for item in data]


def text_of(items: list[Any]) -> str:
    return "".join(
        choice["delta"].get("content", "")
        for item in items
        if item != "[DONE]"
        for choice in item.get("choices", [])
    )


def assert_error(response: Any, status: int, code: str | None) -> dict[str, Any]:
    assert response.status_code == status
    error = response.json["error"]
    assert set(error) == {"message", "type", "param", "code"}
    assert error["code"] == code
    assert error["message"]
    return error


FAILURES = [
    ({"error": {"message": "insufficient credits"}}, 429, "insufficient_quota"),
    ({"message": "You do not have enough credits"}, 429, "insufficient_quota"),
    (
        {"success": False, "error": {"code": "INSUFFICIENT_CREDITS", "message": "No"}},
        429,
        "insufficient_quota",
    ),
    (
        {"success": False, "error": {"code": "RATE_LIMITED", "message": "Slow"}},
        429,
        "rate_limit_exceeded",
    ),
    (
        {"success": False, "error": {"code": "UNAUTHORIZED", "message": "Bad key"}},
        401,
        "invalid_api_key",
    ),
    (
        {"success": False, "error": {"code": "INVALID_REQUEST", "message": "Bad"}},
        400,
        "invalid_request_error",
    ),
    (RECORD_FAILURE, 502, "upstream_error"),
    ({"aiRecord": None}, 502, "upstream_error"),
    (record([], "PROCESSING"), 504, "upstream_timeout"),
]


@pytest.mark.parametrize("body,status,code", FAILURES)
@pytest.mark.parametrize("call", [chat, lambda: chat(stream=True), image])
def test_a_failure_inside_http_200_is_an_error(upstream, call, body, status, code):
    upstream.answer(body)
    assert_error(call(), status, code)


@pytest.mark.parametrize("call", [chat, lambda: chat(stream=True), image])
def test_a_failure_does_not_leak_the_record_or_the_key(upstream, call, caplog):
    body = json.loads(json.dumps(RECORD_FAILURE))
    body["aiRecord"]["aiRecordDetail"]["resultObject"]["message"] = (
        f"Provider refused {API_KEY}\n  at Service.run (/srv/app/x.js:1)"
    )
    upstream.answer(body)
    message = assert_error(call(), 502, "upstream_error")["message"]
    assert "Provider refused" in message
    for secret in (API_KEY, "/srv/app", "private prompt", "trace-1234", "internal"):
        assert secret not in message
        assert secret not in caplog.text


def test_a_body_without_a_message_is_not_copied_to_the_client(upstream):
    upstream.answer("<html>proxy-host-7</html>", 500, "text/html")
    assert "proxy-host-7" not in chat().get_data(as_text=True)
    upstream.answer({"internal": "proxy-host-7"})
    assert "proxy-host-7" not in chat().get_data(as_text=True)


def test_an_error_status_is_kept(upstream):
    upstream.answer({"error": {"message": "Bad prompt"}}, 422)
    assert "Bad prompt" in assert_error(chat(), 422, None)["message"]
    upstream.answer({"error": {"message": "No"}}, 403)
    assert_error(chat(), 401, "invalid_api_key")
    upstream.answer({"error": {"message": "Insufficient credits"}}, 403)
    assert_error(chat(), 429, "insufficient_quota")


@pytest.mark.parametrize(
    "body",
    [
        event("error", {"error": {"message": "The provider is busy."}}),
        event("error", {"message": "The provider is busy."}),
        "event: error\ndata: The provider is busy.\n\n",
        event("result", RECORD_FAILURE),
        'data: {"error": {"message": "The provider is busy."}}\n\n',
    ],
)
def test_a_stream_that_fails_before_any_text_is_an_http_error(upstream, body):
    upstream.answer(body)
    error = assert_error(chat(stream=True), 502, "upstream_error")
    assert "The provider is busy." in error["message"]


@pytest.mark.parametrize("body", ["event: error\n\n", "event: error\n", ""])
def test_a_stream_without_an_answer_is_an_http_error(upstream, body):
    upstream.answer(body)
    assert_error(chat(stream=True), 502, "upstream_error")


@pytest.mark.parametrize("usage", [False, True])
def test_a_stream_that_fails_after_text_ends_with_an_error(upstream, usage):
    upstream.answer(
        event("content", {"content": "x" * 500})
        + event("error", {"message": f"insufficient credits for {API_KEY}"})
    )
    response = chat(stream=True, stream_options={"include_usage": usage})
    assert response.status_code == 200
    items = frames(response)
    assert text_of(items[:-1])
    assert items[-1]["error"]["code"] == "insufficient_quota"
    assert API_KEY not in str(items)
    assert "[DONE]" not in items
    assert '"finish_reason": "stop"' not in response.get_data(as_text=True)


def test_a_stream_that_is_cut_off_after_text_ends_with_an_error(upstream):
    upstream.answer(event("content", {"content": "x" * 500}))
    upstream.drop_after_body = True
    items = frames(chat(stream=True))
    assert items[-1]["error"]["code"] == "upstream_unreachable"
    assert "[DONE]" not in items


@pytest.mark.parametrize("call", [chat, lambda: chat(stream=True), image])
def test_a_dropped_connection_is_a_bad_gateway(upstream, call):
    upstream.drop_at_once = True
    error = assert_error(call(), 502, "upstream_unreachable")
    assert "127.0.0.1" not in error["message"]


@pytest.mark.parametrize("call", [chat, lambda: chat(stream=True), image])
def test_a_timeout_is_a_gateway_timeout(upstream, call, monkeypatch):
    session = server.get_session()
    send = session.send

    def send_quickly(prepared: Any, **kwargs: Any) -> Any:
        if prepared.method == "POST":
            kwargs["timeout"] = 0.2
        return send(prepared, **kwargs)

    monkeypatch.setattr(session, "send", send_quickly)
    upstream.answer("")
    upstream.hangs = True
    assert_error(call(), 504, "upstream_timeout")


@pytest.mark.parametrize("model", [["a"], {"a": 1}, 7, None, "", "  "])
@pytest.mark.parametrize("call", [chat, image])
def test_a_malformed_model_is_refused(upstream, call, model):
    assert_error(call(model=model), 400, "invalid_model")


# --- Valid answers stay answers ---


def test_a_normal_answer_is_returned(upstream):
    upstream.answer(record(["hello"]))
    response = chat()
    assert response.status_code == 200
    assert response.json["choices"][0]["message"]["content"] == "hello"
    upstream.answer(record(["https://example.com/a.png"]))
    assert image().json["data"] == [{"url": "https://example.com/a.png"}]


@pytest.mark.parametrize(
    "text", ["", "error: insufficient credits", '{"error": {"message": "x"}}']
)
def test_an_answer_that_reads_like_an_error_is_still_an_answer(upstream, text):
    upstream.answer(record([text]))
    response = chat()
    assert response.status_code == 200
    assert response.json["choices"][0]["message"]["content"] == text

    upstream.answer(
        event("content", {"content": text})
        + event("result", record([text]))
        + event("done", {"message": "Stream completed"})
    )
    response = chat(stream=True)
    assert response.status_code == 200
    items = frames(response)
    assert text_of(items) == text
    assert items[-1] == "[DONE]"


def test_a_streamed_answer_is_not_failed_by_a_record_still_processing(upstream):
    upstream.answer(
        event("content", {"content": "hello"})
        + event("result", record([], "PROCESSING"))
    )
    items = frames(chat(stream=True))
    assert text_of(items) == "hello"
    assert items[-1] == "[DONE]"


@pytest.mark.parametrize(
    "body", [event("result", record(["hello"])), record(["hello"])]
)
def test_an_answer_that_comes_only_as_a_record_is_streamed(upstream, body):
    upstream.answer(body)
    items = frames(chat(stream=True))
    assert text_of(items) == "hello"
    assert items[-1] == "[DONE]"


@pytest.mark.parametrize("data", ["5", "true", "null", '{"delta": null}', "[1]"])
def test_a_data_line_of_another_shape_does_not_break_the_stream(upstream, data):
    upstream.answer(
        f"data: {data}\n\n"
        + event("content", {"content": "hello"})
        + "data: [DONE]\n\n"
    )
    items = frames(chat(stream=True))
    assert text_of(items).endswith("hello")
    assert items[-1] == "[DONE]"


@pytest.mark.parametrize(
    "end", [event("done", {"message": "ok"}), event("result", record(["hello"]))]
)
def test_a_connection_that_drops_after_the_end_does_not_matter(upstream, end):
    upstream.answer(event("content", {"content": "hello"}) + end)
    upstream.drop_after_body = True
    items = frames(chat(stream=True))
    assert text_of(items) == "hello"
    assert items[-1] == "[DONE]"
