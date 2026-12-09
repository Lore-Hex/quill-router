"""Auto-refill after a settle the fast path or the async wire took.

Today's settle checks its workspace's auto-refill once its charge is booked,
right after the answer (routes/internal/gateway._schedule_auto_refill). A
leased settle (the lease's auditor books it a moment after its owner decides
it) and an async settle (the settle drain books it) answered before their
booking, so neither ever refilled.

The settle path now notes them in memory (services/refill_followups), and a
pass makes each check once the charge is booked: an accepted settle once its
authorization reads settled, and a workspace on two balances, available
(counting what its leases reserve unspent as spent) and that plus the lease
headroom. It charges below the threshold with the headroom added, stops at
or above it with none added, and checks again between the two."""

from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests import test_async_settle_handler as async_tests
from tests import test_settle_outbox_drain as drain_tests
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
from trusted_router.services import auto_refill, refill_followups
from trusted_router.services import settle_outbox_drain as drain_mod
from trusted_router.services.refill_followups import (
    RECHECK_SECONDS,
    RETRYABLE_RECHECKS,
    SETTING_TTL_SECONDS,
    UNBOOKED_GIVE_UP_SECONDS,
    UNBOOKED_POLL_SECONDS,
    RefillFollowUps,
)
from trusted_router.services.settle_outbox_apply import ApplyOutcome
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_models import CreditAccount, GatewayAuthorization, SettleOutboxRow
from trusted_router.typed_balance import refill_balance
from trusted_router.types import UsageType

env = async_tests.env

THRESHOLD = 10_000_000
# Only ever compared with "": no request leaves the test.
STRIPE_TEST_KEY = "sk_test_followups"  # noqa: S105 - not a credential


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


# The pass (services/refill_followups.RefillFollowUps), over a store and
# clock of its own.


class World:
    """The store the pass reads, its clock, and the charges it asks for."""

    def __init__(self) -> None:
        self.clock = 1_000.0
        self.accounts: dict[str, CreditAccount] = {WORKSPACE: _account()}
        self.authorizations: dict[str, GatewayAuthorization] = {}
        self.balances: dict[str, tuple[int, int]] = {WORKSPACE: (2_000_000, 0)}
        self.reads: list[tuple[str, str]] = []
        self.charges: list[tuple[str, str | None]] = []
        # "account", "authorization", or "account:<workspace>".
        self.failing: set[str] = set()
        self.outcome = auto_refill.AutoRefillOutcome(fired=True, reason="charged")
        self.during_charge: Any = None
        self.during_read: Any = None
        self.follow_ups = RefillFollowUps(clock=lambda: self.clock)
        self.follow_ups.enable()

    def get_credit_account(self, workspace_id: str) -> CreditAccount | None:
        self.reads.append(("account", workspace_id))
        if "account" in self.failing or f"account:{workspace_id}" in self.failing:
            raise RuntimeError("store unavailable")
        return self.accounts.get(workspace_id)

    def get_gateway_authorization(self, authorization_id: str) -> GatewayAuthorization | None:
        self.reads.append(("authorization", authorization_id))
        if self.during_read is not None:
            self.during_read()
        if "authorization" in self.failing:
            raise RuntimeError("store unavailable")
        return self.authorizations.get(authorization_id)

    def balance(self, workspace_id: str, *, store: Any = None) -> tuple[int, int] | None:
        self.reads.append(("balance", workspace_id))
        return self.balances.get(workspace_id)

    def charge(self, workspace_id: str, *, settings: Any, idempotency_key: str | None = None) -> Any:
        self.charges.append((workspace_id, idempotency_key))
        if self.during_charge is not None:
            self.during_charge()
        return self.outcome

    def run(self, *, errors: int = 0) -> refill_followups.PassResult:
        """One pass; it must count exactly ``errors`` failures, so a fault the
        pass swallows (it logs and goes on) still fails the test."""
        result = self.follow_ups.run_pass(Settings(environment="test"))
        assert result.errors == errors, result
        return result

    def count(self, kind: str, key: str) -> int:
        return self.reads.count((kind, key))

    def booked(self, workspace_id: str = WORKSPACE) -> str | None:
        followed = self.follow_ups._work.get(workspace_id)
        return None if followed is None else followed.booked

    def unbooked(self, workspace_id: str = WORKSPACE) -> list[str]:
        followed = self.follow_ups._work.get(workspace_id)
        return [] if followed is None else list(followed.unbooked)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    state = World()
    monkeypatch.setattr(storage, "STORE", state)
    monkeypatch.setattr(typed_balance, "refill_balance", state.balance)
    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", state.charge)
    return state


def test_a_note_does_nothing_where_no_pass_runs() -> None:
    follow_ups = RefillFollowUps()
    follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    follow_ups.note(WORKSPACE, "auth-other", booked=False)
    follow_ups.note_booked("auth-third")
    assert follow_ups.pending() == 0


