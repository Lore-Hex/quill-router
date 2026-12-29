"""Each backend latches on fraud evidence only and recovers principal as before.

Events are built by the live Stripe webhook builder from Stripe-shaped
payloads, so the refund reason and dispute stage travel the production path.
Every test checks the money (recovery target, recovered amount, balance)
before the latch, so a latch failure also shows the money was unchanged.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import itertools
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fakes.postgres import postgres_store_on, sqlite_postgres_conn
from tests.fakes.spanner import make_fake_store
from tests.test_federated_workspace import HOME_RECORD
from trusted_router import storage as memory_storage
from trusted_router import storage_gcp, storage_gcp_trust, storage_postgres, trust_tiers
from trusted_router.routes.internal.webhook import _stripe_adverse_events
from trusted_router.storage import InMemoryStore
from trusted_router.storage_gcp_trust import TRUST_EVENT_COLUMNS
from trusted_router.storage_models import AdverseTrustEvent, CreditProvenance
from trusted_router.storage_trust_reconciliation import SpannerTrustReconciliationRepository
from trusted_router.stripe_trust_history import StripeTrustScan
from trusted_router.trust_reconcile_job import (
    plan_historical_backfill,
    run_recurring_reconciliation,
)
from trusted_router.trust_reconciliation import BackfillMarker, OutstandingAdverse
from trusted_router.trust_tiers import adverse_event_payload

NOW = datetime(2026, 9, 6, 12, tzinfo=UTC)
CREDITED = 1_000_000
#: A 60-cent refund of a 120-cent charge recovers half the credited principal.
REFUND_TARGET = 500_000


@dataclass
class Backend:
    store: Any
    workspace_id: str
    latched: Callable[[], list[bool]]
    balance: Callable[[], int]
    #: The stored payment, refund and dispute rows.
    facts: Callable[[], list[dict[str, Any]]]
    #: The fake Spanner database, for the inbox tests that rewrite a row.
    database: Any = None


def _credit(store: Any, workspace_id: str, payment: str = "pi_latch") -> None:
    assert store.credit_workspace_typed_direct(
        workspace_id,
        CREDITED,
        f"evt_payment_{payment}",
        provenance=CreditProvenance("checkout", "stripe", payment, NOW),
        payment_amount_microdollars=1_200_000,
        currency="usd",
    )


def _spanner(*, funded: bool) -> Backend:
    store, database = make_fake_store()
    workspace_id = store.create_workspace("owner", "latch", trial_credit_microdollars=0).id
    if funded:
        _credit(store, workspace_id)

    def shards() -> list[dict[str, Any]]:
        return [row for (owner, _), row in database.typed["tr_credit_balance"].items() if owner == workspace_id]

    return Backend(
        store,
        workspace_id,
        lambda: [row["trust_latched_at"] is not None for row in shards()],
        lambda: sum(int(row["total_credits"]) for row in shards()),
        lambda: [dict(row) for row in database.typed.get("tr_trust_event", {}).values()],
        database,
    )


def _postgres(*, funded: bool) -> Backend:
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = store.create_workspace("owner", "latch", trial_credit_microdollars=0).id
    if funded:
        _credit(store, workspace_id)

    def latched() -> list[bool]:
        rows = conn.execute(
            "SELECT trust_latched_at FROM tr_credit_balance WHERE workspace_id = %s", (workspace_id,)
        ).fetchall()
        return [row[0] is not None for row in rows]

    def balance() -> int:
        row = conn.execute(
            "SELECT SUM(total_credits) FROM tr_credit_balance WHERE workspace_id = %s", (workspace_id,)
        ).fetchone()
        return int(row[0])

    def facts() -> list[dict[str, Any]]:
        rows = conn.execute("SELECT " + ", ".join(TRUST_EVENT_COLUMNS) + " FROM tr_trust_event").fetchall()  # noqa: S608
        return [dict(zip(TRUST_EVENT_COLUMNS, row, strict=True)) for row in rows]

    return Backend(store, workspace_id, latched, balance, facts)


def _memory(*, funded: bool) -> Backend:
    store = InMemoryStore()
    workspace_id = store.create_workspace("owner", "latch", trial_credit_microdollars=0).id
    if funded:
        _credit(store, workspace_id)
    return Backend(
        store,
        workspace_id,
        lambda: [
            row["trust_latched_at"] is not None
            for (owner, _), row in store.credit_trust_shards.items()
            if owner == workspace_id
        ],
        lambda: int(store.credit_money_snapshot(workspace_id)[0]),
        lambda: [dataclasses.asdict(row) for row in store.trust_events.values()],
    )


BACKENDS: dict[str, Callable[..., Backend]] = {
    "spanner": _spanner,
    "postgres": _postgres,
    "memory": _memory,
}


@pytest.fixture(params=sorted(BACKENDS))
def backend(request: pytest.FixtureRequest) -> Iterator[Backend]:
    yield BACKENDS[request.param](funded=True)


def _refund(
    *, status: str = "succeeded", reason: str | None = None, at: int = 1, event_type: str = "refund.updated",
    event_id: str | None = None,
) -> AdverseTrustEvent:
    refund = {
        "id": "re_latch", "object": "refund", "payment_intent": "pi_latch",
        "amount": 60, "status": status, "reason": reason,
    }
    obj: dict[str, Any] = refund
    if event_type == "charge.refunded":
        obj = {"id": "ch_latch", "object": "charge", "payment_intent": "pi_latch",
               "refunds": {"object": "list", "data": [refund]}}
    event = {
        "id": event_id or f"evt_refund_{at}", "object": "event", "type": event_type,
        "created": int(NOW.timestamp()) + at, "data": {"object": obj},
    }
    (adverse,) = _stripe_adverse_events(event, event_id=event["id"])
    return adverse


def _dispute(
    *, status: str, event_type: str, at: int, event_id: str | None = None,
    dispute_id: str = "dp_latch", payment: str = "pi_latch",
) -> AdverseTrustEvent:
    event = {
        "id": event_id or f"evt_dispute_{at}", "object": "event", "type": event_type,
        "created": int(NOW.timestamp()) + at,
        "data": {"object": {
            "id": dispute_id, "object": "dispute", "payment_intent": payment,
            "amount": 120, "status": status, "reason": "fraudulent",
        }},
    }
    (adverse,) = _stripe_adverse_events(event, event_id=event["id"])
    return adverse


def _money(backend: Backend, event: AdverseTrustEvent) -> tuple[str, int, int, int, int]:
    result = backend.store.record_adverse_trust_event(event)
    return (result.outcome, result.recovery_target, result.recovered_micro, result.unrecovered_micro, backend.balance())


@pytest.mark.parametrize("reason", [None, "requested_by_customer", "duplicate", "expired_uncaptured_charge"])
@pytest.mark.parametrize("event_type", ["refund.updated", "charge.refunded"])
def test_courtesy_refund_recovers_principal_without_latching(backend: Backend, reason: str | None, event_type: str) -> None:
    assert _money(backend, _refund(reason=reason, event_type=event_type)) == (
        "applied", REFUND_TARGET, REFUND_TARGET, 0, CREDITED - REFUND_TARGET,
    )
    latched = backend.latched()
    assert latched and not any(latched)


@pytest.mark.parametrize("event_type", ["refund.updated", "charge.refunded"])
def test_fraudulent_refund_recovers_principal_and_latches(backend: Backend, event_type: str) -> None:
    assert _money(backend, _refund(reason="fraudulent", event_type=event_type)) == (
        "applied", REFUND_TARGET, REFUND_TARGET, 0, CREDITED - REFUND_TARGET,
    )
    latched = backend.latched()
    assert latched and all(latched)


@pytest.mark.parametrize("status", ["pending", "failed", "canceled", "reversed"])
def test_fraudulent_refund_that_moves_no_money_still_latches(backend: Backend, status: str) -> None:
    # A refund to a stolen card often fails: the fraud call is the evidence,
    # whether or not the money moved. Nothing is recovered either way.
    assert _money(backend, _refund(status=status, reason="fraudulent")) == ("applied", 0, 0, 0, CREDITED)
    latched = backend.latched()
    assert latched and all(latched)


@pytest.mark.parametrize("status", ["pending", "failed", "canceled", "reversed"])
@pytest.mark.parametrize("reason", [None, "requested_by_customer"])
def test_courtesy_refund_that_moves_no_money_does_not_latch(backend: Backend, status: str, reason: str | None) -> None:
    assert _money(backend, _refund(status=status, reason=reason)) == ("applied", 0, 0, 0, CREDITED)
    latched = backend.latched()
    assert latched and not any(latched)


def test_pending_fraudulent_refund_latches_at_once_and_recovers_when_it_succeeds(backend: Backend) -> None:
    assert _money(backend, _refund(status="pending", reason="fraudulent", at=1)) == ("applied", 0, 0, 0, CREDITED)
    assert all(backend.latched())

    assert _money(backend, _refund(status="succeeded", reason="fraudulent", at=2)) == (
        "applied", REFUND_TARGET, REFUND_TARGET, 0, CREDITED - REFUND_TARGET,
    )
    latched = backend.latched()
    assert latched and all(latched)


def test_pending_fraudulent_refund_that_then_fails_stays_latched(backend: Backend) -> None:
    assert _money(backend, _refund(status="pending", reason="fraudulent", at=1)) == ("applied", 0, 0, 0, CREDITED)
    assert all(backend.latched())

    assert _money(backend, _refund(status="failed", reason="fraudulent", at=2)) == ("applied", 0, 0, 0, CREDITED)
    latched = backend.latched()
    assert latched and all(latched)


@pytest.mark.parametrize("status", ["warning_needs_response", "warning_under_review"])
def test_dispute_inquiry_claims_nothing_and_does_not_latch(backend: Backend, status: str) -> None:
    assert _money(backend, _dispute(status=status, event_type="charge.dispute.created", at=1)) == (
        "applied", 0, 0, 0, CREDITED,
    )
    latched = backend.latched()
    assert latched and not any(latched)


def test_inquiry_that_becomes_a_chargeback_latches_at_the_chargeback(backend: Backend) -> None:
    inquiry = _dispute(status="warning_needs_response", event_type="charge.dispute.created", at=1)
    assert _money(backend, inquiry) == ("applied", 0, 0, 0, CREDITED)
    assert not any(backend.latched())

    review = _dispute(status="warning_under_review", event_type="charge.dispute.updated", at=2)
    assert _money(backend, review) == ("replay", 0, 0, 0, CREDITED)
    assert not any(backend.latched())

    chargeback = _dispute(status="needs_response", event_type="charge.dispute.funds_withdrawn", at=3)
    assert _money(backend, chargeback) == ("applied", CREDITED, CREDITED, 0, 0)
    latched = backend.latched()
    assert latched and all(latched)


def test_chargeback_won_after_latching_stays_latched(backend: Backend) -> None:
    chargeback = _dispute(status="needs_response", event_type="charge.dispute.created", at=1)
    assert _money(backend, chargeback) == ("applied", CREDITED, CREDITED, 0, 0)
    assert all(backend.latched())

    won = _dispute(status="won", event_type="charge.dispute.closed", at=2)
    assert _money(backend, won) == ("applied", 0, 0, 0, CREDITED)
    latched = backend.latched()
    assert latched and all(latched)


def test_non_latching_event_after_a_fraud_latch_keeps_the_latch(backend: Backend) -> None:
    fraud = _refund(reason="fraudulent", at=1)
    assert _money(backend, fraud)[0] == "applied"
    assert all(backend.latched())

    # A later inquiry on the same payment does not latch, and nothing clears
    # the write-once latch already set.
    inquiry = _dispute(status="warning_needs_response", event_type="charge.dispute.created", at=2)
    assert _money(backend, inquiry) == (
        "applied", REFUND_TARGET, REFUND_TARGET, 0, CREDITED - REFUND_TARGET,
    )
    latched = backend.latched()
    assert latched and all(latched)


# ------------------------------------------------------------------ inbox
# Spanner and memory replay a Stripe payment's waiting row when it arrives.
# PostgreSQL replays only PayPal and Adyen rows, before this rule and after it.


def _strip_reason(payload: str) -> str:
    """The inbox payload as written before observations carried a reason or a mark."""

    body = json.loads(payload)
    del body["refund_reason"], body["fraud_evidence"]
    return json.dumps(body, separators=(",", ":"), sort_keys=True)


def _rewrite_inbox_as_legacy(backend: Backend) -> None:
    if isinstance(backend.store, InMemoryStore):
        ((key, row),) = backend.store.trust_inbox.items()
        backend.store.trust_inbox[key] = type(row)(row.provider, row.adverse_ref, _strip_reason(row.payload), row.received_at)
        return
    ((_key, row),) = backend.database.typed["tr_trust_inbox"].items()
    row["payload"] = _strip_reason(row["payload"])


@pytest.mark.parametrize("name", ["spanner", "memory"])
@pytest.mark.parametrize("reason,latches", [("fraudulent", True), ("requested_by_customer", False), (None, False)])
@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
def test_inbox_refund_drained_by_the_payment_latches_only_when_fraudulent(
    name: str, reason: str | None, latches: bool, legacy: bool,
) -> None:
    backend = BACKENDS[name](funded=False)
    assert backend.store.record_adverse_trust_event(_refund(reason=reason)).outcome == "inbox"
    if legacy:
        _rewrite_inbox_as_legacy(backend)

    _credit(backend.store, backend.workspace_id)

    assert backend.balance() == CREDITED - REFUND_TARGET
    latched = backend.latched()
    assert latched and all(value is latches for value in latched)


def test_a_reason_seen_after_the_inbox_lost_it_still_latches() -> None:
    """A row queued by an old history scan has no raw Event and no reason, so
    it drains as a courtesy refund. The next observation of the same refund, at
    the same status, brings the reason: it moves no money, and latches."""

    backend = _spanner(funded=False)
    assert backend.store.record_adverse_trust_event(_refund(reason="requested_by_customer")).outcome == "inbox"
    ((_key, row),) = backend.database.typed["tr_trust_inbox"].items()
    row["payload"] = json.dumps({**json.loads(_strip_reason(row["payload"])), "payload": ""})
    _credit(backend.store, backend.workspace_id)
    assert backend.balance() == CREDITED - REFUND_TARGET
    assert not any(backend.latched())

    assert _money(backend, _refund(reason="fraudulent", at=2)) == (
        "replay", REFUND_TARGET, REFUND_TARGET, 0, CREDITED - REFUND_TARGET,
    )
    latched = backend.latched()
    assert latched and all(latched)


# ------------------------------------------------------------ delivery order

#: Whether a payment's workspace ends latched, whatever the order.
STORIES = {
    "inquiry, chargeback": True,
    "inquiry, chargeback, won": True,
    "inquiry, chargeback, lost": True,
    "refund, same refund as fraud": True,
    "refund pending, refund succeeded": False,
    "inquiry, closed": False,
    "courtesy refund, inquiry": False,
}


def _story(name: str, *, apart: int) -> tuple[AdverseTrustEvent, ...]:
    """Observations of one refund or dispute, ``apart`` seconds after each other.

    The ids sort against the lifecycle, so for events of one second the
    ordering watermark, whose tie break is the Event id, puts the evidence
    before what led to it.
    """

    def dispute(step: int, status: str, event_type: str) -> AdverseTrustEvent:
        return _dispute(status=status, event_type=event_type, at=1 + step * apart, event_id=f"evt_{9 - step}")

    def refund(step: int, **fields: Any) -> AdverseTrustEvent:
        return _refund(at=1 + step * apart, event_id=f"evt_{9 - step}", **fields)

    steps: dict[str, Callable[[int], AdverseTrustEvent]] = {
        "inquiry": lambda step: dispute(step, "warning_needs_response", "charge.dispute.created"),
        "chargeback": lambda step: dispute(step, "needs_response", "charge.dispute.funds_withdrawn"),
        "won": lambda step: dispute(step, "won", "charge.dispute.closed"),
        "lost": lambda step: dispute(step, "lost", "charge.dispute.closed"),
        "closed": lambda step: dispute(step, "warning_closed", "charge.dispute.closed"),
        "refund pending": lambda step: refund(step, status="pending"),
        "refund succeeded": refund,
        "refund": lambda step: refund(step, event_type="charge.refunded"),
        "courtesy refund": lambda step: refund(step, reason="requested_by_customer"),
        "same refund as fraud": lambda step: refund(step, reason="fraudulent"),
    }
    return tuple(steps[part](index) for index, part in enumerate(name.split(", ")))


def _histories(name: str, story: str, apart: int) -> Iterator[tuple[tuple[AdverseTrustEvent, ...], int]]:
    """Every order of the events, with the payment arriving at every point."""

    for order in itertools.permutations(_story(story, apart=apart)):
        for before in range(1 if name == "postgres" else len(order) + 1):
            yield order, before


#: What a fact says of the money, its own state and its canonical stamp.
FACTS = (
    "kind", "event_id", "provider", "original_payment_ref", "adverse_ref", "provider_subtype", "lifecycle_status",
    "occurred_at", "amount_micro", "credited_micro", "recovered_micro", "recovery_target", "unrecovered_micro",
    "cumulative_refunded", "debit_status", "provider_ordering_watermark",
)


class _Arrival(datetime):
    """The clock of the stores: what waits for its payment is applied in the
    order it came in, by the second, and what came in one second by its id."""

    moment = NOW

    @classmethod
    def now(cls, tz: dt.tzinfo | None = None) -> datetime:  # type: ignore[override]
        return cls.moment.astimezone(tz)


def _live(name: str, order: tuple[AdverseTrustEvent, ...], before: int, apart: int) -> tuple[Backend, list[Any]]:
    """Deliver the events ``apart`` seconds after each other, with the payment
    after the first ``before``, noting the money at each step."""

    with pytest.MonkeyPatch.context() as patch:
        for module in (memory_storage, storage_gcp):
            patch.setattr(module, "dt", SimpleNamespace(**{**vars(dt), "datetime": _Arrival}))
        return _delivered(name, order, before, apart, patch)


def _delivered(
    name: str, order: tuple[AdverseTrustEvent, ...], before: int, apart: int, patch: pytest.MonkeyPatch,
) -> tuple[Backend, list[Any]]:
    backend = BACKENDS[name](funded=False)
    money: list[Any] = []
    for index in range(len(order) + 1):
        patch.setattr(_Arrival, "moment", NOW + timedelta(hours=1, seconds=index * apart))
        if index == before:
            _credit(backend.store, backend.workspace_id)
        paused = backend.store.get_workspace(backend.workspace_id).billing_paused
        money.append((backend.balance(), paused, sorted(
            tuple(str(row[column]) for column in FACTS) for row in backend.facts()
        )))
        if index < len(order):
            money.append(dataclasses.replace(backend.store.record_adverse_trust_event(order[index])))
    return backend, money


CASES = pytest.mark.parametrize("name", sorted(BACKENDS))
#: How far apart the events happened, and came in.
SPACING = pytest.mark.parametrize("apart", [0, 1], ids=["same second", "a second apart"])


@CASES
@SPACING
@pytest.mark.parametrize("story", sorted(STORIES))
def test_the_latch_does_not_depend_on_the_order_events_arrive_in(name: str, apart: int, story: str) -> None:
    wrong: list[str] = []
    for order, before in _histories(name, story, apart):
        backend, _money_seen = _live(name, order, before, apart)
        latched = backend.latched()
        assert latched
        if any(value is not STORIES[story] for value in latched):
            wrong.append(f"{[e.lifecycle_status for e in order]}, payment after {before}: {latched}")
    assert not wrong


@CASES
@SPACING
@pytest.mark.parametrize("story", sorted(STORIES))
def test_evidence_of_fraud_never_changes_the_money(
    name: str, apart: int, story: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outcome, claim, balance, pause and stored facts at every step are those of
    a router that never sees evidence: the mark and the latch only latch."""

    histories = list(_histories(name, story, apart))
    seeing = [_live(name, *history, apart) for history in histories]
    for module in (memory_storage, storage_gcp_trust, storage_postgres, trust_tiers):
        monkeypatch.setattr(module, "adverse_event_latches", lambda _event: False)
    blind = [_live(name, *history, apart) for history in histories]

    def comparable(runs: list[tuple[Backend, list[Any]]]) -> list[Any]:
        return [
            [dataclasses.replace(step, workspace_id="ws") if dataclasses.is_dataclass(step) else step for step in money]
            for _backend, money in runs
        ]

    assert comparable(seeing) == comparable(blind)
    assert not any(any(backend.latched()) for backend, _money_seen in blind)


