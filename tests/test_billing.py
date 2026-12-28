from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.pricing import (
    SIGNED_RECEIPT_TOTAL_FEE_BASIS_POINTS,
    signed_receipt_price_microdollars,
)
from trusted_router.security import lookup_hash_api_key
from trusted_router.storage import STORE
from trusted_router.typed_balance import live_credit_summary


def _credit_summary(workspace_id: str) -> dict[str, int]:
    summary = live_credit_summary(workspace_id)
    assert summary is not None
    return summary


def test_stripe_event_idempotency(user_headers: dict[str, str], client) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    before = STORE.credit_money[workspace_id].total_credits_microdollars
    assert STORE.credit_workspace_once(workspace_id, 5_000_000, "evt_1") is True
    assert STORE.credit_workspace_once(workspace_id, 5_000_000, "evt_1") is False
    assert STORE.credit_money[workspace_id].total_credits_microdollars == before + 5_000_000


def test_stripe_webhook_route_is_idempotent(user_headers: dict[str, str], client) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    before = STORE.credit_money[workspace_id].total_credits_microdollars
    event = {
        "id": "evt_checkout_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "amount_total": 1200,
                "currency": "usd",
                "payment_intent": "pi_checkout_1",
                "payment_status": "paid",
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }
    first = client.post("/v1/internal/stripe/webhook", json=event)
    second = client.post("/v1/internal/stripe/webhook", json=event)
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["data"]["credited"] is True
    assert second.json()["data"]["credited"] is False
    assert STORE.credit_money[workspace_id].total_credits_microdollars == before + 12_000_000


def test_billing_checkout_and_portal_mock_without_stripe_secret(
    user_headers: dict[str, str], client
) -> None:
    checkout = client.post(
        "/v1/billing/checkout",
        headers=user_headers,
        json={"amount": 25},
    )
    assert checkout.status_code == 201, checkout.text
    checkout_data = checkout.json()["data"]
    assert checkout_data["mode"] == "mock"
    assert checkout_data["amount"] == 25
    assert checkout_data["url"].endswith("/billing/mock-checkout")

    portal = client.post("/v1/billing/portal", headers=user_headers, json={})
    assert portal.status_code == 200
    assert portal.json()["data"]["mode"] == "mock"

    setup = client.post("/v1/billing/payment-methods/setup", headers=user_headers)
    assert setup.status_code == 201, setup.text
    setup_data = setup.json()["data"]
    assert setup_data["mode"] == "mock_setup"
    workspace_id = setup_data["workspace_id"]
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert account.stripe_customer_id
    assert account.stripe_payment_method_id


def test_payment_method_setup_uses_stripe_setup_mode(
    monkeypatch, user_headers: dict[str, str]
) -> None:
    app = create_app(Settings(environment="test", stripe_secret_key="sk_test_setup"))  # noqa: S106
    captured: dict[str, Any] = {}
    created_customer: dict[str, Any] = {}

    def create_customer(**kwargs: Any) -> dict[str, str]:
        created_customer.update(kwargs)
        return {"id": "cus_setup_created"}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_setup", "url": "https://checkout.stripe.test/setup"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.Customer.create", create_customer
    )
    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create", create_session
    )

    with TestClient(app) as local_client:
        setup = local_client.post("/v1/billing/payment-methods/setup", headers=user_headers)

    assert setup.status_code == 201, setup.text
    assert setup.json()["data"]["url"] == "https://checkout.stripe.test/setup"
    assert setup.json()["data"]["mode"] == "stripe_setup"
    assert captured["mode"] == "setup"
    assert captured["payment_method_types"] == ["card"]
    assert captured["customer"] == "cus_setup_created"
    assert "customer_email" not in captured
    assert created_customer["metadata"]["workspace_id"] == setup.json()["data"]["workspace_id"]
    assert created_customer["metadata"]["purpose"] == "payment_method_setup"
    assert (
        captured["setup_intent_data"]["metadata"]["workspace_id"]
        == setup.json()["data"]["workspace_id"]
    )
    assert captured["metadata"]["purpose"] == "payment_method_setup"