def test_a_booked_settle_below_the_threshold_with_its_headroom_charges(
    world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    # 2 available and 3 held: 5 is below 10 even with the headroom counted.
    world.balances[WORKSPACE] = (2_000_000, 3_000_000)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    with caplog.at_level(logging.INFO):
        result = world.run()
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]
    assert (result.checks, result.charges, result.rechecks) == (1, 1, 0)
    assert world.follow_ups.pending() == 0
    assert "auto_refill.follow_up_checked authorization_id=auth-refill reason=charged" in caplog.text


def test_a_booked_settle_at_the_threshold_with_no_headroom_is_done(world: World) -> None:
    """Not below the threshold even with every lease's headroom counted as
    spent: no charge a lease decided can take it below."""
    world.balances[WORKSPACE] = (THRESHOLD, 5_000_000)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    assert world.run().rechecks == 0
    assert world.charges == []
    assert world.follow_ups.pending() == 0


@pytest.mark.parametrize(("settled_balance", "charged"), [
    # The auditor books the decided charge: the headroom shrinks by it.
    ((5_000_000, 3_000_000), True),
    # The lease returns its headroom: what was reserved is available again.
    ((13_000_000, 0), False),
])
def test_between_the_two_balances_the_workspace_is_checked_again_until_one_holds(
    world: World, settled_balance: tuple[int, int], charged: bool,
) -> None:
    world.balances[WORKSPACE] = (5_000_000, 8_000_000)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    assert world.run().rechecks == 1
    assert world.charges == [] and world.booked() == "auth-refill"
    # Not again before its time.
    world.clock += RECHECK_SECONDS[0] - 0.5
    assert world.run().checks == 0
    world.clock += 0.5
    assert world.run().rechecks == 1
    # The next wait is longer.
    world.clock += RECHECK_SECONDS[1] - 0.5
    assert world.run().checks == 0
    world.balances[WORKSPACE] = settled_balance
    world.clock += 0.5
    world.run()
    assert world.charges == ([(WORKSPACE, _key("auth-refill"))] if charged else [])
    assert world.follow_ups.pending() == 0


def test_a_charge_answered_retryable_is_made_again_a_few_times(world: World) -> None:
    world.outcome = auto_refill.AutoRefillOutcome(fired=False, reason="pending", retryable=True)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    for wait in (0.0, *RECHECK_SECONDS[:RETRYABLE_RECHECKS]):
        world.clock += wait
        world.run()
    assert len(world.charges) == RETRYABLE_RECHECKS + 1
    assert world.follow_ups.pending() == 0


def test_a_charge_answered_final_is_not_made_again(world: World) -> None:
    world.outcome = auto_refill.AutoRefillOutcome(fired=False, reason="stripe_error:card_declined")
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    world.run()
    world.clock += 60
    world.run()
    assert len(world.charges) == 1


def test_an_amount_of_one_microdollar_is_auto_refill_on(world: World) -> None:
    world.accounts[WORKSPACE] = _account(amount=1)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]


@pytest.mark.parametrize("account", [None, _account(enabled=False), _account(amount=0)])
def test_auto_refill_off_at_a_read_after_the_note_drops_its_settles(world: World, account: Any) -> None:
    if account is None:
        del world.accounts[WORKSPACE]
    else:
        world.accounts[WORKSPACE] = account
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    world.follow_ups.note(WORKSPACE, "auth-accepted", booked=False)
    result = world.run()
    assert result.dropped == 2 and world.follow_ups.pending() == 0
    # No authorization, balance or charge for a workspace with it off.
    assert world.reads == [("account", WORKSPACE)] and world.charges == []


def test_a_settle_noted_after_a_read_that_found_it_off_waits_for_the_next_read(world: World) -> None:
    world.accounts[WORKSPACE] = _account(enabled=False)
    world.follow_ups.note(WORKSPACE, "auth-early", booked=True)
    world.run()
    # Turned on in another process; this one's read is half a minute old.
    world.accounts[WORKSPACE] = _account()
    world.clock += 1
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    world.run()
    assert world.booked() == "auth-refill" and world.charges == []
    assert world.reads == [("account", WORKSPACE)]
    world.clock += SETTING_TTL_SECONDS
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]


def test_a_setting_saved_here_is_read_again_at_once(world: World) -> None:
    world.accounts[WORKSPACE] = _account(enabled=False)
    world.follow_ups.note(WORKSPACE, "auth-first", booked=True)
    world.run()
    world.accounts[WORKSPACE] = _account()
    world.clock += 1
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    world.follow_ups.setting_changed(WORKSPACE)
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]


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
            data={"enabled": "1", "threshold": "10", "amount": "30"},
            follow_redirects=False,
        )
    assert resp.status_code == 303 and resp.headers["location"] == "/console/credits?saved=1"
    assert set(follow_ups._settings) == {"ws-other"}