@pytest.mark.parametrize("name", ["spanner", "memory"])
def test_an_early_refund_or_dispute_waits_in_one_row_that_keeps_the_first_observation(name: str) -> None:
    """A stale inbox row pages, so an adverse object must not have one per Event."""

    store = BACKENDS[name](funded=False).store
    events = _story("inquiry, chargeback, won", apart=1)
    payloads = []
    for event in (*events, *events):
        assert store.record_adverse_trust_event(event).outcome == "inbox"
        (row,) = store.list_stale_trust_inbox(older_than=datetime.now(UTC) + timedelta(days=1))
        assert (row.provider, row.adverse_ref) == ("stripe", "dp_latch")
        payloads.append(row.payload)

    first = json.loads(adverse_event_payload(events[0]))
    assert json.loads(payloads[0]) == first and first["fraud_evidence"] is False
    assert [json.loads(payload) for payload in payloads[1:]] == [first | {"fraud_evidence": True}] * 5


def test_postgres_refuses_to_latch_part_of_a_workspace() -> None:
    """With a balance row missing, a later settlement would recreate it unlatched."""

    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = store.create_workspace("owner", "latch", trial_credit_microdollars=0).id
    _credit(store, workspace_id)
    conn.execute("DELETE FROM tr_credit_balance WHERE workspace_id = %s", (workspace_id,))

    with pytest.raises(RuntimeError, match="shard set is incomplete"):
        store.record_adverse_trust_event(_refund(reason="fraudulent"))
    count = conn.execute("SELECT COUNT(*) FROM tr_trust_event WHERE kind = 'refund'").fetchone()
    assert int(count[0]) == 0


