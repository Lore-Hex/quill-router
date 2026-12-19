"""The checks that follow the settles a lease's auditor wrote: their claims, what
each check does, and what is told of (docs/design/fast-admission-terminals.md,
section 4.5). conformance/test_settle_followups_native has the claims on Spanner.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest
from google.api_core.exceptions import ServiceUnavailable

from tests import settle_followup_cases as cases
from tests.settle_followup_cases import NOW, TODAY, TOMORROW, Rows, Table
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.services import budget_alerts, settle_followup_drain
from trusted_router.services.auto_refill import AutoRefillOutcome
from trusted_router.services.settle_followup_drain import drain_settle_followups
from trusted_router.storage import STORE
from trusted_router.synthetic import fleet

SETTINGS = Settings(environment="test", stripe_secret_key="sk_test_dummy")  # noqa: S106 - fixture key.
CHARGED = AutoRefillOutcome(fired=True, reason="charged")
PENDING = AutoRefillOutcome(fired=False, reason="pending", retryable=True)
CHANGED = AutoRefillOutcome(fired=False, reason="account_changed", retryable=True)
CASES = (*cases.CASES, cases.a_stalled_claim_cannot_finish_a_rewritten_key_row,
         cases.a_stalled_claim_cannot_requeue_a_rewritten_key_row)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__)
def test_the_claims_hold(case: Callable[[Table], None]) -> None:
    case(Table(Rows()))


class Drain:
    """A workspace with a key on a budget that only alerts, and what its checks did."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.user = STORE.ensure_user("owner@example.com")
        self.workspace = STORE.list_workspaces_for_user(self.user.id)[0].id
        self.key = self.new_key()
        self.table = Table(Rows(), self.workspace, self.key)
        self.mail: list[Any] = []
        self.refills: list[str] = []
        self.outcomes: list[Any] = []
        self.milestones: list[tuple[Any, ...]] = []
        monkeypatch.setattr(budget_alerts, "get_email_service", lambda _settings: MagicMock(
            send=lambda message: self.mail.append(message) or True))
        monkeypatch.setattr(settle_followup_drain, "maybe_charge_after_settle", self._refill)
        monkeypatch.setattr(
            settle_followup_drain, "record_successful_api_call_safely",
            lambda workspace, *, model, provider, occurred_at: self.milestones.append(
                (workspace, model, provider, occurred_at)))

    def new_key(self, **limits: Any) -> str:
        limits = limits or {"limit_daily_microdollars": 1_000, "limit_monthly_microdollars": 20_000}
        return STORE.create_api_key(
            workspace_id=self.workspace, name="k", creator_user_id=self.user.id,
            **{"budget_alert_only": True, **limits})[1].hash

    def _refill(self, workspace: str, *, settings: Settings, idempotency_key: str) -> AutoRefillOutcome:
        assert workspace == self.workspace and settings is SETTINGS
        self.refills.append(idempotency_key)
        outcome = self.outcomes.pop(0) if self.outcomes else CHARGED
        if isinstance(outcome, Exception):
            raise outcome
        return outcome() if callable(outcome) else outcome

    def run(self) -> dict[str, int]:
        return drain_settle_followups(SETTINGS, queue=self.table.queue)

    def refill(self, generation: int) -> str:
        return f"auto-refill-followup:{self.workspace}:{generation}"


@pytest.fixture
def drain(monkeypatch: pytest.MonkeyPatch) -> Drain:
    STORE.reset()
    return Drain(monkeypatch)