def test_an_accepted_settle_waits_for_its_booking(world: World) -> None:
    world.authorizations["auth-refill"] = _authorization(settled=False)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=False)
    # Not read before its first wait.
    world.run()
    assert ("authorization", "auth-refill") not in world.reads
    for wait in UNBOOKED_POLL_SECONDS[:3]:
        world.clock += wait
        world.run()
    assert world.reads.count(("authorization", "auth-refill")) == 3
    assert world.unbooked() == ["auth-refill"] and world.charges == []
    world.authorizations["auth-refill"] = _charged()
    world.clock += UNBOOKED_POLL_SECONDS[3]
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]
    assert world.follow_ups.pending() == 0


@pytest.mark.parametrize("authorization", [
    None,
    _authorization(settled=True, finalization_outcome="refunded", finalized_cost_microdollars=0),
    # A refund with no cost recorded is still a refund.
    _authorization(settled=True, finalization_outcome="refunded"),
    # A closed lease's reap with no heartbeat is recorded as settled at no cost.
    _authorization(settled=True, finalization_outcome="settled", finalized_cost_microdollars=0),
])
def test_an_accepted_settle_that_ended_uncharged_is_dropped(world: World, authorization: Any) -> None:
    if authorization is not None:
        world.authorizations["auth-refill"] = authorization
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=False)
    world.clock += UNBOOKED_POLL_SECONDS[0]
    assert world.run().dropped == 1
    assert world.charges == [] and world.follow_ups.pending() == 0


def test_an_accepted_settle_never_booked_stops_waiting(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.authorizations["auth-refill"] = _authorization(settled=False)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=False)
    world.authorizations["auth-younger"] = _authorization(id="auth-younger", settled=False)
    world.clock += 1
    world.follow_ups.note(WORKSPACE, "auth-younger", booked=False)
    # Four hours after the first note, to the second: the younger stays.
    world.clock = 1_000.0 + UNBOOKED_GIVE_UP_SECONDS
    with caplog.at_level(logging.WARNING):
        assert world.run().dropped == 1
    assert world.unbooked() == ["auth-younger"]
    assert "auto_refill.follow_up_gave_up authorization_id=auth-refill" in caplog.text


def test_the_latest_booked_settle_is_the_checks_key(world: World) -> None:
    world.authorizations["auth-old"] = _charged("auth-old")
    world.follow_ups.note(WORKSPACE, "auth-old", booked=False)
    world.clock += 1
    world.follow_ups.note(WORKSPACE, "auth-new", booked=True)
    world.clock += UNBOOKED_POLL_SECONDS[0]
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-new"))]


def test_a_settle_booked_during_a_check_is_checked_next(world: World) -> None:
    world.balances[WORKSPACE] = (5_000_000, 8_000_000)
    world.follow_ups.note(WORKSPACE, "auth-first", booked=True)
    world.run()
    world.balances[WORKSPACE] = (2_000_000, 0)
    world.outcome = auto_refill.AutoRefillOutcome(fired=False, reason="pending", retryable=True)
    world.during_charge = lambda: world.follow_ups.note(WORKSPACE, "auth-second", booked=True)
    world.clock += RECHECK_SECONDS[0]
    world.run()
    assert world.booked() == "auth-second"
    world.during_charge = None
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-first")), (WORKSPACE, _key("auth-second"))]