# ------------------------------------------------------- pause, reconciliation


def test_one_payments_closed_inquiry_does_not_lift_the_pause_another_payment_holds(backend: Backend) -> None:
    store, workspace_id = backend.store, backend.workspace_id

    def paused() -> bool:
        workspace = store.get_workspace(workspace_id)
        on_document = "principal_recovery" in workspace.billing_pause_causes
        assert workspace.billing_paused is on_document
        assert (workspace.billing_pause_reason == "principal_recovery") is on_document
        return on_document

    _credit(store, workspace_id, "pi_other")
    assert store.debit_workspace_guarded(workspace_id, 1_500_000, "spend:most", kind="transfer_out")
    owed = _dispute(status="needs_response", event_type="charge.dispute.created", at=1)
    result = store.record_adverse_trust_event(owed)
    assert (result.recovered_micro, result.unrecovered_micro) == (500_000, 500_000)
    assert paused()

    other = {"dispute_id": "dp_other", "payment": "pi_other"}
    for at, status in ((2, "warning_needs_response"), (3, "warning_closed")):
        result = store.record_adverse_trust_event(
            _dispute(status=status, event_type="charge.dispute.updated", at=at, **other)
        )
        assert (result.outcome, result.unrecovered_micro) == ("applied", 0)
        assert paused()

    # The claim itself ending does lift it.
    won = _dispute(status="won", event_type="charge.dispute.closed", at=4)
    assert store.record_adverse_trust_event(won).unrecovered_micro == 0
    assert not paused()


