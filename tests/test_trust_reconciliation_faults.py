"""Tests for trust reconciliation faults A through G, and the horizon, over the in-memory store."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.fakes.spanner import make_fake_store
from trusted_router import trust_reconcile_cli
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_trust_reconciliation import trust_reconciliation_repository
from trusted_router.stripe_trust_history import scan_stripe_responses
from trusted_router.trust_reconcile_job import (
    plan_historical_backfill,
    run_historical_backfill,
    run_recurring_reconciliation,
)
from trusted_router.trust_reconciliation import (
    STRIPE_TRUST_SOURCE,
    STRIPE_TRUST_SOURCE_VERSION,
    BackfillMarker,
    OutstandingAdverse,
    outstanding_is_beyond_horizon,
)

NOW = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
HISTORY_START = NOW - timedelta(days=90)
CLOSED_THROUGH = NOW - timedelta(minutes=30)
WEBHOOK = "/v1/internal/stripe/webhook"
MARKER_KWARGS: dict[str, Any] = {
    "account_id": "acct_test",
    "environment": "production",
    "source": STRIPE_TRUST_SOURCE,
    "source_version": STRIPE_TRUST_SOURCE_VERSION,
}


class _StripeClient:
    """Offline Stripe client answering list and retrieve calls with created filters."""

    def __init__(
        self,
        *,
        payment_intents: list[dict[str, Any]] = (),  # type: ignore[assignment]
        sessions: list[dict[str, Any]] = (),  # type: ignore[assignment]
        refunds: list[dict[str, Any]] = (),  # type: ignore[assignment]
        disputes: list[dict[str, Any]] = (),  # type: ignore[assignment]
        events: list[dict[str, Any]] = (),  # type: ignore[assignment]
    ) -> None:
        self.payment_intents = [dict(row) for row in payment_intents]
        self.sessions = [dict(row) for row in sessions]
        self.refunds = [dict(row) for row in refunds]
        self.disputes = [dict(row) for row in disputes]
        self.events = [dict(row) for row in events]
        client = self

        def _in_range(created_value: int, window: dict[str, int] | None) -> bool:
            if window is None:
                return True
            if "gte" in window and created_value < window["gte"]:
                return False
            if "lt" in window and created_value >= window["lt"]:
                return False
            return True

        class PaymentIntent:
            @staticmethod
            def list(**kwargs: Any) -> list[dict[str, Any]]:
                created = kwargs.get("created")
                return [
                    dict(row)
                    for row in client.payment_intents
                    if _in_range(int(row["created"]), created)
                ]

            @staticmethod
            def retrieve(payment_intent_id: str) -> dict[str, Any]:
                return dict(
                    next(row for row in client.payment_intents if row["id"] == payment_intent_id)
                )

        class Refund:
            @staticmethod
            def list(**kwargs: Any) -> list[dict[str, Any]]:
                created = kwargs.get("created")
                return [
                    dict(row)
                    for row in client.refunds
                    if _in_range(int(row["created"]), created)
                ]

            @staticmethod
            def retrieve(refund_id: str) -> dict[str, Any]:
                return dict(next(row for row in client.refunds if row["id"] == refund_id))

        class Dispute:
            @staticmethod
            def list(**kwargs: Any) -> list[dict[str, Any]]:
                created = kwargs.get("created")
                return [
                    dict(row)
                    for row in client.disputes
                    if _in_range(int(row["created"]), created)
                ]

            @staticmethod
            def retrieve(dispute_id: str) -> dict[str, Any]:
                return dict(next(row for row in client.disputes if row["id"] == dispute_id))

        class Event:
            @staticmethod
            def list(**kwargs: Any) -> list[dict[str, Any]]:
                created = kwargs.get("created")
                event_type = kwargs.get("type")
                return [
                    dict(row)
                    for row in client.events
                    if row["type"] == event_type and _in_range(int(row["created"]), created)
                ]

        class Session:
            @staticmethod
            def list(**kwargs: Any) -> list[dict[str, Any]]:
                if "created" in kwargs:
                    created = kwargs["created"]
                    return [
                        dict(row)
                        for row in client.sessions
                        if _in_range(int(row["created"]), created)
                        and row["status"] == kwargs["status"]
                    ]
                return [
                    dict(row)
                    for row in client.sessions
                    if row["payment_intent"] == kwargs.get("payment_intent")
                ]

        self.PaymentIntent = PaymentIntent
        self.Refund = Refund
        self.Dispute = Dispute
        self.Event = Event
        self.checkout = SimpleNamespace(Session=Session)


def _payment_intent(
    workspace_id: str,
    *,
    payment_intent_id: str = "pi_1",
    amount: int = 500,
    created: datetime,
) -> dict[str, Any]:
    return {
        "id": payment_intent_id,
        "object": "payment_intent",
        "status": "succeeded",
        "created": int(created.timestamp()),
        "amount": amount,
        "amount_received": amount,
        "currency": "usd",
        "metadata": {"workspace_id": workspace_id, "payment_method": "card"},
    }


def _checkout_session(
    workspace_id: str,
    *,
    session_id: str = "cs_1",
    payment_intent_id: str = "pi_1",
    amount: int = 500,
    created: datetime,
) -> dict[str, Any]:
    return {
        "id": session_id,
        "object": "checkout.session",
        "mode": "payment",
        "status": "complete",
        "payment_status": "paid",
        "payment_intent": payment_intent_id,
        "amount_total": amount,
        "currency": "usd",
        "created": int(created.timestamp()),
        "metadata": {"workspace_id": workspace_id, "payment_method": "card"},
    }


def _stripe_event(
    event_type: str,
    obj: dict[str, Any],
    *,
    event_id: str,
    created: datetime,
) -> dict[str, Any]:
    return {
        "id": event_id,
        "object": "event",
        "type": event_type,
        "created": int(created.timestamp()),
        "data": {"object": dict(obj)},
    }


def _dispute_object(
    *,
    dispute_id: str = "dp_1",
    payment_intent_id: str = "pi_1",
    amount: int = 500,
    status: str = "needs_response",
    created: datetime,
    due_by: datetime | None,
) -> dict[str, Any]:
    return {
        "id": dispute_id,
        "object": "dispute",
        "payment_intent": payment_intent_id,
        "amount": amount,
        "status": status,
        "created": int(created.timestamp()),
        "evidence_details": {"due_by": None if due_by is None else int(due_by.timestamp())},
    }


def _refund_object(
    *,
    refund_id: str = "re_1",
    payment_intent_id: str = "pi_1",
    amount: int = 200,
    status: str = "succeeded",
    created: datetime,
) -> dict[str, Any]:
    return {
        "id": refund_id,
        "object": "refund",
        "payment_intent": payment_intent_id,
        "amount": amount,
        "status": status,
        "created": int(created.timestamp()),
    }


def _post_webhooks(store: Any, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    settings = Settings(
        environment="test",
        sentry_dsn=None,
        internal_gateway_token=None,
        stripe_secret_key=None,
        stripe_webhook_secret=None,
    )
    configure_store(store)
    try:
        client = TestClient(create_app(settings, configure_store_arg=False, init_observability=False))
        responses = []
        for event in events:
            response = client.post(WEBHOOK, json=event)
            assert response.status_code == 200, response.text
            responses.append(response.json()["data"])
        return responses
    finally:
        configure_store(InMemoryStore())


def _setup_workspace_with_markers(
    *,
    closed_through: datetime = CLOSED_THROUGH,
) -> tuple[Any, Any, str, Any]:
    store, database = make_fake_store()
    workspace = store.create_workspace("owner", "reconcile-faults", trial_credit_microdollars=0)
    repository = trust_reconciliation_repository(store)
    for provider in ("stripe", "x402"):
        repository.save_marker(
            BackfillMarker(
                provider=provider,
                history_start=HISTORY_START,
                closed_through=closed_through,
                consistency_delay_seconds=900,
                unmatched_count=0,
                semantic_mismatch_count=0,
                completed_at=closed_through,
                **MARKER_KWARGS,
            )
        )
    return store, database, workspace.id, repository


def _run_recurring_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    store: Any,
    stripe_client: _StripeClient,
    *,
    now: datetime,
) -> tuple[int, dict[str, Any], list[tuple[str, list[str]]]]:
    settings = SimpleNamespace(stripe_secret_key=None, trust_reconcile_interval_seconds=900)
    alerts: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(trust_reconcile_cli, "Settings", lambda: settings)
    monkeypatch.setattr(trust_reconcile_cli, "init_sentry", lambda _settings: None)
    monkeypatch.setattr(trust_reconcile_cli.logging, "basicConfig", lambda **_kwargs: None)
    monkeypatch.setattr(trust_reconcile_cli, "create_store", lambda _settings: store)
    monkeypatch.setattr(
        trust_reconcile_cli,
        "ops_alert",
        lambda message, *, fingerprint, tags=None: alerts.append((message, fingerprint)),
    )
    code = trust_reconcile_cli.main(
        ["--account-id", "acct_test", "--providers", "stripe", "--now", now.isoformat()],
        stripe_client=stripe_client,
    )
    (line,) = [json.loads(item) for item in capsys.readouterr().out.splitlines()]
    return code, line, alerts


# --------------------------------------------------------------------------- A


def test_dispute_without_evidence_deadline_is_refetched_until_provider_ends_it(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nonreservation_stripe_payment: None,
) -> None:
    store, _database, workspace_id, repository = _setup_workspace_with_markers()
    session_at = HISTORY_START + timedelta(days=20)
    pi_at = session_at + timedelta(seconds=30)
    dispute_at = HISTORY_START + timedelta(days=25)

    session = _checkout_session(workspace_id, created=session_at)
    payment_intent = _payment_intent(workspace_id, created=pi_at)
    open_dispute = _dispute_object(status="needs_response", created=dispute_at, due_by=None)
    checkout_event = _stripe_event(
        "checkout.session.completed", session, event_id="evt_pay_1", created=session_at + timedelta(seconds=5)
    )
    dispute_created = _stripe_event(
        "charge.dispute.created", open_dispute, event_id="evt_dp_open", created=dispute_at
    )
    _post_webhooks(store, [checkout_event, dispute_created])
    assert [row.adverse_ref for row in repository.list_outstanding("stripe")] == ["dp_1"]

    stripe = _StripeClient(
        payment_intents=[payment_intent],
        sessions=[session],
        disputes=[open_dispute],
        events=[checkout_event, dispute_created],
    )
    code, result, alerts = _run_recurring_cli(monkeypatch, capsys, store, stripe, now=NOW)
    assert code == 0, result
    assert alerts == []
    assert result["outstanding_count"] == 1
    assert result["marker"]["unmatched_count"] == 0
    assert result["marker"]["semantic_mismatch_count"] == 0
    assert result["watermark_advanced"] is True
    assert [row.adverse_ref for row in repository.list_outstanding("stripe")] == ["dp_1"]

    # The dispute stays open without a deadline until Stripe closes it.
    row = OutstandingAdverse(
        provider="stripe",
        kind="dispute",
        adverse_ref="dp_1",
        original_payment_ref="pi_1",
        lifecycle_status="succeeded",
        occurred_at=dispute_at,
        evidence_deadline=None,
    )
    assert row.horizon_at == datetime.max.replace(tzinfo=UTC)
    assert not outstanding_is_beyond_horizon(row, now=NOW + timedelta(days=365))

    # Once Stripe closes the dispute, the next tick records the terminal state.
    won_at = NOW + timedelta(minutes=5)
    won_dispute = _dispute_object(status="won", created=dispute_at, due_by=None)
    dispute_won = _stripe_event(
        "charge.dispute.closed", won_dispute, event_id="evt_dp_won", created=won_at
    )
    stripe.disputes = [won_dispute]
    stripe.events.append(dispute_won)
    code2, result2, alerts2 = _run_recurring_cli(
        monkeypatch, capsys, store, stripe, now=NOW + timedelta(minutes=15)
    )
    assert code2 == 0, result2
    assert alerts2 == []
    assert repository.list_outstanding("stripe") == ()


# --------------------------------------------------------------------------- B


def test_new_adverse_claim_on_payment_with_older_partial_refund_reconciles(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nonreservation_stripe_payment: None,
) -> None:
    store, database, workspace_id, _repository = _setup_workspace_with_markers()
    session_at = HISTORY_START + timedelta(days=20)
    pi_at = session_at + timedelta(seconds=20)
    old_refund_at = HISTORY_START + timedelta(days=25)
    new_dispute_at = NOW - timedelta(minutes=20)

    session = _checkout_session(workspace_id, created=session_at)
    payment_intent = _payment_intent(workspace_id, created=pi_at)
    old_refund = _refund_object(refund_id="re_old", amount=200, status="succeeded", created=old_refund_at)
    new_dispute = _dispute_object(
        dispute_id="dp_new",
        amount=500,
        status="warning_needs_response",
        created=new_dispute_at,
        due_by=new_dispute_at + timedelta(days=7),
    )
    events = [
        _stripe_event("checkout.session.completed", session, event_id="evt_pay_1", created=session_at + timedelta(seconds=5)),
        _stripe_event("refund.updated", old_refund, event_id="evt_re_old", created=old_refund_at),
        _stripe_event("charge.dispute.created", new_dispute, event_id="evt_dp_new", created=new_dispute_at),
    ]
    _post_webhooks(store, events)

    stripe = _StripeClient(
        payment_intents=[payment_intent],
        sessions=[session],
        refunds=[old_refund],
        disputes=[new_dispute],
        events=events,
    )
    code, result, alerts = _run_recurring_cli(monkeypatch, capsys, store, stripe, now=NOW)
    assert code == 0, result
    assert alerts == []
    assert result["adverse_seen"] == 1
    assert result["marker"]["semantic_mismatch_count"] == 0
    assert result["watermark_advanced"] is True

    # A second tick after the dispute leaves the created tail refetches it while
    # the older refund is still in the ledger.
    later = NOW + timedelta(hours=2)
    code2, result2, alerts2 = _run_recurring_cli(monkeypatch, capsys, store, stripe, now=later)
    assert code2 == 0, result2
    assert alerts2 == []
    assert result2["outstanding_count"] == 1
    assert result2["marker"]["semantic_mismatch_count"] == 0
    assert result2["watermark_advanced"] is True

    # A second partial refund in the next tail window also reconciles cleanly.
    second_refund_at = later + timedelta(minutes=5)
    second_refund = _refund_object(refund_id="re_new", amount=100, status="succeeded", created=second_refund_at)
    second_refund_event = _stripe_event(
        "refund.updated", second_refund, event_id="evt_re_new", created=second_refund_at
    )
    _post_webhooks(store, [second_refund_event])
    stripe.refunds.append(second_refund)
    stripe.events.append(second_refund_event)
    code3, result3, alerts3 = _run_recurring_cli(
        monkeypatch, capsys, store, stripe, now=later + timedelta(minutes=30)
    )
    assert code3 == 0, result3
    assert alerts3 == []
    assert result3["marker"]["semantic_mismatch_count"] == 0

    # A real difference on the new refund still stops the reconciler.
    database.typed["tr_trust_event"][(workspace_id, "evt_re_new:re_new")]["amount_micro"] = 1_500_000
    code4, result4, _alerts4 = _run_recurring_cli(
        monkeypatch, capsys, store, stripe, now=later + timedelta(minutes=45)
    )
    assert code4 == 1
    assert result4["marker"]["semantic_mismatch_count"] > 0
    assert result4["watermark_advanced"] is False


# --------------------------------------------------------------------------- C


def test_funds_reinstated_on_lost_dispute_matches_webhook_in_scan_and_refetch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nonreservation_stripe_payment: None,
) -> None:
    store, database, workspace_id, _repository = _setup_workspace_with_markers()
    session_at = HISTORY_START + timedelta(days=20)
    pi_at = session_at + timedelta(seconds=20)
    dispute_at = NOW - timedelta(minutes=25)
    reinstated_at = NOW - timedelta(minutes=20)

    session = _checkout_session(workspace_id, created=session_at)
    payment_intent = _payment_intent(workspace_id, created=pi_at)
    opened = _dispute_object(
        dispute_id="dp_reinstated",
        amount=500,
        status="needs_response",
        created=dispute_at,
        due_by=dispute_at + timedelta(days=7),
    )
    lost_object = _dispute_object(
        dispute_id="dp_reinstated",
        amount=500,
        status="lost",
        created=dispute_at,
        due_by=dispute_at + timedelta(days=7),
    )
    checkout_event = _stripe_event(
        "checkout.session.completed", session, event_id="evt_pay_1", created=session_at + timedelta(seconds=5)
    )
    opened_event = _stripe_event(
        "charge.dispute.created", opened, event_id="evt_dp_open", created=dispute_at
    )
    reinstated_event = _stripe_event(
        "charge.dispute.funds_reinstated",
        lost_object,
        event_id="evt_dp_reinstated",
        created=reinstated_at,
    )
    _post_webhooks(store, [checkout_event, opened_event, reinstated_event])

    stored = database.typed["tr_trust_event"][(workspace_id, "evt_dp_open:dp_reinstated")]
    assert stored["lifecycle_status"] == "won"
    assert stored["provider_subtype"] == "charge.dispute.funds_reinstated"

    stripe = _StripeClient(
        payment_intents=[payment_intent],
        sessions=[session],
        disputes=[lost_object],
        events=[checkout_event, opened_event, reinstated_event],
    )
    code, result, alerts = _run_recurring_cli(monkeypatch, capsys, store, stripe, now=NOW)
    assert code == 0, result
    assert alerts == []
    assert result["marker"]["semantic_mismatch_count"] == 0
    assert result["watermark_advanced"] is True

    # If the webhook missed funds_reinstated, refetching the outstanding
    # dispute still reads the event as won and closes the outstanding work.
    store2, database2, workspace_id2, repository2 = _setup_workspace_with_markers()
    old_dispute_at = HISTORY_START + timedelta(days=30)
    session2 = _checkout_session(workspace_id2, created=session_at)
    payment_intent2 = _payment_intent(workspace_id2, created=pi_at)
    opened2 = _dispute_object(
        dispute_id="dp_refetch",
        amount=500,
        status="needs_response",
        created=old_dispute_at,
        due_by=old_dispute_at + timedelta(days=7),
    )
    lost2 = _dispute_object(
        dispute_id="dp_refetch",
        amount=500,
        status="lost",
        created=old_dispute_at,
        due_by=old_dispute_at + timedelta(days=7),
    )
    checkout_event2 = _stripe_event(
        "checkout.session.completed", session2, event_id="evt_pay_2", created=session_at + timedelta(seconds=5)
    )
    opened_event2 = _stripe_event(
        "charge.dispute.created", opened2, event_id="evt_dp_open_2", created=old_dispute_at
    )
    reinstated_event2 = _stripe_event(
        "charge.dispute.funds_reinstated",
        lost2,
        event_id="evt_dp_reinstated_2",
        created=NOW - timedelta(minutes=20),
    )
    _post_webhooks(store2, [checkout_event2, opened_event2])
    assert [row.adverse_ref for row in repository2.list_outstanding("stripe")] == ["dp_refetch"]

    stripe2 = _StripeClient(
        payment_intents=[payment_intent2],
        sessions=[session2],
        disputes=[lost2],
        events=[checkout_event2, opened_event2, reinstated_event2],
    )
    code2, result2, alerts2 = _run_recurring_cli(monkeypatch, capsys, store2, stripe2, now=NOW)
    assert code2 == 0, result2
    assert alerts2 == []
    assert repository2.list_outstanding("stripe") == ()
    stored2 = database2.typed["tr_trust_event"][(workspace_id2, "evt_dp_open_2:dp_refetch")]
    assert stored2["lifecycle_status"] == "won"
    assert stored2["provider_subtype"] == "charge.dispute.funds_reinstated"

    # Control: a lost dispute closed by charge.dispute.closed without
    # funds_reinstated is still recorded and reconciled as lost.
    store3, database3, workspace_id3, _repository3 = _setup_workspace_with_markers()
    session3 = _checkout_session(workspace_id3, created=session_at)
    payment_intent3 = _payment_intent(workspace_id3, created=pi_at)
    lost3 = _dispute_object(
        dispute_id="dp_plain_lost",
        amount=500,
        status="lost",
        created=dispute_at,
        due_by=dispute_at + timedelta(days=7),
    )
    checkout_event3 = _stripe_event(
        "checkout.session.completed", session3, event_id="evt_pay_3", created=session_at + timedelta(seconds=5)
    )
    closed_event3 = _stripe_event(
        "charge.dispute.closed", lost3, event_id="evt_dp_lost", created=reinstated_at
    )
    _post_webhooks(store3, [checkout_event3, closed_event3])
    stripe3 = _StripeClient(
        payment_intents=[payment_intent3],
        sessions=[session3],
        disputes=[lost3],
        events=[checkout_event3, closed_event3],
    )
    code3, result3, alerts3 = _run_recurring_cli(monkeypatch, capsys, store3, stripe3, now=NOW)
    assert code3 == 0, result3
    assert alerts3 == []
    assert database3.typed["tr_trust_event"][(workspace_id3, "evt_dp_lost:dp_plain_lost")]["lifecycle_status"] == "lost"


# --------------------------------------------------------------------------- D


def test_expired_event_fallback_never_overwrites_ledger_and_ignores_unknown_stamps(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nonreservation_stripe_payment: None,
) -> None:
    # A refund whose Event.created equals Refund.created used to sort above the
    # ledger's event watermark ("re_" > "evt_") and overwrite the ledger row.
    store, database, workspace_id, _repository = _setup_workspace_with_markers()
    session_at = HISTORY_START + timedelta(days=10)
    pi_at = session_at + timedelta(seconds=20)
    refund_at = NOW - timedelta(minutes=20)

    session = _checkout_session(workspace_id, created=session_at)
    payment_intent = _payment_intent(workspace_id, created=pi_at)
    refund = _refund_object(refund_id="re_expired", amount=200, status="succeeded", created=refund_at)
    checkout_event = _stripe_event(
        "checkout.session.completed", session, event_id="evt_pay_d1", created=session_at + timedelta(seconds=5)
    )
    refund_event = _stripe_event(
        "refund.created", refund, event_id="evt_re_expired", created=refund_at
    )
    _post_webhooks(store, [checkout_event, refund_event])
    expected_watermark = f"{int(refund_at.timestamp()):020d}:evt_re_expired"

    # Stripe's 30-day Event retention has purged the refund Event.
    stripe = _StripeClient(
        payment_intents=[payment_intent],
        sessions=[session],
        refunds=[refund],
        events=[],
    )
    code, result, alerts = _run_recurring_cli(monkeypatch, capsys, store, stripe, now=NOW)
    assert code == 0, result
    assert alerts == []
    assert result["marker"]["semantic_mismatch_count"] == 0
    assert result["watermark_advanced"] is True

    stored = database.typed["tr_trust_event"][(workspace_id, "evt_re_expired:re_expired")]
    assert stored["provider_subtype"] == "refund.created"
    assert stored["occurred_at"] == refund_at
    assert stored["provider_ordering_watermark"] == expected_watermark

    # A refund whose Event.created is later than Refund.created also passes
    # without overwriting the ledger when the Event is gone.
    store_late, db_late, ws_late, _repo_late = _setup_workspace_with_markers()
    session_late = _checkout_session(ws_late, created=session_at)
    pi_late = _payment_intent(ws_late, created=pi_at)
    refund_late_obj = _refund_object(
        refund_id="re_late", amount=200, status="succeeded", created=refund_at
    )
    refund_late_event_at = refund_at + timedelta(seconds=30)
    _post_webhooks(
        store_late,
        [
            _stripe_event("checkout.session.completed", session_late, event_id="evt_pay_d2", created=session_at + timedelta(seconds=5)),
            _stripe_event("refund.updated", refund_late_obj, event_id="evt_re_late", created=refund_late_event_at),
        ],
    )
    stripe_late = _StripeClient(
        payment_intents=[pi_late],
        sessions=[session_late],
        refunds=[refund_late_obj],
        events=[],
    )
    code_late, result_late, alerts_late = _run_recurring_cli(
        monkeypatch, capsys, store_late, stripe_late, now=NOW
    )
    assert code_late == 0, result_late
    assert alerts_late == []
    stored_late = db_late.typed["tr_trust_event"][(ws_late, "evt_re_late:re_late")]
    assert stored_late["provider_subtype"] == "refund.updated"
    assert stored_late["occurred_at"] == refund_late_event_at
    assert stored_late["provider_ordering_watermark"] == (
        f"{int(refund_late_event_at.timestamp()):020d}:evt_re_late"
    )

    # A status difference on a fallback still fails and never overwrites the
    # Event-derived ledger row.
    store_status, db_status, ws_status, _repo_status = _setup_workspace_with_markers()
    session_status = _checkout_session(ws_status, created=session_at)
    pi_status = _payment_intent(ws_status, created=pi_at)
    pending_refund = _refund_object(
        refund_id="re_status", amount=200, status="pending", created=refund_at
    )
    _post_webhooks(
        store_status,
        [
            _stripe_event("checkout.session.completed", session_status, event_id="evt_pay_d3", created=session_at + timedelta(seconds=5)),
            _stripe_event("refund.created", pending_refund, event_id="evt_re_status", created=refund_at),
        ],
    )
    succeeded_refund = _refund_object(
        refund_id="re_status", amount=200, status="succeeded", created=refund_at
    )
    stripe_status = _StripeClient(
        payment_intents=[pi_status],
        sessions=[session_status],
        refunds=[succeeded_refund],
        events=[],
    )
    code_status, result_status, _alerts_status = _run_recurring_cli(
        monkeypatch, capsys, store_status, stripe_status, now=NOW
    )
    assert code_status == 1
    assert result_status["marker"]["semantic_mismatch_count"] > 0
    assert result_status["watermark_advanced"] is False
    stored_status = db_status.typed["tr_trust_event"][(ws_status, "evt_re_status:re_status")]
    assert stored_status["lifecycle_status"] == "pending"
    assert stored_status["provider_subtype"] == "refund.created"
    assert stored_status["provider_ordering_watermark"] == (
        f"{int(refund_at.timestamp()):020d}:evt_re_status"
    )

    # An amount difference on a fallback still fails.
    wrong_amount_refund = _refund_object(
        refund_id="re_expired", amount=300, status="succeeded", created=refund_at
    )
    stripe_amount = _StripeClient(
        payment_intents=[payment_intent],
        sessions=[session],
        refunds=[wrong_amount_refund],
        events=[],
    )
    code_amount, result_amount, _alerts_amount = _run_recurring_cli(
        monkeypatch, capsys, store, stripe_amount, now=NOW + timedelta(minutes=15)
    )
    assert code_amount == 1
    assert result_amount["marker"]["semantic_mismatch_count"] > 0
    assert result_amount["watermark_advanced"] is False

    # An open dispute whose Event expired after 30 days also keeps its Event
    # stamps and reconciles cleanly when refetched as outstanding.
    store_dp, db_dp, ws_dp, _repo_dp = _setup_workspace_with_markers()
    session_dp = _checkout_session(ws_dp, created=session_at)
    pi_dp = _payment_intent(ws_dp, created=pi_at)
    dp_created_at = NOW - timedelta(days=35)
    dp_event_at = dp_created_at + timedelta(seconds=15)
    open_dispute = _dispute_object(
        dispute_id="dp_expired",
        amount=500,
        status="needs_response",
        created=dp_created_at,
        due_by=NOW + timedelta(days=5),
    )
    _post_webhooks(
        store_dp,
        [
            _stripe_event("checkout.session.completed", session_dp, event_id="evt_pay_dp", created=session_at + timedelta(seconds=5)),
            _stripe_event("charge.dispute.created", open_dispute, event_id="evt_dp_expired", created=dp_event_at),
        ],
    )
    stripe_dp = _StripeClient(
        payment_intents=[pi_dp],
        sessions=[session_dp],
        disputes=[open_dispute],
        events=[],
    )
    code_dp, result_dp, alerts_dp = _run_recurring_cli(
        monkeypatch, capsys, store_dp, stripe_dp, now=NOW
    )
    assert code_dp == 0, result_dp
    assert alerts_dp == []
    stored_dp = db_dp.typed["tr_trust_event"][(ws_dp, "evt_dp_expired:dp_expired")]
    assert stored_dp["provider_subtype"] == "charge.dispute.created"
    assert stored_dp["occurred_at"] == dp_event_at
    assert stored_dp["provider_ordering_watermark"] == (
        f"{int(dp_event_at.timestamp()):020d}:evt_dp_expired"
    )


@pytest.mark.parametrize(
    ("event_delay", "newer"),
    [(0, False), (15, False), (0, True)],
    ids=["event gone, same second", "event gone, later", "a newer event is there"],
)
def test_the_horizon_ends_a_refund_after_the_last_event_known(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nonreservation_stripe_payment: None,
    event_delay: int,
    newer: bool,
) -> None:
    """The horizon is later than the provider keeps an Event. What ends the
    claim must sort after the ledger's Event, or every later run fails on it.
    An Event that the ledger does not have yet is still the last one known."""
    store, database, workspace_id, repository = _setup_workspace_with_markers()
    session_at = HISTORY_START + timedelta(days=10)
    refund_at = NOW - timedelta(days=35)
    refund_event_at = refund_at + timedelta(seconds=event_delay)
    session = _checkout_session(workspace_id, created=session_at)
    payment_intent = _payment_intent(workspace_id, created=session_at + timedelta(seconds=20))
    refund = _refund_object(refund_id="re_old", amount=200, status="pending", created=refund_at)
    _post_webhooks(
        store,
        [
            _stripe_event("checkout.session.completed", session, event_id="evt_pay_old", created=session_at + timedelta(seconds=5)),
            _stripe_event("refund.created", refund, event_id="evt_re_old", created=refund_event_at),
        ],
    )
    assert [row.adverse_ref for row in repository.list_outstanding("stripe")] == ["re_old"]
    last_type, last_id, last_at = "refund.created", "evt_re_old", refund_event_at
    events: list[dict[str, Any]] = []
    if newer:
        last_type, last_id, last_at = "refund.updated", "evt_re_new", refund_at + timedelta(days=2)
        events = [_stripe_event(last_type, refund, event_id=last_id, created=last_at)]
    stripe = _StripeClient(payment_intents=[payment_intent], sessions=[session], refunds=[refund], events=events)

    code, result, alerts = _run_recurring_cli(monkeypatch, capsys, store, stripe, now=NOW)

    assert code == 0, result
    assert len(alerts) == 1 and "terminal_by_horizon=true" in str(alerts[0])
    assert result["marker"]["semantic_mismatch_count"] == 0
    assert result["watermark_advanced"] is True
    assert repository.list_outstanding("stripe") == ()
    stored = database.typed["tr_trust_event"][(workspace_id, "evt_re_old:re_old")]
    assert stored["lifecycle_status"] == "terminal_by_horizon"
    assert stored["provider_subtype"] == last_type
    assert stored["occurred_at"] == last_at
    assert stored["provider_ordering_watermark"] == (
        f"{int(last_at.timestamp()):020d}:{last_id}:terminal_by_horizon"
    )

    # The next run finds nothing left to do.
    code, result, alerts = _run_recurring_cli(
        monkeypatch, capsys, store, stripe, now=NOW + timedelta(minutes=15)
    )
    assert (code, alerts, result["outstanding_count"]) == (0, [], 0), result


# --------------------------------------------------------------------------- E


def _balance(database: Any, workspace_id: str) -> int:
    return sum(
        int(row["total_credits"])
        for (owner, _shard), row in database.typed["tr_credit_balance"].items()
        if owner == workspace_id
    )


def test_plan_historical_backfill_matches_writer_debits_for_two_claims_on_one_payment(
    nonreservation_stripe_payment: None,
) -> None:
    session_at = HISTORY_START + timedelta(days=10)
    pi_at = session_at + timedelta(seconds=20)
    claim1_at = HISTORY_START + timedelta(days=12)
    claim2_at = HISTORY_START + timedelta(days=15)

    # Case 1: partial refund ($3) followed by a lost dispute ($5) on a $5 payment.
    store, database, workspace_id, repository = _setup_workspace_with_markers()
    session = _checkout_session(workspace_id, amount=500, created=session_at)
    payment_intent = _payment_intent(workspace_id, amount=500, created=pi_at)
    checkout_event = _stripe_event(
        "checkout.session.completed", session, event_id="evt_pay_e1", created=session_at + timedelta(seconds=5)
    )
    _post_webhooks(store, [checkout_event])
    assert _balance(database, workspace_id) == 5_000_000

    refund = {
        **_refund_object(refund_id="re_e1", amount=300, status="succeeded", created=claim1_at),
        "_trust_event_created": int(claim1_at.timestamp()),
        "_trust_event_type": "refund.updated",
        "_trust_ordering_watermark": f"{int(claim1_at.timestamp()):020d}:evt_re_e1",
    }
    dispute = {
        **_dispute_object(dispute_id="dp_e1", amount=500, status="lost", created=claim2_at, due_by=None),
        "_trust_event_created": int(claim2_at.timestamp()),
        "_trust_event_type": "charge.dispute.closed",
        "_trust_ordering_watermark": f"{int(claim2_at.timestamp()):020d}:evt_dp_e1",
    }
    scan = scan_stripe_responses(
        payment_intents=(payment_intent,),
        refunds=(refund,),
        disputes=(dispute,),
        recorded_at=NOW,
        checkout_sessions={"pi_1": session},
        crediting_events={"pi_1": ("evt_pay_e1",)},
    )
    plan = plan_historical_backfill(repository, scan, provider="stripe")
    assert [(row.adverse_ref, row.recovery_target_micro, row.recovery_debit_micro) for row in plan.adverse] == [
        ("re_e1", 3_000_000, 3_000_000),
        ("dp_e1", 5_000_000, 2_000_000),
    ]
    predicted = sum(row.recovery_debit_micro for row in plan.adverse)
    assert predicted == 5_000_000

    before = _balance(database, workspace_id)
    backfill = run_historical_backfill(
        repository,
        scan,
        provider="stripe",
        history_start=HISTORY_START,
        closed_through=NOW - timedelta(minutes=15),
        consistency_delay_seconds=900,
        now=NOW,
        **MARKER_KWARGS,
    )
    assert backfill.marker.is_complete
    assert before - _balance(database, workspace_id) == predicted

    # Case 2: two partial refunds ($3 and $3) on a $5 payment are bounded by $5.
    store2, database2, workspace_id2, repository2 = _setup_workspace_with_markers()
    session2 = _checkout_session(workspace_id2, amount=500, created=session_at)
    pi2 = _payment_intent(workspace_id2, amount=500, created=pi_at)
    _post_webhooks(
        store2,
        [_stripe_event("checkout.session.completed", session2, event_id="evt_pay_e2", created=session_at + timedelta(seconds=5))],
    )
    re_a = {
        **_refund_object(refund_id="re_e2a", amount=300, status="succeeded", created=claim1_at),
        "_trust_event_created": int(claim1_at.timestamp()),
        "_trust_event_type": "refund.updated",
        "_trust_ordering_watermark": f"{int(claim1_at.timestamp()):020d}:evt_re_e2a",
    }
    re_b = {
        **_refund_object(refund_id="re_e2b", amount=300, status="succeeded", created=claim2_at),
        "_trust_event_created": int(claim2_at.timestamp()),
        "_trust_event_type": "refund.updated",
        "_trust_ordering_watermark": f"{int(claim2_at.timestamp()):020d}:evt_re_e2b",
    }
    scan2 = scan_stripe_responses(
        payment_intents=(pi2,),
        refunds=(re_a, re_b),
        disputes=(),
        recorded_at=NOW,
        checkout_sessions={"pi_1": session2},
        crediting_events={"pi_1": ("evt_pay_e2",)},
    )
    plan2 = plan_historical_backfill(repository2, scan2, provider="stripe")
    assert [(row.adverse_ref, row.recovery_target_micro, row.recovery_debit_micro) for row in plan2.adverse] == [
        ("re_e2a", 3_000_000, 3_000_000),
        ("re_e2b", 5_000_000, 2_000_000),
    ]
    before2 = _balance(database2, workspace_id2)
    run_historical_backfill(
        repository2,
        scan2,
        provider="stripe",
        history_start=HISTORY_START,
        closed_through=NOW - timedelta(minutes=15),
        consistency_delay_seconds=900,
        now=NOW,
        **MARKER_KWARGS,
    )
    assert before2 - _balance(database2, workspace_id2) == sum(
        row.recovery_debit_micro for row in plan2.adverse
    )

    # Case 3: a lost dispute before a partial refund leaves zero debit for the refund.
    store3, database3, workspace_id3, repository3 = _setup_workspace_with_markers()
    session3 = _checkout_session(workspace_id3, amount=500, created=session_at)
    pi3 = _payment_intent(workspace_id3, amount=500, created=pi_at)
    _post_webhooks(
        store3,
        [_stripe_event("checkout.session.completed", session3, event_id="evt_pay_e3", created=session_at + timedelta(seconds=5))],
    )
    dp_first = {
        **_dispute_object(dispute_id="dp_e3", amount=500, status="lost", created=claim1_at, due_by=None),
        "_trust_event_created": int(claim1_at.timestamp()),
        "_trust_event_type": "charge.dispute.closed",
        "_trust_ordering_watermark": f"{int(claim1_at.timestamp()):020d}:evt_dp_e3",
    }
    re_second = {
        **_refund_object(refund_id="re_e3", amount=200, status="succeeded", created=claim2_at),
        "_trust_event_created": int(claim2_at.timestamp()),
        "_trust_event_type": "refund.updated",
        "_trust_ordering_watermark": f"{int(claim2_at.timestamp()):020d}:evt_re_e3",
    }
    scan3 = scan_stripe_responses(
        payment_intents=(pi3,),
        refunds=(re_second,),
        disputes=(dp_first,),
        recorded_at=NOW,
        checkout_sessions={"pi_1": session3},
        crediting_events={"pi_1": ("evt_pay_e3",)},
    )
    plan3 = plan_historical_backfill(repository3, scan3, provider="stripe")
    assert [(row.adverse_ref, row.recovery_target_micro, row.recovery_debit_micro) for row in plan3.adverse] == [
        ("dp_e3", 5_000_000, 5_000_000),
        ("re_e3", 5_000_000, 0),
    ]
    before3 = _balance(database3, workspace_id3)
    run_historical_backfill(
        repository3,
        scan3,
        provider="stripe",
        history_start=HISTORY_START,
        closed_through=NOW - timedelta(minutes=15),
        consistency_delay_seconds=900,
        now=NOW,
        **MARKER_KWARGS,
    )
    assert before3 - _balance(database3, workspace_id3) == sum(
        row.recovery_debit_micro for row in plan3.adverse
    )


# --------------------------------------------------------------------------- F


def test_adverse_amount_difference_fails_even_when_payment_bound_makes_targets_equal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nonreservation_stripe_payment: None,
) -> None:
    session_at = HISTORY_START + timedelta(days=10)
    pi_at = session_at + timedelta(seconds=20)
    refund1_at = NOW - timedelta(minutes=25)
    refund2_at = NOW - timedelta(minutes=20)

    store, _database, workspace_id, _repository = _setup_workspace_with_markers()
    session = _checkout_session(workspace_id, amount=500, created=session_at)
    payment_intent = _payment_intent(workspace_id, amount=500, created=pi_at)
    re_1 = _refund_object(refund_id="re_f1", amount=300, status="succeeded", created=refund1_at)
    re_2 = _refund_object(refund_id="re_f2", amount=300, status="succeeded", created=refund2_at)
    checkout_event = _stripe_event(
        "checkout.session.completed", session, event_id="evt_pay_f1", created=session_at + timedelta(seconds=5)
    )
    re_1_event = _stripe_event("refund.updated", re_1, event_id="evt_re_f1", created=refund1_at)
    re_2_event = _stripe_event("refund.updated", re_2, event_id="evt_re_f2", created=refund2_at)
    _post_webhooks(store, [checkout_event, re_1_event, re_2_event])

    # Stripe reports $4 instead of $3 for re_f2. Both sides cap recovery_target
    # at the $5 payment amount, so only the claim's own amount differs.
    re_2_different_amount = {**re_2, "amount": 400}
    stripe = _StripeClient(
        payment_intents=[payment_intent],
        sessions=[session],
        refunds=[re_1, re_2_different_amount],
        events=[checkout_event, re_1_event, re_2_event],
    )
    code, result, _alerts = _run_recurring_cli(monkeypatch, capsys, store, stripe, now=NOW)
    assert code == 1, result
    assert result["marker"]["semantic_mismatch_count"] == 1
    assert result["watermark_advanced"] is False

    # When Stripe matches the ledger's $3 amount, the run passes.
    stripe.refunds = [re_1, re_2]
    code_ok, result_ok, alerts_ok = _run_recurring_cli(monkeypatch, capsys, store, stripe, now=NOW)
    assert code_ok == 0, result_ok
    assert alerts_ok == []
    assert result_ok["marker"]["semantic_mismatch_count"] == 0

    # A dispute whose amount differs also fails even though both sides claim all.
    store_dp, _db_dp, ws_dp, _repo_dp = _setup_workspace_with_markers()
    session_dp = _checkout_session(ws_dp, amount=500, created=session_at)
    pi_dp = _payment_intent(ws_dp, amount=500, created=pi_at)
    dp_obj = _dispute_object(
        dispute_id="dp_f1",
        amount=500,
        status="lost",
        created=refund2_at,
        due_by=None,
    )
    dp_checkout = _stripe_event(
        "checkout.session.completed", session_dp, event_id="evt_pay_f2", created=session_at + timedelta(seconds=5)
    )
    dp_event = _stripe_event("charge.dispute.closed", dp_obj, event_id="evt_dp_f1", created=refund2_at)
    _post_webhooks(store_dp, [dp_checkout, dp_event])

    stripe_dp = _StripeClient(
        payment_intents=[pi_dp],
        sessions=[session_dp],
        disputes=[{**dp_obj, "amount": 400}],
        events=[dp_checkout, dp_event],
    )
    code_dp, result_dp, _alerts_dp = _run_recurring_cli(
        monkeypatch, capsys, store_dp, stripe_dp, now=NOW
    )
    assert code_dp == 1, result_dp
    assert result_dp["marker"]["semantic_mismatch_count"] == 1
    assert result_dp["watermark_advanced"] is False


# --------------------------------------------------------------------------- G


def test_outstanding_refetch_compares_its_payment_and_adverse_fact(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nonreservation_stripe_payment: None,
) -> None:
    session_at = NOW - timedelta(days=10)
    pi_at = session_at + timedelta(seconds=20)
    refund_at = NOW - timedelta(days=5)

    store, database, workspace_id, repository = _setup_workspace_with_markers()
    session = _checkout_session(workspace_id, amount=500, created=session_at)
    payment_intent = _payment_intent(workspace_id, amount=500, created=pi_at)
    pending_refund = _refund_object(
        refund_id="re_g1", amount=200, status="pending", created=refund_at
    )
    checkout_event = _stripe_event(
        "checkout.session.completed", session, event_id="evt_pay_g1", created=session_at + timedelta(seconds=5)
    )
    refund_event = _stripe_event(
        "refund.created", pending_refund, event_id="evt_re_g1", created=refund_at
    )
    # Record the payment with the wrong credited principal before the refund
    # webhook arrives, so both stored rows carry 4_000_000 while Stripe says
    # 5_000_000 and neither object is in the recurring scan's created tail.
    _post_webhooks(store, [checkout_event])
    payment_row = database.typed["tr_trust_event"][(workspace_id, "evt_pay_g1")]
    payment_row["credited_micro"] = 4_000_000
    _post_webhooks(store, [refund_event])
    assert [row.adverse_ref for row in repository.list_outstanding("stripe")] == ["re_g1"]
    refund_row = database.typed["tr_trust_event"][(workspace_id, "evt_re_g1:re_g1")]
    assert refund_row["credited_micro"] == 4_000_000

    stripe = _StripeClient(
        payment_intents=[payment_intent],
        sessions=[session],
        refunds=[pending_refund],
        events=[checkout_event, refund_event],
    )
    code, result, _alerts = _run_recurring_cli(monkeypatch, capsys, store, stripe, now=NOW)
    assert code == 1, result
    assert result["outstanding_count"] == 1
    assert result["marker"]["semantic_mismatch_count"] == 2
    assert result["watermark_advanced"] is False

    # Restore both rows' credited_micro, then give Stripe a different amount on
    # the still pending refund (a replay that does not rewrite amount_micro).
    database.typed["tr_trust_event"][(workspace_id, "evt_pay_g1")]["credited_micro"] = 5_000_000
    database.typed["tr_trust_event"][(workspace_id, "evt_re_g1:re_g1")]["credited_micro"] = 5_000_000
    stripe.refunds = [{**pending_refund, "amount": 300}]
    code_amt, result_amt, _alerts_amt = _run_recurring_cli(
        monkeypatch, capsys, store, stripe, now=NOW
    )
    assert code_amt == 1, result_amt
    assert result_amt["marker"]["semantic_mismatch_count"] > 0
    assert result_amt["watermark_advanced"] is False

    # Once both payment and refund match Stripe, the tick passes and advances.
    stripe.refunds = [pending_refund]
    code_ok, result_ok, alerts_ok = _run_recurring_cli(monkeypatch, capsys, store, stripe, now=NOW)
    assert code_ok == 0, result_ok
    assert alerts_ok == []
    assert result_ok["marker"]["semantic_mismatch_count"] == 0
    assert result_ok["watermark_advanced"] is True

    # A refetch returning an adverse event tied to a different payment is refused.
    def wrong_payment_refetch(row: OutstandingAdverse, _now: datetime) -> Any:
        from trusted_router.storage_models import AdverseTrustEvent

        return (
            AdverseTrustEvent(
                event_id="trust-backfill:stripe:refund:re_g1",
                provider="stripe",
                kind="refund",
                adverse_ref=row.adverse_ref,
                original_payment_ref="pi_other",
                amount_micro=2_000_000,
                provider_subtype="refund.created",
                lifecycle_status="pending",
                occurred_at=refund_at,
                provider_ordering_watermark=f"{int(refund_at.timestamp()):020d}:evt_re_g1",
                payload="",
            ),
            row,
        )

    wrong_result = run_recurring_reconciliation(
        repository,
        lambda _s, _e: scan_stripe_responses(
            payment_intents=(), refunds=(), disputes=(), recorded_at=NOW + timedelta(minutes=15)
        ),
        wrong_payment_refetch,
        provider="stripe",
        cadence_seconds=900,
        now=NOW + timedelta(minutes=15),
        alert_horizon=lambda _row: None,
        **MARKER_KWARGS,
    )
    assert wrong_result.marker.semantic_mismatch_count >= 1
    assert wrong_result.watermark_advanced is False

    # An active chargeback dispute that crosses its horizon preserves its full
    # claim and passes the refetch canonical comparison cleanly.
    store_h, db_h, ws_h, repo_h = _setup_workspace_with_markers()
    session_h = _checkout_session(ws_h, amount=500, created=HISTORY_START - timedelta(days=20))
    pi_h = _payment_intent(ws_h, amount=500, created=HISTORY_START - timedelta(days=20) + timedelta(seconds=10))
    dispute_h_at = HISTORY_START - timedelta(days=10)
    due_by_h = NOW - timedelta(days=91)
    dispute_h = _dispute_object(
        dispute_id="dp_horizon",
        amount=500,
        status="needs_response",
        created=dispute_h_at,
        due_by=due_by_h,
    )
    checkout_h = _stripe_event(
        "checkout.session.completed", session_h, event_id="evt_pay_h", created=HISTORY_START - timedelta(days=20)
    )
    dispute_h_event = _stripe_event(
        "charge.dispute.created", dispute_h, event_id="evt_dp_h", created=dispute_h_at
    )
    _post_webhooks(store_h, [checkout_h, dispute_h_event])
    # Keep the dispute Event available so this exercises horizon terminalization
    # on a live chargeback rather than Event expiry.
    stripe_h = _StripeClient(
        payment_intents=[pi_h],
        sessions=[session_h],
        disputes=[dispute_h],
        events=[checkout_h, dispute_h_event],
    )
    code_h, result_h, _alerts_h = _run_recurring_cli(monkeypatch, capsys, store_h, stripe_h, now=NOW)
    assert code_h == 0, result_h
    assert result_h["marker"]["semantic_mismatch_count"] == 0
    assert result_h["watermark_advanced"] is True
    assert repo_h.list_outstanding("stripe") == ()
    stored_h = db_h.typed["tr_trust_event"][(ws_h, "evt_dp_h:dp_horizon")]
    assert stored_h["lifecycle_status"] == "terminal_by_horizon"
    assert stored_h["recovery_target"] == 5_000_000
