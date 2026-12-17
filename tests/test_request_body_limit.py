from __future__ import annotations

import asyncio
import datetime as dt
import json
import socket
import threading
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, Literal

import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.responses import StreamingResponse
from starlette.types import Message, Receive, Scope, Send

from trusted_router import storage_rate_limits
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.request_body_limit import (
    _DISCARD_IDLE_SECONDS,
    RequestBodyLimitMiddleware,
    UnreadRequestBodyCloseMiddleware,
    _InFlightBodyBudget,
)
from trusted_router.storage import STORE

HANG_GUARD_SECONDS = 120


def _fake_loop_clock(
    monkeypatch: pytest.MonkeyPatch, start: float = 100.0
) -> Callable[[float], Awaitable[None]]:
    loop: Any = asyncio.get_running_loop()
    now = start
    monkeypatch.setattr(loop, "time", lambda: now)
    select = loop._selector.select

    def select_at_once(timeout: float | None = None) -> Any:
        # Only the test moves this clock, so a wait for it would never end.
        found = select(0)
        assert found or timeout == 0, "nothing is left to run, and the test is not over"
        return found

    monkeypatch.setattr(loop._selector, "select", select_at_once)

    async def advance(seconds: float) -> None:
        nonlocal now
        now += seconds
        # First turn moves due timers to the ready queue; second delivers any cancellation.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    return advance


def _scope(
    headers: Iterable[tuple[bytes, bytes]],
    *,
    method: str = "POST",
    path: str = "/v1/mcp",
) -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": list(headers),
        "client": ("testclient", 50000),
        "server": ("trustedrouter.com", 443),
    }


async def _run(
    *,
    headers: Iterable[tuple[bytes, bytes]] = (),
    chunks: Iterable[bytes] = (),
    max_bytes: int = 8,
    read_body: bool = True,
    method: str = "POST",
    wrap_unread_close: bool = False,
    max_in_flight_bytes: int | None = None,
    max_concurrent_bodies: int = 16,
    read_timeout_seconds: float = HANG_GUARD_SECONDS,
) -> tuple[list[Message], list[bytes], int]:
    pending = list(chunks)
    receive_calls = 0
    delivered: list[bytes] = []
    sent: list[Message] = []

    async def receive() -> Message:
        nonlocal receive_calls
        receive_calls += 1
        body = pending.pop(0) if pending else b""
        return {
            "type": "http.request",
            "body": body,
            "more_body": bool(pending),
        }

    async def send(message: Message) -> None:
        sent.append(message)

    async def app(_scope: Scope, app_receive: Receive, app_send: Send) -> None:
        if read_body:
            while True:
                message = await app_receive()
                if message["type"] != "http.request":
                    break
                delivered.append(message.get("body", b""))
                if not message.get("more_body", False):
                    break
        await app_send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await app_send({"type": "http.response.body", "body": b"ok"})

    middleware: Any = RequestBodyLimitMiddleware(
        app,
        max_bytes=max_bytes,
        max_in_flight_bytes=max_in_flight_bytes,
        max_concurrent_bodies=max_concurrent_bodies,
        read_timeout_seconds=read_timeout_seconds,
    )
    if wrap_unread_close:
        middleware = UnreadRequestBodyCloseMiddleware(middleware)
    await middleware(_scope(headers, method=method), receive, send)
    return sent, delivered, receive_calls


def _status(messages: list[Message]) -> int:
    start = next(message for message in messages if message["type"] == "http.response.start")
    return int(start["status"])


def _json_body(messages: list[Message]) -> dict[str, Any]:
    raw = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    return dict(json.loads(raw))


def _response_header(messages: list[Message], name: bytes) -> bytes | None:
    start = next(message for message in messages if message["type"] == "http.response.start")
    return next(
        (value for key, value in start["headers"] if key.lower() == name.lower()),
        None,
    )


def test_declared_oversize_is_rejected_without_reading_or_calling_route() -> None:
    messages, delivered, receive_calls = asyncio.run(
        _run(headers=[(b"content-length", b"9")], chunks=[b"ignored"])
    )

    assert _status(messages) == 413
    assert _json_body(messages)["error"]["type"] == "payload_too_large"
    assert _response_header(messages, b"connection") == b"close"
    assert delivered == []
    assert receive_calls == 0


@pytest.mark.parametrize(
    "headers",
    [
        [(b"content-length", b"bogus")],
        [(b"content-length", b"-1")],
        [(b"content-length", b"9" * 5_000)],
        [(b"content-length", b"1 ")],
        [(b"content-length", b"1"), (b"content-length", b"1")],
        [(b"content-length", b"1"), (b"transfer-encoding", b"chunked")],
        [(b"transfer-encoding", b"")],
        [(b"transfer-encoding", b"gzip")],
        [(b"transfer-encoding", b"chunked"), (b"transfer-encoding", b"chunked")],
    ],
)
def test_invalid_or_ambiguous_content_length_is_rejected(
    headers: list[tuple[bytes, bytes]],
) -> None:
    messages, delivered, receive_calls = asyncio.run(_run(headers=headers, chunks=[b"x"]))

    assert _status(messages) == 400
    assert _json_body(messages)["error"]["type"] == "bad_request"
    assert _response_header(messages, b"connection") == b"close"
    assert delivered == []
    assert receive_calls == 0


def test_chunked_body_is_counted_without_prebuffering_and_overflow_chunk_is_hidden() -> None:
    messages, delivered, receive_calls = asyncio.run(
        _run(
            headers=[(b"transfer-encoding", b"chunked")],
            chunks=[b"1234", b"5678", b"9"],
        )
    )

    assert _status(messages) == 413
    assert _json_body(messages)["error"]["type"] == "payload_too_large"
    assert _response_header(messages, b"connection") == b"close"
    assert delivered == [b"1234", b"5678", b""]
    assert receive_calls == 3


