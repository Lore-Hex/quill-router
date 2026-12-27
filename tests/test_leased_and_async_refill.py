"""Auto-refill after a settle the fast path or the async wire took.

Today's settle checks its workspace's auto-refill once its charge is booked,
right after the answer (routes/internal/gateway._schedule_auto_refill). A
leased settle (the lease's auditor books it after its owner decides it, or
the settle drain resolves it) and an async settle (the settle drain books
it) answered before their booking, so neither ever refilled.

The settle path now notes them in memory (services/refill_followups), and a
pass waits for evidence of each booking: the authorization reads settled
with a charge, and for a leased one the front door's disposition says the
auditor stored the winner. Then the workspace gets one check, with the
newest booked settle's key."""

from __future__ import annotations

import copy
import datetime as dt
import logging
import threading
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests import test_async_settle_handler as async_tests
from tests import test_settle_drain_worker as worker_tests
from tests import test_settle_outbox_drain as drain_tests
from tests.drain_pass_clock import injected_pass_time
from tests.test_async_settle_handler import call, prepare
from tests.test_fastpath_frontdoor import _Door
from tests.test_fastpath_lease_headroom_503 import _seed_leases
from tests.test_fastpath_pilot_route import (
    MODEL,
    WORKSPACE,
    _body,
    _pending_intents,
    _pilot,
    _request,
    _seed,
    _settle_body,
)
from tests.test_fastpath_pilot_route import door as door  # noqa: F401 - the fixture
from tests.test_settle_outbox_drain import fake_store as fake_store  # noqa: F401 - the fixture
from trusted_router import storage, typed_balance
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.internal import gateway
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import async_settle_memory as memory
from trusted_router.services import auto_refill, fastpath_settle, refill_followups
from trusted_router.services import auto_refill_outbox_drain as auto_refill_drain
from trusted_router.services import fastpath_frontdoor as frontdoor
from trusted_router.services import settle_outbox_drain as drain_mod
from trusted_router.services import settle_outbox_worker as worker
from trusted_router.services.refill_followups import (
    AUTHORIZATION_READS,
    CHARGE_RETRY_SECONDS,
    CHECK_READS,
    DISPOSITION_READS,
    SETTING_READS,
    SETTING_TTL_SECONDS,
    SHARE_PER_PASS,
    UNBOOKED_GIVE_UP_SECONDS,
    UNBOOKED_POLL_SECONDS,
    RefillFollowUps,
)
from trusted_router.services.settle_outbox_apply import ApplyOutcome
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_gcp_request_records import AuthorizationDataError
from trusted_router.storage_gcp_settle_outbox import ENQ_LEASED, SpannerSettleOutbox
from trusted_router.storage_models import CreditAccount, GatewayAuthorization, SettleOutboxRow
from trusted_router.typed_balance import refill_balance
from trusted_router.types import UsageType

env = async_tests.env

THRESHOLD = 10_000_000
# Only ever compared with "": no request leaves the test.
STRIPE_TEST_KEY = "sk_test_followups"  # noqa: S105 - not a credential
CHARGED = auto_refill.AutoRefillOutcome(fired=True, reason="charged")
RETRYABLE = auto_refill.AutoRefillOutcome(fired=False, reason="pending", retryable=True)
SPENT = auto_refill.AutoRefillOutcome(fired=False, reason="already_attempted")
FIRST_POLL = UNBOOKED_POLL_SECONDS[0]


def _key(authorization_id: str) -> str:
    return auto_refill.settlement_auto_refill_idempotency_key(authorization_id)


def _account(*, enabled: bool = True, amount: int = 20_000_000, workspace_id: str = WORKSPACE) -> CreditAccount:
    return CreditAccount(
        workspace_id=workspace_id, auto_refill_enabled=enabled,
        auto_refill_threshold_microdollars=THRESHOLD, auto_refill_amount_microdollars=amount,
    )


def _authorization(**changes: Any) -> GatewayAuthorization:
    base = GatewayAuthorization(
        id="auth-refill", workspace_id=WORKSPACE, key_hash="k", model_id=MODEL, provider="anthropic",
        usage_type=UsageType.CREDITS, estimated_microdollars=306,
    )
    return replace(base, **changes)


def _charged(authorization_id: str = "auth-refill", **changes: Any) -> GatewayAuthorization:
    return _authorization(
        id=authorization_id, settled=True, finalization_outcome="settled", finalized_cost_microdollars=306,
        **changes,
    )


def _leased_charged(authorization_id: str = "auth-refill", **changes: Any) -> GatewayAuthorization:
    """A leased authorization its owner decided at a charge: settled in
    Python's row, its booking still the auditor's."""
    return _charged(authorization_id, fastpath_envelope=f"env-{authorization_id}", **changes)


def _disposition(outcome: str = "settled", *, status: str = frontdoor.SETTLED, cost: int = 306) -> frontdoor.Disposition:
    return frontdoor.Disposition(status=status, outcome=outcome, cost=cost, cost_known=True)


PENDING = frontdoor.Disposition(status=frontdoor.PENDING, outcome="", cost=0, cost_known=False)


# The pass (services/refill_followups.RefillFollowUps), over a store, a front
# door and a clock of its own.


class World:
    """The store and front door the pass reads, its clock, and the charges
    it asks for."""

    def __init__(self) -> None:
        self.clock = 1_000.0
        self.accounts: dict[str, CreditAccount] = {WORKSPACE: _account()}
        self.authorizations: dict[str, GatewayAuthorization | AuthorizationDataError] = {}
        # A leased authorization's disposition by envelope (pending when
        # absent); an exception is raised.
        self.dispositions: dict[str, Any] = {}
        self.served = True
        self.reads: list[tuple[str, str]] = []
        self.charges: list[tuple[str, str | None]] = []
        # "account", "authorization", or "account:<workspace>".
        self.failing: set[str] = set()
        self.outcome = CHARGED
        # A check's answer by its key, ahead of outcome; an exception is raised.
        self.answers: dict[str, Any] = {}
        self.during_read: Any = None
        self.during_account: Any = None
        self.follow_ups = RefillFollowUps(clock=lambda: self.clock)
        self.follow_ups.enable()

    def get_credit_account(self, workspace_id: str) -> CreditAccount | None:
        self.reads.append(("account", workspace_id))
        if self.during_account is not None:
            self.during_account()
        if "account" in self.failing or f"account:{workspace_id}" in self.failing:
            raise RuntimeError("store unavailable")
        return self.accounts.get(workspace_id)

    def get_gateway_authorization(self, authorization_id: str) -> GatewayAuthorization | None:
        self.reads.append(("authorization", authorization_id))
        if self.during_read is not None:
            self.during_read()
        if "authorization" in self.failing:
            raise RuntimeError("store unavailable")
        found = self.authorizations.get(authorization_id)
        if isinstance(found, AuthorizationDataError):
            raise found
        return found

    names_every_row = False

    def disposition(self, *, envelope: str, row: Any = None) -> frontdoor.Disposition:
        assert row is None, "no row here is marked"
        self.reads.append(("disposition", envelope))
        answer = self.dispositions.get(envelope, PENDING)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def front_door(self, _settings: Any) -> World | None:
        return self if self.served else None

    def charge(self, workspace_id: str, *, settings: Any, idempotency_key: str | None = None) -> Any:
        self.charges.append((workspace_id, idempotency_key))
        answer = self.answers.get(idempotency_key or "", self.outcome)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def run(self, *, errors: int = 0) -> refill_followups.PassResult:
        """One pass; it must count exactly ``errors`` failures, so a fault the
        pass swallows (it logs and goes on) still fails the test."""
        result = self.follow_ups.run_pass(Settings(environment="test"))
        assert result.errors == errors, result
        return result

    def count(self, kind: str, key: str) -> int:
        return self.reads.count((kind, key))

    def booked(self, workspace_id: str = WORKSPACE) -> list[str]:
        followed = self.follow_ups._work.get(workspace_id)
        return [] if followed is None else list(followed.booked)

    def unbooked(self, workspace_id: str = WORKSPACE) -> list[str]:
        followed = self.follow_ups._work.get(workspace_id)
        return [] if followed is None else list(followed.unbooked)

    def keys(self) -> list[str | None]:
        return [key for _workspace, key in self.charges]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    state = World()
    monkeypatch.setattr(storage, "STORE", state)
    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", state.charge)
    monkeypatch.setattr(gateway, "_fastpath_front_door", state.front_door)
    # The settle path's notes reach this world's follow-ups.
    monkeypatch.setattr(refill_followups, "FOLLOW_UPS", state.follow_ups)
    return state


def test_a_note_does_nothing_where_no_pass_runs() -> None:
    follow_ups = RefillFollowUps()
    follow_ups.note(WORKSPACE, "auth-refill")
    follow_ups.note_unplaced("auth-refill")
    assert follow_ups.pending() == 0 and follow_ups._work == {} and follow_ups._unplaced == {}


def test_a_settle_is_checked_once_its_authorization_reads_settled(
    world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    # Nothing is read before the first wait.
    assert world.run().reads_used == 0 and world.reads == []
    world.clock += FIRST_POLL
    with caplog.at_level(logging.INFO):
        result = world.run()
    assert world.reads == [("account", WORKSPACE), ("authorization", "auth-refill")]
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]
    assert (result.reads_used, result.checks, result.charges) == (SETTING_READS + AUTHORIZATION_READS + CHECK_READS, 1, 1)
    assert world.follow_ups.pending() == 0 and world.follow_ups._work == {}
    assert "auto_refill.follow_up_checked authorization_id=auth-refill reason=charged" in caplog.text


def test_a_settle_not_yet_settled_is_read_on_its_backoff(world: World) -> None:
    world.authorizations["auth-refill"] = _authorization(settled=False)
    world.follow_ups.note(WORKSPACE, "auth-refill")
    for wait in (*UNBOOKED_POLL_SECONDS, UNBOOKED_POLL_SECONDS[-1]):
        reads = world.count("authorization", "auth-refill")
        world.clock += wait - 1
        world.run()
        assert world.count("authorization", "auth-refill") == reads
        world.clock += 1
        world.run()
        assert world.count("authorization", "auth-refill") == reads + 1
    assert world.charges == [] and world.unbooked() == ["auth-refill"]
    world.authorizations["auth-refill"] = _charged()
    world.clock += UNBOOKED_POLL_SECONDS[-1]
    world.run()
    assert world.keys() == [_key("auth-refill")]


@pytest.mark.parametrize("waiting", ["unsettled", "pending", "unread"])
def test_a_settle_never_booked_stops_waiting(world: World, caplog: pytest.LogCaptureFixture, waiting: str) -> None:
    for authorization_id in ("auth-refill", "auth-younger"):
        if waiting == "unsettled":
            world.authorizations[authorization_id] = _authorization(id=authorization_id, settled=False)
        else:
            world.authorizations[authorization_id] = _leased_charged(authorization_id)
    world.failing = {"authorization"} if waiting == "unread" else set()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += 1
    world.follow_ups.note(WORKSPACE, "auth-younger")
    # Four hours after the first note, to the second: the younger stays.
    world.clock = 1_000.0 + UNBOOKED_GIVE_UP_SECONDS
    with caplog.at_level(logging.WARNING):
        assert world.run(errors=2 if waiting == "unread" else 0).dropped == 1
    assert world.unbooked() == ["auth-younger"] and world.charges == []
    assert "auto_refill.follow_up_gave_up authorization_id=auth-refill" in caplog.text


@pytest.mark.parametrize("authorization", [
    None,
    _authorization(settled=True, finalization_outcome="refunded", finalized_cost_microdollars=306),
    _authorization(settled=True, finalization_outcome="settled", finalized_cost_microdollars=0),
    _authorization(settled=True, finalization_outcome="settled", finalized_cost_microdollars=None),
    _authorization(settled=True, finalization_outcome="refunded", fastpath_envelope="env-auth-refill"),
])
def test_a_settle_that_ended_uncharged_is_dropped(world: World, authorization: Any) -> None:
    if authorization is not None:
        world.authorizations["auth-refill"] = authorization
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    assert world.run().dropped == 1
    assert world.charges == [] and world.follow_ups.pending() == 0
    assert ("disposition", "env-auth-refill") not in world.reads


