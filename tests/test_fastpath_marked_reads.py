"""What a marked row's settle reads as before and after the lease's auditor writes
it (docs/design/fast-admission-terminals.md, section 4.6): at `/v1/settlements`
and at the gateway's recovery read."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import logging
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from google.api_core.exceptions import DeadlineExceeded

from tests.fakes.spanner import FakeSpannerDatabase
from tests.test_async_settle_handler import _env_context
from tests.test_fastpath_marked_async_settle import COUNTS, ENDPOINT, Held
from tests.test_fastpath_marked_settle import DOOR, LEASE_ID, Lease, write_refund, write_winner
from trusted_router import gateway_timing, storage_gcp_io
from trusted_router.auth import require_inference_key, settings_from_request
from trusted_router.routes import activity, settlements
from trusted_router.routes.internal import gateway
from trusted_router.services import (
    async_settle_handler,
    auto_refill,
    fastpath_marked,
    fastpath_marks,
    refill_followups,
)
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.services.leased_wire import _instant
from trusted_router.stage_d import NOT_STREAMING_SNAPSHOT_REASON
from trusted_router.storage_models import CreditAccount
from trusted_router.types import UsageType

PENDING = {"Status": "pending"}
REAPED = {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 7, "CostKnown": True, "SnapshotSeq": 3,
          "Snapshot": {"counts": COUNTS, "endpoint": ENDPOINT, "charge": 7}}


class Door(Lease):
    """The front door: its lease takes a settle, and it tells `decided` of the hold.
    One from `before` that question refuses it, 400."""

    def __init__(self) -> None:
        super().__init__()
        self.decided: dict[str, Any] = PENDING
        self.before = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/disposition" or self.down:
            return super().handle(request)
        sent = json.loads(request.content)
        self.seen.append((request.url.path, sent))
        return httpx.Response(400) if self.before else httpx.Response(200, json=self.decided)


def _asked(held: Held) -> tuple[str, dict[str, Any]]:
    row = held.row()
    admitted = fastpath_marks.admission(
        authorization_id="auth-v1", reservation_id=str(row.credit_reservation_id), workspace_id="ws-v1", key_hash=held.key,
        idempotency_key="held", fingerprint="f" * 64, estimate=row.estimated_microdollars)
    return "/v1/disposition", {
        "Envelope": "sealed-marked", "Decided": True,
        "Row": {"Admission": admitted, "Lease": LEASE_ID, "EndOfLife": "2099-01-01T00:00:00Z"}}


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


def _count_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the fake's snapshots count, as the database's wrapper does."""
    snapshot = type(FakeSpannerDatabase().snapshot())
    statement = snapshot.execute_sql

    def counted(*args: Any, **kwargs: Any) -> Any:
        counter = storage_gcp_io._SPANNER_RPC_COUNTER.get()
        if counter is not None:
            counter.increment()
        return statement(*args, **kwargs)

    monkeypatch.setattr(snapshot, "execute_sql", counted)


def _principal(workspace: str, key: str) -> Any:
    return SimpleNamespace(workspace=SimpleNamespace(id=workspace), api_key=SimpleNamespace(hash=key))


def _status(held: Held, kind: str = "settle", *, workspace: str = "ws-v1", key: str | None = None) -> dict[str, Any]:
    told = settlements.status(f"auth-v1.{kind}", _principal(workspace, key or held.key), held.settings)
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
], ids=["settled", "settled_at_nothing", "refunded", "released", "reaped", "reaped_at_nothing", "undecided", "failed",
        "closed_with_no_outcome", "no_cost", "reap_without_its_snapshot"])
def test_an_open_row_reads_as_its_lease_has_it(
    env: Any, door: Door, decided: dict[str, Any], status: str, cost: int | None, recovered: str,
) -> None:
    """Before the auditor's first commit, and nothing is written by a read."""
    held = Held(env)
    door.decided = decided
    assert _status(held) == _view(held, status, cost)
    assert _recovered(held) == recovered
    assert door.seen == [_asked(held)] * 2 and not held.written()


