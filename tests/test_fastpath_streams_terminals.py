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

import dataclasses
import datetime as dt
import json
import logging
from typing import Any

import httpx
import pytest

from tests.test_fastpath_pilot_route import (
    WORKSPACE,
    _body,
    _credit,
    _pilot,
    _request,
    _seed,
    _settle_body,
)
from trusted_router import storage_gcp_authorize, storage_gcp_io
from trusted_router.routes.internal import gateway
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.services import fastpath_settle, settle_outbox_drain
from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE
from trusted_router.storage_models import GatewayAuthorization, Generation
from trusted_router.types import UsageType

DOOR = "10.0.0.1:8080"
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
    assert result.count == 0 and result.leased == (authorization.id,)
    assert result.outcome_counts["leased"] == 1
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
    store, database, _key, authorization = _reap_pass(fleet, disposition)
    still = store.get_gateway_authorization(authorization.id)
    assert still is not None and not still.settled
    reservation = database.reservations[authorization.credit_reservation_id]
    assert not reservation["settled"]
    expires = reservation["expires_at"]
    expires = expires if isinstance(expires, dt.datetime) else dt.datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
    assert expires > dt.datetime.now(dt.UTC) + dt.timedelta(seconds=250)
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
        return True

    def typed_finalize_leased_result(self, *_args: Any, **_kwargs: Any) -> None:
        self.writes.append("finalize")


class _Disposing:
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


def test_a_row_its_time_cuts_off_is_deferred_without_an_error(caplog: pytest.LogCaptureFixture) -> None:
    """Every Spanner call of a row ends by the reconcile's deadline: a row cut
    off is deferred, logged as cut off and not as an error, and a row whose
    turn comes past it is not started."""
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    clock = {"now": 0.0}

    class _Slow(_ReconcileStore):
        def typed_finalize_leased_result(self, *_args: Any, **_kwargs: Any) -> None:
            clock["now"] = 2500.0
            raise RuntimeError("deadline exceeded")

    store = _Slow(dataclasses.replace(_authorization(snapshot=False), credit_reservation_id="r"))
    client = _Disposing(fd.Disposition(status="settled", outcome="released", cost=0, cost_known=True))
    outcomes = fastpath_settle.reconcile_each(
        client, store, ["gwa-1", "gwa-2"], now=dt.datetime.now(dt.UTC), grace_seconds=300,  # type: ignore[arg-type]
        deadline=2000.0, clock=lambda: clock["now"],
    )
    assert outcomes == {"gwa-1": fastpath_settle.RECONCILED_DEFERRED, "gwa-2": fastpath_settle.RECONCILED_DEFERRED}
    assert client.asked == 1
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r for r in caplog.records if r.getMessage().startswith("fastpath leased reap reconcile cut off ")]


@pytest.mark.parametrize("method", ["begin_transaction", "commit"])
def test_a_reset_by_spanners_transport_is_not_slept_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, method: str,
) -> None:
    """The Spanner client answers a reset of these calls with sleeps of its
    own that no deadline ends, unless the call has a cap: the row's calls
    have one, so the reset comes back at once, under a class the client does
    not retry, and the row is left to the next pass without an error."""
    from types import SimpleNamespace

    from google.api_core.exceptions import InternalServerError

    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    raised: list[type[BaseException]] = []

    def reset(**_kwargs: Any) -> None:
        raise InternalServerError("RST_STREAM closed stream")

    database: Any = SimpleNamespace(
        spanner_api=SimpleNamespace(**{method: reset}), run_in_transaction=lambda func, **_kwargs: func(),
    )
    storage_gcp_io.configure_spanner_rpc_deadlines(database)

    class _Reset(_ReconcileStore):
        def typed_finalize_leased_result(self, *_args: Any, **_kwargs: Any) -> None:
            try:
                getattr(database.spanner_api, method)()
            except InternalServerError as exc:
                raised.append(type(exc))
                raise

    def outcomes(**kwargs: Any) -> dict[str, str]:
        store = _Reset(dataclasses.replace(_authorization(snapshot=False), credit_reservation_id="r"))
        client = _Disposing(fd.Disposition(status="settled", outcome="released", cost=0, cost_known=True))
        return fastpath_settle.reconcile_each(
            client, store, ["gwa-1"], now=dt.datetime.now(dt.UTC), grace_seconds=300, **kwargs,  # type: ignore[arg-type]
        )

    assert outcomes(deadline=2000.0, clock=lambda: 0.0) == {"gwa-1": fastpath_settle.RECONCILED_DEFERRED}
    assert raised == [storage_gcp_io.SpannerTransportReset]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    # With no deadline the client's own retry is left to it.
    assert outcomes() == {"gwa-1": "error"}
    assert raised[1:] == [InternalServerError]