def test_setup_intent_succeeded_webhook_saves_payment_method(
    user_headers: dict[str, str], client
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    event = {
        "id": "evt_setup_intent_1",
        "type": "setup_intent.succeeded",
        "data": {
            "object": {
                "customer": "cus_setup_123",
                "payment_method": "pm_setup_456",
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }

    resp = client.post("/v1/internal/stripe/webhook", json=event)

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["setup_saved"] is True
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert account.stripe_customer_id == "cus_setup_123"
    assert account.stripe_payment_method_id == "pm_setup_456"


def test_setup_checkout_completed_marks_customer_pending_without_granting_trial(
    user_headers: dict[str, str], client
) -> None:
    """A successful Stripe Checkout in `mode=setup` (saved-card capture
    with no charge) can arrive before `setup_intent.succeeded`. The setup
    intent is the event that proves the reusable payment method exists.
    Checkout completion alone may know the customer but must not grant
    starter credit or mark the card saved."""
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    STORE.credit_money[workspace_id].total_credits_microdollars = 0
    event = {
        "id": "evt_checkout_setup_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "setup",
                "customer": "cus_checkout_setup",
                "amount_total": 0,
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }

    resp = client.post("/v1/internal/stripe/webhook", json=event)

    assert resp.status_code == 200, resp.text
    body = resp.json()["data"]
    assert body["setup_pending"] is True
    assert body["trial_credit_granted_microdollars"] == 0
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert _credit_summary(workspace_id)["total_credits"] == 0
    assert account.stripe_customer_id == "cus_checkout_setup"
    assert account.stripe_payment_method_id is None


def test_setup_intent_without_customer_does_not_grant_trial_or_save_method(
    user_headers: dict[str, str], client
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    STORE.credit_money[workspace_id].total_credits_microdollars = 0
    STORE.credits[workspace_id].stripe_customer_id = None
    STORE.credits[workspace_id].stripe_payment_method_id = None
    event = {
        "id": "evt_setup_intent_missing_customer",
        "type": "setup_intent.succeeded",
        "data": {
            "object": {
                "customer": None,
                "payment_method": "pm_missing_customer",
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }

    resp = client.post("/v1/internal/stripe/webhook", json=event)

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["ignored"] is True
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert _credit_summary(workspace_id)["total_credits"] == 0
    assert account.stripe_customer_id is None
    assert account.stripe_payment_method_id is None


def test_setup_intent_never_grants_starter_credit(user_headers: dict[str, str], client) -> None:
    """Attaching a card saves it but cannot repeat account starter credit."""
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    STORE.credit_money[workspace_id].total_credits_microdollars = 0
    event = {
        "id": "evt_setup_intent_no_trial",
        "type": "setup_intent.succeeded",
        "data": {
            "object": {
                "customer": "cus_no_trial",
                "payment_method": "pm_no_trial",
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }

    resp = client.post("/v1/internal/stripe/webhook", json=event)

    assert resp.status_code == 200, resp.text
    body = resp.json()["data"]
    assert body["setup_saved"] is True
    assert body["trial_credit_granted_microdollars"] == 0
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert _credit_summary(workspace_id)["total_credits"] == 0
    assert account.stripe_payment_method_id == "pm_no_trial"


def test_setup_intent_does_not_reapply_configured_signup_credit(
    user_headers: dict[str, str], client, monkeypatch
) -> None:
    """The signup amount is irrelevant after account creation."""
    monkeypatch.setattr(client.app.state.settings, "signup_trial_credit_microdollars", 5_000_000)
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    STORE.credit_money[workspace_id].total_credits_microdollars = 0
    event = {
        "id": "evt_setup_intent_enabled_trial",
        "type": "setup_intent.succeeded",
        "data": {
            "object": {
                "customer": "cus_enabled_trial",
                "payment_method": "pm_enabled_trial",
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }

    resp = client.post("/v1/internal/stripe/webhook", json=event)

    assert resp.status_code == 200, resp.text
    body = resp.json()["data"]
    assert body["trial_credit_granted_microdollars"] == 0
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert _credit_summary(workspace_id)["total_credits"] == 0


def test_payment_intent_succeeded_from_checkout_saves_payment_method_without_crediting(
    user_headers: dict[str, str], client
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    before = STORE.get_credit_account(workspace_id)
    assert before is not None
    before_total = _credit_summary(workspace_id)["total_credits"]
    event = {
        "id": "evt_payment_intent_checkout_pm",
        "type": "payment_intent.succeeded",
        "data": {
            "object": {
                "customer": "cus_checkout_pm",
                "payment_method": "pm_checkout_saved",
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }

    resp = client.post("/v1/internal/stripe/webhook", json=event)

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["payment_method_saved"] is True
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert _credit_summary(workspace_id)["total_credits"] == before_total
    assert account.stripe_customer_id == "cus_checkout_pm"
    assert account.stripe_payment_method_id == "pm_checkout_saved"


def test_billing_portal_uses_saved_customer_without_client_echo(
    monkeypatch, user_headers: dict[str, str]
) -> None:
    app = create_app(Settings(environment="test", stripe_secret_key="sk_test_portal"))  # noqa: S106
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"url": "https://billing.stripe.test/portal"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.billing_portal.Session.create",
        create_session,
    )

    with TestClient(app) as local_client:
        workspace_id = local_client.get("/v1/workspaces", headers=user_headers).json()["data"][0][
            "id"
        ]
        STORE.set_stripe_customer(
            workspace_id,
            customer_id="cus_saved_portal",
            payment_method_id="pm_saved_portal",
        )
        portal = local_client.post(
            "/v1/billing/portal",
            headers=user_headers,
            json={"customer_id": "cus_attacker_supplied"},
        )

    assert portal.status_code == 200, portal.text
    assert portal.json()["data"]["url"] == "https://billing.stripe.test/portal"
    assert portal.json()["data"]["mode"] == "stripe"
    assert captured["customer"] == "cus_saved_portal"


def test_billing_portal_rejects_client_supplied_customer_without_saved_customer(
    user_headers: dict[str, str],
) -> None:
    app = create_app(Settings(environment="test", stripe_secret_key="sk_test_portal"))  # noqa: S106

    with TestClient(app) as local_client:
        portal = local_client.post(
            "/v1/billing/portal",
            headers=user_headers,
            json={"customer_id": "cus_attacker_supplied"},
        )

    assert portal.status_code == 400
    assert portal.json()["error"]["type"] == "bad_request"


def test_billing_checkout_validates_amount_and_workspace(
    user_headers: dict[str, str], client
) -> None:
    too_small = client.post("/v1/billing/checkout", headers=user_headers, json={"amount": 0})
    assert too_small.status_code == 400
    assert too_small.json()["error"]["type"] == "bad_request"

    too_large = client.post("/v1/billing/checkout", headers=user_headers, json={"amount": 10001})
    assert too_large.status_code == 400
    assert too_large.json()["error"]["type"] == "bad_request"

    missing_workspace = client.post(
        "/v1/billing/checkout",
        headers=user_headers,
        json={"workspace_id": "missing", "amount": 25},
    )
    assert missing_workspace.status_code == 403
    assert missing_workspace.json()["error"]["type"] == "forbidden"


def test_concurrent_reservations_do_not_overspend(user_headers: dict[str, str], client) -> None:
    key = client.post("/v1/keys", headers=user_headers, json={"name": "reserve"}).json()["data"]
    workspace_id = key["workspace_id"]
    STORE.credit_money[workspace_id].total_credits_microdollars = 1_000_000
    STORE.credit_money[workspace_id].total_usage_microdollars = 0
    STORE.credit_money[workspace_id].reserved_microdollars = 0

    def reserve_once() -> bool:
        try:
            STORE.reserve(workspace_id, key["hash"], 600_000)
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: reserve_once(), range(4)))
    assert results.count(True) == 1
    assert STORE.credit_money[workspace_id].reserved_microdollars == 600_000


def test_internal_gateway_authorize_and_settle_records_metadata(
    user_headers: dict[str, str],
    client,
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "gateway"}).json()
    key_hash = created["data"]["hash"]
    workspace_id = created["data"]["workspace_id"]

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 20,
            "max_output_tokens": 4,
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    assert auth_data["usage_type"] == "Credits"
    assert auth_data["credit_reservation_id"]
    assert auth_data["content_storage_enabled"] is False
    assert STORE.credit_money[workspace_id].reserved_microdollars > 0

    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth_data["authorization_id"],
            "actual_input_tokens": 20,
            "actual_output_tokens": 2,
            "request_id": "gw-req-1",
            "finish_reason": "stop",
            "app": "attested-gateway-test",
            "elapsed_seconds": 0.5,
        },
    )
    assert settle.status_code == 200, settle.text
    generation_id = settle.json()["data"]["generation_id"]
    assert generation_id in STORE.generation_store.generations
    generation = STORE.generation_store.generations[generation_id]
    assert generation.request_id == "gw-req-1"
    assert generation.app == "attested-gateway-test"
    assert STORE.credit_money[workspace_id].reserved_microdollars == 0
    assert (
        STORE.credit_money[workspace_id].total_usage_microdollars
        == generation.total_cost_microdollars
    )

    repeat = client.post(
        "/v1/internal/gateway/settle",
        json={"authorization_id": auth_data["authorization_id"]},
    )
    assert repeat.status_code == 200
    assert repeat.json()["data"]["already_settled"] is True
    assert repeat.json()["data"]["generation_id"] == generation_id


def test_signed_receipt_uses_twelve_percent_total_fee_and_settles_once(
    user_headers: dict[str, str],
    client,
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "receipt fee"}).json()
    key_hash = created["data"]["hash"]
    workspace_id = created["data"]["workspace_id"]
    common = {
        "api_key_hash": key_hash,
        "model": "anthropic/claude-opus-4.7",
        "estimated_input_tokens": 20,
        "max_output_tokens": 4,
        "provider": {"only": ["anthropic"], "allow_fallbacks": False},
    }

    standard = client.post(
        "/v1/internal/gateway/authorize",
        json={**common, "idempotency_key": "receipt-fee-standard"},
    )
    receipt = client.post(
        "/v1/internal/gateway/authorize",
        json={
            **common,
            "idempotency_key": "receipt-fee-signed",
            "inference_receipt": True,
        },
    )
    assert standard.status_code == 200, standard.text
    assert receipt.status_code == 200, receipt.text
    standard_auth = standard.json()["data"]
    receipt_auth = receipt.json()["data"]
    assert standard_auth["receipt_fee_basis_points"] == 0
    assert receipt_auth["receipt_fee_basis_points"] == SIGNED_RECEIPT_TOTAL_FEE_BASIS_POINTS
    assert receipt_auth["estimated_cost_microdollars"] == signed_receipt_price_microdollars(
        standard_auth["estimated_cost_microdollars"]
    )

    def settle(authorization_id: str, request_id: str) -> Any:
        return client.post(
            "/v1/internal/gateway/settle",
            json={
                "authorization_id": authorization_id,
                "actual_input_tokens": 20,
                "actual_output_tokens": 2,
                "request_id": request_id,
                "elapsed_seconds": 0.5,
            },
        )

    standard_settle = settle(standard_auth["authorization_id"], "receipt-fee-standard")
    receipt_settle = settle(receipt_auth["authorization_id"], "receipt-fee-signed")
    assert standard_settle.status_code == 200, standard_settle.text
    assert receipt_settle.status_code == 200, receipt_settle.text
    standard_cost = standard_settle.json()["data"]["cost_microdollars"]
    receipt_cost = receipt_settle.json()["data"]["cost_microdollars"]
    assert receipt_cost == signed_receipt_price_microdollars(standard_cost)

    usage_after_first_settle = STORE.credit_money[workspace_id].total_usage_microdollars
    replay = settle(receipt_auth["authorization_id"], "receipt-fee-signed")
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["already_settled"] is True
    assert STORE.credit_money[workspace_id].total_usage_microdollars == usage_after_first_settle


def test_receipt_opt_in_is_part_of_authorization_idempotency_fingerprint(
    user_headers: dict[str, str],
    client,
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "receipt idem"}).json()
    body = {
        "api_key_hash": created["data"]["hash"],
        "model": "anthropic/claude-haiku-4.5",
        "estimated_input_tokens": 1,
        "max_output_tokens": 1,
        "idempotency_key": "receipt-fee-idempotency",
    }
    first = client.post("/v1/internal/gateway/authorize", json=body)
    changed = client.post(
        "/v1/internal/gateway/authorize", json={**body, "inference_receipt": True}
    )
    assert first.status_code == 200, first.text
    assert changed.status_code == 409, changed.text


def test_settlement_over_reservation_emits_bounded_billing_warning(
    user_headers: dict[str, str],
    client,
    caplog: pytest.LogCaptureFixture,
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "overrun"}).json()
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": created["data"]["hash"],
            "model": "anthropic/claude-haiku-4.5",
            "estimated_input_tokens": 1,
            "max_output_tokens": 1,
        },
    )
    assert authorize.status_code == 200, authorize.text
    authorization_id = authorize.json()["data"]["authorization_id"]

    with caplog.at_level(
        "WARNING",
        logger="trusted_router.routes.internal.gateway",
    ):
        settle = client.post(
            "/v1/internal/gateway/settle",
            json={
                "authorization_id": authorization_id,
                "actual_input_tokens": 1,
                "actual_output_tokens": 1_000,
                "request_id": "settlement-overrun",
                "elapsed_seconds": 0.5,
            },
        )

    assert settle.status_code == 200, settle.text
    record = next(
        record
        for record in caplog.records
        if record.msg == "billing.settlement_exceeded_reservation"
    )
    context = record.__dict__
    assert context["authorization_id"] == authorization_id
    assert context["actual_microdollars"] > context["estimated_microdollars"]
    assert context["overrun_microdollars"] == (
        context["actual_microdollars"] - context["estimated_microdollars"]
    )
    assert context["output_tokens"] == 1_000


@pytest.mark.parametrize(
    "route_type",
    (
        "responses.web_search.planner",
        "chat.completions.web_search.planner",
        "messages",
    ),
)
def test_web_search_additional_cost_is_reserved_and_settled_exactly_once(
    user_headers: dict[str, str],
    client,
    route_type: str,
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "web search"}).json()
    key_hash = created["data"]["hash"]
    workspace_id = created["data"]["workspace_id"]
    reserve_microdollars = 300_000
    actual_search_microdollars = 7_000

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 20,
            "max_output_tokens": 4,
            "route_type": route_type,
            "additional_cost_reservation_microdollars": reserve_microdollars,
            "idempotency_key": f"web-search-cost-once:{route_type}",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    authorization = STORE.get_gateway_authorization(auth_data["authorization_id"])
    assert authorization is not None
    assert authorization.additional_cost_reservation_microdollars == reserve_microdollars
    assert auth_data["additional_cost_reservation_microdollars"] == reserve_microdollars
    assert auth_data["estimated_cost_microdollars"] == authorization.estimated_microdollars
    assert (
        STORE.credit_money[workspace_id].reserved_microdollars
        == authorization.estimated_microdollars
    )
    assert all(route["usage_type"] == "Credits" for route in auth_data["route_candidates"])

    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth_data["authorization_id"],
            "actual_input_tokens": 20,
            "actual_output_tokens": 2,
            "request_id": f"web-search-cost-once:{route_type}",
            "route_type": route_type,
            "additional_cost_microdollars": actual_search_microdollars,
            "elapsed_seconds": 0.5,
        },
    )
    assert settle.status_code == 200, settle.text
    settled_cost = settle.json()["data"]["cost_microdollars"]
    generation = STORE.generation_store.generations[settle.json()["data"]["generation_id"]]
    assert settled_cost == generation.total_cost_microdollars
    assert settled_cost >= actual_search_microdollars
    assert STORE.credit_money[workspace_id].reserved_microdollars == 0
    assert STORE.credit_money[workspace_id].total_usage_microdollars == settled_cost

    replay = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth_data["authorization_id"],
            "actual_input_tokens": 20,
            "actual_output_tokens": 2,
            "route_type": route_type,
            "additional_cost_microdollars": actual_search_microdollars,
        },
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["already_settled"] is True
    assert STORE.credit_money[workspace_id].total_usage_microdollars == settled_cost


