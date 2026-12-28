"""An internal authorize refused with a 400 logs where Python refused it.

The edge's decide shadow pages when Python refuses an authorize the edge would
have answered, and Python's answer is all it sees. The log line names the
check, so the page can be traced to it; it never carries a value from the
request.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from trusted_router.authorize_refusal_log import AuthorizeRefusalLog, schema_site
from trusted_router.config import Settings
from trusted_router.main import create_app

SRC = Path(__file__).resolve().parents[1] / "src"
MARKER = "do-not-log-this-value"


def _client(**settings: Any) -> tuple[TestClient, str]:
    client = TestClient(create_app(Settings(environment="test", **settings), init_observability=False))
    created = client.post(
        "/v1/keys",
        headers={"x-trustedrouter-user": "alice@example.com"},
        json={"name": "refusal log"},
    )
    assert created.status_code == 201, created.text
    return client, created.json()["data"]["hash"]


def _refusals(caplog: pytest.LogCaptureFixture) -> list[str]:
    lines = [r for r in caplog.records if r.getMessage().startswith("gateway.authorize_refused")]
    for r in lines:
        assert (r.name, r.levelno) == ("trusted_router.authorize_refusal_log", logging.INFO)
    return [r.getMessage() for r in lines]


def _authorize(client: TestClient, path: str, body: dict[str, Any]) -> Any:
    return client.post(path, json=body)


@pytest.mark.parametrize("path", ["/internal/gateway/authorize", "/v1/internal/gateway/authorize"])
def test_a_schema_refusal_names_the_field_and_not_its_value(
    caplog: pytest.LogCaptureFixture, path: str
) -> None:
    client, key_hash = _client()
    caplog.set_level(logging.INFO, logger="trusted_router")
    refused = _authorize(client, path, {"api_key_hash": key_hash, "model": "openai/gpt-4o-mini",
                                        "user": MARKER * 20})
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["type"] == "bad_request"
    assert _refusals(caplog) == ["gateway.authorize_refused status=400 type=bad_request at=schema:user:string_too_long"]
    assert not any(MARKER in r.getMessage() for r in caplog.records)


def test_a_schema_refusal_names_only_a_declared_field(caplog: pytest.LogCaptureFixture) -> None:
    client, key_hash = _client()
    caplog.set_level(logging.INFO, logger="trusted_router")
    refused = _authorize(client, "/internal/gateway/authorize", {"api_key_hash": key_hash, "model": "openai/gpt-4o-mini",
                                                                 "models": ["openai/gpt-4o-mini", {MARKER: 1}]})
    assert refused.status_code == 400, refused.text
    assert _refusals(caplog) == ["gateway.authorize_refused status=400 type=bad_request at=schema:models:string_type"]
    caplog.clear()
    malformed = client.post("/internal/gateway/authorize", content=b"{" + MARKER.encode(),
                            headers={"content-type": "application/json"})
    assert malformed.status_code == 400, malformed.text
    assert _refusals(caplog) == ["gateway.authorize_refused status=400 type=bad_request at=schema:body:json_invalid"]
    assert not any(MARKER in r.getMessage() for r in caplog.records)


def test_a_refusal_the_handler_raises_names_the_line_that_raised_it(caplog: pytest.LogCaptureFixture) -> None:
    client, key_hash = _client()
    caplog.set_level(logging.INFO, logger="trusted_router")
    refused = _authorize(client, "/internal/gateway/authorize", {
        "api_key_hash": key_hash, "model": "openai/gpt-4o-mini", "route_type": "embeddings",
        "rampart_applied": True, "user": MARKER,
    })
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["message"] == "Rampart requires a direct inference route"
    [line] = _refusals(caplog)
    match = re.fullmatch(r"gateway\.authorize_refused status=400 type=bad_request at=(\S+):(\d+)", line)
    assert match is not None, line
    assert match.group(1) == "trusted_router/routes/internal/gateway.py", line
    source = (SRC / match.group(1)).read_text(encoding="utf-8").splitlines()
    assert "Rampart requires a direct inference route" in source[int(match.group(2)) - 1]
    assert not any(MARKER in r.getMessage() for r in caplog.records)


def _count_sites(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Count the handlers' calls that work out a site, which only a noted
    authorize 400 makes."""
    import trusted_router.main as main_module

    calls: list[str] = []
    for name in ("raise_site", "schema_site"):
        real = getattr(main_module, name)

        def counted(*args: Any, _real: Any = real, _name: str = name) -> str:
            calls.append(_name)
            return str(_real(*args))

        monkeypatch.setattr(main_module, name, counted)
    return calls


