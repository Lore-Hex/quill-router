"""A gateway's internal fault is our defect: it opens a Sentry issue and a log line
that name the gateway's code, whatever becomes of the key lookup it came with."""

from __future__ import annotations

import logging
from typing import Any

import pytest
import sentry_sdk
from fastapi.testclient import TestClient

REQUEST_ID = "rlog_" + "a" * 32
FAULT = {
    "request_id": REQUEST_ID,
    "where": "request",
    "kind": "runtime error: index out of range [5] with length 3",
    "frames": ["adapter.parseTool(adapter.go:412)", "main.serveOneRequest(main.go:1470)"],
}
LINE = (
    "gateway.fault where=request at=adapter.parseTool(adapter.go:412) "
    "kind=runtime error: index out of range [5] with length 3"
)


@pytest.fixture
def reported(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str], dict[str, Any]]]:
    events: list[tuple[str, list[str], dict[str, Any]]] = []

    def capture(message: str, *, level: str) -> None:
        assert level == "error"
        scope = sentry_sdk.get_current_scope()
        events.append((message, scope._fingerprint, dict(scope._contexts["gateway_fault"])))

    monkeypatch.setattr(sentry_sdk, "capture_message", capture)
    return events


def _validate(client: TestClient, **fields: Any) -> int:
    return client.post(
        "/v1/internal/gateway/validate",
        json={"route_type": "/v1/chat/completions", **fields},
    ).status_code


def _key(client: TestClient) -> str:
    created = client.post(
        "/v1/keys", headers={"x-trustedrouter-user": "alice@example.com"}, json={"name": "k"}
    )
    assert created.status_code == 201, created.text
    return created.json()["data"]["hash"]


@pytest.mark.parametrize("known", [True, False])
def test_a_fault_is_reported_with_its_place_in_the_code(
    client: TestClient, caplog: pytest.LogCaptureFixture, known: bool,
    reported: list[tuple[str, list[str], dict[str, Any]]],
) -> None:
    key = _key(client) if known else "no-such-key"
    with caplog.at_level(logging.ERROR, logger="trusted_router.services.gateway_faults"):
        assert _validate(client, api_key_hash=key, gateway_fault=FAULT) == (200 if known else 401)
    assert reported == [(
        LINE,
        ["gateway-fault", "request", "adapter.parseTool(adapter.go:412)"],
        {"stack": FAULT["frames"], "kind": FAULT["kind"]},
    )]
    [line] = [r.getMessage() for r in caplog.records if r.name.endswith("gateway_faults")]
    assert line == (
        f"{LINE} request_id={REQUEST_ID} route='/v1/chat/completions' "
        "stack=adapter.parseTool(adapter.go:412) < main.serveOneRequest(main.go:1470)"
    )


@pytest.mark.parametrize("fault", [
    None,
    "text",
    {},
    {**FAULT, "request_id": "rlog_x"},
    {**FAULT, "where": "a b"},
    {**FAULT, "kind": "two\nlines"},
    {**FAULT, "frames": ["a b"]},
    {**FAULT, "frames": ["x"] * 17},
    {**FAULT, "message": "what the caller wrote"},
])
def test_a_malformed_fault_neither_reports_nor_breaks_the_lookup(
    client: TestClient, reported: list[Any], fault: Any,
) -> None:
    assert _validate(client, api_key_hash=_key(client), gateway_fault=fault) == 200
    assert reported == []


def test_a_fault_without_a_known_place_is_reported(client: TestClient, reported: list[Any]) -> None:
    assert _validate(client, api_key_hash=_key(client), gateway_fault={**FAULT, "frames": []}) == 200
    assert [fingerprint for _, fingerprint, _ in reported] == [["gateway-fault", "request", "unknown"]]


def test_a_failed_alert_does_not_break_the_lookup(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: Any, **__: Any) -> None:
        raise RuntimeError("sentry")

    monkeypatch.setattr(sentry_sdk, "capture_message", fail)
    assert _validate(client, api_key_hash=_key(client), gateway_fault=FAULT) == 200
