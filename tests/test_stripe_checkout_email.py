"""Stripe calls must never turn a bad account email into a 500.

Every Stripe call that carries a user email goes through two service
functions: ``create_checkout_session`` (``customer_email``; reached from
``/v1/billing/checkout``, ``/auth/fund`` and ``/console/credits/checkout``) and
``create_payment_method_session`` (``stripe.Customer.create`` with ``email``;
reached from ``/v1/billing/payment-methods/setup`` and
``/console/credits/payment-methods/add``). Each route has its own tests below.

Three layers. An account whose email is at a disposable domain is refused
billing with a 403 before Stripe is called at all, on every route, saved
Stripe customer or not. Otherwise, a stored email that is not one bare
addr-spec (the SES verification route's validator) is left out, so Stripe
Checkout asks the payer for an address, exactly as it does for an account with
no email, and a usable address is sent unchanged. The backstop maps Stripe's
own refusal of the email we sent to 400. Every other ``InvalidRequestError``
keeps raising, so customer, currency, URL and configuration errors still
surface as 500s instead of being blamed on the user.

The Stripe side is a fake HTTP client under the real stripe-python request
path, so the request body is what would go on the wire and every error is the
exception stripe-python itself builds from Stripe's JSON error body.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import stripe
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.services.stripe_billing import (
    INVALID_CHECKOUT_EMAIL_MESSAGE,
    _stripe_prefill_email,
)
from trusted_router.signup_gate import (
    CHECKOUT_GUARD_DISPOSABLE_EMAIL,
    DISPOSABLE_EMAIL_BILLING_MESSAGE,
    LOCAL_DISPOSABLE_EMAIL_DOMAINS,
)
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
DISPOSABLE_DOMAIN = sorted(LOCAL_DISPOSABLE_EMAIL_DOMAINS)[0]
DISPOSABLE_ADDRESSES = [f"buyer@{DISPOSABLE_DOMAIN}", f"buyer@inbox.{DISPOSABLE_DOMAIN}"]
# A domain from the vendored upstream list, not only the local additions.
VENDORED_DISPOSABLE_ADDRESS = "buyer@mailinator.com"
SESSION_URL = "https://checkout.stripe.test/cs_test_email"


def stripe_error_body(message: str, param: str | None, code: str | None) -> dict[str, Any]:
    """A Stripe v1 API error body.

    Fields per https://docs.stripe.com/api/errors (type, code, param, message,
    doc_url). ``email_invalid`` is the code https://docs.stripe.com/error-codes
    lists for a badly formed address, and ``param`` names the request field
    Stripe refused. stripe-python (15.5.1, ``_APIRequestor.specific_v1_api_error``)
    turns a 400 with this body into ``InvalidRequestError(message, param, code)``.
    """
    error: dict[str, Any] = {"type": "invalid_request_error", "message": message}
    if param is not None:
        error["param"] = param
    if code is not None:
        error["code"] = code
        error["doc_url"] = f"https://stripe.com/docs/error-codes/{code.replace('_', '-')}"
    return {"error": error}


def email_rejection(address: str, param: str | None, code: str | None = "email_invalid") -> dict[str, Any]:
    # Message text as the production event showed it ("Invalid email address:
    # <...>"), with an example address.
    return stripe_error_body(f"Invalid email address: <{address}>", param, code)


class FakeStripeHTTP(stripe.HTTPClient):
    """Answers stripe-python's requests by path and records each form body."""

    name = "fake-stripe-http"

    def __init__(self) -> None:
        super().__init__()
        self.responses: dict[str, tuple[int, dict[str, Any]]] = {
            "/v1/checkout/sessions": (
                200,
                {"id": "cs_test_email", "object": "checkout.session", "url": SESSION_URL},
            ),
            "/v1/customers": (200, {"id": "cus_test_email", "object": "customer"}),
        }
        self.requests: list[tuple[str, dict[str, list[str]]]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Any,
        post_data: Any = None,
        *,
        _usage: Any = None,
    ) -> tuple[str, int, dict[str, str]]:
        path = urlsplit(url).path
        self.requests.append((path, parse_qs(post_data or "")))
        status, body = self.responses[path]
        return json.dumps(body), status, {"request-id": "req_test_email"}

    def sent(self, path: str) -> dict[str, list[str]]:
        bodies = [body for sent_path, body in self.requests if sent_path == path]
        assert bodies, f"no request to {path}"
        return bodies[-1]