def test_a_rows_spanner_calls_share_the_reconciles_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deadline reaches the store as one absolute Spanner deadline, set
    once for the row: the first read, the intent read, the re-read, the
    records commit, the re-read after that commit fails, and the expiry
    write each end by it, however long each call before them took."""
    from types import SimpleNamespace


    clock = {"now": 5.0}
    fake_time = SimpleNamespace(monotonic=lambda: clock["now"])
    monkeypatch.setattr(fastpath_settle, "time", fake_time)
    monkeypatch.setattr(storage_gcp_io, "time", fake_time)
    seen: list[tuple[str, float | None, float | None]] = []

    def call(name: str) -> None:
        # Each Spanner call sees the deadline, then takes two seconds.
        seen.append((name, storage_gcp_io._SPANNER_RPC_DEADLINE.get(), storage_gcp_io.shared_rpc_budget_remaining()))
        clock["now"] += 2.0

    class _Watching(_ReconcileStore):
        def get_gateway_authorization(self, _authorization_id: str) -> GatewayAuthorization | None:
            call("read")
            return self.authorization

        def extend_reservation_expiry(self, *_args: Any) -> bool:
            call("extend")
            return True

        def typed_finalize_leased_result(self, *_args: Any, **_kwargs: Any) -> None:
            call("finalize")
            assert self.authorization is not None
            self.authorization = dataclasses.replace(self.authorization, settled=True)
            raise RuntimeError("row already settled")

    def has_intent(_authorization_id: str) -> bool:
        call("intent")
        return False

    def reconcile(store: _Watching, answer: fd.Disposition, **kwargs: Any) -> dict[str, str]:
        return fastpath_settle.reconcile_each(
            _Disposing(answer), store, ["gwa-1"], now=dt.datetime.now(dt.UTC),  # type: ignore[arg-type]
            grace_seconds=300, has_intent=has_intent, clock=lambda: clock["now"], **kwargs,
        )

    # A settle the lease booked with no intent: the read, the intent read,
    # the re-read and the expiry write.
    store = _Watching(dataclasses.replace(_authorization(), credit_reservation_id="r"))
    settled = fd.Disposition(status="settled", outcome="settled", cost=306, cost_known=True)
    outcomes = reconcile(store, settled, deadline=20.0)
    assert outcomes == {"gwa-1": fastpath_settle.RECONCILED_SETTLED_WITHOUT_INTENT}
    assert seen == [("read", 20.0, 15.0), ("intent", 20.0, 13.0), ("read", 20.0, 11.0), ("extend", 20.0, 9.0)]
    # A reap's records commit lost to a settle: the read, the commit, and
    # the re-read that finds the row settled.
    seen.clear()
    clock["now"] = 5.0
    store = _Watching(dataclasses.replace(_authorization(), credit_reservation_id="r"))
    reaped = fd.Disposition(
        status="settled", outcome="reaped_snapshot", cost=40, cost_known=True,
        snapshot_seq=1, snapshot=fd.ReapSnapshot(counts=dict(USAGE), endpoint=ENDPOINT, charge=40),
    )
    outcomes = reconcile(store, reaped, deadline=20.0)
    assert outcomes == {"gwa-1": fastpath_settle.RECONCILED_SKIPPED}
    assert seen == [("read", 20.0, 15.0), ("finalize", 20.0, 13.0), ("read", 20.0, 11.0)]
    # With no deadline here, none is set there.
    seen.clear()
    store = _Watching(dataclasses.replace(_authorization(), credit_reservation_id="r"))
    reconcile(store, fd.Disposition(status="pending", outcome="", cost=0, cost_known=False))
    assert seen[0] == ("read", None, None)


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
    """A leased row no heartbeat reached, expired, through a drain pass whose
    front door answers its disposition."""
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    if tags is not None:
        row = database.gateway_authorizations[authorized["authorization_id"]]
        payload = json.loads(row["payload"])
        payload["tags"] = tags
        row["payload"] = json.dumps(payload)
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.started_at is None
    now = _expire(database, authorization)
    result = store.reap_expired_reservations_result(now=now, limit=10, snapshot_booking_enabled=True)
    assert result.count == 0 and result.leased == (authorization.id,)
    assert "/v1/disposition" not in fleet.paths()
    # The pass moved the row's expiry up to itself, so the next scan is not led by it.
    assert database.reservations[authorization.credit_reservation_id]["expires_at"] == now
    _expire(database, authorization)
    fleet.answers["/v1/disposition"] = (200, disposition)
    return store, database, authorization, settle_outbox_drain.drain_settle_outbox(10)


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
    """The reaper asks the lease about a leased row no heartbeat reached too,
    and records the uncharged end the lease made of it: a refund, counted
    as the reaper's own refunds are, its rows' retention started."""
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
    assert drained["reaped"] == 1
    lines = [r.getMessage() for r in caplog.records]
    assert sum("metric=gateway_hold_released_expired_total " in line for line in lines) == 1
    assert any(line.startswith("gateway.reaped count=1 ") and " refunded=1 " in line for line in lines)


def test_the_drain_defers_what_its_budget_does_not_reach(fleet: _Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the reads' budget a leased row is left unsettled, its expiry at
    the reaper's pass, for the next one, and its lease is not asked."""
    monkeypatch.setattr(settle_outbox_drain, "_RECONCILE_BUDGET_SECONDS", -1.0)
    before = dt.datetime.now(dt.UTC)
    store, database, authorization, drained = _plain_reap_pass(
        fleet, {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True},
    )
    after = dt.datetime.now(dt.UTC)
    still = store.get_gateway_authorization(authorization.id)
    assert still is not None and not still.settled and drained["reaped"] == 0
    assert "/v1/disposition" not in fleet.paths()
    expires_at = database.reservations[authorization.credit_reservation_id]["expires_at"]
    assert before <= expires_at <= after


