"""Upstream failures must reach the client as OpenAI-style errors.

The upstream is a local HTTP server, so that the real client library reads
the answers and the broken connections. The answers follow the public
documentation of 1min.ai where it gives a format.
"""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import openai
import pytest
import waitress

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
        self.decline_first = False
        self.assets_work = True
        self.posts: list[str] = []
        # The answers of the lookup of a record, and the lookups that came.
        self.lookup: tuple[int, Any] | None = None
        self.lookups: list[tuple[str, str | None]] = []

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
            if "/api/results/" in self.path:
                state.lookups.append((self.path, self.headers.get("API-KEY")))
                if state.lookup is None:
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                status, body = state.lookup
                self.send_all(status, "application/json", json.dumps(body).encode())
                self.wfile.write(b"0\r\n\r\n")
                return
            models = {"models": [{"modelId": "gpt-4o"}, {"modelId": "flux"}]}
            self.send_all(200, "application/json", json.dumps(models).encode())
            self.wfile.write(b"0\r\n\r\n")

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state.posts.append(self.path)
            if self.path.endswith("/assets") and state.assets_work:
                asset = {"fileContent": {"path": "images/a.png"}}
                self.send_all(200, "application/json", json.dumps(asset).encode())
                self.wfile.write(b"0\r\n\r\n")
                return
            if state.decline_first and len(state.posts) % 2:
                self.send_all(429, "application/json", b"{}")
                self.wfile.write(b"0\r\n\r\n")
                return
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


def send_quickly(monkeypatch: Any) -> None:
    """Shorten the timeout of the requests to the stand-in."""
    session = server.get_session()
    send = session.send

    def quick(prepared: Any, **kwargs: Any) -> Any:
        if prepared.method == "POST":
            kwargs["timeout"] = 0.2
        return send(prepared, **kwargs)

    monkeypatch.setattr(session, "send", quick)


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
    upstream.answer({"error": {"message": "Insufficient credits"}}, 402)
    assert_error(chat(), 429, "insufficient_quota")


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_is_never_reported_as_missing_credits(upstream, status):
    text = "Invalid API key, no credits left were used"
    upstream.answer({"error": {"message": text}}, status)
    assert_error(chat(), 401, "invalid_api_key")
    upstream.answer({"error": {"code": "UNAUTHORIZED", "message": "No credits left"}})
    assert_error(chat(), 401, "invalid_api_key")


@pytest.mark.parametrize(
    "text",
    [
        "Model is overloaded. No credits were deducted",
        "Model is overloaded, no credits used.",
        "Task failed; you have no credits deducted",
        "Insufficient GPU capacity, credits were refunded",
        "Not enough capacity; your credits were returned",
        "No results. Credits: 5",
        "Not finished. 0 credits were used",
        "The model requires 5 credits and is busy",
        "This model requires 5 credits, but the provider is busy",
        "This model requires 5 credits, but only GPT models are busy",
    ],
)
def test_a_failure_that_cost_nothing_is_not_missing_credits(upstream, text):
    upstream.answer({"error": {"message": text}})
    assert text in assert_error(chat(), 502, "upstream_error")["message"]


@pytest.mark.parametrize(
    "text",
    [
        "Insufficient credits. No credits were deducted",
        "Insufficient account credits",
        "You don't have enough credits",
        "Not enough credits to run this model",
        "You are out of credits",
        "This request exceeds your available credits",
        "No credits left",
        "You have no credits.",
        "No credits",
        "Your credit balance is too low",
        "Credit limit exceeded",
        "Credits have been exhausted",
        "You do not have sufficient credits",
        "You do not currently have enough credits",
        "The team does not have enough remaining credits",
        "You have 0 credits left",
        "No available credits left",
        "You have no remaining credits.",
        "The feature requires 1,200 credits, but the team only has 0 credits",
        "The feature requires 1,200 credits, but the Team only has 17 credits",
        "You have used all of your credits",
        "Credit limit reached",
        "Your credits have run out",
    ],
)
def test_missing_credits_are_recognised(upstream, text):
    upstream.answer({"error": {"message": text}})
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


