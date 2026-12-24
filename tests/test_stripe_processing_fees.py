from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import pytest
import stripe
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.schemas import CheckoutRequest, X402FundingRequest
from trusted_router.services.checkout_fees import rail_processing_fee, stripe_max_credit_cents
from trusted_router.services.stripe_fees import stripe_processing_fee
from trusted_router.typed_balance import live_credit_summary


@pytest.mark.parametrize("amount", [
    "1e1000000", "-1e1000000", "NaN", "sNaN", "Infinity", "-Infinity",
    "9223372036854.775808", "10000.0000001",
])
def test_checkout_bad_amount_is_a_validation_error(client, user_headers, amount):
    response = client.post(
        "/v1/billing/checkout", headers=user_headers,
        json={"amount": amount, "payment_method": "card"},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"]


@pytest.mark.parametrize("schema", [CheckoutRequest, X402FundingRequest])
@pytest.mark.parametrize("amount", [
    "1e1000000", "NaN", "Infinity", "-Infinity",
])
def test_funding_schema_rejects_unrepresentable_amounts(schema, amount):
    with pytest.raises(ValidationError):
        schema(amount=amount)


@settings(max_examples=100, database=None)
@given(rate=st.integers(0, 9999), fixed=st.integers(0, 1000),
       floor=st.integers(0, 1000), cap=st.integers(0, 2000),
       multiplier=st.integers(10000, 30000))
def test_checkout_maximum_matches_configured_line_item_total(rate, fixed, floor, cap, multiplier):
    cfg = Settings(environment="test", stripe_card_fee_basis_points=rate,
                   stripe_card_fee_fixed_cents=fixed, checkout_card_fee_minimum_cents=floor,
                   stripe_ach_fee_basis_points=rate, stripe_ach_fee_max_cents=cap,
                   stripe_stablecoin_fee_basis_points=rate,
                   stripe_paypal_fee_multiplier_basis_points=multiplier)
    for rail in ("card", "ach", "stablecoin"):
        maximum = stripe_max_credit_cents(cfg, rail)
        if maximum:
            fee = rail_processing_fee(cfg, rail, maximum)
            assert sum(item["price_data"]["unit_amount"] * item["quantity"]
                       for item in fee.checkout_line_items()) <= 1_000_000
        assert rail_processing_fee(cfg, rail, maximum + 1).charge_amount_cents > 1_000_000


@pytest.mark.parametrize("method,maximum", [
    ("auto", "9570.76"), ("card", "9570.76"),
    ("ach", "9992.50"), ("bank", "9992.50"), ("us_bank_account", "9992.50"),
    ("stablecoin", "9776.66"), ("crypto", "9776.66"), ("usdc", "9776.66"),
])
def test_checkout_total_cap_and_exact_maximum(monkeypatch, user_headers, method, maximum):
    app = create_app(Settings(environment="test", stripe_secret_key="sk_test_bounds"),  # noqa: S106
                     init_observability=False)
    calls = []

    def create_session(**kwargs):
        calls.append(kwargs)
        return {"id": "cs_bounds", "url": "https://checkout.stripe.test/bounds"}

    monkeypatch.setattr(stripe.checkout.Session, "create", create_session)
    with TestClient(app) as local_client:
        for amount in ("10000", f"{(int(maximum.replace('.', '')) + 1) / 100:.2f}"):
            response = local_client.post("/v1/billing/checkout", headers=user_headers,
                                         json={"amount": amount, "payment_method": method})
            assert response.status_code == 400, response.text
            assert maximum in response.json()["error"]["message"].replace(",", "")
            assert not calls
        response = local_client.post("/v1/billing/checkout", headers=user_headers,
                                     json={"amount": maximum, "payment_method": method})
    assert response.status_code == 201, response.text
    assert len(calls) == 1
    total = sum(item["price_data"]["unit_amount"] * item["quantity"]
                for item in calls[0]["line_items"])
    assert total <= 1_000_000
    assert response.json()["data"]["total_microdollars"] == total * 10_000


@pytest.mark.parametrize("message,param,code,is_amount", [
    ("The Checkout Session's total amount due must be no more than $10,000.00 usd",
     None, None, True),
    ("Amount too large", "line_items[0][price_data][unit_amount]", "amount_too_large", True),
    ("Amount too small", "amount", "amount_too_small", True),
    ("No such customer", "customer", "resource_missing", False),
    ("Invalid currency", "line_items[0][price_data][currency]", None, False),
    ("Invalid API key", None, None, False),
])
def test_stripe_only_amount_errors_become_400(
    monkeypatch, user_headers, message, param, code, is_amount,
):
    app = create_app(Settings(environment="test", stripe_secret_key="sk_test_bounds"),  # noqa: S106
                     init_observability=False)

    def create_session(**kwargs):
        raise stripe.InvalidRequestError(message, param, code=code)

    monkeypatch.setattr(stripe.checkout.Session, "create", create_session)
    with TestClient(app, raise_server_exceptions=False) as local_client:
        response = local_client.post("/v1/billing/checkout", headers=user_headers,
                                     json={"amount": 25, "payment_method": "card"})
    assert response.status_code == (400 if is_amount else 500), response.text
    if is_amount:
        assert "amount" in response.json()["error"]["message"].lower()


def test_card_fee_grosses_up_principal_without_float_math() -> None:
    fee = stripe_processing_fee(
        credit_amount_cents=2_500,
        variable_basis_points=290,
        fixed_fee_cents=30,
    )

    assert fee.credit_amount_cents == 2_500
    assert fee.processing_fee_cents == 106
    assert fee.charge_amount_cents == 2_606
    assert fee.estimated_processor_cost_cents() <= fee.processing_fee_cents


def test_stablecoin_fee_grosses_up_principal_without_fixed_fee() -> None:
    fee = stripe_processing_fee(
        credit_amount_cents=2_500,
        variable_basis_points=150,
        fixed_fee_cents=0,
    )

    assert fee.processing_fee_cents == 39
    assert fee.charge_amount_cents == 2_539
    assert fee.estimated_processor_cost_cents() <= fee.processing_fee_cents


def test_card_purchase_fee_honors_eighty_cent_floor() -> None:
    fee = stripe_processing_fee(
        credit_amount_cents=300,
        variable_basis_points=290,
        fixed_fee_cents=30,
        minimum_fee_cents=80,
    )

    assert fee.credit_amount_cents == 300
    assert fee.processing_fee_cents == 80
    assert fee.charge_amount_cents == 380
    assert fee.estimated_processor_cost_cents() <= fee.processing_fee_cents
    assert fee.metadata(workspace_id="ws_test", payment_method="card")[
        "fee_minimum_cents"
    ] == "80"


def test_processing_fee_rejects_minimum_above_cap() -> None:
    with pytest.raises(ValueError, match="minimum_fee_cents cannot exceed"):
        stripe_processing_fee(
            credit_amount_cents=300,
            variable_basis_points=80,
            fixed_fee_cents=0,
            minimum_fee_cents=80,
            max_fee_cents=50,
        )


def test_ach_fee_is_integer_only_and_caps_at_five_dollars() -> None:
    small = stripe_processing_fee(
        credit_amount_cents=2_500,
        variable_basis_points=80,
        fixed_fee_cents=0,
        max_fee_cents=500,
    )
    large = stripe_processing_fee(
        credit_amount_cents=100_000,
        variable_basis_points=80,
        fixed_fee_cents=0,
        max_fee_cents=500,
    )

    assert small.processing_fee_cents == 21
    assert small.charge_amount_cents == 2_521
    assert small.estimated_processor_cost_cents() == 21
    assert large.processing_fee_cents == 500
    assert large.charge_amount_cents == 100_500
    assert large.estimated_processor_cost_cents() == 500


@given(
    credit_amount_cents=st.integers(min_value=1, max_value=1_000_000),
    variable_basis_points=st.integers(min_value=0, max_value=900),
    fixed_fee_cents=st.integers(min_value=0, max_value=100),
)
def test_processing_fee_is_minimal_and_always_preserves_principal(
    credit_amount_cents: int,
    variable_basis_points: int,
    fixed_fee_cents: int,
) -> None:
    fee = stripe_processing_fee(
        credit_amount_cents=credit_amount_cents,
        variable_basis_points=variable_basis_points,
        fixed_fee_cents=fixed_fee_cents,
    )

    net_cents = fee.charge_amount_cents - fee.estimated_processor_cost_cents()
    assert net_cents >= credit_amount_cents
    if fee.charge_amount_cents > credit_amount_cents:
        lower_charge = fee.charge_amount_cents - 1
        lower_cost = (
            lower_charge * variable_basis_points + 9_999
        ) // 10_000 + fixed_fee_cents
        assert lower_charge - lower_cost < credit_amount_cents


@given(
    credit_amount_cents=st.integers(min_value=1, max_value=1_000_000),
    variable_basis_points=st.integers(min_value=0, max_value=900),
    fixed_fee_cents=st.integers(min_value=0, max_value=100),
    minimum_fee_cents=st.integers(min_value=0, max_value=200),
)
def test_processing_fee_floor_is_exact_and_preserves_principal(
    credit_amount_cents: int,
    variable_basis_points: int,
    fixed_fee_cents: int,
    minimum_fee_cents: int,
) -> None:
    without_floor = stripe_processing_fee(
        credit_amount_cents=credit_amount_cents,
        variable_basis_points=variable_basis_points,
        fixed_fee_cents=fixed_fee_cents,
    )
    with_floor = stripe_processing_fee(
        credit_amount_cents=credit_amount_cents,
        variable_basis_points=variable_basis_points,
        fixed_fee_cents=fixed_fee_cents,
        minimum_fee_cents=minimum_fee_cents,
    )

    assert with_floor.processing_fee_cents == max(
        without_floor.processing_fee_cents,
        minimum_fee_cents,
    )
    assert with_floor.charge_amount_cents == (
        credit_amount_cents + with_floor.processing_fee_cents
    )
    assert with_floor.estimated_processor_cost_cents() <= with_floor.processing_fee_cents


def test_checkout_rejects_subcent_credit_amount() -> None:
    with pytest.raises(ValidationError, match="exactly representable in cents"):
        CheckoutRequest(amount="25.000001")


def test_card_checkout_uses_separate_credit_and_processing_fee_line_items(
    monkeypatch,
    user_headers: dict[str, str],
) -> None:
    app = create_app(
        Settings(environment="test", stripe_secret_key="sk_test_checkout"),  # noqa: S106
        init_observability=False,
    )
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_fee", "url": "https://checkout.stripe.test/fee"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create",
        create_session,
    )

    with TestClient(app) as local_client:
        response = local_client.post(
            "/v1/billing/checkout",
            headers=user_headers,
            json={"amount": 25, "payment_method": "auto"},
        )

    assert response.status_code == 201, response.text
    line_items = captured["line_items"]
    assert [item["price_data"]["product_data"]["name"] for item in line_items] == [
        "TrustedRouter credits",
        "Payment processing fee",
    ]
    assert [item["price_data"]["unit_amount"] for item in line_items] == [2_500, 159]
    assert captured["metadata"]["credit_amount_microdollars"] == "25000000"
    assert captured["metadata"]["processing_fee_cents"] == "159"
    assert captured["metadata"]["charge_amount_cents"] == "2659"
    assert captured["metadata"]["fee_multiplier_basis_points"] == "15000"
    assert captured["payment_intent_data"]["metadata"] == captured["metadata"]

    data = response.json()["data"]
    assert data["amount_microdollars"] == 25_000_000
    assert data["processing_fee_microdollars"] == 1_590_000
    assert data["total_microdollars"] == 26_590_000


