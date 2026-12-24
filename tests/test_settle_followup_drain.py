"""The checks that follow the settles a lease's auditor wrote: their claims, what
each check does, and what is told of (docs/design/fast-admission-terminals.md,
section 4.5). conformance/test_settle_followups_native has the claims on Spanner.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import logging
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import stripe
from google.api_core.exceptions import DeadlineExceeded, ServiceUnavailable
from google.cloud.spanner_v1 import param_types

from tests import settle_followup_cases as cases
from tests.settle_followup_cases import NOW, TODAY, TOMORROW, Rows, Table
from trusted_router import acquisition, refill_claim, spend_windows, storage_gcp_settle_followups
from trusted_router import storage as storage_module
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.services import auto_refill, budget_alerts, settle_followup_drain
from trusted_router.services.auto_refill import AutoRefillOutcome
from trusted_router.services.email import EmailAddressRejected
from trusted_router.services.settle_followup_drain import drain_settle_followups
from trusted_router.spend_windows import window_floors
from trusted_router.storage import STORE
from trusted_router.storage_gcp_settle_followups import TURN_SECONDS, Due, SpannerSettleFollowups
from trusted_router.storage_models import AcquisitionAttribution
from trusted_router.synthetic import fleet, remediator

SETTINGS = Settings(environment="test", stripe_secret_key="sk_test_dummy")  # noqa: S106 - fixture key.
CHARGED = AutoRefillOutcome(fired=True, reason="charged")
PENDING = AutoRefillOutcome(fired=False, reason="pending", retryable=True)
CHANGED = AutoRefillOutcome(fired=False, reason="account_changed", retryable=True)


@pytest.mark.parametrize("case", cases.CASES, ids=lambda case: case.__name__)
def test_the_claims_hold(case: Callable[[Table], None]) -> None:
    case(Table(Rows()))


def _workers(monkeypatch: pytest.MonkeyPatch, table: Table, count: int) -> list[SpannerSettleFollowups]:
    """As every process makes its own, but for the ids that they draw."""
    ids = (f"w-{n}" for n in range(count))
    with monkeypatch.context() as drawn:
        drawn.setattr(storage_gcp_settle_followups.secrets, "token_hex", lambda _nbytes: next(ids))
        return [SpannerSettleFollowups(table.database, param_types, clock=lambda: table.now) for _ in range(count)]


def test_a_rows_turn_comes_to_a_few_workers_first_and_to_all_in_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    table = Table(Rows())
    table.batch(windows={("daily", TODAY): 1})
    workers = _workers(monkeypatch, table, 4096)
    turns = {key: [row.turn for worker in workers for row in worker.due(limit=50) if row.key == key]
             for key in table.rows()}
    for turn in turns.values():
        assert len(turn) == 4096 and NOW == min(turn) and max(turn) <= NOW + dt.timedelta(seconds=TURN_SECONDS)
        for second in range(TURN_SECONDS + 1):
            have, share = sum(at <= NOW + dt.timedelta(seconds=second) for at in turn), 4096 >> (TURN_SECONDS - second)
            assert share / 2 < have < share * 2, (second, have)
    # They are the same at the next look, and of another order for another row, or for
    # the same one the next time that it is asked for.
    table.now += dt.timedelta(seconds=1)
    for key, turn in turns.items():
        assert [row.turn for worker in workers for row in worker.due(limit=50) if row.key == key] == turn
    for claim in table.claims().values():
        assert table.queue.finish(claim, cases.MADE) == "finished"
    table.batch(windows={("daily", TODAY): 1}, workspace=False)
    (key,) = [key for key, row in table.rows().items() if row["due_at"] == table.now]
    again = [row.turn for worker in workers for row in worker.due(limit=50) if row.key == key]
    first = [{n for n, at in enumerate(turn) if at == min(turn)} for turn in (*turns.values(), again)]
    assert len({frozenset(of) for of in first}) == 3


def test_rows_that_differ_in_any_of_their_key_have_other_workers_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """As a batch's have, which are due since one moment."""
    workers = _workers(monkeypatch, Table(Rows()), 1024)
    keys = [
        ("ws", "key", "daily", TODAY), ("ws-2", "key", "daily", TODAY), ("ws", "key-2", "daily", TODAY),
        ("ws", "key", "weekly", TODAY), ("ws", "key", "daily", TOMORROW),
    ]
    first = {frozenset(n for n, worker in enumerate(workers) if worker._turn(key, NOW) == NOW) for key in keys}
    assert len(first) == len(keys) and all(first)


@pytest.mark.parametrize("count", [1, 44, 400])
def test_workers_that_look_all_the_time_seldom_go_for_one_row_together(
    monkeypatch: pytest.MonkeyPatch, count: int,
) -> None:
    """Each looks once in a pass's interval, at a time of its own, and a row that is
    claimed is seen to be only once the claim is written."""
    interval, written = settle_followup_drain.PASS_INTERVAL_SECONDS, 0.2
    table = Table(Rows())
    table.batch(windows={("daily", TODAY + dt.timedelta(days=n)): 1 for n in range(200)}, workspace=False)
    looks: dict[Any, list[float]] = {key: [] for key in table.rows()}
    for n, worker in enumerate(_workers(monkeypatch, table, count)):
        for row in worker.due(limit=200):
            turn, look = (row.turn - NOW).total_seconds(), interval * n / count
            while look < turn:
                look += interval
            looks[row.key].append(look)
    assert all(len(of) == count and min(of) <= TURN_SECONDS + interval for of in looks.values())
    assert sum(sum(look < min(of) + written for look in of) - 1 for of in looks.values()) / len(looks) < 0.5


def test_a_claim_and_an_end_lock_their_row_for_writing_as_they_read_it(monkeypatch: pytest.MonkeyPatch) -> None:
    table = Table(Rows())
    table.batch()
    ran: list[str] = []
    run = Rows.execute_sql

    def execute_sql(self: Rows, sql: str, **options: Any) -> Any:
        ran.append(sql)
        return run(self, sql, **options)

    monkeypatch.setattr(Rows, "execute_sql", execute_sql)
    assert table.queue.finish(table.claimed(), cases.MADE) == "finished"
    due, claimed, ended = ran
    assert due == storage_gcp_settle_followups._DUE_SQL and claimed == ended
    assert claimed.startswith("@{LOCK_SCANNED_RANGES=EXCLUSIVE} SELECT ")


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
        # What comes of the next milestones and mails; once there is none left,
        # each is written and sent.
        self.recorded: list[Any] = []
        self.sending: list[Any] = []
        monkeypatch.setattr(budget_alerts, "get_email_service", lambda _settings: MagicMock(
            send=self._send, can_receive_product_email=lambda to: not STORE.is_email_blocked(to)))
        monkeypatch.setattr(settle_followup_drain, "maybe_charge_after_settle", self._refill)
        monkeypatch.setattr(settle_followup_drain, "record_successful_api_call", self._record)

    def new_key(self, **limits: Any) -> str:
        limits = limits or {"limit_daily_microdollars": 1_000, "limit_monthly_microdollars": 20_000}
        return STORE.create_api_key(
            workspace_id=self.workspace, name="k", creator_user_id=self.user.id,
            **{"budget_alert_only": True, **limits})[1].hash

    def _send(self, message: Any, *, before_dispatch: Callable[[], bool] = lambda: True) -> bool:
        if STORE.is_email_blocked(message.to) or not before_dispatch():
            return False
        sent = self.sending.pop(0) if self.sending else True
        if callable(sent):
            sent = sent()
        if isinstance(sent, BaseException):
            raise sent
        if sent:
            self.mail.append(message)
        return sent

    def _record(self, workspace: str, *, model: str, provider: str, occurred_at: str) -> None:
        self.milestones.append((workspace, model, provider, occurred_at))
        recorded = self.recorded.pop(0) if self.recorded else None
        if isinstance(recorded, Exception):
            raise recorded
        if recorded is not None:
            recorded()

    def _refill(self, workspace: str, *, settings: Settings, idempotency_key: str) -> AutoRefillOutcome:
        assert workspace == self.workspace and settings is SETTINGS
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
        self.asked_for: dict[str, Any] = {}
        self.answers: list[Any] = []
        # The keys that Stripe was asked for another payment under, which it refuses.
        self.unlike: list[str] = []
        table = drain.table
        for module in (refill_claim, auto_refill, storage_module):
            monkeypatch.setattr(module, "refill_now", lambda: table.now)
        monkeypatch.setattr(storage_module, "iso_now", lambda: table.now.isoformat())
        monkeypatch.setattr(settle_followup_drain, "maybe_charge_after_settle", auto_refill.maybe_charge_after_settle)
        monkeypatch.setattr("stripe.PaymentIntent.create", self._create)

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

    def own_key(self, settle: int) -> str:
        """The key of the settle path's own check."""
        return auto_refill.settlement_auto_refill_idempotency_key(f"{self.drain.workspace}-{settle}")

    def books(self, dollars: int) -> None:
        """A settle's charge, which its lease's books have before its records are
        written, and with them its checks asked for."""
        self._money().total_usage_microdollars += dollars * 1_000_000

    def settles(self, dollars: int) -> None:
        self.books(dollars)
        self.drain.table.batch(charged=dollars > 0)

    def _create(self, *, idempotency_key: str, **params: Any) -> Any:
        self.charges.append(idempotency_key)
        if self.asked_for.setdefault(idempotency_key, params) != params:
            self.unlike.append(idempotency_key)
        if self.answers:
            raise self.answers.pop(0)
        return MagicMock(id=f"pi_{len(self.charges)}")

    def webhook(self, key: str, refill: int) -> None:
        """Stripe's word that the payment under key succeeded."""
        STORE.credit_workspace_once(self.drain.workspace, refill * 1_000_000, key)
        STORE.record_auto_refill_outcome(self.drain.workspace, status="succeeded", attempt_key=key)


