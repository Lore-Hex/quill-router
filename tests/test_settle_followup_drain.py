"""The checks that follow the settles a lease's auditor wrote: their claims, what
each check does, and what is told of (docs/design/fast-admission-terminals.md,
section 4.5). conformance/test_settle_followups_native has the claims on Spanner.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections import OrderedDict
from collections.abc import Callable
from functools import partial
from typing import Any
from unittest.mock import MagicMock

import pytest
from google.api_core.exceptions import ServiceUnavailable

from tests import settle_followup_cases as cases
from tests.settle_followup_cases import NOW, TODAY, TOMORROW, Rows, Table
from trusted_router import acquisition, refill_claim
from trusted_router import storage as storage_module
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.services import auto_refill, budget_alerts, settle_followup_drain
from trusted_router.services.auto_refill import AutoRefillOutcome
from trusted_router.services.email import EmailAddressRejected
from trusted_router.services.settle_followup_drain import drain_settle_followups
from trusted_router.storage import STORE
from trusted_router.synthetic import fleet

SETTINGS = Settings(environment="test", stripe_secret_key="sk_test_dummy")  # noqa: S106 - fixture key.
CHARGED = AutoRefillOutcome(fired=True, reason="charged")
PENDING = AutoRefillOutcome(fired=False, reason="pending", retryable=True)
CHANGED = AutoRefillOutcome(fired=False, reason="account_changed", retryable=True)


@pytest.mark.parametrize("case", cases.CASES, ids=lambda case: case.__name__)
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
        # What the next milestones and mails come to; once there is none left,
        # each is written and sent.
        self.recorded: list[Any] = []
        self.sending: list[Any] = []
        monkeypatch.setattr(budget_alerts, "get_email_service", lambda _settings: MagicMock(
            send=self._send, can_receive_product_email=lambda to: not STORE.is_email_blocked(to)))
        monkeypatch.setattr(settle_followup_drain, "maybe_charge_after_settle", self._refill)
        monkeypatch.setattr(settle_followup_drain, "record_successful_api_call_safely", self._record)

    def new_key(self, **limits: Any) -> str:
        limits = limits or {"limit_daily_microdollars": 1_000, "limit_monthly_microdollars": 20_000}
        return STORE.create_api_key(
            workspace_id=self.workspace, name="k", creator_user_id=self.user.id,
            **{"budget_alert_only": True, **limits})[1].hash

    def _send(self, message: Any) -> bool:
        sent = self.sending.pop(0) if self.sending else True
        if callable(sent):
            sent = sent()
        if isinstance(sent, Exception):
            raise sent
        if sent:
            self.mail.append(message)
        return sent

    def _record(self, workspace: str, *, model: str, provider: str, occurred_at: str) -> bool:
        self.milestones.append((workspace, model, provider, occurred_at))
        recorded = self.recorded.pop(0) if self.recorded else True
        return recorded() if callable(recorded) else recorded

    def _refill(
        self, workspace: str, *, settings: Settings, idempotency_key: str, still_ours: Callable[[Any], bool],
    ) -> AutoRefillOutcome:
        assert workspace == self.workspace and settings is SETTINGS and still_ours(self.table.database)
        self.refills.append(idempotency_key)
        outcome = self.outcomes.pop(0) if self.outcomes else CHARGED
        if isinstance(outcome, Exception):
            raise outcome
        return outcome() if callable(outcome) else outcome

    def run(self, queue: Any = None) -> dict[str, int]:
        return drain_settle_followups(SETTINGS, queue=queue or self.table.queue)

    def marker(self) -> dict[str, str]:
        key = STORE.get_key_by_hash(self.key)
        assert key is not None
        return key.budget_alerted

    def refill(self, generation: int) -> str:
        return f"auto-refill-followup:{self.workspace}:{generation}"


@pytest.fixture
def drain(monkeypatch: pytest.MonkeyPatch) -> Drain:
    STORE.reset()
    return Drain(monkeypatch)


class Payments:
    """The drain's workspace with the real refill check, on the drain's clock: a
    balance, the level it is refilled at, and the Stripe calls made of it."""

    def __init__(self, drain: Drain, monkeypatch: pytest.MonkeyPatch) -> None:
        self.drain = drain
        self.charges: list[str] = []
        self.answers: list[Any] = []
        table = drain.table
        for module in (refill_claim, auto_refill, storage_module):
            monkeypatch.setattr(module, "refill_now", lambda: table.now)
        monkeypatch.setattr(storage_module, "iso_now", lambda: table.now.isoformat())
        monkeypatch.setattr(settle_followup_drain, "maybe_charge_after_settle", auto_refill.maybe_charge_after_settle)
        monkeypatch.setattr("stripe.PaymentIntent.create", self._create)
        # The memory store has no transaction to ask in.
        holds = table.queue.holds
        monkeypatch.setattr(type(table.queue), "holds", lambda _queue, transaction, claim, row: holds(
            transaction or table.database, claim, row))

    def opens_with(self, balance: int, *, level: int, refill: int) -> None:
        """In dollars, as is all here."""
        STORE.update_auto_refill_settings(
            self.drain.workspace, enabled=True, threshold_microdollars=level * 1_000_000,
            amount_microdollars=refill * 1_000_000)
        STORE.set_stripe_customer(self.drain.workspace, customer_id="cus_1", payment_method_id="pm_1")
        self._money().total_usage_microdollars = self._money().total_credits_microdollars - balance * 1_000_000

    def _money(self) -> Any:
        assert isinstance(STORE.target, storage_module.InMemoryStore)
        return STORE.target.credit_money[self.drain.workspace]

    def settles(self, dollars: int) -> None:
        self._money().total_usage_microdollars += dollars * 1_000_000
        self.drain.table.batch(charged=dollars > 0)

    def _create(self, *, idempotency_key: str, **_params: Any) -> Any:
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            self.charges.append(idempotency_key)
            raise answer
        if callable(answer):
            answer()
        self.charges.append(idempotency_key)
        return MagicMock(id=f"pi_{len(self.charges)}")

    def webhook(self, key: str, refill: int) -> None:
        """Stripe's word that the payment under key succeeded."""
        STORE.credit_workspace_once(self.drain.workspace, refill * 1_000_000, key)
        STORE.record_auto_refill_outcome(self.drain.workspace, status="succeeded", attempt_key=key)