def test_small_card_checkout_applies_fee_floor(
    monkeypatch,
    user_headers: dict[str, str],
) -> None:
    app = create_app(
        Settings(environment="test", stripe_secret_key="sk_test_floor"),  # noqa: S106
        init_observability=False,
    )
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_floor", "url": "https://checkout.stripe.test/floor"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create",
        create_session,
    )

    with TestClient(app) as local_client:
        response = local_client.post(
            "/v1/billing/checkout",
            headers=user_headers,
            json={"amount": 3, "payment_method": "card"},
        )

    assert response.status_code == 201, response.text
    assert [item["price_data"]["unit_amount"] for item in captured["line_items"]] == [
        300,
        120,
    ]
    assert captured["metadata"]["fee_minimum_cents"] == "80"
    assert response.json()["data"]["processing_fee_microdollars"] == 1_200_000


def test_small_stablecoin_checkout_keeps_lower_rail_fee(
    monkeypatch,
    user_headers: dict[str, str],
) -> None:
    app = create_app(
        Settings(environment="test", stripe_secret_key="sk_test_crypto_floor"),  # noqa: S106
        init_observability=False,
    )
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_crypto_floor", "url": "https://checkout.stripe.test/crypto"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create",
        create_session,
    )

    with TestClient(app) as local_client:
        response = local_client.post(
            "/v1/billing/checkout",
            headers=user_headers,
            json={"amount": 3, "payment_method": "stablecoin"},
        )

    assert response.status_code == 201, response.text
    assert [item["price_data"]["unit_amount"] for item in captured["line_items"]] == [
        300,
        8,
    ]
    assert captured["metadata"]["fee_minimum_cents"] == "0"