@pytest.mark.parametrize(
    "body",
    [
        "event: error\n\n",
        "event: error\n",
        "",
        event("done", {"message": "Stream completed"}),
        "data: [DONE]\n\n",
    ],
)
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
    send_quickly(monkeypatch)
    upstream.answer("")
    upstream.hangs = True
    assert_error(call(), 504, "upstream_timeout")


@pytest.mark.parametrize("model", [["a"], {"a": 1}, 7, None, "", "  "])
@pytest.mark.parametrize("call", [chat, image])
def test_a_malformed_model_is_refused(upstream, call, model):
    assert_error(call(model=model), 400, "invalid_model")


@pytest.mark.parametrize("call", [chat, lambda: chat(stream=True), image])
@pytest.mark.parametrize("broken", ["dropped", "timeout"])
@pytest.mark.parametrize(
    "status,expected,code",
    [
        (400, 400, None),
        (401, 401, "invalid_api_key"),
        (402, 402, None),
        (403, 401, "invalid_api_key"),
        (422, 422, None),
        (429, 429, "rate_limit_exceeded"),
        (500, 500, "upstream_error"),
        (503, 503, "upstream_error"),
    ],
)
def test_a_status_whose_body_cannot_be_read_is_kept(
    upstream, call, broken, status, expected, code, monkeypatch
):
    upstream.answer('{"error": ', status, "application/json")
    if broken == "dropped":
        upstream.drop_after_body = True
    else:
        send_quickly(monkeypatch)
        upstream.hangs = True
    response = call()
    assert_error(response, expected, code)
    # A decline stays a decline; anything else may have been charged.
    declined = status in {429, 503}
    assert ("x-should-retry" not in response.headers) is declined


@pytest.mark.parametrize("call", [chat, image])
def test_a_success_whose_body_cannot_be_read_is_a_network_failure(upstream, call):
    upstream.answer('{"aiRecord": ', 200, "application/json")
    upstream.drop_after_body = True
    response = call()
    assert_error(response, 502, "upstream_unreachable")
    assert response.headers["x-should-retry"] == "false"


def test_an_upload_status_whose_body_cannot_be_read_is_kept(upstream):
    upstream.assets_work = False
    upstream.answer("{", 401, "application/json")
    upstream.drop_after_body = True
    url = {"url": "data:image/png;base64,aGk="}
    content = [{"type": "image_url", "image_url": url}]
    response = chat(messages=[{"role": "user", "content": content}])
    assert_error(response, 401, "invalid_api_key")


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


@pytest.mark.parametrize("length", [5, 500])
def test_text_whose_record_is_still_processing_is_not_complete(upstream, length):
    upstream.answer(
        event("content", {"content": "x" * length})
        + event("result", record([], "PROCESSING"))
    )
    response = chat(stream=True)
    if length == 5:
        assert_error(response, 504, "upstream_timeout")
        return
    items = frames(response)
    assert items[-1]["error"]["code"] == "upstream_timeout"
    assert "[DONE]" not in items
    assert '"finish_reason": "stop"' not in response.get_data(as_text=True)


@pytest.mark.parametrize("call", [chat, lambda: chat(stream=True), image])
def test_a_partial_result_of_a_record_still_processing_is_an_error(upstream, call):
    upstream.answer(record(["half an ans"], "PROCESSING"))
    assert_error(call(), 504, "upstream_timeout")


@pytest.mark.parametrize(
    "end", ["", event("result", record([], "PROCESSING")) + event("done", {})]
)
def test_text_that_nothing_marks_as_unfinished_is_an_answer(upstream, end):
    """No "done" is promised, and a "done" is the word of 1min.ai itself."""
    upstream.answer(event("content", {"content": "hello"}) + end)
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


