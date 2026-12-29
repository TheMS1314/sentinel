"""Exercise access logging at the ASGI boundary, including streaming responses."""

import asyncio
import json

import pytest

from app.core import logging_middleware


def test_streaming_requests_keep_independent_ids(monkeypatch):
    logs = []
    monkeypatch.setattr(
        logging_middleware.logger, "info", lambda line: logs.append(json.loads(line))
    )
    monkeypatch.setenv("SENTINEL_INSTANCE_ID", "replica")
    cookies = [(b"set-cookie", b"a=1"), (b"set-cookie", b"b=2")]

    async def app(scope, receive, send):
        await asyncio.sleep(0)
        assert scope["state"]["request_id"] == scope["path"][1:]
        await send(
            {
                "type": "http.response.start",
                "status": 201,
                "headers": [*cookies, (b"x-request-id", b"stale")],
            }
        )
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        await asyncio.sleep(0)
        await send({"type": "http.response.body", "body": b"last"})

    middleware = logging_middleware.StructuredLoggingMiddleware(app)

    async def run(request_id):
        messages = []

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/" + request_id,
            "query_string": b"secret=value",
            "headers": [(b"x-request-id", request_id.encode())],
        }
        await middleware(scope, None, send)
        start, first, last = messages
        assert start["headers"] == [*cookies, (b"x-request-id", request_id.encode())]
        assert first == {
            "type": "http.response.body",
            "body": b"first",
            "more_body": True,
        }
        assert last == {"type": "http.response.body", "body": b"last"}

    async def concurrent():
        await asyncio.gather(run("one"), run("two"))

    asyncio.run(concurrent())
    assert sorted(entry["request_id"] for entry in logs) == ["one", "two"]
    for entry in logs:
        assert entry["path"] == "/" + entry["request_id"]
        assert entry["instance_id"] == "replica"
        assert entry["status_code"] == 201
        assert entry["duration_ms"] >= 0


@pytest.mark.parametrize("kind", ["lifespan", "websocket"])
def test_non_http_passthrough(kind):
    scope = {"type": kind}
    receive, send = object(), object()
    calls = []

    async def app(*args):
        calls.append(args)

    asyncio.run(
        logging_middleware.StructuredLoggingMiddleware(app)(scope, receive, send)
    )
    assert calls == [({"type": kind}, receive, send)]


@pytest.mark.parametrize("enabled", [True, False])
def test_worker_payment_times_are_request_local(monkeypatch, enabled):
    from app.core.payment_timing import phase

    logs = {}

    def record(line):
        data = json.loads(line)
        logs[data["request_id"]] = data

    monkeypatch.setattr(logging_middleware.logger, "info", record)
    monkeypatch.setenv("SENTINEL_PROFILE_PAYMENTS", "1" if enabled else "0")

    def work(label):
        with phase(label):
            pass

    async def app(scope, receive, send):
        await asyncio.to_thread(work, scope["state"]["request_id"])
        await send({"type": "http.response.start", "status": 200, "headers": []})

    middleware = logging_middleware.StructuredLoggingMiddleware(app)

    async def send(message):
        assert len(message["headers"]) == 1

    async def run(label, path="/transactions/evaluate"):
        await middleware(
            {
                "type": "http",
                "path": path,
                "query_string": b"",
                "method": "POST",
                "headers": [(b"x-request-id", label.encode())],
            },
            None,
            send,
        )

    async def concurrent():
        await asyncio.gather(
            run("authorization"), run("dispatch"), run("other", "/health")
        )

    asyncio.run(concurrent())
    assert "payment_ms" not in logs["other"]
    for name in ("authorization", "dispatch"):
        assert set(logs[name].get("payment_ms", {})) == ({name} if enabled else set())