def test_explicit_card_checkout_saves_only_a_reusable_card(
    monkeypatch,
    user_headers: dict[str, str],
) -> None:
    app = create_app(
        Settings(environment="test", stripe_secret_key="sk_test_card_only"),  # noqa: S106
        init_observability=False,
    )
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_card_only", "url": "https://checkout.stripe.test/card"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create",
        create_session,
    )

    with TestClient(app) as local_client:
        response = local_client.post(
            "/v1/billing/checkout",
            headers=user_headers,
            json={"amount": 20, "payment_method": "card"},
        )

    assert response.status_code == 201, response.text
    assert captured["payment_method_types"] == ["card"]
    assert captured["payment_intent_data"]["setup_future_usage"] == "off_session"


def test_stablecoin_checkout_uses_stablecoin_fee_schedule(
    monkeypatch,
    user_headers: dict[str, str],
) -> None:
    app = create_app(
        Settings(environment="test", stripe_secret_key="sk_test_stablecoin"),  # noqa: S106
        init_observability=False,
    )
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_stablecoin_fee", "url": "https://checkout.stripe.test/stablecoin"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create",
        create_session,
    )

    with TestClient(app) as local_client:
        response = local_client.post(
            "/v1/billing/checkout",
            headers=user_headers,
            json={"amount": 25, "payment_method": "stablecoin"},
        )

    assert response.status_code == 201, response.text
    assert captured["payment_method_types"] == ["crypto"]
    assert [item["price_data"]["unit_amount"] for item in captured["line_items"]] == [
        2_500,
        59,
    ]
    assert captured["metadata"]["processing_fee_cents"] == "59"
    assert captured["payment_intent_data"]["metadata"] == captured["metadata"]
    assert response.json()["data"]["total_microdollars"] == 25_590_000