def test_a_pass_reads_a_bounded_amount_and_serves_every_workspace(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", 3)
    for n in range(4):
        workspace_id = f"ws-{n}"
        world.accounts[workspace_id] = _account(workspace_id=workspace_id)
        world.balances[workspace_id] = (THRESHOLD, 0)
        world.follow_ups.note(workspace_id, f"auth-{n}", booked=True)
    # Each workspace is a setting read, then an account and a balance read.
    first = world.run()
    assert first.reads == 3 and first.checks == 1
    world.run()
    world.run()
    world.run()
    assert world.follow_ups.pending() == 0 and world.follow_ups._work == {}
    assert sorted({w for kind, w in world.reads if kind == "balance"}) == ["ws-0", "ws-1", "ws-2", "ws-3"]


def test_a_workspace_served_waits_behind_the_others(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """One whose reads fail every pass does not starve the rest."""
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", 1)
    world.failing = {"account:ws-stuck"}
    world.follow_ups.note("ws-stuck", "auth-stuck", booked=True)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    world.run(errors=1)
    assert ("balance", WORKSPACE) not in world.reads
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]
    assert world.booked("ws-stuck") == "auth-stuck"


def test_a_failed_read_is_told_and_its_settle_kept(world: World, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        world.failing = {"account"}
        world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
        world.run(errors=1)
        assert "auto_refill.follow_up_setting_unread" in caplog.text and "RuntimeError" in caplog.text
        assert world.booked() == "auth-refill" and world.charges == []
        world.failing = {"authorization"}
        world.follow_ups.note(WORKSPACE, "auth-accepted", booked=False)
        world.clock += UNBOOKED_POLL_SECONDS[0]
        world.run(errors=1)
        assert "auto_refill.follow_up_authorization_unread authorization_id=auth-accepted" in caplog.text
        assert world.unbooked() == ["auth-accepted"]
        world.failing = set()
        world.authorizations["auth-accepted"] = _charged("auth-accepted")
        world.clock += UNBOOKED_POLL_SECONDS[1]
        world.run()
    assert world.unbooked() == [] and ("authorization", "auth-accepted") in world.reads


def test_a_failed_check_is_told_and_its_workspace_kept(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(_workspace_id: str, *, store: Any = None) -> Any:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(typed_balance, "refill_balance", fail)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert f"auto_refill.follow_up_failed workspace={WORKSPACE} error=RuntimeError" in caplog.text
    assert world.booked() == "auth-refill"


def test_a_settle_the_drain_booked_is_placed_under_its_workspace(world: World) -> None:
    world.authorizations["auth-refill"] = _charged()
    world.authorizations["auth-refunded"] = _authorization(
        id="auth-refunded", settled=True, finalization_outcome="refunded", finalized_cost_microdollars=0,
    )
    world.authorizations["auth-unsettled"] = _authorization(id="auth-unsettled", settled=False)
    for authorization_id in ("auth-refill", "auth-refunded", "auth-unsettled", "auth-missing"):
        world.follow_ups.note_booked(authorization_id)
    assert world.run().dropped == 3
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]
    assert world.follow_ups.pending() == 0


def test_a_settle_the_drain_booked_whose_read_failed_is_placed_later(
    world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note_booked("auth-refill")
    world.failing = {"authorization"}
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert "auto_refill.follow_up_authorization_unread authorization_id=auth-refill error=RuntimeError" in caplog.text
    assert world.follow_ups.pending() == 1 and world.charges == []
    world.failing = set()
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]


def test_the_follow_ups_keep_their_memory_bounded(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(refill_followups, "MAX_UNBOOKED_PER_WORKSPACE", 2)
    monkeypatch.setattr(refill_followups, "MAX_WORKSPACES", 1)
    for n in range(3):
        world.follow_ups.note(WORKSPACE, f"auth-{n}", booked=False)
    # The oldest goes.
    assert world.unbooked() == ["auth-1", "auth-2"]
    world.follow_ups.note("ws-other", "auth-other", booked=True)
    assert "ws-other" not in world.follow_ups._work
    world.follow_ups.note_booked("auth-third")
    world.follow_ups.note_booked("auth-fourth")
    assert set(world.follow_ups._unplaced) == {"auth-third"}
    with caplog.at_level(logging.WARNING):
        world.run()
    assert "auto_refill.follow_up_overflow dropped=3" in caplog.text
    # Read setting answers are kept no longer than they are trusted.
    world.clock += SETTING_TTL_SECONDS
    world.follow_ups._work.clear()
    world.run()
    assert world.follow_ups._settings == {}


def test_a_workspace_turned_off_before_its_check_is_not_charged(world: World) -> None:
    world.follow_ups.note(WORKSPACE, "auth-accepted", booked=False)
    world.run()
    world.authorizations["auth-accepted"] = _charged("auth-accepted")
    world.accounts[WORKSPACE] = _account(enabled=False)
    world.clock += UNBOOKED_POLL_SECONDS[0]
    world.run()
    assert world.charges == [] and world.follow_ups.pending() == 0


@pytest.mark.parametrize(("authorization", "uncharged"), [
    (_authorization(settled=False), False),
    (_authorization(settled=False, finalization_outcome="refunded", finalized_cost_microdollars=0), False),
    (_authorization(settled=True, finalization_outcome="refunded", finalized_cost_microdollars=306), True),
    (_authorization(settled=True, finalization_outcome="refunded"), True),
    (_authorization(settled=True, finalization_outcome="settled", finalized_cost_microdollars=0), True),
    (_authorization(settled=True, finalization_outcome="settled"), True),
    (_charged(), False),
])
def test_settled_without_charge(authorization: GatewayAuthorization, uncharged: bool) -> None:
    assert refill_followups.settled_without_charge(authorization) is uncharged


def test_a_note_without_a_workspace_or_authorization_is_ignored(world: World) -> None:
    for workspace_id, authorization_id in ((None, "auth-refill"), ("", "auth-refill"), (WORKSPACE, None),
                                           (WORKSPACE, "")):
        world.follow_ups.note(workspace_id, authorization_id, booked=True)
        world.follow_ups.note(workspace_id, authorization_id, booked=False)
    world.follow_ups.note_booked(None)
    world.follow_ups.note_booked("")
    assert world.follow_ups.pending() == 0 and world.follow_ups._work == {}


def test_pending_counts_every_settle_noted(world: World) -> None:
    world.follow_ups.note(WORKSPACE, "auth-booked", booked=True)
    world.follow_ups.note(WORKSPACE, "auth-a", booked=False)
    world.follow_ups.note(WORKSPACE, "auth-b", booked=False)
    world.follow_ups.note("ws-other", "auth-c", booked=False)
    world.follow_ups.note_booked("auth-d")
    assert world.follow_ups.pending() == 5


def test_a_settle_noted_booked_after_its_acceptance_is_no_longer_waited_on(world: World) -> None:
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=False)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    assert world.unbooked() == [] and world.booked() == "auth-refill"
    world.run()
    assert ("authorization", "auth-refill") not in world.reads
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]


def _between(world: World) -> None:
    """auth-first booked at 1000 and checked between the two balances: its
    next check is due at 1005."""
    world.balances[WORKSPACE] = (5_000_000, 8_000_000)
    world.follow_ups.note(WORKSPACE, "auth-first", booked=True)
    assert world.run().rechecks == 1


def test_a_settle_booked_while_a_workspace_waits_is_checked_at_once(world: World) -> None:
    _between(world)
    world.clock += 1
    world.follow_ups.note(WORKSPACE, "auth-second", booked=True)
    assert world.run().checks == 1
    # Its own waits start again from the first.
    world.clock += RECHECK_SECONDS[0] - 0.5
    assert world.run().checks == 0
    world.clock += 0.5
    world.balances[WORKSPACE] = (2_000_000, 0)
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-second"))]


def test_a_settle_the_drain_booked_while_a_workspace_waits_is_checked_at_once(world: World) -> None:
    _between(world)
    world.clock += 1
    world.authorizations["auth-second"] = _charged("auth-second")
    world.follow_ups.note_booked("auth-second")
    assert world.run().checks == 1
    world.clock += RECHECK_SECONDS[0] - 0.5
    assert world.run().checks == 0
    world.clock += 0.5
    world.balances[WORKSPACE] = (2_000_000, 0)
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-second"))]


def test_an_older_settle_placed_after_a_newer_one_keeps_the_newer_key(world: World) -> None:
    world.authorizations["auth-old"] = _charged("auth-old")
    world.follow_ups.note_booked("auth-old")
    world.failing = {"authorization"}
    world.run(errors=1)
    world.failing = set()
    world.clock += 5
    world.follow_ups.note(WORKSPACE, "auth-new", booked=True)
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-new"))]


def test_an_older_settle_booked_after_a_finished_check_is_checked(world: World) -> None:
    """The check after auth-new found the workspace above its level; auth-old,
    accepted before it, is booked later and gets a check of its own."""
    world.authorizations["auth-old"] = _authorization(id="auth-old", settled=False)
    world.follow_ups.note(WORKSPACE, "auth-old", booked=False)
    world.clock += 1
    world.balances[WORKSPACE] = (THRESHOLD, 0)
    world.follow_ups.note(WORKSPACE, "auth-new", booked=True)
    world.run()
    assert world.booked() is None and world.unbooked() == ["auth-old"]
    world.authorizations["auth-old"] = _charged("auth-old")
    world.balances[WORKSPACE] = (2_000_000, 0)
    world.clock += UNBOOKED_POLL_SECONDS[0]
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-old"))]


def test_an_older_settle_drain_booked_after_a_finished_check_is_checked(world: World) -> None:
    world.authorizations["auth-old"] = _charged("auth-old")
    world.follow_ups.note_booked("auth-old")
    world.failing = {"authorization"}
    world.run(errors=1)
    world.failing = set()
    world.clock += 1
    world.balances[WORKSPACE] = (THRESHOLD, 0)
    world.follow_ups.note("ws-other", "auth-other", booked=False)
    world.follow_ups.note(WORKSPACE, "auth-new", booked=True)
    # auth-old is read first and placed under the workspace before its check.
    world.balances[WORKSPACE] = (2_000_000, 0)
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-new"))]


def test_a_settle_the_drain_booked_after_a_read_that_found_it_off_waits_for_the_next_read(world: World) -> None:
    world.accounts[WORKSPACE] = _account(enabled=False)
    world.follow_ups.note(WORKSPACE, "auth-early", booked=False)
    world.run()
    world.accounts[WORKSPACE] = _account()
    world.clock += 1
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note_booked("auth-refill")
    world.run()
    assert world.booked() == "auth-refill" and world.charges == []
    world.clock += SETTING_TTL_SECONDS
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-refill"))]


def test_a_setting_read_is_trusted_for_exactly_its_ttl(world: World) -> None:
    world.authorizations["auth-refill"] = _authorization(settled=False)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=False)
    world.run()
    assert world.count("account", WORKSPACE) == 1
    world.clock = 1_000.0 + SETTING_TTL_SECONDS - 0.5
    world.run()
    assert world.count("account", WORKSPACE) == 1
    world.clock = 1_000.0 + SETTING_TTL_SECONDS
    world.run()
    assert world.count("account", WORKSPACE) == 2