@pytest.mark.parametrize("route_type", ("responses.web_search.planner", "messages"))
def test_web_search_additional_cost_fails_closed_outside_authorized_bound(
    user_headers: dict[str, str],
    client,
    route_type: str,
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "bounded search"}).json()
    key_hash = created["data"]["hash"]

    wrong_route = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 20,
            "max_output_tokens": 4,
            "route_type": "chat.completions",
            "additional_cost_reservation_microdollars": 10_000,
        },
    )
    assert wrong_route.status_code == 400, wrong_route.text

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 20,
            "max_output_tokens": 4,
            "route_type": route_type,
            "additional_cost_reservation_microdollars": 10_000,
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_id = authorize.json()["data"]["authorization_id"]
    over_settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth_id,
            "actual_input_tokens": 20,
            "actual_output_tokens": 2,
            "route_type": route_type,
            "additional_cost_microdollars": 10_001,
        },
    )
    assert over_settle.status_code == 400, over_settle.text
    authorization = STORE.get_gateway_authorization(auth_id)
    assert authorization is not None and authorization.settled is False
    assert not STORE.generation_store.generations


@pytest.mark.parametrize("route_type", ("responses.web_search.planner", "messages"))
@pytest.mark.parametrize(
    "provider",
    (
        {"data_collection": "deny"},
        {"jurisdiction": "eu"},
    ),
)
def test_web_search_additional_cost_rejects_private_provider_filters(
    user_headers: dict[str, str],
    client,
    provider: dict[str, str],
    route_type: str,
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "private search"}).json()
    response = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": created["data"]["hash"],
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 20,
            "max_output_tokens": 4,
            "route_type": route_type,
            "additional_cost_reservation_microdollars": 100_000,
            "provider": provider,
        },
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == (
        "web_search is not available for this privacy tier"
    )