def test_a_front_door_from_before_the_question_leaves_the_hold_pending(env: Any, door: Door) -> None:
    """However often it is asked, nothing counts against it: settles and refunds
    go through the same breaker."""
    held = Held(env)
    door.before = True
    for _ in range(fd.BREAKER_THRESHOLD + 1):
        assert _status(held) == _view(held, "pending", None)
    assert door.seen == [_asked(held)] * (fd.BREAKER_THRESHOLD + 1)
    assert held.ask("async_v1")[0] == 200 and len(door.settles()) == 1


@pytest.mark.parametrize(("status", "more", "asked"), [
    (404, {}, fd.BREAKER_THRESHOLD + 1), (400, {}, fd.BREAKER_THRESHOLD),
    (400, {"decided": True}, fd.BREAKER_THRESHOLD + 1), (400, {"row": {}}, fd.BREAKER_THRESHOLD + 1)], ids=str)
def test_the_plain_question_is_asked_once_and_its_400_is_a_failure(status: int, more: dict[str, Any], asked: int) -> None:
    """One that a front door from before either can have no answer to is none."""
    seen: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status)

    client = fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(refuse))
    for _ in range(fd.BREAKER_THRESHOLD + 1):
        with pytest.raises(fd.FrontDoorUnavailable):
            client.disposition(envelope="sealed", **more)
    assert len(seen) == asked


@pytest.mark.parametrize("decided", [
    {"Status": "settled", "Outcome": outcome, "Cost": 3, "CostKnown": known}
    for outcome in ("refunded", "released") for known in (True, False)
])
def test_an_uncharged_end_that_tells_a_cost_is_no_answer(env: Any, door: Door, decided: dict[str, Any]) -> None:
    held = Held(env)
    door.decided = decided
    assert _status(held) == _view(held, "pending", None) and _recovered(held) == "intent_durable"


@pytest.mark.parametrize(("column", "status"), [("workspace_id", 404), ("key_hash", 404), ("reservation_id", 503)])
def test_a_row_that_cannot_be_read_is_told_of_to_its_owner_alone(
    env: Any, door: Door, column: str, status: int,
) -> None:
    """Whose it is its columns say, which every other read of it goes by."""
    held = Held(env)
    held.database.gateway_authorizations["auth-v1"][column] = "another"
    owner, key = ("another" if column == each else own for each, own in (("workspace_id", "ws-v1"), ("key_hash", held.key)))
    for workspace, by, expected in (
        ("ws-v1", held.key, status), (owner, key, 503), ("ws-other", key, 404), (owner, "other", 404), (owner, None, 404),
    ):
        principal = _principal(workspace, by or "")
        if by is None:
            principal.api_key = None
        with pytest.raises(HTTPException) as caught:
            settlements.status("auth-v1.settle", principal, held.settings)
        assert caught.value.status_code == expected
    with pytest.raises(HTTPException) as caught:
        _recovered(held)
    assert caught.value.status_code == 503 and not door.seen


@pytest.mark.parametrize("mark", [None, "settle"])
@pytest.mark.parametrize("payload", [None, "", "{}", "null", "[]", "{", '{"id":"auth-v1"}'])
def test_a_row_whose_payload_cannot_be_read_is_told_of_to_its_owner_alone(
    env: Any, door: Door, payload: str | None, mark: str | None,
) -> None:
    held = Held(env)
    held.database.gateway_authorizations["auth-v1"].update(payload=payload, lease_mark=mark)
    for workspace, by, expected in (("ws-v1", held.key, 503), ("ws-other", held.key, 404), ("ws-v1", "other", 404)):
        with pytest.raises(HTTPException) as caught:
            settlements.status("auth-v1.settle", _principal(workspace, by), held.settings)
        assert caught.value.status_code == expected
    assert not door.seen


