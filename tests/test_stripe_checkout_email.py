"""Stripe checkout must answer 4xx, not 500, for an email Stripe refuses.

Two layers: addresses that are obviously not a single bare addr-spec are
refused before Stripe is called (same validator as the SES verification
route), and a Stripe ``InvalidRequestError`` about the ``customer_email`` we
sent is mapped to 400 as a backstop. Every other ``InvalidRequestError`` keeps
raising, so customer, currency, URL and configuration errors still surface as
500s instead of being blamed on the user.
"""

from __future__ import annotations

import base64
import hashlib
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.services.stripe_billing import INVALID_CHECKOUT_EMAIL_MESSAGE
from trusted_router.storage import STORE

STRIPE_SETTINGS = {"environment": "test", "stripe_secret_key": "sk_test_email"}  # noqa: S105

INVALID_ADDRESSES = [
    "<buyer@example.com>",
    "Buyer <buyer@example.com>",
    "buyer@example.com, other@example.com",
    '"quoted"@example.com',
    "buyer @example.com",
    "buyer@",
    "buyer@example.invalid",
]


def _stripe_app() -> Any:
    return create_app(Settings(**STRIPE_SETTINGS), init_observability=False)


def _checkout(client: TestClient, email: str, **body: Any) -> Any:
    return client.post(
        "/v1/billing/checkout",
        headers={"x-trustedrouter-user": email},
        json={"amount": 25, "payment_method": "card", **body},
    )


def _save_stripe_customer(client: TestClient, email: str, customer_id: str) -> None:
    workspaces = client.get("/v1/workspaces", headers={"x-trustedrouter-user": email})
    assert workspaces.status_code == 200, workspaces.text
    STORE.set_stripe_customer(
        workspaces.json()["data"][0]["id"],
        customer_id=customer_id,
        payment_method_id="pm_saved_card",
    )


@pytest.mark.parametrize("email", INVALID_ADDRESSES)
def test_invalid_customer_email_is_refused_before_stripe(monkeypatch, email):
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(stripe.checkout.Session, "create", lambda **kw: calls.append(kw))
    with TestClient(_stripe_app()) as client:
        response = _checkout(client, email)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == INVALID_CHECKOUT_EMAIL_MESSAGE
    assert not calls


def test_invalid_email_is_not_checked_when_it_is_not_sent(monkeypatch):
    """A saved Stripe customer means no customer_email is sent, so no refusal."""
    email = "<saved@example.com>"
    calls: list[dict[str, Any]] = []

    def create_session(**kwargs: Any) -> dict[str, str]:
        calls.append(kwargs)
        return {"id": "cs_saved", "url": "https://checkout.stripe.test/saved"}

    monkeypatch.setattr(stripe.checkout.Session, "create", create_session)
    with TestClient(_stripe_app()) as client:
        _save_stripe_customer(client, email, "cus_saved")
        response = _checkout(client, email)
    assert response.status_code == 201, response.text
    assert calls[-1]["customer"] == "cus_saved"
    assert "customer_email" not in calls[-1]


@pytest.mark.parametrize("message,param,code", [
    ("Invalid email address: buyer@example.com", "customer_email", "email_invalid"),
    ("Invalid email address: buyer@example.com", "customer_email", None),
    ("Invalid email address: buyer@example.com", None, "email_invalid"),
    ("Invalid email address: buyer@example.com", None, None),
])
def test_stripe_customer_email_rejection_becomes_400(monkeypatch, message, param, code):
    def create_session(**kwargs: Any) -> dict[str, str]:
        assert kwargs["customer_email"] == "buyer@example.com"
        raise stripe.InvalidRequestError(message, param, code=code)

    monkeypatch.setattr(stripe.checkout.Session, "create", create_session)
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        response = _checkout(client, "buyer@example.com")
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == INVALID_CHECKOUT_EMAIL_MESSAGE


@pytest.mark.parametrize("message,param,code", [
    ("No such customer", "customer", "resource_missing"),
    ("Invalid currency", "line_items[0][price_data][currency]", None),
    ("Invalid URL", "success_url", "url_invalid"),
    ("Invalid API key", None, None),
])
def test_unrelated_stripe_errors_still_500(monkeypatch, message, param, code):
    def create_session(**kwargs: Any) -> dict[str, str]:
        raise stripe.InvalidRequestError(message, param, code=code)

    monkeypatch.setattr(stripe.checkout.Session, "create", create_session)
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        response = _checkout(client, "buyer@example.com")
    assert response.status_code == 500, response.text