@pytest.mark.parametrize("retried_at", ["/v1/internal/gateway/authorize", "/internal/gateway/authorize"])
def test_internal_gateway_authorize_replays_same_idempotency_key_once(
    user_headers: dict[str, str],
    client,
    retried_at: str,
) -> None:
    """At either path: the enclave retries at the other one (around_nodes.go)."""
    created = client.post("/v1/keys", headers=user_headers, json={"name": "gateway"}).json()
    key_hash = created["data"]["hash"]
    workspace_id = created["data"]["workspace_id"]
    body = {
        "api_key_hash": key_hash,
        "model": "anthropic/claude-opus-4.7",
        "estimated_input_tokens": 20,
        "max_output_tokens": 4,
    }

    first = client.post(
        "/v1/internal/gateway/authorize",
        headers={"idempotency-key": "idem-gateway-1"},
        json=body,
    )
    assert first.status_code == 200, first.text
    first_data = first.json()["data"]
    first_reserved = STORE.credit_money[workspace_id].reserved_microdollars

    repeat = client.post(
        retried_at,
        headers={"idempotency-key": "idem-gateway-1"},
        json=body,
    )
    assert repeat.status_code == 200, repeat.text
    repeat_data = repeat.json()["data"]
    assert repeat_data["authorization_id"] == first_data["authorization_id"]
    assert repeat_data["credit_reservation_id"] == first_data["credit_reservation_id"]
    assert repeat_data["idempotent_replay"] is True
    assert STORE.credit_money[workspace_id].reserved_microdollars == first_reserved