def test_a_settlement_is_told_by_one_read_of_its_row(env: Any, door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whose it is and how it ended are of the same moment, and the answer tells how
    many statements it took."""
    held = Held(env, fastpath_mark=None)
    held.settings.fastpath_marked_settles = False
    assert held.ask("async_v1")[0] == 202
    reads = held.reads(monkeypatch)
    assert _status(held)["settlement_status"] == "pending" and reads == ["auth-v1"]
    write_refund(held.database, "auth-v1")
    reads.clear()
    assert _status(held)["settlement_status"] == "refunded" and reads == ["auth-v1"]


TRACE = "rlog_" + "0a" * 16


def test_a_row_that_cannot_be_read_is_a_retry_at_each_route_that_reads_one(env: Any, door: Door) -> None:
    """A defect of the code stays what it is, 500."""
    held = Held(env, gateway_request_id=TRACE)
    request: Any = SimpleNamespace()

    def beat() -> Any:
        raw: Any = SimpleNamespace(body=lambda: asyncio.sleep(0, b""))
        body: Any = SimpleNamespace(authorization_id="auth-v1", seq=1)
        return asyncio.run(gateway.heartbeat_gateway(raw, body, held.settings))

    def evidence() -> Any:
        return asyncio.run(gateway.gateway_authorization_by_gateway_request_id(request, TRACE, held.settings))

    router = APIRouter()
    activity.register_activity_routes(router)
    [billing] = [route.endpoint for route in router.routes if getattr(route, "name", "") == "request_billing"]

    def bill(workspace: str = "ws-v1", key: str | None = held.key, scopes: Any = ("x",)) -> Any:
        by: Any = SimpleNamespace(workspace=SimpleNamespace(id=workspace), scopes=scopes,
                                  api_key=SimpleNamespace(hash=key) if key is not None else None)
        return billing(TRACE, by)

    assert evidence().status_code == bill().status_code == 200
    # A key with no scopes, and a person who signed in, reads what each of the
    # workspace's keys was billed, but is told of no row that cannot be read unless
    # it is the key's own.
    assert bill(key="another", scopes=()).status_code == bill(key=None, scopes=()).status_code == 200
    held.database.gateway_authorizations["auth-v1"]["lease_mark"] = None
    for ask, told in ((beat, 503), (evidence, 503), (bill, 503), (lambda: bill("ws-other"), 404),
                      (lambda: bill(key="another"), 404), (lambda: bill(key="another", scopes=()), 404),
                      (lambda: bill(key=None, scopes=()), 404),
                      (lambda: bill(scopes=()), 503)):
        with pytest.raises(HTTPException) as caught:
            ask()
        assert caught.value.status_code == told
        if ask is bill:
            assert caught.value.headers == {"Retry-After": "1", "Cache-Control": "private, no-store"}
    held.store.get_gateway_authorization = held.store.get_gateway_authorization_by_gateway_request_id = None
    for ask in (beat, evidence, bill):
        with pytest.raises(TypeError):
            ask()


def test_another_customers_settlement_is_told_of_as_one_that_is_not_there(
    env: Any, door: Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer tells how many statements it took, so they are as many: one of the
    intent and, for a settle, one of the row."""
    held = Held(env)
    _count_statements(monkeypatch)
    monkeypatch.setattr(gateway_timing, "perf_counter", lambda: 0.0)
    router, asks = APIRouter(), {"by": _principal("ws-other", held.key)}
    settlements.register_settlement_routes(router)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_inference_key] = lambda: asks["by"]
    app.dependency_overrides[settings_from_request] = lambda: held.settings
    client = TestClient(app)

    def told(settlement: str) -> tuple[int, bytes]:
        answer = client.get(f"/settlements/{settlement}")
        return answer.status_code, answer.content

    def statements(answer: tuple[int, bytes]) -> int:
        return json.loads(answer[1])["detail"]["data"]["timing"]["spanner_rpcs"]

    nobodys, refund = told("auth-none.settle"), told("auth-none.refund")
    assert nobodys[0] == 404 and statements(nobodys) == 2 and refund == nobodys
    assert told("auth-v1.settle") == nobodys and told("auth-v1.refund") == refund
    held.settings.fastpath_marked_settles = False
    assert held.ask("async_v1")[0] == 202
    assert told("auth-v1.settle") == nobodys
    (intent,) = held.database.settle_outbox.values()
    held.database.settle_outbox[("auth-v1", "refund")] = {**intent, "intent_kind": "refund"}
    assert told("auth-v1.refund") == refund
    held.database.gateway_authorizations["auth-v1"]["payload"] = "{}"
    assert told("auth-v1.settle") == told("auth-v1.refund") == nobodys
    asks["by"] = _principal("ws-v1", held.key)
    assert told("auth-v1.settle")[0] == told("auth-v1.refund")[0] == 503
    kept = held.database.settle_outbox.pop(("auth-v1", "refund"))
    assert told("auth-v1.refund") == refund  # There is none, whatever the row would say.
    held.database.settle_outbox[("auth-v1", "refund")] = kept
    # An intent with no row is told of as none, to its own workspace too, and so is
    # each to another key of it.
    for rows in (held.database.gateway_authorizations, {}):
        asks["by"] = _principal("ws-v1", "another")
        held.database.gateway_authorizations = rows
        assert told("auth-v1.settle") == told("auth-v1.refund") == nobodys
    asks["by"] = _principal("ws-v1", held.key)
    assert told("auth-v1.settle") == told("auth-v1.refund") == nobodys