def test_email_message_without_customer_email_sent_still_500(monkeypatch):
    """The message fallback only applies when we sent customer_email."""
    def create_session(**kwargs: Any) -> dict[str, str]:
        assert "customer_email" not in kwargs
        raise stripe.InvalidRequestError("Invalid email address: x", None)

    monkeypatch.setattr(stripe.checkout.Session, "create", create_session)
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        _save_stripe_customer(client, "buyer@example.com", "cus_existing")
        response = _checkout(client, "buyer@example.com")
    assert response.status_code == 500, response.text


def _consent(client: TestClient) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(b"a" * 48).digest()).rstrip(b"=").decode()
    page = client.get("/auth", params={
        "callback_url": "https://app.example.com/callback",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    assert page.status_code == 200, page.text
    return page.text.split('name="consent" value="', 1)[1].split('"', 1)[0]


def _signed_in(client: TestClient, email: str) -> None:
    user = STORE.ensure_user(email, trial_credit_microdollars=0)
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id, provider="google", label=email, ttl_seconds=3600, state="active",
    )
    client.cookies.set("tr_session", raw_session)


def test_oauth_fund_with_invalid_email_is_400_not_500(client: TestClient) -> None:
    _signed_in(client, "<buyer@example.com>")
    client.app.state.settings.stripe_secret_key = "sk_test_oauth_email"  # noqa: S105
    with patch(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create",
        side_effect=AssertionError("Stripe must not be called"),
    ):
        response = client.post(
            "/auth/fund",
            data={"consent": _consent(client), "fund_amount": "20"},
            follow_redirects=False,
        )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == INVALID_CHECKOUT_EMAIL_MESSAGE


def test_oauth_fund_maps_stripe_email_rejection_to_400(client: TestClient) -> None:
    _signed_in(client, "buyer@example.com")
    client.app.state.settings.stripe_secret_key = "sk_test_oauth_email"  # noqa: S105
    with patch(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create",
        side_effect=stripe.InvalidRequestError("Invalid email address: buyer@example.com", None),
    ):
        response = client.post(
            "/auth/fund",
            data={"consent": _consent(client), "fund_amount": "20"},
            follow_redirects=False,
        )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == INVALID_CHECKOUT_EMAIL_MESSAGE


def _payment_method_setup(client: TestClient, email: str) -> Any:
    return client.post(
        "/v1/billing/payment-methods/setup",
        headers={"x-trustedrouter-user": email},
    )


@pytest.mark.parametrize("email", INVALID_ADDRESSES)
def test_payment_method_setup_refuses_invalid_email_before_stripe(monkeypatch, email):
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(stripe.Customer, "create", lambda **kw: calls.append(kw))
    monkeypatch.setattr(stripe.checkout.Session, "create", lambda **kw: calls.append(kw))
    with TestClient(_stripe_app()) as client:
        response = _payment_method_setup(client, email)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == INVALID_CHECKOUT_EMAIL_MESSAGE
    assert not calls


@pytest.mark.parametrize(
    ("param", "code"),
    [("email", None), (None, "email_invalid"), (None, None)],
)
def test_payment_method_setup_maps_stripe_email_rejection_to_400(monkeypatch, param, code):
    def create_customer(**kwargs: Any) -> Any:
        raise stripe.InvalidRequestError("Invalid email address: buyer@example.com", param, code=code)

    monkeypatch.setattr(stripe.Customer, "create", create_customer)
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        response = _payment_method_setup(client, "buyer@example.com")
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == INVALID_CHECKOUT_EMAIL_MESSAGE


def test_payment_method_setup_keeps_unrelated_customer_errors_as_500(monkeypatch):
    def create_customer(**kwargs: Any) -> Any:
        raise stripe.InvalidRequestError("No such tax rate", "tax_rate")

    monkeypatch.setattr(stripe.Customer, "create", create_customer)
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        response = _payment_method_setup(client, "buyer@example.com")
    assert response.status_code == 500, response.text