SOURCE = ("stripe", "acct_1", "production", "stripe-created-lists", "stripe-trust-v1")


def _beyond_the_horizon(repository: Any, now_reported: AdverseTrustEvent) -> tuple[list[str], tuple[int, int]]:
    """One recurring pass in which the provider reports ``now_reported``."""

    retired: list[str] = []

    def refetch(row: OutstandingAdverse, _now: datetime) -> tuple[AdverseTrustEvent, OutstandingAdverse]:
        seen = OutstandingAdverse(
            row.provider, row.kind, row.adverse_ref, row.original_payment_ref,
            now_reported.lifecycle_status, row.occurred_at, evidence_deadline=NOW,
        )
        return now_reported, seen

    marker = run_recurring_reconciliation(
        repository, lambda _start, _end: StripeTrustScan((), (), (), (), ()), refetch,
        provider=SOURCE[0], account_id=SOURCE[1], environment=SOURCE[2], source=SOURCE[3],
        source_version=SOURCE[4], cadence_seconds=900, now=NOW + timedelta(days=400),
        alert_horizon=lambda row: retired.append(row.adverse_ref),
    ).marker
    return retired, (marker.unmatched_count, marker.semantic_mismatch_count)


def _inquiry_waiting_past_its_horizon() -> tuple[Backend, SpannerTrustReconciliationRepository]:
    backend = _spanner(funded=True)
    inquiry = _dispute(status="warning_needs_response", event_type="charge.dispute.created", at=5)
    assert _money(backend, inquiry) == ("applied", 0, 0, 0, CREDITED)
    repository = SpannerTrustReconciliationRepository(backend.store)
    repository.save_marker(
        # Closed through a time after the payment, so the empty scan of the tail
        # has nothing of ours to miss.
        BackfillMarker(*SOURCE, NOW - timedelta(days=30), NOW + timedelta(days=399), 900, 0, 0, NOW)
    )
    return backend, repository


