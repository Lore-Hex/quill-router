"""Each backend latches on fraud evidence only and recovers principal as before.

Events are built by the live Stripe webhook builder from Stripe-shaped
payloads, so the refund reason and dispute stage travel the production path.
Every test checks the money (recovery target, recovered amount, balance)
before the latch, so a latch failure also shows the money was unchanged.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.fakes.postgres import postgres_store_on, sqlite_postgres_conn
from tests.fakes.spanner import make_fake_store
from tests.test_federated_workspace import HOME_RECORD
from trusted_router.routes.internal.webhook import _stripe_adverse_events
from trusted_router.storage import InMemoryStore
from trusted_router.storage_models import AdverseTrustEvent, CreditProvenance
from trusted_router.storage_trust_reconciliation import SpannerTrustReconciliationRepository
from trusted_router.stripe_trust_history import StripeTrustScan
from trusted_router.trust_reconcile_job import run_recurring_reconciliation
from trusted_router.trust_reconciliation import BackfillMarker, OutstandingAdverse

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

    return Backend(store, workspace_id, latched, balance)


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
# Spanner and the in-memory store drain Stripe inbox rows when the payment
# arrives; the Postgres credit path drains only PayPal/Adyen rows.


def _strip_reason(payload: str) -> str:
    """The inbox payload as written before observations carried a reason."""

    body = json.loads(payload)
    body.pop("refund_reason", None)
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


def _story(name: str) -> tuple[AdverseTrustEvent, ...]:
    """Observations of one refund or dispute, all stamped in the same second.

    The ids sort against the lifecycle, so the ordering watermark, whose tie
    break is the Event id, puts the evidence before what led to it.
    """

    inquiry = _dispute(status="warning_needs_response", event_type="charge.dispute.created", at=1, event_id="evt_z")
    chargeback = _dispute(
        status="needs_response", event_type="charge.dispute.funds_withdrawn", at=1, event_id="evt_m",
    )
    won = _dispute(status="won", event_type="charge.dispute.closed", at=1, event_id="evt_a")
    closed = _dispute(status="warning_closed", event_type="charge.dispute.closed", at=1, event_id="evt_a")
    plain = _refund(at=1, event_id="evt_z", event_type="charge.refunded")
    fraud = _refund(reason="fraudulent", at=1, event_id="evt_a")
    return {
        "inquiry, chargeback": (inquiry, chargeback),
        "inquiry, chargeback, won": (inquiry, chargeback, won),
        "refund, same refund as fraud": (plain, fraud),
        "inquiry, closed": (inquiry, closed),
        "courtesy refund, inquiry": (plain, inquiry),
    }[name]


@pytest.mark.parametrize("name", sorted(BACKENDS))
@pytest.mark.parametrize(
    ("story", "latches"),
    [
        ("inquiry, chargeback", True),
        ("inquiry, chargeback, won", True),
        ("refund, same refund as fraud", True),
        ("inquiry, closed", False),
        ("courtesy refund, inquiry", False),
    ],
)
def test_the_latch_does_not_depend_on_the_order_events_arrive_in(name: str, story: str, latches: bool) -> None:
    """Every order of the events, with the payment arriving at every point.

    The Postgres credit path drains no Stripe inbox rows (its payments are
    read back by the reconciler), so there the payment comes first.
    """

    events = _story(story)
    wrong: list[str] = []
    for order in itertools.permutations(events):
        for before in range(1 if name == "postgres" else len(order) + 1):
            backend = BACKENDS[name](funded=False)
            for index, event in enumerate(order):
                if index == before:
                    _credit(backend.store, backend.workspace_id)
                backend.store.record_adverse_trust_event(event)
            if before == len(order):
                _credit(backend.store, backend.workspace_id)
            latched = backend.latched()
            assert latched
            if any(value is not latches for value in latched):
                wrong.append(f"{[e.event_id for e in order]}, payment after {before}")
    assert not wrong


def test_early_stripe_events_wait_in_two_rows_at_most() -> None:
    """A stale inbox row pages; an adverse object must not page once per Event."""

    store = InMemoryStore()
    for at in range(1, 5):
        store.record_adverse_trust_event(_refund(status="pending", at=at))
        store.record_adverse_trust_event(_refund(status="succeeded", reason="fraudulent", at=at + 10))
    assert sorted(row.adverse_ref for row in store.trust_inbox.values()) == ["re_latch", "re_latch:fraud"]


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


def test_a_chargeback_first_seen_beyond_the_horizon_is_recorded_before_it_is_retired() -> None:
    backend = _spanner(funded=True)
    inquiry = _dispute(status="warning_needs_response", event_type="charge.dispute.created", at=1)
    assert _money(backend, inquiry) == ("applied", 0, 0, 0, CREDITED)
    repository = SpannerTrustReconciliationRepository(backend.store)
    source = ("stripe", "acct_1", "production", "stripe-created-lists", "stripe-trust-v1")
    repository.save_marker(
        # Closed through a time after the payment, so the empty scan of the tail
        # has nothing of ours to miss.
        BackfillMarker(*source, NOW - timedelta(days=30), NOW + timedelta(days=399), 900, 0, 0, NOW)
    )
    chargeback = _dispute(status="needs_response", event_type="charge.dispute.updated", at=2)
    retired: list[str] = []

    def refetch(row: OutstandingAdverse, _now: datetime) -> tuple[AdverseTrustEvent, OutstandingAdverse]:
        seen = OutstandingAdverse(
            row.provider, row.kind, row.adverse_ref, row.original_payment_ref,
            chargeback.lifecycle_status, row.occurred_at, evidence_deadline=NOW,
        )
        return chargeback, seen

    result = run_recurring_reconciliation(
        repository, lambda _start, _end: StripeTrustScan((), (), (), (), ()), refetch,
        provider=source[0], account_id=source[1], environment=source[2], source=source[3],
        source_version=source[4], cadence_seconds=900, now=NOW + timedelta(days=400),
        alert_horizon=lambda row: retired.append(row.adverse_ref),
    )

    assert retired == ["dp_latch"]
    assert (result.marker.unmatched_count, result.marker.semantic_mismatch_count) == (0, 0)
    assert repository.list_outstanding("stripe") == ()
    # The claim stands after the row is retired, and so does the evidence.
    assert backend.balance() == 0
    latched = backend.latched()
    assert latched and all(latched)


def test_a_funded_federated_shadow_in_memory_recovers_and_latches() -> None:
    store = InMemoryStore()
    store.upsert_federated_api_key({**HOME_RECORD, "lookup_hash": "lh-latch", "key_hash": "kh-latch"})
    workspace_id = HOME_RECORD["workspace_id"]
    _credit(store, workspace_id)

    result = store.record_adverse_trust_event(_refund(reason="fraudulent"))

    assert (result.outcome, result.recovered_micro) == ("applied", REFUND_TARGET)
    assert store.credit_money_snapshot(workspace_id)[0] == CREDITED - REFUND_TARGET
    assert store.credit_trust_shards[(workspace_id, 0)]["trust_latched_at"] is not None