def test_ach_checkout_uses_bank_account_and_capped_fee_schedule(
    monkeypatch,
    user_headers: dict[str, str],
) -> None:
    app = create_app(
        Settings(environment="test", stripe_secret_key="sk_test_ach"),  # noqa: S106
        init_observability=False,
    )
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_ach", "url": "https://checkout.stripe.test/ach"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create",
        create_session,
    )

    with TestClient(app) as local_client:
        response = local_client.post(
            "/v1/billing/checkout",
            headers=user_headers,
            json={"amount": 25, "payment_method": "ach"},
        )

    assert response.status_code == 201, response.text
    assert captured["payment_method_types"] == ["us_bank_account"]
    assert captured["payment_method_options"] == {
        "us_bank_account": {"verification_method": "automatic"}
    }
    assert captured["customer_creation"] == "always"
    assert captured["payment_intent_data"] == {"metadata": captured["metadata"]}
    assert "setup_future_usage" not in captured["payment_intent_data"]
    assert [item["price_data"]["unit_amount"] for item in captured["line_items"]] == [
        2_500,
        32,
    ]
    assert captured["metadata"]["payment_method"] == "ach"
    assert captured["metadata"]["fee_max_cents"] == "500"
    assert response.json()["data"]["mode"] == "stripe_ach"
    assert response.json()["data"]["amount_microdollars"] == 25_000_000
    assert response.json()["data"]["processing_fee_microdollars"] == 320_000
    assert response.json()["data"]["total_microdollars"] == 25_320_000


