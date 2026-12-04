"""Billing is refused for accounts whose email is at a disposable domain.

Sign-up, OAuth and email verification already refuse disposable domains for
new accounts, but existing accounts can still carry one (accounts that predate
the domain list, or addresses written by paths that have since been removed).
The guard runs inside every checkout service (Stripe Checkout, Stripe
payment-method setup, PayPal, Adyen) before any provider is contacted, so each
route that reaches them is covered. Route-level Stripe tests live in
tests/test_stripe_checkout_email.py next to the fake Stripe HTTP client.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.schemas import CheckoutRequest
from trusted_router.services import adyen_billing, paypal_billing, stripe_billing
from trusted_router.services.paypal_topup_guard import checkout_guard_code
from trusted_router.signup_gate import (
    CHECKOUT_GUARD_DISPOSABLE_EMAIL,
    DISPOSABLE_EMAIL_BILLING_MESSAGE,
    require_non_disposable_billing_email,
)
from trusted_router.storage import STORE

DISPOSABLE = [
    "buyer@mailinator.com",
    "Buyer@MAILINATOR.COM",
    "buyer@inbox.mailinator.com",
    "buyer@olipii.com",
    "buyer@qtymail.com",
    "buyer@mailinator.com.",
]
PERMANENT = [None, "", "buyer@example.com", "wallet-only-id", "buyer@mailinator.com.example.org"]


def _refusal(raised: pytest.ExceptionInfo[HTTPException]) -> dict[str, Any]:
    assert raised.value.status_code == 403
    detail = raised.value.detail
    assert isinstance(detail, dict)
    error = detail["error"]
    assert isinstance(error, dict)
    return error


# The guard.


@pytest.mark.parametrize("email", DISPOSABLE)
def test_guard_refuses_a_disposable_email(email: str) -> None:
    with pytest.raises(HTTPException) as raised:
        require_non_disposable_billing_email(email)
    error = _refusal(raised)
    assert error["message"] == DISPOSABLE_EMAIL_BILLING_MESSAGE
    assert error["checkout_guard"] == CHECKOUT_GUARD_DISPOSABLE_EMAIL
    assert email not in str(raised.value.detail)


@pytest.mark.parametrize("email", PERMANENT)
def test_guard_allows_a_permanent_or_missing_email(email: str | None) -> None:
    require_non_disposable_billing_email(email)


def test_console_recognizes_the_guard_code() -> None:
    with pytest.raises(HTTPException) as raised:
        require_non_disposable_billing_email(DISPOSABLE[0])
    assert checkout_guard_code(raised.value) == CHECKOUT_GUARD_DISPOSABLE_EMAIL


# Every checkout service refuses before contacting its provider.


def _workspace(email: str) -> str:
    user = STORE.ensure_user(email, trial_credit_microdollars=0)
    return STORE.list_workspaces_for_user(user.id)[0].id


class _NoProviderCalls:
    """Fails the test if any provider client is touched."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"provider client used: {name}")


@pytest.fixture
def no_provider_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stripe_billing, "stripe", _NoProviderCalls())
    monkeypatch.setattr(paypal_billing, "httpx", _NoProviderCalls())
    monkeypatch.setattr(adyen_billing, "httpx", _NoProviderCalls())


def _live_settings() -> Settings:
    return Settings(  # type: ignore[call-arg]
        environment="test",
        stripe_secret_key="sk_test_disposable",  # noqa: S106
        paypal_enabled=True,
        paypal_client_id="paypal-client",
        paypal_client_secret="paypal-secret",  # noqa: S106
        adyen_enabled=True,
        adyen_api_key="adyen-key",
        adyen_client_key="adyen-client",
        adyen_hmac_key="00" * 32,
        adyen_reference_key="adyen-reference-key-adyen-reference",
        adyen_merchant_account="merchant",
        adyen_environment="test",
    )


def _checkout_calls(email: str, workspace_id: str, settings: Settings) -> dict[str, Any]:
    body = CheckoutRequest(amount=25, workspace_id=workspace_id, payment_method="card")
    return {
        "stripe_checkout": lambda: stripe_billing.create_checkout_session(
            body=body, workspace_id=workspace_id, initiating_user_id=None,
            customer_email=email, customer_id=None, settings=settings,
        ),
        "stripe_payment_method": lambda: stripe_billing.create_payment_method_session(
            workspace_id=workspace_id, customer_email=email, customer_id="cus_saved",
            success_url="https://example.com/ok", cancel_url="https://example.com/no",
            settings=settings,
        ),
        "paypal": lambda: paypal_billing.create_paypal_checkout_session(
            body=body.model_copy(update={"payment_method": "paypal"}),
            workspace_id=workspace_id, initiating_user_id="user",
            customer_email=email, settings=settings,
        ),
        "adyen": lambda: adyen_billing.create_adyen_checkout_session(
            body=body.model_copy(update={"payment_method": "adyen"}),
            workspace_id=workspace_id, customer_email=email, settings=settings,
        ),
    }


@pytest.mark.parametrize("service", ["stripe_checkout", "stripe_payment_method", "paypal", "adyen"])
def test_every_checkout_service_refuses_before_any_provider_call(
    no_provider_calls: None, service: str
) -> None:
    email = "buyer@mailinator.com"
    settings = _live_settings()
    assert settings.adyen_checkout_ready
    call = _checkout_calls(email, _workspace(email), settings)[service]
    with pytest.raises(HTTPException) as raised:
        call()
    assert _refusal(raised)["checkout_guard"] == CHECKOUT_GUARD_DISPOSABLE_EMAIL


# Routes that are not Stripe-only.


def test_api_paypal_checkout_refuses_a_disposable_email() -> None:
    """Refused even with the PayPal top-up guard (which also scores disposable
    owners of new workspaces) only logging."""
    settings = Settings(environment="test", paypal_topup_guard_mode="log")  # type: ignore[call-arg]
    app = create_app(settings, init_observability=False)
    with TestClient(app) as client:
        response = client.post(
            "/v1/billing/checkout",
            headers={"x-trustedrouter-user": "buyer@olipii.com"},
            json={"amount": 25, "payment_method": "paypal"},
        )
    assert response.status_code == 403, response.text
    assert response.json()["error"]["message"] == DISPOSABLE_EMAIL_BILLING_MESSAGE


def test_api_paypal_checkout_still_works_for_a_permanent_email() -> None:
    """Positive control: the same request for a permanent address reaches the
    PayPal mock in the test environment (the separate PayPal top-up guard is
    put in log mode so only this refusal is under test)."""
    settings = Settings(environment="test", paypal_topup_guard_mode="log")  # type: ignore[call-arg]
    app = create_app(settings, init_observability=False)
    with TestClient(app) as client:
        response = client.post(
            "/v1/billing/checkout",
            headers={"x-trustedrouter-user": "buyer@example.com"},
            json={"amount": 25, "payment_method": "paypal"},
        )
    assert response.status_code == 201, response.text
    assert response.json()["data"]["mode"] == "mock_paypal"