@pytest.fixture
def payments(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> Payments:
    return Payments(drain, monkeypatch)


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
def test_a_check_to_be_made_again_keeps_its_key(drain: Drain, outcome: Any, wait: int, attempts: int) -> None:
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


def test_a_milestone_that_could_not_be_written_is_tried_again(drain: Drain) -> None:
    drain.recorded = [False]
    drain.table.batch(charged=False)
    assert drain.run() == {"put_off": 1}
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"finished": 1} and len(drain.milestones) == 2 and not drain.refills


def test_a_milestone_is_told_of_as_unwritten_only_if_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settle path reads no answer; the drain does."""
    STORE.reset()
    monkeypatch.setattr(acquisition, "_usage_check_after", OrderedDict())
    record = acquisition.record_successful_api_call_safely
    assert record("ws-none", model="a/x", provider="a") and record("ws-none", model="a/x", provider="a")
    monkeypatch.setattr(acquisition, "record_successful_api_call", MagicMock(side_effect=RuntimeError("store")))
    assert not record("ws-other", model="a/x", provider="a")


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
    assert drain.run() == {"given_up": 1}
    (told,) = [each for each in _alerts(caplog) if "exhausted" in each]
    assert f"workspace_id={drain.workspace} window=none reason=pending" in told
    # The next settle's check starts anew.
    drain.table.batch()
    assert drain.run() == {"finished": 1} and drain.refills[-1] == drain.refill(2)


def test_a_settle_gives_a_check_all_its_attempts_again(drain: Drain, caplog: pytest.LogCaptureFixture) -> None:
    """Also while a worker has it, whose twelfth attempt is then not told of as
    its last, and one that stops there leaves the next with the first."""
    drain.outcomes = [PENDING] * 11
    drain.table.batch()
    for _ in range(11):
        assert drain.run() == {"put_off": 1}
        drain.table.now += dt.timedelta(seconds=300)

    def meanwhile() -> AutoRefillOutcome:
        drain.table.batch()
        return PENDING

    drain.outcomes = [meanwhile, PENDING]
    assert drain.run() == {"asked_again": 1}
    assert not [each for each in _alerts(caplog) if "exhausted" in each]
    assert drain.run() == {"put_off": 1}
    row = drain.table.row()
    assert row is not None and row["attempts"] == 1


def test_a_settle_that_charged_nothing_refills_nothing(payments: Payments) -> None:
    payments.opens_with(1, level=5, refill=20)
    payments.settles(0)
    assert payments.drain.run() == {"finished": 1} and not payments.charges
    assert len(payments.drain.milestones) == 1
    # With one that did charge in its batch, or in one before it, it does.
    payments.settles(1)
    payments.settles(0)
    assert payments.drain.run() == {"finished": 1}
    assert payments.charges == [payments.drain.refill(2)]


def test_a_refill_is_charged_once_for_each_time_the_balance_falls(payments: Payments) -> None:
    drain = payments.drain
    payments.opens_with(10, level=5, refill=20)
    payments.settles(6)
    assert drain.run() == {"finished": 1} and payments.charges == [drain.refill(1)]
    # Until the webhook comes, the next settle's check waits.
    payments.settles(1)
    assert drain.run() == {"put_off": 1} and len(payments.charges) == 1
    payments.webhook(drain.refill(1), 20)
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"finished": 1} and len(payments.charges) == 1
    payments.settles(20)
    assert drain.run() == {"finished": 1} and payments.charges == [drain.refill(1), drain.refill(3)]


def test_a_worker_that_stopped_once_it_had_charged_charges_no_second_time(payments: Payments) -> None:
    """The next makes the same check, under the same key."""
    drain = payments.drain
    payments.opens_with(10, level=5, refill=20)
    payments.settles(6)

    def stop() -> None:
        payments.charges.append("its own")
        raise SystemExit

    payments.answers = [stop]
    with pytest.raises(SystemExit):
        drain.run()
    assert drain.run() == {}
    drain.table.now += cases.LEASE
    assert drain.run() == {"finished": 1} and payments.charges == ["its own", drain.refill(1)]
    payments.webhook(drain.refill(1), 20)
    payments.settles(1)
    assert drain.run() == {"finished": 1} and len(payments.charges) == 2


def test_a_worker_whose_claim_ran_out_charges_nothing(payments: Payments) -> None:
    """It stalls before the payment claim. Meanwhile another makes the check of a
    later settle, and is paid: the balance it would read is lower again, under a
    key that Stripe has never seen."""
    drain = payments.drain
    payments.opens_with(10, level=9, refill=10)
    payments.settles(2)

    def stall() -> bool:
        payments.settles(10)
        drain.table.now += cases.LEASE
        assert drain.run(drain.table.worker()) == {"finished": 1}
        payments.webhook(drain.refill(2), 10)
        return True

    drain.recorded = [stall]
    assert drain.run() == {"lost": 1} and payments.charges == [drain.refill(2)]


def test_an_earlier_payment_sent_again_leaves_the_later_check_to_make(payments: Payments) -> None:
    drain = payments.drain
    payments.opens_with(10, level=9, refill=10)
    payments.settles(2)
    payments.answers = [ConnectionError("its answer was lost")]
    assert drain.run() == {"put_off": 1}
    payments.settles(10)
    drain.table.now += dt.timedelta(minutes=5)
    # The later check finds the first's claim, and sends that payment again.
    assert drain.run() == {"put_off": 1} and payments.charges == [drain.refill(1)] * 2
    payments.webhook(drain.refill(1), 10)
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"finished": 1} and payments.charges == [drain.refill(1)] * 2 + [drain.refill(2)]


@pytest.mark.parametrize(("stalled", "sent"), [(dt.timedelta(minutes=59), True), (dt.timedelta(hours=1), False)])
def test_a_payment_is_not_sent_long_after_it_was_claimed(
    payments: Payments, monkeypatch: pytest.MonkeyPatch, stalled: dt.timedelta, sent: bool,
) -> None:
    """Stripe forgets a key in time. The claim stays, for one that knows its age."""
    drain = payments.drain
    payments.opens_with(10, level=5, refill=20)
    payments.settles(6)
    claim = STORE.target.claim_auto_refill

    def stall(*args: Any, **kwargs: Any) -> Any:
        taken = claim(*args, **kwargs)
        drain.table.now += stalled
        return taken

    monkeypatch.setattr(STORE.target, "claim_auto_refill", stall)
    drain.run()
    assert payments.charges == [drain.refill(1)] * sent
    if not sent:
        monkeypatch.setattr(STORE.target, "claim_auto_refill", claim)
        drain.table.now += dt.timedelta(minutes=5)
        assert drain.run() == {"finished": 1} and payments.charges == [drain.refill(1)]


# -- a key's check -------------------------------------------------------------


def test_a_single_settle_over_the_budget_is_told_of_once(drain: Drain) -> None:
    """Nothing comes after it, and its records are written after its answer."""
    drain.table.batch(windows={("daily", TODAY): 1_000, ("monthly", TODAY.replace(day=1)): 19_999})
    assert drain.run() == {"finished": 3}
    (message,) = drain.mail
    assert message.to == "owner@example.com" and "daily" in message.subject
    for total in (1_000, 1_500):
        drain.table.batch(windows={("daily", TODAY): total})
        assert drain.run() == {"finished": 1} and len(drain.mail) == 1


def test_one_mail_tells_of_all_the_windows_a_settle_crossed(drain: Drain) -> None:
    drain.table.batch(windows={("daily", TODAY): 21_000, ("monthly", TODAY.replace(day=1)): 21_000})
    assert drain.run() == {"finished": 2 + 1}
    (message,) = drain.mail
    assert "daily" in message.text_body and "monthly" in message.text_body
    assert drain.marker() == {"daily": TODAY.isoformat(), "monthly": TODAY.replace(day=1).isoformat()}


def test_what_the_settle_path_told_of_is_not_told_of_again(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nor the other way about. One key has settles of both kinds."""
    monkeypatch.setattr(budget_alerts, "utcnow", lambda: NOW)
    monkeypatch.setattr(STORE.target, "typed_key_usage", lambda _key: {"windows": {"daily": 1_200, "monthly": 1_200}})
    live = partial(budget_alerts.maybe_send_budget_alerts, workspace_id=drain.workspace, settings=SETTINGS)
    live(api_key_hash=drain.key)
    assert len(drain.mail) == 1
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    assert drain.run() == {"finished": 1} and len(drain.mail) == 1
    row = drain.table.row("daily", TODAY)
    assert row is not None and row["alerted"]
    drain.table.key = drain.new_key()
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    assert drain.run() == {"finished": 1} and len(drain.mail) == 2
    live(api_key_hash=drain.table.key)
    assert len(drain.mail) == 2
    # Nor is a day before the last one told of, by a process whose midnight comes late.
    STORE.update_key(drain.table.key, {"budget_alerted_at_least": {"daily": TOMORROW.isoformat()}})
    live(api_key_hash=drain.table.key)
    assert len(drain.mail) == 2