def test_an_envelope_that_is_not_its_rows_is_told_of_and_leaves_it_pending(
    env: Any, door: Door, caplog: pytest.LogCaptureFixture,
) -> None:
    held = Held(env)
    door.decided = {"Status": "invalid"}
    assert _status(held) == _view(held, "pending", None) and _recovered(held) == "intent_durable"
    told = [each.getMessage() for each in caplog.records if each.levelno == logging.ERROR]
    assert told == ["fastpath marked row's envelope is not its own authorization_id=auth-v1"] * 2


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("ended", ["open", "settled", "refunded"])
def test_todays_checks_are_not_made_for_a_marked_row(env: Any, door: Door, ended: str, on: bool) -> None:
    """What follows its settle its auditor asks for (section 4.5), also where the
    settings are off again."""
    held = Held(env)
    if ended == "settled":
        held.older()
        write_winner(held.database, "auth-v1", door.settles()[0])
    elif ended == "refunded":
        write_refund(held.database, "auth-v1")
    held.settings.fastpath_marked_settles = on
    door.seen, door.decided = [], {"Status": "settled", "Outcome": "settled", "Cost": 7, "CostKnown": True}
    assert held.row().settled is (ended != "open")
    assert refill_followups.booked_outcome(held.row(), held.settings) == (refill_followups.DROP, "")
    assert not door.seen