def test_a_stream_ends_at_done_even_if_the_connection_stays_open(upstream):
    upstream.answer(event("content", {"content": "hello"}) + event("done", {}))
    upstream.hangs = True
    started = time.monotonic()
    items = frames(chat(stream=True))
    assert time.monotonic() - started < 5
    assert text_of(items) == "hello"
    assert items[-1] == "[DONE]"


def test_the_text_kept_of_a_stream_without_events_is_bounded(monkeypatch):
    monkeypatch.setattr(server, "MAX_STRAY_TEXT", 10)

    class Response:
        def iter_lines(self, decode_unicode: bool = False) -> Any:
            yield from (b"x" * 6, b"y" * 100, b"z")

    events = server._UpstreamEvents(Response(), API_KEY)
    assert list(events._read()) == []
    assert events._stray == "xxxxxx\nyyy"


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


@pytest.mark.parametrize("result", [[None], [""], ["  "], [{}], [None, ""]])
def test_an_image_result_without_an_address_is_an_error(upstream, result):
    upstream.answer(record(result))
    assert_error(image(), 502, "upstream_error")


def test_the_images_that_came_are_returned(upstream):
    upstream.answer(record([None, "https://example.com/a.png", ""]))
    assert image().json["data"] == [{"url": "https://example.com/a.png"}]


# --- The address of an image, in the shapes the documentation shows ---

STORE = "https://s3.us-east-1.amazonaws.com/asset.1min.ai/"
KEYS = [f"development/images/2025_10_27_15_43_26_{n}.webp" for n in range(4)]


def address(key: str) -> str:
    return f"{STORE}{key}?X-Amz-Expires=604800&X-Amz-Signature=not-real"


def image_record(keys: Any, *address_field: Any) -> dict[str, Any]:
    body = record(keys)
    if address_field:
        body["aiRecord"]["temporaryUrl"] = address_field[0]
    return body


@pytest.mark.parametrize(
    "keys,field,expected",
    [
        pytest.param(KEYS[:1], address(KEYS[0]), KEYS[:1], id="one"),
        pytest.param(KEYS[:2], address(KEYS[0]), KEYS[:1], id="two-one-address"),
        pytest.param(KEYS, address(KEYS[0]), KEYS[:1], id="four-one-address"),
        pytest.param(KEYS[:2], address(KEYS[1]), KEYS[1:2], id="address-of-second"),
        pytest.param(KEYS[:2], [address(k) for k in KEYS[:2]], KEYS[:2], id="list"),
        pytest.param(
            KEYS[:3], [address(k) for k in KEYS[2::-1]], KEYS[:3], id="other-order"
        ),
        pytest.param(
            KEYS[:3], [address(KEYS[2]), None, "x"], KEYS[2:3], id="gaps-in-list"
        ),
    ],
)
def test_an_image_comes_with_its_own_address(upstream, client, keys, field, expected):
    upstream.answer(image_record(keys, field))
    answer = client.images.generate(model="flux", prompt="a cat", n=len(keys))
    assert [item.url for item in answer.data] == [address(key) for key in expected]


def test_the_address_of_the_result_api_is_returned(upstream):
    key = "images/2024 09 30.webp"
    url = "https://storage.1min.ai/images/2024%2009%2030.webp?X-Amz-Signature=x"
    upstream.answer(image_record([key], url))
    assert image().json["data"] == [{"url": url}]


def test_a_result_that_is_an_address_itself_is_returned(upstream):
    url = "https://api.1min.ai/assets/output_uncropped.png"
    upstream.answer(image_record([url], url))
    assert image().json["data"] == [{"url": url}]


def test_one_image_and_one_address_belong_together(upstream):
    upstream.answer(image_record(KEYS[:1], address("images/other-name.png")))
    assert image().json["data"] == [{"url": address("images/other-name.png")}]