@pytest.mark.parametrize(("authorization", "uncharged"), [
    (_authorization(settled=False, finalization_outcome="refunded"), False),
    (_authorization(settled=True, finalization_outcome="refunded", finalized_cost_microdollars=306), True),
    (_authorization(settled=True, finalization_outcome="settled", finalized_cost_microdollars=0), True),
    (_authorization(settled=True, finalization_outcome="settled", finalized_cost_microdollars=1), False),
])
def test_settled_without_charge(authorization: GatewayAuthorization, uncharged: bool) -> None:
    assert refill_followups.settled_without_charge(authorization) is uncharged


# A leased settle: its booking is the auditor's.


def test_a_leased_settle_is_checked_only_once_its_auditor_has_booked_it(world: World) -> None:
    """Round 4: the lease's owner may decide a charge past what the lease
    holds and store that shortfall after it answers, so the authorization
    reads settled while nothing on the credit rows bounds the charge. No
    check is made until the disposition says the auditor stored the
    winner."""
    world.authorizations["auth-refill"] = _leased_charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    result = world.run()
    assert result.reads_used == SETTING_READS + AUTHORIZATION_READS + DISPOSITION_READS
    assert world.count("disposition", "env-auth-refill") == 1
    assert world.charges == [] and world.unbooked() == ["auth-refill"]
    world.dispositions["env-auth-refill"] = _disposition("settled")
    world.clock += UNBOOKED_POLL_SECONDS[1]
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]
    assert world.follow_ups.pending() == 0


@pytest.mark.parametrize(("answer", "verdict"), [
    (_disposition("settled"), "booked"),
    (_disposition("reaped_snapshot"), "booked"),
    (_disposition("refunded", cost=0), "dropped"),
    (_disposition("released", cost=0), "dropped"),
    (PENDING, "waits"),
    (_disposition("settled", status="failed"), "waits"),
    (_disposition("settled", status="invalid"), "waits"),
])
def test_a_leased_settle_by_its_disposition(world: World, answer: frontdoor.Disposition, verdict: str) -> None:
    world.authorizations["auth-refill"] = _leased_charged()
    world.dispositions["env-auth-refill"] = answer
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    result = world.run()
    assert world.keys() == ([_key("auth-refill")] if verdict == "booked" else [])
    assert result.dropped == (verdict == "dropped")
    assert world.unbooked() == (["auth-refill"] if verdict == "waits" else [])


@pytest.mark.parametrize("served", [True, False])
def test_a_leased_settle_whose_disposition_is_unanswered_waits(
    world: World, caplog: pytest.LogCaptureFixture, served: bool,
) -> None:
    world.served = served
    world.authorizations["auth-refill"] = _leased_charged()
    world.dispositions["env-auth-refill"] = frontdoor.FrontDoorUnavailable("/v1/disposition")
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    why = "/v1/disposition" if served else "no front door"
    assert f"auto_refill.disposition_unread authorization_id=auth-refill why={why}" in caplog.text
    assert world.unbooked() == ["auth-refill"] and world.charges == []
    world.served = True
    world.dispositions["env-auth-refill"] = _disposition()
    world.clock += UNBOOKED_POLL_SECONDS[1]
    world.run()
    assert world.keys() == [_key("auth-refill")]


def test_a_leased_settle_left_to_the_drain_is_checked_once_booked(world: World) -> None:
    """Round 4: a leased settle the front door did not decide (recorded,
    records failed, a drain holding the row) is noted by the request and
    waits for the drain, then for the auditor."""
    world.authorizations["auth-refill"] = _authorization(settled=False, fastpath_envelope="env-auth-refill")
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    world.run()
    assert world.count("disposition", "env-auth-refill") == 0
    world.authorizations["auth-refill"] = _leased_charged()
    world.clock += UNBOOKED_POLL_SECONDS[1]
    world.run()
    assert world.count("disposition", "env-auth-refill") == 1 and world.charges == []
    world.dispositions["env-auth-refill"] = _disposition()
    world.clock += UNBOOKED_POLL_SECONDS[2]
    world.run()
    assert world.keys() == [_key("auth-refill")]


def test_a_leased_winner_the_drain_resolved_as_a_refund_is_not_charged(world: World) -> None:
    """Round 4: the drain resolves a leased settle whose lease decided a
    refund. The row's amount is what was asked; the pass reads what was
    decided."""
    row = SettleOutboxRow(
        authorization_id="auth-refill", intent_kind="settle", settle_origin="typed", actual_cost_micro=306,
        selected_usage_type="Credits", workspace_id=WORKSPACE,
    )
    drain_mod._note_refill(row)
    world.authorizations["auth-refill"] = _authorization(
        settled=True, finalization_outcome="refunded", finalized_cost_microdollars=0, fastpath_envelope="env-auth-refill",
    )
    world.clock += FIRST_POLL
    assert world.run().dropped == 1
    assert world.charges == [] and world.follow_ups.pending() == 0


# The check.


def test_one_check_answers_for_every_settle_booked_before_it(world: World) -> None:
    for authorization_id in ("auth-a", "auth-b"):
        world.authorizations[authorization_id] = _charged(authorization_id)
        world.follow_ups.note(WORKSPACE, authorization_id)
    world.clock += FIRST_POLL
    result = world.run()
    assert world.keys() == [_key("auth-b")] and result.checks == 1
    assert world.follow_ups.pending() == 0


def test_a_settle_noted_twice_does_not_spend_a_newer_settles_check(world: World) -> None:
    """Round 4: auth-old was checked and charged. auth-new is booked; then a
    duplicate answer for auth-old notes it again, and it is found booked
    after auth-new. Its key is spent: only it is dropped, and auth-new is
    checked next."""
    for authorization_id in ("auth-old", "auth-new"):
        world.authorizations[authorization_id] = _charged(authorization_id)
    world.follow_ups.note(WORKSPACE, "auth-old")
    world.clock += FIRST_POLL
    world.run()
    assert world.keys() == [_key("auth-old")]
    world.answers[_key("auth-old")] = SPENT
    world.follow_ups.note(WORKSPACE, "auth-new")
    world.clock += 1
    world.follow_ups.note(WORKSPACE, "auth-old")
    world.clock += FIRST_POLL
    world.run()
    assert world.keys() == [_key("auth-old"), _key("auth-old")]
    assert world.booked() == ["auth-new"]
    world.run()
    assert world.keys()[-1] == _key("auth-new") and world.follow_ups.pending() == 0


def _book_without_checking(world: World, monkeypatch: pytest.MonkeyPatch, *authorization_ids: str) -> None:
    """Books the settles in one pass whose share affords their polls but not
    the check, so they are booked and unchecked when the next pass starts."""
    for authorization_id in authorization_ids:
        world.authorizations[authorization_id] = _charged(authorization_id)
        world.follow_ups.note(WORKSPACE, authorization_id)
    world.clock += FIRST_POLL
    monkeypatch.setattr(
        refill_followups, "SHARE_PER_PASS", SETTING_READS + AUTHORIZATION_READS * len(authorization_ids),
    )
    assert world.run().checks == 0
    monkeypatch.setattr(refill_followups, "SHARE_PER_PASS", SHARE_PER_PASS)
    assert world.booked() == list(authorization_ids)