@pytest.fixture
def stripe_http(monkeypatch: pytest.MonkeyPatch) -> FakeStripeHTTP:
    fake = FakeStripeHTTP()
    monkeypatch.setattr(stripe, "default_http_client", fake)
    return fake


def _stripe_app() -> Any:
    return create_app(Settings(**STRIPE_SETTINGS), init_observability=False)


def _checkout(client: TestClient, email: str, **body: Any) -> Any:
    return client.post(
        "/v1/billing/checkout",
        headers={"x-trustedrouter-user": email},
        json={"amount": 25, "payment_method": "card", **body},
    )


def _payment_method_setup(client: TestClient, email: str) -> Any:
    return client.post(
        "/v1/billing/payment-methods/setup",
        headers={"x-trustedrouter-user": email},
    )


def _save_stripe_customer(client: TestClient, email: str, customer_id: str) -> None:
    workspaces = client.get("/v1/workspaces", headers={"x-trustedrouter-user": email})
    assert workspaces.status_code == 200, workspaces.text
    STORE.set_stripe_customer(
        workspaces.json()["data"][0]["id"],
        customer_id=customer_id,
        payment_method_id="pm_saved_card",
    )


def _assert_disposable_refusal(response: Any, stripe_http: FakeStripeHTTP) -> None:
    assert response.status_code == 403, response.text
    error = response.json()["error"]
    assert error["message"] == DISPOSABLE_EMAIL_BILLING_MESSAGE
    assert error["checkout_guard"] == CHECKOUT_GUARD_DISPOSABLE_EMAIL
    assert stripe_http.requests == []


def _assert_clean_email_refusal(response: Any, address: str) -> None:
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == INVALID_CHECKOUT_EMAIL_MESSAGE
    assert address not in response.text


# The prefill filter.


@pytest.mark.parametrize(
    "email", ["buyer@example.com", "Buyer.Name+topup@example.com", *DISPOSABLE_ADDRESSES]
)
def test_usable_email_is_prefilled_unchanged(email):
    assert _stripe_prefill_email(email) == email


@pytest.mark.parametrize("email", [None, "", *INVALID_ADDRESSES])
def test_unusable_email_is_not_prefilled(email):
    assert _stripe_prefill_email(email) is None


# POST /v1/billing/checkout


def test_checkout_sends_a_usable_email_unchanged(stripe_http):
    with TestClient(_stripe_app()) as client:
        response = _checkout(client, "buyer+topup@example.com")
    assert response.status_code == 201, response.text
    sent = stripe_http.sent("/v1/checkout/sessions")
    assert sent["customer_email"] == ["buyer+topup@example.com"]
    assert sent["customer_creation"] == ["always"]


@pytest.mark.parametrize("email", [*DISPOSABLE_ADDRESSES, VENDORED_DISPOSABLE_ADDRESS])
@pytest.mark.parametrize("payment_method", ["card", "ach", "stablecoin"])
def test_checkout_refuses_a_disposable_email_before_stripe(stripe_http, email, payment_method):
    """Billing is refused outright; no Checkout Session or Customer is created."""
    with TestClient(_stripe_app()) as client:
        response = _checkout(client, email, payment_method=payment_method)
    _assert_disposable_refusal(response, stripe_http)