@pytest.mark.parametrize(
    "keys,field",
    [
        pytest.param(KEYS[:1], (), id="no-field"),
        pytest.param(KEYS[:1], ("",), id="empty"),
        pytest.param(KEYS[:1], (None,), id="null"),
        pytest.param(KEYS[:1], ([],), id="empty-list"),
        pytest.param(KEYS[:1], ({"url": address(KEYS[0])},), id="object"),
        pytest.param(KEYS[:1], (KEYS[0],), id="key"),
        pytest.param(KEYS[:1], ("ftp://example.com/" + KEYS[0],), id="ftp"),
        pytest.param(KEYS[:1], ("file:///" + KEYS[0],), id="file"),
        pytest.param(KEYS[:1], ("javascript:alert(1)",), id="script"),
        pytest.param(KEYS[:1], ("https:///" + KEYS[0],), id="no-host"),
        pytest.param(KEYS[:1], ("https://[/" + KEYS[0],), id="malformed"),
        pytest.param(KEYS[:1], (address(KEYS[0]) + "\nx",), id="line-break"),
        pytest.param(KEYS[:2], (address("images/unknown.png"),), id="whose"),
        pytest.param(
            KEYS[:3], ([address("images/a.png"), address("images/b.png")],), id="whose2"
        ),
        pytest.param(["ftp://example.com/a.png"], (), id="ftp-result"),
    ],
)
def test_an_image_without_a_usable_address_is_an_error(upstream, caplog, keys, field):
    upstream.answer(image_record(keys, *field))
    response = image()
    error = assert_error(response, 502, "upstream_error")
    assert "no address" in error["message"]
    assert response.headers["x-should-retry"] == "false"
    assert f"Storage key: {', '.join(keys)}." in error["message"]
    assert keys[0] not in caplog.text


@pytest.mark.parametrize(
    "keys,field,expected",
    [
        pytest.param(KEYS[:2], ["a", "b"], None, id="same-number"),
        pytest.param(KEYS[:3], [KEYS[1], "b", "c"], [KEYS[1]], id="one-by-key"),
        pytest.param([None, KEYS[0]], ["a", "b"], None, id="empty-result"),
        pytest.param([KEYS[0]] * 2, [KEYS[0]], [KEYS[0]], id="used-once"),
        pytest.param([KEYS[0]] * 2, [KEYS[0]] * 2, [KEYS[0]] * 2, id="twice-given"),
        pytest.param([KEYS[0], None], ["", "b"], None, id="other-place"),
        pytest.param(KEYS[:2], ["a"], None, id="fewer"),
        pytest.param(
            ["images/a.png", "x/images/a.png"],
            ["x/images/a.png"],
            ["x/images/a.png"],
            id="longest-key",
        ),
        pytest.param(
            ["images/a.png", "x/images/a.png"],
            ["x/images/a.png", "y/images/a.png"],
            ["y/images/a.png", "x/images/a.png"],
            id="each-its-own",
        ),
        pytest.param(KEYS[:1], ["a", "b"], None, id="more"),
    ],
)
def test_an_address_needs_the_key_of_its_image_and_is_used_once(
    upstream, keys, field, expected
):
    upstream.answer(
        image_record(keys, [address(name) if name else "" for name in field])
    )
    response = image()
    if expected is None:
        message = assert_error(response, 502, "upstream_error")["message"]
        assert "https://" not in message
    else:
        urls = [item["url"] for item in response.json["data"]]
        assert urls == [address(name) for name in expected]


# --- One last look for an image that may be charged ---

RECORD_ID = "120qae97-d77d-468d-9d78-2e7c0b2bbb98"


def with_id(body: dict[str, Any], record_id: Any = RECORD_ID) -> dict[str, Any]:
    body["aiRecord"]["uuid"] = record_id
    return body


WITHOUT_RESULT = [
    pytest.param(lambda: record([], "PROCESSING"), 504, "", id="not-ready"),
    pytest.param(lambda: image_record(KEYS[:1]), 502, KEYS[0], id="no-address"),
    pytest.param(lambda: record([]), 502, "", id="empty"),
]


