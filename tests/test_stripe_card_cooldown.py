from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import BackgroundTasks, HTTPException
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.internal.webhook import _handle_stripe_event
from trusted_router.schemas import CheckoutRequest
from trusted_router.services.auto_refill import maybe_charge_after_settle
from trusted_router.services.stripe_billing import (
    create_checkout_session,
    create_payment_method_session,
)
from trusted_router.storage import STORE
from trusted_router.typed_balance import live_credit_summary


@pytest.fixture
def settings() -> Settings:
    return Settings(environment="test", stripe_secret_key="sk_test_dummy")  # noqa: S106


def _blocked(workspace_id: str, created: int) -> dict[str, Any]:
    return {
        "id": "evt_testblocked", "type": "charge.failed", "created": created,
        "data": {"object": {
            "id": "ch_testblocked", "object": "charge", "status": "failed", "created": created,
            "customer": "cus_test", "payment_intent": "pi_testblocked",
            "payment_method_details": {"type": "card"},
            "outcome": {"type": "blocked", "reason": "highest_risk_level", "risk_level": "highest"},
            "metadata": {
                "workspace_id": workspace_id, "payment_method": "card",
                "credit_amount_microdollars": "25000000",
            },
        }},
    }


def test_radar_block_stops_smaller_checkouts(settings: Settings, user_headers: dict[str, str]) -> None:
    app = create_app(settings, init_observability=False)
    with TestClient(app) as client, patch(
        "stripe.checkout.Session.create", return_value={"id": "cs_test", "url": "https://checkout.stripe.test"}
    ) as create:
        def checkout(method: str, amount: int = 5) -> Any:
            return client.post("/v1/billing/checkout", headers=user_headers,
                               json={"amount": amount, "payment_method": method})

        assert checkout("auto", 25).status_code == 201
        args = create.call_args.kwargs
        metadata = args["payment_intent_data"]["metadata"]
        event = _blocked(metadata["workspace_id"], int(datetime.now(UTC).timestamp()) - 9)
        event["data"]["object"]["metadata"] = metadata
        for _ in range(2):
            assert client.post("/v1/internal/stripe/webhook", json=event).status_code == 200
        for method in ("auto", "card"):
            retry = checkout(method)
            assert retry.status_code == 403
            assert retry.json()["error"]["checkout_guard"] == "card_cooldown"
        assert create.call_count == 1
        assert args["payment_method_options"]["card"]["request_three_d_secure"] == "any"
        assert checkout("ach", 25).status_code == 201
        assert create.call_args.kwargs["payment_method_types"] == ["us_bank_account"]
        assert "card" not in create.call_args.kwargs["payment_method_options"]


def _workspace(email: str = "cooldown@example.com") -> str:
    user = STORE.ensure_user(email)
    return STORE.list_workspaces_for_user(user.id)[0].id


def _pay(ws: str, settings: Settings) -> None:
    create_checkout_session(
        body=CheckoutRequest(payment_method="card", amount=8), workspace_id=ws,
        initiating_user_id=None, customer_email=None, customer_id="cus_test", settings=settings,
    )


@pytest.mark.parametrize("change", [
    {"outcome": {"type": "issuer_declined", "reason": "insufficient_funds"}},
    {"outcome": {"type": "blocked", "reason": "custom_rule", "risk_level": "elevated"}},
    {"payment_method_details": {"type": "us_bank_account"}},
    {"status": "succeeded"},
    {"created": 1},
    {"metadata": {"kind": "gift_card"}},
])
def test_non_triggering_events_do_not_block(settings: Settings, change: dict[str, Any]) -> None:
    ws = _workspace()
    event = _blocked(ws, int(datetime.now(UTC).timestamp()))
    event["data"]["object"].update(change)
    _handle_stripe_event(event, settings, BackgroundTasks())
    with patch("stripe.checkout.Session.create", return_value={"id": "cs_test", "url": ""}) as create:
        _pay(ws, settings)
        create.assert_called_once()


def test_cooldown_covers_setup_and_refill_but_not_other_workspaces(settings: Settings) -> None:
    ws = _workspace()
    STORE.update_auto_refill_settings(
        ws, enabled=True, threshold_microdollars=5_000_000, amount_microdollars=20_000_000,
    )
    STORE.set_stripe_customer(ws, customer_id="cus_test", payment_method_id="pm_test")
    balance = live_credit_summary(ws)
    assert balance is not None
    debit = balance["available"] - 1_000_000
    reservation = STORE.reserve(ws, "test-card-cooldown", debit)
    STORE.settle(reservation.id, debit)
    _handle_stripe_event(_blocked(ws, int(datetime.now(UTC).timestamp())), settings, BackgroundTasks())
    with patch("stripe.PaymentIntent.create") as charge, patch(
        "stripe.checkout.Session.create", return_value={"id": "cs_test", "url": ""}
    ) as create:
        with pytest.raises(HTTPException, match="temporarily"):
            create_payment_method_session(
                workspace_id=ws, customer_id="cus_test", customer_email=None,
                success_url="https://example.com", cancel_url="https://example.com", settings=settings,
            )
        outcome = maybe_charge_after_settle(ws, settings=settings)
        assert not outcome.fired and outcome.reason == "card_cooldown"
        charge.assert_not_called()
        create.assert_not_called()
        _pay(_workspace("unrelated@example.com"), settings)
        create.assert_called_once()


def test_cooldown_uses_charge_time_not_delivery_order(settings: Settings) -> None:
    from trusted_router.services.stripe_radar import card_cooldown_active

    ws = _workspace()
    now = datetime.now(UTC).replace(microsecond=0)
    for age in (1, 3, 1, 25):
        event = _blocked(ws, int((now - timedelta(hours=age)).timestamp()))
        _handle_stripe_event(event, settings, BackgroundTasks())
    assert card_cooldown_active(ws, now=now + timedelta(hours=22))
    assert not card_cooldown_active(ws, now=now + timedelta(hours=23))


@pytest.mark.parametrize(("age_days", "verified", "request_3ds"), [
    (4, False, True), (4, True, False), (7, False, False),
])
def test_repeat_checkout_authentication(age_days: int, verified: bool, request_3ds: bool) -> None:
    from trusted_router.services.stripe_radar import request_card_authentication

    signals = {
        "tr_workspace_age_minutes": str(age_days * 24 * 60),
        "tr_identity_verified": str(verified).lower(),
        "tr_prior_topup_cents": "500",
    }
    assert request_card_authentication(signals) is request_3ds