def test_exact_limit_is_delivered_incrementally() -> None:
    messages, delivered, receive_calls = asyncio.run(
        _run(
            headers=[(b"transfer-encoding", b"chunked")],
            chunks=[b"1234", b"5678"],
        )
    )

    assert _status(messages) == 200
    assert delivered == [b"1234", b"5678"]
    assert receive_calls == 2


def test_route_that_does_not_read_body_and_streaming_response_are_untouched() -> None:
    messages, delivered, receive_calls = asyncio.run(
        _run(
            headers=[(b"transfer-encoding", b"chunked")],
            chunks=[b"larger-than-the-limit"],
            read_body=False,
        )
    )

    assert _status(messages) == 200
    assert delivered == []
    assert receive_calls == 0
    assert b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    ) == b"ok"


def test_outer_wrapper_closes_a_response_when_possible_body_was_not_consumed() -> None:
    messages, delivered, receive_calls = asyncio.run(
        _run(
            headers=[(b"transfer-encoding", b"chunked")],
            chunks=[b"ignored"],
            read_body=False,
            wrap_unread_close=True,
        )
    )

    assert _status(messages) == 200
    assert _response_header(messages, b"connection") == b"close"
    assert delivered == []
    # The wrapper read the body to throw it away; the application saw none.
    assert receive_calls == 1


def test_outer_wrapper_closes_unread_unknown_length_post_response() -> None:
    messages, delivered, receive_calls = asyncio.run(
        _run(
            chunks=[b"ignored"],
            read_body=False,
            wrap_unread_close=True,
        )
    )

    assert _status(messages) == 200
    assert _response_header(messages, b"connection") == b"close"
    assert delivered == []
    # The wrapper read the body to throw it away; the application saw none.
    assert receive_calls == 1


def test_total_body_read_deadline_rejects_a_drip_before_route_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> list[Message]:
        advance = _fake_loop_clock(monkeypatch)
        sent: list[Message] = []

        async def receive() -> Message:
            await advance(0.01)
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def send(message: Message) -> None:
            sent.append(message)

        async def app(_scope: Scope, app_receive: Receive, app_send: Send) -> None:
            await app_receive()
            await app_send({"type": "http.response.start", "status": 200, "headers": []})
            await app_send({"type": "http.response.body", "body": b"late"})

        middleware = UnreadRequestBodyCloseMiddleware(
            RequestBodyLimitMiddleware(
                app,
                max_bytes=8,
                max_in_flight_bytes=8,
                max_concurrent_bodies=1,
                read_timeout_seconds=0.01,
            ),
            discard_idle_seconds=HANG_GUARD_SECONDS,
            max_discard_seconds=HANG_GUARD_SECONDS,
        )
        await middleware(
            _scope([(b"content-length", b"1")]),
            receive,
            send,
        )
        return sent

    messages = asyncio.run(scenario())
    assert _status(messages) == 408
    assert _response_header(messages, b"connection") == b"close"
    assert _json_body(messages)["error"]["message"] == "Request body timed out"


def test_server_work_before_the_first_read_does_not_spend_the_upload_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The whole body is already available. A route that is slow before it
    # reads (here 0.2 s of fake time against a 0.1 s upload budget) must not turn
    # that into a 408 that blames the upload.
    async def scenario() -> tuple[list[Message], list[bytes]]:
        advance = _fake_loop_clock(monkeypatch)
        sent: list[Message] = []
        delivered: list[bytes] = []

        async def receive() -> Message:
            await asyncio.sleep(0)
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def send(message: Message) -> None:
            sent.append(message)

        async def app(_scope: Scope, app_receive: Receive, app_send: Send) -> None:
            await advance(0.2)
            message = await app_receive()
            delivered.append(message.get("body", b""))
            await app_send({"type": "http.response.start", "status": 200, "headers": []})
            await app_send({"type": "http.response.body", "body": b"ok"})

        middleware = RequestBodyLimitMiddleware(
            app,
            max_bytes=8,
            max_in_flight_bytes=8,
            max_concurrent_bodies=1,
            read_timeout_seconds=0.1,
        )
        await middleware(_scope([(b"content-length", b"1")]), receive, send)
        return sent, delivered

    messages, delivered = asyncio.run(scenario())
    assert _status(messages) == 200
    assert delivered == [b"x"]


def test_upload_deadline_is_total_across_reads_from_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each chunk arrives well within the budget (0.03 s of 0.1 s), but together
    # they do not. The clock starts at the first read and never restarts.
    async def scenario() -> tuple[list[Message], list[bytes]]:
        advance = _fake_loop_clock(monkeypatch)
        sent: list[Message] = []
        pending = [b"a", b"b", b"c", b"d", b"e", b"f", b"g", b"h"]

        async def receive() -> Message:
            await advance(0.03)
            body = pending.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(pending)}

        async def send(message: Message) -> None:
            sent.append(message)

        async def app(_scope: Scope, app_receive: Receive, app_send: Send) -> None:
            while True:
                message = await app_receive()
                if not message.get("more_body", False):
                    break
            await app_send({"type": "http.response.start", "status": 200, "headers": []})
            await app_send({"type": "http.response.body", "body": b"late"})

        middleware = RequestBodyLimitMiddleware(
            app,
            max_bytes=8,
            max_in_flight_bytes=8,
            max_concurrent_bodies=1,
            read_timeout_seconds=0.1,
        )
        await middleware(_scope([(b"transfer-encoding", b"chunked")]), receive, send)
        return sent, pending

    messages, pending = asyncio.run(scenario())
    assert _status(messages) == 408
    assert _response_header(messages, b"connection") == b"close"
    assert _json_body(messages)["error"]["message"] == "Request body timed out"
    assert pending == [b"d", b"e", b"f", b"g", b"h"]