@pytest.fixture
def payments(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> Iterator[Payments]:
    made = Payments(drain, monkeypatch)
    yield made
    assert not made.unlike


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


@pytest.mark.parametrize(("outcome", "wait"), [(PENDING, 300), (CHANGED, 60), (RuntimeError("store"), 300)])
def test_a_check_to_be_made_again_keeps_its_key(drain: Drain, outcome: Any, wait: int) -> None:
    drain.outcomes = [outcome]
    drain.table.batch()
    assert drain.run() == {"put_off": 1}
    drain.table.now += dt.timedelta(seconds=wait - 1)
    assert drain.run() == {}
    drain.table.now += dt.timedelta(seconds=1)
    assert drain.run() == {"finished": 1}
    assert drain.refills == [drain.refill(1)] * 2


@pytest.mark.parametrize(("milestone", "refill", "wait"), [
    (RuntimeError("store"), CHANGED, 60), (RuntimeError("store"), CHARGED, 300), (None, PENDING, 300),
    (None, RuntimeError("store"), 300),
])
def test_only_the_half_of_a_check_that_failed_is_made_again(
    drain: Drain, milestone: Any, refill: Any, wait: int,
) -> None:
    """As soon as its refill can be."""
    drain.recorded, drain.outcomes = [milestone], [refill]
    drain.table.batch()
    assert drain.run() == {"put_off": 1}
    drain.table.now += dt.timedelta(seconds=wait - 1)
    assert drain.run() == {}
    drain.table.now += dt.timedelta(seconds=1)
    # What was made would fail now, and the row be put off again.
    drain.recorded = [None if milestone else RuntimeError("made again")]
    drain.outcomes = [PENDING if refill is CHARGED else CHARGED]
    assert drain.run() == {"finished": 1}
    assert (len(drain.milestones), len(drain.refills)) == (1 + (milestone is not None), 1 + (refill is not CHARGED))


def test_a_milestone_holds_up_no_refill(drain: Drain) -> None:
    """However long it takes, and though the next is asked for meanwhile."""
    made = []

    def slow() -> None:
        made.append(len(drain.refills))
        drain.table.now += cases.LEASE
        drain.table.batch()

    drain.recorded = [slow] * 3
    drain.table.batch()
    for _ in range(3):
        assert drain.run() == {"asked_again": 1}
        drain.table.now += cases.PAUSE
    assert made == [1, 2, 3] and drain.refills == [drain.refill(generation) for generation in (1, 2, 3)]


def test_a_milestone_that_failed_with_no_refill_to_check_is_made_again(drain: Drain) -> None:
    drain.recorded = [RuntimeError("store")]
    drain.table.batch(charged=False)
    assert drain.run() == {"put_off": 1}
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"finished": 1} and len(drain.milestones) == 2 and not drain.refills


@pytest.mark.parametrize("past", [False, True])
def test_a_call_made_past_its_seventh_day_is_claimed_whatever_the_settle_path_last_saw(
    drain: Drain, monkeypatch: pytest.MonkeyPatch, past: bool,
) -> None:
    """Its own check looks again only when this process's clock has come to that
    day, and the call may be the last."""
    monkeypatch.setattr(settle_followup_drain, "record_successful_api_call", acquisition.record_successful_api_call)
    day = NOW + dt.timedelta(seconds=3)
    assert STORE.create_acquisition_attribution(AcquisitionAttribution(
        workspace_id=drain.workspace, anonymous_id="a", first_touch={}, last_touch={}, signup_provider="email",
        signup_at=(day - dt.timedelta(days=7)).isoformat()))
    monkeypatch.setattr(acquisition, "time", SimpleNamespace(monotonic=lambda: 1_000.0))
    acquisition._defer_usage_check(drain.workspace, 60)
    drain.table.batch(called_at=day if past else day - dt.timedelta(microseconds=1))
    assert drain.run() == {"finished": 1}
    record = STORE.get_acquisition_attribution(drain.workspace)
    assert record is not None and list(record.milestones) == [
        "first_successful_api_call", *["retained_api_usage_7d"] * past]


def test_a_settle_written_while_a_payment_is_pending_is_checked_under_a_new_key(drain: Drain) -> None:
    def meanwhile() -> AutoRefillOutcome:
        drain.table.batch()
        return PENDING

    drain.outcomes = [meanwhile]
    drain.table.batch()
    assert drain.run() == {"asked_again": 1}
    drain.table.now += cases.PAUSE
    assert drain.run() == {"finished": 1}
    assert drain.refills == [drain.refill(1), drain.refill(2)]


def test_a_check_is_never_given_up_and_is_told_of_every_hour(drain: Drain, caplog: pytest.LogCaptureFixture) -> None:
    drain.outcomes = [PENDING] * 40
    drain.sending = [False] * 40
    drain.table.batch(windows={("daily", TODAY): 1_200})
    for _ in range(40):
        assert drain.run() == {"put_off": 2}
        drain.table.now += dt.timedelta(minutes=5)
    assert len(_alerts(caplog)) == 4 and all("settle follow-up held" in each for each in _alerts(caplog))
    assert drain.run() == {"finished": 2} and drain.refills[-1] == drain.refill(1) and len(drain.mail) == 1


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


@pytest.mark.parametrize("marked", [(False, False), (False, True), (True, False), (True, True)])
def test_each_check_pays_while_the_balance_is_low_whoever_makes_it(payments: Payments, marked: tuple[bool, ...]) -> None:
    """Two settles are booked before either's check. The first payment leaves $8,
    which is below the level still, so the second check pays as well: as it does
    when both are the settle path's own, which no switch is needed for. A third
    finds enough."""
    drain = payments.drain
    payments.opens_with(11, level=9, refill=10)
    payments.books(1)
    payments.books(12)
    keys = []
    for settle, by_drain in enumerate((*marked, True)):
        if by_drain:
            drain.table.batch()
            row = drain.table.row()
            assert row is not None and drain.run() == {"finished": 1}
            keys.append(drain.refill(row["generation"]))
        else:
            keys.append(payments.own_key(settle))
            auto_refill.maybe_charge_after_settle(drain.workspace, settings=SETTINGS, idempotency_key=keys[-1])
        assert payments.charges == keys[:2]
        if settle < 2:
            payments.webhook(keys[-1], 10)


def test_one_check_of_many_settles_pays_once(payments: Payments) -> None:
    """Where the settle path's, one a settle, would pay twice."""
    payments.opens_with(11, level=9, refill=10)
    payments.settles(1)
    payments.settles(12)
    assert payments.drain.run() == {"finished": 1} and payments.charges == [payments.drain.refill(2)]
    payments.webhook(payments.drain.refill(2), 10)
    assert payments.drain.run() == {} and len(payments.charges) == 1


def test_a_check_that_finds_enough_answers_for_its_own_settles_alone(
    payments: Payments, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its balance was read before the next one's charge came."""
    drain, later = payments.drain, [5]
    payments.opens_with(11, level=9, refill=10)
    payments.settles(1)
    balance = auto_refill.refill_balance

    def meanwhile(*args: Any, **kwargs: Any) -> Any:
        read = balance(*args, **kwargs)
        while later:
            payments.settles(later.pop())
        return read

    monkeypatch.setattr(auto_refill, "refill_balance", meanwhile)
    assert drain.run() == {"asked_again": 1} and not payments.charges
    drain.table.now += cases.PAUSE
    assert drain.run() == {"finished": 1} and payments.charges == [drain.refill(2)]


def test_a_refill_check_that_was_made_is_not_made_again_for_a_milestone(payments: Payments) -> None:
    """The balance falls meanwhile by what no settle charged."""
    drain = payments.drain
    payments.opens_with(11, level=9, refill=10)
    payments.settles(1)
    drain.recorded = [RuntimeError("store")]
    assert drain.run() == {"put_off": 1}
    payments.opens_with(7, level=9, refill=10)
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"finished": 1} and not payments.charges and len(drain.milestones) == 2


def test_a_worker_that_stopped_once_it_had_charged_charges_no_second_time(payments: Payments) -> None:
    """The next makes the same check, under the same key."""
    drain = payments.drain
    payments.opens_with(10, level=5, refill=20)
    payments.settles(6)
    payments.answers = [SystemExit()]
    with pytest.raises(SystemExit):
        drain.run()
    assert drain.run() == {}
    drain.table.now += cases.LEASE
    assert drain.run() == {"finished": 1} and payments.charges == [drain.refill(1)] * 2
    payments.webhook(drain.refill(1), 20)
    payments.settles(1)
    assert drain.run() == {"finished": 1} and len(payments.charges) == 2