def test_an_accepted_settle_is_read_on_its_backoff(world: World) -> None:
    world.authorizations["auth-refill"] = _authorization(settled=False)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=False)
    due = 1_000.0
    for polls, wait in enumerate((*UNBOOKED_POLL_SECONDS, UNBOOKED_POLL_SECONDS[-1], UNBOOKED_POLL_SECONDS[-1])):
        due += wait
        world.clock = due - 0.5
        world.run()
        assert world.count("authorization", "auth-refill") == polls, (polls, world.clock)
        world.clock = due
        world.run()
        assert world.count("authorization", "auth-refill") == polls + 1, (polls, world.clock)


def test_a_workspace_between_the_balances_is_checked_on_its_backoff(world: World) -> None:
    world.balances[WORKSPACE] = (5_000_000, 8_000_000)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    world.run()
    due = 1_000.0
    for checks, wait in enumerate((*RECHECK_SECONDS, RECHECK_SECONDS[-1], RECHECK_SECONDS[-1]), start=1):
        due += wait
        world.clock = due - 0.5
        world.run()
        assert world.count("balance", WORKSPACE) == checks, (checks, world.clock)
        world.clock = due
        assert world.run().rechecks == 1
        assert world.count("balance", WORKSPACE) == checks + 1, (checks, world.clock)
    assert world.charges == []