@pytest.mark.parametrize(("status", "latches"), [("needs_response", True), ("warning_needs_response", False)])
@pytest.mark.parametrize(
    ("at", "event_id", "counts", "outstanding"),
    [
        (6, None, (0, 0), []),
        # Stripe keeps Events for 30 days. After that the refetched dispute is
        # stamped with its own creation, before the Event the fact came from:
        # the row cannot be retired and stays, but the evidence counts.
        (1, "dp_latch", (0, 1), ["dp_latch"]),
    ],
    ids=["from its Event", "from the dispute itself"],
)
def test_a_chargeback_first_seen_beyond_the_horizon_leaves_its_evidence(
    status: str, latches: bool, at: int, event_id: str | None, counts: tuple[int, int], outstanding: list[str],
) -> None:
    """The row is retired under a status of our own, which says nothing of the dispute."""

    backend, repository = _inquiry_waiting_past_its_horizon()
    seen = _dispute(status=status, event_type="charge.dispute.updated", at=at, event_id=event_id)

    assert _beyond_the_horizon(repository, seen) == (["dp_latch"], counts)

    assert [row.adverse_ref for row in repository.list_outstanding("stripe")] == outstanding
    assert backend.balance() == CREDITED
    latched = backend.latched()
    assert latched and all(value is latches for value in latched)