def test_internal_gateway_authorize_rejects_idempotency_key_body_mismatch(
    user_headers: dict[str, str],
    client,
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "gateway"}).json()
    key_hash = created["data"]["hash"]
    body = {
        "api_key_hash": key_hash,
        "model": "anthropic/claude-opus-4.7",
        "estimated_input_tokens": 20,
        "max_output_tokens": 4,
    }
    first = client.post(
        "/v1/internal/gateway/authorize",
        headers={"idempotency-key": "idem-gateway-conflict"},
        json=body,
    )
    assert first.status_code == 200, first.text

    conflict = client.post(
        "/v1/internal/gateway/authorize",
        headers={"idempotency-key": "idem-gateway-conflict"},
        json={**body, "max_output_tokens": 8},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["type"] == "conflict"


def test_internal_gateway_byok_uses_configured_secret_ref_and_refunds_key_limit(
    user_headers: dict[str, str],
    client,
) -> None:
    # BYOK rides the Anthropic Haiku vehicle (tests/catalog_vehicles.py).
    byok = client.put(
        "/v1/byok/providers/anthropic",
        headers=user_headers,
        json={"api_key": "synthetic-billing-byok-key", "key_hint": "****9999"},
    )
    assert byok.status_code == 201
    created = client.post(
        "/v1/keys",
        headers=user_headers,
        json={"name": "gateway byok", "limit": 0.01, "include_byok_in_limit": True},
    ).json()
    key_hash = created["data"]["hash"]

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "anthropic/claude-haiku-4.5",
            "provider": {"usage": "byok"},
            "estimated_input_tokens": 20,
            "max_output_tokens": 4,
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    assert auth_data["usage_type"] == "BYOK"
    assert auth_data["byok_secret_ref"].startswith("byok://")
    assert auth_data["byok_encrypted_secret"]
    assert auth_data["byok_key_hint"] == "****9999"
    assert STORE.api_keys.keys[key_hash].reserved_microdollars > 0

    refund = client.post(
        "/v1/internal/gateway/refund",
        json={"authorization_id": auth_data["authorization_id"]},
    )
    assert refund.status_code == 200
    assert STORE.api_keys.keys[key_hash].reserved_microdollars == 0
    assert STORE.api_keys.keys[key_hash].byok_usage_microdollars == 0


def test_internal_gateway_byok_returns_envelope_for_uploaded_raw_key(
    user_headers: dict[str, str],
    client,
    test_settings,
) -> None:
    from trusted_router.byok_crypto import decrypt_byok_secret
    from trusted_router.storage_models import EncryptedSecretEnvelope

    raw_key = "sk-ant-live-user-owned-key-9999"
    byok = client.put(
        "/v1/byok/providers/anthropic",
        headers=user_headers,
        json={"api_key": raw_key},
    )
    assert byok.status_code == 201, byok.text
    created = client.post(
        "/v1/keys",
        headers=user_headers,
        json={"name": "gateway encrypted byok", "limit": 0.01, "include_byok_in_limit": True},
    ).json()

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": created["data"]["hash"],
            "model": "anthropic/claude-haiku-4.5",
            "provider": {"usage": "byok"},
            "estimated_input_tokens": 20,
            "max_output_tokens": 4,
        },
    )

    assert authorize.status_code == 200, authorize.text
    data = authorize.json()["data"]
    assert data["usage_type"] == "BYOK"
    assert data["byok_secret_ref"].startswith("byok://")
    assert data["byok_key_hint"] == "sk-ant...9999"
    assert data["byok_cache_key"].startswith("byokcache:v1:")
    assert data["byok_encrypted_secret"]["algorithm"].startswith("TR-BYOK-ENVELOPE")
    assert data["byok_encrypted_secret"]["ciphertext"]
    assert data["route_candidates"][0]["byok_cache_key"] == data["byok_cache_key"]
    assert raw_key not in str(data)
    assert (
        decrypt_byok_secret(
            EncryptedSecretEnvelope(**data["byok_encrypted_secret"]),
            test_settings,
            workspace_id=data["workspace_id"],
            provider="anthropic",
        )
        == raw_key
    )


def test_internal_gateway_byok_cache_key_changes_on_rotation(
    user_headers: dict[str, str],
    client,
) -> None:
    first_key = "sk-ant-live-user-owned-key-1111"
    rotated_key = "sk-ant-live-user-owned-key-2222"
    assert (
        client.put(
            "/v1/byok/providers/anthropic",
            headers=user_headers,
            json={"api_key": first_key},
        ).status_code
        == 201
    )
    created = client.post(
        "/v1/keys",
        headers=user_headers,
        json={"name": "gateway byok rotation", "limit": 0.02, "include_byok_in_limit": True},
    ).json()

    def authorize_cache_key() -> str:
        resp = client.post(
            "/v1/internal/gateway/authorize",
            json={
                "api_key_hash": created["data"]["hash"],
                "model": "anthropic/claude-haiku-4.5",
                "provider": {"usage": "byok"},
                "estimated_input_tokens": 1,
                "max_output_tokens": 1,
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["byok_cache_key"].startswith("byokcache:v1:")
        assert rotated_key not in str(data)
        assert first_key not in str(data)
        return data["byok_cache_key"]

    first_cache_key = authorize_cache_key()
    assert (
        client.put(
            "/v1/byok/providers/anthropic",
            headers=user_headers,
            json={"api_key": rotated_key},
        ).status_code
        == 200
    )

    assert authorize_cache_key() != first_cache_key
    assert client.delete("/v1/byok/providers/anthropic", headers=user_headers).status_code == 200
    deleted = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": created["data"]["hash"],
            "model": "anthropic/claude-haiku-4.5",
            "provider": {"usage": "byok"},
            "estimated_input_tokens": 1,
            "max_output_tokens": 1,
        },
    )
    assert deleted.status_code == 400
    assert deleted.json()["error"]["type"] == "provider_not_supported"


def test_internal_gateway_authorizes_by_lookup_hash_without_raw_key(
    user_headers: dict[str, str],
    client,
) -> None:
    created = client.post(
        "/v1/keys",
        headers=user_headers,
        json={"name": "gateway lookup"},
    ).json()
    raw_key = created["key"]

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_lookup_hash": lookup_hash_api_key(raw_key),
            "model": "openai/gpt-5.5",
            "estimated_input_tokens": 1,
            "max_output_tokens": 1,
        },
    )

    assert authorize.status_code == 200, authorize.text
    data = authorize.json()["data"]
    assert data["api_key_hash"] == created["data"]["hash"]
    assert raw_key not in str(data)