def test_a_spent_key_waits_for_the_next_pass_for_the_next_check(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One check a workspace a pass: a spent key drops only itself, and the
    next newest is checked on the next pass, not again in this one."""
    _book_without_checking(world, monkeypatch, "auth-new", "auth-old")
    world.answers[_key("auth-old")] = SPENT
    assert world.run().checks == 1
    assert world.keys() == [_key("auth-old")] and world.booked() == ["auth-new"]
    world.run()
    assert world.keys() == [_key("auth-old"), _key("auth-new")] and world.booked() == []


def test_a_settle_booked_after_this_pass_checked_waits_for_the_next(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The due check runs first; a settle its polls then find booked is
    checked on the next pass, not a second time in this one."""
    _book_without_checking(world, monkeypatch, "auth-a")
    world.authorizations["auth-b"] = _charged("auth-b")
    world.follow_ups.note(WORKSPACE, "auth-b")
    world.clock += FIRST_POLL
    assert world.run().checks == 1
    assert world.keys() == [_key("auth-a")] and world.booked() == ["auth-b"]
    world.run()
    assert world.keys() == [_key("auth-a"), _key("auth-b")] and world.booked() == []


def test_a_retryable_charge_is_made_again_past_the_claims_own_waits(
    world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    """The claim refuses a new charge for five minutes after a failure or a
    send not yet answered, and thirty after an accepted one
    (refill_claim.decide_claim): the retries outlast both."""
    world.outcome = RETRYABLE
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    world.run()
    checked_at = [world.clock]
    for wait in CHARGE_RETRY_SECONDS:
        world.clock += wait - 1
        world.run()
        assert len(world.charges) == len(checked_at)
        world.clock += 1
        with caplog.at_level(logging.WARNING):
            result = world.run()
        checked_at.append(world.clock)
        assert len(world.charges) == len(checked_at)
        assert result.retries == (len(checked_at) <= len(CHARGE_RETRY_SECONDS))
    # The last retry answered retryable too: it stops.
    assert world.booked() == [] and world.follow_ups.pending() == 0
    assert f"auto_refill.follow_up_retries_exhausted workspace={WORKSPACE} authorization_id=auth-refill" in caplog.text
    assert checked_at[-1] - checked_at[0] == sum(CHARGE_RETRY_SECONDS) > 30 * 60
    world.clock += 3600
    world.run()
    assert len(world.charges) == len(CHARGE_RETRY_SECONDS) + 1


def test_a_settle_booked_while_a_retry_waits_is_checked_at_the_retry(world: World) -> None:
    world.answers[_key("auth-a")] = RETRYABLE
    for authorization_id in ("auth-a", "auth-b"):
        world.authorizations[authorization_id] = _charged(authorization_id)
    world.follow_ups.note(WORKSPACE, "auth-a")
    world.clock += FIRST_POLL
    world.run()
    world.follow_ups.note(WORKSPACE, "auth-b")
    world.clock += FIRST_POLL
    world.run()
    assert world.booked() == ["auth-a", "auth-b"] and world.keys() == [_key("auth-a")]
    world.clock += CHARGE_RETRY_SECONDS[0] - FIRST_POLL
    world.run()
    assert world.keys() == [_key("auth-a"), _key("auth-b")] and world.follow_ups.pending() == 0


@pytest.mark.parametrize("reason", ["above_threshold", "no_payment_method", "disabled", "stripe_error:card_declined"])
def test_a_check_answered_final_clears_its_workspace(world: World, reason: str) -> None:
    world.outcome = auto_refill.AutoRefillOutcome(fired=False, reason=reason)
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    assert world.run().charges == 0
    world.clock += 3600
    world.run()
    assert world.keys() == [_key("auth-refill")] and world.follow_ups.pending() == 0


def test_a_failed_check_is_made_again_as_a_retryable_one(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.answers[_key("auth-refill")] = RuntimeError("store unavailable")
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    with caplog.at_level(logging.WARNING):
        assert world.run(errors=1).retries == 1
    assert f"auto_refill.follow_up_check_failed workspace={WORKSPACE} error=RuntimeError" in caplog.text
    assert world.booked() == ["auth-refill"]
    del world.answers[_key("auth-refill")]
    world.clock += CHARGE_RETRY_SECONDS[0]
    world.run()
    assert world.keys() == [_key("auth-refill")] * 2 and world.follow_ups.pending() == 0


# The setting.


@pytest.mark.parametrize("account", [None, _account(enabled=False), _account(amount=0)])
def test_auto_refill_off_at_a_read_after_the_note_drops_its_settles(world: World, account: Any) -> None:
    if account is None:
        del world.accounts[WORKSPACE]
    else:
        world.accounts[WORKSPACE] = account
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    assert world.run().dropped == 1
    assert world.charges == [] and world.follow_ups.pending() == 0
    assert ("authorization", "auth-refill") not in world.reads


def test_an_amount_of_one_microdollar_is_auto_refill_on(world: World) -> None:
    world.accounts[WORKSPACE] = _account(amount=1)
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    world.run()
    assert world.keys() == [_key("auth-refill")]


def test_auto_refill_off_drops_booked_settles_and_their_retry(world: World) -> None:
    """A settle noted while the setting is read waits for the next read."""
    world.outcome = RETRYABLE
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    world.run()
    assert world.booked() == ["auth-refill"]
    world.accounts[WORKSPACE] = _account(enabled=False)
    world.follow_ups.setting_changed(WORKSPACE)

    def noted_during_the_read() -> None:
        world.during_account = None
        world.clock += 1
        world.follow_ups.note(WORKSPACE, "auth-later")

    world.during_account = noted_during_the_read
    world.clock += CHARGE_RETRY_SECONDS[0]
    assert world.run().dropped == 1
    followed = world.follow_ups._work[WORKSPACE]
    assert (followed.booked, followed.retry_at, followed.retries) == ({}, None, 0)
    assert world.unbooked() == ["auth-later"] and len(world.charges) == 1


def test_auto_refill_off_drops_a_waiting_settle_noted_at_the_reads_own_time(world: World) -> None:
    world.accounts[WORKSPACE] = _account(enabled=False)
    world.follow_ups.note(WORKSPACE, "auth-due")
    world.clock += FIRST_POLL
    world.follow_ups.note(WORKSPACE, "auth-now")
    assert world.run().dropped == 2 and world.follow_ups.pending() == 0


def test_auto_refill_off_drops_a_booked_settle_noted_at_the_reads_own_time(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Placed, found booked and its check too big for the pass, all at one
    clock reading; the setting then read off at that reading drops it."""
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", 2 * AUTHORIZATION_READS + SETTING_READS)
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note_unplaced("auth-refill")
    world.run()
    assert world.booked() == ["auth-refill"] and world.charges == []
    world.accounts[WORKSPACE] = _account(enabled=False)
    world.follow_ups.setting_changed(WORKSPACE)
    assert world.run().dropped == 1
    assert world.follow_ups.pending() == 0 and world.charges == []


def test_a_setting_saved_here_is_read_again_at_once(world: World) -> None:
    world.accounts[WORKSPACE] = _account(enabled=False)
    world.follow_ups.note(WORKSPACE, "auth-first")
    world.clock += FIRST_POLL
    assert world.run().dropped == 1
    world.accounts[WORKSPACE] = _account()
    world.authorizations["auth-refill"] = _charged()
    world.clock += 1
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.follow_ups.setting_changed(WORKSPACE)
    world.clock += FIRST_POLL
    world.run()
    assert world.keys() == [_key("auth-refill")] and world.count("account", WORKSPACE) == 2


def test_a_setting_read_is_trusted_for_exactly_its_ttl(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refill_followups, "UNBOOKED_POLL_SECONDS", (1.0,))
    world.authorizations["auth-refill"] = _authorization(settled=False)
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += 1
    world.run()
    read_at = world.clock
    world.clock = read_at + SETTING_TTL_SECONDS - 1
    world.run()
    assert world.count("account", WORKSPACE) == 1
    world.clock = read_at + SETTING_TTL_SECONDS
    world.run()
    assert world.count("account", WORKSPACE) == 2


def test_the_console_save_tells_this_processes_follow_ups() -> None:
    settings = Settings(environment="local", stripe_webhook_secret=None, stripe_secret_key="")
    app = create_app(settings, init_observability=False, configure_store_arg=False)
    follow_ups = refill_followups.FOLLOW_UPS
    with TestClient(app) as client:
        user = STORE.ensure_user("console@example.com")
        workspace = STORE.list_workspaces_for_user(user.id)[0]
        STORE.set_stripe_customer(workspace.id, customer_id="cus_console", payment_method_id="pm_console")
        raw_token, _ = STORE.create_auth_session(
            user_id=user.id, provider="google", label="console@example.com", ttl_seconds=3600, state="active",
        )
        client.cookies.set("tr_session", raw_token)
        follow_ups._settings[workspace.id] = refill_followups._Setting(enabled=False, read_at=0.0)
        follow_ups._settings["ws-other"] = refill_followups._Setting(enabled=False, read_at=0.0)
        resp = client.post(
            "/console/credits/auto-refill",
            headers={"Origin": "http://testserver"},
            data={"enabled": "1", "threshold": "10", "amount": "30"},
            follow_redirects=False,
        )
    assert resp.status_code == 303 and resp.headers["location"] == "/console/credits?saved=1"
    assert set(follow_ups._settings) == {"ws-other"}


# The budget.


@pytest.mark.parametrize(("budget", "checked"), [
    (SETTING_READS + AUTHORIZATION_READS + CHECK_READS, True),
    (SETTING_READS + AUTHORIZATION_READS + CHECK_READS - 1, False),
])
def test_a_check_is_made_only_if_its_reads_fit(
    world: World, monkeypatch: pytest.MonkeyPatch, budget: int, checked: bool,
) -> None:
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", budget)
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    first = world.run()
    assert first.reads_used == (budget if checked else SETTING_READS + AUTHORIZATION_READS)
    assert first.checks == checked and world.booked() == ([] if checked else ["auth-refill"])
    if not checked:
        # The setting is fresh: the check alone.
        assert world.run().reads_used == CHECK_READS
    assert world.keys() == [_key("auth-refill")]


@pytest.mark.parametrize(("budget", "asked"), [
    (SETTING_READS + AUTHORIZATION_READS + DISPOSITION_READS, True),
    (SETTING_READS + AUTHORIZATION_READS + DISPOSITION_READS - 1, False),
])
def test_a_disposition_is_asked_only_if_its_reads_fit(
    world: World, monkeypatch: pytest.MonkeyPatch, budget: int, asked: bool,
) -> None:
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", budget)
    world.authorizations["auth-refill"] = _leased_charged()
    world.dispositions["env-auth-refill"] = _disposition()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    world.run()
    assert world.count("disposition", "env-auth-refill") == asked
    assert world.booked() == (["auth-refill"] if asked else [])
    if not asked:
        # Still due: the next pass asks it.
        assert world.unbooked() == ["auth-refill"]
        world.run()
        assert world.booked() == ["auth-refill"]


def test_a_step_that_does_not_fit_ends_the_pass_and_only_a_workspace_that_did_nothing_stays_first(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 6: a workspace that did any work goes to the back, even when
    the pass ran out in its turn; one that could afford nothing stays."""
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", SETTING_READS + AUTHORIZATION_READS)
    world.authorizations["auth-refill"] = _charged()
    world.authorizations["auth-other"] = _charged("auth-other", workspace_id="ws-other")
    world.accounts["ws-other"] = _account(workspace_id="ws-other")
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.follow_ups.note("ws-other", "auth-other")
    world.clock += FIRST_POLL
    # Booked, its check too big for the pass; ws-other not reached.
    assert world.run().reads_used == SETTING_READS + AUTHORIZATION_READS
    assert world.booked() == ["auth-refill"] and world.count("account", "ws-other") == 0
    assert list(world.follow_ups._work) == ["ws-other", WORKSPACE]
    world.run()
    assert world.booked("ws-other") == ["auth-other"]
    assert list(world.follow_ups._work) == [WORKSPACE, "ws-other"]
    # Its setting is fresh and its check does not fit: nothing done, it
    # stays first, and the pass ends there.
    reads = len(world.reads)
    assert world.run().reads_used == 0 and len(world.reads) == reads
    assert list(world.follow_ups._work) == [WORKSPACE, "ws-other"]
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", 200)
    world.run()
    assert world.keys() == [_key("auth-refill"), _key("auth-other")]


@pytest.mark.parametrize("spacing", [1.0, SETTING_TTL_SECONDS + 1])
def test_a_poll_that_cannot_afford_its_disposition_keeps_its_workspace_in_front(
    world: World, monkeypatch: pytest.MonkeyPatch, spacing: float,
) -> None:
    """Rounds 9 and 10: a workspace ahead spends its share every pass, and
    the pass leaves a leased settle behind it reads for its authorization but
    not its disposition. That poll finished nothing, so its workspace stays
    in front and the next pass makes it first: it is checked, not starved.
    With the passes further apart than the setting's copy lasts, each pass
    reads the setting again, which is not a finished step either."""
    busy = [f"auth-busy-{n}" for n in range(1000)]
    world.accounts["ws-busy"] = _account(workspace_id="ws-busy")
    for authorization_id in busy:
        world.authorizations[authorization_id] = _authorization(id=authorization_id, workspace_id="ws-busy", settled=False)
        world.follow_ups.note("ws-busy", authorization_id)
    world.authorizations["auth-refill"] = _leased_charged()
    world.dispositions["env-auth-refill"] = _disposition()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    # ws-busy's share, then this workspace's setting and authorization, and
    # one read short of its disposition.
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", SHARE_PER_PASS + SETTING_READS + AUTHORIZATION_READS + 1)
    world.clock += FIRST_POLL
    passes = 0
    while world.keys() != [_key("auth-refill")]:
        world.run()
        world.clock += spacing
        passes += 1
        assert passes <= 3, (passes, world.count("disposition", "env-auth-refill"))
    assert world.count("disposition", "env-auth-refill") == 1
    if spacing > SETTING_TTL_SECONDS:
        # The setting was read again on every pass it was reached.
        assert world.count("account", WORKSPACE) == passes


def test_a_workspace_served_waits_behind_the_others(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """One whose reads fail every pass does not starve the rest."""
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", SETTING_READS + CHECK_READS)
    world.failing = {"account:ws-stuck"}
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note("ws-stuck", "auth-stuck")
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    world.run(errors=1)
    assert world.booked() == ["auth-refill"] and world.charges == []
    world.run(errors=1)
    assert world.keys() == [_key("auth-refill")]
    assert world.unbooked("ws-stuck") == ["auth-stuck"]


def test_a_pass_places_unplaced_settles_within_its_reads(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", AUTHORIZATION_READS)
    for authorization_id in ("auth-a", "auth-b"):
        world.authorizations[authorization_id] = _charged(authorization_id)
        world.follow_ups.note_unplaced(authorization_id)
    world.run()
    assert world.count("authorization", "auth-a") == 1 and ("authorization", "auth-b") not in world.reads
    assert set(world.follow_ups._unplaced) == {"auth-b"} and world.unbooked() == ["auth-a"]


def test_a_pass_reads_waiting_settles_within_its_reads(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", 2 * AUTHORIZATION_READS)
    for authorization_id in ("auth-a", "auth-b", "auth-c"):
        world.authorizations[authorization_id] = _authorization(id=authorization_id, settled=False)
        world.follow_ups.note(WORKSPACE, authorization_id)
    world.clock += FIRST_POLL
    # A setting read, then one settle.
    assert world.run().reads_used == SETTING_READS + AUTHORIZATION_READS
    assert [world.count("authorization", a) for a in ("auth-a", "auth-b", "auth-c")] == [1, 0, 0]
    # The setting is still fresh: two settles.
    assert world.run().reads_used == 2 * AUTHORIZATION_READS
    assert [world.count("authorization", a) for a in ("auth-a", "auth-b", "auth-c")] == [1, 1, 1]


# Fairness: a workspace's share of a pass.


def test_settles_still_waiting_go_to_the_back_so_a_booked_one_behind_them_is_checked(world: World) -> None:
    """Round 7: a thousand leased settles whose dispositions stay pending,
    and a booked settle noted after them. A poll that still waits goes to
    the back of its workspace's settles, so the passes read each settle
    before any again, and the booked one is reached and checked."""
    backlog = [f"auth-{n}" for n in range(1000)]
    for authorization_id in backlog:
        world.authorizations[authorization_id] = _leased_charged(authorization_id)
        world.dispositions[f"env-{authorization_id}"] = PENDING
        world.follow_ups.note(WORKSPACE, authorization_id)
    world.authorizations["auth-booked"] = _charged("auth-booked")
    world.follow_ups.note(WORKSPACE, "auth-booked")
    polls_per_pass = (SHARE_PER_PASS - SETTING_READS) // (AUTHORIZATION_READS + DISPOSITION_READS)
    world.clock += FIRST_POLL
    passes = 0
    while world.keys() != [_key("auth-booked")]:
        world.run()
        world.clock += 1
        passes += 1
        assert passes <= len(backlog) // polls_per_pass + 2
    assert all(world.count("authorization", authorization_id) >= 1 for authorization_id in backlog)


def test_a_backlog_of_polls_starves_neither_its_own_check_nor_other_workspaces(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 6: a workspace with a thousand settles waiting spends at most
    its share of each pass on them, so the other workspaces are served in
    the same pass, and the check it owes is made before its polls."""
    world.authorizations["auth-booked"] = _charged("auth-booked")
    world.follow_ups.note(WORKSPACE, "auth-booked")
    backlog = [f"auth-{n}" for n in range(1000)]
    for authorization_id in backlog:
        world.authorizations[authorization_id] = _authorization(id=authorization_id, settled=False)
        world.follow_ups.note(WORKSPACE, authorization_id)
    world.accounts["ws-other"] = _account(workspace_id="ws-other")
    world.authorizations["auth-other"] = _charged("auth-other", workspace_id="ws-other")
    world.follow_ups.note("ws-other", "auth-other")
    reads_at_charge: dict[str | None, int] = {}

    def charge(workspace_id: str, *, settings: Any, idempotency_key: str | None = None) -> Any:
        reads_at_charge[idempotency_key] = len(world.reads)
        return world.charge(workspace_id, settings=settings, idempotency_key=idempotency_key)

    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", charge)

    def backlog_reads() -> int:
        return sum(world.count("authorization", authorization_id) for authorization_id in backlog)

    world.clock += FIRST_POLL
    first = world.run()
    # Its share: the setting, then auth-booked and the backlog's polls.
    polls = (SHARE_PER_PASS - SETTING_READS) // AUTHORIZATION_READS
    assert world.booked() == ["auth-booked"] and backlog_reads() == polls - 1
    # ws-other in the same pass.
    assert world.keys() == [_key("auth-other")]
    assert first.reads_used == SETTING_READS + polls * AUTHORIZATION_READS + SETTING_READS + AUTHORIZATION_READS + CHECK_READS
    world.clock += 1
    before = len(world.reads)
    world.run()
    # The check before any poll, then the polls its share has left.
    assert world.keys() == [_key("auth-other"), _key("auth-booked")]
    assert reads_at_charge[_key("auth-booked")] == before
    assert backlog_reads() == polls - 1 + (SHARE_PER_PASS - CHECK_READS) // AUTHORIZATION_READS
    assert world.follow_ups.pending() == len(backlog)


@pytest.mark.parametrize("answer", [CHARGED, SPENT])
def test_a_workspace_is_checked_at_most_once_a_pass(world: World, answer: Any) -> None:
    """Round 6: a due check comes before the polls; a settle the polls then
    find booked waits for the next pass's check."""
    world.authorizations["auth-a"] = _charged("auth-a")
    world.answers[_key("auth-a")] = RETRYABLE
    world.follow_ups.note(WORKSPACE, "auth-a")
    world.clock += FIRST_POLL
    world.run()
    assert world.keys() == [_key("auth-a")]
    world.authorizations["auth-b"] = _charged("auth-b")
    world.follow_ups.note(WORKSPACE, "auth-b")
    world.answers[_key("auth-a")] = answer
    world.clock += CHARGE_RETRY_SECONDS[0]
    world.run()
    assert world.keys() == [_key("auth-a"), _key("auth-a")] and world.booked() == ["auth-b"]
    world.run()
    assert world.keys() == [_key("auth-a"), _key("auth-a"), _key("auth-b")]


@pytest.mark.parametrize(("share", "polled"), [
    (SETTING_READS + 2 * AUTHORIZATION_READS, 2),
    (SETTING_READS + 2 * AUTHORIZATION_READS - 1, 1),
])
def test_a_workspace_steps_only_within_its_share(
    world: World, monkeypatch: pytest.MonkeyPatch, share: int, polled: int,
) -> None:
    monkeypatch.setattr(refill_followups, "SHARE_PER_PASS", share)
    for authorization_id in ("auth-a", "auth-b"):
        world.authorizations[authorization_id] = _authorization(id=authorization_id, settled=False)
        world.follow_ups.note(WORKSPACE, authorization_id)
    world.accounts["ws-other"] = _account(workspace_id="ws-other")
    world.authorizations["auth-other"] = _authorization(id="auth-other", workspace_id="ws-other", settled=False)
    world.follow_ups.note("ws-other", "auth-other")
    world.clock += FIRST_POLL
    world.run()
    assert world.count("authorization", "auth-a") + world.count("authorization", "auth-b") == polled
    # Its turn ended at its share; the pass went on to ws-other.
    assert world.count("authorization", "auth-other") == 1


# Faults.


def test_a_failed_read_is_told_and_its_settle_kept(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    with caplog.at_level(logging.WARNING):
        world.failing = {"account"}
        world.run(errors=1)
        assert f"auto_refill.follow_up_setting_unread workspace={WORKSPACE} error=RuntimeError" in caplog.text
        assert world.unbooked() == ["auth-refill"] and ("authorization", "auth-refill") not in world.reads
        world.failing = {"authorization"}
        world.run(errors=1)
        assert "auto_refill.follow_up_authorization_unread authorization_id=auth-refill error=RuntimeError" in caplog.text
        assert world.unbooked() == ["auth-refill"] and world.charges == []
    world.failing = set()
    world.clock += UNBOOKED_POLL_SECONDS[1]
    world.run()
    assert world.keys() == [_key("auth-refill")]


def test_a_failed_step_is_told_and_its_workspace_kept(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.authorizations["auth-refill"] = _leased_charged()
    world.dispositions["env-auth-refill"] = RuntimeError("front door broke")
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += FIRST_POLL
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert f"auto_refill.follow_up_failed workspace={WORKSPACE} error=RuntimeError" in caplog.text
    assert world.unbooked() == ["auth-refill"]
    world.dispositions["env-auth-refill"] = _disposition()
    world.run()
    assert world.keys() == [_key("auth-refill")]


def test_a_settle_dropped_while_its_authorization_is_read_stays_dropped(world: World) -> None:
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.follow_ups.note(WORKSPACE, "auth-other")
    world.during_read = lambda: world.follow_ups._work[WORKSPACE].unbooked.pop("auth-refill", None)
    world.clock += FIRST_POLL
    world.run()
    assert world.booked() == [] and world.charges == []


# Settles the drain resolved with no workspace on their row.


def test_an_unplaced_settle_is_placed_under_its_workspace(world: World) -> None:
    world.authorizations["auth-refill"] = _charged()
    world.authorizations["auth-refunded"] = _authorization(
        id="auth-refunded", settled=True, finalization_outcome="refunded", finalized_cost_microdollars=0,
    )
    world.authorizations["auth-unsettled"] = _authorization(id="auth-unsettled", settled=False)
    for authorization_id in ("auth-refill", "auth-refunded", "auth-unsettled", "auth-missing"):
        world.follow_ups.note_unplaced(authorization_id)
    # Placed, then read for its evidence, in one pass.
    assert world.run().dropped == 2
    assert world.keys() == [_key("auth-refill")]
    assert world.unbooked() == ["auth-unsettled"] and world.follow_ups._unplaced == {}


def test_an_unplaced_settle_whose_read_failed_is_placed_later(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note_unplaced("auth-refill")
    world.failing = {"authorization"}
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert "auto_refill.follow_up_authorization_unread authorization_id=auth-refill error=RuntimeError" in caplog.text
    assert set(world.follow_ups._unplaced) == {"auth-refill"} and world.charges == []
    world.failing = set()
    # Round 6: on the backoff of any other settle.
    world.clock += UNBOOKED_POLL_SECONDS[1] - 1
    world.run()
    assert world.count("authorization", "auth-refill") == 1
    world.clock += 1
    world.run()
    assert world.keys() == [_key("auth-refill")]


@pytest.mark.parametrize(("age", "kept"), [(UNBOOKED_GIVE_UP_SECONDS - 1, True), (UNBOOKED_GIVE_UP_SECONDS, False)])
def test_an_unplaced_settle_whose_reads_keep_failing_stops_waiting(
    world: World, caplog: pytest.LogCaptureFixture, age: float, kept: bool,
) -> None:
    """Round 6: the give-up of any other settle."""
    world.follow_ups.note_unplaced("auth-refill")
    world.failing = {"authorization"}
    world.clock += age
    with caplog.at_level(logging.WARNING):
        result = world.run(errors=1)
    assert set(world.follow_ups._unplaced) == ({"auth-refill"} if kept else set())
    assert result.dropped == (not kept)
    assert ("auto_refill.follow_up_gave_up authorization_id=auth-refill" in caplog.text) is (not kept)
    if kept:
        assert world.follow_ups._unplaced["auth-refill"].next_poll == world.clock + UNBOOKED_POLL_SECONDS[1]


@pytest.mark.parametrize(("share", "placed"), [(3 * AUTHORIZATION_READS, 3), (3 * AUTHORIZATION_READS - 1, 2)])
def test_unplaced_settles_are_placed_within_their_share(
    world: World, monkeypatch: pytest.MonkeyPatch, share: int, placed: int,
) -> None:
    """Round 6: the unplaced settles together get one workspace's share."""
    monkeypatch.setattr(refill_followups, "SHARE_PER_PASS", share)
    authorizations = ("auth-a", "auth-b", "auth-c")
    for authorization_id in authorizations:
        world.authorizations[authorization_id] = _authorization(id=authorization_id, settled=False)
        world.follow_ups.note_unplaced(authorization_id)
    world.run()
    assert set(world.follow_ups._unplaced) == set(authorizations[placed:])
    assert set(world.unbooked()) == set(authorizations[:placed])


def test_an_unplaced_settle_keeps_when_it_was_noted(world: World) -> None:
    """Auto-refill off at a read after the drain's note drops it."""
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note_unplaced("auth-refill")
    world.accounts[WORKSPACE] = _account(enabled=False)
    world.clock += 1
    assert world.run().dropped == 1 and world.follow_ups.pending() == 0


def test_an_unplaced_settle_noted_twice_is_one_settle(world: World, monkeypatch: pytest.MonkeyPatch,
                                                      caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(refill_followups, "MAX_WORKSPACES", 1)
    world.follow_ups.note_unplaced("auth-refill")
    world.follow_ups.note_unplaced("auth-refill")
    with caplog.at_level(logging.WARNING):
        world.run()
    assert "follow_up_overflow" not in caplog.text


def test_an_unplaced_settle_with_no_room_for_its_workspace_is_dropped(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(refill_followups, "MAX_WORKSPACES", 1)
    world.follow_ups.note("ws-other", "auth-other")
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note_unplaced("auth-refill")
    with caplog.at_level(logging.WARNING):
        world.run()
    assert WORKSPACE not in world.follow_ups._work and world.follow_ups._unplaced == {}
    assert world.count("account", WORKSPACE) == 0 and world.charges == []
    assert "auto_refill.follow_up_overflow dropped=1" in caplog.text


# Memory.


def test_the_follow_ups_keep_their_memory_bounded(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(refill_followups, "MAX_UNBOOKED_PER_WORKSPACE", 2)
    monkeypatch.setattr(refill_followups, "MAX_WORKSPACES", 1)
    for n in range(3):
        world.follow_ups.note(WORKSPACE, f"auth-{n}")
    # The oldest goes.
    assert world.unbooked() == ["auth-1", "auth-2"]
    world.follow_ups.note("ws-other", "auth-other")
    assert "ws-other" not in world.follow_ups._work
    world.follow_ups.note_unplaced("auth-third")
    world.follow_ups.note_unplaced("auth-fourth")
    assert set(world.follow_ups._unplaced) == {"auth-third"}
    with caplog.at_level(logging.WARNING):
        world.run()
    assert "auto_refill.follow_up_overflow dropped=3" in caplog.text
    # Setting reads are kept no longer than they are trusted.
    world.clock += FIRST_POLL
    world.run()
    assert world.follow_ups._settings
    world.clock += SETTING_TTL_SECONDS
    world.follow_ups._work.clear()
    world.run()
    assert world.follow_ups._settings == {}


def test_booked_settles_keep_their_memory_bounded(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(refill_followups, "MAX_BOOKED_PER_WORKSPACE", 2)
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", SETTING_READS + 3 * AUTHORIZATION_READS)
    for authorization_id in ("auth-a", "auth-b", "auth-c"):
        world.authorizations[authorization_id] = _charged(authorization_id)
        world.follow_ups.note(WORKSPACE, authorization_id)
    world.clock += FIRST_POLL
    with caplog.at_level(logging.WARNING):
        world.run()
    assert world.booked() == ["auth-b", "auth-c"]
    assert "auto_refill.follow_up_overflow dropped=1" in caplog.text


def test_an_overflow_is_told_once(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(refill_followups, "MAX_WORKSPACES", 1)
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.follow_ups.note("ws-other", "auth-other")
    with caplog.at_level(logging.WARNING):
        world.run()
        assert "auto_refill.follow_up_overflow dropped=1" in caplog.text
        caplog.clear()
        world.run()
        assert "follow_up_overflow" not in caplog.text
        world.follow_ups.note("ws-third", "auth-third")
        world.run()
        assert "auto_refill.follow_up_overflow dropped=1" in caplog.text


def test_a_note_without_a_workspace_or_authorization_is_ignored(world: World) -> None:
    world.follow_ups.note("", "auth-refill")
    world.follow_ups.note(None, "auth-refill")
    world.follow_ups.note(WORKSPACE, "")
    world.follow_ups.note(WORKSPACE, None)
    world.follow_ups.note_unplaced("")
    world.follow_ups.note_unplaced(None)
    assert world.follow_ups.pending() == 0 and world.follow_ups._work == {}


def test_a_settle_noted_while_waiting_or_booked_is_one_settle(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", SETTING_READS + AUTHORIZATION_READS)
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    world.clock += 1
    world.follow_ups.note(WORKSPACE, "auth-refill")
    assert world.follow_ups._work[WORKSPACE].unbooked["auth-refill"].noted_at == 1_000.0
    world.clock += FIRST_POLL
    world.run()
    world.follow_ups.note(WORKSPACE, "auth-refill")
    assert world.booked() == ["auth-refill"] and world.unbooked() == []


def test_pending_counts_every_settle_noted(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", SETTING_READS + AUTHORIZATION_READS)
    world.authorizations["auth-booked"] = _charged("auth-booked")
    world.follow_ups.note(WORKSPACE, "auth-booked")
    world.clock += FIRST_POLL
    world.run()
    world.follow_ups.note(WORKSPACE, "auth-waiting")
    world.follow_ups.note_unplaced("auth-unplaced")
    assert world.follow_ups.pending() == 3


# The settles noted: the leased settle (gateway._settle_leased_authorization).


@pytest.fixture
def follow_ups() -> RefillFollowUps:
    """This process's follow-ups, turned on as on the surface that owns
    payments."""
    refill_followups.FOLLOW_UPS.enable()
    return refill_followups.FOLLOW_UPS


def _noted(follow_ups: RefillFollowUps) -> dict[str, list[str]]:
    """The settles noted, by workspace: every one waits for its evidence."""
    assert all(not f.booked for f in follow_ups._work.values())
    return {w: list(f.unbooked) for w, f in follow_ups._work.items()}


def _combined() -> Any:
    return _pilot(service_surface="combined")


def _leased(settings: Any, *, success: bool = True) -> tuple[Any, Any, dict[str, Any], dict[str, Any]]:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), settings)["data"]
    data = gateway._settle_gateway_authorization(
        _settle_body(authorized, success=success), success=success, settings=settings,
    )["data"]
    (intent,) = _pending_intents(database, authorized["authorization_id"])
    return store, database, intent, data


def _balance(database: Any, *, credits: int, reserved: int, usage: int = 0) -> None:
    database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)].update(
        total_credits=credits, total_usage=usage, reserved=reserved,
    )


def test_a_decided_leased_settle_is_noted_and_checked_once_its_auditor_booked_it(
    door: _Door, follow_ups: RefillFollowUps, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, intent, _data = _leased(_combined())
    authorization_id = intent["authorization_id"]
    authorization = store.get_gateway_authorization(authorization_id)
    assert authorization is not None and authorization.finalization_outcome == "settled"
    assert _noted(follow_ups) == {WORKSPACE: [authorization_id]}
    # Nothing rides the intent on this surface.
    assert intent["auto_refill_workspace_id"] is None
    # The pass, on the real store and front door client.
    store._write_entity("credit", WORKSPACE, _account())
    _balance(database, credits=12_000_000, reserved=5_000_000)
    charges: list[tuple[str, str | None]] = []

    def charge(workspace_id: str, **kwargs: Any) -> auto_refill.AutoRefillOutcome:
        charges.append((workspace_id, kwargs["idempotency_key"]))
        return CHARGED

    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", charge)
    door.answers["/v1/disposition"] = {"Status": "pending"}
    follow_ups._work[WORKSPACE].unbooked[authorization_id].next_poll = 0.0
    follow_ups.run_pass(_combined())
    assert charges == [] and _noted(follow_ups) == {WORKSPACE: [authorization_id]}
    door.answers["/v1/disposition"] = {"Status": "settled", "Outcome": "settled", "Cost": 306, "CostKnown": True}
    follow_ups._work[WORKSPACE].unbooked[authorization_id].next_poll = 0.0
    follow_ups.run_pass(_combined())
    assert charges == [(WORKSPACE, _key(authorization_id))]


@pytest.mark.parametrize(("charge", "noted"), [(0, False), (1, True)])
def test_a_won_leased_settle_is_noted_only_with_a_charge(
    door: _Door, follow_ups: RefillFollowUps, charge: int, noted: bool,
) -> None:
    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": charge}
    _store, _database, intent, _data = _leased(_combined())
    assert _noted(follow_ups) == ({WORKSPACE: [intent["authorization_id"]]} if noted else {})


@pytest.mark.parametrize("answer", [
    {"Status": "recorded"},
])
def test_an_undecided_leased_settle_is_noted_for_the_drain(
    door: _Door, follow_ups: RefillFollowUps, answer: dict[str, Any],
) -> None:
    """Left to the drain, which may run in a worker that owns no payments, it
    is noted by the request's process; the pass drops it if it ends with no
    charge."""
    door.answers["/v1/settle"] = answer
    _store, _database, intent, data = _leased(_combined())
    assert data["disposition"] == "intent_durable"
    assert _noted(follow_ups) == {WORKSPACE: [intent["authorization_id"]]}


def test_a_leased_settle_lost_to_a_refund_records_the_refund_and_is_not_noted(
    door: _Door, follow_ups: RefillFollowUps,
) -> None:
    """A settle that finds the lease's refund won records that refund with no
    generation, answers it, marks its intent done and notes no refill."""
    door.answers["/v1/settle"] = {"Status": "won", "Kind": "refund", "Charge": 0}
    store, database, intent, data = _leased(_combined())
    assert data["already_settled"] is True and data["settled"] is False
    assert data["finalization_outcome"] == "refunded" and data["cost_microdollars"] == 0
    authorization = store.get_gateway_authorization(intent["authorization_id"])
    assert authorization is not None and authorization.settled
    assert authorization.finalization_outcome == "refunded"
    assert authorization.finalized_cost_microdollars == 0
    assert authorization.finalized_generation_id is None
    assert authorization.zero_reap_at is None
    assert not database.generation_records
    assert database.reservations[authorization.credit_reservation_id]["settled"] is True
    assert intent["status"] == "done"
    assert _noted(follow_ups) == {}


def test_a_leased_settle_decided_uncharged_is_not_noted(door: _Door, follow_ups: RefillFollowUps) -> None:
    door.answers["/v1/settle"] = {"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True}
    _leased(_combined())
    assert _noted(follow_ups) == {}


def _authorized(store: Any, key: Any) -> GatewayAuthorization:
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    return authorization


def _settle_leased(
    store: Any, authorization: GatewayAuthorization, *, usage_type: str = "Credits", customer_billing_event: bool = True,
) -> dict[str, Any]:
    intent = SettleOutboxRow(
        authorization_id=authorization.id, intent_kind="settle", settle_origin="typed", actual_cost_micro=306,
        selected_usage_type=usage_type, reservation_id=authorization.credit_reservation_id,
    )
    return gateway._settle_leased_authorization(
        authorization, settings=_combined(), success=True, actual_cost=306, selected_usage_type=usage_type,
        generation=None, refund_benchmark=None, settle_intent=intent, typed_store=gateway.typed_billing_store(store),
        background_tasks=None, customer_billing_event=customer_billing_event, generation_model_id=MODEL,
        generation_provider="anthropic",
    )["data"]


@pytest.mark.parametrize("deferral", ["records", "read", "leased", "finalized"])
def test_a_leased_settle_left_to_the_drain_is_noted(
    door: _Door, follow_ups: RefillFollowUps, monkeypatch: pytest.MonkeyPatch, deferral: str,
) -> None:
    """Round 4 / Round 9: its records not written after a decided win, a drain
    already holding a confirmed open row, another finalizer writing it first,
    or an unreadable post-enqueue authorization (which still answers 503) all
    note a refill keyed by authorization id."""
    store, _database, key = _seed()
    authorization = _authorized(store, key)

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("store unavailable")

    if deferral == "records":
        monkeypatch.setattr(store, "typed_finalize_leased_result", fail)
    elif deferral == "finalized":
        monkeypatch.setattr(store, "typed_finalize_leased_result", lambda *_args, **_kwargs: None)
    elif deferral == "read":
        monkeypatch.setattr(store, "get_gateway_authorization", fail)
        with pytest.raises(HTTPException) as caught:
            _settle_leased(store, authorization)
        assert caught.value.status_code == 503
        assert (caught.value.headers or {}).get("Retry-After") == "1"
        assert _noted(follow_ups) == {WORKSPACE: [authorization.id]}
        return
    else:
        monkeypatch.setattr(gateway, "spanner_settle_outbox", lambda: SimpleNamespace(
            enqueue=lambda _intent, **_kwargs: ENQ_LEASED,
        ))
    data = _settle_leased(store, authorization)
    assert data["already_settled"] if deferral == "finalized" else data["disposition"] == "intent_durable"
    assert _noted(follow_ups) == {WORKSPACE: [authorization.id]}


@pytest.mark.parametrize("finalize", ["records", "finalized"])
@pytest.mark.parametrize(("decision", "noted"), [
    (fastpath_settle.Decision(success=True, charge=306, generation=None), True),
    # A reap of the stream's snapshot: today's decided path makes no check.
    (fastpath_settle.Decision(success=True, charge=306, generation=None, outcome=fastpath_settle.REAPED_SNAPSHOT), False),
    (fastpath_settle.Decision(success=False, charge=0, generation=None), False),
])
def test_a_decided_terminal_left_to_the_drain_is_noted_only_as_a_charged_settle(
    door: _Door, follow_ups: RefillFollowUps, monkeypatch: pytest.MonkeyPatch,
    decision: fastpath_settle.Decision, noted: bool, finalize: str,
) -> None:
    store, _database, key = _seed()
    authorization = _authorized(store, key)
    monkeypatch.setattr(fastpath_settle, "forward_terminal", lambda *_args, **_kwargs: decision)

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(store, "typed_finalize_leased_result", fail if finalize == "records" else (
        lambda *_args, **_kwargs: None))
    _settle_leased(store, authorization)
    assert _noted(follow_ups) == ({WORKSPACE: [authorization.id]} if noted else {})


@pytest.mark.parametrize("answer", [None, {"Status": "recorded"}])
def test_a_leased_refund_is_not_noted(door: _Door, follow_ups: RefillFollowUps, answer: Any) -> None:
    if answer is not None:
        door.answers["/v1/refund"] = answer
    _leased(_combined(), success=False)
    assert _noted(follow_ups) == {}


@pytest.mark.parametrize("answer", [None, {"Status": "recorded"}])
@pytest.mark.parametrize(("usage_type", "customer_billing_event"), [("BYOK", True), ("Credits", False)])
def test_a_leased_settle_not_billed_to_a_customers_credits_is_not_noted(
    door: _Door, follow_ups: RefillFollowUps, usage_type: str, customer_billing_event: bool, answer: Any,
) -> None:
    """Today's check follows customer credit settles only, decided or not."""
    if answer is not None:
        door.answers["/v1/settle"] = answer
    store, _database, key = _seed()
    authorization = _authorized(store, key)
    _settle_leased(store, authorization, usage_type=usage_type, customer_billing_event=customer_billing_event)
    assert _noted(follow_ups) == {}


def test_a_leased_settle_on_the_internal_surface_rides_its_intent_as_today(door: _Door) -> None:
    """No pass runs there (main.py starts it only where payments are
    owned), so the note does nothing; the intent carries the check."""
    _store, _database, intent, _data = _leased(_pilot())
    assert intent["auto_refill_workspace_id"] == WORKSPACE and intent["auto_refill_status"] == "pending"
    assert refill_followups.FOLLOW_UPS.pending() == 0


# The async wire (services/async_settle_handler.note_refill).


def test_an_accepted_settle_is_noted_to_wait_for_its_booking(env: Any, follow_ups: RefillFollowUps) -> None:
    body, auth, _key_row = prepare(env)
    assert call(env, body).status_code == 202
    assert _noted(follow_ups) == {"ws-v1": [auth.id]}
    # Nothing rides the intent.
    assert env[1].settle_outbox[(auth.id, "settle")]["auto_refill_workspace_id"] is None


def test_a_settle_accepted_in_memory_is_noted_to_wait_for_its_booking(env: Any, follow_ups: RefillFollowUps) -> None:
    body, auth, _key_row = prepare(env)
    env[3].async_settle_handoff_mode = "memory"
    writer = memory.MemoryHandoff()
    writer.thread = SimpleNamespace(ident=None, is_alive=lambda: True)
    env[2].memory = writer
    assert call(env, body).status_code == 202
    assert (auth.id, "settle") in writer.index
    assert _noted(follow_ups) == {"ws-v1": [auth.id]}


def test_a_synchronous_settle_is_noted(env: Any, follow_ups: RefillFollowUps) -> None:
    body, auth, _key_row = prepare(env)
    result = call(env, body, synchronous=True)
    assert result.status_code == 200 and result.view["settlement_status"] == "settled"
    assert _noted(follow_ups) == {"ws-v1": [auth.id]}


def test_an_async_refund_is_not_noted(env: Any, follow_ups: RefillFollowUps) -> None:
    body, _auth, _key_row = prepare(env, kind="refund")
    assert call(env, body).status_code == 202
    assert _noted(follow_ups) == {}


@pytest.mark.parametrize(("kind", "status", "cost", "noted"), [
    ("settle", "pending", 2, True),
    ("settle", "pending", 0, True),
    ("settle", "settled", 2, True),
    ("settle", "settled", 1, True),
    ("settle", "settled", 0, False),
    ("settle", "settled", None, False),
    ("settle", "refunded", 2, False),
    ("settle", "failed", 2, False),
    ("refund", "pending", 0, False),
    ("refund", "settled", 0, False),
])
def test_note_refill_notes_a_settle_by_its_answer(
    follow_ups: RefillFollowUps, kind: str, status: str, cost: int | None, noted: bool,
) -> None:
    row = SettleOutboxRow(
        authorization_id="auth-refill", intent_kind=kind, settle_origin="typed", actual_cost_micro=cost or 0,
        selected_usage_type="Credits", async_version=1, workspace_id="ws-v1",
    )
    view = {"settlement_status": status, "cost_microdollars": cost}
    handler.note_refill(handler.SettlementResponse({}, status_code=200, row=row, view=view))
    handler.note_refill(handler.JSONResponse({}, status_code=503))
    assert _noted(follow_ups) == ({"ws-v1": ["auth-refill"]} if noted else {})


# The settle drain (services/settle_outbox_drain._note_refill).


@pytest.mark.parametrize(("changes", "noted"), [
    ({"workspace_id": "ws-v1", "async_version": 1}, {"ws-v1": ["auth-refill"]}),
    ({}, "unplaced"),
    ({"selected_usage_type": "BYOK"}, None),
    ({"actual_cost_micro": 0}, None),
    ({"actual_cost_micro": 1, "workspace_id": "ws-v1"}, {"ws-v1": ["auth-refill"]}),
    ({"selected_usage_type": None}, None),
])
def test_the_drain_notes_a_credit_settle_it_resolved(
    follow_ups: RefillFollowUps, changes: dict[str, Any], noted: Any,
) -> None:
    row = replace(SettleOutboxRow(
        authorization_id="auth-refill", intent_kind="settle", settle_origin="typed", actual_cost_micro=306,
        selected_usage_type="Credits",
    ), **changes)
    drain_mod._note_refill(row)
    if noted == "unplaced":
        assert set(follow_ups._unplaced) == {"auth-refill"} and _noted(follow_ups) == {}
    else:
        assert _noted(follow_ups) == ({} if noted is None else noted) and not follow_ups._unplaced


def test_a_settle_the_drain_recovers_is_noted(fake_store: tuple[Any, Any], follow_ups: RefillFollowUps) -> None:
    store, db = fake_store
    ws = "ws-refill-recovered"
    drain_tests._seed_credit(store, ws)
    key = drain_tests._make_key(store, ws)
    auth = drain_tests._typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    outbox = drain_tests._outbox(store)
    assert outbox.enqueue(drain_tests._row(auth)) == "inserted"
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = drain_tests.EXPIRED_AT
    result = drain_mod.drain_settle_outbox(10)
    assert result["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
    assert set(follow_ups._unplaced) == {auth.id}


def test_a_settle_the_drain_applied_is_noted_though_its_resolve_failed_and_again_on_its_retry(
    fake_store: tuple[Any, Any], follow_ups: RefillFollowUps, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 6: the note comes right after the apply, so a resolve that fails
    after the charge is booked loses nothing; the row's retry finds it
    already settled and notes it again."""
    store, db = fake_store
    ws = "ws-refill-resolve-failed"
    drain_tests._seed_credit(store, ws)
    key = drain_tests._make_key(store, ws)
    auth = drain_tests._typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    outbox = drain_tests._outbox(store)
    assert outbox.enqueue(drain_tests._row(auth)) == "inserted"
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = drain_tests.EXPIRED_AT
    resolve = drain_mod._resolve_row

    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("resolve lost")

    monkeypatch.setattr(drain_mod, "_resolve_row", broken)
    first = drain_mod.drain_settle_outbox(10)
    assert first["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1, "resolve_error": 1}
    assert set(follow_ups._unplaced) == {auth.id}
    follow_ups._unplaced.clear()
    monkeypatch.setattr(drain_mod, "_resolve_row", resolve)
    # Left leased; its lease runs out.
    db.settle_outbox[(auth.id, "settle")]["leased_until"] = drain_tests.EXPIRED_AT
    second = drain_mod.drain_settle_outbox(10)
    assert second["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    assert set(follow_ups._unplaced) == {auth.id}


_NOTED_AFTER = {
    ApplyOutcome.SETTLED_NOW, ApplyOutcome.ACTIVITY_PENDING, ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE,
    ApplyOutcome.REAPED_SNAPSHOT,
}


@pytest.mark.parametrize("intent_kind", ["settle", "refund"])
@pytest.mark.parametrize("outcome", sorted(
    value for name, value in vars(ApplyOutcome).items() if name.isupper()
))
def test_a_settle_is_noted_after_an_apply_that_booked_its_charge(
    follow_ups: RefillFollowUps, outcome: str, intent_kind: str,
) -> None:
    row = SettleOutboxRow(
        authorization_id="auth-refill", intent_kind=intent_kind, settle_origin="typed", actual_cost_micro=306,
        selected_usage_type="Credits", workspace_id=WORKSPACE,
    )
    drain_mod.note_refill_after_apply(row, outcome)
    noted = intent_kind == "settle" and outcome in _NOTED_AFTER
    assert _noted(follow_ups) == ({WORKSPACE: ["auth-refill"]} if noted else {})


def test_a_note_that_fails_is_told_and_the_row_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(_row: Any) -> None:
        raise RuntimeError("note failed")

    monkeypatch.setattr(drain_mod, "_note_refill", broken)
    row = SettleOutboxRow(
        authorization_id="auth-refill", intent_kind="settle", settle_origin="typed", actual_cost_micro=306,
    )
    with caplog.at_level(logging.WARNING):
        drain_mod.note_refill_after_apply(row, ApplyOutcome.SETTLED_NOW)
    assert "settle outbox refill note failed authorization_id=auth-refill error=RuntimeError" in caplog.text


def test_the_warm_drain_notes_a_settle_right_after_its_apply(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 6: the warm drain (settle_outbox_worker) notes as the drain
    does, before its resolve; nothing comes of it where no pass runs."""
    worker_tests._workspace_rows(fake_store, [WORKSPACE])
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(drain_mod, "apply_frozen_settle", lambda row: ApplyOutcome.SETTLED_NOW)
    monkeypatch.setattr(drain_mod, "_note_refill", lambda row: noted.append((row.workspace_id, row.authorization_id)))

    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("resolve lost")

    monkeypatch.setattr(drain_mod, "_resolve_row", broken)
    with injected_pass_time(monkeypatch):
        assert worker.drain_pass(1, settings=worker_tests.config())["claimed"] == 1
    assert noted == [(WORKSPACE, "fast-0")]


# Round 7: an async-v1 intent accepted on the internal surface before its
# intent carried its refill work (settle_outbox_drain.attach_missing_refill).


class _AttachOutbox:
    """The settle outbox's attach, answering as told."""

    def __init__(self, answer: bool | Exception = True) -> None:
        self.answer = answer
        self.calls: list[tuple[str, str, int]] = []

    def attach_auto_refill(self, authorization_id: str, workspace_id: str, *, initial_delay_seconds: int = 0) -> bool:
        self.calls.append((authorization_id, workspace_id, initial_delay_seconds))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


_OLDER_INTENT = SettleOutboxRow(
    authorization_id="auth-refill", intent_kind="settle", settle_origin="typed", actual_cost_micro=306,
    selected_usage_type="Credits", workspace_id=WORKSPACE, async_version=1,
)


@pytest.mark.parametrize(("surface", "changes", "attached"), [
    ("internal", {}, True),
    ("settle-drain", {}, True),
    ("combined", {}, False),
    ("control", {}, False),
    ("", {}, False),
    ("internal", {"async_version": None}, False),
    ("internal", {"intent_kind": "refund"}, False),
    ("internal", {"auto_refill_workspace_id": WORKSPACE}, False),
    ("internal", {"workspace_id": None}, False),
])
def test_an_older_async_settle_gets_its_refill_work_where_payments_are_not_owned(
    surface: str, changes: dict[str, Any], attached: bool,
) -> None:
    """Only an async-v1 settle without its refill work, applied where no
    in-process pass runs, is given it, with the gateway's own delay."""
    outbox = _AttachOutbox()
    assert drain_mod.attach_missing_refill(replace(_OLDER_INTENT, **changes), outbox, surface) is True  # type: ignore[arg-type]
    assert outbox.calls == ([("auth-refill", WORKSPACE, 60)] if attached else [])


@pytest.mark.parametrize("answer", [False, RuntimeError("spanner")])
def test_an_attachment_not_confirmed_holds_the_apply(answer: Any, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert drain_mod.attach_missing_refill(_OLDER_INTENT, _AttachOutbox(answer), "internal") is False  # type: ignore[arg-type]
    told = "settle outbox refill attach failed authorization_id=auth-refill error=RuntimeError" in caplog.text
    assert told == isinstance(answer, Exception)


@pytest.mark.parametrize(("surface", "attached"), [("settle-drain", True), ("combined", False)])
def test_the_dedicated_worker_attaches_an_older_intents_refill_before_its_apply(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, surface: str, attached: bool,
) -> None:
    worker_tests._workspace_rows(fake_store, [WORKSPACE])
    fake_store[1].settle_outbox[("fast-0", "settle")]["async_version"] = 1
    seen: list[str | None] = []

    def apply(row: SettleOutboxRow) -> str:
        seen.append(fake_store[1].settle_outbox[(row.authorization_id, "settle")]["auto_refill_status"])
        return ApplyOutcome.SETTLED_NOW

    monkeypatch.setattr(drain_mod, "apply_frozen_settle", apply)
    with injected_pass_time(monkeypatch):
        assert worker.drain_pass(1, settings=worker_tests.config(service_surface=surface))["claimed"] == 1
    row = fake_store[1].settle_outbox[("fast-0", "settle")]
    assert row["auto_refill_workspace_id"] == (WORKSPACE if attached else None)
    # Durable before the apply books anything.
    assert seen == ["pending" if attached else None]


def test_the_dedicated_worker_leaves_a_row_whose_refill_is_not_attached(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_tests._workspace_rows(fake_store, [WORKSPACE])
    fake_store[1].settle_outbox[("fast-0", "settle")]["async_version"] = 1
    applied: list[str] = []
    monkeypatch.setattr(SpannerSettleOutbox, "attach_auto_refill", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(drain_mod, "apply_frozen_settle",
                        lambda row: applied.append(row.authorization_id) or ApplyOutcome.SETTLED_NOW)
    with injected_pass_time(monkeypatch):
        result = worker.drain_pass(1, settings=worker_tests.config())
    assert applied == [] and result["outcomes"] == {"deferred": 1}
    row = fake_store[1].settle_outbox[("fast-0", "settle")]
    assert row["status"] == "pending" and row["auto_refill_status"] is None


# The attachment is a transaction of its own: what it outlasts is read again.
@pytest.mark.parametrize("during", ["stop", "deadline", "lease"])
def test_the_dedicated_worker_reads_its_stop_budget_and_lease_again_after_the_attachment(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, during: str,
) -> None:
    worker_tests._workspace_rows(fake_store, [WORKSPACE])
    fake_store[1].settle_outbox[("fast-0", "settle")]["async_version"] = 1
    applied: list[str] = []
    stop = threading.Event()
    attach = drain_mod.attach_missing_refill
    monkeypatch.setattr(drain_mod, "apply_frozen_settle",
                        lambda row: applied.append(row.authorization_id) or ApplyOutcome.SETTLED_NOW)
    cfg = worker_tests.config(service_surface="settle-drain")
    with injected_pass_time(monkeypatch) as clock:
        def slow_attach(row: SettleOutboxRow, outbox: Any, surface: str) -> bool:
            confirmed = attach(row, outbox, surface)
            if during == "stop":
                stop.set()
            elif during == "deadline":
                # The pass started at the clock's instant: its deadline, exactly.
                clock.instant += cfg.settle_outbox_pass_budget_seconds
            else:
                row.leased_until = "2000-01-01T00:00:00Z"
            return confirmed

        monkeypatch.setattr(drain_mod, "attach_missing_refill", slow_attach)
        result = worker.drain_pass(1, settings=cfg, stop=stop)
    assert applied == [] and result["outcomes"] == {"deferred": 1}
    row = fake_store[1].settle_outbox[("fast-0", "settle")]
    # The refill work stays durable for the pass that applies it.
    assert row["status"] == "pending" and row["auto_refill_status"] == "pending"


@pytest.mark.parametrize(("leased_until", "ran_out"), [
    (None, True),
    ("2026-12-09T12:00:00.000001Z", False),
    ("2026-12-09T12:00:00Z", True),
    ("2026-12-09T11:59:59.999999Z", True),
])
def test_a_claimed_row_is_held_only_until_its_lease(leased_until: str | None, ran_out: bool) -> None:
    """The one rule the drain tick and the dedicated worker share: a row is
    applied only while its lease is in the future. One recording no lease
    is not held (every claim sets one)."""
    row = SettleOutboxRow(authorization_id="auth-refill", intent_kind="settle", settle_origin="typed",
                          actual_cost_micro=306, leased_until=leased_until)
    assert drain_mod.lease_ran_out(row, dt.datetime(2026, 12, 9, 12, tzinfo=dt.UTC)) is ran_out


@pytest.mark.parametrize("during", ["deadline", "lease"])
def test_the_drain_tick_reads_its_budget_and_lease_again_after_the_attachment(
    env: Any, monkeypatch: pytest.MonkeyPatch, during: str,
) -> None:
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    env[1].settle_outbox[(auth.id, "settle")]["next_attempt_at"] = drain_tests.EXPIRED_AT
    env[3].service_surface = "internal"
    attach = drain_mod.attach_missing_refill

    def slow_attach(row: SettleOutboxRow, outbox: Any, surface: str) -> bool:
        confirmed = attach(row, outbox, surface)
        if during == "deadline":
            # The tick's deadline, exactly.
            monkeypatch.setattr(drain_mod, "_monotonic", lambda: 100.0 + drain_mod._DRAIN_BUDGET_SECONDS)
        else:
            # The attachment took the rest of the lease, exactly, by the drain's
            # clock (tests/drain_pass_clock.py, injected_claim_time).
            assert row.leased_until is not None
            ends = dt.datetime.fromisoformat(row.leased_until.replace("Z", "+00:00"))
            assert drain_mod.dt.datetime.now(dt.UTC) < ends
            monkeypatch.setattr(drain_mod.dt.datetime, "now", lambda _tz: ends)
        return confirmed

    monkeypatch.setattr(drain_mod, "_monotonic", lambda: 100.0)
    monkeypatch.setattr(drain_mod, "attach_missing_refill", slow_attach)
    result = drain_mod.drain_settle_outbox(10, settings=env[3])
    assert result["deferred"] == 1 and not result["outcomes"]
    assert not env[1].reservations[auth.credit_reservation_id]["settled"]
    row = env[1].settle_outbox[(auth.id, "settle")]
    assert row["status"] == "pending" and row["auto_refill_status"] == "pending"


@pytest.mark.parametrize(("surface", "attached"), [("internal", True), ("combined", False)])
def test_the_drain_tick_attaches_an_older_intents_refill_before_its_apply(
    env: Any, monkeypatch: pytest.MonkeyPatch, surface: str, attached: bool,
) -> None:
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    env[1].settle_outbox[(auth.id, "settle")]["next_attempt_at"] = drain_tests.EXPIRED_AT
    seen: list[str | None] = []
    original = drain_mod.apply_frozen_settle

    def apply(row: SettleOutboxRow) -> str:
        seen.append(env[1].settle_outbox[(row.authorization_id, "settle")]["auto_refill_status"])
        return original(row)

    monkeypatch.setattr(drain_mod, "apply_frozen_settle", apply)
    env[3].service_surface = surface
    drain_mod.drain_settle_outbox(10, settings=env[3])
    assert seen == ["pending" if attached else None]
    assert env[1].reservations[auth.credit_reservation_id]["settled"]


def test_the_drain_tick_leaves_a_row_whose_refill_is_not_attached(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    env[1].settle_outbox[(auth.id, "settle")]["next_attempt_at"] = drain_tests.EXPIRED_AT
    env[3].service_surface = "internal"
    monkeypatch.setattr(SpannerSettleOutbox, "attach_auto_refill", lambda *_args, **_kwargs: False)
    result = drain_mod.drain_settle_outbox(10, settings=env[3])
    assert result["deferred"] == 1 and not result["outcomes"]
    assert not env[1].reservations[auth.credit_reservation_id]["settled"]
    assert env[1].settle_outbox[(auth.id, "settle")]["status"] == "pending"


@pytest.mark.parametrize(("surface", "attached"), [("internal", True), ("combined", False)])
def test_a_synchronous_retry_attaches_the_refill_an_older_intent_lacks(env: Any, surface: str, attached: bool) -> None:
    """An intent accepted with no refill work (as before the internal surface
    attached it) gets it before a synchronous retry applies it there."""
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    assert env[1].settle_outbox[(auth.id, "settle")]["auto_refill_status"] is None
    env[3].service_surface = surface
    assert call(env, body, synchronous=True).status_code == 200
    row = env[1].settle_outbox[(auth.id, "settle")]
    assert row["auto_refill_workspace_id"] == ("ws-v1" if attached else None)
    assert row["auto_refill_status"] == ("pending" if attached else None)
    assert env[1].reservations[auth.credit_reservation_id]["settled"]


# A settle with the outbox on finds the intent at its enqueue. With it off,
# the internal surface refuses a settle that needs a refill before any
# finalize, so a refund is what reaches the fence and finishes the settle.
@pytest.mark.parametrize(("outbox_enabled", "success"), [(True, True), (False, False)])
def test_an_older_wire_terminal_over_an_older_intent_attaches_its_refill(
    env: Any, monkeypatch: pytest.MonkeyPatch, outbox_enabled: bool, success: bool,
) -> None:
    """The gateway's own terminal that finds an accepted async-v1 settle
    finishes that intent (routes/internal/gateway.py); on the internal
    surface an older intent gets its refill work first."""
    from tests.test_async_settle_ticket import settings as ticket_settings
    from tests.test_billing_snapshot import endpoint_from_candidate
    from trusted_router.catalog_data import Model
    from trusted_router.schemas import GatewaySettleRequest

    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    assert env[1].settle_outbox[(auth.id, "settle")]["auto_refill_status"] is None
    endpoint = endpoint_from_candidate(body["billing_snapshot"]["candidates"][0])
    monkeypatch.setattr(gateway, "endpoint_for_id", lambda _: endpoint)
    monkeypatch.setitem(gateway.MODELS, endpoint.model_id, Model(
        id=endpoint.model_id, name="retry", provider=endpoint.provider,
        context_length=1_000_000, prepaid_available=True))
    cfg = ticket_settings(settle_outbox_enabled=outbox_enabled)
    cfg.service_surface = "internal"
    env[0].trust_settings = cfg
    seen: list[str | None] = []
    from trusted_router.services import settle_outbox_apply

    applied = settle_outbox_apply.apply_frozen_settle

    def apply(row: SettleOutboxRow) -> str:
        seen.append(env[1].settle_outbox[(row.authorization_id, "settle")]["auto_refill_status"])
        return applied(row)

    monkeypatch.setattr(settle_outbox_apply, "apply_frozen_settle", apply)
    gateway._settle_gateway_authorization(
        GatewaySettleRequest(authorization_id=auth.id, selected_endpoint=endpoint.id,
                             actual_input_tokens=100, actual_output_tokens=100),
        success=success, settings=cfg)
    row = env[1].settle_outbox[(auth.id, "settle")]
    assert row["auto_refill_workspace_id"] == "ws-v1" and row["auto_refill_status"] == "pending"
    assert seen == ["pending"]
    assert env[1].reservations[auth.credit_reservation_id]["settled"]


def test_a_synchronous_retry_whose_refill_is_not_attached_applies_nothing(
    env: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, auth, _ = prepare(env)
    assert call(env, body).status_code == 202
    env[3].service_surface = "internal"
    monkeypatch.setattr(SpannerSettleOutbox, "attach_auto_refill", lambda *_args, **_kwargs: False)
    before = copy.deepcopy(env[1].typed)
    with pytest.raises(HTTPException) as refused:
        call(env, body, synchronous=True)
    assert refused.value.status_code == 503
    assert env[1].typed == before and not env[1].reservations[auth.credit_reservation_id]["settled"]
    assert env[1].settle_outbox[(auth.id, "settle")]["status"] == "pending"


# The internal surface's refill drain (services/auto_refill_outbox_drain):
# the same evidence before its check.


class _RefillOutbox:
    """The settle outbox's refill sub-work, with one row to claim."""

    def __init__(self) -> None:
        self.row = SimpleNamespace(authorization_id="auth-refill", workspace_id=WORKSPACE, lease_owner="drain-a")
        self.resolved: list[dict[str, Any]] = []

    def auto_refill_pending_freshness(self) -> tuple[None, None, int]:
        return None, None, 1

    def claim_auto_refills(self, *, limit: int) -> list[Any]:
        return [self.row]

    def resolve_auto_refill(self, authorization_id: str, **changes: Any) -> str:
        self.resolved.append({"authorization_id": authorization_id, **changes})
        return "done" if changes["done"] else "pending"


def test_booking_evidence_answers_unanswered_when_the_front_door_cannot_be_reached(world: World) -> None:
    """The helper both callers share returns its answer, not an error, so
    neither caller depends on catching one."""
    world.dispositions["env-auth-refill"] = frontdoor.FrontDoorUnavailable("/v1/disposition")
    settings = Settings(environment="test", service_surface="control")
    assert refill_followups.booking_evidence(_leased_charged(), settings) == refill_followups.UNANSWERED
    world.served = False
    assert refill_followups.booking_evidence(_leased_charged(), settings) == refill_followups.UNANSWERED


@pytest.fixture
def refill_drain(world: World, monkeypatch: pytest.MonkeyPatch) -> _RefillOutbox:
    outbox = _RefillOutbox()
    monkeypatch.setattr(auto_refill_drain, "STORE", world)
    monkeypatch.setattr(auto_refill_drain, "maybe_charge_after_settle", world.charge)
    monkeypatch.setattr(auto_refill_drain, "spanner_settle_outbox", lambda: outbox)
    return outbox


_CHECKED = {"done": True, "error": None, "count_attempt": False}
_UNCHARGED = {"done": True, "count_attempt": False}


def _booking_wait(reason: str) -> dict[str, Any]:
    return {
        "done": False, "error": reason, "count_attempt": False,
        "retry_after_seconds": auto_refill_drain.UNBOOKED_RETRY_AFTER_SECONDS,
    }


@pytest.mark.parametrize(("authorization", "answer", "outcome", "resolved"), [
    (_leased_charged(), _disposition("settled"), "charged", _CHECKED),
    (_leased_charged(), _disposition("reaped_snapshot"), "charged", _CHECKED),
    (_leased_charged(), _disposition("refunded", cost=0), "settled_without_charge", _UNCHARGED),
    (_leased_charged(), _disposition("released", cost=0), "settled_without_charge", _UNCHARGED),
    (_leased_charged(), PENDING, "booking_pending", _booking_wait("booking_pending")),
    (_leased_charged(), frontdoor.FrontDoorUnavailable("/v1/disposition"), "booking_unconfirmed",
     _booking_wait("booking_unconfirmed")),
    (_leased_charged(), RuntimeError("front door broke"), "booking_unconfirmed", _booking_wait("booking_unconfirmed")),
    (_charged(), None, "charged", _CHECKED),
    (_authorization(settled=True, finalization_outcome="refunded", finalized_cost_microdollars=0), None,
     "settled_without_charge", _UNCHARGED),
    (_authorization(settled=False, fastpath_envelope="env-auth-refill"), None, "settlement_pending",
     _booking_wait("settlement_not_finalized")),
])
def test_the_refill_drain_checks_a_settle_only_once_its_charge_is_booked(
    world: World, refill_drain: _RefillOutbox, authorization: GatewayAuthorization, answer: Any, outcome: str,
    resolved: dict[str, Any], caplog: pytest.LogCaptureFixture,
) -> None:
    """Round 6: a leased authorization reads settled once its lease's owner
    decided the charge; the drain checks only once the front door says its
    auditor booked it. Pending or no answer is read again in a minute with
    no attempt spent; refunded or released is resolved with no charge."""
    world.authorizations["auth-refill"] = authorization
    if answer is not None:
        world.dispositions["env-auth-refill"] = answer
    with caplog.at_level(logging.ERROR):
        result = auto_refill_drain.drain_auto_refill_outbox(Settings(environment="test", service_surface="control"))
    unread = "auto-refill outbox evidence unread authorization_id=auth-refill"
    assert (unread in caplog.text) == (type(answer) is RuntimeError)
    assert result["outcomes"] == {outcome: 1}
    assert world.keys() == ([_key("auth-refill")] if outcome == "charged" else [])
    [row] = refill_drain.resolved
    assert {name: row.get(name) for name in resolved} == resolved
    asked = answer is not None
    assert world.count("disposition", "env-auth-refill") == asked


def test_one_settle_that_cannot_be_read_keeps_no_other_from_its_refill(
    world: World, refill_drain: _RefillOutbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Its own check waits, and spends no attempt, until the row is mended."""
    broken = SimpleNamespace(authorization_id="auth-broken", workspace_id="ws-another", lease_owner="drain-a")
    monkeypatch.setattr(refill_drain, "claim_auto_refills", lambda limit: [broken, refill_drain.row])
    world.authorizations.update({"auth-broken": AuthorizationDataError("disagrees"), "auth-refill": _charged()})
    result = auto_refill_drain.drain_auto_refill_outbox(Settings(environment="test", service_surface="control"))
    assert result["outcomes"] == {"authorization_unreadable": 1, "charged": 1} and world.keys() == [_key("auth-refill")]
    waits, checked = refill_drain.resolved
    assert waits == {"authorization_id": "auth-broken", "lease_owner": "drain-a", "done": False, "count_attempt": False,
                     "error": "authorization_unreadable", "retry_after_seconds": auto_refill_drain.RETRY_AFTER_SECONDS}
    assert checked["authorization_id"] == "auth-refill" and checked["done"] is True
    assert "unreadable authorization_id=auth-broken" in caplog.text


def test_the_refill_drain_with_no_front_door_reads_again(world: World, refill_drain: _RefillOutbox) -> None:
    world.served = False
    world.authorizations["auth-refill"] = _leased_charged()
    result = auto_refill_drain.drain_auto_refill_outbox(Settings(environment="test", service_surface="control"))
    assert result["outcomes"] == {"booking_unconfirmed": 1} and world.charges == []


# The balance the threshold is compared with (typed_balance.refill_balance)
# and the claim that decides the charge (SpannerStore.claim_auto_refill).


def test_what_live_leases_hold_is_the_headroom() -> None:
    store, database, _key_row = _seed()
    _balance(database, credits=50_000_000, reserved=48_000_000, usage=1_000_000)
    _seed_leases(database, WORKSPACE, (
        ("open", ((0, 30_000_000, 2_000_000),)),
        ("draining", ((0, 20_000_000, 0),)),
        ("closed", ((0, 9_000_000, 0),)),
    ))
    # Available 50 - 1 - 48; held 28 + 20, the closed lease nothing.
    assert refill_balance(WORKSPACE, store=store) == (1_000_000, 48_000_000)


def test_a_workspace_with_no_live_lease_holds_nothing() -> None:
    store, database, _key_row = _seed()
    _balance(database, credits=50_000_000, reserved=48_000_000, usage=1_000_000)
    _seed_leases(database, WORKSPACE, (("closed", ((0, 9_000_000, 0),)),))
    assert refill_balance(WORKSPACE, store=store) == (1_000_000, 0)


def test_a_workspace_with_no_account_has_no_refill_balance() -> None:
    store, _database, _key_row = _seed()
    assert refill_balance("ws-no-account", store=store) is None


def test_a_store_without_leases_answers_credits_less_usage_less_reserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(typed_balance, "typed_billing_store", lambda _store: None)
    monkeypatch.setattr(typed_balance, "live_credit_summary", lambda _workspace_id, *, store: {
        "total_credits": 50_000_000, "total_usage": 7_000_000, "reserved": 3_000_000, "available": 40_000_000,
    })
    assert refill_balance(WORKSPACE, store=SimpleNamespace()) == (40_000_000, 0)


def test_a_store_without_leases_answers_its_plain_balance() -> None:
    store = InMemoryStore()
    assert refill_balance("ws-none", store=store) is None
    user = store.ensure_user("refill@example.com")
    workspace = store.list_workspaces_for_user(user.id)[0]
    summary = typed_balance.live_credit_summary(workspace.id, store=store)
    assert summary is not None
    plain = summary["total_credits"] - summary["total_usage"] - summary["reserved"]
    assert refill_balance(workspace.id, store=store) == (plain, 0)


def _enabled(store: Any) -> CreditAccount:
    account = _account()
    store._write_entity("credit", WORKSPACE, account)
    return account


def _reason() -> str:
    return auto_refill.maybe_charge_after_settle(WORKSPACE, settings=_combined()).reason


def test_a_workspace_whose_leases_hold_its_balance_is_not_below_its_level() -> None:
    """Below the level the check goes on to the payment method, which this
    workspace has none of; above it, it stops."""
    store, database, _key_row = _seed()
    _enabled(store)
    _balance(database, credits=50_000_000, reserved=48_000_000)
    assert _reason() == "no_payment_method"
    _seed_leases(database, WORKSPACE, (("open", ((0, 48_000_000, 0),)),))
    assert _reason() == "above_threshold"


def test_a_workspace_above_its_level_with_no_lease_is_not_charged() -> None:
    store, database, _key_row = _seed()
    _enabled(store)
    _balance(database, credits=50_000_000, reserved=38_000_000)
    assert _reason() == "above_threshold"


@pytest.mark.parametrize(("held", "reason"), [(0, "claimed"), (48_000_000, "above_threshold")])
def test_the_claim_decides_on_the_balance_the_check_read(held: int, reason: str) -> None:
    """A grant between the check and the claim cannot charge a card whose
    balance sits unspent in a lease."""
    store, database, _key_row = _seed()
    account = _enabled(store)
    _balance(database, credits=50_000_000, reserved=48_000_000)
    if held:
        _seed_leases(database, WORKSPACE, (("open", ((0, held, 0),)),))
    assert store.claim_auto_refill(account, candidate="refill-key", payload_hash="h")[0] == reason


def test_the_claim_reads_the_leases_before_the_credit_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The order the fast-path auditor's commit takes them in."""
    store, database, _key_row = _seed()
    account = _enabled(store)
    _balance(database, credits=50_000_000, reserved=48_000_000)
    order: list[str] = []
    lease_held, balance = type(store)._lease_held_from, type(store)._refill_balance_from

    def leases(self: Any, *args: Any) -> Any:
        order.append("leases")
        return lease_held(self, *args)

    def credits(self: Any, *args: Any) -> Any:
        order.append("credits")
        return balance(self, *args)

    monkeypatch.setattr(type(store), "_lease_held_from", leases)
    monkeypatch.setattr(type(store), "_refill_balance_from", credits)
    store.claim_auto_refill(account, candidate="refill-key", payload_hash="h")
    assert order[:2] == ["leases", "credits"]


# Where the pass runs (main.py).


def test_the_started_pass_runs_every_interval_and_survives_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio

    settings = Settings(environment="test", service_surface="combined", stripe_secret_key=STRIPE_TEST_KEY)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    (started,) = [s for s in app.router.on_startup if getattr(s, "__name__", "") == "_start_refill_follow_ups"]
    follow_ups = refill_followups.FOLLOW_UPS
    passes: list[Any] = []
    sleeps: list[float] = []
    tasks: list[Any] = []

    def run_pass(given: Any) -> refill_followups.PassResult:
        passes.append(given)
        if len(passes) == 1:
            raise RuntimeError("store unavailable")
        if len(passes) == 3:
            raise asyncio.CancelledError
        return refill_followups.PassResult()

    async def sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) > len(passes):
            raise AssertionError("the loop slept without running a pass")

    monkeypatch.setattr(follow_ups, "run_pass", run_pass)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(asyncio, "create_task", tasks.append)
    asyncio.run(started())
    assert follow_ups.enabled and len(tasks) == 1
    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
        asyncio.run(tasks[0])
    assert passes == [settings] * 3
    assert sleeps == [refill_followups.PASS_INTERVAL_SECONDS] * 2
    assert "auto-refill follow-up pass failed" in caplog.text


@pytest.mark.parametrize(("surface", "stripe", "runs"), [
    ("combined", STRIPE_TEST_KEY, True),
    ("control", STRIPE_TEST_KEY, True),
    ("combined", "", False),
    ("internal", STRIPE_TEST_KEY, False),
])
def test_the_pass_runs_only_where_payments_are_owned(surface: str, stripe: str, runs: bool) -> None:
    settings = Settings(environment="test", service_surface=surface, stripe_secret_key=stripe)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    names = [getattr(started, "__name__", "") for started in app.router.on_startup]
    assert ("_start_refill_follow_ups" in names) is runs