def test_a_budget_crossed_just_before_midnight_is_told_of_after_it(drain: Drain) -> None:
    drain.table.batch(windows={("daily", TODAY): 1_200})
    drain.table.now = TOMORROW + dt.timedelta(seconds=1)
    drain.table.batch(windows={("daily", TOMORROW): 3})
    assert drain.run() == {"finished": 3} and len(drain.mail) == 1
    assert drain.marker() == {"daily": TODAY.isoformat()}
    drain.table.batch(windows={("daily", TOMORROW): 1_001})
    assert drain.run() == {"finished": 2} and len(drain.mail) == 2
    assert drain.marker() == {"daily": TOMORROW.isoformat()}
    # The older day asks for nothing more.
    drain.table.batch(windows={("daily", TODAY): 1_300})
    assert drain.run() == {"finished": 1} and len(drain.mail) == 2


@pytest.mark.parametrize("together", [True, False])
@pytest.mark.parametrize("asked", [(TODAY, TOMORROW), (TOMORROW, TODAY)])
def test_both_days_over_the_budget_are_two_mails(
    drain: Drain, asked: tuple[dt.datetime, ...], together: bool,
) -> None:
    """Whichever is checked first, by one worker or by two."""
    for second, day in enumerate(asked):
        drain.table.now = TOMORROW + dt.timedelta(seconds=second)
        drain.table.batch(windows={("daily", day): 1_200}, workspace=False)
        if not together:
            assert drain.run() == {"finished": 1} and len(drain.mail) == second + 1
    assert drain.run() == ({"finished": 2} if together else {}) and len(drain.mail) == 2
    assert drain.marker() == {"daily": TOMORROW.isoformat()}