def _expired_plain(store: Any, database: Any, key: Any) -> GatewayAuthorization:
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.started_at is None
    _expire(database, authorization)
    return authorization


def test_a_lease_ended_row_counts_as_the_reaper_counted_it(fleet: _Fleet) -> None:
    """Plain and heartbeated leased rows ended uncharged (zero reaps) both count
    as released holds and refunds, contribute their holds, cohorts and started
    markers, and leave leased; a heartbeated row ended by a snapshot reap still
    counts among the leased rows only."""
    store, database, key = _seed()
    plain = _expired_plain(store, database, key)
    stream = store.get_gateway_authorization(_leased_stream(store, database, key)["authorization_id"])
    assert stream is not None and stream.started_at is not None
    _expire(database, stream)
    plain_res = database.reservations[plain.credit_reservation_id]
    stream_res = database.reservations[stream.credit_reservation_id]
    assert int(plain_res["credit_reserved_micro"] or 0) == int(stream_res["credit_reserved_micro"] or 0) == 0
    assert int(plain_res["key_reserved_micro"] or 0) == int(stream_res["key_reserved_micro"] or 0) == 0
    plain_res["credit_reserved_micro"] = 120
    stream_res["credit_reserved_micro"] = 280
    fleet.answers["/v1/disposition"] = (200, ZERO_REAP)
    result = settle_outbox_drain._reap(reap_snapshot_booking_enabled=True)
    assert result.count == 2 and result.refunded == 2 and result.synthetic_refunded == 0
    assert result.released_hold_micro == 400
    assert result.started_markers == 1 and result.started_marker_share == 0.5
    assert result.out_of_cohort == int(plain.pricing_snapshot is None) + int(stream.pricing_snapshot is None)
    assert settle_outbox_drain._released_at_expiry(result) == {
        settle_outbox_drain._RELEASED_EXPIRED_METRIC: 2,
        settle_outbox_drain._RELEASED_EXPIRED_SYNTHETIC_METRIC: 0,
    }
    assert result.leased == () and result.leased_rows == ()
    assert result.outcome_counts["leased"] == 0 and result.outcome_counts["refunded"] == 2
    for authorization in (plain, stream):
        finalized = store.get_gateway_authorization(authorization.id)
        assert finalized is not None and finalized.finalization_outcome == "refunded"
        assert finalized.zero_reap_at is not None

    snapshot_auth = _leased_stream(store, database, key)
    snapshot = store.get_gateway_authorization(snapshot_auth["authorization_id"])
    assert snapshot is not None
    _expire(database, snapshot)
    database.reservations[snapshot.credit_reservation_id]["credit_reserved_micro"] = 350
    fleet.answers["/v1/disposition"] = (200, _reaped(55, snapshot_auth["endpoint_id"]))
    snap_result = settle_outbox_drain._reap(reap_snapshot_booking_enabled=True)
    assert snap_result.count == 0 and snap_result.refunded == 0 and snap_result.started_markers == 0
    assert snap_result.released_hold_micro == 0 and snap_result.snapshot_bookings == 0
    assert settle_outbox_drain._released_at_expiry(snap_result) == {
        settle_outbox_drain._RELEASED_EXPIRED_METRIC: 0,
        settle_outbox_drain._RELEASED_EXPIRED_SYNTHETIC_METRIC: 0,
    }
    assert snap_result.leased == (snapshot.id,)
    assert [row.authorization_id for row in snap_result.leased_rows] == [snapshot.id]
    assert snap_result.leased_rows[0].released_hold_micro == 350
    assert snap_result.outcome_counts["leased"] == 1 and snap_result.outcome_counts["refunded"] == 0
    _assert_reaped(store, database, key, snapshot.id, 55)