def test_an_answered_authorize_and_other_routes_log_no_refusal(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, key_hash = _client()
    sites = _count_sites(monkeypatch)
    caplog.set_level(logging.INFO, logger="trusted_router")
    answered = _authorize(client, "/internal/gateway/authorize", {
        "api_key_hash": key_hash, "model": "openai/gpt-4o-mini", "route_type": "chat.completions",
        "estimated_input_tokens": 10, "max_output_tokens": 10, "idempotency_key": "answered",
    })
    assert answered.status_code == 200, answered.text
    other = client.post("/v1/keys", headers={"x-trustedrouter-user": "alice@example.com",
                                             "content-type": "application/json"}, content=b"{")
    assert other.status_code == 400, other.text
    assert _refusals(caplog) == []
    assert sites == []


def test_a_schema_location_outside_the_declared_fields_is_named_body() -> None:
    assert schema_site({"loc": ("body", "not_a_field", MARKER), "type": "missing"}) == "schema:body:missing"
    assert schema_site({"loc": ("body", "models", 0), "type": MARKER + " x"}) == "schema:models:unknown"


def test_a_400_without_an_error_envelope_is_named_by_where_it_was_raised(caplog: pytest.LogCaptureFixture) -> None:
    client, _ = _client()
    caplog.set_level(logging.INFO, logger="trusted_router")
    refused = client.post("/internal/gateway/authorize", content=b'{"model": "\xff"}',
                          headers={"content-type": "application/json"})
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["type"] == "http_error"
    [line] = _refusals(caplog)
    assert re.fullmatch(r"gateway\.authorize_refused status=400 type=http_error at=fastapi\.[\w.]+:\d+", line), line


def test_an_answer_the_body_limit_replaced_is_not_logged_as_a_400(caplog: pytest.LogCaptureFixture) -> None:
    client, key_hash = _client(max_request_body_bytes=64)
    caplog.set_level(logging.INFO, logger="trusted_router")

    def chunks() -> Any:
        yield b'{"api_key_hash": "'
        yield b"x" * 200

    replaced = client.post("/internal/gateway/authorize", content=chunks(),
                           headers={"content-type": "application/json"})
    assert replaced.status_code == 413, replaced.text
    assert _refusals(caplog) == []


def test_another_status_answering_an_authorize_logs_no_refusal(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = _client()
    sites = _count_sites(monkeypatch)
    caplog.set_level(logging.INFO, logger="trusted_router")
    unknown = _authorize(client, "/internal/gateway/authorize", {
        "api_key_hash": "key_not_one_we_issued", "model": "openai/gpt-4o-mini", "route_type": "chat.completions",
        "estimated_input_tokens": 10, "max_output_tokens": 10, "idempotency_key": "unknown-key",
    })
    assert unknown.status_code == 401, unknown.text
    assert unknown.json()["error"]["type"] == "invalid_api_key"
    assert _refusals(caplog) == []
    assert sites == []


def _raw(app: Any, method: str, path: str, headers: list[tuple[bytes, bytes]], body: bytes = b"",
         send: Any = None, messages: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Drive the app with a request a client library would not frame so."""
    sent: list[dict[str, Any]] = []
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
             "root_path": "", "headers": [(b"host", b"testserver"), *headers],
             "client": ("127.0.0.1", 1234), "server": ("testserver", 80), "state": {}}
    if messages is None:
        messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def record(message: dict[str, Any]) -> None:
        if send is not None:
            await send(message)
        sent.append(message)

    asyncio.run(app(scope, receive, record))
    return sent


def test_the_refusal_log_is_the_outermost_middleware() -> None:
    app = create_app(Settings(environment="test"), init_observability=False)
    assert app.user_middleware[0].cls is AuthorizeRefusalLog


def test_a_400_no_handler_noted_is_logged_as_unknown_and_only_for_a_post(caplog: pytest.LogCaptureFixture) -> None:
    app = create_app(Settings(environment="test"), init_observability=False)
    caplog.set_level(logging.INFO, logger="trusted_router")
    framing = [(b"content-type", b"application/json"), (b"content-length", b"2"), (b"content-length", b"2")]
    posted = _raw(app, "POST", "/internal/gateway/authorize", framing, b"{}")
    assert posted[0]["status"] == 400
    assert _refusals(caplog) == ["gateway.authorize_refused status=400 type=unknown at=unknown"]
    caplog.clear()
    got = _raw(app, "GET", "/internal/gateway/authorize", framing, b"{}")
    assert got[0]["status"] == 400
    assert _refusals(caplog) == []


def test_a_start_that_was_not_sent_logs_no_refusal(caplog: pytest.LogCaptureFixture) -> None:
    app = create_app(Settings(environment="test"), init_observability=False)
    caplog.set_level(logging.INFO, logger="trusted_router")

    async def gone(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            raise OSError("the caller is gone")

    framing = [(b"content-type", b"application/json"), (b"content-length", b"2"), (b"content-length", b"2")]
    with pytest.raises(OSError, match="the caller is gone"):
        _raw(app, "POST", "/internal/gateway/authorize", framing, b"{}", send=gone)
    assert _refusals(caplog) == []


class _BrokenHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        raise OSError("the log cannot be written")


def test_a_line_that_cannot_be_written_leaves_the_answer_as_it_was() -> None:
    client, key_hash = _client()
    body = {"api_key_hash": key_hash, "model": "openai/gpt-4o-mini", "user": MARKER * 20}
    before = _authorize(client, "/internal/gateway/authorize", body)
    log = logging.getLogger("trusted_router.authorize_refusal_log")
    broken = _BrokenHandler()
    log.addHandler(broken)
    level = log.level
    log.setLevel(logging.INFO)
    try:
        after = _authorize(client, "/internal/gateway/authorize", body)
    finally:
        log.removeHandler(broken)
        log.setLevel(level)
    assert (after.status_code, after.content) == (before.status_code, before.content) == (400, before.content)
    same = {"content-type", "content-length", "connection"}
    assert {k: v for k, v in after.headers.items() if k in same} == {k: v for k, v in before.headers.items() if k in same}


def test_a_400_after_the_caller_left_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    app = create_app(Settings(environment="test"), init_observability=False)
    caplog.set_level(logging.INFO, logger="trusted_router")
    framing = [(b"content-type", b"application/json"), (b"content-length", b"64")]
    # The server's send returns without a word once the caller has gone.
    sent = _raw(app, "POST", "/internal/gateway/authorize", framing, messages=[
        {"type": "http.request", "body": b'{"model": "', "more_body": True},
        {"type": "http.disconnect"},
    ])
    assert sent[0]["status"] == 400
    assert _refusals(caplog) == []


@pytest.mark.parametrize("surface", ["control", "public", "actions", "observer"])
def test_a_surface_without_the_route_has_no_refusal_log(caplog: pytest.LogCaptureFixture, surface: str) -> None:
    app = create_app(Settings(environment="test", service_surface=surface), init_observability=False)
    assert all(m.cls is not AuthorizeRefusalLog for m in app.user_middleware)
    caplog.set_level(logging.INFO, logger="trusted_router")
    framing = [(b"content-type", b"application/json"), (b"content-length", b"2"), (b"content-length", b"2")]
    sent = _raw(app, "POST", "/internal/gateway/authorize", framing, b"{}")
    assert sent[0]["status"] == 400
    assert _refusals(caplog) == []


def test_a_refusal_on_the_internal_surface_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    # The internal surface is the one that serves the gateway in production.
    client = TestClient(create_app(Settings(environment="test", service_surface="internal"),
                                   init_observability=False))
    caplog.set_level(logging.INFO, logger="trusted_router")
    malformed = client.post("/internal/gateway/authorize", content=b"{" + MARKER.encode(),
                            headers={"content-type": "application/json"})
    assert malformed.status_code == 400, malformed.text
    assert _refusals(caplog) == ["gateway.authorize_refused status=400 type=bad_request at=schema:body:json_invalid"]
    assert not any(MARKER in r.getMessage() for r in caplog.records)


def test_a_refusal_raised_below_the_handler_keeps_its_type_and_names_where_it_was_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, key_hash = _client()
    caplog.set_level(logging.INFO, logger="trusted_router")
    refused = _authorize(client, "/internal/gateway/authorize", {
        "api_key_hash": key_hash, "model": "openai/" + MARKER, "route_type": "chat.completions",
        "estimated_input_tokens": 10, "max_output_tokens": 10, "idempotency_key": "unsupported",
    })
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["type"] == "model_not_supported"
    [line] = _refusals(caplog)
    match = re.fullmatch(r"gateway\.authorize_refused status=400 type=model_not_supported at=(\S+):(\d+)", line)
    assert match is not None, line
    assert match.group(1) == "trusted_router/routing.py", line
    source = (SRC / match.group(1)).read_text(encoding="utf-8").splitlines()
    assert source[int(match.group(2)) - 1].strip().startswith("raise _unsupported_model_error(")
    assert not any(MARKER in r.getMessage() for r in caplog.records)