def test_two_workers_at_once_move_a_keys_markers_only_forward(drain: Drain) -> None:
    """One tells of a day while the other, who read the key before, tells of the
    next and of the month: neither's mark takes the other's away."""
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)

    def meanwhile() -> bool:
        drain.table.batch(
            windows={("daily", TOMORROW): 1_200, ("monthly", TODAY.replace(day=1)): 21_000}, workspace=False)
        assert drain.run(drain.table.worker()) == {"finished": 2}
        return True

    drain.sending = [meanwhile]
    assert drain.run() == {"finished": 1} and len(drain.mail) == 2
    assert drain.marker() == {"daily": TOMORROW.isoformat(), "monthly": TODAY.replace(day=1).isoformat()}


@pytest.mark.parametrize("sent", [False, RuntimeError("SES")])
def test_a_mail_that_was_not_sent_is_sent_later(drain: Drain, sent: Any) -> None:
    drain.sending = [sent]
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    assert drain.run() == {"put_off": 1} and not drain.mail and not drain.marker()
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"finished": 1} and len(drain.mail) == 1 and drain.marker()


@pytest.mark.parametrize("why", ["rejected", "blocked", "no owner's address", "no workspace"])
def test_a_mail_that_no_one_can_get_is_not_tried_again(drain: Drain, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    if why == "rejected":
        drain.sending = [EmailAddressRejected()]
    elif why == "blocked":
        drain.sending = [False]
        monkeypatch.setattr(STORE.target, "is_email_blocked", lambda _to: True)
    elif why == "no workspace":
        monkeypatch.setattr(STORE.target, "get_workspace", lambda _id: None)
    else:
        monkeypatch.setattr(STORE.target, "get_user", lambda _id: None)
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    assert drain.run() == {"finished": 1} and not drain.mail and drain.marker()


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


def test_what_a_claim_had_no_time_for_is_first_in_the_next(drain: Drain, caplog: pytest.LogCaptureFixture) -> None:
    """Workspaces that settle all the while, with checks that each take a claim's
    whole time, hold up no key's: what has waited longest goes first. The check's
    end is still this worker's to write, as nobody has claimed its row since."""
    def slow() -> AutoRefillOutcome:
        drain.table.now += cases.LEASE
        drain.table.batch()
        return CHARGED

    drain.outcomes = [slow] * 2
    drain.table.batch()
    drain.table.now += dt.timedelta(seconds=1)
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    assert drain.run() == {"asked_again": 1, "unmade": 1} and not drain.mail
    row = drain.table.row("daily", TODAY)
    assert row is not None and (row["claim_id"], row["due_at"]) == (None, NOW + dt.timedelta(seconds=1))
    assert drain.run() == {"asked_again": 1, "finished": 1} and len(drain.mail) == 1


@pytest.mark.parametrize("surface", ["internal", "public", "settle-drain"])
def test_a_process_without_the_payments_makes_none(drain: Drain, surface: str) -> None:
    with pytest.raises(RuntimeError, match="control plane"):
        drain_settle_followups(Settings(environment="test", service_surface=surface), queue=drain.table.queue)


def test_a_store_that_holds_none_is_a_fault() -> None:
    with pytest.raises(RuntimeError, match="Spanner"):
        drain_settle_followups(SETTINGS)


# -- what is told of -----------------------------------------------------------


@pytest.mark.parametrize(("late", "told"), [(599, 0), (600, 1)])
def test_a_drain_that_is_behind_is_told_of_once_an_hour(
    drain: Drain, caplog: pytest.LogCaptureFixture, late: int, told: int,
) -> None:
    """Behind by a claim and five minutes more: a worker that stops is no page."""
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


def test_workers_that_keep_stopping_are_told_of(drain: Drain, caplog: pytest.LogCaptureFixture) -> None:
    """A claim does not make a row any less late."""
    drain.table.batch()
    for claims in range(3):
        assert not _alerts(caplog)
        claim = drain.table.claimed()
        drain.table.now = claim.until
        assert [row.due_at for row in claim.rows] == [NOW], claims
    assert drain.run() == {"finished": 1}
    (told,) = _alerts(caplog)
    assert "settle follow-ups late overdue_seconds=900" in told


def test_an_hours_alert_is_the_hours_it_is_raised_in(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> None:
    """A check can take from one hour into the next."""
    raised = []
    monkeypatch.setattr(STORE.target, "record_webhook_event_once", lambda _kind, key: raised.append(key) or True)
    drain.table.now = TODAY + dt.timedelta(minutes=59)

    def slow() -> AutoRefillOutcome:
        drain.table.now += dt.timedelta(minutes=2)
        return PENDING

    drain.table.batch()
    for _ in range(11):
        drain.outcomes = [PENDING]
        drain.run()
        drain.table.now += dt.timedelta(minutes=5)
    raised.clear()
    drain.table.now = TODAY + dt.timedelta(hours=3, minutes=59)
    drain.outcomes = [slow]
    assert drain.run() == {"given_up": 1}
    assert raised == ["settle-followups|late@2026-12-19T03", "settle-followups|dead@2026-12-19T04"]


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
    assert "settle follow-up held pending_seconds=1800" in told and "reason=pending" in told
    drain.table.now += dt.timedelta(minutes=5)
    # One that is made after all is not.
    assert drain.run() == {"finished": 1} and len(_alerts(caplog)) == 1


@pytest.mark.parametrize("end", ["asked_again", "lost"])
def test_a_check_that_was_made_or_is_anothers_is_not_put_off(
    drain: Drain, caplog: pytest.LogCaptureFixture, end: str,
) -> None:
    """One made while a settle asked for another, and one whose claim ran out."""
    drain.table.batch()
    for _ in range(6):
        drain.outcomes = [PENDING]
        assert drain.run() == {"put_off": 1}
        drain.table.now += dt.timedelta(minutes=5)

    def meanwhile() -> AutoRefillOutcome:
        if end == "asked_again":
            drain.table.batch()
            return CHARGED
        drain.table.now += dt.timedelta(minutes=5)
        drain.table.claimed()
        return PENDING

    drain.outcomes = [meanwhile]
    assert drain.run() == {end: 1} and not _alerts(caplog)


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
        assert drain_pass.run(SETTINGS) is None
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
    fleet.reset_for_tests()
    settings = Settings(environment="test", service_surface=surface, fastpath_settle_followups=on)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    names = [getattr(started, "__name__", "") for started in app.router.on_startup]
    assert ("_start_settle_followup_drain" in names) is runs
    # Every process with the setting reads its heartbeat, and no other.
    assert (fleet.SETTLE_FOLLOWUPS_HEARTBEAT in fleet._REGISTERED_HEARTBEAT_TARGETS) is on
    assert fleet.SETTLE_FOLLOWUPS_HEARTBEAT not in fleet.BUILTIN_HEARTBEAT_TARGETS


def test_the_started_drain_runs_every_interval_and_survives_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """It beats only after a pass that reached its store."""
    settings = Settings(environment="test", service_surface="combined", fastpath_settle_followups=True)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    (started,) = [s for s in app.router.on_startup if getattr(s, "__name__", "") == "_start_settle_followup_drain"]
    passes: list[Any] = []
    sleeps: list[float] = []
    beats: list[str] = []
    tasks: list[Any] = []

    def run(_self: Any, given: Any) -> dict[str, int] | None:
        passes.append(given)
        if len(passes) == 1:
            raise RuntimeError("store unavailable")
        if len(passes) == 4:
            raise asyncio.CancelledError
        return None if len(passes) == 2 else {}

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(settle_followup_drain.SettleFollowupDrainPass, "run", run)
    monkeypatch.setattr(fleet, "record_heartbeat", lambda target, *, settings: beats.append(target))
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(asyncio, "create_task", tasks.append)
    asyncio.run(started())
    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
        asyncio.run(tasks[0])
    assert passes == [settings] * 4 and sleeps == [settle_followup_drain.PASS_INTERVAL_SECONDS] * 3
    assert beats == [fleet.SETTLE_FOLLOWUPS_HEARTBEAT]
    assert "settle follow-up drain pass failed" in caplog.text