def test_internal_gateway_rejects_disabled_key(user_headers: dict[str, str], client) -> None:
    created = client.post(
        "/v1/keys", headers=user_headers, json={"name": "disabled gateway"}
    ).json()
    key_hash = created["data"]["hash"]
    assert (
        client.patch(
            f"/v1/keys/{key_hash}", headers=user_headers, json={"disabled": True}
        ).status_code
        == 200
    )

    resp = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "openai/gpt-5.5",
            "estimated_input_tokens": 1,
            "max_output_tokens": 1,
        },
    )
    assert resp.status_code == 401
    assert (
        resp.json()["error"]["type"] == "invalid_api_key"
    )  # the enclave negative-cache wire contract


def test_stripe_webhook_handles_stripe_object_from_construct_event(
    user_headers: dict[str, str], client, monkeypatch
) -> None:
    """REGRESSION: 2026-05-23/24 production outage where the live Stripe SDK's
    `stripe.Webhook.construct_event` returned a `stripe.Event` (StripeObject
    subclass) instead of a dict, and newer Stripe SDK versions removed the
    `.get()` method from StripeObject. The handler's first line after
    signature verification was `event.get("id")` — that AttributeError
    bubbled all the way up to 500 BEFORE any credit_workspace_once call,
    so Stripe payments stopped crediting workspaces. Gabriella's $5+$2
    and the post-rotation $1 chain-test both blew up here.

    This test reproduces the exact scenario: stripe_webhook_secret IS set
    (so the verify-signature branch runs), and `construct_event` is
    monkeypatched to return a StripeObject. If we use dict semantics
    (.get with defaults, nested dict access) directly on a StripeObject,
    the handler crashes. The fix is to call `.to_dict_recursive()` once
    and operate on the resulting dict.
    """
    from trusted_router.routes.internal import webhook as webhook_module

    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    before = STORE.credit_money[workspace_id].total_credits_microdollars

    # Build a real stripe.Event so we exercise the actual StripeObject code
    # path that bit us in prod (rather than a fake "dict-without-.get"
    # which wouldn't catch the SDK's exact failure mode).
    import stripe

    event_payload = {
        "id": "evt_stripeobj_regression_1",
        "object": "event",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_test_1",
                "object": "checkout.session",
                "amount_total": 100,  # $1.00 == 100_000 microdollars
                "currency": "usd",
                "payment_intent": "pi_stripeobj_regression_1",
                "customer": "cus_regression",
                "mode": "payment",
                "payment_status": "paid",
                "status": "complete",
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }

    # `stripe.Event.construct_from` builds a real StripeObject from a dict
    # — exactly what Webhook.construct_event would return after signature
    # verification in production. This is the type that broke .get().
    real_stripe_object = stripe.Event.construct_from(event_payload, "sk_test_dummy")
    # Sanity-check that the StripeObject we built reproduces the prod
    # crash mode if used dict-style without conversion.
    assert not hasattr(real_stripe_object, "get") or callable(
        getattr(real_stripe_object, "get", None)
    ), "stripe.Event shape changed; rewrite this test"

    def fake_construct_event(raw, sig, secret):  # type: ignore[no-untyped-def]
        return real_stripe_object

    monkeypatch.setattr(webhook_module.stripe.Webhook, "construct_event", fake_construct_event)

    # Force the signature-verify branch by setting a webhook secret on the
    # already-running test app's settings. The handler reads
    # settings.stripe_webhook_secret each call so this takes effect
    # immediately without rebuilding the app.
    test_settings = client.app.state.settings
    monkeypatch.setattr(test_settings, "stripe_webhook_secret", "whsec_test_dummy")

    resp = client.post(
        "/v1/internal/stripe/webhook",
        content=b'{"signed":"payload"}',
        headers={
            "stripe-signature": "t=1,v1=irrelevant_because_monkeypatched",
            "content-type": "application/json",
        },
    )
    assert resp.status_code == 200, (
        f"webhook handler crashed handling a real StripeObject; "
        f"this is the prod 500 regression: {resp.text}"
    )
    body = resp.json()["data"]
    assert body["credited"] is True, body
    assert body["event_id"] == "evt_stripeobj_regression_1"
    # Verify the credit actually landed — the whole point of fixing this is
    # that real Stripe payments grant credit again.
    after = STORE.credit_money[workspace_id].total_credits_microdollars
    assert after - before == 100 * 10000, f"expected +$1.00 in microdollars, got {after - before}"


def test_list_workspace_payments_returns_empty_without_stripe_key() -> None:
    """If the deployment has no Stripe secret configured (local/test
    environments), the credits page must still render — return [] and
    let the template show the 'no payments yet' fallback."""
    from trusted_router.config import Settings
    from trusted_router.services.stripe_billing import list_workspace_payments

    result = list_workspace_payments(
        workspace_id="ws-test",
        settings=Settings(environment="local"),
    )
    assert result == []


def test_list_workspace_payments_swallows_stripe_errors(monkeypatch) -> None:
    """Stripe API failures must not block the credits page from rendering.
    A 5xx from Stripe, a network blip, or a search-query quota hit all
    collapse to an empty list — the rest of the page (balance, payment
    methods, auto-refill) still renders. We deliberately don't surface
    the Stripe error to the user; this is a read-only display panel and
    they can refresh."""
    from trusted_router.config import Settings
    from trusted_router.services import stripe_billing

    # `local` env has no fail-closed validator; setting stripe_secret_key
    # is what makes list_workspace_payments take the Stripe-API code
    # path rather than returning [] early.
    settings = Settings(
        environment="local",
        stripe_secret_key="sk_test_dummy",  # noqa: S106
    )

    def explode(**_: Any) -> None:
        raise RuntimeError("simulated Stripe outage")

    monkeypatch.setattr(stripe_billing.stripe.PaymentIntent, "search", explode)
    result = stripe_billing.list_workspace_payments(
        workspace_id="ws-anything",
        settings=settings,
    )
    assert result == []


def _console_client_for_test() -> tuple[TestClient, str]:
    """Build a TestClient with a real active console session cookie.

    The default `client` fixture in conftest authenticates via API-key
    Bearer headers, which the /console/* routes reject — they require
    the SESSION COOKIE that OAuth sign-in mints. This helper stands up
    a parallel client with a session cookie set, so server-rendered
    console pages render their authenticated body instead of bouncing
    to /?reason=signin."""
    from trusted_router.config import Settings
    from trusted_router.main import create_app

    settings = Settings(environment="local")
    app = create_app(settings, init_observability=False)
    client = TestClient(app)
    user = STORE.ensure_user("billing-test@example.com")
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="billing-test@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_token)
    return client, raw_token


