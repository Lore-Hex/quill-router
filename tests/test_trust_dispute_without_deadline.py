"""A dispute that the provider gave no evidence deadline does not stop the
trust reconciler, over the real webhook, job and command."""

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
        self.disputes_retrieved: list[str] = []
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
                client.disputes_retrieved.append(dispute_id)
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


def test_dispute_without_evidence_deadline_is_refetched_until_provider_ends_it(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nonreservation_stripe_payment: None,
) -> None:
    store, database, workspace_id, repository = _setup_workspace_with_markers()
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
    assert stripe.disputes_retrieved == ["dp_1"]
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
    assert stripe.disputes_retrieved == ["dp_1", "dp_1"]
    assert repository.list_outstanding("stripe") == ()
    stored = database.typed["tr_trust_event"][(workspace_id, "evt_dp_open:dp_1")]
    assert stored["lifecycle_status"] == "won"