def test_completed_request_body_does_not_truncate_asgi_23_streaming_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> list[Message]:
        advance = _fake_loop_clock(monkeypatch)
        sent: list[Message] = []
        receive_calls = 0
        disconnect_listening = asyncio.Event()
        disconnect = asyncio.Event()

        async def receive() -> Message:
            nonlocal receive_calls
            receive_calls += 1
            if receive_calls == 1:
                return {"type": "http.request", "body": b"x", "more_body": False}
            disconnect_listening.set()
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            sent.append(message)

        async def app(scope: Scope, app_receive: Receive, app_send: Send) -> None:
            request = await app_receive()
            assert request.get("body") == b"x"

            async def chunks() -> Any:
                await disconnect_listening.wait()
                for index in range(10):
                    await advance(0.01)
                    yield str(index).encode("ascii")

            await StreamingResponse(chunks())(scope, app_receive, app_send)

        middleware = RequestBodyLimitMiddleware(
            app,
            max_bytes=8,
            max_in_flight_bytes=8,
            max_concurrent_bodies=1,
            read_timeout_seconds=0.035,
        )
        scope = _scope([(b"content-length", b"1")])
        scope["asgi"] = {"version": "3.0", "spec_version": "2.3"}
        await middleware(scope, receive, send)
        return sent

    messages = asyncio.run(scenario())
    assert _status(messages) == 200
    body = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    assert body == b"0123456789"


def test_no_body_http2_streaming_get_does_not_compete_with_slow_post() -> None:
    async def scenario() -> tuple[list[Message], list[Message], int]:
        release_post = asyncio.Event()
        post_receive_started = asyncio.Event()
        disconnect = asyncio.Event()
        post_messages: list[Message] = []
        get_messages: list[Message] = []
        get_receive_calls = 0

        async def app(scope: Scope, app_receive: Receive, app_send: Send) -> None:
            if scope["method"] == "POST":
                await app_receive()
                await app_send(
                    {"type": "http.response.start", "status": 200, "headers": []}
                )
                await app_send({"type": "http.response.body", "body": b"post"})
                return

            async def chunks() -> Any:
                yield b"streaming-get"

            await StreamingResponse(chunks())(scope, app_receive, app_send)

        middleware = RequestBodyLimitMiddleware(
            app,
            max_bytes=8,
            max_in_flight_bytes=8,
            max_concurrent_bodies=1,
            read_timeout_seconds=HANG_GUARD_SECONDS,
        )

        async def post_receive() -> Message:
            post_receive_started.set()
            await release_post.wait()
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def send_post(message: Message) -> None:
            post_messages.append(message)

        async def get_receive() -> Message:
            nonlocal get_receive_calls
            get_receive_calls += 1
            if get_receive_calls == 1:
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send_get(message: Message) -> None:
            get_messages.append(message)

        post = asyncio.create_task(
            middleware(
                _scope([(b"content-length", b"1")]),
                post_receive,
                send_post,
            )
        )
        await post_receive_started.wait()
        get_scope = _scope([], method="GET")
        get_scope["http_version"] = "2"
        get_scope["asgi"] = {"version": "3.0", "spec_version": "2.3"}
        await middleware(get_scope, get_receive, send_get)
        release_post.set()
        await post
        return post_messages, get_messages, get_receive_calls

    post_messages, get_messages, get_receive_calls = asyncio.run(scenario())
    assert _status(post_messages) == 200
    assert _status(get_messages) == 200
    assert get_receive_calls >= 1
    body = b"".join(
        message.get("body", b"")
        for message in get_messages
        if message["type"] == "http.response.body"
    )
    assert body == b"streaming-get"


def test_unknown_length_streaming_get_outlives_request_body_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> list[Message]:
        advance = _fake_loop_clock(monkeypatch)
        sent: list[Message] = []
        receive_calls = 0
        disconnect_listening = asyncio.Event()
        disconnect = asyncio.Event()

        async def receive() -> Message:
            nonlocal receive_calls
            receive_calls += 1
            if receive_calls == 1:
                return {"type": "http.request", "body": b"", "more_body": False}
            disconnect_listening.set()
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            sent.append(message)

        async def app(scope: Scope, app_receive: Receive, app_send: Send) -> None:
            async def chunks() -> Any:
                await disconnect_listening.wait()
                for index in range(6):
                    await advance(0.01)
                    yield str(index).encode("ascii")

            await StreamingResponse(chunks())(scope, app_receive, app_send)

        middleware = RequestBodyLimitMiddleware(
            app,
            max_bytes=8,
            max_in_flight_bytes=8,
            max_concurrent_bodies=1,
            read_timeout_seconds=0.02,
        )
        scope = _scope([], method="GET")
        scope["http_version"] = "2"
        scope["asgi"] = {"version": "3.0", "spec_version": "2.3"}
        await middleware(scope, receive, send)
        return sent

    messages = asyncio.run(scenario())
    assert _status(messages) == 200
    body = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    assert body == b"012345"


def test_body_upload_concurrency_refuses_without_reading_then_recovers() -> None:
    async def scenario() -> tuple[list[int], int]:
        release_first = asyncio.Event()
        first_receive_started = asyncio.Event()
        statuses: list[int] = []
        route_calls = 0

        async def app(_scope: Scope, app_receive: Receive, app_send: Send) -> None:
            nonlocal route_calls
            route_calls += 1
            await app_receive()
            await app_send({"type": "http.response.start", "status": 200, "headers": []})
            await app_send({"type": "http.response.body", "body": b"ok"})

        middleware = RequestBodyLimitMiddleware(
            app,
            max_bytes=8,
            max_in_flight_bytes=16,
            max_concurrent_bodies=1,
            read_timeout_seconds=HANG_GUARD_SECONDS,
        )

        async def call(*, blocked: bool) -> None:
            messages: list[Message] = []

            async def receive() -> Message:
                if blocked:
                    first_receive_started.set()
                    await release_first.wait()
                return {"type": "http.request", "body": b"1234", "more_body": False}

            async def send(message: Message) -> None:
                messages.append(message)

            await middleware(
                _scope([(b"content-length", b"4")]),
                receive,
                send,
            )
            statuses.append(_status(messages))

        first = asyncio.create_task(call(blocked=True))
        await first_receive_started.wait()
        await call(blocked=False)
        release_first.set()
        await first
        await call(blocked=False)
        return statuses, route_calls

    statuses, route_calls = asyncio.run(scenario())
    assert statuses == [503, 200, 200]
    assert route_calls == 2