def test_the_backfill_plan_counts_a_latch_that_a_replay_would_set() -> None:
    """The latch cannot be undone, so the preview must not leave one out."""

    backend = _spanner(funded=True)
    assert _money(backend, _refund(at=1))[0] == "applied"
    repository = SpannerTrustReconciliationRepository(backend.store)
    seen_as_fraud = _refund(reason="fraudulent", at=2)
    unknown_payment = dataclasses.replace(seen_as_fraud, adverse_ref="re_other", original_payment_ref="pi_other")
    refused_payment = dataclasses.replace(seen_as_fraud, adverse_ref="re_refused", original_payment_ref="pi_refused")
    (paid,) = (row for row in repository.list_provider_events("stripe") if row.kind == "payment")
    never_credited = dataclasses.replace(paid, event_id="evt_never", original_payment_ref="pi_refused")
    scan = StripeTrustScan((never_credited,), (seen_as_fraud, unknown_payment, refused_payment), (), (), ())

    plan = plan_historical_backfill(repository, scan, provider="stripe")

    assert [row.action for row in plan.payments] == ["refuse_uncredited"]
    assert {row.adverse_ref: (row.action, row.latch_implied) for row in plan.adverse} == {
        "re_latch": ("replay", True), "re_other": ("inbox", False), "re_refused": ("apply", False),
    }
    assert backend.store.record_adverse_trust_event(seen_as_fraud).outcome == "replay"
    assert all(backend.latched())


def test_a_funded_federated_shadow_in_memory_recovers_and_latches() -> None:
    store = InMemoryStore()
    store.upsert_federated_api_key({**HOME_RECORD, "lookup_hash": "lh-latch", "key_hash": "kh-latch"})
    workspace_id = HOME_RECORD["workspace_id"]
    _credit(store, workspace_id)

    result = store.record_adverse_trust_event(_refund(reason="fraudulent"))

    assert (result.outcome, result.recovered_micro) == ("applied", REFUND_TARGET)
    assert store.credit_money_snapshot(workspace_id)[0] == CREDITED - REFUND_TARGET
    assert store.credit_trust_shards[(workspace_id, 0)]["trust_latched_at"] is not None