def test_checkout_refuses_a_disposable_email_with_a_saved_customer(stripe_http):
    """A saved Stripe customer sends no email, but the account is still refused."""
    with TestClient(_stripe_app()) as client:
        _save_stripe_customer(client, VENDORED_DISPOSABLE_ADDRESS, "cus_saved")
        response = _checkout(client, VENDORED_DISPOSABLE_ADDRESS)
    _assert_disposable_refusal(response, stripe_http)


def test_checkout_by_api_key_refuses_a_disposable_creator(stripe_http):
    """A management key is judged by its creator's email, as Stripe prefill is."""
    with TestClient(_stripe_app()) as client:
        user = STORE.ensure_user(VENDORED_DISPOSABLE_ADDRESS, trial_credit_microdollars=0)
        workspace = STORE.list_workspaces_for_user(user.id)[0]
        raw_key, _ = STORE.create_api_key(
            workspace_id=workspace.id, name="mgmt", creator_user_id=user.id, management=True,
        )
        response = client.post(
            "/v1/billing/checkout",
            headers={"authorization": f"Bearer {raw_key}"},
            json={"amount": 25, "payment_method": "card"},
        )
    _assert_disposable_refusal(response, stripe_http)


def test_checkout_by_api_key_sends_a_permanent_creator_email(stripe_http):
    with TestClient(_stripe_app()) as client:
        user = STORE.ensure_user("buyer+key@example.com", trial_credit_microdollars=0)
        workspace = STORE.list_workspaces_for_user(user.id)[0]
        raw_key, _ = STORE.create_api_key(
            workspace_id=workspace.id, name="mgmt", creator_user_id=user.id, management=True,
        )
        response = client.post(
            "/v1/billing/checkout",
            headers={"authorization": f"Bearer {raw_key}"},
            json={"amount": 25, "payment_method": "card"},
        )
    assert response.status_code == 201, response.text
    assert stripe_http.sent("/v1/checkout/sessions")["customer_email"] == ["buyer+key@example.com"]


@pytest.mark.parametrize("email", INVALID_ADDRESSES)
def test_checkout_leaves_out_an_unusable_email(stripe_http, email):
    with TestClient(_stripe_app()) as client:
        response = _checkout(client, email)
    assert response.status_code == 201, response.text
    assert response.json()["data"]["url"] == SESSION_URL
    sent = stripe_http.sent("/v1/checkout/sessions")
    assert "customer_email" not in sent
    assert sent["customer_creation"] == ["always"]


def test_stablecoin_checkout_sends_a_usable_email_unchanged(stripe_http):
    with TestClient(_stripe_app()) as client:
        response = _checkout(client, "buyer+usdc@example.com", payment_method="stablecoin")
    assert response.status_code == 201, response.text
    assert stripe_http.sent("/v1/checkout/sessions")["customer_email"] == ["buyer+usdc@example.com"]


def test_stablecoin_checkout_leaves_out_an_unusable_email(stripe_http):
    with TestClient(_stripe_app()) as client:
        response = _checkout(client, INVALID_ADDRESSES[1], payment_method="stablecoin")
    assert response.status_code == 201, response.text
    assert "customer_email" not in stripe_http.sent("/v1/checkout/sessions")


def test_saved_customer_sends_no_email(stripe_http):
    with TestClient(_stripe_app()) as client:
        _save_stripe_customer(client, "<saved@example.com>", "cus_saved")
        response = _checkout(client, "<saved@example.com>")
    assert response.status_code == 201, response.text
    sent = stripe_http.sent("/v1/checkout/sessions")
    assert sent["customer"] == ["cus_saved"]
    assert "customer_email" not in sent


@pytest.mark.parametrize("param,code", [
    ("customer_email", "email_invalid"),
    ("customer_email", None),
    (None, "email_invalid"),
    (None, None),
])
def test_checkout_maps_stripe_email_rejection_to_400(stripe_http, param, code):
    address = "buyer@example.com"
    stripe_http.responses["/v1/checkout/sessions"] = (400, email_rejection(address, param, code))
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        response = _checkout(client, address)
    assert stripe_http.sent("/v1/checkout/sessions")["customer_email"] == [address]
    _assert_clean_email_refusal(response, address)


