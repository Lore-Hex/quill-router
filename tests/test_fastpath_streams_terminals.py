"""A leased stream's terminals and reaps (docs/design/fast-admission-streams.md,
increment 3, sections 6.3 and 6.4).

A terminal answered with the lease's reap of the stream's snapshot is
decided as Decision 70 decides it today: reaped_snapshot, the snapshot's
records at the lease's cost, nothing more booked. The reaper never decides a
leased row, with a heartbeat or without, and never refunds one: it reads the lease's
disposition through the front door and records what the lease decided, and
reads every other answer, an older front door's 404 included, as pending.

The front door here is a fake transport answering in the Go front door's own
JSON (fastpath/internal/frontdoor/answers.go: TerminalAnswer,
DispositionAnswer, whose Outcome, Cost and CostKnown are omitted when zero).
The repository has no harness that starts the Go service from Python.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import logging
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from google.api_core.exceptions import DeadlineExceeded

from tests.drain_pass_clock import injected_claim_time, injected_pass_time
from tests.fakes.spanner import _FakeTransaction, _ParamTypes
from tests.patience import HOLD
from tests.test_fastpath_pilot_route import (
    WORKSPACE,
    _body,
    _credit,
    _pilot,
    _request,
    _seed,
    _settle_body,
)
from trusted_router import storage_gcp_authorize
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.services import fastpath_settle, settle_outbox_apply, settle_outbox_drain
from trusted_router.stage_d import (
    NOT_STREAMING_SNAPSHOT_REASON,
    canonical_pricing_snapshot,
    endpoint_pricing_document,
)
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_gcp_authorize import ReapPassResult
from trusted_router.storage_gcp_counter_dml import insert_reservation
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
from trusted_router.storage_gcp_request_records import insert_gateway_authorization
from trusted_router.storage_models import GatewayAuthorization, Generation
from trusted_router.types import UsageType

DOOR = "10.0.0.1:8080"
HANG_GUARD_SECONDS = 120.0
LEASE_ID = "AbCdEfGhIjKlMnOpQrSt0_"
ADMIT = {"Status": "admitted", "Envelope": "sealed-pilot", "EndOfLife": "2026-10-14T20:00:00Z"}
ENDPOINT = "m@p/default"
USAGE = {"input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
         "price_tier_input_tokens": 0, "reasoning_tokens": 0}


def _reap_won(charge: int = 77, endpoint: str = ENDPOINT, *, seq: int = 3) -> dict[str, Any]:
    return {
        "Status": "won", "Kind": "reap", "Charge": charge, "SnapshotSeq": seq,
        "Snapshot": {"counts": dict(USAGE), "endpoint": endpoint, "charge": charge},
    }


def _reaped(charge: int = 55, endpoint: str = ENDPOINT, *, seq: int = 3) -> dict[str, Any]:
    return {
        "Status": "settled", "Outcome": "reaped_snapshot", "Cost": charge, "CostKnown": True, "SnapshotSeq": seq,
        "Snapshot": {"counts": dict(USAGE), "endpoint": endpoint, "charge": charge},
    }


REAP_WON = _reap_won()
REAPED = _reaped()
ZERO_REAP = {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0}


class _Fleet:
    """One front door: an answer (status code and JSON, or a timeout) per
    path, and every request it saw."""

    def __init__(self) -> None:
        self.answers: dict[str, tuple[int, Any]] = {
            "/v1/authorize": (200, ADMIT),
            "/v1/settle": (200, {"Status": "won", "Kind": "settle", "Charge": 306}),
            "/v1/refund": (200, {"Status": "won", "Kind": "refund", "Charge": 0}),
            "/v1/disposition": (200, {"Status": "pending"}),
        }
        self.seen: list[tuple[str, dict[str, Any]]] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.seen.append((request.url.path, json.loads(request.content)))
            status, body = self.answers[request.url.path]
            if status == 0:
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(status, json=body)

        return httpx.MockTransport(handle)

    def paths(self) -> list[str]:
        return [path for path, _ in self.seen]


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> _Fleet:
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)
    fleet = _Fleet()
    client = fd.FrontDoorClient(lambda _budget: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0,
                                transport=fleet.transport())
    monkeypatch.setattr(gateway, "_fastpath_client", client)
    return fleet


def _leased_stream(store: Any, database: Any, key: Any) -> dict[str, Any]:
    """A leased authorization whose row a stream's heartbeats reached: a
    heartbeat sequence, the started marker, the selected endpoint and the
    delivered usage, as heartbeat_gateway_atomic writes them."""
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    row = database.gateway_authorizations[authorized["authorization_id"]]
    row["lease_id"] = LEASE_ID
    row["heartbeat_seq"] = 3
    row["started_at"] = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
    row["selected_endpoint_id"] = authorized["endpoint_id"]
    row["delivered_usage"] = json.dumps(USAGE, sort_keys=True, separators=(",", ":"))
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.started_at is not None
    assert authorization.fastpath_envelope == "sealed-pilot"
    return authorized


def _expire(database: Any, authorization: GatewayAuthorization) -> dt.datetime:
    now = dt.datetime.now(dt.UTC)
    database.reservations[authorization.credit_reservation_id]["expires_at"] = now - dt.timedelta(seconds=1)
    return now


def _generations(database: Any) -> list[dict[str, Any]]:
    return [json.loads(row["payload"]) for row in database.generation_records.values()]


def _assert_reaped(store: Any, database: Any, key: Any, authorization_id: str, cost: int) -> None:
    """The snapshot's records at the lease's cost, as today's reaper writes
    them, with no credit moved (the lease booked it) and the key's usage
    booked as the reaper's booking does."""
    authorization = store.get_gateway_authorization(authorization_id)
    assert authorization is not None and authorization.settled
    assert authorization.finalization_outcome == "reaped_snapshot"
    assert authorization.finalized_cost_microdollars == cost
    (generation,) = _generations(database)
    assert generation["settled_from"] == "heartbeat" and generation["usage_estimated"] is True
    assert generation["tokens_completion"] == USAGE["output_tokens"]
    assert authorization.finalized_generation_id == generation["id"]
    assert _credit(database)["reserved"] == 0 and _credit(database)["total_usage"] == 0
    assert database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["usage"] == cost


# -- forward_terminal ---------------------------------------------------------


class _Terminal:
    """A client answering every terminal with one TerminalAnswer."""

    names_every_row = False

    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer

    def _terminal(self) -> fd.Terminal:
        a = self.answer
        snap = a.get("Snapshot")
        reap_snap = (
            fd.ReapSnapshot(counts=snap["counts"], endpoint=snap["endpoint"], charge=snap["charge"])
            if snap is not None
            else None
        )
        return fd.Terminal(status=a["Status"], kind=a.get("Kind", ""), charge=a.get("Charge", 0),
                           outcome=a.get("Outcome", ""), cost=a.get("Cost", 0), cost_known=a.get("CostKnown", False),
                           snapshot_seq=a.get("SnapshotSeq"), snapshot=reap_snap)

    def settle(self, **_kwargs: Any) -> fd.Terminal:
        return self._terminal()

    def refund(self, **_kwargs: Any) -> fd.Terminal:
        return self._terminal()


def _authorization(*, snapshot: bool = True) -> GatewayAuthorization:
    """A leased authorization; with `snapshot`, one a stream's heartbeat
    reached (the started marker and the delivered usage)."""
    return GatewayAuthorization(id="gwa-1", workspace_id=WORKSPACE, key_hash="k", model_id="m", provider="p",
                                usage_type=UsageType.CREDITS, estimated_microdollars=500,
                                fastpath_envelope="sealed", stage_d_boot_kid="boot",
                                started_at="2026-10-30T00:00:00Z" if snapshot else None,
                                delivered_usage=json.dumps(USAGE) if snapshot else None)


@pytest.mark.parametrize(
    "answer",
    [{"Status": "won", "Kind": "reap", "Charge": 77}, ZERO_REAP],
    ids=["won_reap", "auditor_zero_reap"],
)
def test_a_reap_of_a_hold_no_heartbeat_reached(answer: dict[str, Any]) -> None:
    """A reap without a snapshot sequence stays undecided. A closed lease's
    zero reap (snapshot_seq 0) records a marked refund with no generation on
    the Decision for either a settle or a refund."""
    plain = _authorization(snapshot=False)
    generation = Generation(id="gen-1", request_id="r", workspace_id=WORKSPACE, key_hash="k", model="m",
                            provider_name="p", app="a", tokens_prompt=1, tokens_completion=1,
                            total_cost_microdollars=300, usage_type="Credits", speed_tokens_per_second=1.0,
                            finish_reason="stop", status="success", streamed=False)
    if answer["Status"] == "won":
        for success in (True, False):
            with pytest.raises(fastpath_settle.Undecided):
                fastpath_settle.forward_terminal(_Terminal(answer), plain, success=success, charge=300,  # type: ignore[arg-type]
                                                 generation=generation)
        return
    decision = fastpath_settle.forward_terminal(_Terminal(answer), plain, success=True, charge=300,  # type: ignore[arg-type]
                                                generation=generation)
    assert decision == fastpath_settle.Decision(
        success=False, charge=0, generation=None, closed=True, zero_reap=True,
    )
    refund = fastpath_settle.forward_terminal(_Terminal(answer), plain, success=False, charge=0,  # type: ignore[arg-type]
                                              generation=None)
    assert refund == fastpath_settle.Decision(
        success=False, charge=0, generation=None, closed=True, zero_reap=True,
    )


@pytest.mark.parametrize("success", [True, False], ids=["settle", "refund"])
@pytest.mark.parametrize("answer", [REAP_WON, REAPED], ids=["won_reap", "settled_reaped_snapshot"])
def test_a_terminal_after_a_reap_is_decided_as_the_snapshot(success: bool, answer: dict[str, Any]) -> None:
    decision = fastpath_settle.forward_terminal(
        _Terminal(answer), _authorization(), success=success, charge=300, generation=None,  # type: ignore[arg-type]
    )
    cost = answer.get("Charge") if answer["Status"] == "won" else answer["Cost"]
    expected_snapshot = fd.ReapSnapshot(counts=dict(USAGE), endpoint=ENDPOINT, charge=int(cost))
    assert decision == fastpath_settle.Decision(
        success=True, charge=cost, generation=None, outcome="reaped_snapshot", reap_snapshot=expected_snapshot,
    )