def test_credits_page_shows_the_balance_and_what_requests_in_flight_hold(monkeypatch) -> None:
    """The headline is what the workspace has: credits minus usage. A hold for
    a request in flight is a worst-case estimate that is released when the
    request settles, so it is shown as its own line, not subtracted from the
    headline in silence. A customer with $3.71 and two requests in flight
    holding $2.97 saw "$0.74" and asked what was wrong with the billing."""
    from trusted_router.routes.console import credits as credits_module

    monkeypatch.setattr(credits_module, "list_workspace_payments", lambda **_: [])
    summary = {
        "total_credits": 25_150_000,
        "total_usage": 21_440_000,
        "reserved": 2_970_000,
        "available": 740_000,
    }
    monkeypatch.setattr(credits_module, "live_credit_summary", lambda _workspace_id: summary)
    client, _ = _console_client_for_test()
    resp = client.get("/console/credits")
    assert resp.status_code == 200, resp.text[:300]
    assert ">Balance<" in resp.text
    assert "$3.71" in resp.text
    assert "$2.97 held by requests in flight" in resp.text
    assert "Available: $0.74." in resp.text

    # Nothing in flight: the headline alone, no held line.
    summary["reserved"] = 0
    summary["available"] = 3_710_000
    resp = client.get("/console/credits")
    assert "$3.71" in resp.text and "held by requests in flight" not in resp.text


def test_credits_page_renders_payment_history_section(monkeypatch) -> None:
    """The credits page must include a 'Payment history' section, even
    when there are no payments yet. The 2026-05-24 user feedback was
    'shouldn't the credits show a list of every payment I've made?' —
    just showing a balance number isn't enough. Empty-state copy guides
    them rather than silently omitting the section."""
    from trusted_router.routes.console import credits as credits_module

    monkeypatch.setattr(
        credits_module,
        "list_workspace_payments",
        lambda **_: [],
    )
    client, _ = _console_client_for_test()
    resp = client.get("/console/credits")
    details = client.get("/console/credits/stripe-details")
    assert resp.status_code == 200, resp.text[:300]
    assert details.status_code == 200, details.text[:300]
    assert "Payment history" in resp.text
    assert "No payments yet." in details.text
    assert "Bank account (ACH)" in resp.text


def test_credits_page_renders_payment_rows_when_present(monkeypatch) -> None:
    """When Stripe returns past payments, the credits page renders one
    row per payment with date, amount, card brand+last4, status, and a
    receipt link. This is what the user asked for after the $1 test —
    'shouldn't the credits show a list of every payment I've made?'"""
    # Patch on the credits route module (which imported the function at
    # module load) — patching the services module is too late since the
    # route already has its own reference.
    from trusted_router.routes.console import credits as credits_module

    fake_payments = [
        {
            "payment_intent": "pi_3TaPnB",
            "created_at": 1779582083,  # 2026-05-24 01:01 UTC
            "amount_cents": 134,
            "credit_amount_cents": 100,
            "processing_fee_cents": 34,
            "currency": "usd",
            "status": "succeeded",
            "payment_status": "paid",
            "receipt_url": "https://pay.stripe.com/receipts/test-receipt",
            "card_brand": "visa",
            "card_last4": "4242",
        },
        {
            "payment_intent": "pi_5dollar",
            "created_at": 1779561182,  # 2026-05-23 19:13 UTC
            "amount_cents": 500,
            "currency": "usd",
            "status": "succeeded",
            "payment_status": "paid",
            "receipt_url": "https://pay.stripe.com/receipts/older-receipt",
            "card_brand": "mastercard",
            "card_last4": "8888",
        },
        {
            "payment_intent": "pi_ach_processing",
            "created_at": 1779550000,
            "amount_cents": 2_521,
            "credit_amount_cents": 2_500,
            "processing_fee_cents": 21,
            "currency": "usd",
            "status": "processing",
            "payment_status": "processing",
            "receipt_url": None,
            "payment_method_type": "ach",
            "bank_name": "Test Bank",
            "bank_last4": "6789",
            "card_brand": None,
            "card_last4": None,
        },
    ]
    monkeypatch.setattr(
        credits_module,
        "list_workspace_payments",
        lambda **_: fake_payments,
    )

    client, _ = _console_client_for_test()
    resp = client.get("/console/credits")
    details = client.get("/console/credits/stripe-details")
    assert resp.status_code == 200, resp.text[:300]
    assert details.status_code == 200, details.text[:300]
    assert "Payment history" in resp.text
    # Amount formatted as dollars
    assert "$1.00 credit" in details.text
    assert "$0.34 fee" in details.text
    assert "$1.34 charged" in details.text
    assert "$5.00" in details.text
    # Card brand + last4 displayed
    assert "visa" in details.text.lower()
    assert "4242" in details.text
    assert "mastercard" in details.text.lower()
    assert "8888" in details.text
    assert "Test Bank" in details.text
    assert "6789" in details.text
    assert ">Processing<" in details.text
    assert "$25.21" in details.text
    assert "$25.00 credit" not in details.text
    assert "$25.21 charged" not in details.text
    # Receipt links rendered
    assert "https://pay.stripe.com/receipts/test-receipt" in details.text
    # `paid` status pill
    assert ">Paid<" in details.text
    # Date formatted (UTC)
    assert "2026-05-24" in details.text
    assert "2026-05-23" in details.text
    # Empty-state copy NOT shown when payments exist
    assert "No payments yet" not in details.text


class _FakePaymentMethod:
    def __init__(self, method_type: str) -> None:
        self.type = method_type


def _checkout_pm_event(workspace_id: str, payment_method: str) -> dict[str, Any]:
    return {
        "id": f"evt_checkout_pm_{payment_method}",
        "type": "payment_intent.succeeded",
        "data": {
            "object": {
                "customer": "cus_checkout_pm",
                "payment_method": payment_method,
                "metadata": {"workspace_id": workspace_id, "payment_method": "card"},
            }
        },
    }