@pytest.mark.parametrize("message,param,code", [
    ("No such customer: 'cus_gone'", "customer", "resource_missing"),
    ("Invalid currency: usdx", "line_items[0][price_data][currency]", None),
    ("Not a valid URL", "success_url", "url_invalid"),
    ("Your account cannot currently make live charges.", None, None),
])
def test_checkout_configuration_errors_still_500(stripe_http, message, param, code):
    stripe_http.responses["/v1/checkout/sessions"] = (400, stripe_error_body(message, param, code))
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        response = _checkout(client, "buyer@example.com")
    assert response.status_code == 500, response.text


@pytest.mark.parametrize("message,param,code", [
    # Our email field, but a configuration code, not a refusal of the address.
    ("Received unknown parameter: customer_email", "customer_email", "parameter_unknown"),
    # The refusal message, but about a field we did not send.
    ("Invalid email address: <x>", "payment_intent_data[receipt_email]", None),
    # Matches only as a prefix, never mid-message.
    ("Cannot use an invalid email address here", None, None),
    # The refusal message with some other code and no param is not ours.
    ("Invalid email address: <x>", None, "parameter_invalid_string"),
])
def test_checkout_errors_that_are_not_our_email_refused_still_500(stripe_http, message, param, code):
    stripe_http.responses["/v1/checkout/sessions"] = (400, stripe_error_body(message, param, code))
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        response = _checkout(client, "buyer@example.com")
    assert stripe_http.sent("/v1/checkout/sessions")["customer_email"] == ["buyer@example.com"]
    assert response.status_code == 500, response.text


def test_email_message_without_customer_email_sent_still_500(stripe_http):
    """The message fallback only applies when we sent customer_email."""
    stripe_http.responses["/v1/checkout/sessions"] = (
        400, stripe_error_body("Invalid email address: <x>", None, None),
    )
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        _save_stripe_customer(client, "buyer@example.com", "cus_existing")
        response = _checkout(client, "buyer@example.com")
    assert "customer_email" not in stripe_http.sent("/v1/checkout/sessions")
    assert response.status_code == 500, response.text


# POST /v1/billing/payment-methods/setup (stripe.Customer.create)


def test_payment_method_setup_sends_a_usable_email_unchanged(stripe_http):
    with TestClient(_stripe_app()) as client:
        response = _payment_method_setup(client, "buyer+card@example.com")
    assert response.status_code == 201, response.text
    assert stripe_http.sent("/v1/customers")["email"] == ["buyer+card@example.com"]
    assert stripe_http.sent("/v1/checkout/sessions")["customer"] == ["cus_test_email"]


@pytest.mark.parametrize("email", [*DISPOSABLE_ADDRESSES, VENDORED_DISPOSABLE_ADDRESS])
def test_payment_method_setup_refuses_a_disposable_email_before_stripe(stripe_http, email):
    with TestClient(_stripe_app()) as client:
        response = _payment_method_setup(client, email)
    _assert_disposable_refusal(response, stripe_http)


def test_payment_method_setup_refuses_a_disposable_email_with_a_saved_customer(stripe_http):
    with TestClient(_stripe_app()) as client:
        _save_stripe_customer(client, VENDORED_DISPOSABLE_ADDRESS, "cus_saved")
        response = _payment_method_setup(client, VENDORED_DISPOSABLE_ADDRESS)
    _assert_disposable_refusal(response, stripe_http)


@pytest.mark.parametrize("email", ["<buyer@example.com>", INVALID_ADDRESSES[2]])
def test_payment_method_setup_leaves_out_an_unusable_email(stripe_http, email):
    with TestClient(_stripe_app()) as client:
        response = _payment_method_setup(client, email)
    assert response.status_code == 201, response.text
    assert "email" not in stripe_http.sent("/v1/customers")