def test_a_leased_row_the_reaper_handed_on_does_not_lead_its_next_scan(fleet: _Fleet) -> None:
    """Whether or not the reconcile reaches it, a leased row the reaper
    found queues behind every hold that expired before its pass, so leased
    rows cannot fill the scan's limit pass after pass ahead of every other
    expired hold: each pass takes the next in turn."""
    store, database, key = _seed()
    older = _expired_plain(store, database, key)
    newer = _expired_plain(store, database, key)
    database.reservations[older.credit_reservation_id]["expires_at"] -= dt.timedelta(seconds=60)
    now = dt.datetime.now(dt.UTC)

    def scan(at: dt.datetime) -> tuple[str, ...]:
        return store.reap_expired_reservations_result(now=at, limit=1, snapshot_booking_enabled=True).leased

    second = dt.timedelta(seconds=1)
    assert scan(now) == (older.id,)
    # The next pass, however soon, finds the other row, and the one after it
    # the first again: a row no reconcile reached is due at once.
    assert scan(now + second) == (newer.id,)
    assert scan(now + 2 * second) == (older.id,)
    assert scan(now + 3 * second) == (newer.id,)
    assert "/v1/disposition" not in fleet.paths()


def test_the_rows_are_read_in_a_shuffled_order_within_the_drains_time(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch,
) -> None:

    store, database, key = _seed()
    envelopes: dict[str, str] = {}
    for n in range(3):
        fleet.answers["/v1/authorize"] = (200, {**ADMIT, "Envelope": f"sealed-{n}"})
        envelopes[_expired_plain(store, database, key).id] = f"sealed-{n}"
    ids = list(envelopes)
    clock = {"now": 1000.0}
    taken: list[str] = []
    seen: dict[str, Any] = {}
    orig_finalize = storage_gcp_authorize._finalize_reaped_reservation_atomic
    orig_reconcile = fastpath_settle.reconcile_each

    def track_finalize(*args: Any, **kwargs: Any) -> Any:
        res = orig_finalize(*args, **kwargs)
        if res.authorization_id:
            taken.append(res.authorization_id)
        clock["now"] += 10.0
        return res

    def track_reconcile(client: Any, s: Any, order: list[str], **kwargs: Any) -> dict[str, str]:
        seen["order"], seen["deadline"] = list(order), kwargs["deadline"]
        return orig_reconcile(client, s, order, **kwargs)

    monkeypatch.setattr(storage_gcp_authorize, "_finalize_reaped_reservation_atomic", track_finalize)
    monkeypatch.setattr(fastpath_settle, "reconcile_each", track_reconcile)
    monkeypatch.setattr(settle_outbox_drain, "_shuffle", lambda order: order.reverse())
    monkeypatch.setattr(settle_outbox_drain, "_monotonic", lambda: clock["now"])
    fleet.answers["/v1/disposition"] = (200, {"Status": "pending"})

    settle_outbox_drain.drain_settle_outbox(10, reap_snapshot_booking_enabled=True)
    assert sorted(taken) == sorted(ids)
    assert seen["order"] == list(reversed(taken))
    asked = [body["Envelope"] for path, body in fleet.seen if path == "/v1/disposition"]
    assert asked == [envelopes[authorization_id] for authorization_id in seen["order"]]
    assert seen["deadline"] == 1000.0 + settle_outbox_drain._RECONCILE_BUDGET_SECONDS