def _stripe_keyed_client(test_settings: Settings) -> TestClient:
    settings = test_settings.model_copy(
        update={"stripe_secret_key": "sk_test_pm_type", "stripe_webhook_secret": None}  # noqa: S106
    )
    return TestClient(create_app(settings, init_observability=False))


@pytest.mark.parametrize("method_type", ["us_bank_account", "cashapp", "amazon_pay", "klarna"])
def test_checkout_paid_by_non_card_method_is_not_saved_for_auto_refill(
    monkeypatch, user_headers: dict[str, str], test_settings: Settings, method_type: str
) -> None:
    # An "auto" Checkout paid by bank debit used to save the bank account as
    # the auto-refill method, so a later auto-refill would start an ACH debit.
    retrieved: list[str] = []

    def fake_retrieve(payment_method_id: str, **kwargs: Any) -> _FakePaymentMethod:
        assert kwargs.get("api_key") == "sk_test_pm_type"
        retrieved.append(payment_method_id)
        return _FakePaymentMethod(method_type)

    monkeypatch.setattr("stripe.PaymentMethod.retrieve", fake_retrieve)
    client = _stripe_keyed_client(test_settings)
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]

    resp = client.post(
        "/v1/internal/stripe/webhook", json=_checkout_pm_event(workspace_id, "pm_bank_debit")
    )

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["payment_method_saved"] is False
    assert data["payment_method_type"] == method_type
    assert retrieved == ["pm_bank_debit"]
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert account.stripe_payment_method_id is None


@pytest.mark.parametrize("method_type", ["card", "link"])
def test_checkout_paid_by_card_or_link_is_saved_for_auto_refill(
    monkeypatch, user_headers: dict[str, str], test_settings: Settings, method_type: str
) -> None:
    monkeypatch.setattr(
        "stripe.PaymentMethod.retrieve",
        lambda payment_method_id, **_kwargs: _FakePaymentMethod(method_type),
    )
    client = _stripe_keyed_client(test_settings)
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]

    resp = client.post(
        "/v1/internal/stripe/webhook", json=_checkout_pm_event(workspace_id, "pm_card_ok")
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["payment_method_saved"] is True
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert account.stripe_customer_id == "cus_checkout_pm"
    assert account.stripe_payment_method_id == "pm_card_ok"


def test_payment_method_lookup_failure_is_retried_not_saved(
    monkeypatch, user_headers: dict[str, str], test_settings: Settings
) -> None:
    import stripe

    def boom(payment_method_id: str, **_kwargs: Any) -> _FakePaymentMethod:
        raise stripe.APIConnectionError("stripe unreachable")

    monkeypatch.setattr("stripe.PaymentMethod.retrieve", boom)
    client = TestClient(
        create_app(
            test_settings.model_copy(
                update={"stripe_secret_key": "sk_test_pm_type", "stripe_webhook_secret": None}  # noqa: S106
            ),
            init_observability=False,
        ),
        raise_server_exceptions=False,
    )
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]

    resp = client.post(
        "/v1/internal/stripe/webhook", json=_checkout_pm_event(workspace_id, "pm_unknown")
    )

    # A 5xx makes Stripe redeliver; a method of unknown type is never saved.
    assert resp.status_code >= 500
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert account.stripe_payment_method_id is None


def _auto_refill_succeeded_event(workspace_id: str, payment_method: str) -> dict[str, Any]:
    return {
        "id": f"evt_auto_refill_pm_{payment_method}",
        "type": "payment_intent.succeeded",
        "data": {
            "object": {
                "id": f"pi_auto_refill_{payment_method}",
                "currency": "usd",
                "amount": 2137,
                "customer": "cus_checkout_pm",
                "payment_method": payment_method,
                "metadata": {
                    "workspace_id": workspace_id,
                    "auto_refill": "true",
                    "amount_microdollars": "20000000",
                },
            }
        },
    }


def test_auto_refill_success_with_bank_method_credits_but_keeps_the_saved_card(
    monkeypatch, user_headers: dict[str, str], test_settings: Settings
) -> None:
    # The auto-refill success path re-saves its payment method. A bank method
    # must not overwrite the card, but the payment that succeeded is credited.
    monkeypatch.setattr(
        "stripe.PaymentMethod.retrieve",
        lambda payment_method_id, **_kwargs: _FakePaymentMethod(
            "card" if payment_method_id == "pm_card_saved" else "us_bank_account"
        ),
    )
    client = _stripe_keyed_client(test_settings)
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    STORE.set_stripe_customer(
        workspace_id, customer_id="cus_checkout_pm", payment_method_id="pm_card_saved"
    )
    before_total = _credit_summary(workspace_id)["total_credits"]

    resp = client.post(
        "/v1/internal/stripe/webhook", json=_auto_refill_succeeded_event(workspace_id, "pm_bank")
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["credited"] is True
    assert _credit_summary(workspace_id)["total_credits"] == before_total + 20_000_000
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert account.stripe_payment_method_id == "pm_card_saved"


def test_auto_refill_success_still_credits_when_method_lookup_fails(
    monkeypatch, user_headers: dict[str, str], test_settings: Settings
) -> None:
    import stripe

    def boom(payment_method_id: str, **_kwargs: Any) -> _FakePaymentMethod:
        raise stripe.APIConnectionError("stripe unreachable")

    monkeypatch.setattr("stripe.PaymentMethod.retrieve", boom)
    client = _stripe_keyed_client(test_settings)
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    STORE.set_stripe_customer(
        workspace_id, customer_id="cus_checkout_pm", payment_method_id="pm_card_saved"
    )
    before_total = _credit_summary(workspace_id)["total_credits"]

    resp = client.post(
        "/v1/internal/stripe/webhook", json=_auto_refill_succeeded_event(workspace_id, "pm_other")
    )

    assert resp.status_code == 200, resp.text
    assert _credit_summary(workspace_id)["total_credits"] == before_total + 20_000_000
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert account.stripe_payment_method_id == "pm_card_saved"