@pytest.mark.parametrize("param,code", [
    ("email", "email_invalid"),
    ("email", None),
    (None, "email_invalid"),
    (None, None),
])
def test_payment_method_setup_maps_stripe_email_rejection_to_400(stripe_http, param, code):
    address = "buyer@example.com"
    stripe_http.responses["/v1/customers"] = (400, email_rejection(address, param, code))
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        response = _payment_method_setup(client, address)
    assert stripe_http.sent("/v1/customers")["email"] == [address]
    _assert_clean_email_refusal(response, address)


@pytest.mark.parametrize("message,param,code", [
    ("Invalid string", "metadata[workspace_id]", None),
    ("No such tax rate: 'txr_gone'", "tax_rate", "resource_missing"),
    ("Received unknown parameter: email", "email", "parameter_unknown"),
])
def test_payment_method_setup_configuration_error_still_500(stripe_http, message, param, code):
    stripe_http.responses["/v1/customers"] = (400, stripe_error_body(message, param, code))
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        response = _payment_method_setup(client, "buyer@example.com")
    assert response.status_code == 500, response.text


# POST /auth/fund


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


def _fund(client: TestClient, email: str) -> Any:
    _signed_in(client, email)
    client.app.state.settings.stripe_secret_key = "sk_test_oauth_email"  # noqa: S105
    return client.post(
        "/auth/fund",
        data={"consent": _consent(client), "fund_amount": "20"},
        follow_redirects=False,
    )


def test_oauth_fund_sends_a_usable_email_unchanged(client: TestClient, stripe_http) -> None:
    response = _fund(client, "buyer+fund@example.com")
    assert response.status_code == 303, response.text
    assert response.headers["location"] == SESSION_URL
    assert stripe_http.sent("/v1/checkout/sessions")["customer_email"] == ["buyer+fund@example.com"]


@pytest.mark.parametrize("email", [DISPOSABLE_ADDRESSES[0], VENDORED_DISPOSABLE_ADDRESS])
def test_oauth_fund_refuses_a_disposable_email_before_stripe(
    client: TestClient, stripe_http, email
) -> None:
    _assert_disposable_refusal(_fund(client, email), stripe_http)


@pytest.mark.parametrize("email", ["<buyer@example.com>", INVALID_ADDRESSES[2]])
def test_oauth_fund_leaves_out_an_unusable_email(client: TestClient, stripe_http, email) -> None:
    response = _fund(client, email)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == SESSION_URL
    assert "customer_email" not in stripe_http.sent("/v1/checkout/sessions")


def test_oauth_fund_maps_stripe_email_rejection_to_400(client: TestClient, stripe_http) -> None:
    address = "buyer@example.com"
    stripe_http.responses["/v1/checkout/sessions"] = (
        400, email_rejection(address, "customer_email"),
    )
    _assert_clean_email_refusal(_fund(client, address), address)


def test_oauth_fund_configuration_error_still_500(test_settings: Settings, stripe_http) -> None:
    stripe_http.responses["/v1/checkout/sessions"] = (
        400, stripe_error_body("Not a valid URL", "success_url", "url_invalid"),
    )
    with TestClient(
        create_app(test_settings, init_observability=False), raise_server_exceptions=False
    ) as client:
        response = _fund(client, "buyer@example.com")
    assert response.status_code == 500, response.text


# Console forms: POST /console/credits/checkout and /console/credits/payment-methods/add


def _console_post(path: str, email: str, data: dict[str, str] | None = None) -> Any:
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        _signed_in(client, email)
        return client.post(path, headers={"Origin": "http://testserver"}, data=data or {}, follow_redirects=False)


def _console_checkout(email: str) -> Any:
    return _console_post(
        "/console/credits/checkout", email, {"amount": "25", "payment_method": "card"}
    )