@pytest.mark.parametrize("body,status,key", WITHOUT_RESULT)
def test_an_image_that_is_ready_later_is_returned(upstream, client, body, status, key):
    upstream.answer(with_id(body()))
    upstream.lookup = (200, with_id(image_record(KEYS[:1], address(KEYS[0]))))
    answer = client.images.generate(model="flux", prompt="a cat")
    assert [item.url for item in answer.data] == [address(KEYS[0])]
    assert upstream.lookups == [(f"/api/results/{RECORD_ID}", API_KEY)]
    assert len(upstream.posts) == 1


@pytest.mark.parametrize("body,status,key", WITHOUT_RESULT)
@pytest.mark.parametrize(
    "lookup",
    [
        None,
        (200, {"aiRecord": None}),
        (200, []),
        (200, with_id(image_record(KEYS[1:2], address(KEYS[1])), "another-record")),
        (200, image_record(KEYS[1:2], address(KEYS[1]))),
        (401, {}),
        (404, {}),
        (500, {}),
    ],
)
def test_a_lookup_that_fails_keeps_the_error_and_names_the_record(
    upstream, client, caplog, body, status, key, lookup
):
    upstream.answer(with_id(body()))
    upstream.lookup = lookup
    with pytest.raises(openai.APIStatusError) as caught:
        client.images.generate(model="flux", prompt="a cat")
    assert caught.value.status_code == status
    assert f". Record id at 1min.ai: {RECORD_ID}." in caught.value.message
    assert key in caught.value.message
    assert len(upstream.lookups) == len(upstream.posts) == 1
    assert API_KEY not in caught.value.message + caplog.text


def test_the_last_answer_about_the_record_counts(upstream):
    upstream.answer(with_id(record([], "PROCESSING")))
    upstream.lookup = (200, with_id(record([], "PROCESSING")))
    assert RECORD_ID in assert_error(image(), 504, "upstream_timeout")["message"]
    # The key of the first answer is kept when the lookup lists none.
    upstream.answer(with_id(image_record(KEYS[:1])))
    message = assert_error(image(), 504, "upstream_timeout")["message"]
    assert RECORD_ID in message and f"Storage key: {KEYS[0]}." in message
    upstream.lookup = (200, with_id(image_record(KEYS[:2])))
    message = assert_error(image(), 502, "upstream_error")["message"]
    assert RECORD_ID in message and ", ".join(KEYS[:2]) in message
    upstream.lookup = (200, with_id(json.loads(json.dumps(RECORD_FAILURE))))
    message = assert_error(image(), 502, "upstream_error")["message"]
    assert RECORD_ID in message and "The provider is busy." in message


@pytest.mark.parametrize("bad", [None, 7, "", "../users", "a/b", "a?b", "x" * 65])
def test_an_id_that_does_not_fit_a_path_is_not_used(upstream, bad):
    upstream.answer(with_id(record([], "PROCESSING"), bad))
    error = assert_error(image(), 504, "upstream_timeout")
    assert "Record id" not in error["message"]
    assert not upstream.lookups


def test_an_image_with_an_address_or_a_failure_is_not_looked_up(upstream):
    upstream.answer(with_id(image_record(KEYS[:1], address(KEYS[0]))))
    assert image().status_code == 200
    upstream.answer(with_id(json.loads(json.dumps(RECORD_FAILURE))))
    assert_error(image(), 502, "upstream_error")
    assert not upstream.lookups


def test_the_key_does_not_follow_a_redirect_of_the_lookup(upstream, monkeypatch):
    asked: list[dict[str, Any]] = []
    session = server.get_session()
    send = session.get

    def get(url: str, **kwargs: Any) -> Any:
        asked.append(kwargs)
        return send(url, **kwargs)

    monkeypatch.setattr(session, "get", get)
    upstream.answer(with_id(record([], "PROCESSING")))
    upstream.lookup = (302, {})
    assert_error(image(), 504, "upstream_timeout")
    assert asked[-1]["allow_redirects"] is False