def test_unknown_length_http2_posts_are_admitted_before_route_work() -> None:
    async def scenario() -> tuple[list[int], int, int, int]:
        release_uploads = asyncio.Event()
        first_route_entered = asyncio.Event()
        statuses: list[int] = []
        route_calls = 0
        receive_calls = 0

        async def app(_scope: Scope, app_receive: Receive, app_send: Send) -> None:
            nonlocal route_calls
            route_calls += 1
            first_route_entered.set()
            await app_receive()
            await app_send({"type": "http.response.start", "status": 200, "headers": []})
            await app_send({"type": "http.response.body", "body": b"ok"})

        middleware = RequestBodyLimitMiddleware(
            app,
            max_bytes=8,
            max_in_flight_bytes=8,
            max_concurrent_bodies=1,
            read_timeout_seconds=HANG_GUARD_SECONDS,
        )

        async def call() -> None:
            nonlocal receive_calls
            messages: list[Message] = []

            async def receive() -> Message:
                nonlocal receive_calls
                receive_calls += 1
                await release_uploads.wait()
                return {"type": "http.request", "body": b"x", "more_body": False}

            async def send(message: Message) -> None:
                messages.append(message)

            scope = _scope([])
            scope["http_version"] = "2"
            await middleware(scope, receive, send)
            statuses.append(_status(messages))

        first = asyncio.create_task(call())
        await first_route_entered.wait()
        contenders = [asyncio.create_task(call()) for _ in range(19)]
        # Every contender either receives an admission response or exposes the
        # regression by entering the route before the first body byte arrives.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        route_calls_before_release = route_calls
        receive_calls_before_release = receive_calls
        completed_contenders = sum(task.done() for task in contenders)

        release_uploads.set()
        await asyncio.gather(first, *contenders)
        return (
            statuses,
            route_calls_before_release,
            receive_calls_before_release,
            completed_contenders,
        )

    statuses, route_calls, receive_calls, completed_contenders = asyncio.run(scenario())
    assert route_calls == 1
    assert receive_calls == 1
    assert completed_contenders == 19
    assert statuses.count(200) == 1
    assert statuses.count(503) == 19


def test_explicit_zero_length_post_does_not_consume_upload_slot() -> None:
    async def scenario() -> tuple[int, int]:
        release_unknown = asyncio.Event()
        unknown_entered = asyncio.Event()
        zero_messages: list[Message] = []
        unknown_messages: list[Message] = []
        route_calls = 0

        async def app(scope: Scope, app_receive: Receive, app_send: Send) -> None:
            nonlocal route_calls
            route_calls += 1
            if not scope["headers"]:
                unknown_entered.set()
                await app_receive()
            await app_send({"type": "http.response.start", "status": 200, "headers": []})
            await app_send({"type": "http.response.body", "body": b"ok"})

        middleware = RequestBodyLimitMiddleware(
            app,
            max_bytes=8,
            max_in_flight_bytes=8,
            max_concurrent_bodies=1,
            read_timeout_seconds=HANG_GUARD_SECONDS,
        )

        async def unknown_receive() -> Message:
            await release_unknown.wait()
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def send_unknown(message: Message) -> None:
            unknown_messages.append(message)

        async def unused_receive() -> Message:
            raise AssertionError("Content-Length: 0 route read a body")

        async def send_zero(message: Message) -> None:
            zero_messages.append(message)

        unknown_scope = _scope([])
        unknown_scope["http_version"] = "2"
        unknown = asyncio.create_task(
            middleware(unknown_scope, unknown_receive, send_unknown)
        )
        await unknown_entered.wait()
        await middleware(
            _scope([(b"content-length", b"0")]),
            unused_receive,
            send_zero,
        )
        release_unknown.set()
        await unknown
        assert _status(unknown_messages) == 200
        return _status(zero_messages), route_calls

    zero_status, route_calls = asyncio.run(scenario())
    assert zero_status == 200
    assert route_calls == 2


def test_empty_options_does_not_compete_with_slow_post_upload() -> None:
    async def scenario() -> tuple[int, int]:
        release_post = asyncio.Event()
        post_receive_started = asyncio.Event()
        post_messages: list[Message] = []
        options_messages: list[Message] = []

        async def app(scope: Scope, app_receive: Receive, app_send: Send) -> None:
            if scope["method"] == "POST":
                await app_receive()
                status = 200
            else:
                status = 204
            await app_send(
                {"type": "http.response.start", "status": status, "headers": []}
            )
            await app_send({"type": "http.response.body", "body": b""})

        middleware = RequestBodyLimitMiddleware(
            app,
            max_bytes=8,
            max_in_flight_bytes=8,
            max_concurrent_bodies=1,
            read_timeout_seconds=HANG_GUARD_SECONDS,
        )

        async def post_receive() -> Message:
            post_receive_started.set()
            await release_post.wait()
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def send_post(message: Message) -> None:
            post_messages.append(message)

        async def unused_options_receive() -> Message:
            raise AssertionError("empty OPTIONS route read a request body")

        async def send_options(message: Message) -> None:
            options_messages.append(message)

        post = asyncio.create_task(
            middleware(
                _scope([(b"content-length", b"1")]),
                post_receive,
                send_post,
            )
        )
        await post_receive_started.wait()
        options_scope = _scope([], method="OPTIONS")
        options_scope["http_version"] = "2"
        await middleware(options_scope, unused_options_receive, send_options)
        release_post.set()
        await post
        return _status(post_messages), _status(options_messages)

    post_status, options_status = asyncio.run(scenario())
    assert post_status == 200
    assert options_status == 204