@pytest.mark.parametrize(
    ("success", "answer"),
    [
        (False, {"Status": "won", "Kind": "settle", "Charge": 9}),
        (False, {"Status": "settled", "Outcome": "settled", "Cost": 9, "CostKnown": True}),
        (True, {"Status": "settled", "Outcome": "reaped_snapshot"}),
        (False, {"Status": "settled", "Outcome": "reaped_snapshot"}),
        (True, {"Status": "recorded"}),
    ],
    ids=["refund_lost_to_settle", "refund_after_a_closed_settle",
         "settle_after_a_reap_of_unknown_cost", "refund_after_a_reap_of_unknown_cost", "recorded"],
)
def test_what_the_lease_has_not_decided_for_this_terminal_stays_undecided(success: bool, answer: dict[str, Any]) -> None:
    with pytest.raises(fastpath_settle.Undecided):
        fastpath_settle.forward_terminal(
            _Terminal(answer), _authorization(), success=success, charge=300, generation=None,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("snapshot", [True, False], ids=["stream", "plain"])
@pytest.mark.parametrize(
    ("success", "won"), [(True, "refund"), (True, "release"), (False, "release")],
    ids=["settle_after_a_refund", "settle_after_a_release", "refund_after_a_release"],
)
def test_a_terminal_after_an_uncharged_end_records_a_refund(success: bool, won: str, snapshot: bool) -> None:
    """The lease ended the hold uncharged first, by a refund or by releasing
    it: this terminal records that, since a release has no intent of
    Python's to record it, and the records are a refund's, never this
    settle's charge or generation."""
    generation = Generation(id="gen-1", request_id="r", workspace_id=WORKSPACE, key_hash="k", model="m",
                            provider_name="p", app="a", tokens_prompt=1, tokens_completion=1,
                            total_cost_microdollars=300, usage_type="Credits", speed_tokens_per_second=1.0,
                            finish_reason="stop", status="success", streamed=False)
    decision = fastpath_settle.forward_terminal(
        _Terminal({"Status": "won", "Kind": won, "Charge": 0}), _authorization(snapshot=snapshot),  # type: ignore[arg-type]
        success=success, charge=300 if success else 0, generation=generation if success else None,
    )
    assert decision == fastpath_settle.Decision(success=False, charge=0, generation=None)


def test_a_settle_after_a_closed_lease_settle_keeps_its_own_records() -> None:
    generation = Generation(id="gen-1", request_id="r", workspace_id=WORKSPACE, key_hash="k", model="m",
                            provider_name="p", app="a", tokens_prompt=1, tokens_completion=1,
                            total_cost_microdollars=300, usage_type="Credits", speed_tokens_per_second=1.0,
                            finish_reason="stop", status="success", streamed=True)
    decision = fastpath_settle.forward_terminal(
        _Terminal({"Status": "settled", "Outcome": "settled", "Cost": 280, "CostKnown": True}),  # type: ignore[arg-type]
        _authorization(), success=True, charge=300, generation=generation,
    )
    assert decision.outcome is None and decision.success and decision.charge == 280
    assert decision.generation is not None and decision.generation.total_cost_microdollars == 280


# -- the settle route and the drain ------------------------------------------


def test_a_settle_after_the_owner_reaped_records_the_snapshot(fleet: _Fleet) -> None:
    store, database, key = _seed()
    authorized = _leased_stream(store, database, key)
    fleet.answers["/v1/settle"] = (200, _reap_won(77, authorized["endpoint_id"]))
    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
    assert data["disposition"] == "reaped_snapshot" and data["finalization_outcome"] == "reaped_snapshot"
    assert data["already_settled"] is True and data["settled"] is True
    _assert_reaped(store, database, key, authorized["authorization_id"], 77)
    intents = [r for r in database.settle_outbox.values() if r["authorization_id"] == authorized["authorization_id"]]
    assert [r["status"] for r in intents] == ["done"]


def test_a_reap_is_booked_in_credits_whatever_the_terminal_asked(fleet: _Fleet) -> None:
    """The lease reaped the stream's snapshot in credits: a BYOK settle that
    meets the reap records credits, and books the key's credit usage."""
    from trusted_router.storage_models import SettleOutboxRow

    store, database, key = _seed()
    authorized = _leased_stream(store, database, key)
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    fleet.answers["/v1/settle"] = (200, _reap_won(77, authorized["endpoint_id"]))
    intent = SettleOutboxRow(authorization_id=authorization.id, intent_kind="settle", settle_origin="typed",
                             actual_cost_micro=306, selected_usage_type="BYOK")
    gateway._settle_leased_authorization(
        authorization, settings=_pilot(), success=True, actual_cost=306, selected_usage_type="BYOK",
        generation=None, refund_benchmark=None, settle_intent=intent, typed_store=gateway.typed_billing_store(store),
        background_tasks=None, customer_billing_event=True, generation_model_id="m", generation_provider="anthropic",
    )
    finalized = store.get_gateway_authorization(authorization.id)
    assert finalized is not None and finalized.finalization_outcome == "reaped_snapshot"
    assert finalized.finalized_usage_type == "Credits"
    assert database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["usage"] == 77


def test_a_refund_after_the_owner_reaped_records_the_snapshot(fleet: _Fleet) -> None:
    store, database, key = _seed()
    authorized = _leased_stream(store, database, key)
    fleet.answers["/v1/refund"] = (200, _reaped(55, authorized["endpoint_id"]))
    gateway._settle_gateway_authorization(_settle_body(authorized, success=False), success=False, settings=_pilot())
    _assert_reaped(store, database, key, authorized["authorization_id"], 55)


def test_the_drain_records_a_reap_the_front_door_answers_later(fleet: _Fleet) -> None:
    store, database, key = _seed()
    authorized = _leased_stream(store, database, key)
    fleet.answers["/v1/settle"] = (200, {"Status": "recorded"})
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    (row,) = [r for r in database.settle_outbox.values() if r["authorization_id"] == authorized["authorization_id"]]
    assert row["status"] == "pending"
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    fleet.answers["/v1/settle"] = (200, _reap_won(77, authorized["endpoint_id"]))
    settle_outbox_drain.drain_settle_outbox(10)
    _assert_reaped(store, database, key, authorized["authorization_id"], 77)
    (row,) = [r for r in database.settle_outbox.values() if r["authorization_id"] == authorized["authorization_id"]]
    assert row["status"] == "done"


# -- the reaper ---------------------------------------------------------------


def test_the_reaper_leaves_a_heartbeated_leased_row_to_its_lease(fleet: _Fleet) -> None:
    store, database, key = _seed()
    authorized = _leased_stream(store, database, key)
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    now = _expire(database, authorization)
    result = store.reap_expired_reservations_result(now=now, limit=10, snapshot_booking_enabled=True)
    assert result.count == 0 and result.leased == 0
    assert result.outcome_counts["leased"] == 0
    assert store.expired_leased_authorizations(now=now, limit=10) == [(authorization.id, 0)]
    still = store.get_gateway_authorization(authorization.id)
    assert still is not None and not still.settled
    assert not database.reservations[authorization.credit_reservation_id]["settled"]
    assert "/v1/refund" not in fleet.paths()


def _reap_pass(fleet: _Fleet, disposition: Any) -> tuple[Any, Any, Any, GatewayAuthorization]:
    store, database, key = _seed()
    authorized = _leased_stream(store, database, key)
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    _expire(database, authorization)
    fleet.answers["/v1/disposition"] = disposition(authorized["endpoint_id"]) if callable(disposition) else disposition
    settle_outbox_drain.drain_settle_outbox(10)
    settle_outbox_drain.reconcile_expired_leases(_pilot())
    return store, database, key, authorization


def test_a_reaped_disposition_records_the_snapshot_at_the_lease_cost(fleet: _Fleet) -> None:
    store, database, key, authorization = _reap_pass(fleet, lambda ep: (200, _reaped(55, ep)))
    assert ("/v1/disposition", {"Envelope": "sealed-pilot"}) in fleet.seen
    assert "/v1/refund" not in fleet.paths()
    _assert_reaped(store, database, key, authorization.id, 55)
    # With no intent to resolve, the reaper starts both rows' retention.
    assert database.gateway_authorizations[authorization.id]["terminal_at"] is not None
    assert database.reservations[authorization.credit_reservation_id]["terminal_at"] is not None


@pytest.mark.parametrize("outcome", ["refunded", "released"])
def test_a_refunded_or_released_disposition_records_a_refund(fleet: _Fleet, outcome: str) -> None:
    store, database, key, authorization = _reap_pass(
        fleet, (200, {"Status": "settled", "Outcome": outcome, "CostKnown": True}),
    )
    finalized = store.get_gateway_authorization(authorization.id)
    assert finalized is not None and finalized.settled and finalized.finalization_outcome == "refunded"
    assert not _generations(database)
    assert "/v1/refund" not in fleet.paths()


@pytest.mark.parametrize(
    "disposition",
    [
        (404, {"error": "not found"}),
        (200, {"Status": "pending"}),
        (200, {"Status": "failed"}),
        (200, {"Status": "invalid"}),
        (200, {"Status": "settled", "Outcome": "reaped_snapshot"}),
        (200, {"Status": "settled", "Outcome": "pending"}),
        (502, {"error": "owner"}),
        (200, ["not", "an", "object"]),
        (0, None),
    ],
    ids=["older_front_door_404", "pending", "failed", "invalid", "reap_of_unknown_cost", "pending_outcome",
         "error_status", "malformed", "timeout"],
)
def test_every_other_answer_is_pending_and_pushes_the_expiry_never_a_refund(
    fleet: _Fleet, disposition: tuple[int, Any],
) -> None:
    began = dt.datetime.now(dt.UTC)
    store, database, _key, authorization = _reap_pass(fleet, disposition)
    still = store.get_gateway_authorization(authorization.id)
    assert still is not None and not still.settled
    reservation = database.reservations[authorization.credit_reservation_id]
    assert not reservation["settled"]
    expires = reservation["expires_at"]
    expires = expires if isinstance(expires, dt.datetime) else dt.datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
    assert expires >= began + dt.timedelta(seconds=_pilot().heartbeat_grace_seconds)
    assert "/v1/refund" not in fleet.paths()
    assert not _generations(database)


def test_an_older_front_doors_404_moves_no_breaker(fleet: _Fleet) -> None:
    store, database, key = _seed()
    client = gateway._fastpath_client
    assert client is not None
    fleet.answers["/v1/disposition"] = (404, {})
    for _ in range(fd.BREAKER_THRESHOLD + 2):
        with pytest.raises(fd.FrontDoorUnavailable):
            client.disposition(envelope="sealed-pilot")
    # The front door is still tried: an authorize reaches it.
    assert client.authorize(workspace_id=WORKSPACE, request="r", estimate=1, stream=False, boot=b"b") is not None


def test_no_front_door_is_pending(monkeypatch: pytest.MonkeyPatch, fleet: _Fleet) -> None:
    store, database, key = _seed()
    authorized = _leased_stream(store, database, key)
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    now = _expire(database, authorization)
    outcome = fastpath_settle.reconcile_reaped(None, store, authorization.id, now=now, grace_seconds=300)
    assert outcome == fastpath_settle.RECONCILED_PENDING
    still = store.get_gateway_authorization(authorization.id)
    assert still is not None and not still.settled


class _ReconcileStore:
    """A store the reconcile reads one row from, recording every write."""

    def __init__(self, authorization: GatewayAuthorization | None) -> None:
        self.authorization = authorization
        self.writes: list[str] = []

    def get_gateway_authorization(self, _authorization_id: str) -> GatewayAuthorization | None:
        return self.authorization

    def extend_reservation_expiry(self, *_args: Any) -> bool:
        self.writes.append("extend")
        return self.authorization is not None and not self.authorization.settled

    def typed_finalize_leased_result(self, *_args: Any, **_kwargs: Any) -> None:
        self.writes.append("finalize")


class _Disposing:
    names_every_row = False

    def __init__(self, answer: fd.Disposition) -> None:
        self.answer, self.asked = answer, 0

    def disposition(self, **_kwargs: Any) -> fd.Disposition:
        self.asked += 1
        return self.answer


@pytest.mark.parametrize("row", ["absent", "not_leased", "settled"])
def test_the_reconcile_leaves_a_row_that_is_not_an_open_leased_one_alone(row: str) -> None:
    authorization: GatewayAuthorization | None = _authorization()
    if row == "absent":
        authorization = None
    elif row == "not_leased":
        authorization = dataclasses.replace(_authorization(), fastpath_envelope=None, credit_reservation_id="r")
    else:
        authorization = dataclasses.replace(_authorization(), settled=True, credit_reservation_id="r")
    store = _ReconcileStore(authorization)
    client = _Disposing(fd.Disposition(status="pending", outcome="", cost=0, cost_known=False))
    outcome = fastpath_settle.reconcile_reaped(client, store, "gwa-1", now=dt.datetime.now(dt.UTC),  # type: ignore[arg-type]
                                               grace_seconds=300)
    assert outcome == fastpath_settle.RECONCILED_SKIPPED
    assert store.writes == [] and client.asked == 0


@pytest.mark.parametrize("intent", ["pending", "unreadable"])
def test_a_settled_disposition_with_its_intent_pending_pages_no_one(
    caplog: pytest.LogCaptureFixture, intent: str,
) -> None:
    """With the outbox guard off the reaper's scan passes over a row with a
    pending settle intent; that settle's intent writes its records, so the
    row is asked again later and nothing pages. A read of the intent that
    fails counts as pending too."""
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    store = _ReconcileStore(dataclasses.replace(_authorization(), credit_reservation_id="r"))
    client = _Disposing(fd.Disposition(status="settled", outcome="settled", cost=306, cost_known=True))

    def has_intent(_authorization_id: str) -> bool:
        if intent == "unreadable":
            raise RuntimeError("store away")
        return True

    outcome = fastpath_settle.reconcile_reaped(client, store, "gwa-1", now=dt.datetime.now(dt.UTC),  # type: ignore[arg-type]
                                               grace_seconds=300, has_intent=has_intent)
    assert outcome == fastpath_settle.RECONCILED_PENDING
    assert store.writes == ["extend"]
    assert not [r for r in caplog.records if r.getMessage().startswith("fastpath.settled_without_intent ")]


class _SettledWhileAsked(_Disposing):
    """A front door during whose answer the row's own settle commits."""

    names_every_row = False

    def __init__(self, answer: fd.Disposition, store: _ReconcileStore) -> None:
        super().__init__(answer)
        self.store = store

    def disposition(self, **kwargs: Any) -> fd.Disposition:
        assert self.store.authorization is not None
        self.store.authorization = dataclasses.replace(self.store.authorization, settled=True)
        return super().disposition(**kwargs)


def test_a_settle_committed_while_the_lease_is_asked_pages_no_one(caplog: pytest.LogCaptureFixture) -> None:
    """The settle's commit lands between the reconcile's read and the
    lease's answer: its intent is done, so the intent read finds none, and
    the row is skipped, not told as a settle without an intent."""
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    store = _ReconcileStore(dataclasses.replace(_authorization(), credit_reservation_id="r"))
    client = _SettledWhileAsked(fd.Disposition(status="settled", outcome="settled", cost=306, cost_known=True), store)
    outcome = fastpath_settle.reconcile_reaped(client, store, "gwa-1", now=dt.datetime.now(dt.UTC),  # type: ignore[arg-type]
                                               grace_seconds=300, has_intent=lambda _aid: False)
    assert outcome == fastpath_settle.RECONCILED_SKIPPED
    assert store.writes == []
    assert not [r for r in caplog.records if r.getMessage().startswith("fastpath.settled_without_intent ")]


@pytest.mark.parametrize("answer", ["pending", "invalid", "settled", "unanswered"])
def test_an_overdue_row_settled_while_its_lease_was_asked_pages_no_one(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, answer: str,
) -> None:
    """Past the hold's end of life and the margin, a late terminal commits
    while the disposition is read: the row is no longer open, so there is
    nothing to ask again and nothing overdue, whatever the lease answered."""
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    now = dt.datetime.now(dt.UTC)
    authorization = dataclasses.replace(
        _authorization(), credit_reservation_id="r",
        fastpath_end_of_life=(now - fastpath_settle.LEASED_REAP_OVERDUE - dt.timedelta(minutes=1)).isoformat(),
    )
    store = _ReconcileStore(authorization)

    class _Answering(_SettledWhileAsked):
        names_every_row = False

        def disposition(self, **kwargs: Any) -> fd.Disposition:
            found = super().disposition(**kwargs)
            if answer == "unanswered":
                raise fd.FrontDoorUnavailable("slow")
            return found

    # A settled answer reads the row again by itself: that read is behind here,
    # so only the push can say that the row is settled.
    monkeypatch.setattr(fastpath_settle, "_settled_now", lambda *_args: False)
    client = _Answering(
        fd.Disposition(status="pending" if answer == "unanswered" else answer,
                       outcome="settled" if answer == "settled" else "", cost=0, cost_known=False), store,
    )
    outcome = fastpath_settle.reconcile_reaped(client, store, "gwa-1", now=now,  # type: ignore[arg-type]
                                               grace_seconds=300, has_intent=lambda _aid: False)
    assert outcome == fastpath_settle.RECONCILED_SKIPPED and store.writes == ["extend"]
    told = ("fastpath.leased_reap_overdue ", "fastpath.settled_without_intent ")
    assert not [r for r in caplog.records if r.getMessage().startswith(told)]


def test_a_settle_committed_while_the_intent_is_read_pages_no_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The intent is read before the row is read again: a settle whose
    commit lands while the intent is read is then found settled."""
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    store = _ReconcileStore(dataclasses.replace(_authorization(), credit_reservation_id="r"))

    def has_intent(_authorization_id: str) -> bool:
        assert store.authorization is not None
        store.authorization = dataclasses.replace(store.authorization, settled=True)
        return False

    client = _Disposing(fd.Disposition(status="settled", outcome="settled", cost=306, cost_known=True))
    outcome = fastpath_settle.reconcile_reaped(client, store, "gwa-1", now=dt.datetime.now(dt.UTC),  # type: ignore[arg-type]
                                               grace_seconds=300, has_intent=has_intent)
    assert outcome == fastpath_settle.RECONCILED_SKIPPED and store.writes == []
    assert not [r for r in caplog.records if r.getMessage().startswith("fastpath.settled_without_intent ")]


def test_a_settled_answer_whose_row_cannot_be_read_again_pages_no_one(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    authorization = dataclasses.replace(_authorization(), credit_reservation_id="r")
    reads = {"n": 0}

    class _Flaky(_ReconcileStore):
        def get_gateway_authorization(self, _authorization_id: str) -> GatewayAuthorization | None:
            reads["n"] += 1
            if reads["n"] > 1:
                raise RuntimeError("store away")
            return self.authorization

    store = _Flaky(authorization)
    client = _Disposing(fd.Disposition(status="settled", outcome="settled", cost=306, cost_known=True))
    outcome = fastpath_settle.reconcile_reaped(client, store, "gwa-1", now=dt.datetime.now(dt.UTC),  # type: ignore[arg-type]
                                               grace_seconds=300, has_intent=lambda _aid: False)
    assert outcome == fastpath_settle.RECONCILED_PENDING and store.writes == ["extend"]
    assert not [r for r in caplog.records if r.getMessage().startswith("fastpath.settled_without_intent ")]


def test_a_records_commit_that_lost_to_a_settle_is_skipped_not_an_error(caplog: pytest.LogCaptureFixture) -> None:
    """The records commit refuses a row another writer settled while the
    lease was asked; the pass counts it skipped and logs no error."""
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")

    class _Refusing(_ReconcileStore):
        def typed_finalize_leased_result(self, *_args: Any, **_kwargs: Any) -> None:
            assert self.authorization is not None
            self.authorization = dataclasses.replace(self.authorization, settled=True)
            raise RuntimeError("row already settled")

    store = _Refusing(dataclasses.replace(_authorization(snapshot=False), credit_reservation_id="r"))
    client = _Disposing(fd.Disposition(status="settled", outcome="released", cost=0, cost_known=True))
    outcomes = fastpath_settle.reconcile_each(client, store, ["gwa-1"], now=dt.datetime.now(dt.UTC),  # type: ignore[arg-type]
                                              grace_seconds=300)
    assert outcomes == {"gwa-1": fastpath_settle.RECONCILED_SKIPPED}
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    # A failure with the row still open is the pass's error, as before.
    store = _Refusing(dataclasses.replace(_authorization(snapshot=False), credit_reservation_id="r"))
    store.get_gateway_authorization = lambda _aid, s=store: dataclasses.replace(s.authorization, settled=False)  # type: ignore[method-assign]
    outcomes = fastpath_settle.reconcile_each(client, store, ["gwa-1"], now=dt.datetime.now(dt.UTC),  # type: ignore[arg-type]
                                              grace_seconds=300)
    assert outcomes == {"gwa-1": "error"}
    assert store.writes == ["extend"]


@pytest.mark.parametrize(
    "answer",
    [fd.Disposition(status="settled", outcome="reaped_snapshot", cost=40, cost_known=False),
     fd.Disposition(status="settled", outcome="something_new", cost=0, cost_known=True)],
    ids=["reap_of_unknown_cost", "unknown_outcome"],
)
def test_a_disposition_the_router_cannot_record_is_left_without_the_snapshot_error(
    caplog: pytest.LogCaptureFixture, answer: fd.Disposition,
) -> None:
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    store = _ReconcileStore(dataclasses.replace(_authorization(), credit_reservation_id="r"))
    outcome = fastpath_settle.reconcile_reaped(_Disposing(answer), store, "gwa-1", now=dt.datetime.now(dt.UTC),  # type: ignore[arg-type]
                                               grace_seconds=300)
    assert outcome == fastpath_settle.RECONCILED_PENDING and store.writes == ["extend"]
    messages = [r.getMessage() for r in caplog.records]
    assert not [m for m in messages if m.startswith("fastpath leased reap without a snapshot ")]
    assert [m for m in messages if m.startswith("fastpath leased reap disposition not recordable ")]


def test_a_settled_disposition_without_an_intent_is_told_and_left(fleet: _Fleet, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    store, database, _key, authorization = _reap_pass(
        fleet, (200, {"Status": "settled", "Outcome": "settled", "Cost": 306, "CostKnown": True}),
    )
    still = store.get_gateway_authorization(authorization.id)
    assert still is not None and not still.settled
    lines = [r for r in caplog.records if r.getMessage().startswith("fastpath.settled_without_intent ")]
    assert len(lines) == 1 and lines[0].levelno == logging.ERROR and lines[0].name == "trusted_router.fastpath"
    assert authorization.id in lines[0].getMessage()


def test_a_disposition_pending_past_the_end_of_life_is_told(fleet: _Fleet, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    # The fleet's admission gave an end of life in 2026-10-14, long past.
    _reap_pass(fleet, (200, {"Status": "pending"}))
    assert [r for r in caplog.records if r.getMessage().startswith("fastpath.leased_reap_overdue ")]


@pytest.mark.parametrize("snapshot", [True, False], ids=["heartbeated", "plain"])
@pytest.mark.parametrize(("past", "told"), [
    (dt.timedelta(minutes=16), False),
    (dt.timedelta(hours=2, minutes=40), False),
    (dt.timedelta(hours=2, minutes=41), True),
])
def test_a_pending_disposition_is_overdue_past_its_rows_allowance(
    caplog: pytest.LogCaptureFixture, snapshot: bool, past: dt.timedelta, told: bool,
) -> None:
    assert not hasattr(fastpath_settle, "LEASED_UNLISTED_REAP_OVERDUE")
    assert fastpath_settle.LEASED_REAP_OVERDUE == dt.timedelta(hours=2, minutes=40)
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    now = dt.datetime(2026, 12, 9, 12, tzinfo=dt.UTC)
    authorization = dataclasses.replace(
        _authorization(snapshot=snapshot), fastpath_end_of_life=(now - past).isoformat().replace("+00:00", "Z"),
    )
    store = _ReconcileStore(authorization)
    outcome = fastpath_settle.reconcile_reaped(
        _Disposing(fd.Disposition(status="pending", outcome="", cost=0, cost_known=False)),  # type: ignore[arg-type]
        store, "gwa-1", now=now, grace_seconds=300,
    )
    assert outcome == fastpath_settle.RECONCILED_PENDING
    overdue = [r for r in caplog.records if r.getMessage().startswith("fastpath.leased_reap_overdue ")]
    assert bool(overdue) is told


def _plain_reap_pass(
    fleet: _Fleet, disposition: dict[str, Any], *, tags: dict[str, str] | None = None,
) -> tuple[Any, Any, GatewayAuthorization, dict[str, Any]]:
    """A leased row no heartbeat reached, expired, through a drain pass and the
    separate leased pass whose front door answers its disposition."""
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    row = database.gateway_authorizations[authorized["authorization_id"]]
    row["lease_id"] = LEASE_ID
    if tags is not None:
        payload = json.loads(row["payload"])
        payload["tags"] = tags
        row["payload"] = json.dumps(payload)
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.started_at is None
    now = _expire(database, authorization)
    before_expiry = database.reservations[authorization.credit_reservation_id]["expires_at"]
    result = store.reap_expired_reservations_result(now=now, limit=10, snapshot_booking_enabled=True)
    assert result.count == 0 and result.leased == 0
    assert "/v1/disposition" not in fleet.paths()
    assert database.reservations[authorization.credit_reservation_id]["expires_at"] == before_expiry
    fleet.answers["/v1/disposition"] = (200, disposition)
    drained = settle_outbox_drain.drain_settle_outbox(10)
    settle_outbox_drain.reconcile_expired_leases(_pilot())
    return store, database, authorization, drained


@pytest.mark.parametrize(
    "disposition",
    [{"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True},
     {"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True},
     ZERO_REAP],
    ids=["released", "refunded", "zero_reap"],
)
def test_a_leased_row_with_no_heartbeat_is_ended_as_its_lease_ended_it(
    fleet: _Fleet, caplog: pytest.LogCaptureFixture, disposition: dict[str, Any],
) -> None:
    """The leased pass asks the lease about a leased row no heartbeat reached too,
    and records the uncharged end the lease made of it: a refund, counted on the
    released-hold counter (not in gateway.reaped), with retention started."""
    caplog.set_level(logging.INFO)
    store, database, authorization, drained = _plain_reap_pass(fleet, disposition)
    assert ("/v1/disposition", {"Envelope": "sealed-pilot"}) in fleet.seen
    assert "/v1/refund" not in fleet.paths()
    finalized = store.get_gateway_authorization(authorization.id)
    assert finalized is not None and finalized.settled and finalized.finalization_outcome == "refunded"
    assert finalized.finalized_cost_microdollars == 0 and not _generations(database)
    assert (finalized.zero_reap_at is not None) is (disposition.get("SnapshotSeq") == 0)
    assert database.gateway_authorizations[authorization.id]["terminal_at"] is not None
    assert database.reservations[authorization.credit_reservation_id]["terminal_at"] is not None
    assert drained["reaped"] == 0
    lines = [r.getMessage() for r in caplog.records]
    assert sum("metric=gateway_hold_released_expired_total " in line for line in lines) == 1
    assert any(line.startswith("gateway.reaped count=0 ") for line in lines)
    assert any(
        line == 'fastpath leased reap reconciled {"refunded":1,"released_hold_micro":0}'
        for line in lines
    )


def _expired_plain(store: Any, database: Any, key: Any, *, lease_id: str | None = LEASE_ID) -> GatewayAuthorization:
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    database.gateway_authorizations[authorized["authorization_id"]]["lease_id"] = lease_id
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.started_at is None
    _expire(database, authorization)
    return authorization


def _reconcile_logs(caplog: pytest.LogCaptureFixture) -> list[dict[str, int]]:
    prefix = "fastpath leased reap reconciled "
    return [
        json.loads(r.getMessage().removeprefix(prefix))
        for r in caplog.records
        if r.getMessage().startswith(prefix)
    ]


def _seed_raw_row(
    database: Any,
    key_hash: str,
    *,
    index: int,
    expires_at: dt.datetime,
    leased: bool,
    lease_id: str | None = LEASE_ID,
    envelope: str | None = None,
    credit_reserved_micro: int | None = 0,
    key_reserved_micro: int | None = 0,
    tags: dict[str, str] | None = None,
    started_at: dt.datetime | None = None,
    endpoint_id: str = ENDPOINT,
) -> tuple[str, str]:
    """Insert a reservation and typed authorization row directly for fast page-size tests."""
    aid = f"gwa-bulk-{'l' if leased else 'u'}-{index:04d}"
    rid = f"res-bulk-{'l' if leased else 'u'}-{index:04d}"
    now = expires_at - dt.timedelta(hours=2)
    auth = GatewayAuthorization(
        id=aid,
        workspace_id=WORKSPACE,
        key_hash=key_hash,
        model_id="anthropic/claude-haiku-4.5",
        provider="anthropic",
        endpoint_id=endpoint_id,
        usage_type=UsageType.CREDITS,
        estimated_microdollars=max(int(credit_reserved_micro or 0), int(key_reserved_micro or 0)),
        credit_reservation_id=rid,
        fastpath_envelope=(envelope if envelope is not None else f"sealed-bulk-{index:04d}") if leased else None,
        fastpath_end_of_life="2099-01-01T00:00:00Z" if leased else None,
        stage_d_boot_kid="boot-pilot",
        stage_d_prompt_tokens=100,
        stage_d_max_output_tokens=100,
        tags=tags or {},
    )

    def txn(transaction: Any) -> None:
        insert_reservation(
            transaction,
            _ParamTypes,
            reservation_id=rid,
            workspace_id=WORKSPACE,
            key_hash=key_hash,
            ws_shard=0,
            credit_shard=0,
            key_shard=0,
            credit_reserved_micro=int(credit_reserved_micro or 0),
            key_reserved_micro=int(key_reserved_micro or 0),
            hold_usage_type="Credits",
            authorization_id=aid,
            idempotency_scope=None,
            idempotency_fingerprint=None,
            expires_at=expires_at,
        )
        insert_gateway_authorization(
            transaction,
            _ParamTypes,
            auth,
            created_at=now,
            lease_id=lease_id if leased else None,
        )

    database.run_in_transaction(txn)
    if started_at is not None:
        database.gateway_authorizations[aid]["started_at"] = started_at
    if credit_reserved_micro is None:
        database.reservations[rid]["credit_reserved_micro"] = None
    if key_reserved_micro is None:
        database.reservations[rid]["key_reserved_micro"] = None
    if not leased and credit_reserved_micro:
        database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] += int(credit_reserved_micro)
    if not leased and key_reserved_micro:
        database.typed[KEY_LIMIT_TABLE][(key_hash, 0)]["reserved"] += int(key_reserved_micro)
    return aid, rid


def test_a_lease_ended_row_counts_as_the_reaper_counted_it(
    fleet: _Fleet, caplog: pytest.LogCaptureFixture,
) -> None:
    """Plain and heartbeated leased rows ended uncharged (zero reaps) emit
    released-hold counters and sum their holds in fastpath leased reap
    reconciled; a snapshot reap does neither. gateway.reaped counts neither."""
    caplog.set_level(logging.INFO)
    store, database, key = _seed()
    plain = _expired_plain(store, database, key)
    stream = store.get_gateway_authorization(_leased_stream(store, database, key)["authorization_id"])
    assert stream is not None and stream.started_at is not None
    _expire(database, stream)
    plain_res = database.reservations[plain.credit_reservation_id]
    stream_res = database.reservations[stream.credit_reservation_id]
    plain_res["credit_reserved_micro"] = 120
    stream_res["credit_reserved_micro"] = 280
    fleet.answers["/v1/disposition"] = (200, ZERO_REAP)
    settle_outbox_drain.reconcile_expired_leases(_pilot())
    assert _reconcile_logs(caplog)[-1] == {"refunded": 2, "released_hold_micro": 400}
    assert sum("metric=gateway_hold_released_expired_total " in r.getMessage() for r in caplog.records) == 2
    assert not any("metric=gateway_hold_released_expired_synthetic_total " in r.getMessage() for r in caplog.records)
    for authorization in (plain, stream):
        finalized = store.get_gateway_authorization(authorization.id)
        assert finalized is not None and finalized.finalization_outcome == "refunded"
        assert finalized.zero_reap_at is not None

    caplog.clear()
    snapshot_auth = _leased_stream(store, database, key)
    snapshot = store.get_gateway_authorization(snapshot_auth["authorization_id"])
    assert snapshot is not None
    _expire(database, snapshot)
    database.reservations[snapshot.credit_reservation_id]["credit_reserved_micro"] = 350
    fleet.answers["/v1/disposition"] = (200, _reaped(55, snapshot_auth["endpoint_id"]))
    settle_outbox_drain.reconcile_expired_leases(_pilot())
    assert _reconcile_logs(caplog)[-1] == {"reaped_snapshot": 1, "released_hold_micro": 0}
    assert not any("metric=gateway_hold_released_expired" in r.getMessage() for r in caplog.records)
    _assert_reaped(store, database, key, snapshot.id, 55)


@pytest.mark.parametrize("ended", ["released", "zero_reap", "snapshot"])
@pytest.mark.parametrize("terminal", ["settle", "refund"])
def test_an_intent_written_after_the_scan_keeps_its_row(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    terminal: str, ended: str,
) -> None:
    """The pass finds a row with no intent, and before it commits what the
    lease decided the gateway's terminal arrives and waits in the outbox: the
    commit reads it and writes nothing, so the row is not a hold released with
    no terminal, and the drain finds the row open and finishes the intent."""
    caplog.set_level(logging.INFO)
    store, database, key = _seed()
    authorized = _leased_stream(store, database, key)
    aid = authorized["authorization_id"]
    _expire(database, store.get_gateway_authorization(aid))
    decided = {
        "released": {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True},
        "zero_reap": ZERO_REAP,
        "snapshot": _reaped(55, authorized["endpoint_id"]),
    }[ended]
    fleet.answers["/v1/disposition"] = (200, decided)
    fleet.answers[f"/v1/{terminal}"] = (502, {"error": "owner unavailable"})
    finalize = SpannerStore.typed_finalize_leased_result
    late: list[str] = []

    def after_a_late_terminal(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if not late:
            late.append(authorization_id)
            data = gateway._settle_gateway_authorization(
                _settle_body(authorized), success=terminal == "settle", settings=_pilot(),
            )["data"]
            assert data["disposition"] == "intent_durable"
        return finalize(self, authorization_id, *args, **kwargs)

    monkeypatch.setattr(SpannerStore, "typed_finalize_leased_result", after_a_late_terminal)
    settle_outbox_drain.reconcile_expired_leases(_pilot())

    assert late == [aid]
    assert _reconcile_logs(caplog)[-1] == {"released_hold_micro": 0, "skipped": 1}
    assert not any("metric=gateway_hold_released_expired" in r.getMessage() for r in caplog.records)
    open_row = store.get_gateway_authorization(aid)
    assert open_row is not None and not open_row.settled and open_row.zero_reap_at is None
    intent = database.settle_outbox[(aid, terminal)]
    assert intent["status"] == "pending"

    # The lease has ended this hold, so it answers the terminal with that end.
    fleet.answers[f"/v1/{terminal}"] = (200, decided)
    intent["next_attempt_at"] = "2020-01-01T00:00:00Z"
    intent["lease_owner"] = intent["leased_until"] = None
    settle_outbox_drain.drain_settle_outbox(10)
    assert database.settle_outbox[(aid, terminal)]["status"] == "done"
    ended_row = store.get_gateway_authorization(aid)
    assert ended_row is not None and ended_row.settled
    assert (ended_row.finalization_outcome, int(ended_row.finalized_cost_microdollars or 0)) == (
        ("reaped_snapshot", 55) if ended == "snapshot" else ("refunded", 0))
    assert (ended_row.zero_reap_at is not None) == (ended == "zero_reap")


@pytest.mark.parametrize("asks", ["drain", "worker", "route"])
def test_a_settle_whose_refund_commits_first_is_done_at_once(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, asks: str,
) -> None:
    """The lease ended the hold with a refund. A settle is told so, reads the
    row open, and the refund's own request commits before it: the settle's
    intent is done in the same pass. It is not an error of the store, which
    would park the intent for an hour and close async admission meanwhile."""
    from trusted_router.services import settle_outbox_worker

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    aid = authorized["authorization_id"]
    refunded = {"Status": "won", "Kind": "refund", "Charge": 0}
    if asks != "route":
        fleet.answers["/v1/settle"] = (502, {"error": "owner unavailable"})
        data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
        assert data["disposition"] == "intent_durable"
    fleet.answers["/v1/settle"] = fleet.answers["/v1/refund"] = (200, refunded)
    finalize = SpannerStore.typed_finalize_leased_result
    first: list[str] = []

    def after_the_refund(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if not first:
            first.append(authorization_id)
            data = gateway._settle_gateway_authorization(
                _settle_body(authorized), success=False, settings=_pilot(),
            )["data"]
            assert data["finalization_outcome"] == "refunded"
        return finalize(self, authorization_id, *args, **kwargs)

    monkeypatch.setattr(SpannerStore, "typed_finalize_leased_result", after_the_refund)
    if asks == "route":
        data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
        # The settle's own request leaves its records to the drain, as after any
        # store error: the pass below finds the row ended.
        assert data["disposition"] == "intent_durable"
        assert first == [aid]
    intent = database.settle_outbox[(aid, "settle")]
    assert intent["status"] == "pending"
    intent["next_attempt_at"] = "2020-01-01T00:00:00Z"
    intent["lease_owner"] = intent["leased_until"] = None
    if asks == "worker":
        with injected_pass_time(pytest.MonkeyPatch()), injected_claim_time():
            drained = settle_outbox_worker.drain_pass(10, settings=_pilot(
                settle_outbox_fast_drain_enabled=True, settle_outbox_worker_concurrency=1))
    else:
        drained = settle_outbox_drain.drain_settle_outbox(10)
    assert first == [aid]
    assert drained["outcomes"] == {settle_outbox_apply.ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    intent = database.settle_outbox[(aid, "settle")]
    assert (intent["status"], intent["last_error"]) == ("done", None)
    row = store.get_gateway_authorization(aid)
    assert row is not None and row.settled and row.finalization_outcome == "refunded"
    assert row.zero_reap_at is None and row.finalized_generation_id is None


def test_rows_past_the_deadline_are_not_started(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def reconcile(_client: Any, _store: Any, authorization_id: str, **_kwargs: Any) -> str:
        seen.append(authorization_id)
        return fastpath_settle.RECONCILED_REAP

    monkeypatch.setattr(fastpath_settle, "reconcile_reaped", reconcile)
    ticks = iter([0.0, 9000.0, 10000.0])
    outcomes = fastpath_settle.reconcile_each(
        None, object(), ["a", "b", "c"], now=dt.datetime.now(dt.UTC), grace_seconds=300,
        deadline=10000.0, clock=lambda: next(ticks),
    )
    assert seen == ["a", "b"]
    assert outcomes == {"a": fastpath_settle.RECONCILED_REAP, "b": fastpath_settle.RECONCILED_REAP}


def test_full_page_of_pending_leased_rows_does_not_block_unleased_hold(fleet: _Fleet) -> None:
    """200 expired leased rows whose leases answer pending cannot starve one
    unleased expired hold; the drain ends the unleased hold and reads no lease."""
    store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    for i in range(200):
        _seed_raw_row(
            database,
            key.hash,
            index=i,
            expires_at=now - dt.timedelta(seconds=600 - i),
            leased=True,
        )
    unleased_answer = gateway._authorize_gateway_sync(
        _request(), _body(key.hash), _pilot(fastpath_pilot_enabled=False),
    )["data"]
    unleased = store.get_gateway_authorization(unleased_answer["authorization_id"])
    assert unleased is not None and unleased.fastpath_envelope is None
    _expire(database, unleased)
    fleet.answers["/v1/disposition"] = (200, {"Status": "pending"})

    drained = settle_outbox_drain.drain_settle_outbox(10, reap_snapshot_booking_enabled=True)
    assert drained["reaped"] == 1
    assert "/v1/disposition" not in fleet.paths()
    done = store.get_gateway_authorization(unleased.id)
    assert done is not None and done.settled
    assert len(store.expired_leased_authorizations(now=dt.datetime.now(dt.UTC), limit=200)) == 200


def test_full_page_of_unleased_holds_does_not_block_leased_pass(fleet: _Fleet) -> None:
    """200 older unleased expired holds cannot block the leased pass from
    recording one newer leased row on its first run."""
    store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    unleased_rids = [
        _seed_raw_row(
            database,
            key.hash,
            index=i,
            expires_at=now - dt.timedelta(seconds=600 - i),
            leased=False,
            credit_reserved_micro=10,
        )[1]
        for i in range(200)
    ]
    leased_aid, leased_rid = _seed_raw_row(
        database,
        key.hash,
        index=999,
        expires_at=now - dt.timedelta(seconds=1),
        leased=True,
    )
    fleet.answers["/v1/disposition"] = (200, {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True})

    settle_outbox_drain.reconcile_expired_leases(_pilot())
    finalized = store.get_gateway_authorization(leased_aid)
    assert finalized is not None and finalized.settled and finalized.finalization_outcome == "refunded"
    assert database.reservations[leased_rid]["settled"] is True
    assert all(not database.reservations[rid]["settled"] for rid in unleased_rids)


def test_leased_pass_takes_earliest_expiry_first_and_stops_at_budget(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The leased pass scans earliest expiry first, stops starting rows at its
    240 s budget on a fake clock, the scan's own time included, leaves unstarted
    rows untouched, and takes them first on the next pass."""
    caplog.set_level(logging.INFO)
    store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    by_rank: dict[int, tuple[str, str, dt.datetime]] = {}
    for rank in (3, 1, 4, 2):
        exp = now - dt.timedelta(seconds=100 * (5 - rank))
        aid, rid = _seed_raw_row(
            database, key.hash, index=rank, expires_at=exp, leased=True, envelope=f"env-{rank}",
        )
        by_rank[rank] = (aid, rid, exp)

    clock = {"now": 100.0}
    step = {"seconds": 100.0}
    asked: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content)["Envelope"])
        clock["now"] += step["seconds"]
        return httpx.Response(200, json={"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True})

    monkeypatch.setattr(
        gateway,
        "_fastpath_client",
        fd.FrontDoorClient(lambda _b: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0,
                           transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr(settle_outbox_drain, "_monotonic", lambda: clock["now"])
    scan = SpannerStore.expired_leased_authorizations
    limits: list[int] = []

    def slow_scan(self: Any, *, now: dt.datetime, limit: int) -> Any:
        limits.append(limit)
        rows = scan(self, now=now, limit=limit)
        clock["now"] += 60.0
        return rows

    monkeypatch.setattr(SpannerStore, "expired_leased_authorizations", slow_scan)

    # Pass 1: deadline = 100 + 240 = 340. The scan ends at 160; starts rank 1
    # (160 -> 260) and rank 2 (260 -> 360), stops.
    settle_outbox_drain.reconcile_expired_leases(_pilot())
    assert asked == ["env-1", "env-2"]
    assert database.reservations[by_rank[1][1]]["settled"] is True
    assert database.reservations[by_rank[2][1]]["settled"] is True
    for rank in (3, 4):
        assert database.reservations[by_rank[rank][1]]["settled"] is False
        assert database.reservations[by_rank[rank][1]]["expires_at"] == by_rank[rank][2]
    assert _reconcile_logs(caplog)[-1] == {"not_reached": 2, "refunded": 2, "released_hold_micro": 0}

    # Pass 2: remaining rows are first and both finish.
    asked.clear()
    step["seconds"] = 10.0
    settle_outbox_drain.reconcile_expired_leases(_pilot())
    assert asked == ["env-3", "env-4"]
    assert all(database.reservations[by_rank[r][1]]["settled"] is True for r in (3, 4))
    assert limits == [200, 200]
    assert _reconcile_logs(caplog)[-1] == {"refunded": 2, "released_hold_micro": 0}


def test_leased_pass_pushes_expiry_on_error_and_continues(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A row whose reconcile raises has its expiry pushed out by grace while the
    next row is still recorded; if the expiry push also raises, it is swallowed
    with a warning and the outcome stays error."""
    caplog.set_level(logging.INFO)
    store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    aid1, rid1 = _seed_raw_row(database, key.hash, index=1, expires_at=now - dt.timedelta(seconds=20), leased=True)
    aid2, rid2 = _seed_raw_row(database, key.hash, index=2, expires_at=now - dt.timedelta(seconds=10), leased=True)
    orig_finalize = SpannerStore.typed_finalize_leased_result

    def fail_first(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if authorization_id == aid1:
            raise RuntimeError("boom on row 1")
        return orig_finalize(self, authorization_id, *args, **kwargs)

    monkeypatch.setattr(SpannerStore, "typed_finalize_leased_result", fail_first)
    fleet.answers["/v1/disposition"] = (200, {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True})
    settings = _pilot(heartbeat_grace_seconds=300)
    before = dt.datetime.now(dt.UTC)
    settle_outbox_drain.reconcile_expired_leases(settings)

    assert database.reservations[rid1]["settled"] is False
    pushed = database.reservations[rid1]["expires_at"]
    assert pushed >= before + dt.timedelta(seconds=300)
    assert database.reservations[rid2]["settled"] is True
    assert _reconcile_logs(caplog)[-1] == {"error": 1, "refunded": 1, "released_hold_micro": 0}

    # If pushing expiry itself fails, outcome stays error and a warning is logged.
    caplog.clear()
    database.reservations[rid1]["expires_at"] = now - dt.timedelta(seconds=20)
    monkeypatch.setattr(
        SpannerStore,
        "extend_reservation_expiry",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("push failed")),
    )
    outcomes = fastpath_settle.reconcile_each(
        gateway._fastpath_client, store, [aid1], now=now, grace_seconds=300,
    )
    assert outcomes == {aid1: "error"}
    assert any(
        r.levelno == logging.WARNING and "fastpath leased reap expiry push failed" in r.getMessage()
        for r in caplog.records
    )


def test_a_row_that_fails_and_cannot_be_read_again_does_not_end_the_leased_pass(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A row whose reconcile raises and whose re-read raises too is an error
    with its expiry left alone, and the next row is still recorded."""
    caplog.set_level(logging.INFO)
    _store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    expires_at = now - dt.timedelta(seconds=20)
    aid1, rid1 = _seed_raw_row(database, key.hash, index=1, expires_at=expires_at, leased=True)
    _aid2, rid2 = _seed_raw_row(database, key.hash, index=2, expires_at=now - dt.timedelta(seconds=10), leased=True)
    finalize, read = SpannerStore.typed_finalize_leased_result, SpannerStore.get_gateway_authorization
    away: set[str] = set()

    def lost(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if authorization_id == aid1:
            away.add(aid1)
            raise RuntimeError("boom on row 1")
        return finalize(self, authorization_id, *args, **kwargs)

    def read_unless_away(self: Any, authorization_id: str) -> Any:
        if authorization_id in away:
            raise RuntimeError("store away")
        return read(self, authorization_id)

    monkeypatch.setattr(SpannerStore, "typed_finalize_leased_result", lost)
    monkeypatch.setattr(SpannerStore, "get_gateway_authorization", read_unless_away)
    fleet.answers["/v1/disposition"] = (200, {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True})
    settle_outbox_drain.reconcile_expired_leases(_pilot())

    assert away == {aid1}
    assert database.reservations[rid1]["settled"] is False
    assert database.reservations[rid1]["expires_at"] == expires_at
    assert database.reservations[rid2]["settled"] is True
    assert _reconcile_logs(caplog)[-1] == {"error": 1, "refunded": 1, "released_hold_micro": 0}
    assert any("fastpath leased reap re-read failed" in r.getMessage() for r in caplog.records)


def test_without_the_settle_outbox_a_settled_lease_row_pages_no_one(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The lease says settled and whether an intent waits cannot be read: it
    counts as waiting, so the row keeps its hold and nothing pages."""
    caplog.set_level(logging.INFO)
    _store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    _aid, rid = _seed_raw_row(database, key.hash, index=1, expires_at=now - dt.timedelta(seconds=10), leased=True)

    def away() -> Any:
        raise RuntimeError("no outbox")

    monkeypatch.setattr(settle_outbox_drain, "spanner_settle_outbox", away)
    fleet.answers["/v1/disposition"] = (
        200, {"Status": "settled", "Outcome": "settled", "Cost": 306, "CostKnown": True},
    )
    settle_outbox_drain.reconcile_expired_leases(_pilot())

    assert database.reservations[rid]["settled"] is False
    assert _reconcile_logs(caplog)[-1] == {"pending": 1, "released_hold_micro": 0}
    assert not [r for r in caplog.records if r.getMessage().startswith("fastpath.settled_without_intent ")]


@pytest.mark.parametrize(("unleased", "leased", "counts"), [
    (10, 10, ["20"]),
    (10, 9, []),
    (20, 0, ["20"]),
    (20, 5, ["25"]),
    (0, 20, ["20"]),
])
def test_one_ticks_unleased_and_leased_releases_share_the_burst_alert(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, unleased: int, leased: int, counts: list[str],
) -> None:
    """The route's reaper and the leased pass after it count toward one alert,
    sent once, with both passes' holds and amounts."""
    _store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    for kind, many in (("unleased", unleased), ("leased", leased)):
        for i in range(many):
            _seed_raw_row(database, key.hash, index=i, expires_at=now - dt.timedelta(seconds=100 - i),
                          leased=kind == "leased", credit_reserved_micro=7 if kind == "leased" else 5)
    fleet.answers["/v1/disposition"] = (200, {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True})
    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        settle_outbox_drain, "ops_alert",
        lambda message, *, fingerprint, tags: alerts.append((message, tags["reaped_count"])),
    )
    from trusted_router.main import create_app

    token = "internal-drain-route-token"  # noqa: S105 - test token.
    settings = _pilot(internal_gateway_token=token)
    with TestClient(create_app(settings, configure_store_arg=False, init_observability=False)) as client:
        answer = client.post("/v1/internal/gateway/settle-outbox/drain",
                             headers={"x-trustedrouter-internal-token": token})
    assert answer.status_code == 200 and answer.json()["reaped"] == unleased
    assert all(row["settled"] for row in database.reservations.values())
    assert [count for _message, count in alerts] == counts
    for message, count in alerts:
        assert f"count={count} " in message
        assert f"released_hold_micro={unleased * 5 + leased * 7} " in message
        assert message.endswith(" snapshot_bookings=0")


@pytest.mark.parametrize("why", ["running", "no store", "scan fails"])
def test_a_burst_is_told_when_the_leased_pass_cannot_run(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, why: str,
) -> None:
    from trusted_router import storage

    _seed()
    alerts: list[str] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda message, **_kwargs: alerts.append(message))
    if why == "running":
        monkeypatch.setattr(settle_outbox_drain, "_leased_reap_lock", threading.Lock())
        assert settle_outbox_drain._leased_reap_lock.acquire(blocking=False)
    elif why == "no store":
        monkeypatch.setattr(storage, "typed_billing_store", lambda: None)
    else:
        def scan_fails(*_args: Any, **_kwargs: Any) -> Any:
            raise DeadlineExceeded("scan")

        monkeypatch.setattr(SpannerStore, "expired_leased_authorizations", scan_fails)
    settle_outbox_drain.reconcile_expired_leases(
        _pilot(), unleased=ReapPassResult(count=21, snapshot_bookings=4, released_hold_micro=90))
    assert alerts == ["ALERT gateway reaper burst count=21 released_hold_micro=90 snapshot_bookings=4"]
    settle_outbox_drain.reconcile_expired_leases(_pilot(), unleased=ReapPassResult(count=19))
    assert len(alerts) == 1


def test_the_burst_alert_has_the_ticks_snapshot_bookings(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nineteen unleased streams booked at their last heartbeat and one leased
    hold released: twenty holds, nineteen of them booked."""
    monkeypatch.setattr(
        gateway, "drain_settle_outbox",
        lambda _limit, *, on_reaped, **_kwargs: on_reaped(
            ReapPassResult(count=19, snapshot_bookings=19, released_hold_micro=0)) or {"reaped": 19},
    )
    _store, database, key = _seed()
    _seed_raw_row(database, key.hash, index=0, expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=100),
                  leased=True, credit_reserved_micro=7)
    fleet.answers["/v1/disposition"] = (200, {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True})
    alerts: list[str] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda message, **_kwargs: alerts.append(message))
    from trusted_router.main import create_app

    token = "internal-drain-route-token"  # noqa: S105 - test token.
    with TestClient(create_app(_pilot(internal_gateway_token=token), configure_store_arg=False,
                               init_observability=False)) as client:
        assert client.post("/v1/internal/gateway/settle-outbox/drain",
                           headers={"x-trustedrouter-internal-token": token}).status_code == 200
    assert alerts == ["ALERT gateway reaper burst count=20 released_hold_micro=7 snapshot_bookings=19"]


def test_second_leased_pass_returns_at_once_while_first_runs(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Only one leased pass runs at a time per process; a second call while the
    first is blocked in the front door logs one INFO line and returns at once."""
    caplog.set_level(logging.INFO)
    store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    aid, _rid = _seed_raw_row(database, key.hash, index=1, expires_at=now - dt.timedelta(seconds=10), leased=True)
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def handle(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        entered.set()
        assert release.wait(timeout=HOLD)
        return httpx.Response(200, json={"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True})

    monkeypatch.setattr(
        gateway,
        "_fastpath_client",
        fd.FrontDoorClient(lambda _b: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0,
                           transport=httpx.MockTransport(handle)),
    )
    worker = threading.Thread(target=settle_outbox_drain.reconcile_expired_leases, args=(_pilot(),))
    worker.start()
    try:
        assert entered.wait(timeout=HANG_GUARD_SECONDS)
        settle_outbox_drain.reconcile_expired_leases(_pilot())
        skip_lines = [
            r for r in caplog.records
            if r.levelno == logging.INFO and "already running" in r.getMessage()
        ]
        assert len(skip_lines) == 1
        assert calls["n"] == 1
    finally:
        release.set()
        worker.join(timeout=HANG_GUARD_SECONDS)
    assert not worker.is_alive()
    finalized = store.get_gateway_authorization(aid)
    assert finalized is not None and finalized.settled


@pytest.mark.parametrize("failure", ["typed_store", "scan", "frontdoor", "disposition", "outbox", "ops_alert"])
def test_leased_pass_never_raises_on_failure(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str,
) -> None:
    """Any failure from the store, scan, front door, outbox or alert never
    raises or leaks the lock."""
    from trusted_router import storage as storage_mod

    caplog.set_level(logging.INFO)
    _store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    _seed_raw_row(database, key.hash, index=1, expires_at=now - dt.timedelta(seconds=10), leased=True)
    fleet.answers["/v1/disposition"] = (200, {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True})

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(f"boom:{failure}")

    if failure == "typed_store":
        monkeypatch.setattr(storage_mod, "typed_billing_store", boom)
    elif failure == "scan":
        monkeypatch.setattr(SpannerStore, "expired_leased_authorizations", boom)
    elif failure == "frontdoor":
        monkeypatch.setattr(gateway, "_fastpath_front_door", boom)
    elif failure == "disposition":
        monkeypatch.setattr(gateway, "_fastpath_front_door", lambda _s: SimpleNamespace(disposition=boom, names_every_row=False))
    elif failure == "outbox":
        monkeypatch.setattr(settle_outbox_drain, "spanner_settle_outbox", boom)
    else:
        monkeypatch.setattr(settle_outbox_drain, "_REAP_BURST_ALERT_THRESHOLD", 1)
        monkeypatch.setattr(settle_outbox_drain, "ops_alert", boom)

    settle_outbox_drain.reconcile_expired_leases(_pilot())
    if failure == "outbox":
        assert any("without the settle outbox" in r.getMessage() for r in caplog.records)
    else:
        assert any(
            r.levelno == logging.ERROR and r.exc_info is not None and f"boom:{failure}" in str(r.exc_info[1])
            for r in caplog.records
        )
    assert settle_outbox_drain._leased_reap_lock.acquire(blocking=False)
    settle_outbox_drain._leased_reap_lock.release()


def test_leased_pass_returns_at_once_for_non_typed_or_unready_store(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router import storage as storage_mod

    configure_store(InMemoryStore())
    settle_outbox_drain.reconcile_expired_leases(_pilot())

    called = {"frontdoor": 0}
    monkeypatch.setattr(
        gateway, "_fastpath_front_door", lambda _s: called.__setitem__("frontdoor", called["frontdoor"] + 1),
    )
    monkeypatch.setattr(storage_mod, "typed_billing_store", lambda: SimpleNamespace())
    settle_outbox_drain.reconcile_expired_leases(_pilot())
    assert called["frontdoor"] == 0


def test_leased_pass_counters_burst_alert_log_line_and_no_secrets(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Customer and synthetic refunds share the reaper's counters and burst
    alert threshold; snapshot reaps do not; logs omit workspace, key and
    envelope; NULL reserved columns count as 0."""
    caplog.set_level(logging.INFO)
    store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    for i in range(19):
        credit = None if i == 0 else (700 if i == 1 else (None if i == 2 else 0))
        key_res = 500 if i == 0 else (200 if i == 1 else (None if i == 2 else 0))
        _seed_raw_row(
            database,
            key.hash,
            index=i,
            expires_at=now - dt.timedelta(seconds=100 - i),
            leased=True,
            envelope=f"secret-env-cust-{i}",
            credit_reserved_micro=credit,
            key_reserved_micro=key_res,
        )
    _seed_raw_row(
        database,
        key.hash,
        index=19,
        expires_at=now - dt.timedelta(seconds=50),
        leased=True,
        envelope="secret-env-synth",
        tags={"purpose": "synthetic_monitoring"},
        credit_reserved_micro=0,
    )
    snap_aid, _snap_rid = _seed_raw_row(
        database,
        key.hash,
        index=20,
        expires_at=now - dt.timedelta(seconds=40),
        leased=True,
        envelope="secret-env-snap",
        credit_reserved_micro=999,
        started_at=now - dt.timedelta(minutes=5),
    )

    def handle(request: httpx.Request) -> httpx.Response:
        env = json.loads(request.content)["Envelope"]
        if env == "secret-env-snap":
            return httpx.Response(200, json=_reaped(55, ENDPOINT))
        return httpx.Response(200, json={"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True})

    monkeypatch.setattr(
        gateway,
        "_fastpath_client",
        fd.FrontDoorClient(lambda _b: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0,
                           transport=httpx.MockTransport(handle)),
    )
    alerts: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        settle_outbox_drain,
        "ops_alert",
        lambda message, *, fingerprint, tags: alerts.append((message, fingerprint, tags)),
    )

    # Confirm hold calculation handles NULL as 0 and picks the larger column.
    scanned = dict(store.expired_leased_authorizations(now=now, limit=200))
    assert scanned["gwa-bulk-l-0000"] == 500
    assert scanned["gwa-bulk-l-0001"] == 700
    assert scanned["gwa-bulk-l-0002"] == 0
    assert scanned[snap_aid] == 999

    settle_outbox_drain.reconcile_expired_leases(_pilot())

    assert sum("metric=gateway_hold_released_expired_total " in r.getMessage() for r in caplog.records) == 19
    assert sum("metric=gateway_hold_released_expired_synthetic_total " in r.getMessage() for r in caplog.records) == 1
    assert len(alerts) == 1
    message, fingerprint, tags = alerts[0]
    assert "count=20 " in message and "released_hold_micro=1200 " in message and "snapshot_bookings=0" in message
    assert fingerprint == ["gateway", "reaped-burst"] and tags == {"reaped_count": "20"}
    assert _reconcile_logs(caplog)[-1] == {
        "reaped_snapshot": 1,
        "refunded": 19,
        "refunded_synthetic": 1,
        "released_hold_micro": 1200,
    }
    drain_messages = [r.getMessage() for r in caplog.records if r.name == settle_outbox_drain.__name__]
    for secret in (WORKSPACE, key.hash, "secret-env-"):
        assert not any(secret in msg for msg in drain_messages), secret

    # Below the burst threshold (19 refunds plus 1 snapshot reap): no burst alert.
    alerts.clear()
    for i in range(19):
        _seed_raw_row(
            database, key.hash, index=100 + i, expires_at=now - dt.timedelta(seconds=100 - i),
            leased=True, envelope=f"secret-env-below-{i}",
        )
    _seed_raw_row(
        database, key.hash, index=119, expires_at=now - dt.timedelta(seconds=10),
        leased=True, envelope="secret-env-snap", started_at=now - dt.timedelta(minutes=5),
    )
    settle_outbox_drain.reconcile_expired_leases(_pilot())
    assert alerts == []


def test_drain_route_runs_leased_pass_after_response_and_not_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """The drain route sends its response before starting the leased pass in a
    worker thread, and does not start the pass when the drain raises."""
    from trusted_router.main import create_app

    token = "internal-drain-route-token"  # noqa: S105 - test token.
    settings = Settings(environment="test", service_surface="internal", internal_gateway_token=token)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    expected_body = {
        "claimed": 0,
        "outcomes": {},
        "recovered_micro": 0,
        "purged": 0,
        "reaped": 1,
        "deferred": 0,
    }
    events: list[str] = []
    seen_settings: list[Settings] = []
    pass_thread: list[threading.Thread] = []
    should_fail = {"flag": False}

    reaped = ReapPassResult(count=1, refunded=1)

    def fake_drain(*_args: Any, on_reaped: Callable[[ReapPassResult], object], **_kwargs: Any) -> dict[str, Any]:
        events.append("drain")
        if should_fail["flag"]:
            raise RuntimeError("drain boom")
        on_reaped(reaped)
        return dict(expected_body)

    def fake_pass(stg: Settings, *, unleased: ReapPassResult | None) -> None:
        assert unleased is reaped
        events.append("leased_pass")
        seen_settings.append(stg)
        pass_thread.append(threading.current_thread())

    monkeypatch.setattr(gateway, "drain_settle_outbox", fake_drain)
    monkeypatch.setattr(gateway, "reconcile_expired_leases", fake_pass)
    monkeypatch.setattr(gateway, "record_heartbeat", lambda *_args, **_kwargs: events.append("heartbeat"))

    async def invoke() -> tuple[int, bytes]:
        status = 0
        chunks: list[bytes] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
                events.append("response_start")
            elif message["type"] == "http.response.body":
                chunks.append(bytes(message.get("body", b"")))
                if not message.get("more_body", False):
                    events.append("response_body")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/internal/gateway/settle-outbox/drain",
            "raw_path": b"/v1/internal/gateway/settle-outbox/drain",
            "query_string": b"",
            "headers": [(b"x-trustedrouter-internal-token", token.encode("utf-8"))],
        }
        await app(scope, receive, send)
        return status, b"".join(chunks)

    main_thread = threading.current_thread()
    status, body = asyncio.run(invoke())
    assert status == 200
    assert json.loads(body) == expected_body
    assert events == ["drain", "heartbeat", "response_start", "response_body", "leased_pass"]
    assert seen_settings == [settings]
    assert pass_thread and pass_thread[0] is not main_thread

    events.clear()
    seen_settings.clear()
    should_fail["flag"] = True
    try:
        err_status, _err_body = asyncio.run(invoke())
        assert err_status == 500
    except RuntimeError as exc:
        assert "drain boom" in str(exc)
    assert "leased_pass" not in events
    assert seen_settings == []


def test_reaper_skips_envelope_without_lease_id_without_writing_and_warns(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A pre-backfill leased row with an envelope and no lease_id is returned as
    LEASED with zero writes, a warning naming the reservation id, and count 1."""
    caplog.set_level(logging.INFO)
    store, database, key = _seed()
    now = dt.datetime.now(dt.UTC)
    aid, rid = _seed_raw_row(
        database,
        key.hash,
        index=1,
        expires_at=now - dt.timedelta(seconds=30),
        leased=True,
        lease_id=None,
        envelope="sealed-no-lease-secret",
    )
    res_before = dict(database.reservations[rid])
    auth_before = dict(database.gateway_authorizations[aid])
    updates: list[str] = []
    orig_update = _FakeTransaction.execute_update

    def track_update(self: Any, sql: str, *args: Any, **kwargs: Any) -> int:
        updates.append(sql)
        return int(orig_update(self, sql, *args, **kwargs))

    monkeypatch.setattr(_FakeTransaction, "execute_update", track_update)
    result = store.reap_expired_reservations_result(now=now, limit=10, snapshot_booking_enabled=True)
    assert result.count == 0
    assert result.leased == 1
    assert result.outcome_counts[storage_gcp_authorize.SettleOutcome.LEASED] == 1
    assert updates == []
    assert database.reservations[rid] == res_before
    assert database.gateway_authorizations[aid] == auth_before
    assert store.expired_leased_authorizations(now=now, limit=10) == []
    warnings = [
        r.getMessage() for r in caplog.records
        if r.levelno == logging.WARNING and rid in r.getMessage()
    ]
    assert len(warnings) == 1
    for secret in (WORKSPACE, key.hash, "sealed-no-lease-secret"):
        assert secret not in warnings[0]


def test_our_monitors_leased_row_counts_apart(fleet: _Fleet, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    _plain_reap_pass(fleet, {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True},
                     tags={"purpose": "synthetic_monitoring"})
    lines = [r.getMessage() for r in caplog.records]
    assert not any("metric=gateway_hold_released_expired_total " in line for line in lines)
    assert sum("metric=gateway_hold_released_expired_synthetic_total " in line for line in lines) == 1


def test_a_charged_reap_of_a_row_no_heartbeat_reached_is_left_and_told(
    fleet: _Fleet, caplog: pytest.LogCaptureFixture,
) -> None:
    """No owner reaps a hold with no heartbeat at a charge, so the row has
    no snapshot to record it with: it is left pending and told, never
    refunded."""
    caplog.set_level(logging.INFO)
    store, database, authorization, drained = _plain_reap_pass(
        fleet, {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 40, "CostKnown": True, "SnapshotSeq": 1},
    )
    still = store.get_gateway_authorization(authorization.id)
    assert still is not None and not still.settled and drained["reaped"] == 0
    assert len([r for r in caplog.records if r.getMessage().startswith("fastpath leased reap without a snapshot ")
                and r.levelno == logging.ERROR]) == 1


def test_the_reconcile_writes_nothing_for_a_row_with_a_dead_intent(fleet: _Fleet) -> None:
    """A dead intent is a person's to resolve, and its charge may still be
    due: the reconcile leaves the row open, as the reaper leaves an unleased
    one, so neither row starts to expire."""
    store, database, key = _seed()
    authorized = _leased_stream(store, database, key)
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    database.settle_outbox[(authorization.id, "settle")] = {
        "authorization_id": authorization.id, "intent_kind": "settle", "status": "dead",
        "workspace_id": WORKSPACE, "actual_cost_micro": 9, "attempts": 9, "settle_origin": "typed",
        "created_at": "2026-10-01T00:00:00Z", "updated_at": "2026-10-01T00:00:00Z",
    }
    fleet.answers["/v1/disposition"] = (200, _reaped(55, authorized["endpoint_id"]))
    outcome = fastpath_settle.reconcile_reaped(gateway._fastpath_client, store, authorization.id,
                                               now=dt.datetime.now(dt.UTC), grace_seconds=300)
    assert outcome == fastpath_settle.RECONCILED_SKIPPED
    left = store.get_gateway_authorization(authorization.id)
    assert left is not None and not left.settled
    assert database.reservations[authorization.credit_reservation_id]["settled"] is False
    assert database.gateway_authorizations[authorization.id]["terminal_at"] is None
    assert database.reservations[authorization.credit_reservation_id]["terminal_at"] is None


@pytest.mark.parametrize("mark", [None, "settle"], ids=["unmarked", "marked"])
@pytest.mark.parametrize(
    ("disposition", "zero_reap"),
    [
        ({"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True}, False),
        (ZERO_REAP, True),
        ({"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True}, False),
    ],
    ids=["by_owner_released", "after_owner_gone_zero_reap", "after_lease_closed_refunded"],
)
def test_leased_not_streaming_hold_with_frozen_prices_ends_uncharged(
    fleet: _Fleet, mark: str | None, disposition: dict[str, Any], zero_reap: bool,
) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    row = database.gateway_authorizations[authorized["authorization_id"]]
    ep_obj = SimpleNamespace(
        id=authorized["endpoint_id"],
        provider=authorized["provider"],
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=2_000_000,
        request_price_microdollars=0,
    )
    frozen = canonical_pricing_snapshot(endpoint_pricing_document([ep_obj]))
    payload = json.loads(row["payload"])
    payload["stage_d_reason"] = NOT_STREAMING_SNAPSHOT_REASON
    payload["pricing_snapshot"] = frozen
    del payload["candidate_tariffs"]  # A row has it only without frozen prices.
    payload["heartbeat_seq"] = 0
    if mark is not None:
        payload["lease_mark"] = mark
    row["lease_id"] = LEASE_ID
    row["lease_mark"] = mark
    row["pricing_snapshot"] = frozen
    row["heartbeat_seq"] = 0
    row["payload"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    assert authorization.stage_d_reason == NOT_STREAMING_SNAPSHOT_REASON
    assert authorization.pricing_snapshot == frozen
    _expire(database, authorization)

    fleet.answers["/v1/disposition"] = (200, disposition)
    settle_outbox_drain.reconcile_expired_leases(_pilot())

    finalized = store.get_gateway_authorization(authorization.id)
    assert finalized is not None and finalized.settled
    assert finalized.finalization_outcome == "refunded"
    assert finalized.finalized_cost_microdollars == 0
    assert finalized.finalized_generation_id is None
    assert (finalized.zero_reap_at is not None) is zero_reap
    assert not _generations(database)
    assert _credit(database)["reserved"] == 0 and _credit(database)["total_usage"] == 0
    assert "/v1/refund" not in fleet.paths()