def test_ach_checkout_reuses_existing_stripe_customer(
    monkeypatch,
    user_headers: dict[str, str],
) -> None:
    app = create_app(
        Settings(environment="test", stripe_secret_key="sk_test_ach"),  # noqa: S106
        init_observability=False,
    )
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_ach_existing", "url": "https://checkout.stripe.test/ach"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create",
        create_session,
    )

    with TestClient(app) as local_client:
        workspace_id = local_client.get(
            "/v1/workspaces", headers=user_headers
        ).json()["data"][0]["id"]
        from trusted_router.storage import STORE

        STORE.set_stripe_customer(
            workspace_id,
            customer_id="cus_existing",
            payment_method_id="pm_existing_card",
        )
        response = local_client.post(
            "/v1/billing/checkout",
            headers=user_headers,
            json={"amount": 1000, "payment_method": "bank"},
        )

    assert response.status_code == 201, response.text
    assert captured["customer"] == "cus_existing"
    assert "customer_creation" not in captured
    assert [item["price_data"]["unit_amount"] for item in captured["line_items"]] == [
        100_000,
        750,
    ]


def test_ach_checkout_completion_waits_for_async_success_and_credits_once(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    before = live_credit_summary(workspace_id)
    assert before is not None
    session = {
        "id": "cs_ach_delayed",
        "mode": "payment",
        "payment_intent": "pi_ach_delayed",
        "currency": "usd",
        "payment_status": "unpaid",
        "amount_total": 2_521,
        "customer": "cus_ach_new",
        "metadata": {
            "workspace_id": workspace_id,
            "payment_method": "ach",
            "credit_amount_microdollars": "25000000",
            "processing_fee_cents": "21",
            "charge_amount_cents": "2521",
            "fee_variable_basis_points": "80",
            "fee_fixed_cents": "0",
            "fee_max_cents": "500",
        },
    }

    pending = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_ach_completed",
            "type": "checkout.session.completed",
            "data": {"object": session},
        },
    )
    after_pending = live_credit_summary(workspace_id)
    assert pending.status_code == 200, pending.text
    assert pending.json()["data"]["payment_pending"] is True
    assert pending.json()["data"]["credited"] is False
    assert after_pending == before

    session["payment_status"] = "paid"
    first = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_ach_async_succeeded_1",
            "type": "checkout.session.async_payment_succeeded",
            "data": {"object": session},
        },
    )
    replay_with_distinct_event = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_ach_async_succeeded_2",
            "type": "checkout.session.async_payment_succeeded",
            "data": {"object": session},
        },
    )
    completed_after_success = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_ach_completed_paid",
            "type": "checkout.session.completed",
            "data": {"object": session},
        },
    )

    assert first.status_code == 200, first.text
    assert first.json()["data"]["credited"] is True
    assert replay_with_distinct_event.json()["data"]["credited"] is False
    assert completed_after_success.json()["data"]["credited"] is False
    after = live_credit_summary(workspace_id)
    assert after is not None
    assert after["total_credits"] - before["total_credits"] == 25_000_000


def test_ach_async_failure_never_credits_or_replaces_saved_card(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    from trusted_router.storage import STORE

    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    STORE.set_stripe_customer(
        workspace_id,
        customer_id="cus_saved_card",
        payment_method_id="pm_saved_card",
    )
    before = live_credit_summary(workspace_id)
    assert before is not None

    failed = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_ach_async_failed",
            "type": "checkout.session.async_payment_failed",
            "data": {
                "object": {
                    "id": "cs_ach_failed",
                    "mode": "payment",
                    "payment_intent": "pi_ach_failed",
                    "payment_status": "unpaid",
                    "amount_total": 2_521,
                    "customer": "cus_ach_other",
                    "metadata": {
                        "workspace_id": workspace_id,
                        "payment_method": "ach",
                    },
                }
            },
        },
    )
    payment_intent = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_ach_payment_intent_succeeded",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": "pi_ach_failed",
                    "customer": "cus_ach_other",
                    "payment_method": "pm_ach_other",
                    "metadata": {
                        "workspace_id": workspace_id,
                        "payment_method": "ach",
                    },
                }
            },
        },
    )

    assert failed.status_code == 200, failed.text
    assert failed.json()["data"]["payment_failed"] is True
    assert failed.json()["data"]["credited"] is False
    assert payment_intent.json()["data"]["ignored"] is True
    after = live_credit_summary(workspace_id)
    assert after == before
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert account.stripe_customer_id == "cus_saved_card"
    assert account.stripe_payment_method_id == "pm_saved_card"