@pytest.mark.parametrize(
    "get_headers",
    [
        [(b"content-length", b"1")],
        [(b"transfer-encoding", b"chunked")],
    ],
)
def test_known_framed_get_body_still_reserves_before_receive(
    get_headers: list[tuple[bytes, bytes]],
) -> None:
    async def scenario() -> tuple[int, int, int]:
        release_post = asyncio.Event()
        post_receive_started = asyncio.Event()
        post_messages: list[Message] = []
        get_messages: list[Message] = []
        get_source_reads = 0

        async def app(_scope: Scope, app_receive: Receive, app_send: Send) -> None:
            await app_receive()
            await app_send({"type": "http.response.start", "status": 200, "headers": []})
            await app_send({"type": "http.response.body", "body": b"ok"})

        middleware = RequestBodyLimitMiddleware(
            app,
            max_bytes=8,
            max_in_flight_bytes=8,
            max_concurrent_bodies=1,
            read_timeout_seconds=HANG_GUARD_SECONDS,
        )

        async def post_receive() -> Message:
            post_receive_started.set()
            await release_post.wait()
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def send_post(message: Message) -> None:
            post_messages.append(message)

        async def get_receive() -> Message:
            nonlocal get_source_reads
            get_source_reads += 1
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def send_get(message: Message) -> None:
            get_messages.append(message)

        post = asyncio.create_task(
            middleware(
                _scope([(b"content-length", b"1")]),
                post_receive,
                send_post,
            )
        )
        await post_receive_started.wait()
        await middleware(
            _scope(get_headers, method="GET"),
            get_receive,
            send_get,
        )
        release_post.set()
        await post
        return _status(post_messages), _status(get_messages), get_source_reads

    post_status, get_status, get_source_reads = asyncio.run(scenario())
    assert post_status == 200
    assert get_status == 503
    assert get_source_reads == 0


def test_unread_safe_method_body_does_not_reserve_upload_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> tuple[int, int]:
        advance = _fake_loop_clock(monkeypatch)
        get_started = asyncio.Event()
        release_get = asyncio.Event()
        get_messages: list[Message] = []
        post_messages: list[Message] = []

        async def app(scope: Scope, app_receive: Receive, app_send: Send) -> None:
            if scope["method"] == "GET":
                get_started.set()
                await release_get.wait()
            else:
                await app_receive()
            await app_send({"type": "http.response.start", "status": 200, "headers": []})
            await app_send({"type": "http.response.body", "body": b"ok"})

        middleware = UnreadRequestBodyCloseMiddleware(
            RequestBodyLimitMiddleware(
                app,
                max_bytes=8,
                max_in_flight_bytes=8,
                max_concurrent_bodies=1,
                read_timeout_seconds=HANG_GUARD_SECONDS,
            )
        )

        async def unread_get_receive() -> Message:
            # Never sent: the wrapper stops waiting for it after its second.
            await advance(_DISCARD_IDLE_SECONDS)
            await asyncio.Future()
            raise AssertionError("unreachable")

        async def post_receive() -> Message:
            return {"type": "http.request", "body": b"1234", "more_body": False}

        async def send_get(message: Message) -> None:
            get_messages.append(message)

        async def send_post(message: Message) -> None:
            post_messages.append(message)

        get_task = asyncio.create_task(
            middleware(
                _scope([(b"content-length", b"4")], method="GET"),
                unread_get_receive,
                send_get,
            )
        )
        await get_started.wait()
        await middleware(
            _scope([(b"content-length", b"4")]),
            post_receive,
            send_post,
        )
        release_get.set()
        await get_task
        assert _response_header(get_messages, b"connection") == b"close"
        return _status(get_messages), _status(post_messages)

    get_status, post_status = asyncio.run(scenario())
    assert (get_status, post_status) == (200, 200)


def test_weighted_body_budget_refuses_overcommit_and_releases_exactly() -> None:
    budget = _InFlightBodyBudget(8)
    start = threading.Barrier(6, timeout=HANG_GUARD_SECONDS)
    reservations_done = threading.Barrier(6, timeout=HANG_GUARD_SECONDS)
    release = threading.Event()
    admitted: list[bool] = []

    def contender() -> None:
        start.wait()
        accepted = budget.reserve(2)
        admitted.append(accepted)
        reservations_done.wait()
        if accepted:
            assert release.wait(timeout=HANG_GUARD_SECONDS)
            budget.release(2)

    threads = [threading.Thread(target=contender) for _ in range(5)]
    for thread in threads:
        thread.start()
    try:
        start.wait()
        reservations_done.wait()

        assert admitted.count(True) == 4
        assert admitted.count(False) == 1
        assert budget.in_flight == 8
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=HANG_GUARD_SECONDS)
            assert not thread.is_alive()
    assert budget.in_flight == 0
    assert budget.reserve(8)
    budget.release(8)


def test_request_body_limit_must_be_positive() -> None:
    with pytest.raises(ValueError, match="TR_MAX_REQUEST_BODY_BYTES must be positive"):
        Settings(environment="test", max_request_body_bytes=0)


def test_request_body_capacity_settings_are_fail_closed() -> None:
    with pytest.raises(ValueError, match="TR_MAX_IN_FLIGHT_REQUEST_BODY_BYTES"):
        Settings(
            environment="test",
            max_request_body_bytes=9,
            max_in_flight_request_body_bytes=8,
        )
    with pytest.raises(ValueError, match="TR_MAX_CONCURRENT_REQUEST_BODIES"):
        Settings(environment="test", max_concurrent_request_bodies=0)
    with pytest.raises(ValueError, match="TR_REQUEST_BODY_READ_TIMEOUT_SECONDS"):
        Settings(environment="test", request_body_read_timeout_seconds=0)


def test_registered_middleware_rejects_declared_body_before_mcp_parsing() -> None:
    client = TestClient(
        create_app(
            Settings(environment="test", max_request_body_bytes=8),
            init_observability=False,
        )
    )

    response = client.post("/mcp", content=b"123456789")

    assert response.status_code == 413
    assert response.json()["error"]["type"] == "payload_too_large"
    assert response.headers["connection"] == "close"