@pytest.mark.parametrize("paid", [True, False])
@pytest.mark.parametrize("below", [True, False])
def test_a_worker_whose_claim_ran_out_pays_once_at_most_and_by_the_rule(
    payments: Payments, monkeypatch: pytest.MonkeyPatch, paid: bool, below: bool,
) -> None:
    """It stalls before the payment claim. Meanwhile another makes the same check,
    and is paid, or finds nothing to pay. The stalled one's check is then one more
    of the balance as it is by now, under the key that it shares with the other."""
    drain = payments.drain
    payments.opens_with(10, level=9, refill=10)
    payments.settles(2 if paid else 1)
    charge, stalls, others = settle_followup_drain.maybe_charge_after_settle, [True], []

    def stall(*args: Any, **kwargs: Any) -> AutoRefillOutcome:
        if not stalls:
            return charge(*args, **kwargs)
        stalls.clear()
        drain.table.now += cases.LEASE
        others.append((drain.run(drain.table.worker()), list(payments.charges)))
        if paid:
            payments.webhook(drain.refill(1), 10)
        if below:
            payments.books(10)
        return charge(*args, **kwargs)

    monkeypatch.setattr(settle_followup_drain, "maybe_charge_after_settle", stall)
    assert drain.run() == {"lost": 1} and payments.charges == [drain.refill(1)] * (paid or below)
    assert others == [({"finished": 1}, [drain.refill(1)] * paid)]


@pytest.mark.parametrize("later", [False, True])
def test_a_payment_whose_answer_was_lost_is_not_sent_again_for_another_amount(
    payments: Payments, later: bool,
) -> None:
    """Nobody knows whether the first went through: a person finds out."""
    drain = payments.drain
    payments.opens_with(10, level=9, refill=10)
    payments.settles(2)
    payments.answers = [ConnectionError("its answer was lost")]
    assert drain.run() == {"put_off": 1}
    STORE.update_auto_refill_settings(
        drain.workspace, enabled=True, threshold_microdollars=9_000_000, amount_microdollars=20_000_000)
    if later:
        drain.table.batch()
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"put_off": 1} and payments.charges == [drain.refill(1)]
    outcome = auto_refill.maybe_charge_after_settle(
        drain.workspace, settings=SETTINGS, idempotency_key=drain.refill(1 + later))
    assert (outcome.reason, outcome.retryable) == ("reconcile_required", True)
    assert payments.charges == [drain.refill(1)]


def test_a_payment_whose_answer_is_lost_twice_is_still_the_earlier_checks(payments: Payments) -> None:
    drain = payments.drain
    payments.opens_with(10, level=9, refill=10)
    payments.books(2)
    payments.answers = [ConnectionError("its answer was lost")] * 2
    outcomes = []
    for settle in (1, 2):
        outcomes.append(auto_refill.maybe_charge_after_settle(
            drain.workspace, settings=SETTINGS, idempotency_key=payments.own_key(settle)))
        drain.table.now += dt.timedelta(minutes=5)
    assert payments.charges == [payments.own_key(1)] * 2
    assert [(outcome.retryable, outcome.resent) for outcome in outcomes] == [(True, False), (True, True)]


@pytest.mark.parametrize("declined", [False, True])
@pytest.mark.parametrize("by_drain", [False, True])
def test_an_earlier_payment_sent_again_leaves_the_later_check_to_make(
    payments: Payments, by_drain: bool, declined: bool,
) -> None:
    """Whoever makes that one. The settle path's own takes the answer for its own,
    as it did."""
    drain, own = payments.drain, payments.own_key(2)
    payments.opens_with(10, level=9, refill=10)
    payments.settles(2)
    payments.answers = [ConnectionError("its answer was lost")]
    assert drain.run() == {"put_off": 1}
    payments.books(10)

    def check(*, again: bool) -> None:
        if by_drain:
            assert drain.run() == ({"put_off": 1} if again else {"finished": 1})
        else:
            outcome = auto_refill.maybe_charge_after_settle(
                drain.workspace, settings=SETTINGS, idempotency_key=own)
            assert outcome.resent is again and not outcome.retryable

    if by_drain:
        drain.table.batch()
        own = drain.refill(2)
    drain.table.now += dt.timedelta(minutes=5)
    if declined:
        payments.answers = [stripe.CardError("declined", None, "card_declined")]
    # It finds the first's claim, and sends that payment again.
    check(again=True)
    assert payments.charges == [drain.refill(1)] * 2
    if not declined:
        payments.webhook(drain.refill(1), 10)
    drain.table.now += dt.timedelta(minutes=5)
    check(again=False)
    assert payments.charges == [drain.refill(1)] * 2 + [own]


def test_a_payment_that_was_declined_is_made_again_by_the_next_settle(payments: Payments) -> None:
    drain = payments.drain
    payments.opens_with(10, level=9, refill=10)
    payments.settles(2)
    payments.answers = [stripe.CardError("declined", None, "card_declined")]
    assert drain.run() == {"finished": 1} and payments.charges == [drain.refill(1)]
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {}
    payments.settles(1)
    assert drain.run() == {"finished": 1} and payments.charges == [drain.refill(1), drain.refill(2)]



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


def test_each_window_that_a_settle_crossed_is_told_of(drain: Drain) -> None:
    drain.table.batch(windows={("daily", TODAY): 21_000, ("monthly", TODAY.replace(day=1)): 21_000})
    assert drain.run() == {"finished": 2 + 1}
    assert [message.text_body.count("budget\n") for message in drain.mail] == [1, 1]
    assert "daily (from 2026-12-19 UTC): $0.021 used" in drain.mail[0].text_body
    assert "monthly (from 2026-12-01 UTC): $0.021 used" in drain.mail[1].text_body
    assert drain.marker() == {"daily": TODAY.isoformat(), "monthly": TODAY.replace(day=1).isoformat()}


class Live:
    """The settle path's own budget check, of the drain's key or another."""

    def __init__(self, drain: Drain, monkeypatch: pytest.MonkeyPatch) -> None:
        self.drain, self.now, self.used = drain, NOW, {"daily": 1_200, "monthly": 1_200}
        monkeypatch.setattr(STORE.target, "typed_key_usage", lambda _key: {
            "windows": self.used, "window_starts": window_floors(self.now)})
        monkeypatch.setattr(storage_gcp_settle_followups, "settle_followups", lambda: drain.table.queue)

    def settles(self, *, on: bool = True) -> None:
        budget_alerts.maybe_send_budget_alerts(
            api_key_hash=self.drain.table.key, workspace_id=self.drain.workspace,
            settings=Settings(environment="test", fastpath_settle_followups=on))