@pytest.mark.parametrize("kind", [
    "checkout.session.completed", "checkout.session.async_payment_succeeded", "payment_intent.succeeded",
])
@pytest.mark.parametrize("currency", [None, "eur", "jpy"])
def test_stripe_requires_explicit_usd_before_credit(
    client: TestClient, user_headers: dict[str, str], kind: str, currency: str | None,
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    before = live_credit_summary(workspace_id)
    obj = {
        "id": "pi_currency", "mode": "payment", "payment_status": "paid", "amount": 1000,
        "amount_total": 1000, "metadata": {"workspace_id": workspace_id, "auto_refill": "true",
                                         "amount_microdollars": "10000000"},
    }
    if currency is not None:
        obj["currency"] = currency
    event = {"id": "evt_currency", "type": kind, "data": {"object": obj}}
    response = client.post("/v1/internal/stripe/webhook", json=event)
    assert response.status_code == 400
    assert "requires USD" in response.text
    assert live_credit_summary(workspace_id) == before


@pytest.mark.parametrize("fee_cents", [106, 159])
def test_checkout_webhook_credits_only_requested_principal_when_total_includes_fee(
    client: TestClient,
    user_headers: dict[str, str],
    fee_cents: int,
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    before = live_credit_summary(workspace_id)
    assert before is not None

    event = {
        "id": "evt_checkout_with_processing_fee",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "payment",
                "amount_total": 2_500 + fee_cents,
                "currency": "usd",
                "payment_intent": "pi_checkout_with_processing_fee",
                "payment_status": "paid",
                "customer": "cus_fee",
                "metadata": {
                    "workspace_id": workspace_id,
                    "credit_amount_microdollars": "25000000",
                    "processing_fee_cents": str(fee_cents),
                    "charge_amount_cents": str(2_500 + fee_cents),
                },
            }
        },
    }

    first = client.post("/v1/internal/stripe/webhook", json=event)
    second = client.post("/v1/internal/stripe/webhook", json=event)

    assert first.status_code == 200, first.text
    assert first.json()["data"]["credited"] is True
    assert first.json()["data"]["credited_microdollars"] == 25_000_000
    assert second.json()["data"]["credited"] is False
    after = live_credit_summary(workspace_id)
    assert after is not None
    assert after["total_credits"] - before["total_credits"] == 25_000_000


def test_checkout_webhook_rejects_principal_larger_than_total_charge(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    before = live_credit_summary(workspace_id)
    assert before is not None

    response = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_checkout_invalid_principal",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "mode": "payment",
                    "amount_total": 1_000,
                    "currency": "usd",
                    "payment_status": "paid",
                    "metadata": {
                        "workspace_id": workspace_id,
                        "credit_amount_microdollars": "11000000",
                    },
                }
            },
        },
    )

    assert response.status_code == 400
    after = live_credit_summary(workspace_id)
    assert after is not None
    assert after["total_credits"] == before["total_credits"]


@pytest.mark.parametrize("fee_cents", [91, 137])
def test_auto_refill_webhook_validates_charge_but_credits_only_principal(
    client: TestClient,
    user_headers: dict[str, str],
    fee_cents: int,
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    before = live_credit_summary(workspace_id)
    assert before is not None

    response = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_refill_with_processing_fee",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": "pi_refill_with_processing_fee",
                    "currency": "usd",
                    "amount": 2_000 + fee_cents,
                    "metadata": {
                        "workspace_id": workspace_id,
                        "payment_method": "card",
                        "auto_refill": "true",
                        "amount_microdollars": "20000000",
                        "credit_amount_microdollars": "20000000",
                        "processing_fee_cents": str(fee_cents),
                        "charge_amount_cents": str(2_000 + fee_cents),
                    },
                }
            },
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["credited"] is True
    after = live_credit_summary(workspace_id)
    assert after is not None
    assert after["total_credits"] - before["total_credits"] == 20_000_000