def test_a_late_copy_of_a_settle_refills_nothing_after_a_rollback(
    env: Any, door: Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drain has made its check, under another key, and the balance may still be low."""
    held = Held(env)
    held.older()
    write_winner(held.database, "auth-v1", door.settles()[0])
    held.settings.fastpath_marked_settles = False
    follow_ups = refill_followups.RefillFollowUps(clock=lambda: 1_000.0)
    follow_ups.enable()
    monkeypatch.setattr(refill_followups, "FOLLOW_UPS", follow_ups)
    checks: list[Any] = []
    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", lambda *args, **_kwargs: checks.append(args))
    monkeypatch.setattr(held.store, "get_credit_account", lambda workspace: CreditAccount(
        workspace_id=workspace, auto_refill_enabled=True, auto_refill_threshold_microdollars=9_000_000,
        auto_refill_amount_microdollars=10_000_000))
    door.decided = {"Status": "settled", "Outcome": "settled", "Cost": 7, "CostKnown": True}
    assert held.ask("sync")[0] == 200 and follow_ups.pending() == 1
    follow_ups._work["ws-v1"].unbooked["auth-v1"].next_poll = 0
    passed = follow_ups.run_pass(held.settings)
    assert (passed.dropped, passed.checks, follow_ups.pending()) == (1, 0, 0) and not checks


@pytest.mark.parametrize("named", [False, True])
def test_a_refills_read_names_an_unmarked_row_once_settles_can_be_marked(env: Any, door: Door, named: bool) -> None:
    """Its envelope may be one that a marked row's was sealed for."""
    held = Held(env, fastpath_mark=None)
    gateway._fastpath_client.names_every_row = named
    row = held.row()
    row.record_finalization(
        success=True, actual_microdollars=7, selected_usage_type=UsageType.CREDITS, generation=None, outcome="settled")
    door.decided = {"Status": "settled", "Outcome": "settled", "Cost": 7, "CostKnown": True}
    assert refill_followups.booking_evidence(row, held.settings) == refill_followups.BOOKED
    admitted = {"Row": {"Admission": _asked(held)[1]["Row"]["Admission"], "Unmarked": True}}
    assert door.seen == [("/v1/disposition", {"Envelope": "sealed-marked", **(admitted if named else {})})]


def test_a_front_door_that_does_not_answer_leaves_the_hold_pending(env: Any, door: Door) -> None:
    held = Held(env)
    door.down = True
    assert _status(held) == _view(held, "pending", None) and _recovered(held) == "intent_durable"


def test_a_read_leaves_the_row_it_was_given_as_it_was(env: Any, door: Door) -> None:
    """The lease's answer is told on a copy: a store may hand out the row it keeps."""
    held = Held(env)
    door.decided = {"Status": "settled", "Outcome": "settled", "Cost": 2, "CostKnown": True}
    row = held.row()
    told = fastpath_marked.as_decided(gateway._fastpath_front_door(held.settings), row)
    assert told.settled and row == held.row() and not row.settled


@pytest.mark.parametrize("took", [45.0, 1e12], ids=["45 s", "past what a timestamp holds"])
def test_a_settle_that_won_reads_as_finished_until_and_after_it_is_written(env: Any, door: Door, took: float) -> None:
    """When it ended is the time that its record says. The generation, which the
    auditor writes at the row's time, has what elapsed."""
    held = Held(env)
    assert held.older(elapsed_seconds=took)["disposition"] == "finalized"
    (sent,) = door.settles()
    record = json.loads(base64.b64decode(sent["Full"]))
    door.decided = {"Status": "settled", "Outcome": "settled", "Cost": sent["Charge"], "CostKnown": True}
    assert _status(held) == _view(held, "settled", sent["Charge"])
    write_winner(held.database, "auth-v1", sent)
    asked, began, ended = len(door.seen), held.row().created_at, record["finished_at"]
    generation = held.store.get_generation(record["generation"]["generation_id"])
    assert _instant(generation.created_at) == _instant(began)
    assert (_instant(ended) - _instant(began)).total_seconds() == (45.0 if took == 45.0 else 0.0)
    assert _status(held) == _view(held, "settled", sent["Charge"], ended)
    assert _recovered(held) == "already_finalized"
    # A generation that is another's, or damaged, says nothing of when it ended.
    (kept,) = held.database.generation_records.values()
    for changed in ({"workspace_id": "ws-other"}, {"key_hash": "other"}, {"id": "gen-other"},
                    {"elapsed_milliseconds": "92000"}, {"elapsed_milliseconds": 92000.5}, {"elapsed_milliseconds": True},
                    None, "{", "{}", "[]"):
        was, kept["payload"] = kept["payload"], changed if isinstance(changed, str) else json.dumps(
            changed and {**json.loads(kept["payload"]), **changed})
        assert _status(held) == _view(held, "settled", sent["Charge"])
        kept["payload"] = was
    with pytest.MonkeyPatch.context() as unread:
        for why in (DeadlineExceeded("slow"), RecursionError()):
            unread.setattr(held.store, "get_generation", MagicMock(side_effect=why))
            assert _status(held) == _view(held, "settled", sent["Charge"])
    # The row answers, and the lease is asked no more.
    assert len(door.seen) == asked


@pytest.mark.parametrize(("outcome", "status", "cost"), [
    ("reaped_snapshot", "settled", 7), ("refunded", "refunded", 0)])
def test_only_the_generation_of_a_settle_that_won_says_when_it_ended(
    env: Any, door: Door, outcome: str, status: str, cost: int,
) -> None:
    """A reap's has no time, and a zero reap's is of the settle that came after it."""
    held = Held(env)
    assert held.older(elapsed_seconds=45.0)["disposition"] == "finalized"
    write_winner(held.database, "auth-v1", door.settles()[0])
    row = held.database.gateway_authorizations["auth-v1"]
    payload = {**json.loads(row["payload"]), "finalization_outcome": outcome, "finalized_cost_microdollars": cost}
    row.update(payload=json.dumps(payload, sort_keys=True, separators=(",", ":")), finalization_outcome=outcome,
               finalized_cost_microdollars=cost)
    if outcome == "refunded":
        row.update(finalized_generation_id=payload["finalized_generation_id"],
                   zero_reap_at=dt.datetime(2026, 10, 1, tzinfo=dt.UTC))
    assert held.store.get_generation(payload["finalized_generation_id"]).elapsed_milliseconds == 45_000
    assert _status(held) == _view(held, status, cost)


@pytest.mark.parametrize("version", [None, 1])
def test_a_settle_reads_as_its_lease_has_it_whatever_an_older_process_left(
    env: Any, door: Door, version: int | None,
) -> None:
    """Such a process kept its settle's intent, with the cost it proposed."""
    held = Held(env)
    held.settings.fastpath_marked_settles = False
    assert held.ask("async_v1")[0] == 202
    (intent,) = held.database.settle_outbox.values()
    intent["async_version"] = version
    assert _status(held) == _view(held, "pending", None)
    door.decided = {"Status": "settled", "Outcome": "settled", "Cost": 7, "CostKnown": True}
    assert _status(held) == _view(held, "settled", 7)
    for asked in ({"workspace": "ws-other"}, {"key": "other"}, {"kind": "refund"}):
        with pytest.raises(HTTPException) as caught:
            _status(held, **asked)  # type: ignore[arg-type]
        assert caught.value.status_code == 404


def test_a_refund_reads_as_its_intent_has_it(env: Any, door: Door) -> None:
    held = Held(env, kind="refund")
    held.settings.fastpath_marked_settles = False
    assert held.ask("async_v1")[0] == 202
    assert _status(held, "refund")["settlement_id"] == "auth-v1.refund" and not door.seen
    (intent,) = held.database.settle_outbox.values()
    intent["async_version"] = None
    with pytest.raises(HTTPException) as caught:
        _status(held, "refund")
    assert caught.value.status_code == 404


def test_a_refunded_row_reads_as_refunded(env: Any, door: Door) -> None:
    held = Held(env, kind="refund")
    write_refund(held.database, "auth-v1")
    assert _status(held) == _view(held, "refunded", 0)
    assert _recovered(held) == "already_finalized" and not door.seen


def test_only_the_holds_own_key_reads_it_and_only_its_settle(env: Any, door: Door) -> None:
    held = Held(env)
    for asked in ({"workspace": "ws-other"}, {"key": "other"}, {"kind": "refund"}):
        with pytest.raises(HTTPException) as caught:
            _status(held, **asked)  # type: ignore[arg-type]
        assert caught.value.status_code == 404
    assert not door.seen


def test_a_refund_that_was_never_kept_is_none(env: Any, door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its intent alone says that there is one, as before any row was marked: an
    intent that the older wire kept is none either. The row is read all the same, as
    the answer tells how many reads it took."""
    held = Held(env, kind="refund")
    seen = held.reads(monkeypatch)

    def asked() -> tuple[int, int]:
        seen.clear()
        try:
            _status(held, kind="refund")
        except HTTPException as refused:
            return refused.status_code, len(seen)
        return 200, len(seen)

    assert asked() == (404, 1)
    held.settings.fastpath_marked_settles = False
    for note in ("note_refill", "note_followups"):
        monkeypatch.setattr(async_settle_handler, note, lambda *_args: None)
    assert held.ask("async_v1")[0] == 202 and asked() == (200, 1)
    (intent,) = held.database.settle_outbox.values()
    intent["async_version"] = None
    assert asked() == (404, 1)


@pytest.mark.parametrize("kind", ["settle", "refund"])
def test_another_workspaces_settlement_is_missing_by_its_intent(
    env: Any, door: Door, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    held = Held(env, kind=kind, fastpath_mark=None)
    for note in ("note_refill", "note_followups"):
        monkeypatch.setattr(async_settle_handler, note, lambda *_args: None)
    assert held.ask("async_v1")[0] == 202
    seen = held.reads(monkeypatch)
    with pytest.raises(HTTPException) as caught:
        _status(held, kind, workspace="another")
    assert caught.value.status_code == 404 and len(seen) == 1
    # Its own is read, as is one that no intent tells of.
    assert _status(held, kind)["settlement_status"] == "pending" and seen
    (intent,) = held.database.settle_outbox.values()
    intent["workspace_id"] = "another"
    with pytest.raises(HTTPException) as caught:
        _status(held, kind)
    assert caught.value.status_code == 404
    held.database.settle_outbox.clear()
    seen.clear()
    with pytest.raises(HTTPException) as caught:
        _status(held, kind)
    assert caught.value.status_code == 404 and len(seen) == 1


def test_a_marked_settlement_is_its_owners_whatever_an_intent_says(env: Any, door: Door) -> None:
    """An older process left it, and it says nothing of the lease's decision, nor
    whose the row is."""
    held = Held(env)
    held.settings.fastpath_marked_settles = False
    with pytest.MonkeyPatch.context() as older:
        read = held.store.get_gateway_authorization
        older.setattr(held.store, "get_gateway_authorization", lambda aid: replace(read(aid), lease_mark=None))
        assert held.ask("async_v1")[0] == 202
    (intent,) = held.database.settle_outbox.values()
    intent["workspace_id"] = "another"
    door.decided = {"Status": "settled", "Outcome": "settled", "Cost": 2, "CostKnown": True}
    assert _status(held) == _view(held, "settled", 2)
    with pytest.raises(HTTPException) as caught:
        _status(held, workspace="another")
    assert caught.value.status_code == 404


def test_an_unmarked_row_is_not_asked_of_its_lease(env: Any, door: Door) -> None:
    held = Held(env, fastpath_mark=None)
    with pytest.raises(HTTPException) as caught:
        _status(held)
    assert caught.value.status_code == 404
    assert _recovered(held) == "intent_durable" and not door.seen


def test_leased_not_streaming_marked_status_and_recovery_reads(env: Any, door: Door) -> None:
    held = Held(env, streamed=False, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON)
    assert held.row().stage_d_reason == NOT_STREAMING_SNAPSHOT_REASON
    assert held.row().lease_mark == "settle"

    door.decided = PENDING
    assert _status(held) == _view(held, "pending", None)
    assert _recovered(held) == "intent_durable"

    assert held.older(streamed=False, elapsed_seconds=12.0)["disposition"] == "finalized"
    (sent,) = door.settles()
    record = json.loads(base64.b64decode(sent["Full"]))
    assert json.loads(record["generation"]["payload"])["streamed"] is False
    door.decided = {"Status": "settled", "Outcome": "settled", "Cost": sent["Charge"], "CostKnown": True}
    assert _status(held) == _view(held, "settled", sent["Charge"])
    assert _recovered(held) == "already_finalized"

    write_winner(held.database, "auth-v1", sent)
    asked = len(door.seen)
    assert _status(held) == _view(held, "settled", sent["Charge"], record["finished_at"])
    assert _recovered(held) == "already_finalized"
    assert len(door.seen) == asked


def test_a_released_not_streaming_hold_reads_as_refunded(env: Any, door: Door) -> None:
    held = Held(env, streamed=False, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON)
    door.decided = {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True}
    assert _status(held) == _view(held, "refunded", 0)
    assert _recovered(held) == "already_finalized"