def test_a_balance_whose_sum_is_the_threshold_is_not_below_it(world: World) -> None:
    world.balances[WORKSPACE] = (THRESHOLD - 1, 1)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    assert world.run().rechecks == 1
    assert world.charges == []


def test_a_workspace_with_no_balance_is_done(world: World) -> None:
    del world.balances[WORKSPACE]
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    world.run()
    assert world.charges == [] and world.follow_ups.pending() == 0


def test_an_account_gone_by_the_check_is_done(world: World) -> None:
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=True)
    reads = 0
    accounts = world.get_credit_account

    def first_only(workspace_id: str) -> CreditAccount | None:
        nonlocal reads
        reads += 1
        return accounts(workspace_id) if reads == 1 else None

    world.get_credit_account = first_only  # type: ignore[method-assign]
    world.run()
    assert reads == 2 and world.charges == [] and world.follow_ups.pending() == 0


def test_a_pass_places_drain_booked_settles_within_its_reads(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", 1)
    for authorization_id in ("auth-a", "auth-b"):
        world.authorizations[authorization_id] = _charged(authorization_id)
        world.follow_ups.note_booked(authorization_id)
    world.run()
    assert world.count("authorization", "auth-a") == 1 and ("authorization", "auth-b") not in world.reads
    assert world.follow_ups.pending() == 2
    world.run()
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-b"))]


def test_a_pass_reads_accepted_settles_within_its_reads(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(refill_followups, "READS_PER_PASS", 2)
    for authorization_id in ("auth-a", "auth-b", "auth-c"):
        world.authorizations[authorization_id] = _authorization(id=authorization_id, settled=False)
        world.follow_ups.note(WORKSPACE, authorization_id, booked=False)
    world.clock += UNBOOKED_POLL_SECONDS[0]
    # A setting read, then one settle.
    assert world.run().reads == 2
    assert [world.count("authorization", a) for a in ("auth-a", "auth-b", "auth-c")] == [1, 0, 0]
    # The setting is still fresh: two settles.
    assert world.run().reads == 2
    assert [world.count("authorization", a) for a in ("auth-a", "auth-b", "auth-c")] == [1, 1, 1]


def test_a_settle_dropped_while_its_authorization_is_read_stays_dropped(world: World) -> None:
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=False)
    world.follow_ups.note(WORKSPACE, "auth-other", booked=False)
    world.during_read = lambda: world.follow_ups._work[WORKSPACE].unbooked.pop("auth-refill", None)
    world.clock += UNBOOKED_POLL_SECONDS[0]
    world.run()
    assert world.booked() is None and world.charges == []


def test_an_overflow_is_told_once(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(refill_followups, "MAX_WORKSPACES", 1)
    world.follow_ups.note(WORKSPACE, "auth-refill", booked=False)
    world.follow_ups.note("ws-other", "auth-other", booked=False)
    with caplog.at_level(logging.WARNING):
        world.run()
        assert "auto_refill.follow_up_overflow dropped=1" in caplog.text
        caplog.clear()
        world.run()
        assert "follow_up_overflow" not in caplog.text
        world.follow_ups.note("ws-third", "auth-third", booked=False)
        world.run()
        assert "auto_refill.follow_up_overflow dropped=1" in caplog.text


def test_a_settle_the_drain_booked_twice_is_one_settle(world: World, monkeypatch: pytest.MonkeyPatch,
                                                         caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(refill_followups, "MAX_WORKSPACES", 1)
    world.follow_ups.note_booked("auth-refill")
    world.follow_ups.note_booked("auth-refill")
    with caplog.at_level(logging.WARNING):
        world.run()
    assert "follow_up_overflow" not in caplog.text


def test_a_drain_booked_settle_with_no_room_for_its_workspace_is_dropped(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(refill_followups, "MAX_WORKSPACES", 1)
    world.follow_ups.note("ws-other", "auth-other", booked=False)
    world.authorizations["auth-refill"] = _charged()
    world.follow_ups.note_booked("auth-refill")
    with caplog.at_level(logging.WARNING):
        world.run()
    assert WORKSPACE not in world.follow_ups._work and world.follow_ups._unplaced == {}
    # Never followed: its setting was not read and nothing was charged.
    assert world.count("account", WORKSPACE) == 0 and world.charges == []
    assert "auto_refill.follow_up_overflow dropped=1" in caplog.text


def test_an_older_settle_booked_late_keeps_the_newer_key_and_restarts_its_waits(world: World) -> None:
    """auth-x was accepted before auth-a, which is booked and checked first;
    auth-x's later booking checks the workspace at once, under the newer key."""
    world.authorizations["auth-x"] = _authorization(id="auth-x", settled=False)
    world.authorizations["auth-a"] = _authorization(id="auth-a", settled=False)
    world.clock = 999.0
    world.follow_ups.note(WORKSPACE, "auth-x", booked=False)
    world.clock = 1_000.0
    world.follow_ups.note(WORKSPACE, "auth-a", booked=False)
    world.clock = 1_004.0
    world.run()
    assert world.count("authorization", "auth-x") == 1 and world.count("authorization", "auth-a") == 0
    world.authorizations["auth-a"] = _charged("auth-a")
    world.balances[WORKSPACE] = (5_000_000, 8_000_000)
    world.clock = 1_005.0
    assert world.run().rechecks == 1
    world.clock = 1_010.0
    assert world.run().rechecks == 1
    # The next check is due at 1020; auth-x's booking at 1014 brings it forward.
    world.authorizations["auth-x"] = _charged("auth-x")
    world.clock = 1_014.0
    assert world.run().checks == 1 and world.booked() == "auth-a"
    world.clock = 1_019.0
    world.balances[WORKSPACE] = (2_000_000, 0)
    world.run()
    assert world.charges == [(WORKSPACE, _key("auth-a"))]


# The settles noted: the leased settle (gateway._settle_leased_authorization).


@pytest.fixture
def follow_ups() -> RefillFollowUps:
    """This process's follow-ups, turned on as on the surface that owns
    payments."""
    refill_followups.FOLLOW_UPS.enable()
    return refill_followups.FOLLOW_UPS


def _noted(follow_ups: RefillFollowUps) -> dict[str, tuple[str | None, list[str]]]:
    return {w: (f.booked, list(f.unbooked)) for w, f in follow_ups._work.items()}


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


def test_a_decided_leased_settle_is_noted_and_then_checked(
    door: _Door, follow_ups: RefillFollowUps, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, intent, _data = _leased(_combined())
    authorization_id = intent["authorization_id"]
    authorization = store.get_gateway_authorization(authorization_id)
    assert authorization is not None and authorization.finalization_outcome == "settled"
    assert _noted(follow_ups) == {WORKSPACE: (authorization_id, [])}
    # Nothing rides the intent on this surface.
    assert intent["auto_refill_workspace_id"] is None
    # The pass, on the real store: below the threshold, it charges.
    store._write_entity("credit", WORKSPACE, _account())
    _balance(database, credits=12_000_000, reserved=5_000_000)
    charges: list[tuple[str, str | None]] = []

    def charge(workspace_id: str, **kwargs: Any) -> auto_refill.AutoRefillOutcome:
        charges.append((workspace_id, kwargs["idempotency_key"]))
        return auto_refill.AutoRefillOutcome(fired=True, reason="charged")

    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", charge)
    follow_ups.run_pass(_combined())
    assert charges == [(WORKSPACE, _key(authorization_id))]


@pytest.mark.parametrize(("charge", "noted"), [(0, False), (1, True)])
def test_a_won_leased_settle_is_noted_only_with_a_charge(
    door: _Door, follow_ups: RefillFollowUps, charge: int, noted: bool,
) -> None:
    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": charge}
    _store, _database, intent, _data = _leased(_combined())
    assert _noted(follow_ups) == ({WORKSPACE: (intent["authorization_id"], [])} if noted else {})


@pytest.mark.parametrize("answer", [
    {"Status": "recorded"},
    {"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True},
    {"Status": "won", "Kind": "refund", "Charge": 0},
])
def test_an_undecided_or_uncharged_leased_settle_is_not_noted(
    door: _Door, follow_ups: RefillFollowUps, answer: dict[str, Any],
) -> None:
    """The drain notes an undecided one once it books it (below)."""
    door.answers["/v1/settle"] = answer
    _leased(_combined())
    assert _noted(follow_ups) == {}


def test_a_leased_settle_whose_records_fail_is_not_noted(
    door: _Door, follow_ups: RefillFollowUps, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _database, key = _seed()

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("records unavailable")

    monkeypatch.setattr(store, "typed_finalize_leased_result", fail)
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_combined())["data"]
    assert data["disposition"] == "intent_durable"
    assert _noted(follow_ups) == {}


@pytest.mark.parametrize("answer", [None, {"Status": "recorded"}])
def test_a_leased_refund_is_not_noted(door: _Door, follow_ups: RefillFollowUps, answer: Any) -> None:
    if answer is not None:
        door.answers["/v1/refund"] = answer
    _leased(_combined(), success=False)
    assert _noted(follow_ups) == {}


@pytest.mark.parametrize(("usage_type", "customer_billing_event"), [("BYOK", True), ("Credits", False)])
def test_a_leased_settle_not_billed_to_a_customers_credits_is_not_noted(
    door: _Door, follow_ups: RefillFollowUps, usage_type: str, customer_billing_event: bool,
) -> None:
    """Today's check follows customer credit settles only."""
    store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    intent = SettleOutboxRow(
        authorization_id=authorization.id, intent_kind="settle", settle_origin="typed", actual_cost_micro=306,
        selected_usage_type=usage_type, reservation_id=authorization.credit_reservation_id,
    )
    gateway._settle_leased_authorization(
        authorization, settings=_combined(), success=True, actual_cost=306, selected_usage_type=usage_type,
        generation=None, refund_benchmark=None, settle_intent=intent, typed_store=gateway.typed_billing_store(store),
        background_tasks=None, customer_billing_event=customer_billing_event, generation_model_id=MODEL,
        generation_provider="anthropic",
    )
    settled = store.get_gateway_authorization(authorization.id)
    assert settled is not None and settled.settled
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
    assert _noted(follow_ups) == {"ws-v1": (None, [auth.id])}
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
    assert _noted(follow_ups) == {"ws-v1": (None, [auth.id])}


def test_a_synchronous_settle_is_noted_booked(env: Any, follow_ups: RefillFollowUps) -> None:
    body, auth, _key_row = prepare(env)
    result = call(env, body, synchronous=True)
    assert result.status_code == 200 and result.view["settlement_status"] == "settled"
    assert _noted(follow_ups) == {"ws-v1": (auth.id, [])}


def test_an_async_refund_is_not_noted(env: Any, follow_ups: RefillFollowUps) -> None:
    body, _auth, _key_row = prepare(env, kind="refund")
    assert call(env, body).status_code == 202
    assert _noted(follow_ups) == {}


@pytest.mark.parametrize(("kind", "status", "cost", "noted"), [
    ("settle", "pending", 2, (None, ["auth-refill"])),
    ("settle", "settled", 2, ("auth-refill", [])),
    ("settle", "settled", 1, ("auth-refill", [])),
    ("settle", "settled", 0, None),
    ("settle", "settled", None, None),
    ("settle", "refunded", 0, None),
    ("settle", "failed", 2, None),
    ("refund", "pending", 0, None),
    ("refund", "settled", 0, None),
])
def test_note_refill_notes_a_settle_by_its_answer(
    follow_ups: RefillFollowUps, kind: str, status: str, cost: int | None, noted: Any,
) -> None:
    row = SettleOutboxRow(
        authorization_id="auth-refill", intent_kind=kind, settle_origin="typed", actual_cost_micro=cost or 0,
        selected_usage_type="Credits", async_version=1, workspace_id="ws-v1",
    )
    view = {"settlement_status": status, "cost_microdollars": cost}
    handler.note_refill(handler.SettlementResponse({}, status_code=200, row=row, view=view))
    handler.note_refill(handler.JSONResponse({}, status_code=503))
    assert _noted(follow_ups) == ({} if noted is None else {"ws-v1": noted})


# The settle drain (services/settle_outbox_drain._note_refill).


@pytest.mark.parametrize(("changes", "noted"), [
    ({"workspace_id": "ws-v1", "async_version": 1}, {"ws-v1": ("auth-refill", [])}),
    ({}, "unplaced"),
    ({"selected_usage_type": "BYOK"}, None),
    ({"actual_cost_micro": 0}, None),
    ({"actual_cost_micro": 1, "workspace_id": "ws-v1"}, {"ws-v1": ("auth-refill", [])}),
    ({"selected_usage_type": None}, None),
])
def test_the_drain_notes_a_credit_settle_it_booked(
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