def test_a_signed_address_is_not_logged(upstream, caplog):
    upstream.answer(image_record(KEYS[:2], address(KEYS[0])))
    assert image().status_code == 200
    assert "1 of 2 images" in caplog.text
    assert "Signature" not in caplog.text


@pytest.mark.parametrize("value", ["b64_json", "png", 5])
def test_another_response_format_is_refused_before_it_costs(upstream, value):
    upstream.answer(image_record(KEYS[:1], address(KEYS[0])))
    error = assert_error(image(response_format=value), 400, "invalid_request_error")
    assert "response_format" in error["message"]
    assert not upstream.posts


@pytest.mark.parametrize("value", [None, "url"])
def test_the_url_response_format_is_accepted(upstream, value):
    upstream.answer(image_record(KEYS[:1], address(KEYS[0])))
    assert image(response_format=value).json["data"] == [{"url": address(KEYS[0])}]


def test_the_official_client_is_told_that_base64_is_not_available(upstream, client):
    with pytest.raises(openai.BadRequestError, match="response_format"):
        client.images.generate(model="flux", prompt="a cat", response_format="b64_json")
    assert not upstream.posts


@pytest.mark.parametrize(
    "tools",
    [
        5,
        "x",
        {"a": 1},
        [None],
        ["x"],
        [{"function": None}],
        [{"function": {"name": []}}],
    ],
)
def test_malformed_tools_are_refused(upstream, tools):
    assert_error(chat(tools=tools), 400, "invalid_request_error")
    assert not upstream.posts


@pytest.mark.parametrize("tools", [None, [], [{"function": {"name": "glob"}}]])
def test_valid_tools_are_accepted(upstream, tools):
    upstream.answer(record(["hello"]))
    assert chat(tools=tools).status_code == 200


# --- A client that sends a request again must not cause a second charge ---


@pytest.fixture
def client(upstream):
    """The official client with its default settings, over a real connection."""
    sockets: dict[Any, Any] = {}
    gateway = waitress.create_server(server.app, map=sockets, host="127.0.0.1", port=0)
    stopped = threading.Event()

    def serve() -> None:
        while not stopped.is_set():
            gateway.asyncore.loop(timeout=0.01, map=sockets, count=1)

    loop = threading.Thread(target=serve, daemon=True)
    loop.start()
    base = f"http://127.0.0.1:{gateway.effective_port}/v1"
    with openai.OpenAI(api_key=API_KEY, base_url=base) as official:
        assert official.max_retries == 2
        yield official
    stopped.set()
    loop.join()
    gateway.task_dispatcher.shutdown()
    gateway.asyncore.close_all(sockets)


def ask(client: Any, stream: bool = False, content: Any = "hi") -> Any:
    answer = client.chat.completions.create(
        model="gpt-4o", messages=[{"role": "user", "content": content}], stream=stream
    )
    return list(answer) if stream else answer


def ask_with_image(client: Any) -> Any:
    url = "data:image/png;base64,aGk="
    return ask(client, content=[{"type": "image_url", "image_url": {"url": url}}])


BILLED = [
    pytest.param(ask, id="chat"),
    pytest.param(lambda client: ask(client, stream=True), id="stream"),
    pytest.param(
        lambda client: client.images.generate(model="flux", prompt="a cat"), id="image"
    ),
]


@pytest.mark.parametrize("call", BILLED)
@pytest.mark.parametrize(
    "body,status",
    [
        (record([], "PROCESSING"), 200),
        (RECORD_FAILURE, 200),
        ({"aiRecord": None}, 200),
        (record([None]), 200),
        ({"error": {"message": "insufficient credits"}}, 200),
        ({"success": False, "error": {"code": "RATE_LIMITED"}}, 200),
        ({}, 408),
        ({}, 409),
        ({"error": {"message": "insufficient credits"}}, 429),
        ({}, 500),
        ({}, 502),
        ({}, 504),
        ({}, 524),
    ],
)
def test_a_request_that_may_be_charged_is_sent_once(
    upstream, client, call, body, status
):
    if body == record([None]) and call is not BILLED[2].values[0]:
        # Text of a chat is not an address; only the image is refused.
        body = record([])
    upstream.answer(body, status)
    with pytest.raises(openai.APIStatusError) as caught:
        call(client)
    assert len(upstream.posts) == 1
    headers = caught.value.response.headers
    assert headers["x-should-retry"] == "false"
    # Without this a browser hides the header from the client.
    assert headers["access-control-expose-headers"] == "x-should-retry"