def test_anonymous_mcp_rejects_before_the_application_reads_a_chunked_body() -> None:
    app = create_app(
        Settings(environment="test", max_request_body_bytes=8),
        init_observability=False,
    )
    # Watch what the application reads, inside the wrapper that discards.
    layer: Any = app.build_middleware_stack()
    app.middleware_stack = layer
    while not isinstance(layer, UnreadRequestBodyCloseMiddleware):
        layer = layer.app
    application = layer.app
    reads = 0

    async def watched(scope: Scope, receive: Receive, send: Send) -> None:
        async def counted_receive() -> Message:
            nonlocal reads
            reads += 1
            return await receive()

        await application(scope, counted_receive, send)

    layer.app = watched

    response = TestClient(app).post("/mcp", content=iter([b"1234", b"5678", b"9"]))

    assert response.status_code == 401
    assert response.json()["error"]["type"] == "unauthorized"
    assert response.headers["connection"] == "close"
    assert reads == 0


def test_authenticated_mcp_streamed_body_still_enforces_body_limit() -> None:
    client = TestClient(
        create_app(
            Settings(environment="test", max_request_body_bytes=8),
            init_observability=False,
        )
    )
    user = STORE.ensure_user("mcp-body-limit@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    raw_key, _api_key = STORE.create_api_key(
        workspace_id=workspace.id,
        name="MCP body limit",
        creator_user_id=user.id,
    )

    response = client.post(
        "/mcp",
        headers={"authorization": f"Bearer {raw_key}"},
        content=iter([b"1234", b"5678", b"9"]),
    )

    assert response.status_code == 413
    assert response.json()["error"]["type"] == "payload_too_large"
    assert response.headers["connection"] == "close"


def test_malformed_framing_is_still_counted_by_source_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Both requests must share a wall-clock minute: the limiter's window
    # tumbles on the minute (see test_x402_billing.py).
    monkeypatch.setattr(
        storage_rate_limits,
        "utcnow",
        lambda: dt.datetime(2026, 9, 28, 12, 0, 30, tzinfo=dt.UTC),
    )
    client = TestClient(
        create_app(
            Settings(environment="test", rate_limit_ip_per_window=1),
            init_observability=False,
        )
    )
    headers = [("content-length", "1"), ("content-length", "1")]

    first = client.post("/mcp", headers=headers, content=b"x")
    second = client.post("/mcp", headers=headers, content=b"x")

    assert first.status_code == 400
    assert first.headers["connection"] == "close"
    assert second.status_code == 429
    assert second.json()["error"]["type"] == "rate_limited"
    assert second.headers["connection"] == "close"


async def _refuse(_scope: Scope, _receive: Receive, send: Send) -> None:
    """Answer as an auth check does: without reading the body."""
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [(b"content-length", b"2")],
        }
    )
    await send({"type": "http.response.body", "body": b"no"})


@contextmanager
def _serve(app: Any, http: Literal["h11", "httptools"]) -> Iterator[int]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(
            uvicorn.Config(app, http=http, lifespan="off", log_config=None, access_log=False)
        )
        started_or_over = threading.Event()
        startup = server.startup

        async def signalled_startup(sockets: list[socket.socket] | None = None) -> None:
            await startup(sockets=sockets)
            started_or_over.set()

        def run() -> None:
            try:
                server.run(sockets=[listener])
            finally:
                started_or_over.set()

        server.startup = signalled_startup  # type: ignore[method-assign]
        thread = threading.Thread(target=run)
        thread.start()
        try:
            assert started_or_over.wait(HANG_GUARD_SECONDS)
            assert server.started
            yield listener.getsockname()[1]
        finally:
            server.should_exit = True
            thread.join(timeout=HANG_GUARD_SECONDS)
            assert not thread.is_alive()


def _upload_head(body_bytes: int, *headers: bytes) -> bytes:
    lines = [
        b"POST /mcp HTTP/1.1",
        b"Host: testserver",
        b"Content-Type: application/json",
        b"Content-Length: %d" % body_bytes,
        *headers,
    ]
    return b"\r\n".join(lines) + b"\r\n\r\n"