def test_auto_refill_webhook_rejects_fee_metadata_mismatch(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    before = live_credit_summary(workspace_id)
    assert before is not None

    response = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_refill_bad_processing_fee",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": "pi_refill_bad_processing_fee",
                    "currency": "usd",
                    "amount": 2_091,
                    "metadata": {
                        "workspace_id": workspace_id,
                        "payment_method": "card",
                        "auto_refill": "true",
                        "amount_microdollars": "20000000",
                        "credit_amount_microdollars": "20000000",
                        "processing_fee_cents": "90",
                        "charge_amount_cents": "2091",
                    },
                }
            },
        },
    )

    assert response.status_code == 400
    after = live_credit_summary(workspace_id)
    assert after is not None
    assert after["total_credits"] == before["total_credits"]


@pytest.mark.parametrize("path", ["/v1/billing/checkout", "/billing/checkout"])
@pytest.mark.parametrize("method,maximum,custom_maximum", [
    ("card", "9,570.76", "9,176.83"),
    ("ach", "9,992.50", "9,985.00"),
    ("stablecoin", "9,776.66", "9,563.08"),
])
@pytest.mark.parametrize("multiplier", [15000, 30000])
def test_checkout_above_principal_ceiling_reports_rail_maximum(
    monkeypatch, user_headers, path, method, maximum, custom_maximum, multiplier,
):
    def unexpected_stripe_call(**kwargs):
        pytest.fail("out-of-range checkout must not call Stripe")

    monkeypatch.setattr(stripe.checkout.Session, "create", unexpected_stripe_call)
    cfg = Settings(environment="test", stripe_secret_key="sk_test_bounds",  # noqa: S106
                   stripe_paypal_fee_multiplier_basis_points=multiplier)
    with TestClient(create_app(cfg, init_observability=False)) as local_client:
        response = local_client.post(path, headers=user_headers,
                                     json={"amount": "10000.01", "payment_method": method})
    assert response.status_code == 400, response.text
    maximum = maximum if multiplier == 15000 else custom_maximum
    assert f"${maximum}" in response.json()["error"]["message"]


@pytest.mark.parametrize("path", ["/v1/billing/checkout", "/billing/checkout"])
@pytest.mark.parametrize("amount", ["25.0000001", "0.9999999", 3.3000000000000003])
def test_checkout_submicro_precision_preserves_main_charge(monkeypatch, user_headers, path, amount):
    captured = {}

    def create_session(**kwargs):
        captured.update(kwargs)
        return {"id": "cs_precision", "url": "https://checkout.stripe.test/precision"}

    monkeypatch.setattr(stripe.checkout.Session, "create", create_session)
    cfg = Settings(environment="test", stripe_secret_key="sk_test_precision")  # noqa: S106
    with TestClient(create_app(cfg, init_observability=False)) as local_client:
        response = local_client.post(path, headers=user_headers,
                                     json={"amount": amount, "payment_method": "card"})
    assert response.status_code == 201, response.text
    # Frozen main conversion and the unchanged fee schedule determine the charge.
    cents = int((Decimal(str(amount)) * 100).to_integral_value(rounding=ROUND_HALF_UP))
    micros = int((Decimal(str(amount)) * 1_000_000).to_integral_value(rounding=ROUND_HALF_UP))
    expected_fee = rail_processing_fee(cfg, "card", cents)
    assert captured["line_items"] == expected_fee.checkout_line_items()
    assert response.json()["data"]["amount_microdollars"] == micros
    assert response.json()["data"]["total_microdollars"] == expected_fee.charge_amount_cents * 10_000


@pytest.mark.parametrize("method", ["paypal", "adyen"])
def test_non_stripe_checkout_keeps_principal_ceiling(method):
    assert CheckoutRequest(amount="10000.0000001", payment_method=method).amount == Decimal("10000.0000001")
    with pytest.raises(ValidationError, match="amount must be at most 10000"):
        CheckoutRequest(amount="10000.01", payment_method=method)
    if method == "paypal":
        with pytest.raises(ValidationError, match="PayPal checkout amount must be at least 20"):
            CheckoutRequest(amount="19.99", payment_method=method)
        assert CheckoutRequest(amount="20", payment_method=method).amount == 20