@pytest.mark.parametrize("call", BILLED)
def test_a_dropped_connection_is_not_sent_again_by_the_client(upstream, client, call):
    upstream.drop_at_once = True
    with pytest.raises(openai.APIStatusError, match="charge it twice"):
        call(client)
    assert len(upstream.posts) == 1


@pytest.mark.parametrize("call", BILLED)
@pytest.mark.parametrize("started", [False, True])
def test_a_timeout_is_not_sent_again_by_the_client(
    upstream, client, call, started, monkeypatch
):
    send_quickly(monkeypatch)
    upstream.answer(" " if started else "")
    upstream.hangs = True
    with pytest.raises(openai.APIStatusError, match="charge it twice") as caught:
        call(client)
    assert caught.value.status_code == 504
    assert len(upstream.posts) == 1


def test_a_failure_after_text_is_not_sent_again_by_the_client(upstream, client):
    upstream.answer(event("content", {"content": "x" * 500}))
    upstream.drop_after_body = True
    with pytest.raises(openai.APIError, match="charge it twice"):
        ask(client, stream=True)
    assert len(upstream.posts) == 1


def test_an_upload_that_may_have_arrived_is_not_sent_again(upstream, client):
    upstream.assets_work = False
    upstream.drop_at_once = True
    with pytest.raises(openai.APIStatusError):
        ask_with_image(client)
    assert len(upstream.posts) == 1


def test_a_chat_with_an_image_is_sent_once(upstream, client):
    upstream.answer(record([], "PROCESSING"))
    with pytest.raises(openai.APIStatusError):
        ask_with_image(client)
    assert len(upstream.posts) == 2
    assert upstream.posts[0].endswith("/assets")


def test_an_unexpected_error_is_not_sent_again(upstream, client, monkeypatch):
    def fail(_text: str) -> str:
        raise RuntimeError("a defect of the gateway")

    monkeypatch.setattr(server, "clean_text", fail)
    upstream.answer(record(["hello"]))
    with pytest.raises(openai.InternalServerError):
        ask(client)
    assert len(upstream.posts) == 1


def test_a_decline_does_not_hide_a_later_attempt_that_broke(
    upstream, client, monkeypatch
):
    """The gateway was declined, sent the request again and lost the answer."""
    monkeypatch.setattr(server.config, "MAX_UPSTREAM_RETRIES", 1)
    monkeypatch.setattr(server.config, "UPSTREAM_RETRY_BACKOFF_SECONDS", 0.0)
    upstream.decline_first = True
    upstream.drop_at_once = True
    with pytest.raises(openai.RateLimitError):
        ask(client)
    assert len(upstream.posts) == 2


@pytest.mark.parametrize("status", [429, 503])
def test_a_declined_request_may_be_sent_again(upstream, client, status):
    upstream.answer({"error": {"message": "Slow down"}}, status)
    with pytest.raises(openai.APIStatusError):
        ask(client.with_options(max_retries=1))
    assert len(upstream.posts) == 2


@pytest.mark.parametrize("call", [chat, lambda: chat(stream=True), image])
def test_a_request_that_never_left_may_be_sent_again(upstream, call, monkeypatch):
    call()  # Fills the model catalog, which the next lines make unreachable.
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{unused.getsockname()[1]}"
    monkeypatch.setattr(server.config, "ONE_MIN_API_BASE_URL", base)
    response = call()
    error = assert_error(response, 502, "upstream_unreachable")
    assert "was not sent" in error["message"]
    assert "x-should-retry" not in response.headers