def _console_add_card(email: str) -> Any:
    return _console_post("/console/credits/payment-methods/add", email)


def test_console_checkout_sends_a_usable_email_unchanged(stripe_http) -> None:
    response = _console_checkout("buyer+console@example.com")
    assert response.status_code == 303, response.text
    assert response.headers["location"] == SESSION_URL
    sent = stripe_http.sent("/v1/checkout/sessions")
    assert sent["customer_email"] == ["buyer+console@example.com"]


@pytest.mark.parametrize("payment_method", ["card", "ach", "stablecoin", "paypal"])
def test_console_checkout_refuses_a_disposable_email_before_stripe(
    stripe_http, payment_method
) -> None:
    with TestClient(_stripe_app(), raise_server_exceptions=False) as client:
        _signed_in(client, VENDORED_DISPOSABLE_ADDRESS)
        response = client.post(
            "/console/credits/checkout",
            headers={"Origin": "http://testserver"},
            data={"amount": "25", "payment_method": payment_method},
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
        assert response.headers["location"] == (
            f"/console/credits?error={CHECKOUT_GUARD_DISPOSABLE_EMAIL}"
        )
        page = client.get(response.headers["location"])
    assert stripe_http.requests == []
    assert page.status_code == 200, page.text
    assert DISPOSABLE_EMAIL_BILLING_MESSAGE in page.text


@pytest.mark.parametrize("email", ["<buyer@example.com>", INVALID_ADDRESSES[2]])
def test_console_checkout_leaves_out_an_unusable_email(stripe_http, email) -> None:
    response = _console_checkout(email)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == SESSION_URL
    assert "customer_email" not in stripe_http.sent("/v1/checkout/sessions")


def test_console_checkout_maps_stripe_email_rejection_to_400(stripe_http) -> None:
    address = "buyer@example.com"
    stripe_http.responses["/v1/checkout/sessions"] = (
        400, email_rejection(address, "customer_email"),
    )
    _assert_clean_email_refusal(_console_checkout(address), address)


def test_console_checkout_configuration_error_still_500(stripe_http) -> None:
    stripe_http.responses["/v1/checkout/sessions"] = (
        400, stripe_error_body("No such customer: 'cus_gone'", "customer", "resource_missing"),
    )
    assert _console_checkout("buyer@example.com").status_code == 500


def test_console_add_card_sends_a_usable_email_unchanged(stripe_http) -> None:
    response = _console_add_card("buyer+addcard@example.com")
    assert response.status_code == 303, response.text
    assert response.headers["location"] == SESSION_URL
    assert stripe_http.sent("/v1/customers")["email"] == ["buyer+addcard@example.com"]


def test_console_add_card_refuses_a_disposable_email_before_stripe(stripe_http) -> None:
    response = _console_add_card(VENDORED_DISPOSABLE_ADDRESS)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == (
        f"/console/credits?error={CHECKOUT_GUARD_DISPOSABLE_EMAIL}"
    )
    assert stripe_http.requests == []


@pytest.mark.parametrize("email", ["<buyer@example.com>", INVALID_ADDRESSES[2]])
def test_console_add_card_leaves_out_an_unusable_email(stripe_http, email) -> None:
    response = _console_add_card(email)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == SESSION_URL
    assert "email" not in stripe_http.sent("/v1/customers")


def test_console_add_card_stripe_email_rejection_is_handled(stripe_http) -> None:
    """The console form turns the 400 into its existing payment-method notice."""
    stripe_http.responses["/v1/customers"] = (400, email_rejection("buyer@example.com", "email"))
    response = _console_add_card("buyer@example.com")
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/console/credits?error=payment_method_unavailable"


def test_console_add_card_configuration_error_still_500(stripe_http) -> None:
    stripe_http.responses["/v1/customers"] = (
        400, stripe_error_body("Invalid string", "metadata[workspace_id]", None),
    )
    assert _console_add_card("buyer@example.com").status_code == 500