@pytest.mark.parametrize("http", ["h11", "httptools"])
@pytest.mark.parametrize("whole_app", [False, True])
@pytest.mark.parametrize(
    ("body_bytes", "status_line"),
    [
        (2_000_000, b"HTTP/1.1 401 Unauthorized"),
        (20_000_000, b"HTTP/1.1 413 Request Entity Too Large"),
    ],
)
def test_an_early_refusal_survives_a_body_still_being_sent(
    http: Literal["h11", "httptools"],
    whole_app: bool,
    body_bytes: int,
    status_line: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over a real socket: the sender has all of its answer, never a reset.

    The peer writes its whole body before it reads, as Cloud Run's front end
    may. Closing over the unread rest would reset the connection, which fails
    the write or drops the answer.
    """
    # Room for a loaded machine: the bounds have tests of their own.
    patient = {
        "discard_idle_seconds": HANG_GUARD_SECONDS,
        "max_discard_seconds": HANG_GUARD_SECONDS,
    }
    if whole_app:
        # Every other middleware stands between the refusal and the wrapper.
        monkeypatch.setattr(
            UnreadRequestBodyCloseMiddleware.__init__, "__kwdefaults__",
            {**UnreadRequestBodyCloseMiddleware.__init__.__kwdefaults__, **patient},
        )
        app: Any = create_app(Settings(environment="test"), init_observability=False)
    else:
        app = UnreadRequestBodyCloseMiddleware(
            RequestBodyLimitMiddleware(_refuse, max_bytes=4 * 1024 * 1024), **patient
        )
    with _serve(app, http) as port:
        for headers in [(), (b"Expect: 100-continue",)] * 3:
            with socket.create_connection(("127.0.0.1", port), timeout=HANG_GUARD_SECONDS) as peer:
                peer.sendall(_upload_head(body_bytes, *headers))
                peer.sendall(b"x" * body_bytes)
                answer = b""
                while chunk := peer.recv(65536):
                    answer += chunk
            head, _, content = answer.partition(b"\r\n\r\n")
            assert head.startswith(status_line)
            assert b"connection: close" in head.lower()
            assert content


@pytest.mark.parametrize("http", ["h11", "httptools"])
def test_a_peer_that_waits_to_send_its_body_is_refused_without_it(
    http: Literal["h11", "httptools"],
) -> None:
    app = UnreadRequestBodyCloseMiddleware(
        _refuse, discard_idle_seconds=1000, max_discard_seconds=1000
    )
    with _serve(app, http) as port:
        with socket.create_connection(("127.0.0.1", port), timeout=HANG_GUARD_SECONDS) as peer:
            peer.sendall(_upload_head(2_000_000, b"Expect: 100-continue"))
            answer = b""
            # All of it, long before the wait for a body would end.
            while not answer.endswith(b"\r\n\r\nno"):
                chunk = peer.recv(65536)
                assert chunk, answer
                answer += chunk
    # Not "HTTP/1.1 100 Continue", which asks for the body.
    assert answer.startswith(b"HTTP/1.1 401 Unauthorized\r\n")


async def _discard(
    receive: Receive, app: Any = _refuse, **bounds: Any
) -> tuple[UnreadRequestBodyCloseMiddleware, list[Message]]:
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    bounds.setdefault("discard_idle_seconds", HANG_GUARD_SECONDS)
    bounds.setdefault("max_discard_seconds", HANG_GUARD_SECONDS)
    middleware = UnreadRequestBodyCloseMiddleware(app, **bounds)
    await asyncio.wait_for(
        middleware(_scope([(b"transfer-encoding", b"chunked")]), receive, send),
        timeout=HANG_GUARD_SECONDS,
    )
    return middleware, sent


def _assert_refused_and_closed(sent: list[Message]) -> None:
    assert _status(sent) == 401
    assert _response_header(sent, b"connection") == b"close"
    assert b"".join(message.get("body", b"") for message in sent[1:]) == b"no"
    assert [message.get("more_body", False) for message in sent[1:]] == [True] * (
        len(sent) - 2
    ) + [False]


def test_discard_reads_the_body_to_its_end_and_no_further() -> None:
    chunks = [b"a" * 10, b"", b"b" * 10, b"c"]

    async def receive() -> Message:
        # A read past the end would wait for the client's disconnect.
        assert chunks, "read past the end of the body"
        body = chunks.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(chunks)}

    _middleware, sent = asyncio.run(_discard(receive))

    assert chunks == []
    _assert_refused_and_closed(sent)


def test_discard_stops_at_its_byte_bound() -> None:
    reads = 0

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"x" * 10, "more_body": True}

    _middleware, sent = asyncio.run(_discard(receive, max_discard_bytes=100))

    assert reads == 11
    _assert_refused_and_closed(sent)


def test_discard_does_not_wait_for_a_sender_that_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancelled = 0

    async def scenario() -> list[Message]:
        advance = _fake_loop_clock(monkeypatch)

        async def receive() -> Message:
            nonlocal cancelled
            try:
                await advance(0.01)
            except asyncio.CancelledError:
                cancelled += 1
                raise
            return {"type": "http.request", "body": b"", "more_body": False}

        _middleware, sent = await _discard(
            receive, discard_idle_seconds=0.01, max_discard_seconds=1000.0
        )
        return sent

    sent = asyncio.run(scenario())

    assert cancelled == 1
    _assert_refused_and_closed(sent)


def test_discard_has_a_total_deadline_for_a_sender_that_trickles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = 0

    async def scenario() -> list[Message]:
        advance = _fake_loop_clock(monkeypatch)

        async def receive() -> Message:
            nonlocal reads
            reads += 1
            await advance(0.015)
            return {"type": "http.request", "body": b"x", "more_body": True}

        _middleware, sent = await _discard(
            receive, discard_idle_seconds=1000.0, max_discard_seconds=0.05
        )
        return sent

    sent = asyncio.run(scenario())

    assert reads == 4
    _assert_refused_and_closed(sent)


def test_discard_ends_with_the_client() -> None:
    reads = 0
    seen: list[Message] = []

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        return {"type": "http.disconnect"}

    async def app(scope: Scope, app_receive: Receive, send: Send) -> None:
        await _refuse(scope, app_receive, send)
        seen.append(await app_receive())

    _middleware, sent = asyncio.run(_discard(receive, app))

    # One read discarding, then the application's own: it learns of the
    # disconnect, and is not told that the body ended.
    assert reads == 2
    assert seen == [{"type": "http.disconnect"}]
    _assert_refused_and_closed(sent)


def test_a_body_its_application_read_is_not_waited_for_or_closed_over() -> None:
    reads = 0

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"x", "more_body": False}

    async def app(scope: Scope, app_receive: Receive, send: Send) -> None:
        await app_receive()
        await _refuse(scope, app_receive, send)

    _middleware, sent = asyncio.run(_discard(receive, app))

    assert reads == 1
    assert _status(sent) == 401
    assert _response_header(sent, b"connection") is None


def test_discard_takes_up_a_body_its_application_stopped_reading() -> None:
    chunks = [b"read", b"left", b"left", b"left"]

    async def receive() -> Message:
        assert chunks, "read past the end of the body"
        body = chunks.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(chunks)}

    async def app(scope: Scope, app_receive: Receive, send: Send) -> None:
        assert (await app_receive())["body"] == b"read"
        await _refuse(scope, app_receive, send)

    _middleware, sent = asyncio.run(_discard(receive, app))

    assert chunks == []
    _assert_refused_and_closed(sent)


def test_a_stream_that_reads_its_body_late_is_not_discarded() -> None:
    reads = 0

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"x", "more_body": False}

    async def app(_scope: Scope, app_receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"one ", "more_body": True})
        await app_receive()
        await send({"type": "http.response.body", "body": b"two", "more_body": False})

    _middleware, sent = asyncio.run(_discard(receive, app))

    assert reads == 1
    # It was unread when the response started, so the connection still closes.
    assert _response_header(sent, b"connection") == b"close"
    assert sent[1:] == [
        {"type": "http.response.body", "body": b"one ", "more_body": True},
        {"type": "http.response.body", "body": b"two", "more_body": False},
    ]


def test_discard_leaves_a_body_its_application_is_reading() -> None:
    reading = 0

    async def scenario() -> list[Message]:
        arrived = asyncio.Event()

        async def receive() -> Message:
            nonlocal reading
            reading += 1
            assert reading == 1, "two readers of one body"
            await arrived.wait()
            reading -= 1
            return {"type": "http.request", "body": b"", "more_body": False}

        async def app(scope: Scope, app_receive: Receive, send: Send) -> None:
            listener = asyncio.create_task(app_receive())
            await asyncio.sleep(0)
            await _refuse(scope, app_receive, send)
            arrived.set()
            await listener

        _middleware, sent = await _discard(receive, app)
        return sent

    _assert_refused_and_closed(asyncio.run(scenario()))


def test_a_read_that_starts_during_a_discard_waits_for_its_end() -> None:
    async def scenario() -> tuple[list[Message], list[Message]]:
        discard_started, arrived = asyncio.Event(), asyncio.Event()
        reading = 0
        heard: list[Message] = []
        messages: list[Message] = [
            {"type": "http.request", "body": b"", "more_body": False},
            {"type": "http.disconnect"},
        ]

        async def receive() -> Message:
            nonlocal reading
            reading += 1
            assert reading == 1, "two readers of one body"
            discard_started.set()
            await arrived.wait()
            reading -= 1
            return messages.pop(0)

        async def app(scope: Scope, app_receive: Receive, send: Send) -> None:
            async def listen() -> None:
                await discard_started.wait()
                heard.append(await app_receive())

            listener = asyncio.create_task(listen())
            answer = asyncio.create_task(_refuse(scope, app_receive, send))
            await discard_started.wait()
            for _ in range(10):
                await asyncio.sleep(0)
            assert heard == []
            arrived.set()
            await asyncio.gather(listener, answer)

        _middleware, sent = await _discard(
            receive,
            app,
            discard_idle_seconds=HANG_GUARD_SECONDS,
            max_discard_seconds=HANG_GUARD_SECONDS,
        )
        return sent, heard

    sent, heard = asyncio.run(scenario())
    _assert_refused_and_closed(sent)
    assert heard == [{"type": "http.disconnect"}]


def test_a_read_waiting_on_a_discard_goes_on_after_it_gives_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> tuple[list[Message], list[Message]]:
        advance = _fake_loop_clock(monkeypatch)
        discard_started = asyncio.Event()
        release_clock = asyncio.Event()
        heard: list[Message] = []
        messages: list[Message] = [{"type": "http.request", "body": b"late", "more_body": True}]

        async def receive() -> Message:
            if not discard_started.is_set():
                discard_started.set()
                await release_clock.wait()
                await advance(0.01)
                raise AssertionError("discard did not time out")
            return messages.pop(0)

        async def app(scope: Scope, app_receive: Receive, send: Send) -> None:
            answer = asyncio.create_task(_refuse(scope, app_receive, send))
            await discard_started.wait()
            reader = asyncio.create_task(app_receive())
            await asyncio.sleep(0)
            assert not reader.done()
            release_clock.set()
            heard.append(await reader)
            await answer

        _middleware, sent = await _discard(
            receive, app, discard_idle_seconds=0.01, max_discard_seconds=1000.0
        )
        return sent, heard

    sent, heard = asyncio.run(scenario())
    _assert_refused_and_closed(sent)
    assert heard == [{"type": "http.request", "body": b"late", "more_body": True}]


def test_concurrent_discards_are_bounded_and_give_their_slots_back() -> None:
    async def scenario() -> None:
        arrived = asyncio.Event()
        reads = 0

        async def receive() -> Message:
            nonlocal reads
            reads += 1
            await arrived.wait()
            return {"type": "http.request", "body": b"", "more_body": False}

        middleware = UnreadRequestBodyCloseMiddleware(
            _refuse,
            discard_idle_seconds=HANG_GUARD_SECONDS,
            max_discard_seconds=HANG_GUARD_SECONDS,
            max_concurrent_discards=2,
        )
        answers: list[list[Message]] = [[] for _ in range(4)]

        async def request(sent: list[Message]) -> None:
            async def send(message: Message) -> None:
                sent.append(message)

            await middleware(_scope([(b"content-length", b"1")]), receive, send)

        waiting = [asyncio.create_task(request(sent)) for sent in answers[:2]]
        for _ in range(100):
            if reads == 2:
                break
            await asyncio.sleep(0)
        assert reads == 2
        # Already answered, though neither is over.
        for sent in answers[:2]:
            assert _status(sent) == 401
            assert sent[1:] == [
                {"type": "http.response.body", "body": b"no", "more_body": True}
            ]
        # No slot: closed at once, over whatever is unread.
        await request(answers[2])
        assert reads == 2
        _assert_refused_and_closed(answers[2])

        arrived.set()
        await asyncio.gather(*waiting)
        await request(answers[3])
        assert reads == 3
        for sent in answers:
            _assert_refused_and_closed(sent)

    asyncio.run(asyncio.wait_for(scenario(), timeout=HANG_GUARD_SECONDS))


def test_discard_bounds_fit_cloud_run() -> None:
    """32 MiB is the most Cloud Run passes on, and 16 requests an instance's share."""
    middleware = UnreadRequestBodyCloseMiddleware(_refuse)

    assert middleware.max_discard_bytes > 32 * 1024 * 1024
    assert middleware.discard_idle_seconds <= 1
    assert middleware.max_discard_seconds <= 5
    assert middleware._discard_slots._value == 4  # type: ignore[attr-defined]