@pytest.fixture
def live(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> Live:
    return Live(drain, monkeypatch)


def test_what_the_settle_path_told_of_is_not_told_of_again(drain: Drain, live: Live) -> None:
    """Nor the other way about. One key has settles of both kinds."""
    live.settles()
    assert len(drain.mail) == 1 and "(from" not in drain.mail[0].text_body
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    assert drain.run() == {} and len(drain.mail) == 1
    row = drain.table.row("daily", TODAY)
    assert row is not None and row["alerted"] and drain.table.row("monthly", TODAY.replace(day=1)) is None
    drain.table.key = drain.new_key()
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    assert drain.run() == {"finished": 1} and len(drain.mail) == 2
    live.settles()
    assert len(drain.mail) == 2


def test_each_day_that_the_settle_path_told_of_is_told_of_once(drain: Drain, live: Live) -> None:
    """Though the key's marker knows only the last."""
    drain.table.batch(windows={("daily", TODAY): 1_100}, workspace=False)
    live.settles()
    live.now = TOMORROW
    live.settles()
    assert len(drain.mail) == 2 and drain.marker() == {"daily": TOMORROW.isoformat()}
    drain.table.batch(windows={("daily", TODAY): 1_200, ("daily", TOMORROW): 1_200}, workspace=False)
    assert drain.run() == {} and len(drain.mail) == 2


@pytest.mark.parametrize("why", ["not sent", "raised", "stopped", "not written"])
def test_a_mail_that_the_settle_path_did_not_send_is_the_drains(
    drain: Drain, live: Live, monkeypatch: pytest.MonkeyPatch, why: str,
) -> None:
    """Its marker is there all the same. If the mail went and only that could not
    be written, the owner gets it twice."""
    if why == "not written":
        monkeypatch.setattr(drain.table.queue, "told", MagicMock(side_effect=RuntimeError("store")))
    else:
        drain.sending = [{"not sent": False, "raised": RuntimeError("SES"), "stopped": SystemExit()}[why]]
    if why == "stopped":
        with pytest.raises(SystemExit):
            live.settles()
    else:
        live.settles()
    assert drain.marker() == {"daily": TODAY.isoformat()} and len(drain.mail) == (why == "not written")
    drain.mail.clear()
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    assert drain.run() == {"finished": 1} and len(drain.mail) == 1


def test_the_settle_path_writes_to_the_drain_only_while_it_is_on(drain: Drain, live: Live) -> None:
    live.settles(on=False)
    assert len(drain.mail) == 1 and not drain.table.rows()


def test_a_day_is_told_of_once_by_a_process_whose_midnight_comes_late(drain: Drain, live: Live) -> None:
    """Though another has told of the next one already."""
    live.now = TOMORROW
    live.settles()
    live.now = TOMORROW - dt.timedelta(milliseconds=5)
    for _ in range(3):
        live.settles()
    assert len(drain.mail) == 2 and drain.marker() == {"daily": TODAY.isoformat()}


def test_a_total_is_told_of_as_the_window_that_it_was_summed_for(
    drain: Drain, live: Live, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Midnight comes between the settle path's sum and its mail: the day that has
    begun is still to be told of."""
    for module in (spend_windows, budget_alerts):
        monkeypatch.setattr(module, "utcnow", lambda: TOMORROW, raising=False)
    live.settles()
    assert drain.marker() == {"daily": TODAY.isoformat()}
    drain.table.batch(windows={("daily", TOMORROW): 1_200}, workspace=False)
    assert drain.run() == {"finished": 1} and len(drain.mail) == 2
    assert drain.marker() == {"daily": TOMORROW.isoformat()}


def test_a_worker_whose_row_was_taken_sends_nothing(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> None:
    """It stalls before the mail goes, and another checks the row meanwhile."""
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    get_workspace, stalls, others = STORE.target.get_workspace, [True], []

    def stall(workspace: str) -> Any:
        if stalls:
            stalls.clear()
            drain.table.now += cases.LEASE
            others.append(drain.run(drain.table.worker()))
        return get_workspace(workspace)

    monkeypatch.setattr(STORE.target, "get_workspace", stall)
    assert drain.run() == {"lost": 1} and len(drain.mail) == 1 and others == [{"finished": 1}]


def test_a_mail_is_not_sent_again_because_the_key_could_not_be_marked(
    drain: Drain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    monkeypatch.setattr(STORE.target, "update_key", MagicMock(side_effect=RuntimeError("store")))
    assert drain.run() == {"finished": 1} and len(drain.mail) == 1
    drain.table.batch(windows={("daily", TODAY): 1_300}, workspace=False)
    assert drain.run() == {} and len(drain.mail) == 1


# A window that ends, the one after it, and a key's budget for each.
TURNS = pytest.mark.parametrize(
    ("window", "old_start", "new_start", "limit"),
    [
        ("daily", TODAY, TOMORROW, 1_000),
        ("weekly", dt.datetime(2026, 12, 14, tzinfo=dt.UTC), dt.datetime(2026, 12, 21, tzinfo=dt.UTC), 5_000),
        ("monthly", dt.datetime(2026, 12, 1, tzinfo=dt.UTC), dt.datetime(2027, 1, 1, tzinfo=dt.UTC), 20_000),
    ],
    ids=["day", "week", "month"],
)


@TURNS
def test_a_budget_crossed_just_before_midnight_is_told_of_after_it(
    drain: Drain, window: str, old_start: dt.datetime, new_start: dt.datetime, limit: int,
) -> None:
    drain.key = drain.table.key = drain.new_key(
        limit_daily_microdollars=1_000,
        limit_weekly_microdollars=5_000,
        limit_monthly_microdollars=20_000,
    )
    drain.table.now = new_start - dt.timedelta(seconds=10)
    drain.table.batch(windows={(window, old_start): limit + 200})
    drain.table.now = new_start + dt.timedelta(seconds=1)
    drain.table.batch(windows={(window, new_start): 3})
    assert drain.run() == {"finished": 3} and len(drain.mail) == 1
    assert drain.marker() == {window: old_start.isoformat()}
    assert f"{window} (from {old_start:%Y-%m-%d} UTC)" in drain.mail[0].text_body
    drain.table.batch(windows={(window, new_start): limit + 1})
    assert drain.run() == {"finished": 2} and len(drain.mail) == 2
    assert drain.marker() == {window: new_start.isoformat()} and drain.mail[0].text_body != drain.mail[1].text_body
    assert f"{window} (from {new_start:%Y-%m-%d} UTC)" in drain.mail[1].text_body
    # The older window asks for nothing more.
    drain.table.batch(windows={(window, old_start): limit + 300})
    assert drain.run() == {"finished": 1} and len(drain.mail) == 2


@TURNS
@pytest.mark.parametrize("together", [True, False])
@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["old-first", "new-first"])
def test_both_days_over_the_budget_are_two_mails(
    drain: Drain,
    window: str,
    old_start: dt.datetime,
    new_start: dt.datetime,
    limit: int,
    order: tuple[int, int],
    together: bool,
) -> None:
    """Whichever is checked first, in one pass or in two, across a day's, a week's or a month's turn."""
    drain.key = drain.table.key = drain.new_key(
        limit_daily_microdollars=1_000,
        limit_weekly_microdollars=5_000,
        limit_monthly_microdollars=20_000,
    )
    pair = (old_start, new_start)
    for second, idx in enumerate(order):
        drain.table.now = new_start + dt.timedelta(seconds=second)
        drain.table.batch(windows={(window, pair[idx]): limit + 200}, workspace=False)
        if not together:
            assert drain.run() == {"finished": 1} and len(drain.mail) == second + 1
    assert drain.run() == ({"finished": 2} if together else {}) and len(drain.mail) == 2
    assert drain.marker() == {window: new_start.isoformat()}


@pytest.mark.parametrize("last", [TODAY, TOMORROW])
def test_the_older_days_mark_that_comes_last_changes_nothing(
    drain: Drain, last: dt.datetime,
) -> None:
    """Its worker read the key, and was sending its mail, as another told of the next
    day, or that one's as another told of the older."""
    first = TOMORROW if last == TODAY else TODAY
    drain.table.now = max(drain.table.now, last)
    drain.table.batch(windows={("daily", last): 1_200}, workspace=False)

    def meanwhile() -> bool:
        drain.table.now = TOMORROW
        drain.table.batch(windows={("daily", first): 1_200}, workspace=False)
        told.append((drain.run(drain.table.worker()), drain.marker()))
        return True

    told: list[Any] = []
    drain.sending = [meanwhile]
    assert drain.run() == {"finished": 1} and len(drain.mail) == 2
    assert told == [({"finished": 1}, {"daily": first.isoformat()})]
    assert drain.marker() == {"daily": TOMORROW.isoformat()}


def test_a_mark_of_one_window_leaves_the_others(drain: Drain) -> None:
    for windows in ({("monthly", cases.MONTH): 21_000}, {("daily", TODAY): 1_200}):
        drain.table.batch(windows=windows, workspace=False)
        assert drain.run() == {"finished": 1}
    assert drain.marker() == {"daily": TODAY.isoformat(), "monthly": cases.MONTH.isoformat()}


def test_a_check_is_in_no_others_way_however_long_it_takes(drain: Drain) -> None:
    """While one is under way another worker makes all the others, and what was made is
    written down at once. One that takes longer than its claim is made again, by whoever
    is next, and is still in nobody's way."""
    drain.table.batch(windows={("daily", TODAY): 1_200, ("monthly", cases.MONTH): 1_200}, workspace=False)
    drain.table.now += dt.timedelta(seconds=1)
    drain.table.batch()
    others = []

    def slow() -> AutoRefillOutcome:
        drain.table.key = drain.new_key()
        drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
        others.append(drain.run(drain.table.worker()))
        drain.table.now += cases.LEASE
        return CHARGED

    def slower() -> AutoRefillOutcome:
        assert slow() is CHARGED
        others.append(drain.run(drain.table.worker()))
        return CHARGED

    drain.outcomes = [slower, slow]
    assert drain.run() == {"finished": 2, "lost": 1}
    # The second worker's own check was as slow, and its row was nobody's by then.
    assert others == [{"finished": 1}, {"finished": 1}, {"finished": 1}] and len(drain.mail) == 3
    assert drain.refills == [drain.refill(1)] * 2


@pytest.mark.parametrize("step", ["claim", "finish"])
def test_a_check_that_the_store_does_not_take_is_in_no_others_way(
    drain: Drain, monkeypatch: pytest.MonkeyPatch, step: str,
) -> None:
    """The pass still says that it could not."""
    take = getattr(drain.table.queue, step)

    def refused(of: Any, *rest: Any) -> Any:
        _workspace, key_hash, *_rest = of if step == "claim" else of.row.key
        if not key_hash:
            raise DeadlineExceeded("no")
        return take(of, *rest)

    monkeypatch.setattr(drain.table.queue, step, refused)
    drain.table.batch()
    drain.table.now += dt.timedelta(seconds=1)
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    with pytest.raises(DeadlineExceeded):
        drain.run()
    assert len(drain.mail) == 1 and len(drain.refills) == (step == "finish")


class Refusing:
    """The rows that the store lets no worker of the drain's claim, and which it was
    asked for."""

    def __init__(self, drain: Drain, monkeypatch: pytest.MonkeyPatch, *, seconds: int = 0) -> None:
        self.keys: set[str] = set()
        self.asked: list[str] = []
        claim = drain.table.queue._run

        def run(txn: Callable[[Any], Any], what: str) -> Any:
            def refused(transaction: Any) -> Any:
                read = transaction.read

                def reads(table: str, columns: Any, keyset: Any) -> Any:
                    key = list(keyset.keys)[0][1]
                    self.asked.append(key)
                    if key in self.keys:
                        drain.table.now += dt.timedelta(seconds=seconds)
                        raise DeadlineExceeded("no")
                    return read(table, columns, keyset)

                with monkeypatch.context() as reading:
                    reading.setattr(transaction, "read", reads)
                    return txn(transaction)

            return claim(refused, what)

        monkeypatch.setattr(drain.table.queue, "_run", run)


def test_claims_that_the_store_refuses_slowly_are_in_no_others_way(
    drain: Drain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """However long each takes: the next pass begins with one that was not tried."""
    refusing = Refusing(drain, monkeypatch, seconds=20)
    for _ in range(3):
        drain.table.key = drain.new_key()
        drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
        refusing.keys.add(drain.table.key)
        drain.table.now += dt.timedelta(seconds=1)
    drain.table.batch()
    for passes in range(3):
        refusing.asked.clear()
        with pytest.raises(DeadlineExceeded):
            drain.run()
        assert len(drain.refills) == (passes > 0)
        # Each has its turn, also once the workspace's is made.
        assert set(refusing.asked) - {""} == refusing.keys


def test_claims_that_the_store_refuses_quickly_are_in_no_others_way(
    drain: Drain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """However many there are: a pass tries no more than it looks at once, and the next
    begins with others."""
    monkeypatch.setattr(settle_followup_drain, "ROWS_PER_LOOK", 2)
    refusing = Refusing(drain, monkeypatch, seconds=1)
    keys = [drain.new_key() for _ in range(5)]
    for key in keys:
        drain.table.key = key
        drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
        drain.table.now += dt.timedelta(seconds=1)
    refusing.keys.update(keys)
    asked = []
    for _ in range(5):
        with pytest.raises(DeadlineExceeded):
            drain.run()
        drain.table.now += dt.timedelta(seconds=5)
        asked.append(refusing.asked.copy())
        refusing.asked.clear()
    in_turn = keys * 2
    assert asked == [in_turn[i:i + 2] for i in range(0, 10, 2)]
    # One that it takes again is made in its turn.
    refusing.keys.discard(keys[2])
    for made in (0, 1):
        with pytest.raises(DeadlineExceeded):
            drain.run()
        assert len(drain.mail) == made
    assert refusing.asked[2:4] == [keys[2], keys[2]]
    # Once there is none left that it refuses, it looks at no more rows than it can try.
    refusing.keys.clear()
    drain.run()
    drain.run()
    assert len(drain.mail) == 5 and not drain.table.queue._refused


def test_a_check_whose_claim_was_refused_once_has_no_turn_before_others(
    drain: Drain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nor one that the store refuses now and then, whose due time goes on meanwhile."""
    refusing = Refusing(drain, monkeypatch)
    drain.table.batch()
    refusing.keys.add("")
    with pytest.raises(DeadlineExceeded):
        drain.run()
    refusing.keys.clear()
    drain.table.now += dt.timedelta(seconds=1)
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)

    def slow() -> AutoRefillOutcome:
        drain.table.now += dt.timedelta(seconds=61)
        drain.table.batch()
        return CHARGED

    drain.outcomes = [slow] * 2
    for made in (0, 1):
        assert drain.run() == {"asked_again": 1, **({"finished": 1} if made else {})}
        assert len(drain.mail) == made
        drain.table.now += cases.PAUSE


def test_a_claim_that_was_written_but_not_answered_is_due_since_it_ran_out(
    drain: Drain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not since this worker was told that it was refused."""
    queue = drain.table.queue
    drain.table.batch()
    with monkeypatch.context() as loses:
        run = queue._run

        def lost(txn: Any, what: str) -> Any:
            run(txn, what)
            raise DeadlineExceeded("its answer was lost")

        loses.setattr(queue, "_run", lost)
        with pytest.raises(DeadlineExceeded):
            queue.claim(queue.due(limit=1)[0].key)
    drain.table.now += dt.timedelta(seconds=1)
    drain.table.batch(windows={("daily", TODAY): 1}, workspace=False)
    drain.table.now += cases.LEASE
    assert [row.key[2] for row in queue.due(limit=2)] == ["daily", ""]


@pytest.mark.parametrize("step", ["claim", "its answer", "holds", "finish"])
def test_a_window_that_the_store_does_not_take_holds_up_no_other_of_its_key(
    drain: Drain, monkeypatch: pytest.MonkeyPatch, step: str,
) -> None:
    """Though both are over their budgets, and due at one moment each time."""
    name = "claim" if step == "its answer" else step
    take, month = getattr(drain.table.queue, name), ("monthly", cases.MONTH)

    def refused(of: Any, *rest: Any) -> Any:
        window = of[2] if name == "claim" else of.row.window
        if window == "monthly" and step != "its answer":
            raise DeadlineExceeded("no")
        took = take(of, *rest)
        if window == "monthly":
            raise DeadlineExceeded("its answer was lost")
        return took

    with monkeypatch.context() as refuses:
        refuses.setattr(drain.table.queue, name, refused)
        for passes in range(3):
            day = ("daily", TODAY + dt.timedelta(days=passes))
            drain.table.batch(windows={day: 1_200, month: 21_000}, workspace=False)
            # Looks while nobody can claim what was lost make no difference.
            for _ in range(3):
                try:
                    drain.run()
                except DeadlineExceeded:
                    assert step != "holds"
                drain.table.now += dt.timedelta(seconds=5)
            assert len([each for each in drain.mail if "daily" in each.subject]) == passes + 1
            drain.table.now += dt.timedelta(days=1)
    assert drain.run() == {"finished": 1} and "monthly" in drain.mail[-1].subject


def test_a_claim_whose_answer_is_lost_each_time_is_told_of(
    drain: Drain, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """No worker has the claim, and for as long as it lasts none sees the row."""
    claim = drain.table.queue.claim

    def lost(*of: Any) -> Any:
        claim(*of)
        raise DeadlineExceeded("its answer was lost")

    drain.table.now = TODAY
    drain.table.batch()
    with monkeypatch.context() as loses:
        loses.setattr(drain.table.queue, "claim", lost)
        for _ in range(24):
            with pytest.raises(DeadlineExceeded):
                drain.run()
            assert drain.run() == {}
            drain.table.now += cases.LEASE
    assert len(_alerts(caplog)) == 2 and all("settle follow-ups late" in told for told in _alerts(caplog))
    assert drain.run() == {"finished": 1}


def test_a_mail_that_was_not_sent_puts_off_no_window_that_was_not_crossed(
    drain: Drain, caplog: pytest.LogCaptureFixture,
) -> None:
    """Nor is it told of as one that waits."""
    drain.sending = [False] * 7
    drain.table.batch(windows={("daily", TODAY): 1_200, ("monthly", cases.MONTH): 1_200}, workspace=False)
    assert drain.run() == {"finished": 1, "put_off": 1}
    for _ in range(6):
        drain.table.now += dt.timedelta(minutes=5)
        assert drain.run() == {"put_off": 1}
    (told,) = _alerts(caplog)
    assert "settle follow-up held" in told and "window=daily" in told


# SES says the last of an address of ours too.
@pytest.mark.parametrize("sent", [False, RuntimeError("SES"), EmailAddressRejected()])
def test_a_mail_that_was_not_sent_is_sent_later(drain: Drain, sent: Any) -> None:
    drain.sending = [sent]
    drain.table.batch(windows={("daily", TODAY): 1_200, ("monthly", cases.MONTH): 21_000}, workspace=False)
    assert drain.run() == {"put_off": 1, "finished": 1} and drain.marker() == {"monthly": cases.MONTH.isoformat()}
    assert drain.run() == {}
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"finished": 1} and len(drain.marker()) == 2
    assert ["monthly" in each.subject for each in drain.mail] == [True, False]


@pytest.mark.parametrize("disabled", [False, True])
def test_a_mail_does_not_say_that_the_key_still_works(drain: Drain, disabled: bool) -> None:
    """Its owner can have disabled the key since, or it has ended, and is told what it
    spent all the same."""
    drain.sending = [False]
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    assert drain.run() == {"put_off": 1}
    STORE.update_key(drain.key, {"disabled": disabled})
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"finished": 1}
    (mail,) = drain.mail
    assert mail.html_body is not None
    for body in (mail.text_body, mail.html_body):
        assert "still working" not in body.lower() and "Alert mode does not block requests." in body
    assert "UTC): $0.0012 used of a " in mail.text_body
    assert "UTC): <strong>$0.0012</strong> used of a " in mail.html_body


@pytest.mark.parametrize("blocked", ["before", "as it is sent"])
def test_an_address_that_is_blocked_is_not_tried_again(
    drain: Drain, monkeypatch: pytest.MonkeyPatch, blocked: str,
) -> None:
    """Nor once it is let in again."""
    with monkeypatch.context() as blocks:
        def block() -> bool:
            blocks.setattr(STORE.target, "is_email_blocked", lambda _to: True)
            return False

        if blocked == "before":
            block()
        else:
            drain.sending = [block]
        drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
        assert drain.run() == {"finished": 1} and drain.marker() and not drain.sending
    drain.table.now += dt.timedelta(minutes=5)
    drain.table.batch(windows={("daily", TODAY): 1_300}, workspace=False)
    assert drain.run() == {} and not drain.mail


@pytest.mark.parametrize("why", ["rejected", "no owner's address", "no workspace"])
def test_a_mail_that_no_one_can_get_is_not_tried_again(drain: Drain, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    if why == "rejected":
        drain.sending = [EmailAddressRejected()]
        owner = STORE.get_user(drain.user.id)
        monkeypatch.setattr(STORE.target, "get_user", lambda _id: replace(owner, email="no address"))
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


def test_a_row_that_another_has_by_now_is_no_check_of_this_pass(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> None:
    drain.table.batch()
    monkeypatch.setattr(drain.table.queue, "claim", lambda *_of: None)
    assert drain.run() == {} and not drain.refills


def test_a_pass_looks_again_while_there_may_be_more(
    drain: Drain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settle_followup_drain, "ROWS_PER_LOOK", 2)
    monkeypatch.setattr(settle_followup_drain, "LOOKS_PER_PASS", 3)
    drain.table.batch(windows={("daily", TODAY + dt.timedelta(days=n)): 1 for n in range(7)}, workspace=False)
    assert drain.run() == {"finished": 6}
    assert drain.run() == {"finished": 1}


def test_a_pass_ends_in_time_for_its_heartbeat(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> None:
    """However many checks are waiting, found by one look or by many."""
    for rows in (1, 50):
        monkeypatch.setattr(settle_followup_drain, "ROWS_PER_LOOK", rows)
        began = drain.table.now
        read = STORE.target.get_key_by_hash

        def slow(key_hash: str, read: Any = read) -> Any:
            drain.table.now += dt.timedelta(seconds=30)
            return read(key_hash)

        for _ in range(3):
            drain.table.key = drain.new_key()
            drain.table.batch(windows={("daily", TODAY): 1}, workspace=False)
        with monkeypatch.context() as slowly:
            slowly.setattr(STORE.target, "get_key_by_hash", slow)
            assert drain.run() == {"finished": 2} and drain.table.now == began + dt.timedelta(minutes=1)
        # The one that was not come to is nobody's, and as old as it was.
        (left,) = [row for row in drain.table.rows().values() if row["due_at"] is not None]
        assert (left["claim_id"], left["due_at"]) == (None, began)
        assert drain.run() == {"finished": 1}


def test_a_workspace_that_settles_all_the_while_goes_behind_the_rest(
    drain: Drain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settle_followup_drain, "ROWS_PER_LOOK", 1)

    def settles_on() -> AutoRefillOutcome:
        drain.table.now += dt.timedelta(seconds=20)
        drain.table.batch()
        return CHARGED

    drain.outcomes = [settles_on] * 5
    drain.table.batch()
    drain.table.now += dt.timedelta(seconds=1)
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    # Its row is checked once and then waits, so the other has its turn and the
    # pass does not go on checking the busy one.
    assert drain.run() == {"asked_again": 1, "finished": 1} and len(drain.mail) == 1
    assert len(drain.refills) == 1
    assert drain.run() == {}
    drain.table.now += cases.PAUSE
    assert drain.run() == {"asked_again": 1} and len(drain.refills) == 2


@pytest.mark.parametrize("surface", ["internal", "public", "settle-drain"])
def test_a_process_without_the_payments_makes_none(drain: Drain, surface: str) -> None:
    with pytest.raises(RuntimeError, match="control plane"):
        drain_settle_followups(Settings(environment="test", service_surface=surface), queue=drain.table.queue)


def test_a_store_that_holds_none_is_a_fault() -> None:
    with pytest.raises(RuntimeError, match="Spanner"):
        settle_followup_drain.SettleFollowupDrainPass().run(SETTINGS)


def test_a_worker_looks_at_the_rows_whose_turn_has_not_come_and_goes_for_the_others(
    drain: Drain, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Of those whose turn has come, for the one first that could be claimed for longest."""
    table = drain.table
    table.batch()
    table.now += dt.timedelta(seconds=1)
    table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    # A worker whose turn for the older comes the later, and for neither by now.
    worker, turns = next(
        (worker, turns) for worker in _workers(monkeypatch, table, 1024)
        if table.now < (turns := [row.turn for row in worker.due(limit=50)])[1] < turns[0])
    # It looks once: as many as a look finds are due, and none is its to make.
    monkeypatch.setattr(settle_followup_drain, "ROWS_PER_LOOK", 2)
    looks: list[int] = []
    due = worker.due
    monkeypatch.setattr(worker, "due", lambda *, limit: looks.append(limit) or due(limit=limit))
    assert drain.run(worker) == {} and looks == [2] and not drain.refills and not drain.mail
    monkeypatch.setattr(settle_followup_drain, "ROWS_PER_LOOK", 50)
    went: list[str] = []
    claim = worker.claim
    monkeypatch.setattr(worker, "claim", lambda key, since: went.append(key[2]) or claim(key, since))
    table.now = turns[1]
    with monkeypatch.context() as ending:
        ending.setattr(settle_followup_drain, "_make", lambda row, *_: went.append(row.key[2]))
        assert drain.run(worker) == {} and went == ["daily"]
    table.now = turns[0]
    went.clear()
    assert drain.run(worker) == {"finished": 2} and went == ["", "daily"]
    assert not _alerts(caplog)


def test_a_row_that_another_checked_and_was_asked_for_again_waits_for_the_next_look(drain: Drain) -> None:
    """Whose turn for it is counted from when it was asked for."""
    table = drain.table
    table.batch()
    table.now += dt.timedelta(seconds=1)
    table.batch(windows={("daily", TODAY): 1}, workspace=False)

    def meanwhile() -> AutoRefillOutcome:
        table.now += dt.timedelta(seconds=1)
        assert drain.run(table.worker()) == {"finished": 1}
        table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
        return CHARGED

    drain.outcomes = [meanwhile]
    assert drain.run() == {"finished": 1} and not drain.mail and len(drain.refills) == 1
    assert table.queue.passed_over == {"read": 1}
    assert drain.run() == {"finished": 1} and len(drain.mail) == 1


def test_a_turn_that_comes_during_a_check_counts_at_the_next(
    drain: Drain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next check is that of the row that could be claimed for longest by then."""
    table, days = drain.table, [TODAY + dt.timedelta(days=n) for n in range(3)]
    for day in days:
        table.batch(windows={("daily", day): 1}, workspace=False)
    # At the second after the middle one the first and the last have had their turns.
    worker, middle = next(
        (worker, turns[1]) for worker in _workers(monkeypatch, table, 1024)
        if (turns := [row.turn for row in worker.due(limit=50)])[0] < turns[2] < turns[1])
    table.now = middle - dt.timedelta(microseconds=1)
    went: list[dt.datetime] = []

    def takes_a_while(row: Due, *_rest: Any) -> None:
        went.append(row.key[3])
        table.now = middle

    monkeypatch.setattr(settle_followup_drain, "_make", takes_a_while)
    assert drain.run(worker) == {} and went == days


def test_the_turns_of_all_the_rows_are_read_as_of_one_moment(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> None:
    """Or a worker that is held up between two of them goes for the later."""
    table = drain.table
    table.batch()
    table.now += dt.timedelta(seconds=1)
    table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    worker, turns = next(
        (worker, turns) for worker in _workers(monkeypatch, table, 1024)
        if table.now < (turns := [row.turn for row in worker.due(limit=50)])[0] < turns[1])
    went: list[str] = []
    monkeypatch.setattr(settle_followup_drain, "_make", lambda row, *_: went.append(row.key[2]))
    orders = set()
    # Neither turn has come before it is held up, and both have after, whichever of
    # its readings of the clock that is between.
    for held_up_after in range(20):
        readings = itertools.count()
        monkeypatch.setattr(worker, "clock", lambda after=held_up_after, readings=readings: (
            table.now if next(readings) < after else turns[1]))
        went.clear()
        drain.run(worker)
        orders.add(tuple(went))
    assert orders == {(), ("", "daily")}


def test_a_look_is_as_of_when_it_has_its_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Which can take a while: a row that is due by then is not left to the next look."""
    table = Table(Rows())
    table.batch()
    table.now = NOW - dt.timedelta(seconds=1)
    snapshot = table.database.snapshot

    def slow() -> Any:
        table.now = NOW
        return snapshot()

    assert not table.queue.due(limit=50)
    monkeypatch.setattr(table.database, "snapshot", slow)
    assert [row.due_at for row in table.queue.due(limit=50)] == [NOW]


def test_a_refused_rows_turn_is_counted_from_its_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """However long ago it could be claimed, or each look would go for it at once."""
    table = Table(Rows())
    table.batch()
    ((key, _row),) = table.rows().items()
    table.now += dt.timedelta(hours=1)
    worker = next(worker for worker in _workers(monkeypatch, table, 1024) if worker._turn(key, table.now) > table.now)
    (before,) = worker.due(limit=50)
    assert before.turn < table.now
    with monkeypatch.context() as refuses:
        refuses.setattr(worker, "_run", MagicMock(side_effect=ServiceUnavailable("no")))
        with pytest.raises(ServiceUnavailable):
            worker.claim(before.key, before.since)
    (after,) = worker.due(limit=50)
    assert after.since == before.since == NOW and after.turn == worker._turn(key, table.now) > table.now
    # It is still the row that the look found.
    assert worker.claim(after.key, after.since) is not None


def test_a_row_that_is_late_is_told_of_by_a_worker_whose_turn_has_not_come(
    drain: Drain, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Its claim ran out just now, so its turns count from now."""
    table = drain.table
    table.batch()
    table.now += dt.timedelta(minutes=5)
    table.claimed()
    table.now += dt.timedelta(minutes=5)
    worker = next(worker for worker in _workers(monkeypatch, table, 1024) if worker.due(limit=1)[0].turn > table.now)
    assert drain.run(worker) == {} and not drain.refills
    assert len(_alerts(caplog)) == 1 and "settle follow-ups late" in _alerts(caplog)[0]


def test_a_processs_passes_have_one_queue(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> None:
    """Which knows what it was refused."""
    made: list[Any] = []
    monkeypatch.setattr(settle_followup_drain, "settle_followups", lambda: made.append(1) or drain.table.queue)
    drain_pass = settle_followup_drain.SettleFollowupDrainPass()
    for _ in range(2):
        drain.table.batch()
        assert drain_pass.run(SETTINGS) == {"finished": 1}
    assert len(made) == 1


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


def test_the_row_that_is_latest_says_how_late_they_are(drain: Drain, caplog: pytest.LogCaptureFixture) -> None:
    """Which is not the first to be looked at, if its claim ran out."""
    drain.table.batch(windows={("monthly", cases.MONTH): 1}, workspace=False)
    drain.table.now += dt.timedelta(minutes=5)
    drain.table.claimed()
    drain.table.now += dt.timedelta(seconds=1)
    drain.table.batch(windows={("daily", TODAY): 1}, workspace=False)
    drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"finished": 2}
    (told,) = _alerts(caplog)
    assert "settle follow-ups late overdue_seconds=601" in told


def test_a_row_that_was_late_is_told_of_in_the_hour_that_it_was(
    drain: Drain, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker that stopped once it had claimed it does not take a later hour's alert."""
    drain.table.now = TODAY
    claim = drain.table.queue.claim

    def stops(*of: Any) -> Any:
        claimed = claim(*of)
        drain.table.now += dt.timedelta(hours=1)
        return claimed

    drain.table.batch()
    drain.table.now += dt.timedelta(minutes=10)
    with monkeypatch.context() as stalls:
        stalls.setattr(drain.table.queue, "claim", stops)
        assert drain.run() == {"finished": 1}
    drain.table.batch()
    drain.table.now += dt.timedelta(minutes=10)
    assert drain.run() == {"finished": 1}
    assert ["late" in told for told in _alerts(caplog)] == [True, True]


def test_workers_that_keep_stopping_are_told_of(drain: Drain, caplog: pytest.LogCaptureFixture) -> None:
    """A claim does not make a row any less late."""
    drain.table.batch()
    for claims in range(3):
        assert not _alerts(caplog)
        claim = drain.table.claimed()
        drain.table.now = claim.until
        assert claim.row.due_at == NOW, claims
    assert drain.run() == {"finished": 1}
    (told,) = _alerts(caplog)
    assert "settle follow-ups late overdue_seconds=900" in told


def test_a_worker_that_stopped_tells_of_no_row_that_another_has_finished(
    drain: Drain, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Or the hour's alert would be spent on it."""
    drain.table.batch()
    claim = drain.table.queue.claim

    def stall(*of: Any) -> Any:
        claimed = claim(*of)
        monkeypatch.undo()
        drain.table.now += cases.LEASE
        assert drain.run(drain.table.worker()) == {"finished": 1}
        drain.table.now += cases.LEASE
        return claimed

    with monkeypatch.context() as stalls:
        stalls.setattr(drain.table.queue, "claim", stall)
        stalls.setattr(monkeypatch, "undo", stalls.undo)
        assert drain.run() == {"lost": 1}
    assert not _alerts(caplog)


def test_a_worker_that_stopped_once_it_put_a_check_off_tells_of_no_long_wait(
    drain: Drain, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another can have made the check since."""
    finish = drain.table.queue.finish

    def stops(claim: Any, checked: Any) -> Any:
        ended = finish(claim, checked)
        drain.table.now += dt.timedelta(hours=1)
        return ended

    monkeypatch.setattr(drain.table.queue, "finish", stops)
    drain.outcomes = [PENDING]
    drain.table.batch()
    assert drain.run() == {"put_off": 1} and not _alerts(caplog)


def test_a_worker_that_stopped_tells_of_a_long_wait_in_the_hour_that_it_was_found(
    drain: Drain, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another can have made the check since, and a later hour's alert is for what
    waits then."""
    drain.table.now = TODAY
    drain.outcomes = [PENDING] * 8
    drain.table.batch()
    for _ in range(7):
        assert drain.run() == {"put_off": 1}
        drain.table.now += dt.timedelta(minutes=5)
    assert len(_alerts(caplog)) == 1
    finish = drain.table.queue.finish

    def stops(claim: Any, checked: Any) -> Any:
        ended = finish(claim, checked)
        drain.table.now += dt.timedelta(minutes=30)
        return ended

    with monkeypatch.context() as stalls:
        stalls.setattr(drain.table.queue, "finish", stops)
        assert drain.run() == {"put_off": 1} and drain.table.now.hour == 1
    assert len(_alerts(caplog)) == 1
    drain.outcomes = [PENDING]
    assert drain.run() == {"put_off": 1}
    assert ["held" in told for told in _alerts(caplog)] == [True, False, True]


def test_a_pass_asks_once_whether_an_hours_alert_was_raised(
    drain: Drain, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """However many of its rows call for it: each time is a write."""
    asked: list[str] = []
    monkeypatch.setattr(STORE.target, "record_webhook_event_once", lambda _kind, key: bool(asked.append(key)))
    monkeypatch.setattr(settle_followup_drain, "ROWS_PER_LOOK", 2)
    for _ in range(5):
        drain.table.key = drain.new_key()
        drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    for held in (0, 1):
        drain.table.now += dt.timedelta(minutes=30)
        drain.sending = [False] * 5
        assert drain.run() == {"put_off": 5}
        assert [each.split("@")[0] for each in asked] == ["settle-followups|late", "settle-followups|held"] * (held + 1)
    assert not _alerts(caplog)


def test_a_check_that_cannot_be_made_is_told_of_though_settles_keep_asking(
    drain: Drain, caplog: pytest.LogCaptureFixture,
) -> None:
    """The batch that lands during each leaves the row due, and as old as it was."""
    def another() -> AutoRefillOutcome:
        drain.table.batch()
        return PENDING

    drain.table.batch()
    drain.outcomes = [another] * 7
    for _ in range(6):
        assert drain.run() == {"asked_again": 1} and not _alerts(caplog)
        drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"asked_again": 1}
    (told,) = _alerts(caplog)
    assert "settle follow-up held row_pending_seconds=1800" in told


def test_an_hours_alert_is_the_hours_it_is_raised_in(drain: Drain, monkeypatch: pytest.MonkeyPatch) -> None:
    """A check can take from one hour into the next."""
    raised = []
    monkeypatch.setattr(STORE.target, "record_webhook_event_once", lambda _kind, key: raised.append(key) or True)
    drain.table.now = TODAY + dt.timedelta(minutes=49)

    def slow() -> AutoRefillOutcome:
        drain.table.now += dt.timedelta(minutes=2)
        return PENDING

    drain.table.batch()
    drain.table.now += dt.timedelta(minutes=10)
    drain.outcomes = [slow] + [PENDING] * 6
    for _ in range(7):
        assert drain.run() == {"put_off": 1}
        drain.table.now += dt.timedelta(minutes=5)
    assert raised[0] == "settle-followups|late@2026-12-19T00" and set(raised[1:]) == {"settle-followups|held@2026-12-19T01"}


def test_the_alerts_text_says_of_a_held_check_no_more_than_is_so() -> None:
    """The row of the alert in docs/runbooks/fastpath-alerts.md: a row with a
    `due_at` is not given up, and its check is of what it asks then; an answer of
    the refill's is of one call, and the text gives no account of what each
    answer means, which is the refill's code."""
    alerts = (Path(__file__).resolve().parents[1] / "docs" / "runbooks" / "fastpath-alerts.md").read_text(encoding="utf-8")
    (row,) = [line for line in alerts.splitlines()
              if line.startswith("| `ALERT settle follow-up held row_pending_seconds=N workspace_id=W")]
    for sentence in (
        "One row's check failed, and `N` is half an hour or more: the time from when the row began to wait, as "
        "this worker claimed it, to when the worker looked, which is after it made the row's checks. `R` is "
        "what the check answered, or the class of what it raised. The row need not have waited, or failed, for "
        "all that time: another process can have finished it once this worker's claim ran out, and a row that "
        "waited to be tried counts from when it began to wait.",
        "While the row has a `due_at` it is not given up: a check is made again of what the row asks then, which "
        "a later settle's asking can have replaced.",
        "Anything else is what the refill's check answered without raising, and no such line was written. An "
        "answer is of that one call: it says neither how the refill stands now nor whether a payment was made or "
        "its credit booked.",
        "What each answer is, and every way to it, is the refill's code "
        "(`src/trusted_router/services/auto_refill.py` and `src/trusted_router/refill_claim.py`, with their "
        "tests); a payment that is not resolved is for `auto-refill-reconciliation.md`. A row is owed a check "
        "while its `due_at` is set, and not for being there: a workspace's row stays for good, with no `due_at` "
        "once nothing is owed (`fastpath/schema/fastpath.sql`). |",
    ):
        assert row.count(sentence) == 1, sentence
    # No answer is explained in the row, and nothing is said of an email's error.
    for gone in ("never given up", "by its own key", "its refill is `pending` then", "A budget email's error",
                 "another check's charge", "has each)", "stays until its check can be made",
                 "`charged`", "`account_changed`", "`rate_limited`", "`reconcile_required`", "`stripe_error",
                 "While the row is there", "A row that is still there is still owed a check",
                 "half an hour or more after the row began to wait"):
        assert gone not in row, gone
    # What is owed is by `due_at`, as the table's own account has it, and the worker's claim.
    root = Path(__file__).resolve().parents[1]
    schema = " ".join(line.removeprefix("--").strip() for line in
                      (root / "fastpath" / "schema" / "fastpath.sql").read_text(encoding="utf-8").splitlines())
    assert "It is never deleted, so no generation comes again." in schema
    assert "due_at is when a worker may next take the row, NULL once there is nothing to check" in schema
    # The paragraph above the rows: neither the line nor the issue is sure, and the search has more than alerts.
    flat = " ".join(alerts.split())
    for sentence in (
        "Each is meant as a Sentry issue and an `ERROR` line of the router's, once an hour for all the processes "
        "together, and neither is sure: a process that cannot ask whether another has raised it raises it all "
        "the same, so there can be more, and one that stopped once it had taken the hour for its own leaves the "
        "hour without the line or the issue (`src/trusted_router/synthetic/alerts.py`).",
        "That search also gives lines that are no alert: an attempt that did not raise it, whether another "
        "process had the hour or the same pass had asked already, writes `INFO "
        "trusted_router.synthetic.alerts alert already emitted by a peer:` and then the alert's words.",
    ):
        assert flat.count(sentence) == 1, sentence
    claimed = (root / "src" / "trusted_router" / "synthetic" / "alerts.py").read_text(encoding="utf-8")
    assert claimed.count('safe_log(logger, logging.INFO, "alert already emitted by a peer: %s", message)') == 1
    # The line begins as the router's handler writes any: its level, the logger's name, and the message.
    assert claimed.count("\nlogger = logging.getLogger(__name__)\n") == 1
    console = (root / "src" / "trusted_router" / "main.py").read_text(encoding="utf-8")
    assert console.count('_ApplicationConsoleFormatter("%(levelname)s %(name)s %(message)s")') == 1
    assert "the row had waited half an hour" not in row and "which begin `alert already" not in flat
    # What the row names is there.
    for named in ("fastpath/schema/fastpath.sql", "src/trusted_router/services/auto_refill.py", "src/trusted_router/refill_claim.py",
                  "docs/runbooks/auto-refill-reconciliation.md"):
        assert (root / named).is_file(), named


def test_a_check_that_stays_put_off_is_told_of_after_half_an_hour(
    drain: Drain, caplog: pytest.LogCaptureFixture,
) -> None:
    """By why its refill check was, if its milestone was too."""
    drain.outcomes, drain.recorded = [PENDING] * 7, [RuntimeError("store")] * 7
    drain.table.batch()
    for _ in range(6):
        assert drain.run() == {"put_off": 1} and not _alerts(caplog)
        drain.table.now += dt.timedelta(minutes=5)
    assert drain.run() == {"put_off": 1}
    (told,) = _alerts(caplog)
    assert "settle follow-up held row_pending_seconds=1800" in told and "reason=pending" in told
    drain.table.now += dt.timedelta(minutes=5)
    # One that is made after all is not.
    assert drain.run() == {"finished": 1} and len(_alerts(caplog)) == 1


def test_a_check_whose_end_is_lost_each_time_is_told_of(
    drain: Drain, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """It is put off each time, so it is never late."""
    finish = drain.table.queue.finish

    def lost(*of: Any) -> Any:
        finish(*of)
        raise DeadlineExceeded("its answer was lost")

    monkeypatch.setattr(drain.table.queue, "finish", lost)
    drain.sending, drain.table.now = [False] * 24, TODAY
    drain.table.batch(windows={("daily", TODAY): 1_200}, workspace=False)
    told = []
    for _ in range(24):
        with pytest.raises(DeadlineExceeded):
            drain.run()
        assert drain.run() == {}
        told.append(len(_alerts(caplog)))
        drain.table.now += dt.timedelta(minutes=5)
    assert told == [0] * 6 + [1] * 6 + [2] * 12
    assert all("settle follow-up held" in each for each in _alerts(caplog))
    # One that was made is not told of, whatever became of its end.
    caplog.clear()
    drain.table.now += dt.timedelta(hours=1)
    with pytest.raises(DeadlineExceeded):
        drain.run()
    assert len(drain.mail) == 1 and "held" not in "".join(_alerts(caplog))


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

    def drained(_settings: Settings, *, queue: Any) -> dict[str, int]:
        assert queue is not None
        if down:
            raise ServiceUnavailable("down")
        return {"finished": 1}

    monkeypatch.setattr(settle_followup_drain, "settle_followups", lambda: Table(Rows()).queue)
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


@pytest.fixture
def heartbeats() -> Iterator[None]:
    """Those of this process, as none is when it starts."""
    STORE.reset()
    fleet.reset_for_tests()
    yield
    STORE.reset()
    fleet.reset_for_tests()


@pytest.mark.parametrize(("surface", "on", "runs"), [
    ("combined", True, True), ("control", True, True), ("control", False, False), ("internal", True, False),
    # The public service, whose page the fleet's is: it is given the setting to read the heartbeat.
    ("public", True, False), ("public", False, False),
])
@pytest.mark.usefixtures("heartbeats")
def test_the_drain_runs_only_where_the_checks_are_made(surface: str, on: bool, runs: bool) -> None:
    settings = Settings(environment="test", service_surface=surface, fastpath_settle_followups=on)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    names = [getattr(started, "__name__", "") for started in app.router.on_startup]
    assert ("_start_settle_followup_drain" in names) is runs
    # Every process with the setting reads its heartbeat, and no other.
    assert (fleet.SETTLE_FOLLOWUPS_HEARTBEAT in fleet._REGISTERED_HEARTBEAT_TARGETS) is on
    assert (fleet.SETTLE_FOLLOWUPS_HEARTBEAT in fleet._EXPECTED_HEARTBEATS) is on
    assert fleet.SETTLE_FOLLOWUPS_HEARTBEAT not in fleet.BUILTIN_HEARTBEAT_TARGETS


@pytest.mark.usefixtures("heartbeats")
def test_a_drain_that_never_made_a_pass_is_stale_in_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """A heartbeat that nobody expects has no row till it has beaten."""
    now = [NOW]
    monkeypatch.setattr(fleet, "utcnow", lambda: now[0])
    monkeypatch.setattr(fleet.time, "time", lambda: now[0].timestamp())
    name = fleet.SETTLE_FOLLOWUPS_HEARTBEAT

    def found() -> tuple[Any, ...]:
        (row,) = [row for row in fleet._heartbeat_rows() if row["name"] in {name, "scheduler:another"}]
        stale = [each.subject for each in remediator._detect_stale_heartbeats(SETTINGS)]
        assert (name in stale) is row["stale"]
        return row["last_beat_at"], row["age_seconds"], row["stale"]

    fleet.register_heartbeat_target("scheduler:another")
    fleet.register_heartbeat_target(name, expected=True)
    for after, stale in ((0, False), (fleet.HEARTBEAT_STALE_SECONDS, False), (1, True)):
        now[0] += dt.timedelta(seconds=after)
        fleet.register_heartbeat_target(name, expected=True)
        assert found() == (None, (now[0] - NOW).total_seconds(), stale)
    fleet.write_heartbeat(name, settings=SETTINGS)
    beat, age, stale = found()
    assert beat is not None and age < fleet.HEARTBEAT_BUCKET_SECONDS and not stale


@pytest.mark.usefixtures("heartbeats")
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


def test_a_pass_says_which_claims_it_passed_over(
    drain: Drain, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A worker whose due list is behind another's claim passes the row over in its read,
    and its pass says so, counted from the pass's start."""
    drain.table.batch()
    queue = drain.table.queue
    stale = queue.due(limit=1)
    assert drain.table.worker().claim(stale[0].key) is not None
    queue.passed_over["transaction"] = 5
    monkeypatch.setattr(queue, "due", lambda *, limit: stale)
    with caplog.at_level(logging.INFO, logger=settle_followup_drain.__name__):
        assert drain.run() == {}
    assert queue.passed_over == {"read": 1}
    assert "settle_followups.pass ended= passed_over=read:1" in caplog.text
