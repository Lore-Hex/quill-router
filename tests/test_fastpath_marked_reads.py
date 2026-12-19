"""What a marked row's settle reads as before and after the lease's auditor writes
it (docs/design/fast-admission-terminals.md, section 4.6): at `/v1/settlements`
and at the gateway's recovery read."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from tests.test_async_settle_handler import _env_context
from tests.test_fastpath_marked_async_settle import COUNTS, ENDPOINT, Held
from tests.test_fastpath_marked_settle import DOOR, write_winner
from trusted_router.routes import settlements
from trusted_router.routes.internal import gateway
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.services import fastpath_marked

ASKED = ("/v1/disposition", {"Envelope": "sealed-marked", "Decided": True})
PENDING = {"Status": "pending"}
REAPED = {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 7, "CostKnown": True, "SnapshotSeq": 3,
          "Snapshot": {"counts": COUNTS, "endpoint": ENDPOINT, "charge": 7}}


class Door:
    """The front door: it takes every settle, and tells `decided` of the hold."""

    def __init__(self) -> None:
        self.decided: dict[str, Any] | None = PENDING
        self.seen: list[tuple[str, dict[str, Any]]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, sent = request.url.path, json.loads(request.content)
        self.seen.append((path, sent))
        if path == "/v1/settle":
            return httpx.Response(200, json={"Status": "won", "Kind": "settle", "Charge": sent["Charge"]})
        if self.decided is None:
            return httpx.Response(400)
        return httpx.Response(200, json=self.decided)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    with _env_context(monkeypatch) as built:
        yield built


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch) -> Door:
    door = Door()
    monkeypatch.setattr(gateway, "_gateway_boot_auth_accepted", lambda *_args: True)
    monkeypatch.setattr(gateway, "_fastpath_client", fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(door.handle)))
    return door


def _status(held: Held, kind: str = "settle", *, workspace: str = "ws-v1", key: str | None = None) -> dict[str, Any]:
    principal = SimpleNamespace(
        workspace=SimpleNamespace(id=workspace), api_key=SimpleNamespace(hash=key or held.row().key_hash))
    told = settlements.status(f"auth-v1.{kind}", principal, held.settings)  # type: ignore[arg-type]
    return told["data"]["trusted_router_settlement"]


def _recovered(held: Held) -> str:
    request: Any = SimpleNamespace()
    data = gateway._gateway_authorization_disposition_sync(request, "auth-v1", held.settings, b"")["data"]
    assert data["authorization_id"] == "auth-v1"
    return data["disposition"]


@pytest.fixture(autouse=True)
def _internal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "require_internal_gateway", lambda *_args: None)


def _view(held: Held, status: str, cost: int | None, ended: str | None = None) -> dict[str, Any]:
    return {
        "v": 1, "settlement_id": "auth-v1.settle", "settlement_status": status, "cost_microdollars": cost,
        "status_url": "/v1/settlements/auth-v1.settle", "poll_after_ms": 1000 if status == "pending" else None,
        "created_at": held.row().created_at, "updated_at": ended, "terminal_at": ended,
    }


@pytest.mark.parametrize(("decided", "status", "cost", "recovered"), [
    ({"Status": "settled", "Outcome": "settled", "Cost": 2, "CostKnown": True}, "settled", 2, "already_finalized"),
    ({"Status": "settled", "Outcome": "settled", "Cost": 0, "CostKnown": True}, "settled", 0, "already_finalized"),
    ({"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True}, "refunded", 0, "already_finalized"),
    ({"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True}, "refunded", 0, "already_finalized"),
    (REAPED, "settled", 7, "reaped_snapshot"),
    ({"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0},
     "refunded", 0, "already_finalized"),
    # Nothing that is not the hold's end, with its cost, is told as one.
    (PENDING, "pending", None, "intent_durable"),
    ({"Status": "failed"}, "pending", None, "intent_durable"),
    ({"Status": "settled", "Outcome": "pending"}, "pending", None, "intent_durable"),
    ({"Status": "settled", "Outcome": "settled"}, "pending", None, "intent_durable"),
    ({"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 7, "CostKnown": True}, "pending", None, "intent_durable"),
    (None, "pending", None, "intent_durable"),
], ids=["settled", "settled_at_nothing", "refunded", "released", "reaped", "reaped_at_nothing", "undecided", "failed",
        "closed_with_no_outcome", "no_cost", "reap_without_its_snapshot", "not_served"])
def test_an_open_row_reads_as_its_lease_has_it(
    env: Any, door: Door, decided: dict[str, Any] | None, status: str, cost: int | None, recovered: str,
) -> None:
    """Before the auditor's first commit, and nothing is written by a read."""
    held = Held(env)
    door.decided = decided
    assert _status(held) == _view(held, status, cost)
    assert _recovered(held) == recovered
    assert door.seen == [ASKED, ASKED] and not held.written()


def test_a_read_leaves_the_row_it_was_given_as_it_was(env: Any, door: Door) -> None:
    """The lease's answer is told on a copy: a store may hand out the row it keeps."""
    held = Held(env)
    door.decided = {"Status": "settled", "Outcome": "settled", "Cost": 2, "CostKnown": True}
    row = held.row()
    told = fastpath_marked.as_decided(gateway._fastpath_front_door(held.settings), row)
    assert told.settled and row == held.row() and not row.settled


def test_a_settle_that_won_reads_as_finished_until_and_after_it_is_written(env: Any, door: Door) -> None:
    held = Held(env)
    held.ask("async_v1")
    ((_path, sent),) = door.seen
    door.decided = {"Status": "settled", "Outcome": "settled", "Cost": sent["Charge"], "CostKnown": True}
    assert _status(held) == _view(held, "settled", sent["Charge"])
    write_winner(held.database, "auth-v1", sent)
    asked, ended = len(door.seen), dt.datetime(2026, 10, 4, 12, 0, tzinfo=dt.UTC).isoformat()
    held.store.get_generation = lambda found: SimpleNamespace(created_at=ended) if (
        found == held.row().finalized_generation_id) else None
    assert _status(held) == _view(held, "settled", sent["Charge"], ended)
    assert _recovered(held) == "already_finalized"
    # The row answers, and the lease is asked no more.
    assert len(door.seen) == asked


def test_a_refunded_row_reads_as_refunded(env: Any, door: Door) -> None:
    held = Held(env, kind="refund")
    held.database.gateway_authorizations["auth-v1"].update(settled=True, finalization_outcome="refunded")
    assert _status(held) == _view(held, "refunded", 0)
    assert _recovered(held) == "already_finalized" and not door.seen


def test_only_the_holds_own_key_reads_it_and_only_its_settle(env: Any, door: Door) -> None:
    held = Held(env)
    for asked in ({"workspace": "ws-other"}, {"key": "other"}, {"kind": "refund"}):
        with pytest.raises(HTTPException) as caught:
            _status(held, **asked)  # type: ignore[arg-type]
        assert caught.value.status_code == 404
    assert not door.seen


def test_an_unmarked_row_is_not_asked_of_its_lease(env: Any, door: Door) -> None:
    held = Held(env, fastpath_mark=None)
    with pytest.raises(HTTPException) as caught:
        _status(held)
    assert caught.value.status_code == 404
    assert _recovered(held) == "intent_durable" and not door.seen