@pytest.mark.parametrize(
    "exc,expected",
    [
        (server.requests.ConnectTimeout(), True),
        (server.requests.ReadTimeout(), False),
        (server.requests.ConnectionError("reset"), False),
        (server.requests.exceptions.SSLError("bad record"), False),
        (server.requests.exceptions.ChunkedEncodingError(), False),
    ],
)
def test_only_a_connection_never_made_counts_as_not_reached(exc, expected):
    assert server.never_reached(exc) is expected
    assert server.network_failure(exc).may_resend is expected


# --- What is left out or lost is named ---


def test_images_left_out_are_named_by_the_record(upstream, client, caplog):
    upstream.answer(with_id(image_record(KEYS, address(KEYS[0]))))
    raw = client.images.with_raw_response.generate(model="flux", prompt="a cat", n=4)
    assert [item.url for item in raw.parse().data] == [address(KEYS[0])]
    assert raw.headers["x-1min-record-id"] == RECORD_ID
    assert raw.headers["access-control-expose-headers"] == "x-1min-record-id"
    assert f"1 of 4 images of record {RECORD_ID}" in caplog.text
    assert KEYS[1] not in caplog.text


def test_images_left_out_by_a_lookup_are_named_too(upstream):
    upstream.answer(with_id(record([], "PROCESSING")))
    upstream.lookup = (200, with_id(image_record(KEYS[:2], address(KEYS[0]))))
    response = image()
    assert response.json["data"] == [{"url": address(KEYS[0])}]
    assert response.headers["x-1min-record-id"] == RECORD_ID


@pytest.mark.parametrize(
    "body",
    [
        with_id(image_record(KEYS[:1], address(KEYS[0]))),
        with_id(image_record(KEYS[:2], address(KEYS[0])), "bad id\r\nx: y"),
    ],
)
def test_no_record_is_named_without_need_or_a_usable_id(upstream, body):
    upstream.answer(body)
    response = image()
    assert response.status_code == 200
    assert "x-1min-record-id" not in response.headers


def test_an_unfinished_image_with_an_address_is_not_returned(upstream):
    body = with_id(image_record(KEYS[:1], address(KEYS[0])))
    body["aiRecord"]["status"] = "PROCESSING"
    upstream.answer(body)
    upstream.lookup = (200, body)
    message = assert_error(image(), 504, "upstream_timeout")["message"]
    assert KEYS[0] in message
    assert "Signature" not in message


def test_the_key_of_the_caller_is_removed_from_a_storage_key(upstream):
    upstream.answer(with_id(image_record([f"images/{API_KEY}.png"])))
    message = assert_error(image(), 502, "upstream_error")["message"]
    assert "images/[redacted].png" in message
    assert API_KEY not in message


def test_no_part_of_the_key_of_the_caller_is_left_by_a_cut(upstream):
    start = "x" * (server.MAX_ERROR_MESSAGE - 8)
    upstream.answer(with_id(image_record([start + API_KEY + ".png"])))
    message = assert_error(image(), 502, "upstream_error")["message"]
    assert start in message
    assert API_KEY[:4] not in message


@pytest.mark.parametrize("how", ["dropped", "timeout", "524"])
def test_a_lost_image_request_says_that_there_is_no_record_id(
    upstream, client, monkeypatch, how
):
    upstream.answer("", 524 if how == "524" else 200, "application/json")
    if how == "dropped":
        upstream.drop_at_once = True
    elif how == "timeout":
        send_quickly(monkeypatch)
        upstream.hangs = True
    with pytest.raises(openai.APIStatusError, match="no record id") as caught:
        client.images.generate(model="flux", prompt="a cat")
    assert caught.value.status_code == (502 if how == "dropped" else 504)
    assert "charge it twice" in caught.value.message
    assert len(upstream.posts) == 1
    assert not upstream.lookups