def _alerts(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [each.getMessage() for each in caplog.records if each.getMessage().startswith("ALERT ")]


# -- the workspace's check -----------------------------------------------------


def test_a_workspaces_check_is_a_refill_and_its_milestone(drain: Drain) -> None:
    drain.table.batch(model="b/y", provider="b", called_at=NOW - dt.timedelta(seconds=9))
    assert drain.run() == {"finished": 1}
    assert drain.refills == [drain.refill(1)]
    assert drain.milestones == [(drain.workspace, "b/y", "b", "2026-12-19T23:59:41+00:00")]
    assert drain.run() == {} and len(drain.refills) == 1


def test_two_refills_a_generation_apart_have_two_keys(drain: Drain) -> None:
    for generation in (1, 2):
        drain.table.batch()
        assert drain.run() == {"finished": 1}
        assert drain.refills[-1] == drain.refill(generation)


@pytest.mark.parametrize(("outcome", "wait", "attempts"), [
    (PENDING, 300, 1), (CHANGED, 60, 0), (RuntimeError("store"), 300, 1),
])
def test_a_check_to_be_made_again_keeps_its_key_and_records_no_second_milestone(
    drain: Drain, outcome: Any, wait: int, attempts: int,
) -> None:
    drain.outcomes = [outcome]
    drain.table.batch()
    assert drain.run() == {"put_off": 1}
    row = drain.table.row()
    assert row is not None and (row["due_at"], row["attempts"]) == (NOW + dt.timedelta(seconds=wait), attempts)
    drain.table.now += dt.timedelta(seconds=wait - 1)
    assert drain.run() == {}
    drain.table.now += dt.timedelta(seconds=1)
    assert drain.run() == {"finished": 1}
    assert drain.refills == [drain.refill(1)] * 2
    assert len(drain.milestones) == (2 if attempts == 0 else 1)


def test_a_settle_written_while_a_payment_is_pending_is_checked_under_a_new_key(drain: Drain) -> None:
    def meanwhile() -> AutoRefillOutcome:
        drain.table.batch()
        return PENDING

    drain.outcomes = [meanwhile]
    drain.table.batch()
    assert drain.run() == {"asked_again": 1}
    assert drain.run() == {"finished": 1}
    assert drain.refills == [drain.refill(1), drain.refill(2)]


def test_a_check_is_given_up_after_twelve_and_told_of(drain: Drain, caplog: pytest.LogCaptureFixture) -> None:
    drain.outcomes = [PENDING] * 11 + [CHANGED] * 3 + [PENDING]
    drain.table.batch()
    for _ in range(14):
        assert drain.run() == {"put_off": 1}
        drain.table.now += dt.timedelta(seconds=300)
    assert not [each for each in _alerts(caplog) if "exhausted" in each]
    assert drain.run() == {"finished": 1}
    (told,) = [each for each in _alerts(caplog) if "exhausted" in each]
    assert f"workspace_id={drain.workspace} window=none reason=pending" in told
    # The next settle's check starts anew.
    drain.table.batch()
    assert drain.run() == {"finished": 1} and drain.refills[-1] == drain.refill(2)


def test_a_refill_is_charged_once_for_each_time_the_balance_falls(
    drain: Drain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the real check: a pending payment stops the next generation's charge,
    and a worker that stopped after it charged offers Stripe the same key."""
    from trusted_router.services import auto_refill

    monkeypatch.setattr(settle_followup_drain, "maybe_charge_after_settle", auto_refill.maybe_charge_after_settle)
    STORE.update_auto_refill_settings(
        drain.workspace, enabled=True, threshold_microdollars=5_000_000, amount_microdollars=20_000_000)
    STORE.set_stripe_customer(drain.workspace, customer_id="cus_1", payment_method_id="pm_1")
    STORE.settle(STORE.reserve(drain.workspace, "kh", 9_000_000).id, 9_000_000)
    create = MagicMock(return_value=MagicMock(id="pi_1"))
    monkeypatch.setattr("stripe.PaymentIntent.create", create)
    drain.table.batch()
    assert drain.run() == {"finished": 1}
    assert create.call_args.kwargs["idempotency_key"] == drain.refill(1)
    drain.table.batch()
    assert drain.run() == {"put_off": 1} and create.call_count == 1


# -- a key's check -------------------------------------------------------------


def test_a_single_settle_over_the_budget_is_told_of_once(drain: Drain) -> None:
    """Nothing comes after it, and its records are written after its answer."""
    drain.table.batch(windows={("daily", TODAY): 1_000, ("monthly", TODAY.replace(day=1)): 19_999})
    assert drain.run() == {"finished": 3}
    (message,) = drain.mail
    assert message.to == "owner@example.com" and "daily" in message.subject
    for total in (1_000, 1_500):
        drain.table.batch(windows={("daily", TODAY): total})
        assert drain.run() == {"finished": 2} and len(drain.mail) == 1


def test_one_mail_tells_of_all_the_windows_a_settle_crossed(drain: Drain) -> None:
    drain.table.batch(windows={("daily", TODAY): 21_000, ("monthly", TODAY.replace(day=1)): 21_000})
    assert drain.run() == {"finished": 2 + 1}
    (message,) = drain.mail
    assert "daily" in message.text_body and "monthly" in message.text_body


def test_a_budget_crossed_just_before_midnight_is_told_of_after_it(drain: Drain) -> None:
    drain.table.batch(windows={("daily", TODAY): 1_200})
    drain.table.now = TOMORROW + dt.timedelta(seconds=1)
    drain.table.batch(windows={("daily", TOMORROW): 3})
    assert drain.run() == {"finished": 3} and len(drain.mail) == 1
    assert STORE.get_key_by_hash(drain.key).budget_alerted == {"daily": TODAY.isoformat()}
    drain.table.batch(windows={("daily", TOMORROW): 1_001})
    assert drain.run() == {"finished": 2} and len(drain.mail) == 2
    assert STORE.get_key_by_hash(drain.key).budget_alerted == {"daily": TOMORROW.isoformat()}
    # An older window that comes late moves the marker back no more.
    drain.table.batch(windows={("daily", TODAY): 1_300})
    assert drain.run() == {"finished": 2} and len(drain.mail) == 2
    assert STORE.get_key_by_hash(drain.key).budget_alerted == {"daily": TOMORROW.isoformat()}


@pytest.mark.parametrize("asked", [(TODAY, TOMORROW), (TOMORROW, TODAY)])
def test_both_days_over_the_budget_in_one_pass_are_two_mails(drain: Drain, asked: tuple[dt.datetime, ...]) -> None:
    """The older is told of first, whichever was asked for first."""
    for second, day in enumerate(asked):
        drain.table.now = TOMORROW + dt.timedelta(seconds=second)
        drain.table.batch(windows={("daily", day): 1_200})
    assert drain.run() == {"finished": 3} and len(drain.mail) == 2
    assert STORE.get_key_by_hash(drain.key).budget_alerted == {"daily": TOMORROW.isoformat()}


@pytest.mark.parametrize("limits", [
    {"limit_daily_microdollars": 1_000, "budget_alert_only": False}, {"limit_weekly_microdollars": 1_000},
])
def test_a_key_that_asked_for_no_mail_gets_none(drain: Drain, limits: dict[str, Any]) -> None:
    drain.table.key = drain.new_key(**limits)
    drain.table.batch(windows={("daily", TODAY): 5_000})
    assert drain.run() == {"finished": 2} and not drain.mail


def test_a_key_that_is_gone_is_passed_over(drain: Drain) -> None:
    drain.table.key = "kh-gone"
    drain.table.batch(windows={("daily", TODAY): 5_000})
    assert drain.run() == {"finished": 2} and not drain.mail


# -- a pass --------------------------------------------------------------------


def test_one_check_that_fails_holds_up_no_other(
    drain: Drain, caplog: pytest.LogCaptureFixture,
) -> None:
    drain.outcomes = [RuntimeError("a customer's own words")]
    drain.table.batch(windows={("daily", TODAY): 1_200})
    assert drain.run() == {"finished": 1, "put_off": 1} and len(drain.mail) == 1
    assert "settle follow-up failed" in caplog.text


def test_a_pass_takes_claim_after_claim_while_they_are_full(
    drain: Drain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settle_followup_drain, "ROWS_PER_CLAIM", 2)
    monkeypatch.setattr(settle_followup_drain, "CLAIMS_PER_PASS", 3)
    drain.table.batch(windows={("daily", TODAY + dt.timedelta(days=n)): 1 for n in range(7)}, workspace=False)
    assert drain.run() == {"finished": 6}
    assert drain.run() == {"finished": 1}


def test_what_a_claim_had_no_time_for_is_anothers(drain: Drain) -> None:
    """The refill took all of the claim's time: the key's check is left to the
    next claim. The refill's end is still this worker's to write, as nobody has
    claimed its row since."""
    def slow() -> AutoRefillOutcome:
        drain.table.now += cases.LEASE
        return CHARGED

    drain.outcomes = [slow]
    drain.table.batch(windows={("daily", TODAY): 1_200})
    assert drain.run() == {"finished": 1} and not drain.mail
    row = drain.table.row("daily", TODAY)
    assert row is not None and row["claim_id"] is not None
    assert drain.run() == {"finished": 1} and len(drain.mail) == 1


@pytest.mark.parametrize("surface", ["internal", "public", "settle-drain"])
def test_a_process_without_the_payments_makes_none(drain: Drain, surface: str) -> None:
    with pytest.raises(RuntimeError, match="control plane"):
        drain_settle_followups(Settings(environment="test", service_surface=surface), queue=drain.table.queue)


def test_a_store_that_holds_none_is_a_fault() -> None:
    with pytest.raises(RuntimeError, match="Spanner"):
        drain_settle_followups(SETTINGS)


# -- what is told of -----------------------------------------------------------


@pytest.mark.parametrize(("late", "told"), [(299, 0), (300, 1)])
def test_a_drain_that_is_behind_is_told_of_once_an_hour(
    drain: Drain, caplog: pytest.LogCaptureFixture, late: int, told: int,
) -> None:
    drain.table.now = TODAY
    for _ in range(2):
        drain.table.batch()
        drain.table.now += dt.timedelta(seconds=late)
        drain.run()
        assert len(_alerts(caplog)) == told
    drain.table.batch()
    drain.table.now += dt.timedelta(hours=1)
    drain.run()
    assert len(_alerts(caplog)) == told + 1 and "settle follow-ups late" in _alerts(caplog)[-1]


def test_a_check_that_stays_put_off_is_told_of_after_half_an_hour(
    drain: Drain, caplog: pytest.LogCaptureFixture,
) -> None:
    drain.outcomes = [PENDING] * 7
    drain.table.batch()
    for _ in range(6):
        assert drain.run() == {"put_off": 1} and not _alerts(caplog)
        drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"put_off": 1}
    (told,) = _alerts(caplog)
    assert "settle follow-up held pending_seconds=1800" in told
    drain.table.now += dt.timedelta(minutes=5)
    # One that is made after all is not.
    assert drain.run() == {"finished": 1} and len(_alerts(caplog)) == 1


def test_a_store_that_cannot_be_reached_is_told_of_once_it_lasts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    down = True

    def drained(_settings: Settings) -> dict[str, int]:
        if down:
            raise ServiceUnavailable("down")
        return {"finished": 1}

    monkeypatch.setattr(settle_followup_drain, "drain_settle_followups", drained)
    drain_pass = settle_followup_drain.SettleFollowupDrainPass()
    levels = []
    for _ in range(20):
        caplog.clear()
        assert drain_pass.run(SETTINGS) == {}
        levels.append(caplog.records[0].levelno)
    assert [n + 1 for n, level in enumerate(levels) if level == logging.ERROR] == [3, 20]
    down = False
    assert drain_pass.run(SETTINGS) == {"finished": 1} and drain_pass.failures == 0
    monkeypatch.setattr(settle_followup_drain, "drain_settle_followups", MagicMock(side_effect=ValueError("a fault")))
    with pytest.raises(ValueError, match="a fault"):
        drain_pass.run(SETTINGS)


# -- where the pass runs (main.py) ---------------------------------------------


@pytest.mark.parametrize(("surface", "on", "runs"), [
    ("combined", True, True), ("control", True, True), ("control", False, False), ("internal", True, False),
])
def test_the_drain_runs_only_where_the_checks_are_made(surface: str, on: bool, runs: bool) -> None:
    settings = Settings(environment="test", service_surface=surface, fastpath_settle_followups=on)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    names = [getattr(started, "__name__", "") for started in app.router.on_startup]
    assert ("_start_settle_followup_drain" in names) is runs


def test_the_started_drain_runs_every_interval_and_survives_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    settings = Settings(environment="test", service_surface="combined", fastpath_settle_followups=True)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    (started,) = [s for s in app.router.on_startup if getattr(s, "__name__", "") == "_start_settle_followup_drain"]
    passes: list[Any] = []
    sleeps: list[float] = []
    beats: list[str] = []
    tasks: list[Any] = []

    def run(_self: Any, given: Any) -> dict[str, int]:
        passes.append(given)
        if len(passes) == 1:
            raise RuntimeError("store unavailable")
        if len(passes) == 3:
            raise asyncio.CancelledError
        return {}

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(settle_followup_drain.SettleFollowupDrainPass, "run", run)
    monkeypatch.setattr(fleet, "record_heartbeat", lambda target, *, settings: beats.append(target))
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(asyncio, "create_task", tasks.append)
    asyncio.run(started())
    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
        asyncio.run(tasks[0])
    assert passes == [settings] * 3 and sleeps == [settle_followup_drain.PASS_INTERVAL_SECONDS] * 2
    assert beats == [settle_followup_drain.HEARTBEAT] * 2 and beats[0] in fleet.BUILTIN_HEARTBEAT_TARGETS
    assert "settle follow-up drain pass failed" in caplog.text