def test_the_lease_reads_leave_the_request_room_for_its_heartbeat() -> None:
    """The route records the drain's heartbeat before it answers, in a
    transaction with its own budget, and a lease read begun in time has its
    own timeout: together they end inside the 300 s request."""
    read = _pilot().fastpath_front_door_timeout_seconds
    assert settle_outbox_drain._RECONCILE_BUDGET_SECONDS + read + storage_gcp_io.TXN_BUDGET_SECONDS < 300.0


def test_a_late_pass_reaps_its_holds_and_asks_no_lease_past_its_time(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reaper's own pass has no limit of its own, however late it starts; the
    lease reads after it stop inside the request's time, and a row they do not
    reach is the next pass's, whenever that is."""
    from types import SimpleNamespace

    store, database, key = _seed()
    rows = [_expired_plain(store, database, key) for _ in range(3)]
    answered = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot(fastpath_pilot_enabled=False))
    unleased = store.get_gateway_authorization(answered["data"]["authorization_id"])
    assert unleased is not None and unleased.fastpath_envelope is None
    _expire(database, unleased)
    clock = {"now": 1000.0}
    claim = settle_outbox_drain.SpannerSettleOutbox.claim

    def drain(reaper_at: float) -> int:
        """One pass begun at 1000 whose claim ends at `reaper_at`: the rows it reaped."""
        def slow_claim(self: Any, **kwargs: Any) -> Any:
            clock["now"] = reaper_at
            return claim(self, **kwargs)

        clock["now"] = 1000.0
        monkeypatch.setattr(settle_outbox_drain.SpannerSettleOutbox, "claim", slow_claim)
        return int(settle_outbox_drain.drain_settle_outbox(10, reap_snapshot_booking_enabled=True)["reaped"])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/disposition":
            clock["now"] += 10.0
        return httpx.Response(200, json={"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True})

    monkeypatch.setattr(
        gateway, "_fastpath_client",
        fd.FrontDoorClient(lambda _b: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0,
                           transport=httpx.MockTransport(answer)),
    )
    # The drain, the reconcile and the Spanner deadlines run on one clock.
    fake_time = SimpleNamespace(monotonic=lambda: clock["now"], sleep=lambda _seconds: None)
    monkeypatch.setattr(settle_outbox_drain, "_monotonic", fake_time.monotonic)
    monkeypatch.setattr(fastpath_settle, "time", fake_time)
    monkeypatch.setattr(storage_gcp_io, "time", fake_time)

    def settled() -> list[bool]:
        found = [store.get_gateway_authorization(row.id) for row in (*rows, unleased)]
        assert all(found)
        return [row.settled for row in found if row is not None]

    # Past the lease reads' time before they start: only the hold of no lease.
    assert drain(reaper_at=1275.0) == 1
    assert settled() == [False, False, False, True]
    # 15 s left of it: one row is read and recorded in 10 s, the next is cut
    # off in its records commit, and the third is not started.
    assert drain(reaper_at=1260.0) == 1
    assert sum(settled()) == 2
    # What either pass left, the next one takes.
    assert drain(reaper_at=1000.0) == 2
    assert settled() == [True] * 4


def test_rows_past_the_deadline_are_deferred(monkeypatch: pytest.MonkeyPatch) -> None:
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
    assert outcomes == {"a": fastpath_settle.RECONCILED_REAP, "b": fastpath_settle.RECONCILED_REAP,
                        "c": fastpath_settle.RECONCILED_DEFERRED}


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


def test_a_leased_row_with_an_intent_outstanding_keeps_it_from_retention(fleet: _Fleet) -> None:
    """The reconcile's retention is guarded as an intent's resolution is: a
    dead intent of the row's keeps both rows from expiring."""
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
    assert outcome == fastpath_settle.RECONCILED_REAP
    assert database.gateway_authorizations[authorization.id]["terminal_at"] is None
    assert database.reservations[authorization.credit_reservation_id]["terminal_at"] is None
