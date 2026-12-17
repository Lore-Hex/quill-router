"""Tests for Stripe/Routable Axiom logging, failed top-up notices, and webhook event sync."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import hmac
import io
import json
import logging
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest
import stripe
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from scripts import stripe_webhook_events
from tests.fakes.spanner import make_fake_store
from tests.real_time_free import GUARD, freeze_spanner_clock, ready_barrier
from trusted_router import acquisition
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.money import MAX_CHECKOUT_DOLLARS, MICRODOLLARS_PER_DOLLAR
from trusted_router.routable_payouts import (
    new_payout_id,
    payout_idempotency_entity_id,
    payout_request_fingerprint,
)
from trusted_router.routes.console import credits as credits_route
from trusted_router.routes.internal import paypal as paypal_route
from trusted_router.routes.internal import routable as routable_route
from trusted_router.routes.internal import webhook as webhook_route
from trusted_router.schemas import CheckoutRequest
from trusted_router.services import (
    adyen_billing,
    auto_refill,
    paypal_billing,
    reserved_tokens,
    stripe_billing,
    stripe_outcome_log,
    topup_failure_notice,
    x402_billing,
)
from trusted_router.services.email import EmailMessage, EmailService
from trusted_router.services.routable_payouts import RoutableAPIError
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.storage_models import (
    TOPUP_FAILURE_EMAIL_USER_KIND,
    TOPUP_FAILURE_NOTICE_KIND,
    AcquisitionAttribution,
    CreditAccount,
    CreditProvenance,
    EarningsCashout,
    TopupFailureEmailClaim,
    TopupFailureEmailUser,
    TopupFailureNotice,
    User,
    Workspace,
)
from trusted_router.storage_postgres import PostgresStore
from trusted_router.typed_balance import live_credit_summary
from trusted_router.views import render_template

_WS_1 = "11111111-1111-4111-8111-111111111111"
_USR_1 = "22222222-2222-4222-8222-222222222222"
_WS_D = "33333333-3333-4333-8333-333333333333"


@pytest.fixture(autouse=True)
def _freeze_spanner_io(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_spanner_clock(monkeypatch)


def _mem_store() -> InMemoryStore:
    return STORE.in_memory_target  # type: ignore[attr-defined]


class _CapturingEmailService:
    def __init__(self, *, error: Exception | None = None, result: bool = True) -> None:
        self.messages: list[EmailMessage] = []
        self.error = error
        self.result = result

    def send(
        self,
        message: EmailMessage,
        *,
        before_dispatch: Callable[[], bool] | None = None,
    ) -> bool:
        if before_dispatch is not None and not before_dispatch():
            return False
        if self.error is not None:
            raise self.error
        self.messages.append(message)
        return self.result


def _stripe_client(
    *,
    trusted_domain: str = "router.example.com",
    support_email: str = "help@router.example.com",
) -> TestClient:
    settings = Settings(
        environment="test",
        stripe_webhook_secret=None,
        trusted_domain=trusted_domain,
        support_email=support_email,
    )
    return TestClient(create_app(settings, init_observability=False, configure_store_arg=False))


def _sign_in_user(
    client: TestClient, email: str, *, email_verified: bool = True
) -> tuple[User, str]:
    user = STORE.ensure_user(email, email_verified=email_verified)
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label=email,
        workspace_id=workspace.id,
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", token)
    return user, workspace.id


def _failed_pi_event(
    *,
    event_id: str = "evt_fail_1",
    pi_id: str = "pi_fail_1",
    workspace_id: str,
    initiating_user_id: str | None = None,
    amount: int = 2659,
    credit_amount_microdollars: str | None = "25000000",
    processing_fee_cents: str | None = "159",
    payment_method: str | None = "card",
    currency: str = "usd",
    code: str = "card_declined",
    decline_code: str | None = "insufficient_funds",
    extra_metadata: dict[str, Any] | None = None,
    pm_type: str = "card",
    created: int | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "workspace_id": workspace_id,
    }
    if payment_method is not None:
        metadata["payment_method"] = payment_method
    if processing_fee_cents is not None:
        metadata["processing_fee_cents"] = processing_fee_cents
    if credit_amount_microdollars is not None:
        metadata["credit_amount_microdollars"] = credit_amount_microdollars
    if initiating_user_id is not None:
        metadata["initiating_user_id"] = initiating_user_id
    if extra_metadata:
        metadata.update(extra_metadata)
    last_error: dict[str, Any] = {
        "type": "card_error",
        "code": code,
        "message": "Your card was declined for sensitive@example.com.",
        "payment_method": {
            "id": "pm_123",
            "type": pm_type,
            "card": {
                "brand": "visa",
                "country": "US",
                "funding": "credit",
                "last4": "4242",
                "fingerprint": "fp_secret_123",
                "wallet": {"type": "apple_pay", "dynamic_last4": "9999"},
            }
            if pm_type == "card"
            else None,
        },
    }
    if decline_code is not None:
        last_error["decline_code"] = decline_code
    event: dict[str, Any] = {
        "id": event_id,
        "type": "payment_intent.payment_failed",
        "data": {
            "object": {
                "id": pi_id,
                "amount": amount,
                "currency": currency,
                "status": "requires_payment_method",
                "metadata": metadata,
                "last_payment_error": last_error,
                "receipt_email": "receipt@example.com",
            }
        },
    }
    if created is not None:
        event["created"] = created
    return event


def _expired_session_event(
    *,
    event_id: str = "evt_exp_1",
    session_id: str = "cs_exp_1",
    pi_id: Any = "pi_fail_1",
    workspace_id: str,
    initiating_user_id: str | None = None,
    mode: str = "payment",
    payment_status: str | None = "unpaid",
    payment_method: str | None = "card",
    amount_total: int = 2659,
    credit_amount_microdollars: str | None = "25000000",
    extra_metadata: dict[str, Any] | None = None,
    created: int | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {"workspace_id": workspace_id}
    if payment_method is not None:
        metadata["payment_method"] = payment_method
    if credit_amount_microdollars is not None:
        metadata["credit_amount_microdollars"] = credit_amount_microdollars
    if initiating_user_id is not None:
        metadata["initiating_user_id"] = initiating_user_id
    if extra_metadata:
        metadata.update(extra_metadata)
    session_obj: dict[str, Any] = {
        "id": session_id,
        "mode": mode,
        "status": "expired",
        "amount_total": amount_total,
        "currency": "usd",
        "payment_intent": pi_id,
        "metadata": metadata,
    }
    if payment_status is not None:
        session_obj["payment_status"] = payment_status
    event: dict[str, Any] = {
        "id": event_id,
        "type": "checkout.session.expired",
        "data": {"object": session_obj},
    }
    if created is not None:
        event["created"] = created
    return event


# ---------------------------------------------------------------------------
# Part 1: Stripe outcome extraction and webhook logging
# ---------------------------------------------------------------------------


def test_extract_stripe_event_covers_all_event_types() -> None:
    cases: list[tuple[dict[str, Any], str, dict[str, Any]]] = [
        (
            _failed_pi_event(workspace_id=_WS_1, initiating_user_id=_USR_1),
            "stripe.payment_failed",
            {
                "stripe_event_id": "evt_fail_1",
                "stripe_event_type": "payment_intent.payment_failed",
                "stripe_object_id": "pi_fail_1",
                "stripe_payment_intent_id": "pi_fail_1",
                "workspace_id": _WS_1,
                "initiating_user_id": _USR_1,
                "stripe_purpose": "topup",
                "amount_cents": 2659,
                "currency": "usd",
                "credit_amount_microdollars": 25_000_000,
                "processing_fee_cents": 159,
                "stripe_status": "requires_payment_method",
                "stripe_failure_code": "card_declined",
                "stripe_decline_code": "insufficient_funds",
                "stripe_failure_type": "card_error",
                "stripe_payment_method_type": "card",
                "card_brand": "visa",
                "card_country": "US",
                "card_funding": "credit",
                "card_wallet": "apple_pay",
            },
        ),
        (
            {
                "id": "evt_3ds",
                "type": "payment_intent.requires_action",
                "data": {
                    "object": {
                        "id": "pi_3ds",
                        "amount": 500,
                        "currency": "USD",
                        "status": "requires_action",
                        "payment_method_types": ["card"],
                        "next_action": {
                            "type": "use_stripe_sdk",
                            "use_stripe_sdk": {"directory_server_name": "visa"},
                        },
                        "metadata": {"workspace_id": _WS_1},
                    }
                },
            },
            "stripe.payment_requires_action",
            {
                "stripe_payment_intent_id": "pi_3ds",
                "three_ds_network": "visa",
                "stripe_payment_method_type": "card",
                "currency": "usd",
            },
        ),
        (
            {
                "id": "evt_cancel",
                "type": "payment_intent.canceled",
                "data": {"object": {"id": "pi_c", "amount": 0, "status": "canceled", "metadata": {}}},
            },
            "stripe.payment_canceled",
            {"stripe_payment_intent_id": "pi_c", "amount_cents": 0, "stripe_status": "canceled"},
        ),
        (
            {
                "id": "evt_ok",
                "type": "payment_intent.succeeded",
                "data": {
                    "object": {
                        "id": "pi_ok",
                        "amount": 2500,
                        "status": "succeeded",
                        "metadata": {"auto_refill": "true", "processing_fee_cents": "0"},
                    }
                },
            },
            "stripe.payment_succeeded",
            {"stripe_purpose": "auto_refill"},
        ),
        (
            {
                "id": "evt_x402",
                "type": "payment_intent.succeeded",
                "data": {
                    "object": {
                        "id": "pi_x",
                        "amount": 1000,
                        "metadata": {"payment_method": "x402"},
                    }
                },
            },
            "stripe.payment_succeeded",
            {"stripe_purpose": "x402"},
        ),
        (
            {
                "id": "evt_ch_ok",
                "type": "charge.succeeded",
                "data": {
                    "object": {
                        "id": "ch_1",
                        "payment_intent": "pi_1",
                        "amount": 2500,
                        "currency": "usd",
                        "status": "succeeded",
                        "payment_method_details": {
                            "type": "card",
                            "card": {
                                "brand": "mastercard",
                                "country": "GB",
                                "funding": "debit",
                                "three_d_secure": {
                                    "result": "authenticated",
                                    "result_reason": "abandoned",
                                    "authentication_flow": "challenge",
                                    "version": "2.2.0",
                                },
                            },
                        },
                        "outcome": {
                            "type": "authorized",
                            "reason": None,
                            "network_status": "approved_by_network",
                            "risk_level": "normal",
                            "risk_score": 0,
                            "rule": {"id": "rur_123", "predicate": ":email: = 'a@b.com'"},
                        },
                    }
                },
            },
            "stripe.charge_succeeded",
            {
                "stripe_object_id": "ch_1",
                "stripe_payment_intent_id": "pi_1",
                "card_brand": "mastercard",
                "card_country": "GB",
                "card_funding": "debit",
                "three_ds_result": "authenticated",
                "three_ds_result_reason": "abandoned",
                "three_ds_flow": "challenge",
                "three_ds_version": "2.2.0",
                "outcome_type": "authorized",
                "outcome_network_status": "approved_by_network",
                "outcome_risk_level": "normal",
                "outcome_risk_score": 0,
                "outcome_rule": "rur_123",
            },
        ),
        (
            {
                "id": "evt_ch_fail",
                "type": "charge.failed",
                "data": {
                    "object": {
                        "id": "ch_2",
                        "payment_intent": {"id": "pi_2"},
                        "amount": 1500,
                        "status": "failed",
                        "failure_code": "card_declined",
                        "outcome": {
                            "type": "blocked",
                            "reason": "highest_risk_level",
                            "rule": "rur_block",
                        },
                    }
                },
            },
            "stripe.charge_failed",
            {
                "stripe_payment_intent_id": "pi_2",
                "stripe_failure_code": "card_declined",
                "outcome_type": "blocked",
                "outcome_reason": "highest_risk_level",
                "outcome_rule": "rur_block",
            },
        ),
        (
            {
                "id": "evt_cs_done",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": "cs_1",
                        "mode": "setup",
                        "status": "complete",
                        "amount_total": 0,
                        "metadata": {"workspace_id": _WS_1},
                    }
                },
            },
            "stripe.checkout_completed",
            {
                "stripe_checkout_session_id": "cs_1",
                "stripe_purpose": "payment_method_setup",
                "amount_cents": 0,
            },
        ),
        (
            {
                "id": "evt_cs_exp",
                "type": "checkout.session.expired",
                "data": {
                    "object": {
                        "id": "cs_exp",
                        "mode": "payment",
                        "status": "expired",
                        "amount_total": 2500,
                        "payment_intent": "pi_exp",
                    }
                },
            },
            "stripe.checkout_expired",
            {
                "stripe_checkout_session_id": "cs_exp",
                "stripe_payment_intent_id": "pi_exp",
                "amount_cents": 2500,
                "stripe_status": "expired",
            },
        ),
        (
            {
                "id": "evt_cs_async_fail",
                "type": "checkout.session.async_payment_failed",
                "data": {
                    "object": {
                        "id": "cs_ach",
                        "mode": "payment",
                        "status": "complete",
                        "amount_total": 5000,
                        "payment_intent": "pi_ach",
                        "payment_method_types": ["us_bank_account"],
                    }
                },
            },
            "stripe.checkout_async_failed",
            {
                "stripe_checkout_session_id": "cs_ach",
                "stripe_payment_method_type": "us_bank_account",
                "amount_cents": 5000,
            },
        ),
        (
            {
                "id": "evt_ch_ref",
                "type": "charge.refunded",
                "data": {
                    "object": {
                        "id": "ch_ref",
                        "payment_intent": "pi_ref",
                        "amount": 5000,
                        "amount_refunded": 1200,
                        "refunds": {"data": [{"id": "re_1", "status": "succeeded"}]},
                    }
                },
            },
            "stripe.refund",
            {"amount_cents": 1200, "refund_status": "succeeded", "stripe_payment_intent_id": "pi_ref"},
        ),
        (
            {
                "id": "evt_ref_fail",
                "type": "refund.failed",
                "data": {
                    "object": {
                        "id": "re_2",
                        "payment_intent": "pi_ref2",
                        "amount": 800,
                        "status": "failed",
                    }
                },
            },
            "stripe.refund",
            {"amount_cents": 800, "refund_status": "failed"},
        ),
        (
            {
                "id": "evt_disp",
                "type": "charge.dispute.created",
                "data": {
                    "object": {
                        "id": "dp_1",
                        "charge": {"id": "ch_d", "payment_intent": "pi_d", "metadata": {"workspace_id": _WS_D}},
                        "amount": 3000,
                        "status": "needs_response",
                        "reason": "fraudulent",
                    }
                },
            },
            "stripe.dispute",
            {
                "stripe_object_id": "dp_1",
                "stripe_payment_intent_id": "pi_d",
                "workspace_id": _WS_D,
                "amount_cents": 3000,
                "dispute_status": "needs_response",
                "dispute_reason": "fraudulent",
            },
        ),
        (
            {
                "id": "evt_cs_async_ok",
                "type": "checkout.session.async_payment_succeeded",
                "data": {
                    "object": {
                        "id": "cs_ach_ok",
                        "mode": "payment",
                        "status": "complete",
                        "amount_total": 2500,
                        "currency": "usd",
                        "payment_intent": "pi_ach_ok",
                        "payment_method_types": ["us_bank_account"],
                        "metadata": {
                            "workspace_id": _WS_1,
                            "payment_method": "ach",
                            "credit_amount_microdollars": "25000000",
                        },
                    }
                },
            },
            "stripe.checkout_async_succeeded",
            {
                "stripe_checkout_session_id": "cs_ach_ok",
                "stripe_payment_intent_id": "pi_ach_ok",
                "stripe_purpose": "topup",
                "amount_cents": 2500,
                "workspace_id": _WS_1,
            },
        ),
        (
            {
                "id": "evt_pi_proc",
                "type": "payment_intent.processing",
                "data": {
                    "object": {
                        "id": "pi_proc",
                        "amount": 1500,
                        "currency": "usd",
                        "status": "processing",
                        "payment_method_types": ["us_bank_account"],
                        "metadata": {},
                    }
                },
            },
            "stripe.payment_processing",
            {
                "stripe_payment_intent_id": "pi_proc",
                "stripe_status": "processing",
                "stripe_purpose": "other",
                "amount_cents": 1500,
            },
        ),
        (
            {
                "id": "evt_si_ok",
                "type": "setup_intent.succeeded",
                "data": {
                    "object": {
                        "id": "seti_1",
                        "status": "succeeded",
                        "payment_method_types": ["card"],
                        "metadata": {"workspace_id": _WS_1, "purpose": "payment_method_setup"},
                    }
                },
            },
            "stripe.setup_intent_succeeded",
            {
                "stripe_object_id": "seti_1",
                "stripe_status": "succeeded",
                "stripe_purpose": "payment_method_setup",
                "workspace_id": _WS_1,
            },
        ),
    ]
    for event, expected_msg, expected_subset in cases:
        result = stripe_outcome_log.extract_stripe_event(event)
        assert result is not None, event["type"]
        message, fields = result
        assert message == expected_msg
        for key, value in expected_subset.items():
            assert fields.get(key) == value, (event["type"], key, fields)

    for refund_type in ("refund.created", "refund.updated", "charge.refund.updated"):
        res = stripe_outcome_log.extract_stripe_event(
            {"id": "evt_r", "type": refund_type, "data": {"object": {"id": "re_x", "status": "pending"}}}
        )
        assert res is not None and res[0] == "stripe.refund" and res[1]["refund_status"] == "pending"

    unknown = stripe_outcome_log.extract_stripe_event(
        {
            "id": "evt_unknown",
            "type": "customer.created",
            "data": {
                "object": {
                    "id": "cus_1",
                    "amount": 2500,
                    "currency": "usd",
                    "metadata": {"workspace_id": _WS_1, "credit_amount_microdollars": "25000000"},
                }
            },
        }
    )
    assert unknown == (
        "stripe.event_received",
        {"stripe_event_id": "evt_unknown", "stripe_event_type": "customer.created"},
    )


def test_extract_stripe_event_never_leaks_pii() -> None:
    secrets = [
        "buyer-secret@example.com",
        "customer-secret@example.com",
        "link-secret@example.com",
        "receipt-secret@example.com",
        "Alice Secretname",
        "+15550199999",
        "742 Evergreen Terrace",
        "90210",
        "4242",
        "8888",
        "fp_unique_card_print",
        "RAW_SECRET_NOTE",
    ]
    event = {
        "id": "evt_pii",
        "type": "payment_intent.payment_failed",
        "data": {
            "object": {
                "id": "pi_pii",
                "amount": 1000,
                "currency": "usd",
                "customer_email": "customer-secret@example.com",
                "receipt_email": "receipt-secret@example.com",
                "customer_details": {"email": "buyer-secret@example.com", "name": "Alice Secretname", "phone": "+15550199999"},
                "description": "RAW_SECRET_NOTE",
                "shipping": {"name": "Alice Secretname", "address": {"line1": "742 Evergreen Terrace", "postal_code": "90210"}},
                "metadata": {"workspace_id": "ws_pii", "email": "buyer-secret@example.com", "note": "RAW_SECRET_NOTE"},
                "last_payment_error": {
                    "code": "card_declined",
                    "decline_code": "generic_decline",
                    "message": "Declined for buyer-secret@example.com",
                    "payment_method": {
                        "id": "pm_pii",
                        "type": "link",
                        "billing_details": {
                            "email": "buyer-secret@example.com",
                            "name": "Alice Secretname",
                            "phone": "+15550199999",
                            "address": {"line1": "742 Evergreen Terrace", "postal_code": "90210"},
                        },
                        "link": {"email": "link-secret@example.com"},
                        "card": {
                            "brand": "visa",
                            "last4": "4242",
                            "fingerprint": "fp_unique_card_print",
                            "wallet": {"type": "link", "dynamic_last4": "8888"},
                        },
                    },
                },
            }
        },
    }
    extracted = stripe_outcome_log.extract_stripe_event(event)
    assert extracted is not None
    serialized = json.dumps(extracted[1])
    for secret in secrets:
        assert secret not in serialized, secret


def test_stripe_webhook_logs_and_preserves_response_and_auto_refill(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    client = _stripe_client()
    user, workspace_id = _sign_in_user(client, "route-log@example.com")

    with caplog.at_level(logging.INFO, logger=stripe_outcome_log.__name__):
        resp = client.post(
            "/v1/internal/stripe/webhook",
            json=_failed_pi_event(
                event_id="evt_route_1",
                pi_id="pi_route_1",
                workspace_id=workspace_id,
                initiating_user_id=user.id,
            ),
        )
    assert resp.status_code == 200
    assert resp.json() == {"data": {"ignored": True, "event_id": "evt_route_1"}}
    records = [r for r in caplog.records if r.message == "stripe.payment_failed"]
    assert len(records) == 1
    assert records[0].stripe_payment_intent_id == "pi_route_1"  # type: ignore[attr-defined]
    assert records[0].stripe_purpose == "topup"  # type: ignore[attr-defined]
    assert records[0].stripe_decline_code == "insufficient_funds"  # type: ignore[attr-defined]
    # Failure event alone records the failure and PaymentIntent id without emailing.
    assert email_svc.messages == []
    recorded = STORE.get_topup_failure_notice(workspace_id)
    assert recorded is not None and recorded.payment_intent_id == "pi_route_1"
    assert recorded.credit_amount_microdollars == 25_000_000
    assert recorded.initiating_user_id == user.id
    assert not any(
        f.name.startswith("last_topup_failed") for f in dataclasses.fields(CreditAccount)
    )

    # Session expiry preserves the ignored webhook payload and sends the deferred email.
    resp_exp = client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(
            event_id="evt_route_exp_1",
            pi_id="pi_route_1",
            workspace_id=workspace_id,
            initiating_user_id=user.id,
        ),
    )
    assert resp_exp.status_code == 200
    assert resp_exp.json() == {"data": {"ignored": True, "event_id": "evt_route_exp_1"}}
    assert len(email_svc.messages) == 1

    # Logging failure must be swallowed with a warning and not change the response.
    def boom(_event: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(stripe_outcome_log, "extract_stripe_event", boom)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=stripe_outcome_log.__name__):
        resp_boom = client.post(
            "/v1/internal/stripe/webhook",
            json={"id": "evt_boom", "type": "payment_intent.canceled", "data": {"object": {"id": "pi_b"}}},
        )
    assert resp_boom.status_code == 200
    assert resp_boom.json() == {"data": {"ignored": True, "event_id": "evt_boom"}}
    assert any(r.message == "stripe.outcome_log_failed" for r in caplog.records)

    # Auto-refill failure still records auto-refill outcome and does not email.
    email_svc.messages.clear()
    auto_event = _failed_pi_event(
        event_id="evt_auto_1",
        pi_id="pi_auto_1",
        workspace_id=workspace_id,
        initiating_user_id=user.id,
        extra_metadata={"auto_refill": "true"},
        code="card_declined",
    )
    resp_auto = client.post("/v1/internal/stripe/webhook", json=auto_event)
    assert resp_auto.status_code == 200
    assert resp_auto.json() == {
        "data": {"event_id": "evt_auto_1", "auto_refill_failed": True, "code": "card_declined"}
    }
    account = STORE.get_credit_account(workspace_id)
    assert account is not None and account.last_auto_refill_status == "failed:card_declined"
    assert email_svc.messages == []


# ---------------------------------------------------------------------------
# Part 3: Customer failure emails, dedup, 6h rate limit, credits page notice
# ---------------------------------------------------------------------------


def test_describe_failure_reason_mappings() -> None:
    assert topup_failure_notice.describe_failure_reason("payment_intent_authentication_failure") == (
        "authentication_failed",
        "your bank didn't confirm the payment (the 3D Secure check)",
    )
    assert topup_failure_notice.describe_failure_reason("card_declined", "insufficient_funds")[0] == "insufficient_funds"
    assert topup_failure_notice.describe_failure_reason("card_declined", "do_not_honor")[0] == "do_not_honor"
    assert topup_failure_notice.describe_failure_reason("card_declined", "expired_card")[0] == "expired_card"
    assert topup_failure_notice.describe_failure_reason("card_declined", "incorrect_cvc")[0] == "incorrect_cvc"
    generic = topup_failure_notice.describe_failure_reason("card_declined", "generic_decline")
    fraudulent = topup_failure_notice.describe_failure_reason("card_declined", "fraudulent")
    assert fraudulent == generic == ("card_declined", "your card was declined by your bank")
    assert "fraud" not in fraudulent[1].lower()
    assert topup_failure_notice.describe_failure_reason("payment_intent_payment_attempt_failed", None, "us_bank_account")[0] == "bank_payment_failed"
    assert topup_failure_notice.describe_failure_reason("payment_intent_payment_attempt_failed")[0] == "payment_attempt_failed"
    assert topup_failure_notice.describe_failure_reason("payment_intent_payment_attempt_expired")[0] == "payment_attempt_expired"
    assert topup_failure_notice.describe_failure_reason("payment_intent_payment_attempt_expired", None, "us_bank_account")[0] == "bank_payment_expired"
    assert topup_failure_notice.describe_failure_reason("debit_not_authorized")[0] == "bank_payment_failed"
    assert topup_failure_notice.describe_failure_reason("something_unknown") == (
        "payment_failed",
        "the payment couldn't be completed",
    )


def test_topup_failure_email_dedup_filtering_content_and_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    clock = [dt.datetime(2026, 12, 15, 5, 59, 0, tzinfo=dt.UTC)]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])

    # Sending on expiry must never call the Stripe API.
    def _no_stripe_api(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Stripe API must not be called")

    monkeypatch.setattr(stripe_billing.stripe.PaymentIntent, "retrieve", _no_stripe_api)
    monkeypatch.setattr(stripe_billing.stripe.checkout.Session, "retrieve", _no_stripe_api)

    client = _stripe_client()
    owner, workspace_id = _sign_in_user(client, "owner@example.com")
    initiator = STORE.ensure_user("Admin@Example.com", email_verified=True)
    assert initiator.email is not None
    STORE.add_members(workspace_id, [initiator.email], role="admin")
    three_ds_tip = (
        "If your bank asked you to confirm the payment, finish that step "
        "(it may be a code by text or a prompt in your bank's app)"
    )

    # 1. Failure alone records failure for notice and sends nothing.
    first = _failed_pi_event(
        event_id="evt_d1",
        pi_id="pi_same",
        workspace_id=workspace_id,
        initiating_user_id=initiator.id,
        amount=10485,
        credit_amount_microdollars="100000000",
        processing_fee_cents="485",
        code="payment_intent_authentication_failure",
        decline_code=None,
        created=int(clock[0].timestamp()),
    )
    assert client.post("/v1/internal/stripe/webhook", json=first).status_code == 200
    assert email_svc.messages == []
    notice = STORE.get_topup_failure_notice(workspace_id)
    assert notice is not None
    assert notice.payment_intent_id == "pi_same"
    assert notice.credit_amount_microdollars == 100_000_000
    assert notice.initiating_user_id == initiator.id

    # 2. Matching session expiry sends one email using stored credit amount (not fee total)
    # and puts the 3DS prompt FIRST in the list of things to try.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(
            event_id="evt_d1_exp",
            pi_id="pi_same",
            workspace_id=workspace_id,
            initiating_user_id=initiator.id,
            amount_total=10485,
            extra_metadata={"credit_amount_microdollars": "999000000"},
        ),
    ).status_code == 200
    assert len(email_svc.messages) == 1
    msg = email_svc.messages[0]
    assert msg.to == "admin@example.com"
    assert msg.mail_class == "transactional"
    assert msg.reply_to == "help@router.example.com"
    assert msg.subject == "Your TrustedRouter top-up didn't go through"
    assert msg.html_body is not None
    combined = f"{msg.text_body}\n{msg.html_body}"
    assert "$100.00" in combined
    assert "Your $100.00 top-up for workspace “Personal Workspace” didn't go through" in msg.text_body
    assert "Your $100.00 top-up for workspace “Personal Workspace” didn&#x27;t go through" in msg.html_body
    assert "$104.85" not in combined
    assert "$999.00" not in combined
    assert "3D Secure check" in combined
    assert "If you've already completed a top-up since then, you can ignore this." in msg.text_body
    assert (
        "If you&#x27;ve already completed a top-up since then, you can ignore this."
        in msg.html_body
    )
    assert msg.text_body.index("ignore this.") < msg.text_body.index("Here are a few things to try:")
    assert f"Here are a few things to try:\n- {three_ds_tip}\n- Pay again" in msg.text_body
    assert f"<ul><li>{three_ds_tip.replace(chr(39), '&#x27;')}</li><li><a href=" in msg.html_body
    assert "https://router.example.com/console/credits" in combined
    assert "saved wallet" in combined.lower()
    assert "different card" in combined.lower()
    assert "bank account" in combined.lower()
    assert "reply to this email if it keeps failing" in combined.lower()
    assert "4242" not in combined
    assert "visa" not in combined.lower()

    # 3. Second expiry delivery for the same PaymentIntent sends nothing.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(
            event_id="evt_d1_exp_dup",
            pi_id="pi_same",
            workspace_id=workspace_id,
            initiating_user_id=initiator.id,
        ),
    ).status_code == 200
    assert len(email_svc.messages) == 1

    # 4. 6-hour per-user limit holds across the fixed 06:00 UTC boundary.
    clock[0] = dt.datetime(2026, 12, 15, 6, 1, 0, tzinfo=dt.UTC)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(event_id="evt_d3", pi_id="pi_other_1", workspace_id=workspace_id, initiating_user_id=initiator.id),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_d3_exp", pi_id="pi_other_1", workspace_id=workspace_id, initiating_user_id=initiator.id),
    ).status_code == 200
    assert len(email_svc.messages) == 1

    clock[0] = dt.datetime(2026, 12, 15, 11, 58, 59, tzinfo=dt.UTC)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(event_id="evt_d4", pi_id="pi_other_2", workspace_id=workspace_id, initiating_user_id=initiator.id),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_d4_exp", pi_id="pi_other_2", workspace_id=workspace_id, initiating_user_id=initiator.id),
    ).status_code == 200
    assert len(email_svc.messages) == 1

    # After 6 full hours, a new failed + expired PaymentIntent sends again, without 3DS bullet.
    clock[0] = dt.datetime(2026, 12, 15, 11, 59, 1, tzinfo=dt.UTC)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(event_id="evt_d5", pi_id="pi_other_3", workspace_id=workspace_id, initiating_user_id=initiator.id),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_d5_exp", pi_id={"id": "pi_other_3"}, workspace_id=workspace_id, initiating_user_id=initiator.id),
    ).status_code == 200
    assert len(email_svc.messages) == 2
    assert "$25.00" in email_svc.messages[1].text_body
    assert "$26.59" not in email_svc.messages[1].text_body
    assert three_ds_tip not in email_svc.messages[1].text_body
    assert email_svc.messages[1].html_body is not None
    assert "confirm the payment" not in email_svc.messages[1].html_body

    # 5. Falls back to workspace owner when initiating_user_id is absent on the session.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_d6",
            pi_id="pi_owner_fallback",
            workspace_id=workspace_id,
            created=int(clock[0].timestamp()) + 1,
        ),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_d6_exp", pi_id="pi_owner_fallback", workspace_id=workspace_id),
    ).status_code == 200
    assert len(email_svc.messages) == 3
    assert email_svc.messages[2].to == owner.email

    # 6. Non-topup purposes send no email and do not record a manual top-up failure.
    other_user, other_ws = _sign_in_user(client, "non-topup@example.com")
    for idx, extra in enumerate(
        [{"auto_refill": "true"}, {"payment_method": "x402"}, {"purpose": "payment_method_setup"}],
        start=1,
    ):
        assert client.post(
            "/v1/internal/stripe/webhook",
            json=_failed_pi_event(
                event_id=f"evt_skip_{idx}",
                pi_id=f"pi_skip_{idx}",
                workspace_id=other_ws,
                initiating_user_id=other_user.id,
                extra_metadata=extra,
            ),
        ).status_code == 200
        assert client.post(
            "/v1/internal/stripe/webhook",
            json=_expired_session_event(
                event_id=f"evt_skip_exp_{idx}",
                pi_id=f"pi_skip_{idx}",
                workspace_id=other_ws,
                initiating_user_id=other_user.id,
                extra_metadata=extra,
            ),
        ).status_code == 200
    assert len(email_svc.messages) == 3
    assert STORE.get_topup_failure_notice(other_ws) is None

    # 7. Unsendable address sends no email.
    bad_user, bad_ws = _sign_in_user(client, "Alice <alice@example.com>")
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(event_id="evt_bad_addr", pi_id="pi_bad_addr", workspace_id=bad_ws, initiating_user_id=bad_user.id),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_bad_addr_exp", pi_id="pi_bad_addr", workspace_id=bad_ws, initiating_user_id=bad_user.id),
    ).status_code == 200
    assert len(email_svc.messages) == 3


def test_topup_failure_expiry_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    clock = [dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])

    client = _stripe_client()
    user, workspace_id = _sign_in_user(client, "expiry-guards@example.com")

    # Expiry with no recorded failure sends nothing.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_no_fail", pi_id="pi_none", workspace_id=workspace_id, initiating_user_id=user.id),
    ).status_code == 200
    assert email_svc.messages == []

    # Record failure for pi_1.
    t0 = int(clock[0].timestamp())
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_g_fail", pi_id="pi_1", workspace_id=workspace_id, initiating_user_id=user.id, created=t0
        ),
    ).status_code == 200

    # Expiry with a different PaymentIntent or missing PaymentIntent sends nothing.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_wrong_pi", pi_id="pi_other", workspace_id=workspace_id, initiating_user_id=user.id),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_null_pi", pi_id=None, workspace_id=workspace_id, initiating_user_id=user.id),
    ).status_code == 200
    # Expiry of a setup-mode or non-topup session with the same PaymentIntent sends nothing.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_setup_mode", pi_id="pi_1", workspace_id=workspace_id, initiating_user_id=user.id, mode="setup"),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(
            event_id="evt_x402_exp",
            pi_id="pi_1",
            workspace_id=workspace_id,
            initiating_user_id=user.id,
            extra_metadata={"payment_method": "x402"},
        ),
    ).status_code == 200
    assert email_svc.messages == []

    # Expiry at >= 24 hours after failure sends nothing.
    clock[0] = dt.datetime(2026, 12, 16, 10, 0, 0, tzinfo=dt.UTC)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_stale", pi_id="pi_1", workspace_id=workspace_id, initiating_user_id=user.id),
    ).status_code == 200
    assert email_svc.messages == []

    # Back within 24h: failure -> Stripe checkout success -> expiry sends nothing.
    clock[0] = dt.datetime(2026, 12, 15, 10, 5, 0, tzinfo=dt.UTC)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_paid_clear",
            "type": "checkout.session.completed",
            "created": int(clock[0].timestamp()),
            "data": {
                "object": {
                    "id": "cs_paid_clear",
                    "mode": "payment",
                    "payment_status": "paid",
                    "amount_total": 2500,
                    "currency": "usd",
                    "payment_intent": "pi_paid_clear",
                    "metadata": {"workspace_id": workspace_id},
                }
            },
        },
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_after_stripe_ok", pi_id="pi_1", workspace_id=workspace_id, initiating_user_id=user.id),
    ).status_code == 200
    assert email_svc.messages == []

    # Failure -> auto-refill success raises total credits -> expiry sends nothing.
    clock[0] = dt.datetime(2026, 12, 15, 10, 6, 0, tzinfo=dt.UTC)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_g_fail2",
            pi_id="pi_2",
            workspace_id=workspace_id,
            initiating_user_id=user.id,
            created=int(clock[0].timestamp()),
        ),
    ).status_code == 200
    clock[0] = dt.datetime(2026, 12, 15, 10, 7, 0, tzinfo=dt.UTC)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_refill_clear",
            "type": "payment_intent.succeeded",
            "created": int(clock[0].timestamp()),
            "data": {
                "object": {
                    "id": "pi_refill_clear",
                    "amount": 2000,
                    "currency": "usd",
                    "metadata": {
                        "workspace_id": workspace_id,
                        "auto_refill": "true",
                        "amount_microdollars": "20000000",
                    },
                }
            },
        },
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_after_refill", pi_id="pi_2", workspace_id=workspace_id, initiating_user_id=user.id),
    ).status_code == 200
    assert email_svc.messages == []

    # Failure -> another rail (direct credit grant) raises total credits -> expiry sends nothing.
    clock[0] = dt.datetime(2026, 12, 15, 10, 8, 0, tzinfo=dt.UTC)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_g_fail3",
            pi_id="pi_3",
            workspace_id=workspace_id,
            initiating_user_id=user.id,
            created=int(clock[0].timestamp()),
        ),
    ).status_code == 200
    clock[0] = dt.datetime(2026, 12, 15, 10, 9, 0, tzinfo=dt.UTC)
    assert STORE.credit_workspace_typed_direct(
        workspace_id,
        5_000_000,
        "grant_clear_3",
        provenance=CreditProvenance(
            source="grant",
            provider="system",
            external_ref=None,
            occurred_at=clock[0],
        ),
    ) is True
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_after_other_rail", pi_id="pi_3", workspace_id=workspace_id, initiating_user_id=user.id),
    ).status_code == 200
    assert email_svc.messages == []

    # Missing payment_method on a webhook is classified as "other" (not recorded or emailed).
    clock[0] = dt.datetime(2026, 12, 15, 10, 10, 0, tzinfo=dt.UTC)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_no_pm",
            pi_id="pi_no_pm",
            workspace_id=workspace_id,
            initiating_user_id=user.id,
            payment_method=None,
            created=int(clock[0].timestamp()),
        ),
    ).status_code == 200
    assert "data-topup-failure-notice" not in client.get("/console/credits").text

    # Missing credit_amount_microdollars WITH manual payment_method is still a top-up (generic notice & email).
    clock[0] = dt.datetime(2026, 12, 15, 10, 11, 0, tzinfo=dt.UTC)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_no_credit_amt",
            pi_id="pi_no_credit_amt",
            workspace_id=workspace_id,
            initiating_user_id=user.id,
            amount=10485,
            credit_amount_microdollars=None,
            created=int(clock[0].timestamp()),
        ),
    ).status_code == 200
    page = client.get("/console/credits").text
    assert "Your recent top-up didn&#39;t go through" in page
    assert "$104.85" not in page
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(
            event_id="evt_no_credit_amt_exp",
            pi_id="pi_no_credit_amt",
            workspace_id=workspace_id,
            initiating_user_id=user.id,
            amount_total=10485,
            credit_amount_microdollars=None,
        ),
    ).status_code == 200
    assert len(email_svc.messages) == 1
    assert "Your top-up for workspace “Personal Workspace” didn't go through" in email_svc.messages[0].text_body
    assert "$104.85" not in email_svc.messages[0].text_body


def test_topup_failure_email_is_deferred_and_swallows_send_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    user = STORE.ensure_user("deferred-mail@example.com", email_verified=True)
    workspace_id = STORE.list_workspaces_for_user(user.id)[0].id
    bg = BackgroundTasks()
    settings = Settings(environment="test")

    webhook_route._handle_stripe_event(
        _failed_pi_event(event_id="evt_bg", pi_id="pi_bg", workspace_id=workspace_id, initiating_user_id=user.id),
        settings,
        bg,
    )
    assert email_svc.messages == []
    assert bg.tasks == []
    webhook_route._handle_stripe_event(
        _expired_session_event(event_id="evt_bg_exp", pi_id="pi_bg", workspace_id=workspace_id, initiating_user_id=user.id),
        settings,
        bg,
    )
    assert email_svc.messages == []
    assert len(bg.tasks) == 1
    task = bg.tasks[0]
    assert tuple(task.args) == (workspace_id, "pi_bg")
    assert all(not isinstance(arg, EmailMessage) for arg in task.args)
    assert "deferred-mail@example.com" not in repr(task.args)
    assert "deferred-mail@example.com" not in repr(task.kwargs)
    task.func(*task.args, **task.kwargs)
    assert len(email_svc.messages) == 1

    # Send failure does not fail the webhook and logs without the recipient address.
    failing_svc = _CapturingEmailService(error=RuntimeError("SES down"))
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: failing_svc)
    client = _stripe_client()
    user2, ws2 = _sign_in_user(client, "ses-fail@example.com")
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(event_id="evt_ses", pi_id="pi_ses", workspace_id=ws2, initiating_user_id=user2.id),
    ).status_code == 200
    with caplog.at_level(logging.WARNING, logger=topup_failure_notice.__name__):
        resp = client.post(
            "/v1/internal/stripe/webhook",
            json=_expired_session_event(event_id="evt_ses_exp", pi_id="pi_ses", workspace_id=ws2, initiating_user_id=user2.id),
        )
    assert resp.status_code == 200
    assert any(r.message == "topup_failed_email.send_failed" for r in caplog.records)
    assert all("ses-fail@example.com" not in r.getMessage() for r in caplog.records)


def test_credits_page_shows_notice_expires_and_clears_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: _CapturingEmailService())
    clock = [dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])

    client = _stripe_client()
    user, workspace_id = _sign_in_user(client, "notice-owner@example.com")
    assert "data-topup-failure-notice" not in client.get("/console/credits").text

    # Failure with fraudulent decline renders neutral wording.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_n1",
            pi_id="pi_n1",
            workspace_id=workspace_id,
            initiating_user_id=user.id,
            code="card_declined",
            decline_code="fraudulent",
        ),
    ).status_code == 200
    page = client.get("/console/credits").text
    notice_match = re.search(r"data-topup-failure-notice.*?</p>", page)
    assert notice_match is not None
    notice_html = notice_match.group(0)
    assert "$25.00" in notice_html
    assert "$26.59" not in notice_html
    assert "your card was declined by your bank" in notice_html
    assert "fraud" not in notice_html.lower()
    assert (
        "If you&#39;ve already completed a top-up since then, you can ignore this."
        in notice_html
    )

    # Non-manager member does not see the billing failure notice.
    member = STORE.ensure_user("notice-member@example.com")
    assert member.email is not None
    STORE.add_members(workspace_id, [member.email], role="member")
    member_client = _stripe_client()
    member_token, _ = STORE.create_auth_session(
        user_id=member.id,
        provider="email",
        label=member.email,
        workspace_id=workspace_id,
        ttl_seconds=3600,
        state="active",
    )
    member_client.cookies.set("tr_session", member_token)
    assert "data-topup-failure-notice" not in member_client.get("/console/credits").text

    # Expires after 24 hours.
    clock[0] = dt.datetime(2026, 12, 16, 10, 0, 0, tzinfo=dt.UTC)
    assert "data-topup-failure-notice" not in client.get("/console/credits").text

    # Back within 24h, a successful checkout clears the notice.
    clock[0] = dt.datetime(2026, 12, 15, 11, 0, 0, tzinfo=dt.UTC)
    assert "data-topup-failure-notice" in client.get("/console/credits").text
    assert client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_cs_ok_clear",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_ok_clear",
                    "mode": "payment",
                    "payment_status": "paid",
                    "amount_total": 2500,
                    "currency": "usd",
                    "payment_intent": "pi_ok_clear",
                    "metadata": {"workspace_id": workspace_id},
                }
            },
        },
    ).status_code == 200
    assert "data-topup-failure-notice" not in client.get("/console/credits").text
    notice = STORE.get_topup_failure_notice(workspace_id)
    summary_after = live_credit_summary(workspace_id)
    assert notice is not None and summary_after is not None
    assert notice.credits_at_failure_microdollars is not None
    assert summary_after["total_credits"] == notice.credits_at_failure_microdollars + 25_000_000
    assert topup_failure_notice.active_topup_failure_notice(
        notice,
        current_credits_microdollars=summary_after["total_credits"],
        now=clock[0],
    ) is None


def test_topup_failure_store_methods_on_spanner_and_postgres() -> None:
    spanner_store, fake_db = make_fake_store()
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    t_fail = int(now.timestamp()) - 300
    # Legacy credit records containing the removed last_topup_failed_* fields still decode cleanly.
    spanner_store._write_entity(
        "credit",
        "ws_sp_legacy",
        {
            "workspace_id": "ws_sp_legacy",
            "shard_count": 1,
            "last_topup_failed_at": "2026-12-15T09:00:00Z",
            "last_topup_failed_amount_cents": 2659,
            "last_topup_failed_credit_amount_microdollars": 25_000_000,
            "last_topup_failed_reason": "card_declined",
            "last_topup_failed_payment_intent_id": "pi_old",
        },
    )
    legacy_sp = spanner_store.get_credit_account("ws_sp_legacy")
    assert legacy_sp == CreditAccount(workspace_id="ws_sp_legacy", shard_count=1)
    assert not hasattr(legacy_sp, "last_topup_failed_at")

    # Legacy r3 notice rows with succeeded_at and no credits_at_failure_microdollars decode and fail closed.
    spanner_store._write_entity(
        TOPUP_FAILURE_NOTICE_KIND,
        "ws_sp_r3_legacy",
        {
            "workspace_id": "ws_sp_r3_legacy",
            "failed_at": "2026-12-15T11:55:00Z",
            "failure_event_created": t_fail,
            "payment_intent_id": "pi_r3",
            "succeeded_at": t_fail - 10,
        },
    )
    r3_notice = spanner_store.get_topup_failure_notice("ws_sp_r3_legacy")
    assert r3_notice is not None and r3_notice.credits_at_failure_microdollars is None
    assert not hasattr(r3_notice, "succeeded_at")
    assert topup_failure_notice.active_topup_failure_notice(
        r3_notice, current_credits_microdollars=0, now=now
    ) is None

    # Expiry before failure creates a notice stub on Spanner and returns should_enqueue=False.
    assert spanner_store.record_topup_session_expired(
        _WS_D, payment_intent_id="pi_sp_early", now=now, current_credits_microdollars=500
    ) is False
    early_stub = spanner_store.get_topup_failure_notice(_WS_D)
    assert early_stub is not None and early_stub.expired_payment_intent_ids == ["pi_sp_early"]
    assert early_stub.failure_event_created is None

    def _seed_spanner_claim_env(
        ws_id: str,
        user_id: str,
        *,
        total_credits: int = 1_000_000,
        role: str = "owner",
        email_verified: bool = True,
        disabled: bool = False,
        deleted: bool = False,
    ) -> None:
        spanner_store._write_entity(
            "workspace",
            ws_id,
            Workspace(id=ws_id, name=f"ws-{ws_id}", owner_user_id=user_id, deleted=deleted),
        )
        spanner_store._write_entity(
            "user",
            user_id,
            User(
                id=user_id,
                email=f"{user_id}@example.com",
                email_verified=email_verified,
                disabled=disabled,
            ),
        )
        spanner_store._write_entity(
            "member",
            f"{ws_id}#{user_id}",
            {"workspace_id": ws_id, "user_id": user_id, "role": role},
        )
        spanner_store._write_entity("credit", ws_id, CreditAccount(workspace_id=ws_id))
        fake_db.typed.setdefault("tr_credit_balance", {})[(ws_id, 0)] = {
            "workspace_id": ws_id,
            "shard": 0,
            "total_credits": total_credits,
            "total_usage": 0,
            "reserved": 0,
        }

    _seed_spanner_claim_env(_WS_1, _USR_1, total_credits=1_000_000)
    credit_version_before = fake_db.rows[("credit", _WS_1)].version
    commits_before = fake_db.commits
    recorded = spanner_store.record_topup_failure(
        _WS_1,
        payment_intent_id="pi_sp_1",
        failure_event_created=t_fail,
        failure_event_id="evt_sp_1",
        credit_amount_microdollars=15_000_000,
        credits_at_failure_microdollars=1_000_000,
        reason="expired_card",
        initiating_user_id=_USR_1,
    )
    assert recorded is not None
    assert recorded.credit_amount_microdollars == 15_000_000
    assert recorded.credits_at_failure_microdollars == 1_000_000
    assert recorded.reason == "expired_card"
    assert recorded.payment_intent_id == "pi_sp_1"
    assert recorded.failure_event_created == t_fail
    assert recorded.failure_event_id == "evt_sp_1"
    assert recorded.failed_at == "2026-12-15T11:55:00Z"
    assert recorded.initiating_user_id == _USR_1
    assert recorded.initiating_user_invalid is False
    assert fake_db.commits == commits_before + 1
    assert fake_db.rows[("credit", _WS_1)].version == credit_version_before
    assert (TOPUP_FAILURE_NOTICE_KIND, _WS_1) in fake_db.rows

    # Stale, duplicate, and smaller-event-id tie leave the stored row untouched; larger-event-id tie wins.
    assert spanner_store.record_topup_failure(
        _WS_1,
        payment_intent_id="pi_sp_stale",
        failure_event_created=t_fail - 1,
        failure_event_id="evt_sp_9",
        credit_amount_microdollars=5_000_000,
        credits_at_failure_microdollars=1_000_000,
        reason="card_declined",
        initiating_user_id=None,
    ) is None
    assert spanner_store.record_topup_failure(
        _WS_1,
        payment_intent_id="pi_sp_1",
        failure_event_created=t_fail,
        failure_event_id="evt_sp_1",
        credit_amount_microdollars=15_000_000,
        credits_at_failure_microdollars=9_999_999,
        reason="expired_card",
        initiating_user_id=_USR_1,
    ) is None
    tie_winner = spanner_store.record_topup_failure(
        _WS_1,
        payment_intent_id="pi_sp_1",
        failure_event_created=t_fail,
        failure_event_id="evt_sp_2",
        credit_amount_microdollars=15_000_000,
        credits_at_failure_microdollars=1_000_000,
        reason="expired_card",
        initiating_user_id=_USR_1,
    )
    assert tie_winner is not None and tie_winner.failure_event_id == "evt_sp_2"
    assert spanner_store.record_topup_session_expired(
        _WS_1, payment_intent_id="pi_sp_1", now=now, current_credits_microdollars=1_000_000
    ) is True
    assert spanner_store.record_topup_session_expired(
        _WS_1, payment_intent_id="pi_sp_1", now=now, current_credits_microdollars=1_000_001
    ) is False
    assert fake_db.rows[("credit", _WS_1)].version == credit_version_before

    # Spanner claim_topup_failure_email runs in one transaction reading & writing notice and user keys.
    txn_events: list[tuple[int, str, tuple[str, str]]] = []
    txn_counter = 0
    orig_run_tx = spanner_store._run_in_transaction
    orig_read_tx = spanner_store._read_entity_tx
    orig_write_tx = spanner_store._write_entity_tx

    def _tracked_run_tx(fn: Any, **kw: Any) -> Any:
        nonlocal txn_counter
        txn_counter += 1
        return orig_run_tx(fn, **kw)

    def _tracked_read_tx(txn: Any, kind: str, entity_id: str, cls: Any) -> Any:
        txn_events.append((txn_counter, "read", (kind, entity_id)))
        return orig_read_tx(txn, kind, entity_id, cls)

    def _tracked_write_tx(txn: Any, kind: str, entity_id: str, value: Any) -> None:
        txn_events.append((txn_counter, "write", (kind, entity_id)))
        orig_write_tx(txn, kind, entity_id, value)

    spanner_store._run_in_transaction = _tracked_run_tx
    spanner_store._read_entity_tx = _tracked_read_tx
    spanner_store._write_entity_tx = _tracked_write_tx
    # Wrong PI, wrong failure_event_id, expiry, mismatched email, or ledger rise fail without writing or consuming cooldown.
    sp_email = f"{_USR_1}@example.com"
    assert spanner_store.claim_topup_failure_email(
        _WS_1, _USR_1, "pi_other", now, expected_failure_event_id="evt_sp_2", expected_recipient_email=sp_email
    ) is None
    assert spanner_store.claim_topup_failure_email(
        _WS_1, _USR_1, "pi_sp_1", now, expected_failure_event_id="evt_sp_1", expected_recipient_email=sp_email
    ) is None
    assert spanner_store.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_sp_1",
        now + dt.timedelta(hours=24),
        expected_failure_event_id="evt_sp_2",
        expected_recipient_email=sp_email,
    ) is None
    assert spanner_store.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_sp_1",
        now,
        expected_failure_event_id="evt_sp_2",
        expected_recipient_email="wrong@example.com",
    ) is None
    fake_db.typed["tr_credit_balance"][(_WS_1, 0)]["total_credits"] = 1_000_001
    assert spanner_store.claim_topup_failure_email(
        _WS_1, _USR_1, "pi_sp_1", now, expected_failure_event_id="evt_sp_2", expected_recipient_email=sp_email
    ) is None
    fake_db.typed["tr_credit_balance"][(_WS_1, 0)]["total_credits"] = 1_000_000
    txn_events.clear()
    txn_counter = 0
    claim_sp = spanner_store.claim_topup_failure_email(
        _WS_1, _USR_1, "pi_sp_1", now, expected_failure_event_id="evt_sp_2", expected_recipient_email=sp_email
    )
    assert isinstance(claim_sp, TopupFailureEmailClaim)
    assert claim_sp.previous_last_sent_at is None
    assert claim_sp.claimed_at in claim_sp.token and "pi_sp_1" in claim_sp.token
    assert txn_counter == 1
    assert txn_events == [
        (1, "read", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "read", ("workspace", _WS_1)),
        (1, "read", ("member", f"{_WS_1}#{_USR_1}")),
        (1, "read", ("user", _USR_1)),
        (1, "read", ("credit", _WS_1)),
        (1, "read", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
        (1, "write", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "write", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
    ]
    fetched = spanner_store.get_topup_failure_notice(_WS_1)
    assert fetched is not None and fetched.emailed_payment_intent_ids == ["pi_sp_1"]
    assert fetched.emailed_payment_intent_tokens == {"pi_sp_1": claim_sp.token}
    # Second authorized user cannot claim the same PI (even without cooldown).
    other_user = str(uuid.uuid4())
    spanner_store._write_entity(
        "user", other_user, User(id=other_user, email="other@example.com", email_verified=True)
    )
    spanner_store._write_entity(
        "member", f"{_WS_1}#{other_user}", {"workspace_id": _WS_1, "user_id": other_user, "role": "admin"}
    )
    assert spanner_store.claim_topup_failure_email(
        _WS_1,
        other_user,
        "pi_sp_1",
        now,
        expected_failure_event_id="evt_sp_2",
        expected_recipient_email="other@example.com",
    ) is None
    # Release runs in one transaction and removes the PI + restores last_sent_at.
    txn_events.clear()
    txn_counter = 0
    spanner_store.release_topup_failure_email_claim(
        _WS_1,
        _USR_1,
        "pi_sp_1",
        claim_token=claim_sp.token,
        previous_last_sent_at=claim_sp.previous_last_sent_at,
    )
    assert txn_counter == 1
    assert txn_events == [
        (1, "read", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "read", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
        (1, "write", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "write", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
    ]
    reclaimed_sp = spanner_store.claim_topup_failure_email(
        _WS_1, _USR_1, "pi_sp_1", now, expected_failure_event_id="evt_sp_2", expected_recipient_email=sp_email
    )
    assert reclaimed_sp is not None and reclaimed_sp.token != claim_sp.token
    # Same user is blocked by rolling 6h cooldown for a newer PI, then allowed at +6h.
    t_fail2 = int((now + dt.timedelta(hours=1)).timestamp())
    spanner_store.record_topup_failure(
        _WS_1,
        payment_intent_id="pi_sp_2",
        failure_event_created=t_fail2,
        failure_event_id="evt_sp_3",
        credit_amount_microdollars=15_000_000,
        credits_at_failure_microdollars=1_000_000,
        reason="card_declined",
        initiating_user_id=_USR_1,
    )
    assert spanner_store.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_sp_2",
        now + dt.timedelta(hours=5, minutes=59),
        expected_failure_event_id="evt_sp_3",
        expected_recipient_email=sp_email,
    ) is None
    claim_sp_2 = spanner_store.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_sp_2",
        now + dt.timedelta(hours=6),
        expected_failure_event_id="evt_sp_3",
        expected_recipient_email=sp_email,
    )
    assert claim_sp_2 is not None and claim_sp_2.previous_last_sent_at == reclaimed_sp.claimed_at
    # Release with a stale token does not clobber last_sent_at OR remove pi_sp_2, and performs no writes.
    txn_events.clear()
    spanner_store.release_topup_failure_email_claim(
        _WS_1, _USR_1, "pi_sp_2", claim_token=claim_sp.token, previous_last_sent_at=None
    )
    assert [ev for ev in txn_events if ev[1] == "write"] == []
    user_row = spanner_store._read_entity(TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1, dict)
    assert user_row is not None and user_row["last_sent_at"] == claim_sp_2.claimed_at
    notice_after_stale = spanner_store.get_topup_failure_notice(_WS_1)
    assert notice_after_stale is not None and notice_after_stale.emailed_payment_intent_ids == ["pi_sp_1", "pi_sp_2"]
    assert notice_after_stale.emailed_payment_intent_tokens["pi_sp_2"] == claim_sp_2.token
    # Unauthorized member/user/mismatched email/deleted workspace rejected inside claim tx on Spanner.
    spanner_store.record_topup_failure(
        _WS_1,
        payment_intent_id="pi_sp_3",
        failure_event_created=t_fail2 + 60,
        failure_event_id="evt_sp_4",
        credit_amount_microdollars=15_000_000,
        credits_at_failure_microdollars=1_000_000,
        reason="card_declined",
        initiating_user_id=_USR_1,
    )
    spanner_store._write_entity(
        "user", _USR_1, User(id=_USR_1, email="u@example.com", email_verified=True, disabled=False)
    )
    txn_events.clear()
    assert spanner_store.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_sp_3",
        now + dt.timedelta(hours=12),
        expected_failure_event_id="evt_sp_4",
        expected_recipient_email="other-addr@example.com",
    ) is None
    assert any(ev[1:] == ("read", ("user", _USR_1)) for ev in txn_events)
    assert [ev for ev in txn_events if ev[1] == "write"] == []
    spanner_store._write_entity(
        "user", _USR_1, User(id=_USR_1, email="u@example.com", email_verified=False)
    )
    assert spanner_store.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_sp_3",
        now + dt.timedelta(hours=12),
        expected_failure_event_id="evt_sp_4",
        expected_recipient_email="u@example.com",
    ) is None
    spanner_store._write_entity(
        "user", _USR_1, User(id=_USR_1, email="u@example.com", email_verified=True, disabled=True)
    )
    assert spanner_store.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_sp_3",
        now + dt.timedelta(hours=12),
        expected_failure_event_id="evt_sp_4",
        expected_recipient_email="u@example.com",
    ) is None
    spanner_store._write_entity(
        "user", _USR_1, User(id=_USR_1, email="u@example.com", email_verified=True, disabled=False)
    )
    spanner_store._write_entity(
        "member", f"{_WS_1}#{_USR_1}", {"workspace_id": _WS_1, "user_id": _USR_1, "role": "member"}
    )
    assert spanner_store.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_sp_3",
        now + dt.timedelta(hours=12),
        expected_failure_event_id="evt_sp_4",
        expected_recipient_email="u@example.com",
    ) is None

    # Lightweight PostgresStore check using an in-memory tr_entities map supporting FOR UPDATE and ON CONFLICT.
    pg = PostgresStore.__new__(PostgresStore)
    rows: dict[tuple[str, str], str] = {
        ("credit", _WS_1): json.dumps({"workspace_id": _WS_1, "shard_count": 1}),
        ("credit", "ws_pg_legacy"): json.dumps(
            {
                "workspace_id": "ws_pg_legacy",
                "shard_count": 1,
                "last_topup_failed_at": "2026-12-15T09:00:00Z",
                "last_topup_failed_amount_cents": 2659,
                "last_topup_failed_reason": "card_declined",
            }
        ),
        ("workspace", _WS_1): json.dumps(
            {"id": _WS_1, "name": "pg-ws", "owner_user_id": _USR_1, "deleted": False}
        ),
        ("user", _USR_1): json.dumps(
            {"id": _USR_1, "email": "pg@example.com", "email_verified": True, "disabled": False}
        ),
        ("member", f"{_WS_1}#{_USR_1}"): json.dumps(
            {"workspace_id": _WS_1, "user_id": _USR_1, "role": "admin"}
        ),
        ("user", other_user): json.dumps(
            {"id": other_user, "email": "pg-other@example.com", "email_verified": True, "disabled": False}
        ),
        ("member", f"{_WS_1}#{other_user}"): json.dumps(
            {"workspace_id": _WS_1, "user_id": other_user, "role": "admin"}
        ),
        ("member", f"{_WS_1}#member-1"): json.dumps(
            {"workspace_id": _WS_1, "user_id": "member-1", "role": "member"}
        ),
    }
    pg_balances: dict[str, int] = {_WS_1: 500_000}
    pg_ops: list[tuple[int, str, tuple[str, str]]] = []
    pg_tx_count = 0
    inject_race_row: dict[tuple[str, str], str] = {}

    class _FakeConn:
        def execute(self, sql: str, params: tuple[Any, ...]) -> Any:
            if "FROM tr_credit_balance WHERE workspace_id = %s" in sql:
                ws_key = str(params[0])
                shard_count = int(params[1])
                pg_ops.append(
                    (pg_tx_count, "select_balance_locked" if " FOR " in sql else "select_balance", ("tr_credit_balance", ws_key))
                )
                total = pg_balances.get(ws_key)
                result_rows = [(0, total, 0, 0)] if (total is not None and shard_count == 1) else []
                return SimpleNamespace(fetchall=lambda: result_rows)
            key = (str(params[0]), str(params[1]))
            if sql.startswith("SELECT body FROM tr_entities"):
                op = "select_for_update" if "FOR UPDATE" in sql else "select"
                pg_ops.append((pg_tx_count, op, key))
                raw = rows.get(key)
                return SimpleNamespace(fetchone=lambda: (raw,) if raw is not None else None)
            if sql.startswith("INSERT INTO tr_entities") and "DO NOTHING" in sql:
                pg_ops.append((pg_tx_count, "insert_once", key))
                if key in inject_race_row:
                    rows[key] = inject_race_row.pop(key)
                    return SimpleNamespace(rowcount=0)
                if key in rows:
                    return SimpleNamespace(rowcount=0)
                rows[key] = str(params[2])
                return SimpleNamespace(rowcount=1)
            if sql.startswith("INSERT INTO tr_entities") and "DO UPDATE" in sql:
                pg_ops.append((pg_tx_count, "upsert", key))
                rows[key] = str(params[2])
                return SimpleNamespace(rowcount=1)
            raise AssertionError(f"Unexpected SQL: {sql}")

    conn = _FakeConn()

    def _pg_run_tx(fn: Any) -> Any:
        nonlocal pg_tx_count
        pg_tx_count += 1
        return fn(conn)

    pg._run_transaction = _pg_run_tx  # type: ignore[method-assign,assignment]
    legacy_pg = pg.get_credit_account("ws_pg_legacy")
    assert legacy_pg == CreditAccount(workspace_id="ws_pg_legacy", shard_count=1)
    assert pg.user_can_manage(_USR_1, _WS_1) is True
    assert pg.user_can_manage("member-1", _WS_1) is False
    assert pg.user_can_manage("absent-1", _WS_1) is False

    # Expiry arriving before failure creates the notice stub; matching failure preserves it.
    pg_ops.clear()
    pg_tx_count = 0
    assert pg.record_topup_session_expired(
        _WS_1, payment_intent_id="pi_pg_1", now=now, current_credits_microdollars=500_000
    ) is False
    assert pg_tx_count == 1
    assert pg_ops == [
        (1, "select_for_update", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "insert_once", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
    ]
    pg_rec = pg.record_topup_failure(
        _WS_1,
        payment_intent_id="pi_pg_1",
        failure_event_created=t_fail,
        failure_event_id="evt_pg_1",
        credit_amount_microdollars=20_000_000,
        credits_at_failure_microdollars=500_000,
        reason="do_not_honor",
        initiating_user_id=_USR_1,
    )
    assert pg_rec is not None and pg_rec.expired_payment_intent_ids == ["pi_pg_1"]
    assert pg_rec.credits_at_failure_microdollars == 500_000
    assert pg_rec.failed_at == "2026-12-15T11:55:00Z"
    assert pg.record_topup_failure(
        _WS_1,
        payment_intent_id="pi_pg_old",
        failure_event_created=t_fail - 1,
        failure_event_id="evt_pg_9",
        credit_amount_microdollars=10_000_000,
        credits_at_failure_microdollars=500_000,
        reason="card_declined",
        initiating_user_id=None,
    ) is None
    assert json.loads(rows[("credit", _WS_1)]) == {"workspace_id": _WS_1, "shard_count": 1}

    pg_ops.clear()
    pg_tx_count = 0
    pg_claim = pg.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_pg_1",
        now,
        expected_failure_event_id="evt_pg_1",
        expected_recipient_email="pg@example.com",
    )
    assert pg_claim is not None and pg_claim.previous_last_sent_at is None
    assert pg_tx_count == 1
    assert pg_ops == [
        (1, "select_for_update", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "select", ("workspace", _WS_1)),
        (1, "select", ("user", _USR_1)),
        (1, "select", ("member", f"{_WS_1}#{_USR_1}")),
        (1, "select", ("credit", _WS_1)),
        (1, "select_balance", ("tr_credit_balance", _WS_1)),
        (1, "select_for_update", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
        (1, "insert_once", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
        (1, "upsert", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
    ]
    # Already emailed PI rejects immediately on the notice row (even for another authorized user).
    pg_ops.clear()
    pg_tx_count = 0
    assert pg.claim_topup_failure_email(
        _WS_1,
        other_user,
        "pi_pg_1",
        now,
        expected_failure_event_id="evt_pg_1",
        expected_recipient_email="pg-other@example.com",
    ) is None
    assert pg_tx_count == 1
    assert pg_ops == [(1, "select_for_update", (TOPUP_FAILURE_NOTICE_KIND, _WS_1))]
    assert pg.record_topup_session_expired(
        _WS_1, payment_intent_id="pi_pg_1", now=now, current_credits_microdollars=500_000
    ) is False

    # Newer PI is blocked by 6h cooldown until +6h.
    pg.record_topup_failure(
        _WS_1,
        payment_intent_id="pi_pg_2",
        failure_event_created=t_fail + 60,
        failure_event_id="evt_pg_2",
        credit_amount_microdollars=20_000_000,
        credits_at_failure_microdollars=500_000,
        reason="do_not_honor",
        initiating_user_id=_USR_1,
    )
    pg_ops.clear()
    pg_tx_count = 0
    assert pg.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_pg_2",
        now + dt.timedelta(hours=1),
        expected_failure_event_id="evt_pg_2",
        expected_recipient_email="pg@example.com",
    ) is None
    assert pg_tx_count == 1
    assert pg_ops == [
        (1, "select_for_update", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "select", ("workspace", _WS_1)),
        (1, "select", ("user", _USR_1)),
        (1, "select", ("member", f"{_WS_1}#{_USR_1}")),
        (1, "select", ("credit", _WS_1)),
        (1, "select_balance", ("tr_credit_balance", _WS_1)),
        (1, "select_for_update", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
    ]
    pg_ops.clear()
    pg_tx_count = 0
    pg_claim_2 = pg.claim_topup_failure_email(
        _WS_1,
        _USR_1,
        "pi_pg_2",
        now + dt.timedelta(hours=6),
        expected_failure_event_id="evt_pg_2",
        expected_recipient_email="pg@example.com",
    )
    assert pg_claim_2 is not None and pg_claim_2.previous_last_sent_at == pg_claim.claimed_at
    assert pg_tx_count == 1
    assert pg_ops == [
        (1, "select_for_update", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "select", ("workspace", _WS_1)),
        (1, "select", ("user", _USR_1)),
        (1, "select", ("member", f"{_WS_1}#{_USR_1}")),
        (1, "select", ("credit", _WS_1)),
        (1, "select_balance", ("tr_credit_balance", _WS_1)),
        (1, "select_for_update", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
        (1, "upsert", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "upsert", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
    ]
    # Release runs in one transaction locking notice then user and restoring previous last_sent_at.
    pg_ops.clear()
    pg_tx_count = 0
    pg.release_topup_failure_email_claim(
        _WS_1,
        _USR_1,
        "pi_pg_2",
        claim_token=pg_claim_2.token,
        previous_last_sent_at=pg_claim_2.previous_last_sent_at,
    )
    assert pg_tx_count == 1
    assert pg_ops == [
        (1, "select_for_update", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "select_for_update", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
        (1, "upsert", (TOPUP_FAILURE_NOTICE_KIND, _WS_1)),
        (1, "upsert", (TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)),
    ]
    pg_after_rel = pg.get_topup_failure_notice(_WS_1)
    assert pg_after_rel is not None and pg_after_rel.emailed_payment_intent_ids == ["pi_pg_1"]
    assert pg_after_rel.emailed_payment_intent_tokens == {"pi_pg_1": pg_claim.token}
    assert json.loads(rows[(TOPUP_FAILURE_EMAIL_USER_KIND, _USR_1)])["last_sent_at"] == pg_claim.claimed_at

    # Simulated absent-row race under READ COMMITTED: concurrent user INSERT wins before ours;
    # the notice row must NOT be marked emailed.
    raced_ws = str(uuid.uuid4())
    raced_user = str(uuid.uuid4())
    rows[("workspace", raced_ws)] = json.dumps(
        {"id": raced_ws, "name": "raced-ws", "owner_user_id": raced_user, "deleted": False}
    )
    rows[("user", raced_user)] = json.dumps(
        {"id": raced_user, "email": "raced@example.com", "email_verified": True, "disabled": False}
    )
    rows[("member", f"{raced_ws}#{raced_user}")] = json.dumps(
        {"workspace_id": raced_ws, "user_id": raced_user, "role": "owner"}
    )
    rows[("credit", raced_ws)] = json.dumps({"workspace_id": raced_ws, "shard_count": 1})
    pg_balances[raced_ws] = 0
    pg.record_topup_failure(
        raced_ws,
        payment_intent_id="pi_loser",
        failure_event_created=t_fail,
        failure_event_id="evt_pg_race",
        credit_amount_microdollars=20_000_000,
        credits_at_failure_microdollars=0,
        reason="card_declined",
        initiating_user_id=raced_user,
    )
    inject_race_row[(TOPUP_FAILURE_EMAIL_USER_KIND, raced_user)] = json.dumps(
        {
            "user_id": raced_user,
            "last_sent_at": "2026-12-15T12:00:00Z",
        }
    )
    pg_ops.clear()
    pg_tx_count = 0
    assert pg.claim_topup_failure_email(
        raced_ws,
        raced_user,
        "pi_loser",
        now,
        expected_failure_event_id="evt_pg_race",
        expected_recipient_email="raced@example.com",
    ) is None
    assert pg_tx_count == 1
    assert pg_ops == [
        (1, "select_for_update", (TOPUP_FAILURE_NOTICE_KIND, raced_ws)),
        (1, "select", ("workspace", raced_ws)),
        (1, "select", ("user", raced_user)),
        (1, "select", ("member", f"{raced_ws}#{raced_user}")),
        (1, "select", ("credit", raced_ws)),
        (1, "select_balance", ("tr_credit_balance", raced_ws)),
        (1, "select_for_update", (TOPUP_FAILURE_EMAIL_USER_KIND, raced_user)),
        (1, "insert_once", (TOPUP_FAILURE_EMAIL_USER_KIND, raced_user)),
        (1, "select_for_update", (TOPUP_FAILURE_EMAIL_USER_KIND, raced_user)),
    ]
    raced_notice = pg.get_topup_failure_notice(raced_ws)
    assert raced_notice is not None and raced_notice.emailed_payment_intent_ids == []


# ---------------------------------------------------------------------------
# Part 3b: Checkout session expiry and Link on/off test
# ---------------------------------------------------------------------------


def _capture_checkout(
    monkeypatch: pytest.MonkeyPatch,
    *,
    workspace_id: str,
    payment_method: Any = "auto",
    settings: Settings,
    now_ts: float = 1_765_800_000.0,
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def _create(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_cap", "url": "https://checkout.stripe.test/cs_cap"}

    monkeypatch.setattr(stripe_billing.time, "time", lambda: now_ts)
    monkeypatch.setattr(stripe_billing.stripe.checkout.Session, "create", _create)
    stripe_billing.create_checkout_session(
        body=CheckoutRequest(amount=25, payment_method=payment_method),
        workspace_id=workspace_id,
        initiating_user_id=None,
        customer_email=None,
        customer_id=None,
        settings=settings,
    )
    return captured


def test_checkout_session_expires_at_for_card_and_dynamic_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = STORE.ensure_user("expiry-checkout@example.com")
    workspace_id = STORE.list_workspaces_for_user(user.id)[0].id
    settings = Settings(environment="test", stripe_secret_key="sk_test_exp")  # noqa: S106
    now_ts = 1_765_800_123.7
    expected_expiry = int(now_ts) + stripe_billing.CARD_CHECKOUT_EXPIRY_MINUTES * 60
    assert stripe_billing.CARD_CHECKOUT_EXPIRY_MINUTES == 60

    for method in ("auto", "card"):
        captured = _capture_checkout(
            monkeypatch, workspace_id=workspace_id, payment_method=method, settings=settings, now_ts=now_ts
        )
        assert captured["expires_at"] == expected_expiry, method

    for method in ("stablecoin", "crypto", "usdc", "ach", "bank", "us_bank_account"):
        captured = _capture_checkout(
            monkeypatch, workspace_id=workspace_id, payment_method=method, settings=settings, now_ts=now_ts
        )
        assert "expires_at" not in captured, method

    # Setup sessions keep Stripe's default lifetime.
    setup_captured: dict[str, Any] = {}
    monkeypatch.setattr(
        stripe_billing.stripe.checkout.Session,
        "create",
        lambda **kwargs: setup_captured.update(kwargs) or {"id": "cs_set", "url": "https://checkout.stripe.test/s"},
    )
    stripe_billing.create_payment_method_session(
        workspace_id=workspace_id,
        customer_email=None,
        customer_id="cus_existing",
        success_url="https://router.example.com/ok",
        cancel_url="https://router.example.com/cancel",
        settings=settings,
    )
    assert "expires_at" not in setup_captured


def test_checkout_link_settings_defaults_env_and_clamping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default = Settings(environment="test")
    assert default.stripe_no_link_payment_method_configuration == ""
    assert default.stripe_no_link_test_percent == 0
    assert Settings(environment="test", stripe_no_link_test_percent=-25).stripe_no_link_test_percent == 0
    assert Settings(environment="test", stripe_no_link_test_percent=150).stripe_no_link_test_percent == 100
    assert (
        Settings(
            environment="test", stripe_no_link_payment_method_configuration="  pmc_abc  "
        ).stripe_no_link_payment_method_configuration
        == "pmc_abc"
    )
    monkeypatch.setenv("TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION", "pmc_env")
    monkeypatch.setenv("TR_STRIPE_NO_LINK_TEST_PERCENT", "120")
    from_env = Settings(environment="test")
    assert from_env.stripe_no_link_payment_method_configuration == "pmc_env"
    assert from_env.stripe_no_link_test_percent == 100


def test_checkout_link_test_assignment_paths_and_axiom_events(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = STORE.ensure_user("link-test@example.com")
    workspace_id = STORE.list_workspaces_for_user(user.id)[0].id

    # Off by default, percent 0, and empty config id leave session untouched.
    for cfg_id, pct in (("", 0), ("pmc_nolink", 0), ("", 100), ("   ", 50)):
        settings = Settings(
            environment="test",
            stripe_secret_key="sk_test_link",  # noqa: S106
            stripe_no_link_payment_method_configuration=cfg_id,
            stripe_no_link_test_percent=pct,
        )
        captured = _capture_checkout(monkeypatch, workspace_id=workspace_id, payment_method="auto", settings=settings)
        assert "payment_method_configuration" not in captured
        assert "tr_checkout_link_arm" not in captured["metadata"]
        assert "tr_checkout_link_arm" not in captured["payment_intent_data"]["metadata"]

    # Percent 100 assigns every dynamic session to no_link with payment_method_configuration.
    full_settings = Settings(
        environment="test",
        stripe_secret_key="sk_test_link",  # noqa: S106
        stripe_no_link_payment_method_configuration="pmc_nolink",
        stripe_no_link_test_percent=100,
    )
    for idx in range(5):
        u = STORE.ensure_user(f"link-100-{idx}@example.com")
        ws = STORE.list_workspaces_for_user(u.id)[0].id
        captured = _capture_checkout(monkeypatch, workspace_id=ws, payment_method="auto", settings=full_settings)
        assert captured["payment_method_configuration"] == "pmc_nolink"
        assert "payment_method_types" not in captured
        assert captured["metadata"]["tr_checkout_link_arm"] == "no_link"
        assert captured["payment_intent_data"]["metadata"]["tr_checkout_link_arm"] == "no_link"

    # Crypto, ACH, and explicit card-only paths never get the configuration or metadata key.
    for method in ("card", "stablecoin", "crypto", "usdc", "ach", "bank", "us_bank_account"):
        captured = _capture_checkout(monkeypatch, workspace_id=workspace_id, payment_method=method, settings=full_settings)
        assert "payment_method_configuration" not in captured, method
        assert "tr_checkout_link_arm" not in captured["metadata"], method
        assert "tr_checkout_link_arm" not in captured["payment_intent_data"]["metadata"], method

    # Control ("link") arm gets metadata but no payment_method_configuration.
    def _link_bucket(ws_id: str) -> int:
        return int(hashlib.sha256(b"link-test-v1:" + ws_id.encode()).hexdigest(), 16) % 100

    control_ws = workspace_id
    for i in range(1, 200):
        if _link_bucket(control_ws) >= 50:
            break
        u_ctrl = STORE.ensure_user(f"link-ctrl-{i}@example.com")
        control_ws = STORE.list_workspaces_for_user(u_ctrl.id)[0].id
    assert _link_bucket(control_ws) >= 50
    half_settings = Settings(
        environment="test",
        stripe_secret_key="sk_test_link",  # noqa: S106
        stripe_no_link_payment_method_configuration="pmc_nolink",
        stripe_no_link_test_percent=50,
    )
    ctrl_captured = _capture_checkout(monkeypatch, workspace_id=control_ws, payment_method="auto", settings=half_settings)
    assert "payment_method_configuration" not in ctrl_captured
    assert ctrl_captured["metadata"]["tr_checkout_link_arm"] == "link"
    assert ctrl_captured["payment_intent_data"]["metadata"]["tr_checkout_link_arm"] == "link"

    # Assignment is deterministic, matches the specified hash, and roughly splits 50/50.
    no_link_count = 0
    for i in range(2000):
        ws_id = f"ws-split-{i}"
        expected = (
            "no_link"
            if int(hashlib.sha256(b"link-test-v1:" + ws_id.encode()).hexdigest(), 16) % 100 < 50
            else "link"
        )
        arm = stripe_billing.assign_checkout_link_arm(ws_id, 50)
        assert arm == expected
        assert stripe_billing.assign_checkout_link_arm(ws_id, 50) == arm
        if arm == "no_link":
            no_link_count += 1
    assert 850 <= no_link_count <= 1150

    # stripe_outcome_log emits checkout_link_arm when present and omits it when absent.
    for arm_val in ("link", "no_link"):
        extracted = stripe_outcome_log.extract_stripe_event(
            {
                "id": f"evt_arm_{arm_val}",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": "cs_arm",
                        "mode": "payment",
                        "status": "complete",
                        "amount_total": 2659,
                        "metadata": {"workspace_id": _WS_1, "tr_checkout_link_arm": arm_val},
                    }
                },
            }
        )
        assert extracted is not None and extracted[1]["checkout_link_arm"] == arm_val
    extracted_none = stripe_outcome_log.extract_stripe_event(
        {
            "id": "evt_arm_none",
            "type": "checkout.session.completed",
            "data": {"object": {"id": "cs_arm", "mode": "payment", "metadata": {"workspace_id": _WS_1}}},
        }
    )
    assert extracted_none is not None and "checkout_link_arm" not in extracted_none[1]

    # acquisition.checkout_started includes checkout_link_arm when active and omits it when off.
    for suffix, cfg_settings, expected_arm in (
        ("on", full_settings, "no_link"),
        ("off", Settings(environment="test", stripe_secret_key="sk_test_link"), None),  # noqa: S106
    ):
        u_acq = STORE.ensure_user(f"link-acq-{suffix}@example.com")
        ws_acq = STORE.list_workspaces_for_user(u_acq.id)[0].id
        STORE.create_acquisition_attribution(
            AcquisitionAttribution(
                workspace_id=ws_acq,
                anonymous_id="a" * 32,
                first_touch={"utm_source": "direct", "utm_medium": "none"},
                last_touch={"utm_source": "direct", "utm_medium": "none"},
                signup_provider="email",
                starter_credit_microdollars=0,
                signup_at="2026-12-15T00:00:00Z",
                milestones={},
            )
        )
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=acquisition.__name__):
            _capture_checkout(monkeypatch, workspace_id=ws_acq, payment_method="auto", settings=cfg_settings)
        started = [r for r in caplog.records if r.message == "acquisition.checkout_started"]
        assert len(started) == 1
        if expected_arm is None:
            assert not hasattr(started[0], "checkout_link_arm")
        else:
            assert started[0].checkout_link_arm == expected_arm  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Part 2: Routable webhook logging
# ---------------------------------------------------------------------------


def _routable_settings() -> Settings:
    return Settings(
        environment="test",
        routable_enabled=True,
        routable_api_token="rt-token",  # noqa: S106
        routable_webhook_secret="rt-secret",  # noqa: S106
        routable_company_id="co-tr",
        routable_team_member_id="tm-1",
        routable_withdraw_from_account_id="acct-1",
        routable_api_base_url="https://api.routable.test",
    )


def _signed_routable(settings: Settings, payload: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload, separators=(",", ":")).encode()
    ts = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    sig = hmac.new(str(settings.routable_webhook_secret).encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return body, {
        "Content-Type": "application/json",
        "Routable-Signature-Timestamp": ts,
        "Routable-Signature": sig,
    }


@pytest.mark.parametrize("raising_logger", [False, True], ids=["logs", "raising_logger"])
def test_routable_webhook_logs_success_and_503_without_pii(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    raising_logger: bool,
) -> None:
    settings = _routable_settings()
    client = TestClient(create_app(settings, init_observability=False, configure_store_arg=False))
    user = STORE.ensure_user("creator-log@example.com")
    payout_id = new_payout_id()
    amount = 100 * MICRODOLLARS_PER_DOLLAR
    assert STORE.credit_user_earnings(user.id, amount, f"fund:{payout_id}")
    cashout = EarningsCashout(
        id=payout_id,
        user_id=user.id,
        amount_microdollars=amount,
        state="reserved",
        balance_status="reserved",
        idempotency_fingerprint=payout_request_fingerprint(
            user_id=user.id,
            amount_microdollars=amount,
            routable_company_id="co-creator",
            payment_method_id="pm-bank",
        ),
        routable_idempotency_key=f"rk-{payout_id}",
        external_id=f"ext-{payout_id}",
        routable_company_id="co-creator",
        payment_method_id="pm-bank",
    )
    STORE.reserve_earnings_cashout(cashout, idempotency_entity_id=payout_idempotency_entity_id(user.id, payout_id))

    class _FakeRoutable:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        async def retrieve_payable(self, payable_id: str) -> dict[str, Any]:
            if payable_id == "pay-boom":
                raise RoutableAPIError("transport_error")
            if payable_id == "pay-orphan":
                return {"id": "pay-orphan", "status": "PROCESSING", "amount": "50.00", "currency_code": "USD"}
            return {
                "id": payable_id,
                "external_id": cashout.external_id,
                "status": "COMPLETED",
                "amount": "100.00",
                "currency_code": "USD",
                "pay_to_company_name": "Secret Creator LLC",
                "email": "secret-creator@example.com",
                "bank_account_number": "000123456789",
            }

    monkeypatch.setattr(routable_route, "RoutableClient", _FakeRoutable)

    # Invalid signature logs nothing.
    body, headers = _signed_routable(
        settings,
        {"event_name": "payable.status_changed", "event_resource": "payable", "company_id": "co-tr", "object_id": "pay-1"},
    )
    with caplog.at_level(logging.INFO, logger=routable_route.__name__):
        assert client.post("/v1/internal/routable/webhook", content=body, headers={**headers, "Routable-Signature": "bad"}).status_code == 401
    assert caplog.records == []

    if raising_logger:
        # A handler that raises must not change the response or the reconciliation.
        emitted: list[str] = []

        class _RaisingHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                emitted.append(record.getMessage())
                raise RuntimeError("log sink down")

        raising = _RaisingHandler(level=logging.NOTSET)
        monkeypatch.setattr(routable_route.log, "level", logging.DEBUG)
        routable_route.log.manager._clear_cache()  # type: ignore[attr-defined]
        routable_route.log.addHandler(raising)
        try:
            resp = client.post("/v1/internal/routable/webhook", content=body, headers=headers)
        finally:
            routable_route.log.removeHandler(raising)
        assert resp.status_code == 200
        assert "routable.payable_status" in emitted
        settled = STORE.get_earnings_cashout_by_external_id(cashout.external_id)
        assert settled is not None and settled.state == "completed"
        return

    # Success path logs received + payable_status without PII.
    with caplog.at_level(logging.INFO, logger=routable_route.__name__):
        resp = client.post("/v1/internal/routable/webhook", content=body, headers=headers)
    assert resp.status_code == 200
    received = [r for r in caplog.records if r.message == "routable.webhook_received"]
    status_logs = [r for r in caplog.records if r.message == "routable.payable_status"]
    assert len(received) == 1
    assert received[0].routable_event_resource == "payable"  # type: ignore[attr-defined]
    assert received[0].routable_event_type == "payable.status_changed"  # type: ignore[attr-defined]
    assert received[0].routable_object_id_fingerprint == hashlib.sha256(b"pay-1").hexdigest()[:16]  # type: ignore[attr-defined]
    assert not hasattr(received[0], "routable_object_id")
    assert len(status_logs) == 1
    assert status_logs[0].routable_payable_id_fingerprint == hashlib.sha256(b"pay-1").hexdigest()[:16]  # type: ignore[attr-defined]
    assert not hasattr(status_logs[0], "routable_payable_id")
    assert status_logs[0].routable_status == "completed"  # type: ignore[attr-defined]
    assert status_logs[0].routable_amount == "100.00"  # type: ignore[attr-defined]
    assert status_logs[0].currency == "usd"  # type: ignore[attr-defined]
    assert status_logs[0].cashout_id == cashout.id  # type: ignore[attr-defined]
    assert status_logs[0].user_id == user.id  # type: ignore[attr-defined]
    assert (
        status_logs[0].routable_external_id_fingerprint  # type: ignore[attr-defined]
        == hashlib.sha256(cashout.external_id.encode("utf-8")).hexdigest()[:16]
    )
    assert not hasattr(status_logs[0], "routable_external_id")
    serialized = json.dumps({k: str(v) for k, v in status_logs[0].__dict__.items()})
    for secret in ("Secret Creator LLC", "secret-creator@example.com", "000123456789", "pay-1", cashout.external_id):
        assert secret not in serialized

    # Unmatched payable logs normalized status without cashout_id.
    caplog.clear()
    orphan_body, orphan_headers = _signed_routable(
        settings,
        {"event_name": "payable.created", "event_resource": "payable", "company_id": "co-tr", "object_id": "pay-orphan"},
    )
    with caplog.at_level(logging.INFO, logger=routable_route.__name__):
        assert client.post("/v1/internal/routable/webhook", content=orphan_body, headers=orphan_headers).status_code == 200
    orphan_log = [r for r in caplog.records if r.message == "routable.payable_status"][0]
    assert orphan_log.routable_status == "processing"  # type: ignore[attr-defined]
    assert not hasattr(orphan_log, "cashout_id")

    # 503 failure path logs routable.webhook_failed with error_class.
    caplog.clear()
    fail_body, fail_headers = _signed_routable(
        settings,
        {"event_name": "payable.status_changed", "event_resource": "payable", "company_id": "co-tr", "object_id": "pay-boom"},
    )
    with caplog.at_level(logging.WARNING, logger=routable_route.__name__):
        resp_503 = client.post("/v1/internal/routable/webhook", content=fail_body, headers=fail_headers)
    assert resp_503.status_code == 503
    failed_logs = [r for r in caplog.records if r.message == "routable.webhook_failed"]
    assert len(failed_logs) == 1
    assert failed_logs[0].error_class == "RoutableAPIError"  # type: ignore[attr-defined]

    # Missing Routable API credentials also returns 503 and logs ValueError.
    no_creds_settings = settings.model_copy(update={"routable_api_token": None})
    no_creds_client = TestClient(create_app(no_creds_settings, init_observability=False, configure_store_arg=False))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=routable_route.__name__):
        resp_val = no_creds_client.post("/v1/internal/routable/webhook", content=body, headers=headers)
    assert resp_val.status_code == 503
    val_logs = [r for r in caplog.records if r.message == "routable.webhook_failed"]
    assert len(val_logs) == 1
    assert val_logs[0].error_class == "ValueError"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Part 4: scripts/stripe_webhook_events.py
# ---------------------------------------------------------------------------


class _FakeEndpointPage:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def auto_paging_iter(self) -> list[Any]:
        return list(self._items)


class _FakeStripeClient:
    def __init__(self, endpoints: list[Any]) -> None:
        self.endpoints = endpoints
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.v1 = SimpleNamespace(
            webhook_endpoints=SimpleNamespace(
                list=self._list,
                update=self._update,
            )
        )

    def _list(self, _params: dict[str, Any] | None = None) -> _FakeEndpointPage:
        return _FakeEndpointPage(self.endpoints)

    def _update(self, endpoint_id: str, params: dict[str, Any]) -> dict[str, Any]:
        self.updates.append((endpoint_id, params))
        return {"id": endpoint_id, **params}


def test_stripe_webhook_events_script_dry_run_apply_and_errors() -> None:
    events = stripe_webhook_events.ENABLED_EVENTS
    assert tuple(sorted(set(events))) == events
    assert {
        "payment_intent.requires_action",
        "payment_intent.canceled",
        "charge.succeeded",
        "charge.failed",
        "checkout.session.expired",
        "charge.dispute.created",
        "charge.dispute.updated",
        "charge.dispute.closed",
        "charge.dispute.funds_withdrawn",
        "charge.dispute.funds_reinstated",
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded",
        "checkout.session.async_payment_failed",
        "setup_intent.succeeded",
        "payment_intent.succeeded",
        "payment_intent.processing",
        "payment_intent.payment_failed",
        "charge.refunded",
        "charge.refund.updated",
        "refund.created",
        "refund.updated",
        "refund.failed",
    } == set(events)

    # Use attribute-only SimpleNamespace to match stripe-python 15 StripeObject (no .get()).
    endpoint = SimpleNamespace(
        id="we_123",
        url="https://api.trustedrouter.com/v1/internal/stripe/webhook",
        enabled_events=["checkout.session.completed", "customer.created"],
    )
    unrelated = SimpleNamespace(
        id="we_other",
        url="https://example.com/other/webhook",
        enabled_events=["*"],
    )
    fake = _FakeStripeClient([unrelated, endpoint])

    out = io.StringIO()
    err = io.StringIO()
    assert stripe_webhook_events.main([], client=fake, stdout=out, stderr=err) == 0
    assert fake.updates == []
    report = out.getvalue()
    assert "we_123" in report
    assert "  + charge.failed" in report
    assert "  - customer.created" in report
    assert "Dry run" in report

    out_apply = io.StringIO()
    assert stripe_webhook_events.main(["--apply"], client=fake, stdout=out_apply, stderr=err) == 0
    assert fake.updates == [("we_123", {"enabled_events": list(events)})]
    assert "Updated enabled_events." in out_apply.getvalue()

    # Already in sync does not call update.
    synced = _FakeStripeClient(
        [{"id": "we_123", "url": "https://api.trustedrouter.com/v1/internal/stripe/webhook", "enabled_events": list(events)}]
    )
    out_sync = io.StringIO()
    assert stripe_webhook_events.main(["--apply"], client=synced, stdout=out_sync, stderr=err) == 0
    assert synced.updates == []
    assert "Already in sync." in out_sync.getvalue()

    # Missing key exits 2; missing or duplicate endpoint exits 1.
    err_missing_key = io.StringIO()
    assert stripe_webhook_events.main([], env={}, stdout=io.StringIO(), stderr=err_missing_key) == 2
    assert "STRIPE_SECRET_KEY" in err_missing_key.getvalue()

    assert stripe_webhook_events.main([], client=_FakeStripeClient([unrelated]), stdout=io.StringIO(), stderr=io.StringIO()) == 1
    dup = _FakeStripeClient([endpoint, SimpleNamespace(id="we_2", url="https://staging.example.com/v1/internal/stripe/webhook", enabled_events=[])])
    assert stripe_webhook_events.main(["--apply"], client=dup, stdout=io.StringIO(), stderr=io.StringIO()) == 1
    assert dup.updates == []


def test_stripe_webhook_events_script_ignores_disabled_endpoints() -> None:
    url = "https://api.trustedrouter.com/v1/internal/stripe/webhook"
    retired = SimpleNamespace(id="we_retired", url=url, status="disabled", enabled_events=["checkout.session.completed"])
    live = SimpleNamespace(id="we_live", url=url, status="enabled", enabled_events=["checkout.session.completed"])
    fake = _FakeStripeClient([retired, live])
    assert stripe_webhook_events.main(["--apply"], client=fake, stdout=io.StringIO(), stderr=io.StringIO()) == 0
    assert [endpoint_id for endpoint_id, _ in fake.updates] == ["we_live"]

    # Two enabled endpoints stay ambiguous, and a disabled one is never updated.
    second = SimpleNamespace(id="we_second", url=url, status="enabled", enabled_events=[])
    for endpoints in ([live, second], [retired]):
        refused = _FakeStripeClient(endpoints)
        assert stripe_webhook_events.main(["--apply"], client=refused, stdout=io.StringIO(), stderr=io.StringIO()) == 1
        assert refused.updates == []


def test_topup_failure_email_not_resent_when_expiry_is_redelivered_after_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stripe retries an undelivered or failed webhook for up to three days, so
    # the same expiry can arrive again after the 6-hour per-user cooldown has
    # lapsed. The per-PaymentIntent claim must still hold it to one email.
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    clock = [dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])

    client = _stripe_client()
    user, workspace_id = _sign_in_user(client, "expiry-redelivery@example.com")
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(event_id="evt_rd_fail", pi_id="pi_rd", workspace_id=workspace_id, initiating_user_id=user.id),
    ).status_code == 200

    clock[0] = dt.datetime(2026, 12, 15, 11, 0, 0, tzinfo=dt.UTC)
    expiry = _expired_session_event(event_id="evt_rd_exp", pi_id="pi_rd", workspace_id=workspace_id, initiating_user_id=user.id)
    assert client.post("/v1/internal/stripe/webhook", json=expiry).status_code == 200
    assert len(email_svc.messages) == 1

    clock[0] = dt.datetime(2026, 12, 15, 18, 0, 0, tzinfo=dt.UTC)
    assert client.post("/v1/internal/stripe/webhook", json=expiry).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_rd_exp_2", pi_id="pi_rd", workspace_id=workspace_id, initiating_user_id=user.id),
    ).status_code == 200
    assert len(email_svc.messages) == 1


# ---------------------------------------------------------------------------
# Part 5: Code-review regression tests (fixes 1-8)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("event_type", stripe_webhook_events.ENABLED_EVENTS)
def test_every_enabled_event_logs_exactly_once_on_webhook(
    event_type: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _stripe_client()
    obj_id = (
        "cs_sub_1"
        if event_type.startswith("checkout.session.")
        else "pi_sub_1"
        if event_type.startswith("payment_intent.")
        else "seti_sub_1"
        if event_type.startswith("setup_intent.")
        else "dp_sub_1"
        if event_type.startswith("charge.dispute.")
        else "re_sub_1"
        if "refund" in event_type and event_type != "charge.refunded"
        else "ch_sub_1"
    )
    event = {"id": "evt_sub_1", "type": event_type, "data": {"object": {"id": obj_id}}}
    with caplog.at_level(logging.INFO, logger=stripe_outcome_log.__name__):
        resp = client.post("/v1/internal/stripe/webhook", json=event)
    assert resp.status_code == 200
    records = [r for r in caplog.records if r.name == stripe_outcome_log.__name__]
    assert len(records) == 1
    assert records[0].message not in {"stripe.event_received", "stripe.outcome_log_failed"}
    assert records[0].stripe_event_type == event_type  # type: ignore[attr-defined]


def test_unknown_stripe_event_logs_minimal_record(caplog: pytest.LogCaptureFixture) -> None:
    client = _stripe_client()
    event = {
        "id": "evt_misc_1",
        "type": "invoice.created",
        "data": {
            "object": {
                "id": "in_1",
                "amount": 5000,
                "currency": "usd",
                "metadata": {"workspace_id": _WS_1, "credit_amount_microdollars": "50000000"},
            }
        },
    }
    with caplog.at_level(logging.INFO, logger=stripe_outcome_log.__name__):
        assert client.post("/v1/internal/stripe/webhook", json=event).status_code == 200
    records = [r for r in caplog.records if r.name == stripe_outcome_log.__name__]
    assert len(records) == 1
    rec = records[0]
    assert rec.message == "stripe.event_received"
    assert rec.stripe_event_id == "evt_misc_1"  # type: ignore[attr-defined]
    assert rec.stripe_event_type == "invoice.created"  # type: ignore[attr-defined]
    for absent in ("stripe_object_id", "workspace_id", "amount_cents", "currency", "stripe_purpose"):
        assert not hasattr(rec, absent)


def test_classify_stripe_purpose_requires_positive_evidence(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    valid = {"workspace_id": _WS_1, "payment_method": "card"}
    for pm in ("card", "ach", "stablecoin", "auto"):
        assert stripe_outcome_log.classify_stripe_purpose(
            {"workspace_id": _WS_1, "payment_method": pm}
        ) == "topup"
    # Principal validity must not affect top-up classification.
    max_micro = MAX_CHECKOUT_DOLLARS * MICRODOLLARS_PER_DOLLAR
    for bad_principal in ("0", "-10000", "12345", str(max_micro + 10_000), "4155550000", "not-a-number"):
        assert stripe_outcome_log.classify_stripe_purpose(
            {**valid, "credit_amount_microdollars": bad_principal}
        ) == "topup", bad_principal
    assert stripe_outcome_log.classify_stripe_purpose({**valid, "auto_refill": "true"}) == "auto_refill"
    assert stripe_outcome_log.classify_stripe_purpose({**valid, "payment_method": "x402"}) == "x402"
    assert (
        stripe_outcome_log.classify_stripe_purpose({**valid, "purpose": "payment_method_setup"})
        == "payment_method_setup"
    )
    assert stripe_outcome_log.classify_stripe_purpose(valid, mode="setup") == "payment_method_setup"

    other_cases: list[dict[str, Any]] = [
        {},
        {"workspace_id": _WS_1},
        {"workspace_id": _WS_1, "credit_amount_microdollars": "25000000"},
        {"payment_method": "card"},
        {"workspace_id": "ws_not_uuid", "payment_method": "card"},
        {"workspace_id": _WS_1, "payment_method": ""},
        {"workspace_id": _WS_1, "payment_method": "paypal"},
        {"workspace_id": _WS_1, "payment_method": "adyen"},
        {"workspace_id": _WS_1, "payment_method": "unknown"},
        {"workspace_id": _WS_1, "payment_method": ["card"]},
        {**valid, "kind": reserved_tokens.KIND},
        {**valid, "kind": "resale_fill"},
        {**valid, "kind": "full_refund"},
    ]
    for meta in other_cases:
        assert stripe_outcome_log.classify_stripe_purpose(meta) == "other", meta

    client = _stripe_client()
    user, ws = _sign_in_user(client, "purpose-other@example.com")
    for idx, extra in enumerate(
        [
            {"kind": reserved_tokens.KIND},
            {"kind": "resale_fill"},
            {"kind": "full_refund"},
        ],
        start=1,
    ):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=stripe_outcome_log.__name__):
            resp = client.post(
                "/v1/internal/stripe/webhook",
                json=_failed_pi_event(
                    event_id=f"evt_other_{idx}",
                    pi_id=f"pi_other_kind_{idx}",
                    workspace_id=ws,
                    initiating_user_id=user.id,
                    extra_metadata=extra,
                ),
            )
        assert resp.status_code == 200
        logged = [r for r in caplog.records if r.name == stripe_outcome_log.__name__]
        assert len(logged) == 1
        assert logged[0].stripe_purpose == "other"  # type: ignore[attr-defined]
    assert STORE.get_topup_failure_notice(ws) is None
    assert email_svc.messages == []


def test_stripe_outcome_log_rejects_pii_in_every_allowed_field_and_validates_bounds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pii_values = (
        "Alice Secretname",
        "alice@example.com",
        "+15550199999",
        "555-019-9999",
        "4155550199",
        "4155550000",
    )
    for pii in pii_values:
        events: list[dict[str, Any]] = [
            {
                "id": pii,
                "type": "payment_intent.payment_failed",
                "data": {
                    "object": {
                        "id": pii,
                        "amount": pii,
                        "currency": pii,
                        "status": pii,
                        "payment_method_types": [pii],
                        "metadata": {
                            "workspace_id": pii,
                            "initiating_user_id": pii,
                            "credit_amount_microdollars": pii,
                            "processing_fee_cents": pii,
                            "tr_checkout_link_arm": pii,
                        },
                        "next_action": {"use_stripe_sdk": {"directory_server_name": pii}},
                        "last_payment_error": {
                            "code": pii,
                            "decline_code": pii,
                            "type": pii,
                            "payment_method_type": pii,
                            "payment_method": {
                                "type": pii,
                                "card": {
                                    "brand": pii,
                                    "country": pii,
                                    "funding": pii,
                                    "wallet": {"type": pii},
                                },
                            },
                        },
                    }
                },
            },
            {
                "id": pii,
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": pii,
                        "mode": pii,
                        "status": pii,
                        "amount_total": pii,
                        "currency": pii,
                        "payment_intent": {"id": pii},
                        "metadata": {"workspace_id": pii, "tr_checkout_link_arm": pii},
                    }
                },
            },
            {
                "id": pii,
                "type": "charge.succeeded",
                "data": {
                    "object": {
                        "id": pii,
                        "payment_intent": pii,
                        "amount": pii,
                        "currency": pii,
                        "status": pii,
                        "failure_code": pii,
                        "payment_method_details": {
                            "type": pii,
                            "card": {
                                "brand": pii,
                                "country": pii,
                                "funding": pii,
                                "wallet": pii,
                                "three_d_secure": {
                                    "result": pii,
                                    "result_reason": pii,
                                    "authentication_flow": pii,
                                    "flow": pii,
                                    "version": pii,
                                },
                            },
                        },
                        "outcome": {
                            "type": pii,
                            "reason": pii,
                            "network_status": pii,
                            "risk_level": pii,
                            "risk_score": pii,
                            "rule": {"id": pii},
                        },
                    }
                },
            },
            {
                "id": pii,
                "type": "charge.refunded",
                "data": {
                    "object": {
                        "id": pii,
                        "amount_refunded": pii,
                        "amount": 500,
                        "refunds": {"data": [{"status": pii}]},
                    }
                },
            },
            {
                "id": pii,
                "type": "charge.dispute.created",
                "data": {
                    "object": {
                        "id": pii,
                        "status": pii,
                        "reason": pii,
                        "amount": pii,
                        "charge": {"payment_intent": pii, "metadata": {"workspace_id": pii}},
                    }
                },
            },
            {"id": pii, "type": pii, "data": {"object": {"id": pii}}},
        ]
        for event in events:
            caplog.clear()
            with caplog.at_level(logging.INFO, logger=stripe_outcome_log.__name__):
                stripe_outcome_log.log_stripe_event(event)
            for rec in caplog.records:
                dumped = json.dumps({k: str(v) for k, v in rec.__dict__.items()})
                assert pii not in dumped, (pii, event["type"], dumped)

    max_cents = MAX_CHECKOUT_DOLLARS * 100
    max_micro = MAX_CHECKOUT_DOLLARS * MICRODOLLARS_PER_DOLLAR
    extracted = stripe_outcome_log.extract_stripe_event(
        {
            "id": "evt_bounds_ok",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_bounds",
                    "amount_total": max_cents,
                    "currency": "EUR",
                    "metadata": {
                        "workspace_id": _WS_1,
                        "initiating_user_id": _USR_1,
                        "credit_amount_microdollars": str(max_micro),
                        "processing_fee_cents": "0",
                        "tr_checkout_link_arm": "no_link",
                    },
                }
            },
        }
    )
    assert extracted is not None
    assert extracted[1]["amount_cents"] == max_cents
    assert extracted[1]["currency"] == "eur"
    assert extracted[1]["credit_amount_microdollars"] == max_micro
    assert extracted[1]["processing_fee_cents"] == 0
    assert extracted[1]["checkout_link_arm"] == "no_link"

    extracted_bad = stripe_outcome_log.extract_stripe_event(
        {
            "id": "evt_bounds_bad",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_bounds_bad",
                    "amount_total": max_cents + 1,
                    "currency": "us1",
                    "metadata": {
                        "workspace_id": "ws_1",
                        "initiating_user_id": "usr_1",
                        "credit_amount_microdollars": str(max_micro + 10_000),
                        "processing_fee_cents": str(max_cents + 1),
                        "tr_checkout_link_arm": "maybe",
                    },
                }
            },
        }
    )
    assert extracted_bad is not None
    for omitted in (
        "amount_cents",
        "currency",
        "workspace_id",
        "initiating_user_id",
        "credit_amount_microdollars",
        "processing_fee_cents",
        "checkout_link_arm",
    ):
        assert omitted not in extracted_bad[1], omitted


def test_topup_failure_cleared_via_every_payment_rail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    base_time = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    clock = [base_time]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])
    fail_ts = int(base_time.timestamp())
    pay_time = base_time + dt.timedelta(minutes=5)
    pay_ts = int(pay_time.timestamp())
    pay_iso = pay_time.isoformat().replace("+00:00", "Z")

    # Confirm the old success-write mechanism and rail call sites are completely gone.
    assert not hasattr(InMemoryStore, "record_topup_success")
    assert not hasattr(topup_failure_notice, "record_topup_success")
    assert not hasattr(paypal_billing, "record_topup_success")
    assert not hasattr(adyen_billing, "record_topup_success")
    assert not hasattr(x402_billing, "record_topup_success")

    client = _stripe_client()

    def _seed_failure(ws: str, pi_id: str, event_id: str) -> int:
        clock[0] = base_time
        before_summary = live_credit_summary(ws)
        assert before_summary is not None
        before_credits = before_summary["total_credits"]
        resp = client.post(
            "/v1/internal/stripe/webhook",
            json=_failed_pi_event(
                event_id=event_id,
                pi_id=pi_id,
                workspace_id=ws,
                created=fail_ts,
            ),
        )
        assert resp.status_code == 200
        notice = STORE.get_topup_failure_notice(ws)
        assert notice is not None and notice.credits_at_failure_microdollars == before_credits
        assert topup_failure_notice.get_active_topup_failure_notice(ws, now=clock[0]) is not None
        clock[0] = pay_time
        return before_credits

    def _assert_inactive_and_no_email(ws: str, pi_id: str, before_credits: int, expected_delta: int) -> None:
        after_summary = live_credit_summary(ws)
        assert after_summary is not None
        assert after_summary["total_credits"] == before_credits + expected_delta
        assert topup_failure_notice.get_active_topup_failure_notice(ws, now=clock[0]) is None
        exp_resp = client.post(
            "/v1/internal/stripe/webhook",
            json=_expired_session_event(
                event_id=f"evt_exp_{pi_id}",
                pi_id=pi_id,
                workspace_id=ws,
                created=pay_ts + 60,
            ),
        )
        assert exp_resp.status_code == 200
        assert email_svc.messages == []

    # 1. Stripe card checkout webhook.
    _, ws_card = _sign_in_user(client, "rail-card@example.com")
    before = _seed_failure(ws_card, "pi_rail_card", "evt_f_card")
    resp = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_rail_card",
            "type": "checkout.session.completed",
            "created": pay_ts,
            "data": {
                "object": {
                    "id": "cs_rail_card",
                    "mode": "payment",
                    "payment_status": "paid",
                    "amount_total": 2500,
                    "currency": "usd",
                    "payment_intent": "pi_rail_card_ok",
                    "metadata": {"workspace_id": ws_card, "payment_method": "card"},
                }
            },
        },
    )
    assert resp.status_code == 200 and resp.json()["data"]["credited"] is True
    _assert_inactive_and_no_email(ws_card, "pi_rail_card", before, 25_000_000)

    # 2. Stripe ACH async checkout webhook.
    _, ws_ach = _sign_in_user(client, "rail-ach@example.com")
    before = _seed_failure(ws_ach, "pi_rail_ach", "evt_f_ach")
    resp = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_rail_ach",
            "type": "checkout.session.async_payment_succeeded",
            "created": pay_ts,
            "data": {
                "object": {
                    "id": "cs_rail_ach",
                    "mode": "payment",
                    "payment_status": "paid",
                    "amount_total": 2500,
                    "currency": "usd",
                    "payment_intent": "pi_rail_ach_ok",
                    "metadata": {"workspace_id": ws_ach, "payment_method": "ach"},
                }
            },
        },
    )
    assert resp.status_code == 200 and resp.json()["data"]["credited"] is True
    _assert_inactive_and_no_email(ws_ach, "pi_rail_ach", before, 25_000_000)

    # 3. Stripe auto-refill webhook.
    _, ws_refill = _sign_in_user(client, "rail-refill@example.com")
    before = _seed_failure(ws_refill, "pi_rail_refill", "evt_f_refill")
    resp = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_rail_refill",
            "type": "payment_intent.succeeded",
            "created": pay_ts,
            "data": {
                "object": {
                    "id": "pi_rail_refill_ok",
                    "amount": 2000,
                    "currency": "usd",
                    "metadata": {
                        "workspace_id": ws_refill,
                        "auto_refill": "true",
                        "amount_microdollars": "20000000",
                    },
                }
            },
        },
    )
    assert resp.status_code == 200 and resp.json()["data"]["credited"] is True
    _assert_inactive_and_no_email(ws_refill, "pi_rail_refill", before, 20_000_000)

    # 4. PayPal capture (webhook endpoint and direct service).
    monkeypatch.setattr(paypal_route, "verify_paypal_webhook_signature", lambda **_kw: None)
    for idx, via_webhook in enumerate((True, False), start=1):
        pp_user = STORE.ensure_user(f"rail-paypal-{idx}@example.com", email_verified=True)
        ws_paypal = STORE.list_workspaces_for_user(pp_user.id)[0].id
        before = _seed_failure(ws_paypal, f"pi_rail_pp_{idx}", f"evt_f_pp_{idx}")
        capture_id = f"CAP-RAIL-{idx}"
        if via_webhook:
            pp_resp = client.post(
                "/v1/internal/paypal/webhook",
                json={
                    "id": f"WH-PP-{idx}",
                    "event_type": "PAYMENT.CAPTURE.COMPLETED",
                    "resource": {
                        "id": capture_id,
                        "status": "COMPLETED",
                        "create_time": pay_iso,
                        "custom_id": f"tr1|{ws_paypal}|2500|2606|{pp_user.id}",
                        "amount": {"currency_code": "USD", "value": "26.06"},
                        "supplementary_data": {"related_ids": {"order_id": f"ORDER-RAIL-{idx}"}},
                    },
                },
            )
            assert pp_resp.status_code == 200 and pp_resp.json()["data"]["credited"] is True
        else:
            pp_order = {
                "id": f"ORDER-RAIL-{idx}",
                "status": "COMPLETED",
                "purchase_units": [
                    {
                        "reference_id": ws_paypal,
                        "custom_id": f"tr1|{ws_paypal}|2500|2606|{pp_user.id}",
                        "payments": {
                            "captures": [
                                {
                                    "id": capture_id,
                                    "status": "COMPLETED",
                                    "create_time": pay_iso,
                                    "amount": {"currency_code": "USD", "value": "26.06"},
                                }
                            ]
                        },
                    }
                ],
            }
            pp_result = paypal_billing.credit_paypal_capture(pp_order, expected_workspace_id=ws_paypal)
            assert pp_result.credited is True
        _assert_inactive_and_no_email(ws_paypal, f"pi_rail_pp_{idx}", before, 25_000_000)

    # 5. Adyen webhook (real HMAC verification).
    ad_user = STORE.ensure_user("rail-adyen@example.com", email_verified=True)
    ws_adyen = STORE.list_workspaces_for_user(ad_user.id)[0].id
    before = _seed_failure(ws_adyen, "pi_rail_adyen", "evt_f_adyen")
    ref_key = "trustedrouter-test-reference-key-32-bytes-minimum"
    hmac_key = "ab" * 32  # fake 32-byte hex key
    ad_settings = Settings(
        environment="test",
        adyen_enabled=True,
        adyen_api_key="AQE_TEST_API_KEY",  # noqa: S106
        adyen_client_key="test_CLIENT_KEY",  # noqa: S106
        adyen_hmac_key=hmac_key,  # noqa: S106
        adyen_reference_key=ref_key,  # noqa: S106
        adyen_merchant_account="TrustedRouterUS",
        adyen_environment="test",
    )
    ad_client = TestClient(create_app(ad_settings, init_observability=False, configure_store_arg=False))
    merchant_ref = adyen_billing._new_checkout_reference(
        workspace_id=ws_adyen,
        credit_amount_cents=500,
        charge_amount_cents=500,
        reference_key=ref_key,
    )
    ad_item: dict[str, Any] = {
        "additionalData": {},
        "amount": {"currency": "USD", "value": 500},
        "eventCode": "AUTHORISATION",
        "eventDate": pay_iso,
        "merchantAccountCode": "TrustedRouterUS",
        "merchantReference": merchant_ref,
        "originalReference": "",
        "pspReference": "PSP-RAIL-001",
        "success": "true",
    }
    ad_item["additionalData"]["hmacSignature"] = adyen_billing.adyen_notification_signature(
        ad_item, hmac_key
    )
    ad_resp = ad_client.post(
        "/v1/internal/adyen/webhook",
        json={"live": "false", "notificationItems": [{"NotificationRequestItem": ad_item}]},
    )
    assert ad_resp.status_code == 200 and ad_resp.text == "[accepted]"
    _assert_inactive_and_no_email(ws_adyen, "pi_rail_adyen", before, 5_000_000)

    # 6. x402 credit (direct and via Stripe webhook).
    x_settings = Settings(environment="test", x402_enabled=True, stripe_secret_key="sk_test_x")  # noqa: S106
    for idx, via_webhook in enumerate((False, True), start=1):
        x_user = STORE.ensure_user(f"rail-x402-{idx}@example.com", email_verified=True)
        ws_x = STORE.list_workspaces_for_user(x_user.id)[0].id
        before = _seed_failure(ws_x, f"pi_rail_x_{idx}", f"evt_f_x_{idx}")
        x_pi = {
            "id": f"pi_x402_rail_{idx}",
            "status": "succeeded",
            "currency": "usd",
            "amount": 1000,
            "amount_received": 1000,
            "metadata": {
                "workspace_id": ws_x,
                "amount_microdollars": "10000000",
                "payment_method": x402_billing.X402_PAYMENT_METHOD,
                "purpose": "trustedrouter_credits",
                "asset": "USDC",
                "network": "base",
            },
            "next_action": {
                "crypto_display_details": {
                    "deposit_addresses": {
                        "base": {
                            "address": "0x0000000000000000000000000000000000000402",
                            "supported_tokens": [{"token_currency": "usdc"}],
                        }
                    }
                }
            },
        }
        if via_webhook:
            resp = client.post(
                "/v1/internal/stripe/webhook",
                json={
                    "id": f"evt_x402_rail_{idx}",
                    "type": "payment_intent.succeeded",
                    "created": pay_ts,
                    "data": {"object": x_pi},
                },
            )
            assert resp.status_code == 200 and resp.json()["data"]["credited"] is True
        else:
            x_res = x402_billing.credit_x402_payment_intent(
                x_pi, expected_workspace_id=ws_x, settings=x_settings
            )
            assert x_res["credited"] is True
        _assert_inactive_and_no_email(ws_x, f"pi_rail_x_{idx}", before, 10_000_000)


def test_topup_failure_out_of_order_and_stale_deliveries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    base_time = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    clock = [base_time]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])
    client = _stripe_client()
    user, ws = _sign_in_user(client, "ooo@example.com")

    t1 = int(base_time.timestamp())
    t2 = t1 + 100
    fail_a = _failed_pi_event(
        event_id="evt_ooo_a", pi_id="pi_ooo_a", workspace_id=ws, initiating_user_id=user.id, created=t1
    )
    assert client.post("/v1/internal/stripe/webhook", json=fail_a).status_code == 200
    initial_notice = STORE.get_topup_failure_notice(ws)
    assert initial_notice is not None and initial_notice.credits_at_failure_microdollars is not None
    snapshot_before_credit = initial_notice.credits_at_failure_microdollars

    clock[0] = base_time + dt.timedelta(seconds=100)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_ooo_ok",
            "type": "checkout.session.completed",
            "created": t2,
            "data": {
                "object": {
                    "id": "cs_ooo_ok",
                    "mode": "payment",
                    "payment_status": "paid",
                    "amount_total": 2500,
                    "currency": "usd",
                    "payment_intent": "pi_ooo_ok",
                    "metadata": {"workspace_id": ws, "payment_method": "card"},
                }
            },
        },
    ).status_code == 200
    # Redelivered failure A after credit is ignored; its snapshot does not advance and expiry sends nothing.
    assert client.post("/v1/internal/stripe/webhook", json=fail_a).status_code == 200
    after_redelivery = STORE.get_topup_failure_notice(ws)
    assert after_redelivery is not None
    assert after_redelivery.credits_at_failure_microdollars == snapshot_before_credit
    assert topup_failure_notice.get_active_topup_failure_notice(ws, now=clock[0]) is None
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_ooo_exp_a", pi_id="pi_ooo_a", workspace_id=ws),
    ).status_code == 200
    assert email_svc.messages == []

    # Stale failure (older created) does not overwrite a newer failure.
    summary_now = live_credit_summary(ws)
    assert summary_now is not None
    cur_credits = summary_now["total_credits"]
    t3, t4 = t2 + 100, t2 + 200
    assert STORE.record_topup_failure(
        ws,
        payment_intent_id="pi_newer",
        failure_event_created=t4,
        failure_event_id="evt_t4_b",
        credit_amount_microdollars=50_000_000,
        credits_at_failure_microdollars=cur_credits,
        reason="expired_card",
        initiating_user_id=user.id,
    ) is not None
    assert STORE.record_topup_failure(
        ws,
        payment_intent_id="pi_older",
        failure_event_created=t3,
        failure_event_id="evt_t3_z",
        credit_amount_microdollars=10_000_000,
        credits_at_failure_microdollars=cur_credits,
        reason="card_declined",
        initiating_user_id=None,
    ) is None
    # Exact timestamp tie: smaller or equal event id loses; larger event id wins deterministically.
    assert STORE.record_topup_failure(
        ws,
        payment_intent_id="pi_tie_small",
        failure_event_created=t4,
        failure_event_id="evt_t4_a",
        credit_amount_microdollars=10_000_000,
        credits_at_failure_microdollars=cur_credits,
        reason="card_declined",
        initiating_user_id=None,
    ) is None
    assert STORE.record_topup_failure(
        ws,
        payment_intent_id="pi_tie_dup",
        failure_event_created=t4,
        failure_event_id="evt_t4_b",
        credit_amount_microdollars=10_000_000,
        credits_at_failure_microdollars=cur_credits,
        reason="card_declined",
        initiating_user_id=None,
    ) is None
    winner = STORE.record_topup_failure(
        ws,
        payment_intent_id="pi_tie_large",
        failure_event_created=t4,
        failure_event_id="evt_t4_c",
        credit_amount_microdollars=60_000_000,
        credits_at_failure_microdollars=cur_credits,
        reason="do_not_honor",
        initiating_user_id=user.id,
    )
    assert winner is not None and winner.payment_intent_id == "pi_tie_large"
    assert winner.failure_event_id == "evt_t4_c"
    current = STORE.get_topup_failure_notice(ws)
    assert current is not None and current.payment_intent_id == "pi_tie_large"
    assert topup_failure_notice.get_active_topup_failure_notice(ws, now=clock[0]) is not None


def test_claim_topup_failure_email_atomic_concurrency() -> None:
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    t_fail = int(now.timestamp()) - 60
    mem = InMemoryStore()
    for i in range(20):
        # Same user across two workspaces -> cooldown allows only one.
        user = mem.ensure_user(f"conc-{i}@example.com", email_verified=True, trial_credit_microdollars=0)
        ws_a = mem.create_workspace(owner_user_id=user.id, name=f"ws-a-{i}", trial_credit_microdollars=0).id
        ws_b = mem.create_workspace(owner_user_id=user.id, name=f"ws-b-{i}", trial_credit_microdollars=0).id
        for ws_id, pi_id in ((ws_a, f"pi_a_{i}"), (ws_b, f"pi_b_{i}")):
            mem.record_topup_failure(
                ws_id,
                payment_intent_id=pi_id,
                failure_event_created=t_fail,
                failure_event_id=f"evt_{pi_id}",
                credit_amount_microdollars=25_000_000,
                credits_at_failure_microdollars=0,
                reason="card_declined",
                initiating_user_id=user.id,
            )
        barrier = threading.Barrier(2)

        def _worker(
            ws_id: str,
            pi_id: str,
            u: str = user.id,
            email: str = f"conc-{i}@example.com",
            b: threading.Barrier = barrier,
        ) -> bool:
            b.wait(timeout=GUARD)
            return mem.claim_topup_failure_email(
                ws_id,
                u,
                pi_id,
                now,
                expected_failure_event_id=f"evt_{pi_id}",
                expected_recipient_email=email,
            ) is not None

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_worker, ws_a, f"pi_a_{i}")
            f2 = pool.submit(_worker, ws_b, f"pi_b_{i}")
            results = [f1.result(timeout=GUARD), f2.result(timeout=GUARD)]
        assert sorted(results) == [False, True], (i, results)

        # Two different authorized managers claiming the same workspace/PI -> emailed_payment_intent_ids allows only one.
        owner_u = mem.ensure_user(f"owner-1-{i}@example.com", email_verified=True, trial_credit_microdollars=0)
        admin_u = mem.ensure_user(f"owner-2-{i}@example.com", email_verified=True, trial_credit_microdollars=0)
        assert admin_u.email is not None
        ws_shared = mem.create_workspace(owner_user_id=owner_u.id, name=f"ws-shared-{i}", trial_credit_microdollars=0).id
        mem.add_members(ws_shared, [admin_u.email], role="admin")
        mem.record_topup_failure(
            ws_shared,
            payment_intent_id=f"pi_shared_{i}",
            failure_event_created=t_fail,
            failure_event_id=f"evt_shared_{i}",
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=0,
            reason="card_declined",
            initiating_user_id=None,
        )
        barrier2 = threading.Barrier(2)

        def _shared_worker(
            u: str,
            email: str,
            w: str = ws_shared,
            pi: str = f"pi_shared_{i}",
            ev: str = f"evt_shared_{i}",
            b: threading.Barrier = barrier2,
        ) -> bool:
            b.wait(timeout=GUARD)
            return mem.claim_topup_failure_email(
                w, u, pi, now, expected_failure_event_id=ev, expected_recipient_email=email
            ) is not None

        with ThreadPoolExecutor(max_workers=2) as pool:
            s1 = pool.submit(_shared_worker, owner_u.id, f"owner-1-{i}@example.com")
            s2 = pool.submit(_shared_worker, admin_u.id, f"owner-2-{i}@example.com")
            assert sorted([s1.result(timeout=GUARD), s2.result(timeout=GUARD)]) == [False, True]

    # Spanner fake also serializes two concurrent claims on the same absent per-user key
    # and two different managers claiming the same workspace/PI.
    spanner_store, fake_db = make_fake_store()
    sp_user = spanner_store.ensure_user("sp-conc@example.com", email_verified=True, trial_credit_microdollars=0)
    sp_ws_a = spanner_store.create_workspace(owner_user_id=sp_user.id, name="sp-a", trial_credit_microdollars=0).id
    sp_ws_b = spanner_store.create_workspace(owner_user_id=sp_user.id, name="sp-b", trial_credit_microdollars=0).id
    for ws_id, pi_id in ((sp_ws_a, "pi_sa"), (sp_ws_b, "pi_sb")):
        spanner_store.record_topup_failure(
            ws_id,
            payment_intent_id=pi_id,
            failure_event_created=t_fail,
            failure_event_id=f"evt_{pi_id}",
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=0,
            reason="card_declined",
            initiating_user_id=sp_user.id,
        )
    with ready_barrier(fake_db, 2) as tripped, ThreadPoolExecutor(max_workers=2) as pool:
        sf1 = pool.submit(
            lambda: spanner_store.claim_topup_failure_email(
                sp_ws_a,
                sp_user.id,
                "pi_sa",
                now,
                expected_failure_event_id="evt_pi_sa",
                expected_recipient_email="sp-conc@example.com",
            ) is not None
        )
        sf2 = pool.submit(
            lambda: spanner_store.claim_topup_failure_email(
                sp_ws_b,
                sp_user.id,
                "pi_sb",
                now,
                expected_failure_event_id="evt_pi_sb",
                expected_recipient_email="sp-conc@example.com",
            ) is not None
        )
        assert sorted([sf1.result(timeout=GUARD), sf2.result(timeout=GUARD)]) == [False, True]
    assert tripped.is_set()

    u1 = spanner_store.ensure_user("sp-u1@example.com", email_verified=True, trial_credit_microdollars=0)
    u2 = spanner_store.ensure_user("sp-u2@example.com", email_verified=True, trial_credit_microdollars=0)
    assert u2.email is not None
    ws_sp_shared = spanner_store.create_workspace(owner_user_id=u1.id, name="sp-shared", trial_credit_microdollars=0).id
    spanner_store.add_members(ws_sp_shared, [u2.email], role="admin")
    spanner_store.record_topup_failure(
        ws_sp_shared,
        payment_intent_id="pi_sp_shared",
        failure_event_created=t_fail,
        failure_event_id="evt_sp_shared",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=0,
        reason="card_declined",
        initiating_user_id=None,
    )
    with ready_barrier(fake_db, 2) as tripped, ThreadPoolExecutor(max_workers=2) as pool:
        uf1 = pool.submit(
            lambda: spanner_store.claim_topup_failure_email(
                ws_sp_shared,
                u1.id,
                "pi_sp_shared",
                now,
                expected_failure_event_id="evt_sp_shared",
                expected_recipient_email="sp-u1@example.com",
            ) is not None
        )
        uf2 = pool.submit(
            lambda: spanner_store.claim_topup_failure_email(
                ws_sp_shared,
                u2.id,
                "pi_sp_shared",
                now,
                expected_failure_event_id="evt_sp_shared",
                expected_recipient_email="sp-u2@example.com",
            ) is not None
        )
        assert sorted([uf1.result(timeout=GUARD), uf2.result(timeout=GUARD)]) == [False, True]
    assert tripped.is_set()


def test_email_revalidation_before_send_and_claim_ordering(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    base_time = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    clock = [base_time]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])
    settings = Settings(environment="test")

    def _credit(ws_id: str, amount_micro: int, key: str) -> None:
        assert STORE.credit_workspace_typed_direct(
            ws_id,
            amount_micro,
            key,
            provenance=CreditProvenance(
                source="grant",
                provider="system",
                external_ref=None,
                occurred_at=clock[0],
            ),
        ) is True

    # 1. Expiry enqueues; credit commits before task runs -> sends nothing & does not consume claim.
    user = STORE.ensure_user("reval-ok@example.com", email_verified=True)
    ws = STORE.list_workspaces_for_user(user.id)[0].id
    t0 = int(base_time.timestamp())
    bg = BackgroundTasks()
    webhook_route._handle_stripe_event(
        _failed_pi_event(event_id="evt_rv1", pi_id="pi_rv1", workspace_id=ws, initiating_user_id=user.id, created=t0),
        settings,
        bg,
    )
    webhook_route._handle_stripe_event(
        _expired_session_event(event_id="evt_rv1_exp", pi_id="pi_rv1", workspace_id=ws),
        settings,
        bg,
    )
    assert len(bg.tasks) == 1
    _credit(ws, 10_000_000, "rv_credit_1")
    bg.tasks[0].func(*bg.tasks[0].args, **bg.tasks[0].kwargs)
    assert email_svc.messages == []
    # Cooldown was not consumed: a later failure can still be claimed for this user.
    summary_after = live_credit_summary(ws)
    assert summary_after is not None
    STORE.record_topup_failure(
        ws,
        payment_intent_id="pi_rv_probe",
        failure_event_created=t0 + 1,
        failure_event_id="evt_rv_probe",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=summary_after["total_credits"],
        reason="card_declined",
        initiating_user_id=user.id,
    )
    assert STORE.claim_topup_failure_email(
        ws,
        user.id,
        "pi_rv_probe",
        clock[0],
        expected_failure_event_id="evt_rv_probe",
        expected_recipient_email="reval-ok@example.com",
    ) is not None

    # 1b. Credit commits at the start of the claim (inside the claim window) -> no send, no pre-claim credit read.
    user_mid = STORE.ensure_user("reval-mid@example.com", email_verified=True)
    ws_mid = STORE.list_workspaces_for_user(user_mid.id)[0].id
    mid_before = live_credit_summary(ws_mid)
    assert mid_before is not None
    STORE.record_topup_failure(
        ws_mid,
        payment_intent_id="pi_mid",
        failure_event_created=t0,
        failure_event_id="evt_mid",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=mid_before["total_credits"],
        reason="card_declined",
        initiating_user_id=user_mid.id,
    )
    observed_pre_reads: list[int] = []
    orig_summary = topup_failure_notice.live_credit_summary
    orig_claim = InMemoryStore.claim_topup_failure_email

    def _spy_summary(workspace_id: str, **kwargs: Any) -> Any:
        res = orig_summary(workspace_id, **kwargs)
        if workspace_id == ws_mid and res is not None:
            observed_pre_reads.append(res["total_credits"])
        return res

    injected_mid = [0]

    def _injecting_claim(
        self: InMemoryStore,
        workspace_id: str,
        user_id: str,
        pi_id: str,
        now: dt.datetime,
        *,
        expected_failure_event_id: str | None,
        expected_recipient_email: str,
    ) -> TopupFailureEmailClaim | None:
        if workspace_id == ws_mid:
            injected_mid[0] += 1
            _credit(ws_mid, 15_000_000, "rv_mid_credit")
        return orig_claim(
            self,
            workspace_id,
            user_id,
            pi_id,
            now,
            expected_failure_event_id=expected_failure_event_id,
            expected_recipient_email=expected_recipient_email,
        )

    monkeypatch.setattr(topup_failure_notice, "live_credit_summary", _spy_summary)
    monkeypatch.setattr(InMemoryStore, "claim_topup_failure_email", _injecting_claim)
    topup_failure_notice.send_topup_failure_email(ws_mid, "pi_mid", settings=settings)
    monkeypatch.setattr(topup_failure_notice, "live_credit_summary", orig_summary)
    monkeypatch.setattr(InMemoryStore, "claim_topup_failure_email", orig_claim)

    assert injected_mid == [1]
    assert email_svc.messages == []
    assert observed_pre_reads == []
    mid_notice = STORE.get_topup_failure_notice(ws_mid)
    assert mid_notice is not None and mid_notice.emailed_payment_intent_ids == []

    # 2. Workspace deleted between enqueue and run -> sends nothing.
    user_del = STORE.ensure_user("reval-del@example.com", email_verified=True)
    ws_del = STORE.list_workspaces_for_user(user_del.id)[0].id
    bg_del = BackgroundTasks()
    webhook_route._handle_stripe_event(
        _failed_pi_event(event_id="evt_del", pi_id="pi_del", workspace_id=ws_del, initiating_user_id=user_del.id, created=t0),
        settings,
        bg_del,
    )
    webhook_route._handle_stripe_event(
        _expired_session_event(event_id="evt_del_exp", pi_id="pi_del", workspace_id=ws_del),
        settings,
        bg_del,
    )
    assert len(bg_del.tasks) == 1
    STORE.update_workspace(ws_del, deleted=True)
    assert STORE.get_workspace(ws_del) is None
    bg_del.tasks[0].func(*bg_del.tasks[0].args, **bg_del.tasks[0].kwargs)
    assert email_svc.messages == []

    # 3. Building the message or resolving the email service fails before the claim -> nothing consumed; replay succeeds.
    user_bld = STORE.ensure_user("reval-build@example.com", email_verified=True)
    ws_bld = STORE.list_workspaces_for_user(user_bld.id)[0].id
    bld_before = live_credit_summary(ws_bld)
    assert bld_before is not None
    STORE.record_topup_failure(
        ws_bld,
        payment_intent_id="pi_bld",
        failure_event_created=t0,
        failure_event_id="evt_bld",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=bld_before["total_credits"],
        reason="card_declined",
        initiating_user_id=user_bld.id,
    )
    orig_build = topup_failure_notice.build_topup_failed_email
    fail_build_once = [True]

    def _flaky_build(*args: Any, **kwargs: Any) -> EmailMessage:
        if fail_build_once[0]:
            fail_build_once[0] = False
            raise RuntimeError("template broken")
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(topup_failure_notice, "build_topup_failed_email", _flaky_build)
    topup_failure_notice.send_topup_failure_email(ws_bld, "pi_bld", settings=settings)
    assert fail_build_once == [False]
    assert email_svc.messages == []
    monkeypatch.setattr(topup_failure_notice, "build_topup_failed_email", orig_build)

    fail_svc_once = [True]

    def _flaky_get_service(_s: Settings) -> _CapturingEmailService:
        if fail_svc_once[0]:
            fail_svc_once[0] = False
            raise RuntimeError("ses config broken")
        return email_svc

    monkeypatch.setattr(topup_failure_notice, "get_email_service", _flaky_get_service)
    topup_failure_notice.send_topup_failure_email(ws_bld, "pi_bld", settings=settings)
    assert fail_svc_once == [False]
    assert email_svc.messages == []
    topup_failure_notice.send_topup_failure_email(ws_bld, "pi_bld", settings=settings)
    assert len(email_svc.messages) == 1

    # 4. Email service returning False after claim logs send_failed (no address) and releases the claim
    # so a replay succeeds (restoring previous last_sent_at). Raising after claim stays at-most-once.
    false_svc = _CapturingEmailService(result=False)
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: false_svc)
    user_f = STORE.ensure_user("send-false@example.com", email_verified=True)
    ws_f = STORE.list_workspaces_for_user(user_f.id)[0].id
    f_before = live_credit_summary(ws_f)
    assert f_before is not None
    # Seed a prior sent email >6h earlier to confirm release restores previous last_sent_at (not None).
    STORE.record_topup_failure(
        ws_f,
        payment_intent_id="pi_sf_prev",
        failure_event_created=t0 - 10,
        failure_event_id="evt_sf_prev",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=f_before["total_credits"],
        reason="card_declined",
        initiating_user_id=user_f.id,
    )
    prev_claim = STORE.claim_topup_failure_email(
        ws_f,
        user_f.id,
        "pi_sf_prev",
        clock[0],
        expected_failure_event_id="evt_sf_prev",
        expected_recipient_email="send-false@example.com",
    )
    assert prev_claim is not None
    clock[0] = base_time + dt.timedelta(hours=7)
    STORE.record_topup_failure(
        ws_f,
        payment_intent_id="pi_sf",
        failure_event_created=int(clock[0].timestamp()),
        failure_event_id="evt_sf",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=f_before["total_credits"],
        reason="card_declined",
        initiating_user_id=user_f.id,
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=topup_failure_notice.__name__):
        topup_failure_notice.send_topup_failure_email(ws_f, "pi_sf", settings=settings)
    assert len(false_svc.messages) == 1
    assert any(r.message == "topup_failed_email.send_failed" for r in caplog.records)
    assert all(
        "send-false@example.com" not in json.dumps({k: str(v) for k, v in r.__dict__.items()})
        for r in caplog.records
    )
    sf_notice = STORE.get_topup_failure_notice(ws_f)
    assert sf_notice is not None and sf_notice.emailed_payment_intent_ids == ["pi_sf_prev"]
    sf_user = STORE.topup_failure_email_users.get(user_f.id)  # type: ignore[attr-defined]
    assert sf_user is not None and sf_user.last_sent_at == prev_claim.claimed_at
    # Replay once send() returns True delivers exactly one accepted email.
    ok_replay_svc = _CapturingEmailService(result=True)
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: ok_replay_svc)
    topup_failure_notice.send_topup_failure_email(ws_f, "pi_sf", settings=settings)
    assert len(ok_replay_svc.messages) == 1
    # Replay again after acceptance sends nothing.
    topup_failure_notice.send_topup_failure_email(ws_f, "pi_sf", settings=settings)
    assert len(ok_replay_svc.messages) == 1

    # 4b. Raising after claim stays at-most-once (no release on replay).
    clock[0] = base_time + dt.timedelta(hours=14)
    STORE.record_topup_failure(
        ws_f,
        payment_intent_id="pi_sf_raise",
        failure_event_created=int(clock[0].timestamp()),
        failure_event_id="evt_sf_raise",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=f_before["total_credits"],
        reason="card_declined",
        initiating_user_id=user_f.id,
    )
    raise_attempts = [0]

    class _RaiseThenOk:
        def send(
            self,
            _message: EmailMessage,
            *,
            before_dispatch: Callable[[], bool] | None = None,
        ) -> bool:
            if before_dispatch is not None and not before_dispatch():
                return False
            raise_attempts[0] += 1
            if raise_attempts[0] == 1:
                raise RuntimeError("transient ses timeout")
            return True

    raise_releases: list[str] = []
    orig_release = STORE.release_topup_failure_email_claim
    def _spy_raise_release(*a: Any, **kw: Any) -> Any:
        raise_releases.append(a[2])
        return orig_release(*a, **kw)

    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: _RaiseThenOk())
    with monkeypatch.context() as mp:
        mp.setitem(STORE.__dict__, "release_topup_failure_email_claim", _spy_raise_release)
        topup_failure_notice.send_topup_failure_email(ws_f, "pi_sf_raise", settings=settings)
        topup_failure_notice.send_topup_failure_email(ws_f, "pi_sf_raise", settings=settings)
    assert raise_attempts == [1]
    assert raise_releases == []
    raise_notice = STORE.get_topup_failure_notice(ws_f)
    assert raise_notice is not None and "pi_sf_raise" in raise_notice.emailed_payment_intent_ids

    # 4c. Raising or returning False before before_dispatch (no claim) consumes nothing and retry sends once.
    user_pre = STORE.ensure_user("send-pre-fail@example.com", email_verified=True)
    ws_pre = STORE.list_workspaces_for_user(user_pre.id)[0].id
    pre_summary = live_credit_summary(ws_pre)
    assert pre_summary is not None
    STORE.record_topup_failure(
        ws_pre,
        payment_intent_id="pi_pre_fail",
        failure_event_created=int(clock[0].timestamp()),
        failure_event_id="evt_pre_fail",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=pre_summary["total_credits"],
        reason="card_declined",
        initiating_user_id=user_pre.id,
    )
    pre_step = [0]
    pre_sent: list[EmailMessage] = []

    class _PreFailTwiceThenOk:
        def send(
            self,
            message: EmailMessage,
            *,
            before_dispatch: Callable[[], bool] | None = None,
        ) -> bool:
            pre_step[0] += 1
            if pre_step[0] == 1:
                raise RuntimeError("pre-dispatch lookup error")
            if pre_step[0] == 2:
                return False
            if before_dispatch is not None and not before_dispatch():
                return False
            pre_sent.append(message)
            return True

    pre_claims: list[str] = []
    pre_releases: list[str] = []
    orig_claim_bound = STORE.claim_topup_failure_email
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: _PreFailTwiceThenOk())
    with monkeypatch.context() as mp:
        def _spy_pre_claim(*a: Any, **kw: Any) -> Any:
            pre_claims.append(a[2])
            return orig_claim_bound(*a, **kw)

        def _spy_pre_release(*a: Any, **kw: Any) -> Any:
            pre_releases.append(a[2])
            return orig_release(*a, **kw)

        mp.setitem(STORE.__dict__, "claim_topup_failure_email", _spy_pre_claim)
        mp.setitem(STORE.__dict__, "release_topup_failure_email_claim", _spy_pre_release)
        topup_failure_notice.send_topup_failure_email(ws_pre, "pi_pre_fail", settings=settings)
        topup_failure_notice.send_topup_failure_email(ws_pre, "pi_pre_fail", settings=settings)
        assert pre_claims == []
        assert pre_releases == []
        assert pre_sent == []
        assert user_pre.id not in _mem_store().topup_failure_email_users
        topup_failure_notice.send_topup_failure_email(ws_pre, "pi_pre_fail", settings=settings)
    assert pre_claims == ["pi_pre_fail"]
    assert pre_releases == []
    assert len(pre_sent) == 1


def test_topup_failure_recipient_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    clock = [dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])
    settings = Settings(environment="test")
    t0 = int(clock[0].timestamp())
    client = _stripe_client()

    owner, ws = _sign_in_user(client, "rcpt-owner@example.com")
    ws_summary = live_credit_summary(ws)
    assert ws_summary is not None
    cur_credits = ws_summary["total_credits"]

    removed = STORE.ensure_user("rcpt-removed@example.com", email_verified=True)
    plain = STORE.ensure_user("rcpt-plain@example.com", email_verified=True)
    unverified_admin = STORE.ensure_user("rcpt-unver@example.com", email_verified=False)
    disabled_admin = STORE.ensure_user("rcpt-disabled@example.com", email_verified=True)
    verified_admin = STORE.ensure_user("rcpt-admin@example.com", email_verified=True)
    assert removed.email and plain.email and unverified_admin.email and disabled_admin.email and verified_admin.email
    STORE.add_members(ws, [removed.email, unverified_admin.email, disabled_admin.email, verified_admin.email], role="admin")
    STORE.add_members(ws, [plain.email], role="member")
    STORE.remove_members(ws, [removed.id])
    disabled_admin.disabled = True

    for offset, initiator_id in enumerate((removed.id, plain.id, unverified_admin.id, disabled_admin.id), start=1):
        pi_id = f"pi_rcpt_no_{offset}"
        STORE.record_topup_failure(
            ws,
            payment_intent_id=pi_id,
            failure_event_created=t0 + offset,
            failure_event_id=f"evt_rcpt_no_{offset}",
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=cur_credits,
            reason="card_declined",
            initiating_user_id=initiator_id,
        )
        topup_failure_notice.send_topup_failure_email(ws, pi_id, settings=settings)
    assert email_svc.messages == []

    # Present-but-invalid initiating_user_id sends nothing (no owner fallback) and is never persisted verbatim.
    for offset, bad_initiator in enumerate(("not-a-uuid", "", "alice@example.com", None), start=20):
        pi_id = f"pi_rcpt_bad_{offset}"
        assert client.post(
            "/v1/internal/stripe/webhook",
            json=_failed_pi_event(
                event_id=f"evt_rcpt_bad_{offset}",
                pi_id=pi_id,
                workspace_id=ws,
                extra_metadata={"initiating_user_id": bad_initiator},
                created=t0 + offset,
            ),
        ).status_code == 200
        stored = STORE.get_topup_failure_notice(ws)
        assert stored is not None and stored.initiating_user_id is None and stored.initiating_user_invalid is True
        assert client.post(
            "/v1/internal/stripe/webhook",
            json=_expired_session_event(event_id=f"evt_rcpt_bad_exp_{offset}", pi_id=pi_id, workspace_id=ws),
        ).status_code == 200
    assert email_svc.messages == []

    # Verified admin receives it.
    STORE.record_topup_failure(
        ws,
        payment_intent_id="pi_rcpt_admin",
        failure_event_created=t0 + 40,
        failure_event_id="evt_rcpt_admin",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=cur_credits,
        reason="card_declined",
        initiating_user_id=verified_admin.id,
    )
    topup_failure_notice.send_topup_failure_email(ws, "pi_rcpt_admin", settings=settings)
    assert [m.to for m in email_svc.messages] == ["rcpt-admin@example.com"]

    # Absent initiator (key omitted) falls back to verified workspace owner.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_rcpt_owner",
            pi_id="pi_rcpt_owner",
            workspace_id=ws,
            created=t0 + 41,
        ),
    ).status_code == 200
    stored_owner = STORE.get_topup_failure_notice(ws)
    assert stored_owner is not None and stored_owner.initiating_user_id is None and stored_owner.initiating_user_invalid is False
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_rcpt_owner_exp", pi_id="pi_rcpt_owner", workspace_id=ws),
    ).status_code == 200
    assert [m.to for m in email_svc.messages] == ["rcpt-admin@example.com", "rcpt-owner@example.com"]

    # Missing initiator with unverified owner sends nothing.
    unver_owner = STORE.ensure_user("rcpt-unver-owner@example.com", email_verified=False)
    ws_unver = STORE.list_workspaces_for_user(unver_owner.id)[0].id
    unver_summary = live_credit_summary(ws_unver)
    assert unver_summary is not None
    STORE.record_topup_failure(
        ws_unver,
        payment_intent_id="pi_rcpt_unver_owner",
        failure_event_created=t0 + 42,
        failure_event_id="evt_rcpt_unver_owner",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=unver_summary["total_credits"],
        reason="card_declined",
        initiating_user_id=None,
    )
    topup_failure_notice.send_topup_failure_email(ws_unver, "pi_rcpt_unver_owner", settings=settings)
    assert len(email_svc.messages) == 2


@pytest.mark.parametrize("backend", ["memory", "spanner"])
def test_auto_refill_claim_unaffected_by_topup_failure_notice(backend: str) -> None:
    now = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    store = InMemoryStore() if backend == "memory" else make_fake_store()[0]
    ws = store.create_workspace(owner_user_id=_USR_1, name="refill-ws", trial_credit_microdollars=1).id
    store.update_auto_refill_settings(
        ws, enabled=True, threshold_microdollars=5_000_000, amount_microdollars=20_000_000
    )
    store.set_stripe_customer(ws, customer_id="cus_rf", payment_method_id="pm_rf")
    account = store.get_credit_account(ws)
    assert account is not None
    expected = dataclasses.replace(account)

    store.record_topup_failure(
        ws,
        payment_intent_id="pi_concurrent_fail",
        failure_event_created=int(now.timestamp()),
        failure_event_id="evt_concurrent_fail",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=1,
        reason="card_declined",
        initiating_user_id=_USR_1,
    )
    assert store.claim_auto_refill(expected, candidate="cand-1", payload_hash="hash-1") == ("claimed", "cand-1")


def test_auto_refill_service_unaffected_by_failure_between_read_and_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)
    user = STORE.ensure_user(
        "refill-svc@example.com", email_verified=True, trial_credit_microdollars=0
    )
    ws = STORE.list_workspaces_for_user(user.id)[0].id
    STORE.update_auto_refill_settings(
        ws, enabled=True, threshold_microdollars=5_000_000, amount_microdollars=20_000_000
    )
    STORE.set_stripe_customer(ws, customer_id="cus_rf_svc", payment_method_id="pm_rf_svc")
    orig_refill_balance = auto_refill.refill_balance

    def _recording_balance(workspace_id: str, **kwargs: Any) -> Any:
        topup_failure_notice.handle_manual_topup_failure(
            {
                "id": "pi_between",
                "amount": 2659,
                "metadata": {
                    "workspace_id": workspace_id,
                    "payment_method": "card",
                    "credit_amount_microdollars": "25000000",
                    "processing_fee_cents": "159",
                },
                "last_payment_error": {"code": "card_declined"},
            },
            event_created=int(now.timestamp()),
            event_id="evt_between",
        )
        return orig_refill_balance(workspace_id, **kwargs)

    monkeypatch.setattr(auto_refill, "refill_balance", _recording_balance)
    monkeypatch.setattr(
        stripe.PaymentIntent,
        "create",
        lambda **_kw: SimpleNamespace(id="pi_rf_created"),
    )
    outcome = auto_refill.maybe_charge_after_settle(
        ws, settings=Settings(environment="test", stripe_secret_key="sk_test_rf")  # noqa: S106
    )
    assert outcome.fired is True and outcome.reason == "charged"
    assert STORE.get_topup_failure_notice(ws) is not None


def test_oversized_and_missing_amount_metadata_renders_generically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    now = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    t0 = int(now.timestamp())
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)
    client = _stripe_client()
    user, ws = _sign_in_user(client, "oversized@example.com")
    oversized = MAX_CHECKOUT_DOLLARS * MICRODOLLARS_PER_DOLLAR + 10_000
    huge_str = "1" + "0" * 5000

    # Oversized principal sent through the webhook still classifies as topup and renders generically.
    for offset, raw_principal in enumerate((str(oversized), huge_str), start=1):
        resp = client.post(
            "/v1/internal/stripe/webhook",
            json=_failed_pi_event(
                event_id=f"evt_big_{offset}",
                pi_id=f"pi_big_{offset}",
                workspace_id=ws,
                initiating_user_id=user.id,
                amount=10485,
                credit_amount_microdollars=raw_principal,
                processing_fee_cents="485",
                created=t0 + offset,
            ),
        )
        assert resp.status_code == 200
        notice = STORE.get_topup_failure_notice(ws)
        assert notice is not None and notice.credit_amount_microdollars is None
        page = client.get("/console/credits").text
        assert "Your recent top-up didn&#39;t go through" in page
        assert "10,000.01" not in page
        assert "$104.85" not in page

    topup_failure_notice.send_topup_failure_email(
        ws, "pi_big_2", settings=Settings(environment="test")
    )
    assert len(email_svc.messages) == 1
    assert "Your top-up for workspace “Personal Workspace” didn't go through" in email_svc.messages[0].text_body
    assert "10,000.01" not in email_svc.messages[0].text_body
    assert "$104.85" not in email_svc.messages[0].text_body

    # Even if an oversized amount is handed directly to active_topup_failure_notice, it renders generically.
    direct = topup_failure_notice.active_topup_failure_notice(
        TopupFailureNotice(
            workspace_id=ws,
            failed_at="2026-12-15T10:00:00Z",
            failure_event_created=t0,
            payment_intent_id="pi_big_direct",
            credit_amount_microdollars=oversized,
            credits_at_failure_microdollars=0,
            reason="card_declined",
        ),
        current_credits_microdollars=0,
        now=now,
    )
    assert direct is not None and direct["message"].startswith("Your recent top-up didn't go through")

    # Payment history uses the same bounded parser; oversized/out-of-range amounts render safely as Unknown.
    fake_pis = [
        {
            "id": "pi_hist_huge_principal",
            "created": t0,
            "amount": 10485,
            "currency": "usd",
            "status": "succeeded",
            "metadata": {
                "workspace_id": ws,
                "credit_amount_microdollars": huge_str,
                "processing_fee_cents": "485",
                "payment_method": "card",
            },
        },
        {
            "id": "pi_hist_huge_amount",
            "created": t0 - 60,
            "amount": 10**400,
            "currency": "usd",
            "status": "succeeded",
            "metadata": {
                "workspace_id": ws,
                "credit_amount_microdollars": "1" + "0" * 400,
                "processing_fee_cents": "1" + "0" * 400,
            },
        },
        {
            "id": "pi_hist_ok",
            "created": t0 - 120,
            "amount": 2659,
            "currency": "usd",
            "status": "succeeded",
            "metadata": {
                "workspace_id": ws,
                "credit_amount_microdollars": "25000000",
                "processing_fee_cents": "159",
                "payment_method": "card",
            },
        },
    ]
    monkeypatch.setattr(
        stripe_billing.stripe.PaymentIntent,
        "search",
        lambda **_kw: SimpleNamespace(data=fake_pis),
    )
    parsed_payments = stripe_billing.list_workspace_payments(
        workspace_id=ws,
        settings=Settings(environment="test", stripe_secret_key="sk_test_hist"),  # noqa: S106
    )
    assert parsed_payments[0]["amount_cents"] == 10485
    assert parsed_payments[0]["credit_amount_cents"] is None
    assert parsed_payments[0]["processing_fee_cents"] is None
    assert parsed_payments[1]["amount_cents"] is None
    assert parsed_payments[1]["credit_amount_cents"] is None
    assert parsed_payments[1]["processing_fee_cents"] is None
    assert parsed_payments[2]["credit_amount_cents"] == 2500
    assert parsed_payments[2]["processing_fee_cents"] == 159

    monkeypatch.setattr(credits_route, "list_workspace_payments", lambda **_kw: parsed_payments)
    details_resp = client.get("/console/credits/stripe-details")
    assert details_resp.status_code == 200
    assert "$104.85" in details_resp.text
    assert "Unknown" in details_resp.text
    assert "$25.00 credit" in details_resp.text

    # Direct template render with raw unparsed huge ints also stays safe (no OverflowError).
    raw_html = render_template(
        "console/_credits_payment_history.html",
        payments=[
            {"created_at": t0, "amount_cents": 10**400, "credit_amount_cents": 10**400, "processing_fee_cents": 10**400},
            {"created_at": t0, "amount_cents": 500, "credit_amount_cents": 10**400, "processing_fee_cents": 0},
        ],
        payments_available=True,
        wallet_only_billing=False,
    )
    assert "Unknown" in raw_html
    assert "$5.00" in raw_html


def test_logging_and_background_task_failures_never_break_webhooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _RaisingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise RuntimeError("logging handler boom")

    class _RaisingBackgroundTasks(BackgroundTasks):
        def add_task(self, func: Any, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("background add_task boom")

    now = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    t0 = int(now.timestamp())
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)

    handler = _RaisingHandler(level=logging.NOTSET)
    loggers = [
        logging.getLogger(stripe_outcome_log.__name__),
        logging.getLogger(topup_failure_notice.__name__),
        logging.getLogger(routable_route.__name__),
        logging.getLogger(webhook_route.__name__),
        logging.getLogger(acquisition.__name__),
    ]
    for target in loggers:
        target.addHandler(handler)
    try:
        # Paid Stripe checkout still credits even when logging raises on every level (including acquisition).
        client = _stripe_client()
        user, ws = _sign_in_user(client, "nonthrow@example.com")
        STORE.create_acquisition_attribution(
            AcquisitionAttribution(
                workspace_id=ws,
                anonymous_id="b" * 32,
                first_touch={"utm_source": "direct", "utm_medium": "none"},
                last_touch={"utm_source": "direct", "utm_medium": "none"},
                signup_provider="email",
                starter_credit_microdollars=0,
                signup_at="2026-12-15T00:00:00Z",
                milestones={},
            )
        )
        before = live_credit_summary(ws)
        assert before is not None
        paid_resp = client.post(
            "/v1/internal/stripe/webhook",
            json={
                "id": "evt_nt_paid",
                "type": "checkout.session.completed",
                "created": t0,
                "data": {
                    "object": {
                        "id": "cs_nt_paid",
                        "mode": "payment",
                        "payment_status": "paid",
                        "amount_total": 2500,
                        "currency": "usd",
                        "payment_intent": "pi_nt_paid",
                        "metadata": {
                            "workspace_id": ws,
                            "payment_method": "card",
                            "credit_amount_microdollars": "25000000",
                            "processing_fee_cents": "0",
                            "charge_amount_cents": "2500",
                        },
                    }
                },
            },
        )
        assert paid_resp.status_code == 200 and paid_resp.json()["data"]["credited"] is True
        after = live_credit_summary(ws)
        assert after is not None and after["total_credits"] == before["total_credits"] + 25_000_000

        # Acquisition helper raising directly also still credits and returns 200 (with warning logged if logger works).
        orig_rec_purchase = webhook_route.record_credit_purchase
        orig_rec_pm = webhook_route.record_payment_method_saved
        monkeypatch.setattr(
            webhook_route,
            "record_credit_purchase",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("acq purchase boom")),
        )
        monkeypatch.setattr(
            webhook_route,
            "record_payment_method_saved",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("acq pm boom")),
        )
        paid_resp2 = client.post(
            "/v1/internal/stripe/webhook",
            json={
                "id": "evt_nt_paid_2",
                "type": "checkout.session.completed",
                "created": t0 + 1,
                "data": {
                    "object": {
                        "id": "cs_nt_paid_2",
                        "mode": "payment",
                        "payment_status": "paid",
                        "amount_total": 1000,
                        "currency": "usd",
                        "payment_intent": "pi_nt_paid_2",
                        "metadata": {"workspace_id": ws, "payment_method": "card"},
                    }
                },
            },
        )
        assert paid_resp2.status_code == 200 and paid_resp2.json()["data"]["credited"] is True
        refill_resp = client.post(
            "/v1/internal/stripe/webhook",
            json={
                "id": "evt_nt_refill",
                "type": "payment_intent.succeeded",
                "created": t0 + 2,
                "data": {
                    "object": {
                        "id": "pi_nt_refill",
                        "amount": 500,
                        "currency": "usd",
                        "customer": "cus_nt",
                        "payment_method": "pm_nt",
                        "metadata": {
                            "workspace_id": ws,
                            "auto_refill": "true",
                            "amount_microdollars": "5000000",
                        },
                    }
                },
            },
        )
        assert refill_resp.status_code == 200 and refill_resp.json()["data"]["credited"] is True
        after2 = live_credit_summary(ws)
        assert after2 is not None and after2["total_credits"] == after["total_credits"] + 15_000_000
        monkeypatch.setattr(webhook_route, "record_credit_purchase", orig_rec_purchase)
        monkeypatch.setattr(webhook_route, "record_payment_method_saved", orig_rec_pm)

        # BackgroundTasks.add_task raising + raising logger never fails the expired webhook handler.
        STORE.record_topup_failure(
            ws,
            payment_intent_id="pi_nt_exp",
            failure_event_created=t0,
            failure_event_id="evt_nt_exp_fail",
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=after2["total_credits"],
            reason="card_declined",
            initiating_user_id=user.id,
        )
        result = webhook_route._handle_stripe_event(
            _expired_session_event(event_id="evt_nt_exp", pi_id="pi_nt_exp", workspace_id=ws),
            Settings(environment="test"),
            _RaisingBackgroundTasks(),
        )
        assert result == {"data": {"ignored": True, "event_id": "evt_nt_exp"}}

        # Entry points swallow exceptions even when both body and fallback log.warning fail.
        monkeypatch.setattr(stripe_outcome_log, "extract_stripe_event", lambda _e: (_ for _ in ()).throw(RuntimeError("x")))
        stripe_outcome_log.log_stripe_event({"id": "evt_x", "type": "payment_intent.canceled"})
        monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: _CapturingEmailService(error=RuntimeError("ses")))
        topup_failure_notice.send_topup_failure_email(ws, "pi_nt_exp", settings=Settings(environment="test"))

        # Routable 503 path still returns 503 when logging raises on every level.
        rt_settings = _routable_settings()
        rt_client = TestClient(create_app(rt_settings, init_observability=False, configure_store_arg=False))

        class _BoomRoutable:
            def __init__(self, *_a: Any, **_k: Any) -> None:
                pass

            async def retrieve_payable(self, _payable_id: str) -> dict[str, Any]:
                raise RoutableAPIError("upstream_down")

        monkeypatch.setattr(routable_route, "RoutableClient", _BoomRoutable)
        body, headers = _signed_routable(
            rt_settings,
            {"event_name": "payable.status_changed", "event_resource": "payable", "company_id": "co-tr", "object_id": "pay-nt"},
        )
        assert rt_client.post("/v1/internal/routable/webhook", content=body, headers=headers).status_code == 503
    finally:
        for target in loggers:
            target.removeHandler(handler)


def test_checkout_session_exact_kwargs_when_link_test_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = STORE.ensure_user("exact-kwargs@example.com", email_verified=True)
    ws = STORE.list_workspaces_for_user(user.id)[0].id
    now_ts = 1_765_800_000.0
    expected_expiry = int(now_ts) + 3600
    monkeypatch.setattr(stripe_billing, "payment_account_signals", lambda _w, _u: {"tr_email_verified": "true"})

    base_metadata = {
        "workspace_id": ws,
        "payment_method": "card",
        "credit_amount_microdollars": "25000000",
        "processing_fee_cents": "159",
        "charge_amount_cents": "2659",
        "fee_variable_basis_points": "290",
        "fee_fixed_cents": "30",
        "fee_minimum_cents": "80",
        "fee_multiplier_basis_points": "15000",
        "initiating_user_id": user.id,
        "tr_email_verified": "true",
    }
    expected_line_items = [
        {
            "price_data": {
                "currency": "usd",
                "product_data": {"name": "TrustedRouter credits"},
                "unit_amount": 2500,
            },
            "quantity": 1,
        },
        {
            "price_data": {
                "currency": "usd",
                "product_data": {"name": "Payment processing fee"},
                "unit_amount": 159,
            },
            "quantity": 1,
        },
    ]
    pre_change_auto = {
        "mode": "payment",
        "success_url": "https://router.example.com/ok",
        "cancel_url": "https://router.example.com/cancel",
        "line_items": expected_line_items,
        "metadata": base_metadata,
        "customer_creation": "always",
        "customer_email": "exact-kwargs@example.com",
        "payment_intent_data": {"setup_future_usage": "off_session", "metadata": base_metadata},
    }

    for cfg_id, pct in (("", 0), ("pmc_nolink", 0), ("", 100)):
        captured: dict[str, Any] = {}
        monkeypatch.setattr(stripe_billing.time, "time", lambda: now_ts)
        def _create(target: dict[str, Any] = captured, **kw: Any) -> dict[str, str]:
            target.update(kw)
            return {"id": "cs_eq", "url": "https://checkout.stripe.test/eq"}

        monkeypatch.setattr(stripe_billing.stripe.checkout.Session, "create", _create)
        stripe_billing.create_checkout_session(
            body=CheckoutRequest(
                amount=25,
                payment_method="auto",
                success_url="https://router.example.com/ok",
                cancel_url="https://router.example.com/cancel",
            ),
            workspace_id=ws,
            initiating_user_id=user.id,
            customer_email="exact-kwargs@example.com",
            customer_id=None,
            settings=Settings(
                environment="test",
                stripe_secret_key="sk_test_eq",  # noqa: S106
                stripe_no_link_payment_method_configuration=cfg_id,
                stripe_no_link_test_percent=pct,
            ),
        )
        assert captured == {**pre_change_auto, "expires_at": expected_expiry}, (cfg_id, pct)


def test_routable_external_id_lookup_and_privacy_in_every_allowed_field(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _routable_settings()
    client = TestClient(create_app(settings, init_observability=False, configure_store_arg=False))
    fixed_user_id = "44444444-4444-4444-8444-444444444444"
    with monkeypatch.context() as mp:
        fixed_ids = iter(
            [uuid.UUID(fixed_user_id), uuid.UUID("55555555-5555-4555-8555-555555555555")]
        )
        mp.setattr("trusted_router.storage.uuid.uuid4", lambda: next(fixed_ids))
        user = STORE.ensure_user("rt-ext@example.com", email_verified=True)
    assert user.id == fixed_user_id
    payout_id = "po_1111111111111111111_" + "a" * 32
    amount = 100 * MICRODOLLARS_PER_DOLLAR
    assert STORE.credit_user_earnings(user.id, amount, f"fund:{payout_id}")
    cashout = EarningsCashout(
        id=payout_id,
        user_id=user.id,
        amount_microdollars=amount,
        state="reserved",
        balance_status="reserved",
        idempotency_fingerprint=payout_request_fingerprint(
            user_id=user.id,
            amount_microdollars=amount,
            routable_company_id="co-creator",
            payment_method_id="pm-bank",
        ),
        routable_idempotency_key=f"rk-{payout_id}",
        external_id="98765",
        routable_company_id="co-creator",
        payment_method_id="pm-bank",
    )
    STORE.reserve_earnings_cashout(
        cashout, idempotency_entity_id=payout_idempotency_entity_id(user.id, payout_id)
    )

    class _IntExternalRoutable:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        async def retrieve_payable(self, payable_id: str) -> dict[str, Any]:
            return {
                "id": payable_id,
                "external_id": 98765,
                "status": "COMPLETED",
                "amount": "100.00",
                "currency_code": "USD",
            }

    monkeypatch.setattr(routable_route, "RoutableClient", _IntExternalRoutable)
    body, headers = _signed_routable(
        settings,
        {"event_name": "payable.status_changed", "event_resource": "payable", "company_id": "co-tr", "object_id": "pay-int"},
    )
    with caplog.at_level(logging.INFO, logger=routable_route.__name__):
        assert client.post("/v1/internal/routable/webhook", content=body, headers=headers).status_code == 200
    updated = STORE.get_earnings_cashout(user.id, cashout.id)
    assert updated is not None and updated.balance_status == "paid"
    status_rec = [r for r in caplog.records if r.message == "routable.payable_status"][0]
    standard_attrs = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}
    extras = {k: v for k, v in status_rec.__dict__.items() if k not in standard_attrs}
    expected_fp = hashlib.sha256(b"98765").hexdigest()[:16]
    assert extras == {
        "routable_payable_id_fingerprint": hashlib.sha256(b"pay-int").hexdigest()[:16],
        "routable_status": "completed",
        "routable_amount": "100.00",
        "currency": "usd",
        "routable_external_id_fingerprint": expected_fp,
        "cashout_id": payout_id,
        "user_id": fixed_user_id,
        "amount_microdollars": amount,
    }

    def _contains_raw_external_id(value: Any) -> bool:
        if isinstance(value, str):
            return value == "98765" or "98765" in value
        if isinstance(value, bytes | bytearray):
            return b"98765" in value
        if isinstance(value, int) and not isinstance(value, bool):
            return value == 98765 or "98765" in str(value)
        if isinstance(value, float):
            return "98765" in str(value)
        if isinstance(value, Mapping):
            return any(
                _contains_raw_external_id(k) or _contains_raw_external_id(v)
                for k, v in value.items()
            )
        if isinstance(value, list | tuple | set | frozenset):
            return any(_contains_raw_external_id(item) for item in value)
        return "98765" in str(value)

    assert not _contains_raw_external_id(extras)
    assert "98765" not in status_rec.getMessage()

    # Privacy: name, email, and phone in every allowed Routable field never reach the log record.
    for pii in ("Alice Secretname", "alice@example.com", "+15550199999", "555-019-9999", "4155550199"):
        caplog.clear()
        bad_cashout = dataclasses.replace(cashout, id=pii, user_id=pii, external_id=pii, currency=pii)
        with caplog.at_level(logging.INFO, logger=routable_route.__name__):
            routable_route._log_webhook_received(
                {"event_resource": pii, "event_type": pii, "event_name": pii, "object_id": pii}
            )
            routable_route._log_webhook_failed(
                {"event_resource": pii, "object_id": pii}, ValueError(pii)
            )
            routable_route._log_payable_status(
                payable_id=pii,
                payable={"amount": pii, "currency_code": pii, "currency": pii, "status": pii},
                status=pii,
                external_id=pii,
                cashout=bad_cashout,
            )
        for rec in caplog.records:
            dumped = json.dumps({k: str(v) for k, v in rec.__dict__.items()})
            assert pii not in dumped, (pii, rec.message, dumped)


# ---------------------------------------------------------------------------
# Part 6: Review round-2 regression tests (ledger check, ordering, cross-check,
# acquisition logging guard, rollout.sh config)
# ---------------------------------------------------------------------------


def test_expiry_before_failure_and_paid_expiry_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    base_time = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    clock = [base_time]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])
    t0 = int(base_time.timestamp())
    settings = Settings(environment="test")

    user = STORE.ensure_user("exp-first@example.com", email_verified=True)
    ws = STORE.list_workspaces_for_user(user.id)[0].id

    # Expiry arrives before failure: stores expired_payment_intent_ids and enqueues nothing yet.
    bg = BackgroundTasks()
    webhook_route._handle_stripe_event(
        _expired_session_event(
            event_id="evt_ef_exp",
            pi_id="pi_ef_1",
            workspace_id=ws,
            initiating_user_id=user.id,
            created=t0,
        ),
        settings,
        bg,
    )
    assert bg.tasks == []
    assert email_svc.messages == []
    stub = STORE.get_topup_failure_notice(ws)
    assert stub is not None and stub.expired_payment_intent_ids == ["pi_ef_1"]
    assert topup_failure_notice.get_active_topup_failure_notice(ws, now=clock[0]) is None

    # Matching failure arrives second: records notice and enqueues the email via BackgroundTasks.
    webhook_route._handle_stripe_event(
        _failed_pi_event(
            event_id="evt_ef_fail",
            pi_id="pi_ef_1",
            workspace_id=ws,
            initiating_user_id=user.id,
            created=t0 - 10,
        ),
        settings,
        bg,
    )
    assert email_svc.messages == []
    assert len(bg.tasks) == 1
    assert tuple(bg.tasks[0].args) == (ws, "pi_ef_1")
    bg.tasks[0].func(*bg.tasks[0].args, **bg.tasks[0].kwargs)
    assert len(email_svc.messages) == 1

    # Redelivering expiry or failure sends nothing further.
    bg_dup = BackgroundTasks()
    webhook_route._handle_stripe_event(
        _expired_session_event(event_id="evt_ef_exp_2", pi_id="pi_ef_1", workspace_id=ws, created=t0 + 1),
        settings,
        bg_dup,
    )
    webhook_route._handle_stripe_event(
        _failed_pi_event(event_id="evt_ef_fail_2", pi_id="pi_ef_1", workspace_id=ws, initiating_user_id=user.id, created=t0 + 2),
        settings,
        bg_dup,
    )
    for task in bg_dup.tasks:
        task.func(*task.args, **task.kwargs)
    assert len(email_svc.messages) == 1

    # Expiry for pi_2 while active failure is pi_1 preserves pi_1's notice and triggers once pi_2 fails.
    user_p = STORE.ensure_user("exp-preserve@example.com", email_verified=True)
    ws_p = STORE.list_workspaces_for_user(user_p.id)[0].id
    bg_p = BackgroundTasks()
    webhook_route._handle_stripe_event(
        _failed_pi_event(event_id="evt_p1", pi_id="pi_p1", workspace_id=ws_p, initiating_user_id=user_p.id, created=t0),
        settings,
        bg_p,
    )
    webhook_route._handle_stripe_event(
        _expired_session_event(event_id="evt_p2_exp", pi_id="pi_p2", workspace_id=ws_p, created=t0 + 5),
        settings,
        bg_p,
    )
    assert bg_p.tasks == []
    stored_p = STORE.get_topup_failure_notice(ws_p)
    assert stored_p is not None and stored_p.payment_intent_id == "pi_p1" and stored_p.expired_payment_intent_ids == ["pi_p2"]
    webhook_route._handle_stripe_event(
        _failed_pi_event(event_id="evt_p2", pi_id="pi_p2", workspace_id=ws_p, initiating_user_id=user_p.id, created=t0 + 6),
        settings,
        bg_p,
    )
    assert len(bg_p.tasks) == 1
    bg_p.tasks[0].func(*bg_p.tasks[0].args, **bg_p.tasks[0].kwargs)
    assert len(email_svc.messages) == 2

    # payment_status == "paid" or "no_payment_required" expiries are ignored completely.
    client = _stripe_client()
    for idx, paid_status in enumerate(("paid", "no_payment_required"), start=1):
        u_paid, ws_paid = _sign_in_user(client, f"exp-paid-{idx}@example.com")
        assert client.post(
            "/v1/internal/stripe/webhook",
            json=_expired_session_event(
                event_id=f"evt_paid_exp_{idx}",
                pi_id=f"pi_paid_{idx}",
                workspace_id=ws_paid,
                initiating_user_id=u_paid.id,
                payment_status=paid_status,
                created=t0,
            ),
        ).status_code == 200
        assert STORE.get_topup_failure_notice(ws_paid) is None
        assert client.post(
            "/v1/internal/stripe/webhook",
            json=_failed_pi_event(
                event_id=f"evt_paid_fail_{idx}",
                pi_id=f"pi_paid_{idx}",
                workspace_id=ws_paid,
                initiating_user_id=u_paid.id,
                created=t0 + 1,
            ),
        ).status_code == 200
        assert client.post(
            "/v1/internal/stripe/webhook",
            json=_expired_session_event(
                event_id=f"evt_paid_exp_after_{idx}",
                pi_id=f"pi_paid_{idx}",
                workspace_id=ws_paid,
                initiating_user_id=u_paid.id,
                payment_status=paid_status,
                created=t0 + 2,
            ),
        ).status_code == 200
    assert len(email_svc.messages) == 2


def test_stale_25h_failure_ignored_and_notice_uses_event_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    process_time = dt.datetime(2026, 12, 16, 12, 0, 0, tzinfo=dt.UTC)
    clock = [process_time]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])

    client = _stripe_client()
    user, ws = _sign_in_user(client, "event-time@example.com")

    # 25-hour-old and exactly 24-hour-old failures are not recorded and send nothing.
    for hours_ago, tag in ((25, "25h"), (24, "24h")):
        stale_ts = int((process_time - dt.timedelta(hours=hours_ago)).timestamp())
        assert client.post(
            "/v1/internal/stripe/webhook",
            json=_failed_pi_event(
                event_id=f"evt_stale_{tag}",
                pi_id=f"pi_stale_{tag}",
                workspace_id=ws,
                initiating_user_id=user.id,
                created=stale_ts,
            ),
        ).status_code == 200
        assert STORE.get_topup_failure_notice(ws) is None

    # Even if expiry was already stored, a 25-hour-old failure is not recorded and sends nothing.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(
            event_id="evt_stale_pre_exp",
            pi_id="pi_stale_pre",
            workspace_id=ws,
            initiating_user_id=user.id,
            created=int(process_time.timestamp()),
        ),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_stale_pre_fail",
            pi_id="pi_stale_pre",
            workspace_id=ws,
            initiating_user_id=user.id,
            created=int((process_time - dt.timedelta(hours=25)).timestamp()),
        ),
    ).status_code == 200
    stub = STORE.get_topup_failure_notice(ws)
    assert stub is not None and stub.failure_event_created is None and stub.failed_at is None
    assert email_svc.messages == []

    # A failure whose event occurred 3 hours ago displays the event time, not processing time,
    # and expires 24 hours after the event time (21 hours after processing).
    event_time = process_time - dt.timedelta(hours=3)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_delayed_3h",
            pi_id="pi_delayed_3h",
            workspace_id=ws,
            initiating_user_id=user.id,
            created=int(event_time.timestamp()),
        ),
    ).status_code == 200
    notice = STORE.get_topup_failure_notice(ws)
    assert notice is not None and notice.failed_at == "2026-12-16T09:00:00Z"
    page = client.get("/console/credits").text
    assert "2026-12-16 09:00 UTC" in page
    assert "2026-12-16 12:00 UTC" not in page

    clock[0] = event_time + dt.timedelta(hours=23, minutes=59, seconds=59)
    assert "data-topup-failure-notice" in client.get("/console/credits").text
    clock[0] = event_time + dt.timedelta(hours=24)
    assert "data-topup-failure-notice" not in client.get("/console/credits").text


def test_ownership_transfer_between_expiries_sends_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    base_time = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    clock = [base_time]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])
    t0 = int(base_time.timestamp())

    client = _stripe_client()
    owner_a, ws = _sign_in_user(client, "owner-a@example.com")
    owner_b = STORE.ensure_user("owner-b@example.com", email_verified=True)
    assert owner_a.email and owner_b.email
    STORE.add_members(ws, [owner_b.email], role="admin")

    # Initiator-less failure; first expiry emails owner A.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(event_id="evt_xfer_fail", pi_id="pi_xfer", workspace_id=ws, created=t0),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_xfer_exp_1", pi_id="pi_xfer", workspace_id=ws, created=t0 + 60),
    ).status_code == 200
    assert [m.to for m in email_svc.messages] == [owner_a.email]
    notice = STORE.get_topup_failure_notice(ws)
    assert notice is not None and notice.emailed_payment_intent_ids == ["pi_xfer"]

    # Transfer ownership to owner B and advance past the 6h cooldown; redelivered expiry sends nothing.
    STORE.transfer_workspace_ownership(ws, owner_b.id)
    clock[0] = base_time + dt.timedelta(hours=7)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_xfer_exp_2", pi_id="pi_xfer", workspace_id=ws, created=t0 + 120),
    ).status_code == 200
    assert [m.to for m in email_svc.messages] == [owner_a.email]


def test_phone_shaped_inconsistent_principal_and_x402_orphan_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    now = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    t0 = int(now.timestamp())
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)

    client = _stripe_client()
    user, ws = _sign_in_user(client, "phone-principal@example.com")
    # 4155550000 is divisible by 10_000 (415,555 cents = $4,155.55 <= $10,000),
    # so it passes simple range/whole-cent checks but fails the PI amount cross-check.
    phone_principal = "4155550000"
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=stripe_outcome_log.__name__):
        resp = client.post(
            "/v1/internal/stripe/webhook",
            json=_failed_pi_event(
                event_id="evt_phone_p",
                pi_id="pi_phone_p",
                workspace_id=ws,
                initiating_user_id=user.id,
                amount=2659,
                credit_amount_microdollars=phone_principal,
                processing_fee_cents="159",
                created=t0,
            ),
        )
    assert resp.status_code == 200
    log_records = [r for r in caplog.records if r.message == "stripe.payment_failed"]
    assert len(log_records) == 1
    assert not hasattr(log_records[0], "credit_amount_microdollars")
    assert not hasattr(log_records[0], "processing_fee_cents")
    assert phone_principal not in json.dumps({k: str(v) for k, v in log_records[0].__dict__.items()})

    notice = STORE.get_topup_failure_notice(ws)
    assert notice is not None and notice.credit_amount_microdollars is None
    page = client.get("/console/credits").text
    notice_match = re.search(r"data-topup-failure-notice.*?</p>", page)
    assert notice_match is not None
    notice_html = notice_match.group(0)
    assert "Your recent top-up didn&#39;t go through" in notice_html
    assert phone_principal not in page
    assert "4,155.55" not in page
    assert "$26.59" not in notice_html

    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_phone_exp", pi_id="pi_phone_p", workspace_id=ws, created=t0 + 60),
    ).status_code == 200
    assert len(email_svc.messages) == 1
    assert "Your top-up for workspace “Personal Workspace” didn't go through" in email_svc.messages[0].text_body
    assert phone_principal not in email_svc.messages[0].text_body
    assert "4,155.55" not in email_svc.messages[0].text_body

    # Fee and principal are validated strictly as a pair (no absent-fee branch).
    assert stripe_outcome_log.valid_principal_and_fee(
        "20000000", None, amount_cents=2659
    ) == (None, None)
    assert stripe_outcome_log.valid_principal_and_fee(
        "26590000", None, amount_cents=2659
    ) == (None, None)
    assert stripe_outcome_log.valid_principal_and_fee(
        "25000000", "0", amount_cents=2500
    ) == (25_000_000, 0)
    assert stripe_outcome_log.valid_principal_and_fee(
        None, "0", amount_cents=2500
    ) == (None, None)
    assert stripe_outcome_log.valid_principal_and_fee(
        "20000000", "159", amount_cents=2659
    ) == (None, None)
    assert stripe_outcome_log.valid_principal_and_fee(
        "25000000", "abc", amount_cents=2659
    ) == (None, None)
    assert stripe_outcome_log.valid_principal_and_fee(
        "25000000", "159", amount_cents=None
    ) == (None, None)
    assert stripe_outcome_log.valid_principal_and_fee(
        "25000000", "159", amount_cents=2659
    ) == (25_000_000, 159)

    # Pre-existing x402 orphan log validates event_id, payment_intent_id, and workspace_id.
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=webhook_route.__name__):
        orphan_bad = client.post(
            "/v1/internal/stripe/webhook",
            json={
                "id": "bad-event-id",
                "type": "payment_intent.succeeded",
                "data": {
                    "object": {
                        "id": "bad-pi-id",
                        "status": "succeeded",
                        "currency": "usd",
                        "amount": 1000,
                        "amount_received": 1000,
                        "metadata": {
                            "workspace_id": "alice@example.com",
                            "amount_microdollars": "10000000",
                            "payment_method": x402_billing.X402_PAYMENT_METHOD,
                        },
                    }
                },
            },
        )
    assert orphan_bad.status_code == 200 and orphan_bad.json()["data"]["orphan"] is True
    err_recs = [r for r in caplog.records if r.message == "x402.orphan_payment_intent"]
    assert len(err_recs) == 1
    assert not hasattr(err_recs[0], "workspace_id")
    assert not hasattr(err_recs[0], "event_id")
    assert not hasattr(err_recs[0], "payment_intent_id")
    assert "alice@example.com" not in json.dumps({k: str(v) for k, v in err_recs[0].__dict__.items()})

    missing_uuid = str(uuid.uuid4())
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=webhook_route.__name__):
        orphan_ok = client.post(
            "/v1/internal/stripe/webhook",
            json={
                "id": "evt_x402_orphan_uuid",
                "type": "payment_intent.succeeded",
                "data": {
                    "object": {
                        "id": "pi_x402_orphan_uuid",
                        "status": "succeeded",
                        "currency": "usd",
                        "amount": 1000,
                        "amount_received": 1000,
                        "metadata": {
                            "workspace_id": missing_uuid,
                            "amount_microdollars": "10000000",
                            "payment_method": x402_billing.X402_PAYMENT_METHOD,
                        },
                    }
                },
            },
        )
    assert orphan_ok.status_code == 200 and orphan_ok.json()["data"]["orphan"] is True
    err_recs2 = [r for r in caplog.records if r.message == "x402.orphan_payment_intent"]
    assert len(err_recs2) == 1
    assert err_recs2[0].workspace_id == missing_uuid  # type: ignore[attr-defined]
    assert err_recs2[0].event_id == "evt_x402_orphan_uuid"  # type: ignore[attr-defined]
    assert err_recs2[0].payment_intent_id == "pi_x402_orphan_uuid"  # type: ignore[attr-defined]


def test_acquisition_logger_warning_swallowed_on_checkout_credit(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    client = _stripe_client()
    _, ws = _sign_in_user(client, "acq-warn@example.com")
    STORE.create_acquisition_attribution(
        AcquisitionAttribution(
            workspace_id=ws,
            anonymous_id="c" * 32,
            first_touch={"utm_source": "direct", "utm_medium": "none"},
            last_touch={"utm_source": "direct", "utm_medium": "none"},
            signup_provider="email",
            starter_credit_microdollars=0,
            signup_at="2026-12-15T00:00:00Z",
            milestones={},
        )
    )
    monkeypatch.setattr(
        acquisition,
        "_log_conversion",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("log boom")),
    )
    before = live_credit_summary(ws)
    assert before is not None
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=acquisition.__name__):
        resp = client.post(
            "/v1/internal/stripe/webhook",
            json={
                "id": "evt_acq_warn",
                "type": "checkout.session.completed",
                "created": int(now.timestamp()),
                "data": {
                    "object": {
                        "id": "cs_acq_warn",
                        "mode": "payment",
                        "payment_status": "paid",
                        "amount_total": 1500,
                        "currency": "usd",
                        "payment_intent": "pi_acq_warn",
                        "metadata": {"workspace_id": ws, "payment_method": "card"},
                    }
                },
            },
        )
    assert resp.status_code == 200 and resp.json()["data"]["credited"] is True
    after = live_credit_summary(ws)
    assert after is not None and after["total_credits"] == before["total_credits"] + 15_000_000
    assert any(r.message == "acquisition.purchase_log_failed" for r in caplog.records)

    monkeypatch.setattr(
        webhook_route,
        "record_credit_purchase",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("helper boom")),
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=webhook_route.__name__):
        resp2 = client.post(
            "/v1/internal/stripe/webhook",
            json={
                "id": "evt_acq_warn_2",
                "type": "checkout.session.completed",
                "created": int(now.timestamp()) + 1,
                "data": {
                    "object": {
                        "id": "cs_acq_warn_2",
                        "mode": "payment",
                        "payment_status": "paid",
                        "amount_total": 1000,
                        "currency": "usd",
                        "payment_intent": "pi_acq_warn_2",
                        "metadata": {"workspace_id": ws, "payment_method": "card"},
                    }
                },
            },
        )
    assert resp2.status_code == 200 and resp2.json()["data"]["credited"] is True
    after2 = live_credit_summary(ws)
    assert after2 is not None and after2["total_credits"] == after["total_credits"] + 10_000_000
    assert any(r.message == "stripe_webhook.acquisition_log_failed" for r in caplog.records)


def test_rollout_sh_wires_stripe_no_link_env_vars(tmp_path: Any) -> None:
    from pathlib import Path

    from tests.deploy_script_harness import DeployScriptHarness, summarise

    rollout = (Path(__file__).resolve().parents[1] / "scripts/deploy/rollout.sh").read_text(encoding="utf-8")
    env_block = rollout.split("ENV_VARS=(", 1)[1].split("\n)", 1)[0]
    assert '"TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION=${TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION:-}"' in env_block
    assert '"TR_STRIPE_NO_LINK_TEST_PERCENT=${TR_STRIPE_NO_LINK_TEST_PERCENT:-0}"' in env_block

    harness = DeployScriptHarness(tmp_path / "rollout-nolink")
    default_run = harness.run("scripts/deploy/rollout.sh")
    assert default_run.returncode == 0, summarise(default_run)
    deploy_default = next(call for call in default_run.calls if call[3:5] == ["run", "deploy"])
    set_env_default = deploy_default[deploy_default.index("--set-env-vars") + 1]
    assert "|TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION=|" in set_env_default
    assert "|TR_STRIPE_NO_LINK_TEST_PERCENT=0|" in set_env_default

    override_run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={
            "TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION": "pmc_prod_nolink",
            "TR_STRIPE_NO_LINK_TEST_PERCENT": "25",
        },
    )
    assert override_run.returncode == 0, summarise(override_run)
    deploy_override = next(call for call in override_run.calls if call[3:5] == ["run", "deploy"])
    set_env_override = deploy_override[deploy_override.index("--set-env-vars") + 1]
    assert "|TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION=pmc_prod_nolink|" in set_env_override
    assert "|TR_STRIPE_NO_LINK_TEST_PERCENT=25|" in set_env_override

    empty_run = harness.run(
        "scripts/deploy/rollout.sh",
        extra_env={
            "TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION": "",
            "TR_STRIPE_NO_LINK_TEST_PERCENT": "",
        },
    )
    assert empty_run.returncode == 0, summarise(empty_run)
    deploy_empty = next(call for call in empty_run.calls if call[3:5] == ["run", "deploy"])
    set_env_empty = deploy_empty[deploy_empty.index("--set-env-vars") + 1]
    assert "|TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION=|" in set_env_empty
    assert "|TR_STRIPE_NO_LINK_TEST_PERCENT=0|" in set_env_empty

    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/deploy-production.yml").read_text(
            encoding="utf-8"
        )
    )
    rollout_steps = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "scripts/deploy/rollout.sh" in str(step.get("run", ""))
    ]
    assert [step["id"] for step in rollout_steps] == ["warm_all"]
    warm_env = rollout_steps[0]["env"]
    assert warm_env["TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION"] == (
        "${{ vars.TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION || '' }}"
    )
    assert warm_env["TR_STRIPE_NO_LINK_TEST_PERCENT"] == (
        "${{ vars.TR_STRIPE_NO_LINK_TEST_PERCENT || '' }}"
    )
    trust_step = next(
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "scripts/deploy/trust_jobs.sh" in str(step.get("run", ""))
    )
    assert "TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION" not in trust_step.get("env", {})
    assert "TR_STRIPE_NO_LINK_TEST_PERCENT" not in trust_step.get("env", {})


# ---------------------------------------------------------------------------
# Part 7: Review-round-3 regression tests (A-H)
# ---------------------------------------------------------------------------


def test_overlapping_expiries_bounded_lists_and_later_failure_for_emailed_pi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    base_time = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    clock = [base_time]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])
    t0 = int(base_time.timestamp())

    client = _stripe_client()
    user, ws = _sign_in_user(client, "overlap-exp@example.com")

    # Overlapping expiries A, C arrive before failure A -> A's expiry is retained and A is emailed.
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_ov_exp_a", pi_id="pi_ov_a", workspace_id=ws, created=t0),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_ov_exp_c", pi_id="pi_ov_c", workspace_id=ws, created=t0 + 1),
    ).status_code == 200
    assert email_svc.messages == []
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_ov_fail_a",
            pi_id="pi_ov_a",
            workspace_id=ws,
            initiating_user_id=user.id,
            created=t0 + 2,
        ),
    ).status_code == 200
    assert len(email_svc.messages) == 1

    # Another PI (B) fails and is emailed after cooldown; then a distinct later failure for A arrives -> no second email.
    clock[0] = base_time + dt.timedelta(hours=7)
    t1 = int(clock[0].timestamp())
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_ov_fail_b",
            pi_id="pi_ov_b",
            workspace_id=ws,
            initiating_user_id=user.id,
            created=t1,
        ),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_ov_exp_b", pi_id="pi_ov_b", workspace_id=ws, created=t1 + 1),
    ).status_code == 200
    assert len(email_svc.messages) == 2

    clock[0] = base_time + dt.timedelta(hours=14)
    t2 = int(clock[0].timestamp())
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_ov_fail_a_later",
            pi_id="pi_ov_a",
            workspace_id=ws,
            initiating_user_id=user.id,
            created=t2,
        ),
    ).status_code == 200
    assert len(email_svc.messages) == 2
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_ov_exp_a_later", pi_id="pi_ov_a", workspace_id=ws, created=t2 + 1),
    ).status_code == 200
    assert len(email_svc.messages) == 2

    # Both expired_payment_intent_ids and emailed_payment_intent_ids are bounded to the most recent 10.
    mem = InMemoryStore()
    bu = mem.ensure_user("bounded@example.com", email_verified=True, trial_credit_microdollars=0)
    bws = mem.create_workspace(owner_user_id=bu.id, name="bounded-ws", trial_credit_microdollars=0).id
    for idx in range(12):
        mem.record_topup_session_expired(
            bws, payment_intent_id=f"pi_exp_{idx}", now=base_time, current_credits_microdollars=0
        )
    for idx in range(12):
        step_now = base_time + dt.timedelta(hours=7 * idx)
        mem.record_topup_failure(
            bws,
            payment_intent_id=f"pi_em_{idx}",
            failure_event_created=int(step_now.timestamp()),
            failure_event_id=f"evt_em_{idx}",
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=0,
            reason="card_declined",
            initiating_user_id=bu.id,
        )
        assert mem.claim_topup_failure_email(
            bws,
            bu.id,
            f"pi_em_{idx}",
            step_now,
            expected_failure_event_id=f"evt_em_{idx}",
            expected_recipient_email="bounded@example.com",
        ) is not None
    bnotice = mem.get_topup_failure_notice(bws)
    assert bnotice is not None
    assert bnotice.expired_payment_intent_ids == [f"pi_exp_{i}" for i in range(2, 12)]
    assert bnotice.emailed_payment_intent_ids == [f"pi_em_{i}" for i in range(2, 12)]
    assert len(bnotice.emailed_payment_intent_tokens) == 10
    assert set(bnotice.emailed_payment_intent_tokens) == set(bnotice.emailed_payment_intent_ids)


def test_recipient_removed_or_event_changed_before_claim_refuses_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    now = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)
    t0 = int(now.timestamp())
    settings = Settings(environment="test")
    orig_claim = InMemoryStore.claim_topup_failure_email

    injected_modes: list[str] = []
    modes = ("removed", "demoted", "disabled", "unverified", "email_changed", "email_cleared", "deleted_ws")
    for mode in modes:
        owner = STORE.ensure_user(f"rc-owner-{mode}@example.com", email_verified=True)
        ws = STORE.list_workspaces_for_user(owner.id)[0].id
        admin = STORE.ensure_user(f"rc-admin-{mode}@example.com", email_verified=True)
        assert admin.email is not None
        STORE.add_members(ws, [admin.email], role="admin")
        summary = live_credit_summary(ws)
        assert summary is not None
        pi_id = f"pi_rc_{mode}"
        evt_id = f"evt_rc_{mode}"
        STORE.record_topup_failure(
            ws,
            payment_intent_id=pi_id,
            failure_event_created=t0,
            failure_event_id=evt_id,
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=summary["total_credits"],
            reason="card_declined",
            initiating_user_id=admin.id,
        )

        def _mutating_claim(
            self: InMemoryStore,
            workspace_id: str,
            user_id: str,
            payment_intent_id: str,
            claim_now: dt.datetime,
            *,
            expected_failure_event_id: str | None,
            expected_recipient_email: str,
            _mode: str = mode,
            _ws: str = ws,
            _admin: User = admin,
        ) -> TopupFailureEmailClaim | None:
            if workspace_id == _ws:
                injected_modes.append(_mode)
                if _mode == "removed":
                    self.remove_members(_ws, [_admin.id])
                elif _mode == "demoted":
                    self.members[(_ws, _admin.id)].role = "member"
                elif _mode == "disabled":
                    self.users[_admin.id].disabled = True
                elif _mode == "unverified":
                    self.users[_admin.id].email_verified = False
                elif _mode == "email_changed":
                    self.users[_admin.id].email = "rc-admin-new@example.com"
                elif _mode == "email_cleared":
                    self.users[_admin.id].email = None
                elif _mode == "deleted_ws":
                    self.workspaces[_ws].deleted = True
            return orig_claim(
                self,
                workspace_id,
                user_id,
                payment_intent_id,
                claim_now,
                expected_failure_event_id=expected_failure_event_id,
                expected_recipient_email=expected_recipient_email,
            )

        monkeypatch.setattr(InMemoryStore, "claim_topup_failure_email", _mutating_claim)
        topup_failure_notice.send_topup_failure_email(ws, pi_id, settings=settings)
        monkeypatch.setattr(InMemoryStore, "claim_topup_failure_email", orig_claim)
    assert injected_modes == list(modes)
    assert email_svc.messages == []

    # Changing failure_event_id between message build and claim refuses the stale send; retry sends updated message.
    ev_user = STORE.ensure_user("rc-ev@example.com", email_verified=True)
    ev_ws = STORE.list_workspaces_for_user(ev_user.id)[0].id
    ev_summary = live_credit_summary(ev_ws)
    assert ev_summary is not None
    STORE.record_topup_failure(
        ev_ws,
        payment_intent_id="pi_ev_swap",
        failure_event_created=t0,
        failure_event_id="evt_ev_1",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=ev_summary["total_credits"],
        reason="card_declined",
        initiating_user_id=ev_user.id,
    )
    swapped = [False]

    def _swap_event_claim(
        self: InMemoryStore,
        workspace_id: str,
        user_id: str,
        payment_intent_id: str,
        claim_now: dt.datetime,
        *,
        expected_failure_event_id: str | None,
        expected_recipient_email: str,
    ) -> TopupFailureEmailClaim | None:
        if workspace_id == ev_ws and not swapped[0]:
            swapped[0] = True
            self.record_topup_failure(
                ev_ws,
                payment_intent_id="pi_ev_swap",
                failure_event_created=t0 + 1,
                failure_event_id="evt_ev_2",
                credit_amount_microdollars=50_000_000,
                credits_at_failure_microdollars=ev_summary["total_credits"],
                reason="expired_card",
                initiating_user_id=ev_user.id,
            )
        return orig_claim(
            self,
            workspace_id,
            user_id,
            payment_intent_id,
            claim_now,
            expected_failure_event_id=expected_failure_event_id,
            expected_recipient_email=expected_recipient_email,
        )

    monkeypatch.setattr(InMemoryStore, "claim_topup_failure_email", _swap_event_claim)
    topup_failure_notice.send_topup_failure_email(ev_ws, "pi_ev_swap", settings=settings)
    monkeypatch.setattr(InMemoryStore, "claim_topup_failure_email", orig_claim)
    assert swapped == [True]
    assert email_svc.messages == []
    # Retry sees evt_ev_2 and sends the updated $50.00 expired_card message.
    topup_failure_notice.send_topup_failure_email(ev_ws, "pi_ev_swap", settings=settings)
    assert len(email_svc.messages) == 1
    assert "$50.00" in email_svc.messages[0].text_body
    assert "expired" in email_svc.messages[0].text_body

    # Credit committing inside Spanner's claim transaction (before _refill_balance_from) prevents claiming.
    sp_store, sp_db = make_fake_store()
    sp_u = sp_store.ensure_user("sp-race@example.com", email_verified=True, trial_credit_microdollars=0)
    sp_ws = sp_store.create_workspace(owner_user_id=sp_u.id, name="sp-race-ws", trial_credit_microdollars=0).id
    sp_store.record_topup_failure(
        sp_ws,
        payment_intent_id="pi_sp_race",
        failure_event_created=t0,
        failure_event_id="evt_sp_race",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=0,
        reason="card_declined",
        initiating_user_id=sp_u.id,
    )
    orig_refill = sp_store._refill_balance_from

    sp_bumped = [0]

    def _bump_then_read(reader: Any, workspace_id: str, account: CreditAccount) -> tuple[int, int, int]:
        if workspace_id == sp_ws:
            sp_bumped[0] += 1
            sp_db.typed["tr_credit_balance"][(sp_ws, 0)]["total_credits"] += 1_000_000
        return orig_refill(reader, workspace_id, account)

    sp_store._refill_balance_from = _bump_then_read
    assert sp_store.claim_topup_failure_email(
        sp_ws,
        sp_u.id,
        "pi_sp_race",
        now,
        expected_failure_event_id="evt_sp_race",
        expected_recipient_email="sp-race@example.com",
    ) is None
    assert sp_bumped == [1]

    # send() returning False with no prior last_sent_at followed by webhook replay sends one email.
    client = _stripe_client()
    r_user, r_ws = _sign_in_user(client, "replay-none@example.com")
    false_once_calls = [0]

    class _FalseThenTrue:
        def __init__(self) -> None:
            self.accepted: list[EmailMessage] = []

        def send(
            self,
            message: EmailMessage,
            *,
            before_dispatch: Callable[[], bool] | None = None,
        ) -> bool:
            if before_dispatch is not None and not before_dispatch():
                return False
            false_once_calls[0] += 1
            if false_once_calls[0] == 1:
                return False
            self.accepted.append(message)
            return True

    flaky_svc = _FalseThenTrue()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: flaky_svc)
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_failed_pi_event(
            event_id="evt_rep_1",
            pi_id="pi_rep_1",
            workspace_id=r_ws,
            initiating_user_id=r_user.id,
            created=t0,
        ),
    ).status_code == 200
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_rep_exp_1", pi_id="pi_rep_1", workspace_id=r_ws, created=t0 + 1),
    ).status_code == 200
    assert flaky_svc.accepted == []
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_rep_exp_2", pi_id="pi_rep_1", workspace_id=r_ws, created=t0 + 2),
    ).status_code == 200
    assert len(flaky_svc.accepted) == 1
    assert false_once_calls == [2]
    assert client.post(
        "/v1/internal/stripe/webhook",
        json=_expired_session_event(event_id="evt_rep_exp_3", pi_id="pi_rep_1", workspace_id=r_ws, created=t0 + 3),
    ).status_code == 200
    assert len(flaky_svc.accepted) == 1
    assert false_once_calls == [2]


def test_fee_principal_mismatch_and_absent_fee_omitted_everywhere(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    now = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)
    t0 = int(now.timestamp())
    client = _stripe_client()

    for idx, (principal, fee) in enumerate(
        (
            ("25000000", None),       # absent fee
            ("26590000", None),       # absent fee even when principal == amount
            ("20000000", "159"),      # mismatch (sum != amount)
            (None, "159"),            # absent principal
        ),
        start=1,
    ):
        user, ws = _sign_in_user(client, f"pair-omit-{idx}@example.com")
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=stripe_outcome_log.__name__):
            resp = client.post(
                "/v1/internal/stripe/webhook",
                json=_failed_pi_event(
                    event_id=f"evt_po_{idx}",
                    pi_id=f"pi_po_{idx}",
                    workspace_id=ws,
                    initiating_user_id=user.id,
                    amount=2659,
                    credit_amount_microdollars=principal,
                    processing_fee_cents=fee,
                    created=t0 + idx,
                ),
            )
        assert resp.status_code == 200
        recs = [r for r in caplog.records if r.message == "stripe.payment_failed"]
        assert len(recs) == 1
        assert not hasattr(recs[0], "credit_amount_microdollars"), (idx, recs[0].__dict__)
        assert not hasattr(recs[0], "processing_fee_cents"), (idx, recs[0].__dict__)
        notice = STORE.get_topup_failure_notice(ws)
        assert notice is not None and notice.credit_amount_microdollars is None
        page = client.get("/console/credits").text
        assert "Your recent top-up didn&#39;t go through" in page
        email_svc.messages.clear()
        assert client.post(
            "/v1/internal/stripe/webhook",
            json=_expired_session_event(event_id=f"evt_po_exp_{idx}", pi_id=f"pi_po_{idx}", workspace_id=ws),
        ).status_code == 200
        assert len(email_svc.messages) == 1
        assert "Your top-up for workspace “Personal Workspace” didn't go through" in email_svc.messages[0].text_body
        assert "$25.00" not in email_svc.messages[0].text_body
        assert "$20.00" not in email_svc.messages[0].text_body
        assert "$26.59" not in email_svc.messages[0].text_body

    fake_pis = [
        {"id": "pi_m1", "created": t0, "amount": 2659, "status": "succeeded", "metadata": {"credit_amount_microdollars": "25000000"}},
        {"id": "pi_m2", "created": t0, "amount": 2659, "status": "succeeded", "metadata": {"credit_amount_microdollars": "20000000", "processing_fee_cents": "159"}},
        {"id": "pi_m3", "created": t0, "amount": 2659, "status": "succeeded", "metadata": {"processing_fee_cents": "159"}},
    ]
    monkeypatch.setattr(stripe_billing.stripe.PaymentIntent, "search", lambda **_kw: SimpleNamespace(data=fake_pis))
    rows = stripe_billing.list_workspace_payments(
        workspace_id=_WS_1,
        settings=Settings(environment="test", stripe_secret_key="sk_test_pair"),  # noqa: S106
    )
    for row in rows:
        assert row["credit_amount_cents"] is None
        assert row["processing_fee_cents"] is None


def test_x402_refund_expanded_payment_intent_and_raising_loggers(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    nonreservation_stripe_payment: None,
) -> None:
    from starlette.requests import Request

    del nonreservation_stripe_payment

    client = _stripe_client()

    # Expanded PaymentIntent on charge.refunded logs only validated scalar ids, no nested object or PII.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=webhook_route.__name__):
        resp = client.post(
            "/v1/internal/stripe/webhook",
            json={
                "id": "evt_x402_ref_exp",
                "type": "charge.refunded",
                "data": {
                    "object": {
                        "id": "ch_x402_ref_exp",
                        "payment_intent": {
                            "id": "pi_x402_scalar",
                            "receipt_email": "leak@example.com",
                            "metadata": {"customer_name": "Alice"},
                        },
                        "metadata": {"payment_method": x402_billing.X402_PAYMENT_METHOD},
                    }
                },
            },
        )
    assert resp.status_code == 200
    assert resp.json()["data"]["refund_requires_manual_review"] is True
    recs = [r for r in caplog.records if r.message == "x402.refund_requires_manual_review"]
    assert len(recs) == 1
    assert recs[0].event_id == "evt_x402_ref_exp"  # type: ignore[attr-defined]
    assert recs[0].payment_intent_id == "pi_x402_scalar"  # type: ignore[attr-defined]
    assert isinstance(recs[0].payment_intent_id, str)  # type: ignore[attr-defined]
    dumped = json.dumps({k: str(v) for k, v in recs[0].__dict__.items()})
    assert "leak@example.com" not in dumped and "Alice" not in dumped

    # Invalid expanded/oversized PI ids and invalid event ids are omitted.
    assert stripe_outcome_log.valid_stripe_payment_intent_id(["pi_list"]) is None
    assert stripe_outcome_log.valid_stripe_payment_intent_id({"id": "pi_nested"}) is None
    for bad_pi in ({"id": "ch_not_pi"}, {"id": "pi_" + "a" * 300}, {"id": 123}, {"id": ""}, None, "bad-pi"):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=webhook_route.__name__):
            bad_resp = client.post(
                "/v1/internal/stripe/webhook",
                json={
                    "id": "bad-evt",
                    "type": "charge.refunded",
                    "data": {
                        "object": {
                            "id": "ch_x402_bad",
                            "payment_intent": bad_pi,
                            "metadata": {"payment_method": x402_billing.X402_PAYMENT_METHOD},
                        }
                    },
                },
            )
        assert bad_resp.status_code == 200
        bad_recs = [r for r in caplog.records if r.message == "x402.refund_requires_manual_review"]
        assert len(bad_recs) == 1
        assert not hasattr(bad_recs[0], "event_id")
        assert not hasattr(bad_recs[0], "payment_intent_id")

    # Raising loggers never escape x402 orphan, x402 refund fallback, checkout, or acquisition fallback paths.
    class _RaisingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise RuntimeError("logger boom")

    handler = _RaisingHandler(level=logging.NOTSET)
    targets = [
        logging.getLogger(webhook_route.__name__),
        logging.getLogger(acquisition.__name__),
        logging.getLogger(stripe_outcome_log.__name__),
    ]
    for target in targets:
        target.addHandler(handler)
    try:
        orphan_resp = client.post(
            "/v1/internal/stripe/webhook",
            json={
                "id": "evt_x402_orphan_boom",
                "type": "payment_intent.succeeded",
                "data": {
                    "object": {
                        "id": "pi_x402_orphan_boom",
                        "status": "succeeded",
                        "currency": "usd",
                        "amount": 1000,
                        "amount_received": 1000,
                        "metadata": {
                            "workspace_id": str(uuid.uuid4()),
                            "amount_microdollars": "10000000",
                            "payment_method": x402_billing.X402_PAYMENT_METHOD,
                        },
                    }
                },
            },
        )
        assert orphan_resp.status_code == 200
        assert orphan_resp.json() == {
            "data": {
                "event_id": "evt_x402_orphan_boom",
                "x402": True,
                "orphan": True,
                "credited": False,
            }
        }

        refund_resp = client.post(
            "/v1/internal/stripe/webhook",
            json={
                "id": "evt_x402_ref_boom",
                "type": "charge.refunded",
                "data": {
                    "object": {
                        "id": "ch_x402_ref_boom",
                        "payment_intent": "pi_x402_ref_boom",
                        "metadata": {"payment_method": x402_billing.X402_PAYMENT_METHOD},
                    }
                },
            },
        )
        assert refund_resp.status_code == 200
        assert refund_resp.json() == {
            "data": {
                "event_id": "evt_x402_ref_boom",
                "x402": True,
                "refund_requires_manual_review": True,
                "credited": False,
            }
        }

        # record_free_credit_exhausted_safely: store read error + raising fallback warning -> False.
        u_fc, ws_fc = _sign_in_user(client, "fc-boom@example.com")
        orig_get_acq = InMemoryStore.get_acquisition_attribution
        monkeypatch.setattr(
            InMemoryStore,
            "get_acquisition_attribution",
            lambda self, wid: (_ for _ in ()).throw(RuntimeError("store boom")) if wid == ws_fc else orig_get_acq(self, wid),
        )
        assert acquisition.record_free_credit_exhausted_safely(ws_fc) is False
        monkeypatch.setattr(InMemoryStore, "get_acquisition_attribution", orig_get_acq)

        # record_free_credit_exhausted_safely: eligible + raising info/warning logger -> True.
        STORE.create_acquisition_attribution(
            AcquisitionAttribution(
                workspace_id=ws_fc,
                anonymous_id="d" * 32,
                first_touch={"utm_source": "direct", "utm_medium": "none"},
                last_touch={"utm_source": "direct", "utm_medium": "none"},
                signup_provider="email",
                starter_credit_microdollars=100,
                signup_at="2026-12-15T00:00:00Z",
                milestones={},
            )
        )
        STORE.credit_money[ws_fc].total_usage_microdollars = 100  # type: ignore[attr-defined]
        assert acquisition.record_free_credit_exhausted_safely(ws_fc) is True

        # Checkout creation still returns normal dict when acquisition logger raises.
        monkeypatch.setattr(
            stripe_billing.stripe.checkout.Session,
            "create",
            lambda **_kw: {"id": "cs_acq_boom", "url": "https://checkout.stripe.test/cs_acq_boom"},
        )
        checkout = stripe_billing.create_checkout_session(
            body=CheckoutRequest(amount=25, payment_method="auto"),
            workspace_id=ws_fc,
            initiating_user_id=u_fc.id,
            customer_email=u_fc.email,
            customer_id=None,
            settings=Settings(environment="test", stripe_secret_key="sk_test_acq_boom"),  # noqa: S106
        )
        assert checkout["id"] == "cs_acq_boom"

        # Remaining acquisition fallback warnings: record_signup_attribution, record_successful_api_call_safely, track_console.
        settings_prod = Settings(environment="test").model_copy(
            update={"environment": "production"}
        )
        req = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/console/api-keys",
                "headers": [],
                "query_string": b"",
                "scheme": "https",
                "server": ("router.example.com", 443),
                "app": SimpleNamespace(state=SimpleNamespace(settings=settings_prod)),
            }
        )
        req.state.acquisition_attribution = acquisition.AttributionContext(
            anonymous_id="e" * 32,
            first_touch={"utm_source": "google", "utm_medium": "cpc"},
            last_touch={"utm_source": "google", "utm_medium": "cpc"},
            created_at="2026-12-15T00:00:00Z",
            google_click_id_kind="gclid",
            google_click_id="click-123",
        )
        monkeypatch.setattr(
            acquisition,
            "encrypt_google_ads_click_id",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("kms boom")),
        )
        monkeypatch.setattr(
            InMemoryStore,
            "create_acquisition_attribution",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("write boom")),
        )
        acquisition.record_signup_attribution(req, workspace_id=ws_fc, signup_provider="email")
        monkeypatch.setattr(
            acquisition,
            "record_successful_api_call",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("api boom")),
        )
        acquisition.record_successful_api_call_safely(ws_fc, model="m", provider="p")
        acquisition.track_console(req, settings_prod, u_fc.id, "console_api_keys_viewed")
    finally:
        for target in targets:
            target.removeHandler(handler)


def test_payment_history_wording_by_status(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = 1_779_582_083
    valid_meta = {
        "workspace_id": _WS_1,
        "credit_amount_microdollars": "25000000",
        "processing_fee_cents": "159",
        "payment_method": "card",
    }
    statuses: list[tuple[str, dict[str, Any] | None, Any, str, str, str, str]] = [
        ("succeeded", None, None, "paid", "Paid", "paid", "paid"),
        ("processing", None, None, "processing", "Processing", "pending", "plain"),
        ("requires_action", None, None, "requires_action", "Action required", "pending", "plain"),
        (
            "requires_action",
            {"code": "card_declined", "message": "secret"},
            None,
            "requires_action",
            "Action required",
            "pending",
            "plain",
        ),
        (
            "requires_confirmation",
            None,
            None,
            "requires_confirmation",
            "Awaiting confirmation",
            "pending",
            "plain",
        ),
        ("requires_capture", None, None, "authorised", "Authorised", "pending", "plain"),
        (
            "requires_payment_method",
            {"code": "card_declined", "message": "secret"},
            None,
            "failed",
            "Didn't go through",
            "other",
            "attempted",
        ),
        ("requires_payment_method", None, {"id": "ch_failed_hist", "status": "failed"}, "failed", "Didn't go through", "other", "attempted"),
        ("canceled", None, None, "canceled", "Canceled", "other", "plain"),
        ("canceled", {}, None, "canceled", "Canceled", "other", "plain"),
        ("canceled", None, "", "canceled", "Canceled", "other", "plain"),
        ("canceled", None, {}, "canceled", "Canceled", "other", "plain"),
        (
            "canceled",
            {"code": "card_declined", "message": "secret"},
            None,
            "failed",
            "Didn't go through",
            "other",
            "attempted",
        ),
        (
            "canceled",
            None,
            {"id": "ch_canceled_1"},
            "failed",
            "Didn't go through",
            "other",
            "attempted",
        ),
        (
            "canceled",
            None,
            "ch_canceled_unexpanded",
            "failed",
            "Didn't go through",
            "other",
            "attempted",
        ),
        (
            "canceled",
            {"code": "card_declined"},
            {"id": "ch_canceled_2"},
            "failed",
            "Didn't go through",
            "other",
            "attempted",
        ),
        ("failed", None, None, "failed", "Didn't go through", "other", "attempted"),
        ("requires_payment_method", None, None, "not_completed", "Not completed", "other", "plain"),
        ("requires_payment_method", {}, None, "not_completed", "Not completed", "other", "plain"),
    ]
    fake_pis: list[dict[str, Any]] = []
    for idx, (st, last_err, latest_charge, _, _, _, _) in enumerate(statuses):
        pi: dict[str, Any] = {
            "id": f"pi_st_{idx}_{st}",
            "created": t0 - idx,
            "amount": 2659,
            "currency": "usd",
            "status": st,
            "metadata": valid_meta,
        }
        if last_err is not None or idx == len(statuses) - 2:
            pi["last_payment_error"] = last_err
        if latest_charge is not None:
            pi["latest_charge"] = latest_charge
        fake_pis.append(pi)
    search_kwargs: list[dict[str, Any]] = []

    def _search(**kw: Any) -> Any:
        search_kwargs.append(kw)
        return SimpleNamespace(data=fake_pis)

    monkeypatch.setattr(stripe_billing.stripe.PaymentIntent, "search", _search)
    parsed = stripe_billing.list_workspace_payments(
        workspace_id=_WS_1,
        settings=Settings(environment="test", stripe_secret_key="sk_test_st"),  # noqa: S106
    )
    # Without the expansion Stripe returns only a charge id and a failed charge is invisible.
    assert len(search_kwargs) == 1
    assert "data.latest_charge" in search_kwargs[0]["expand"]
    for row, (raw_st, last_err, latest_charge, exp_pay_st, exp_label, exp_data_status, amount_mode) in zip(
        parsed, statuses, strict=True
    ):
        assert row["status"] == raw_st
        assert row["payment_status"] == exp_pay_st
        assert row["status_label"] == exp_label
        assert "last_payment_error" not in row
        assert "latest_charge" not in row
        rendered = render_template(
            "console/_credits_payment_history.html",
            payments=[row],
            payments_available=True,
            wallet_only_billing=False,
        )
        assert f'data-status="{exp_data_status}"' in rendered
        assert f">{exp_label}<" in rendered
        if amount_mode == "paid":
            assert "$25.00 credit" in rendered
            assert "$1.59 fee" in rendered
            assert "$26.59 charged" in rendered
        elif amount_mode == "attempted":
            assert "$26.59 attempted" in rendered
            assert "25.00 credit" not in rendered
            assert "charged" not in rendered.lower()
            assert raw_st not in rendered
        else:
            assert "$26.59<" in rendered
            assert "25.00 credit" not in rendered
            assert "charged" not in rendered.lower()
            assert "attempted" not in rendered
            if raw_st != "processing":
                assert raw_st not in rendered

        # Raw dict without payment_status/status_label also renders accurately.
        raw_entry: dict[str, Any] = {
            "created_at": t0,
            "amount_cents": 2659,
            "credit_amount_cents": 2500,
            "processing_fee_cents": 159,
            "status": raw_st,
        }
        if last_err is not None:
            raw_entry["last_payment_error"] = last_err
        if latest_charge is not None:
            raw_entry["latest_charge"] = latest_charge
        raw_rendered = render_template(
            "console/_credits_payment_history.html",
            payments=[raw_entry],
            payments_available=True,
            wallet_only_billing=False,
        )
        assert f">{exp_label}<" in raw_rendered
        if amount_mode == "attempted":
            assert "$26.59 attempted" in raw_rendered
        elif amount_mode == "plain":
            assert "$26.59<" in raw_rendered
            assert "attempted" not in raw_rendered
        if raw_st != "succeeded":
            assert "charged" not in raw_rendered.lower()

    # Status-less entries using payment_status alone distinguish canceled from failed.
    for pay_st, exp_label, expect_attempted in (
        ("canceled", "Canceled", False),
        ("failed", "Didn't go through", True),
    ):
        pay_only = render_template(
            "console/_credits_payment_history.html",
            payments=[{"created_at": t0, "amount_cents": 2659, "payment_status": pay_st}],
            payments_available=True,
            wallet_only_billing=False,
        )
        assert f">{exp_label}<" in pay_only
        assert ("$26.59 attempted" in pay_only) is expect_attempted
        if not expect_attempted:
            assert "$26.59<" in pay_only

    # Contradictory raw status + stale payment_status="paid" never renders as Paid or charged.
    for non_paid_status in ("processing", "requires_action", "requires_capture", "requires_payment_method", "canceled"):
        contradictory = render_template(
            "console/_credits_payment_history.html",
            payments=[
                {
                    "created_at": t0,
                    "amount_cents": 2659,
                    "credit_amount_cents": 2500,
                    "processing_fee_cents": 159,
                    "status": non_paid_status,
                    "payment_status": "paid",
                    "status_label": "Paid",
                }
            ],
            payments_available=True,
            wallet_only_billing=False,
        )
        assert ">Paid<" not in contradictory
        assert "charged" not in contradictory.lower()
        if non_paid_status == "canceled":
            assert ">Canceled<" in contradictory
            assert "$26.59<" in contradictory
            assert "attempted" not in contradictory


def _make_recording_pg_store() -> tuple[
    PostgresStore,
    dict[tuple[str, str], str],
    dict[str, int],
    list[tuple[str, tuple[str, str], str]],
]:
    pg = PostgresStore.__new__(PostgresStore)
    rows: dict[tuple[str, str], str] = {}
    balances: dict[str, int] = {}
    ops: list[tuple[str, tuple[str, str], str]] = []

    class _Conn:
        def execute(self, sql: str, params: tuple[Any, ...]) -> Any:
            if "FROM tr_credit_balance WHERE workspace_id = %s" in sql:
                ws_key = str(params[0])
                shard_count = int(params[1])
                assert " FOR " not in sql, sql  # never lock balances for an email
                ops.append(("select_balance", ("tr_credit_balance", ws_key), sql))
                total = balances.get(ws_key)
                res = [(0, total, 0, 0)] if (total is not None and shard_count == 1) else []
                return SimpleNamespace(fetchall=lambda: res)
            key = (str(params[0]), str(params[1]))
            if sql.startswith("SELECT body FROM tr_entities"):
                op = "select_for_update" if "FOR UPDATE" in sql else "select"
                ops.append((op, key, sql))
                raw = rows.get(key)
                return SimpleNamespace(fetchone=lambda: (raw,) if raw is not None else None)
            if sql.startswith("INSERT INTO tr_entities") and "DO NOTHING" in sql:
                ops.append(("insert_once", key, sql))
                if key in rows:
                    return SimpleNamespace(rowcount=0)
                rows[key] = str(params[2])
                return SimpleNamespace(rowcount=1)
            if sql.startswith("INSERT INTO tr_entities") and "DO UPDATE" in sql:
                ops.append(("upsert", key, sql))
                rows[key] = str(params[2])
                return SimpleNamespace(rowcount=1)
            raise AssertionError(f"Unexpected SQL: {sql}")

    conn = _Conn()
    pg._run_transaction = lambda fn: fn(conn)  # type: ignore[method-assign,assignment]
    return pg, rows, balances, ops


def _seed_claim_store(
    backend: str,
    *,
    ws_id: str,
    user_id: str,
    email: str | None,
    email_verified: bool = True,
    disabled: bool = False,
    deleted: bool = False,
    role: str = "owner",
    pi_id: str = "pi_bind_1",
    event_id: str = "evt_bind_1",
    t_fail: int,
) -> tuple[Any, list[str], dict[str, Any]]:
    writes: list[str] = []
    meta: dict[str, Any] = {}
    if backend == "memory":
        store = InMemoryStore()
        store.users[user_id] = User(
            id=user_id, email=email, email_verified=email_verified, disabled=disabled
        )
        ws = store.create_workspace(owner_user_id=user_id, name="bind-ws", trial_credit_microdollars=0)
        ws_real = ws.id
        store.workspaces[ws_real].deleted = deleted
        store.members[(ws_real, user_id)].role = role
        store.record_topup_failure(
            ws_real,
            payment_intent_id=pi_id,
            failure_event_created=t_fail,
            failure_event_id=event_id,
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=0,
            reason="card_declined",
            initiating_user_id=user_id,
        )
        meta["ws_id"] = ws_real
        return store, writes, meta
    if backend == "spanner":
        sp, fake_db = make_fake_store()
        sp._write_entity(
            "workspace",
            ws_id,
            Workspace(id=ws_id, name="bind-ws", owner_user_id=user_id, deleted=deleted),
        )
        sp._write_entity(
            "user",
            user_id,
            User(id=user_id, email=email, email_verified=email_verified, disabled=disabled),
        )
        sp._write_entity("member", f"{ws_id}#{user_id}", {"workspace_id": ws_id, "user_id": user_id, "role": role})
        sp._write_entity("credit", ws_id, CreditAccount(workspace_id=ws_id))
        fake_db.typed.setdefault("tr_credit_balance", {})[(ws_id, 0)] = {
            "workspace_id": ws_id,
            "shard": 0,
            "total_credits": 0,
            "total_usage": 0,
            "reserved": 0,
        }
        sp.record_topup_failure(
            ws_id,
            payment_intent_id=pi_id,
            failure_event_created=t_fail,
            failure_event_id=event_id,
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=0,
            reason="card_declined",
            initiating_user_id=user_id,
        )
        orig_write = sp._write_entity_tx

        def _track_write(tx: Any, kind: str, entity_id: str, value: Any) -> None:
            writes.append(f"{kind}:{entity_id}")
            orig_write(tx, kind, entity_id, value)

        sp._write_entity_tx = _track_write
        meta["ws_id"] = ws_id
        meta["fake_db"] = fake_db
        return sp, writes, meta
    pg, rows, balances, ops = _make_recording_pg_store()
    rows[("workspace", ws_id)] = json.dumps(
        {"id": ws_id, "name": "bind-ws", "owner_user_id": user_id, "deleted": deleted}
    )
    rows[("user", user_id)] = json.dumps(
        {"id": user_id, "email": email, "email_verified": email_verified, "disabled": disabled}
    )
    rows[("member", f"{ws_id}#{user_id}")] = json.dumps(
        {"workspace_id": ws_id, "user_id": user_id, "role": role}
    )
    rows[("credit", ws_id)] = json.dumps({"workspace_id": ws_id, "shard_count": 1})
    balances[ws_id] = 0
    pg.record_topup_failure(
        ws_id,
        payment_intent_id=pi_id,
        failure_event_created=t_fail,
        failure_event_id=event_id,
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=0,
        reason="card_declined",
        initiating_user_id=user_id,
    )
    ops.clear()
    meta["ws_id"] = ws_id
    meta["rows"] = rows
    meta["balances"] = balances
    meta["ops"] = ops
    return pg, writes, meta


@pytest.mark.parametrize("backend", ["memory", "spanner", "postgres"])
@pytest.mark.parametrize("credited", [False, True], ids=["no_credit", "credited_since"])
def test_claim_reads_ledger_increase_across_all_stores(backend: str, credited: bool) -> None:
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    user_id = str(uuid.uuid4())
    store, sp_writes, meta = _seed_claim_store(
        backend,
        ws_id=str(uuid.uuid4()),
        user_id=user_id,
        email="alice@example.com",
        email_verified=True,
        pi_id="pi_ledger",
        event_id="evt_ledger",
        t_fail=int(now.timestamp()) - 60,
    )
    ws_id = meta["ws_id"]
    if credited:
        if backend == "memory":
            assert store.credit_workspace_typed_direct(
                ws_id,
                25_000_000,
                "ledger_credit",
                provenance=CreditProvenance(source="grant", provider="system", external_ref=None, occurred_at=now),
            ) is True
        elif backend == "spanner":
            meta["fake_db"].typed["tr_credit_balance"][(ws_id, 0)]["total_credits"] += 25_000_000
        else:
            meta["balances"][ws_id] += 25_000_000
    claim = store.claim_topup_failure_email(
        ws_id,
        user_id,
        "pi_ledger",
        now,
        expected_failure_event_id="evt_ledger",
        expected_recipient_email="alice@example.com",
    )
    if not credited:
        assert isinstance(claim, TopupFailureEmailClaim)
        return
    assert claim is None
    notice = store.get_topup_failure_notice(ws_id)
    assert notice is not None and notice.emailed_payment_intent_ids == []


def test_spanner_claim_retries_when_a_credit_commits_after_its_balance_read() -> None:
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    user_id = str(uuid.uuid4())
    store, _writes, meta = _seed_claim_store(
        "spanner",
        ws_id=str(uuid.uuid4()),
        user_id=user_id,
        email="alice@example.com",
        email_verified=True,
        pi_id="pi_race",
        event_id="evt_race",
        t_fail=int(now.timestamp()) - 60,
    )
    ws_id, fake_db = meta["ws_id"], meta["fake_db"]
    balance_rows = fake_db.typed["tr_credit_balance"]
    original_read = store._refill_balance_from
    observed: list[int] = []

    def _read_then_credit(reader: Any, workspace_id: str, account: CreditAccount) -> tuple[int, int, int]:
        snapshot = original_read(reader, workspace_id, account)
        observed.append(snapshot[0])
        if len(observed) == 1:
            # A payment commits in its own transaction after the claim has read the balance.
            assert store.credit_workspace_typed_direct(
                workspace_id,
                25_000_000,
                "race_credit",
                provenance=CreditProvenance(
                    source="grant", provider="system", external_ref=None, occurred_at=now
                ),
            ) is True
        return snapshot

    store._refill_balance_from = _read_then_credit
    aborts_before = fake_db.aborts
    claim = store.claim_topup_failure_email(
        ws_id,
        user_id,
        "pi_race",
        now,
        expected_failure_event_id="evt_race",
        expected_recipient_email="alice@example.com",
    )
    assert claim is None
    assert observed == [0, 25_000_000]
    assert fake_db.aborts == aborts_before + 1
    assert balance_rows[(ws_id, 0)]["total_credits"] == 25_000_000
    notice = store.get_topup_failure_notice(ws_id)
    assert notice is not None and notice.emailed_payment_intent_ids == []


def test_spanner_claim_takes_no_read_locks() -> None:
    from google.cloud.spanner_v1 import TransactionOptions

    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    user_id = str(uuid.uuid4())
    store, _writes, meta = _seed_claim_store(
        "spanner",
        ws_id=str(uuid.uuid4()),
        user_id=user_id,
        email="alice@example.com",
        email_verified=True,
        pi_id="pi_mode",
        event_id="evt_mode",
        t_fail=int(now.timestamp()) - 60,
    )
    assert store.claim_topup_failure_email(
        meta["ws_id"],
        user_id,
        "pi_mode",
        now,
        expected_failure_event_id="evt_mode",
        expected_recipient_email="alice@example.com",
    ) is not None
    optimistic = TransactionOptions.ReadWrite.ReadLockMode.OPTIMISTIC
    assert meta["fake_db"].last_read_lock_mode == optimistic
    # Only the claim opts in; other transactions keep the default mode.
    store._run_in_transaction(lambda _transaction: None)
    assert meta["fake_db"].last_read_lock_mode is None


@pytest.mark.parametrize("backend", ["memory", "spanner", "postgres"])
def test_claim_binds_normalized_recipient_address_across_all_stores(backend: str) -> None:
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    t_fail = int(now.timestamp()) - 60

    # Mixed-case / padded stored email matches normalized recipient; wrong/blank/unverified reject with no writes.
    cases: list[tuple[str | None, bool, str, bool]] = [
        ("  Alice@Example.COM ", True, "alice@example.com", True),
        ("alice@example.com", True, "bob@example.com", False),
        ("alice+1@example.com", True, "alice@example.com", False),
        ("alice@example.com", False, "alice@example.com", False),
        (None, True, "alice@example.com", False),
        ("", True, "alice@example.com", False),
        ("alice@example.com", True, "", False),
        ("alice@example.com", True, "   ", False),
        ("alice@example.com", True, "not-an-email", False),
    ]
    for idx, (stored_email, verified, expected_email, should_succeed) in enumerate(cases):
        ws_id = str(uuid.uuid4())
        user_id = str(uuid.uuid4())
        pi_id = f"pi_b_{idx}"
        evt_id = f"evt_b_{idx}"
        store, sp_writes, meta = _seed_claim_store(
            backend,
            ws_id=ws_id,
            user_id=user_id,
            email=stored_email,
            email_verified=verified,
            pi_id=pi_id,
            event_id=evt_id,
            t_fail=t_fail,
        )
        real_ws = meta["ws_id"]
        claim = store.claim_topup_failure_email(
            real_ws,
            user_id,
            pi_id,
            now,
            expected_failure_event_id=evt_id,
            expected_recipient_email=expected_email,
        )
        if should_succeed:
            assert isinstance(claim, TopupFailureEmailClaim), (backend, idx)
        else:
            assert claim is None, (backend, idx)
            notice = store.get_topup_failure_notice(real_ws)
            assert notice is not None and notice.emailed_payment_intent_ids == []
            if backend == "memory":
                assert user_id not in store.topup_failure_email_users
            elif backend == "spanner":
                assert sp_writes == []
            else:
                pg_ops = meta["ops"]
                assert all(op not in {"insert_once", "upsert"} for op, _, _ in pg_ops)
                assert [
                    (op, key) for op, key, _ in pg_ops if key[0] in {"workspace", "member", "user"}
                ] == [
                    ("select", ("workspace", real_ws)),
                    ("select", ("user", user_id)),
                ]
                assert all(
                    " FOR " not in sql
                    for _, key, sql in pg_ops
                    if key[0] in {"workspace", "member", "user"}
                )
                # Stopped before credit/cooldown reads on recipient mismatch.
                assert all(key[0] != "credit" for _, key, _ in pg_ops)


@pytest.mark.parametrize("backend", ["memory", "spanner", "postgres"])
@pytest.mark.parametrize(
    ("role", "disabled", "deleted"),
    [("member", False, False), (None, False, False), ("owner", True, False), ("owner", False, True)],
    ids=["ordinary_member", "removed_member", "disabled_user", "deleted_workspace"],
)
def test_claim_rejects_unauthorized_recipient_across_all_stores(
    backend: str, role: str | None, disabled: bool, deleted: bool
) -> None:
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    ws_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    seed_disabled = disabled and backend != "memory"
    store, sp_writes, meta = _seed_claim_store(
        backend,
        ws_id=ws_id,
        user_id=user_id,
        email="alice@example.com",
        email_verified=True,
        pi_id="pi_auth",
        event_id="evt_auth",
        t_fail=int(now.timestamp()) - 60,
        disabled=seed_disabled,
        deleted=deleted,
        role=role or "admin",
    )
    if disabled and backend == "memory":
        store.users[user_id].disabled = True
    real_ws = meta["ws_id"]
    if role is None:
        # An admin removed after the recipient was resolved, before the claim.
        if backend == "memory":
            del store.members[(real_ws, user_id)]
        elif backend == "spanner":
            del meta["fake_db"].rows[("member", f"{real_ws}#{user_id}")]
        else:
            del meta["rows"][("member", f"{real_ws}#{user_id}")]
    claim = store.claim_topup_failure_email(
        real_ws,
        user_id,
        "pi_auth",
        now,
        expected_failure_event_id="evt_auth",
        expected_recipient_email="alice@example.com",
    )
    assert claim is None
    if backend == "memory":
        assert user_id not in store.topup_failure_email_users
        notice = store.get_topup_failure_notice(real_ws)
        assert notice is not None and notice.emailed_payment_intent_ids == []
    elif backend == "spanner":
        assert sp_writes == []
    else:
        assert all(op not in {"insert_once", "upsert"} for op, _, _ in meta["ops"])


@pytest.mark.parametrize("backend", ["memory", "spanner", "postgres"])
@pytest.mark.parametrize(
    ("missing", "notice_change"),
    [
        (None, {}),
        ("workspace", {}),
        ("user", {}),
        (None, {"initiating_user_invalid": True}),
        (None, {"initiating_user_id": "another-manager"}),
        (None, {"credits_at_failure_microdollars": None}),
    ],
    ids=["control", "no_workspace", "no_user", "invalid_initiator", "other_initiator", "no_recorded_credits"],
)
def test_claim_refuses_missing_rows_and_unattributable_notices(
    backend: str, missing: str | None, notice_change: dict[str, Any]
) -> None:
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    user_id = str(uuid.uuid4())
    store, writes, meta = _seed_claim_store(
        backend,
        ws_id=str(uuid.uuid4()),
        user_id=user_id,
        email="alice@example.com",
        pi_id="pi_missing",
        event_id="evt_missing",
        t_fail=int(now.timestamp()) - 60,
    )
    ws_id = meta["ws_id"]
    notice = dataclasses.replace(store.get_topup_failure_notice(ws_id), **notice_change)
    row = {"workspace": ("workspace", ws_id), "user": ("user", user_id)}.get(missing or "")
    if backend == "memory":
        store.topup_failure_notices[ws_id] = notice
        if row is not None:
            del {"workspace": store.workspaces, "user": store.users}[row[0]][row[1]]
    elif backend == "spanner":
        store._write_entity(TOPUP_FAILURE_NOTICE_KIND, ws_id, notice)
        if row is not None:
            del meta["fake_db"].rows[row]
    else:
        meta["rows"][(TOPUP_FAILURE_NOTICE_KIND, ws_id)] = json.dumps(dataclasses.asdict(notice))
        if row is not None:
            del meta["rows"][row]
    writes.clear()
    claim = store.claim_topup_failure_email(
        ws_id,
        user_id,
        "pi_missing",
        now,
        expected_failure_event_id="evt_missing",
        expected_recipient_email="alice@example.com",
    )
    if missing is None and not notice_change:
        assert claim is not None
        return
    assert claim is None
    assert store.get_topup_failure_notice(ws_id) == notice
    if backend == "memory":
        assert user_id not in store.topup_failure_email_users
    elif backend == "spanner":
        assert writes == []
    else:
        assert all(op not in {"insert_once", "upsert"} for op, _, _ in meta["ops"])


def _ses_settings(**overrides: Any) -> Settings:
    """Settings with SES enabled; boto3.client must be faked by the caller."""
    values: dict[str, Any] = {
        "environment": "test",
        "trusted_domain": "router.example.com",
        "aws_access_key_id": "AKIATESTTESTTEST",
        "aws_secret_access_key": "test-secret",
        "ses_from_email": "billing@router.example.com",
    }
    values.update(overrides)
    return Settings(**values)


def _install_fake_boto3(
    monkeypatch: pytest.MonkeyPatch, client_factory: Callable[[Any], Any]
) -> list[Any]:
    """Replace boto3.client; returns the list of Config objects in creation order."""
    import boto3

    configs: list[Any] = []

    def _client(service_name: str, **kwargs: Any) -> Any:
        assert service_name == "ses"
        configs.append(kwargs.get("config"))
        return client_factory(kwargs.get("config"))

    monkeypatch.setattr(boto3, "client", _client)
    return configs


def test_real_email_service_rechecks_authorization_after_suppression_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Membership revoked during EmailService's own suppression lookup: SES is not called."""
    from trusted_router.services import email as email_module

    class _FakeSes:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def send_email(self, **kwargs: Any) -> dict[str, str]:
            self.calls.append(kwargs)
            return {"MessageId": "m-1"}

    fake_ses = _FakeSes()
    _install_fake_boto3(monkeypatch, lambda _cfg: fake_ses)
    service = email_module.EmailService(_ses_settings())
    monkeypatch.setattr(
        email_module, "_sender_for_message", lambda _s, _m: ("TR", "billing@router.example.com", None)
    )
    lookups: list[str] = []
    authorized = [True]

    def _blocked(address: str) -> bool:
        lookups.append(address)
        authorized[0] = False  # the admin is removed while the lookup runs
        return False

    monkeypatch.setitem(email_module.STORE.__dict__, "is_email_blocked", _blocked)
    message = email_module.EmailMessage(
        to="alice@example.com", subject="s", text_body="b", mail_class="transactional"
    )
    assert service.send(message, before_dispatch=lambda: authorized[0]) is False
    assert lookups == ["alice@example.com"]
    assert fake_ses.calls == []

    # A raising hook also cancels dispatch.
    def _boom() -> bool:
        raise RuntimeError("store down")

    authorized[0] = True
    monkeypatch.setitem(email_module.STORE.__dict__, "is_email_blocked", lambda _a: False)
    assert service.send(message, before_dispatch=_boom) is False
    assert fake_ses.calls == []
    assert service.send(message, before_dispatch=lambda: True) is True
    assert len(fake_ses.calls) == 1


def _make_real_email_service_with_fake_ses(
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: Settings | None = None,
    with_client: bool = True,
    with_sender: bool = True,
) -> tuple[EmailService, list[dict[str, Any]], Settings]:
    from trusted_router.services import email as email_module

    calls: list[dict[str, Any]] = []

    class _FakeSes:
        def send_email(self, **kwargs: Any) -> dict[str, str]:
            calls.append(kwargs)
            return {"MessageId": f"m-{len(calls)}"}

    if with_client:
        resolved_settings = settings or _ses_settings()
        assert resolved_settings.ses_enabled
        _install_fake_boto3(monkeypatch, lambda _cfg: _FakeSes())
    else:
        # No SES credentials: the service has no client at all.
        resolved_settings = Settings(environment="test", trusted_domain="router.example.com")
    service = email_module.EmailService(resolved_settings)
    sender = ("TR", "billing@router.example.com", None) if with_sender else None
    monkeypatch.setattr(email_module, "_sender_for_message", lambda _s, _m, _res=sender: _res)
    return service, calls, resolved_settings


def _setup_sendable_failure(
    monkeypatch: pytest.MonkeyPatch, *, pi_id: str
) -> tuple[str, str, Settings]:
    now = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)
    owner_email = f"supp-owner-{pi_id}@example.com"
    owner = STORE.ensure_user(owner_email, email_verified=True)
    ws = STORE.list_workspaces_for_user(owner.id)[0].id
    summary = live_credit_summary(ws)
    assert summary is not None
    STORE.record_topup_failure(
        ws,
        payment_intent_id=pi_id,
        failure_event_created=int(now.timestamp()) - 30,
        failure_event_id=f"evt_{pi_id}",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=summary["total_credits"],
        reason="card_declined",
        initiating_user_id=owner.id,
    )
    return ws, owner.id, _ses_settings()


def test_suppression_lookup_failure_in_email_service_leaves_no_claim_and_retry_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raising suppression lookup inside real EmailService.send consumes no claim; retry sends once."""
    ws_id, owner_id, settings = _setup_sendable_failure(monkeypatch, pi_id="pi_supp")
    service, ses_calls, settings = _make_real_email_service_with_fake_ses(
        monkeypatch, settings=settings
    )
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: service)

    lookup_calls = [0]
    orig_blocked = STORE.is_email_blocked

    def _flaky_blocked(address: str) -> bool:
        lookup_calls[0] += 1
        if lookup_calls[0] == 1:
            raise RuntimeError("db timeout")
        return orig_blocked(address)

    claimed: list[str] = []
    released: list[str] = []
    orig_claim = STORE.claim_topup_failure_email
    orig_release = STORE.release_topup_failure_email_claim

    def _spy_claim(*args: Any, **kwargs: Any) -> Any:
        claimed.append(args[2])
        return orig_claim(*args, **kwargs)

    def _spy_release(*args: Any, **kwargs: Any) -> Any:
        released.append(args[2])
        return orig_release(*args, **kwargs)

    monkeypatch.setitem(STORE.__dict__, "is_email_blocked", _flaky_blocked)
    monkeypatch.setitem(STORE.__dict__, "claim_topup_failure_email", _spy_claim)
    monkeypatch.setitem(STORE.__dict__, "release_topup_failure_email_claim", _spy_release)

    topup_failure_notice.send_topup_failure_email(ws_id, "pi_supp", settings=settings)
    assert lookup_calls == [1]
    assert claimed == []
    assert released == []
    assert ses_calls == []
    notice_after_fail = STORE.get_topup_failure_notice(ws_id)
    assert notice_after_fail is not None and notice_after_fail.emailed_payment_intent_ids == []
    assert owner_id not in _mem_store().topup_failure_email_users

    topup_failure_notice.send_topup_failure_email(ws_id, "pi_supp", settings=settings)
    assert lookup_calls == [2]
    assert claimed == ["pi_supp"]
    assert released == []
    assert len(ses_calls) == 1
    assert ses_calls[0]["Destination"] == {"ToAddresses": ["supp-owner-pi_supp@example.com"]}
    notice_after_ok = STORE.get_topup_failure_notice(ws_id)
    assert notice_after_ok is not None and notice_after_ok.emailed_payment_intent_ids == ["pi_supp"]

    topup_failure_notice.send_topup_failure_email(ws_id, "pi_supp", settings=settings)
    assert len(ses_calls) == 1


def test_send_task_passes_normalized_recipient_and_rejects_mid_claim_email_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)
    settings = Settings(environment="test")

    user = STORE.ensure_user("old-addr@example.com", email_verified=True)
    # Give stored email mixed case to verify claim receives the normalized address.
    STORE.users[user.id].email = "Old-Addr@Example.COM"  # type: ignore[attr-defined]
    ws = STORE.list_workspaces_for_user(user.id)[0].id
    summary = live_credit_summary(ws)
    assert summary is not None
    STORE.record_topup_failure(
        ws,
        payment_intent_id="pi_addr_swap",
        failure_event_created=int(now.timestamp()) - 30,
        failure_event_id="evt_addr_swap",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=summary["total_credits"],
        reason="card_declined",
        initiating_user_id=user.id,
    )

    seen_expected: list[str] = []
    injected = [0]
    orig_claim = InMemoryStore.claim_topup_failure_email

    def _swap_email_on_claim(
        self: InMemoryStore,
        workspace_id: str,
        user_id: str,
        payment_intent_id: str,
        claim_now: dt.datetime,
        *,
        expected_failure_event_id: str | None,
        expected_recipient_email: str,
    ) -> TopupFailureEmailClaim | None:
        if workspace_id == ws:
            seen_expected.append(expected_recipient_email)
            if injected[0] == 0:
                injected[0] += 1
                self.users[user_id].email = "new-addr@example.com"
        return orig_claim(
            self,
            workspace_id,
            user_id,
            payment_intent_id,
            claim_now,
            expected_failure_event_id=expected_failure_event_id,
            expected_recipient_email=expected_recipient_email,
        )

    monkeypatch.setattr(InMemoryStore, "claim_topup_failure_email", _swap_email_on_claim)
    topup_failure_notice.send_topup_failure_email(ws, "pi_addr_swap", settings=settings)
    assert injected == [1]
    assert seen_expected == ["old-addr@example.com"]
    assert email_svc.messages == []
    notice = STORE.get_topup_failure_notice(ws)
    assert notice is not None and notice.emailed_payment_intent_ids == []

    # Subsequent retry builds and sends to the new verified address.
    topup_failure_notice.send_topup_failure_email(ws, "pi_addr_swap", settings=settings)
    assert seen_expected == ["old-addr@example.com", "new-addr@example.com"]
    assert [m.to for m in email_svc.messages] == ["new-addr@example.com"]


def test_dispatch_time_claim_checks_authorization_without_consuming_claim(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert not hasattr(topup_failure_notice, "_is_recipient_still_authorized")
    service, ses_calls, settings = _make_real_email_service_with_fake_ses(monkeypatch)
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: service)
    base_time = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    clock = [base_time]
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: clock[0])

    orig_blocked = STORE.is_email_blocked
    orig_claim = STORE.claim_topup_failure_email
    orig_release = STORE.release_topup_failure_email_claim
    orig_get_ws = STORE.get_workspace
    orig_get_user = STORE.get_user
    orig_can_manage = STORE.user_can_manage

    modes = (
        "deleted_ws",
        "missing_ws",
        "disabled",
        "unverified",
        "email_changed",
        "email_cleared",
        "removed",
        "demoted",
        "claim_raises",
    )
    injected_modes: list[str] = []
    for mode in modes:
        clock[0] = base_time
        owner = STORE.ensure_user(f"pre-owner-{mode}@example.com", email_verified=True)
        ws = STORE.list_workspaces_for_user(owner.id)[0].id
        admin_email = f"pre-admin-{mode}@example.com"
        admin = STORE.ensure_user(admin_email, email_verified=True)
        STORE.add_members(ws, [admin_email], role="admin")
        summary = live_credit_summary(ws)
        assert summary is not None

        # Seed a prior sent claim >6h earlier so its timestamp and token must stay untouched.
        STORE.record_topup_failure(
            ws,
            payment_intent_id=f"pi_pre_prev_{mode}",
            failure_event_created=int(clock[0].timestamp()) - 10,
            failure_event_id=f"evt_pre_prev_{mode}",
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=summary["total_credits"],
            reason="card_declined",
            initiating_user_id=admin.id,
        )
        prev_claim = STORE.claim_topup_failure_email(
            ws,
            admin.id,
            f"pi_pre_prev_{mode}",
            clock[0],
            expected_failure_event_id=f"evt_pre_prev_{mode}",
            expected_recipient_email=admin_email,
        )
        assert prev_claim is not None

        clock[0] = base_time + dt.timedelta(hours=7)
        pi_id = f"pi_pre_{mode}"
        STORE.record_topup_failure(
            ws,
            payment_intent_id=pi_id,
            failure_event_created=int(clock[0].timestamp()),
            failure_event_id=f"evt_pre_{mode}",
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=summary["total_credits"],
            reason="card_declined",
            initiating_user_id=admin.id,
        )

        release_calls: list[tuple[str, str | None]] = []
        claim_calls = [0]
        raise_armed = [False]
        raise_fired = [0]

        def _mutate_before_dispatch(
            address: str,
            _mode: str = mode,
            _ws: str = ws,
            _admin_id: str = admin.id,
            _armed: list[bool] = raise_armed,
        ) -> bool:
            target = _mem_store()
            injected_modes.append(_mode)
            if _mode == "deleted_ws":
                target.workspaces[_ws].deleted = True
            elif _mode == "missing_ws":
                del target.workspaces[_ws]
            elif _mode == "disabled":
                target.users[_admin_id].disabled = True
            elif _mode == "unverified":
                target.users[_admin_id].email_verified = False
            elif _mode == "email_changed":
                target.users[_admin_id].email = f"changed-{_mode}@example.com"
            elif _mode == "email_cleared":
                target.users[_admin_id].email = None
            elif _mode == "removed":
                target.remove_members(_ws, [_admin_id])
            elif _mode == "demoted":
                target.members[(_ws, _admin_id)].role = "member"
            elif _mode == "claim_raises":
                _armed[0] = True
            return orig_blocked(address)

        def _maybe_raise_claim(
            workspace_id: str,
            *args: Any,
            _ws: str = ws,
            _count: list[int] = claim_calls,
            _armed: list[bool] = raise_armed,
            _fired: list[int] = raise_fired,
            **kwargs: Any,
        ) -> TopupFailureEmailClaim | None:
            if workspace_id == _ws:
                _count[0] += 1
                if _armed[0]:
                    _armed[0] = False
                    _fired[0] += 1
                    raise RuntimeError("transient store error on claim")
            return orig_claim(workspace_id, *args, **kwargs)

        def _spy_release(
            workspace_id: str,
            user_id: str,
            payment_intent_id: str,
            *,
            claim_token: str,
            previous_last_sent_at: str | None,
            _ws: str = ws,
            _calls: list[tuple[str, str | None]] = release_calls,
        ) -> None:
            if workspace_id == _ws:
                _calls.append((claim_token, previous_last_sent_at))
            orig_release(
                workspace_id,
                user_id,
                payment_intent_id,
                claim_token=claim_token,
                previous_last_sent_at=previous_last_sent_at,
            )

        caplog.clear()
        with monkeypatch.context() as mp:
            mp.setitem(STORE.__dict__, "is_email_blocked", _mutate_before_dispatch)
            mp.setitem(STORE.__dict__, "claim_topup_failure_email", _maybe_raise_claim)
            mp.setitem(STORE.__dict__, "release_topup_failure_email_claim", _spy_release)
            with caplog.at_level(logging.WARNING, logger=topup_failure_notice.__name__):
                topup_failure_notice.send_topup_failure_email(ws, pi_id, settings=settings)

        assert claim_calls == [1], mode
        assert release_calls == [], mode
        assert ses_calls == [], mode
        if mode == "claim_raises":
            assert raise_fired == [1]
            assert any(r.message == "topup_failed_email.claim_failed" for r in caplog.records)
            assert all(
                admin_email not in json.dumps({k: str(v) for k, v in r.__dict__.items()})
                for r in caplog.records
            )
        notice = STORE.get_topup_failure_notice(ws)
        assert notice is not None and notice.emailed_payment_intent_ids == [f"pi_pre_prev_{mode}"], mode
        assert pi_id not in notice.emailed_payment_intent_tokens, mode
        user_state: TopupFailureEmailUser | None = _mem_store().topup_failure_email_users.get(admin.id)
        assert user_state is not None, mode
        assert user_state.last_sent_at == prev_claim.claimed_at, mode
        assert user_state.last_claim_token == prev_claim.token, mode

        if mode == "claim_raises":
            # Once the transient claim error clears, a retry sends once.
            topup_failure_notice.send_topup_failure_email(ws, pi_id, settings=settings)
            assert len(ses_calls) == 1
            ses_calls.clear()

    assert injected_modes == list(modes)
    assert ses_calls == []

    # Happy path with real EmailService: single suppression lookup before claim, and zero store reads
    # between the claim transaction returning and SES send_email.
    ok_user = STORE.ensure_user("pre-order-ok@example.com", email_verified=True)
    ok_ws = STORE.list_workspaces_for_user(ok_user.id)[0].id
    ok_summary = live_credit_summary(ok_ws)
    assert ok_summary is not None
    STORE.record_topup_failure(
        ok_ws,
        payment_intent_id="pi_pre_order",
        failure_event_created=int(clock[0].timestamp()),
        failure_event_id="evt_pre_order",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=ok_summary["total_credits"],
        reason="card_declined",
        initiating_user_id=ok_user.id,
    )
    trace: list[str] = []

    def _traced_blocked(address: str) -> bool:
        trace.append("is_email_blocked")
        return orig_blocked(address)

    def _traced_claim(workspace_id: str, *args: Any, **kwargs: Any) -> TopupFailureEmailClaim | None:
        if workspace_id == ok_ws:
            trace.append("claim_enter")
        result = orig_claim(workspace_id, *args, **kwargs)
        if workspace_id == ok_ws:
            trace.append("claim_returned")
        return result

    def _traced_ws(workspace_id: str) -> Workspace | None:
        if workspace_id == ok_ws:
            trace.append("get_workspace")
        return orig_get_ws(workspace_id)

    def _traced_user(user_id: str) -> User | None:
        if user_id == ok_user.id:
            trace.append("get_user")
        return orig_get_user(user_id)

    def _traced_manage(user_id: str, workspace_id: str) -> bool:
        if workspace_id == ok_ws:
            trace.append("user_can_manage")
        return orig_can_manage(user_id, workspace_id)

    class _TracingSes:
        def send_email(self, **kwargs: Any) -> dict[str, str]:
            trace.append("send_email")
            ses_calls.append(kwargs)
            return {"MessageId": "m-trace"}

    service._client = _TracingSes()
    service._single_attempt_client = _TracingSes()
    with monkeypatch.context() as mp:
        mp.setitem(STORE.__dict__, "is_email_blocked", _traced_blocked)
        mp.setitem(STORE.__dict__, "claim_topup_failure_email", _traced_claim)
        mp.setitem(STORE.__dict__, "get_workspace", _traced_ws)
        mp.setitem(STORE.__dict__, "get_user", _traced_user)
        mp.setitem(STORE.__dict__, "user_can_manage", _traced_manage)
        topup_failure_notice.send_topup_failure_email(ok_ws, "pi_pre_order", settings=settings)
    assert trace.count("is_email_blocked") == 1
    assert trace.index("is_email_blocked") < trace.index("claim_enter")
    assert trace.index("send_email") == trace.index("claim_returned") + 1
    assert len(ses_calls) == 1

    # Suppressed address, disabled SES client, and unconfigured sender never claim or release.
    for case, with_client, with_sender, block_addr in (
        ("suppressed", True, True, True),
        ("no_client", False, True, False),
        ("no_sender", True, False, False),
    ):
        case_email = f"skip-{case}@example.com"
        case_user = STORE.ensure_user(case_email, email_verified=True)
        case_ws = STORE.list_workspaces_for_user(case_user.id)[0].id
        case_summary = live_credit_summary(case_ws)
        assert case_summary is not None
        if block_addr:
            STORE.block_email_sending(email=case_email, reason="bounce")
        STORE.record_topup_failure(
            case_ws,
            payment_intent_id=f"pi_skip_{case}",
            failure_event_created=int(clock[0].timestamp()),
            failure_event_id=f"evt_skip_{case}",
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=case_summary["total_credits"],
            reason="card_declined",
            initiating_user_id=case_user.id,
        )
        skip_claims: list[str] = []
        skip_releases: list[str] = []
        def _spy_skip_claim(*a: Any, _claims: list[str] = skip_claims, **kw: Any) -> Any:
            _claims.append(a[2])
            return orig_claim(*a, **kw)

        def _spy_skip_release(*a: Any, _releases: list[str] = skip_releases, **kw: Any) -> Any:
            _releases.append(a[2])
            return orig_release(*a, **kw)

        with monkeypatch.context() as mp:
            case_svc, case_ses, case_settings = _make_real_email_service_with_fake_ses(
                mp, settings=settings, with_client=with_client, with_sender=with_sender
            )
            mp.setattr(topup_failure_notice, "get_email_service", lambda _s, _svc=case_svc: _svc)
            mp.setitem(STORE.__dict__, "claim_topup_failure_email", _spy_skip_claim)
            mp.setitem(STORE.__dict__, "release_topup_failure_email_claim", _spy_skip_release)
            topup_failure_notice.send_topup_failure_email(case_ws, f"pi_skip_{case}", settings=case_settings)
        assert skip_claims == [], case
        assert skip_releases == [], case
        assert case_ses == [], case
        case_notice = STORE.get_topup_failure_notice(case_ws)
        assert case_notice is not None and case_notice.emailed_payment_intent_ids == [], case
        assert case_user.id not in _mem_store().topup_failure_email_users, case


def test_claimed_sends_use_single_attempt_ses_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.services import email as email_module

    class _Fake:
        def __init__(self, config: Any) -> None:
            self.config = config
            self.calls = 0

        def send_email(self, **_kwargs: Any) -> dict[str, str]:
            self.calls += 1
            return {"MessageId": "m"}

    clients: list[_Fake] = []

    def _factory(config: Any) -> _Fake:
        clients.append(_Fake(config))
        return clients[-1]

    configs = _install_fake_boto3(monkeypatch, _factory)
    monkeypatch.setattr(
        email_module,
        "_sender_for_message",
        lambda _s, _m: ("TR", "billing@router.example.com", None),
    )
    monkeypatch.setitem(email_module.STORE.__dict__, "is_email_blocked", lambda _a: False)
    service = email_module.EmailService(_ses_settings())
    message = EmailMessage(to="a@example.com", subject="s", text_body="b", mail_class="transactional")
    assert service.send(message) is True
    assert [c.calls for c in clients] == [1]
    assert service.send(message, before_dispatch=lambda: True) is True
    assert [c.retries["total_max_attempts"] for c in configs] == [2, 1]
    assert [c.calls for c in clients] == [1, 1]

    # If the single-attempt client cannot be built, nothing is claimed or sent.
    claims: list[str] = []

    def _claim() -> bool:
        claims.append("claimed")
        return True

    broken = email_module.EmailService(_ses_settings())

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boto3 init failed")

    import boto3

    monkeypatch.setattr(boto3, "client", _boom)
    assert broken.send(message, before_dispatch=_claim) is False
    assert claims == []
    assert clients[2].calls == 0  # the normal client was built but never used


def test_topup_failure_replay_after_pre_dispatch_failure_both_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, ses_calls, settings = _make_real_email_service_with_fake_ses(monkeypatch)
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: service)
    base_time = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: base_time)
    t0 = int(base_time.timestamp())
    orig_blocked = STORE.is_email_blocked
    orig_summary = topup_failure_notice.live_credit_summary

    def _run_tasks(bg: BackgroundTasks) -> None:
        for task in bg.tasks:
            task.func(*task.args, **task.kwargs)

    # 1. Expiry-first: first failure triggers a send that fails before dispatch; exact duplicate replay
    # re-enqueues without rewriting the stored notice or its credit snapshot, and succeeds once.
    u_ef = STORE.ensure_user("rep-ef@example.com", email_verified=True)
    ws_ef = STORE.list_workspaces_for_user(u_ef.id)[0].id
    assert STORE.credit_workspace_typed_direct(
        ws_ef,
        5_000_000,
        "rep_ef_seed",
        provenance=CreditProvenance(source="grant", provider="system", external_ref=None, occurred_at=base_time),
    ) is True
    ef_summary = live_credit_summary(ws_ef)
    assert ef_summary is not None
    ef_snapshot = ef_summary["total_credits"]

    exp_ef = _expired_session_event(event_id="evt_rep_ef_exp", pi_id="pi_rep_ef", workspace_id=ws_ef, created=t0)
    fail_ef = _failed_pi_event(
        event_id="evt_rep_ef_fail",
        pi_id="pi_rep_ef",
        workspace_id=ws_ef,
        initiating_user_id=u_ef.id,
        created=t0 - 5,
    )
    bg0 = BackgroundTasks()
    webhook_route._handle_stripe_event(exp_ef, settings, bg0)
    assert bg0.tasks == []

    fail_first_lookup = [True]

    def _flaky_blocked(address: str) -> bool:
        if fail_first_lookup[0]:
            fail_first_lookup[0] = False
            raise RuntimeError("transient suppression lookup failure")
        return orig_blocked(address)

    with monkeypatch.context() as mp:
        mp.setitem(STORE.__dict__, "is_email_blocked", _flaky_blocked)
        bg1 = BackgroundTasks()
        webhook_route._handle_stripe_event(fail_ef, settings, bg1)
        assert len(bg1.tasks) == 1
        _run_tasks(bg1)
    assert fail_first_lookup == [False]
    assert ses_calls == []
    stored_ef_before = _mem_store().topup_failure_notices[ws_ef]
    assert stored_ef_before.credits_at_failure_microdollars == ef_snapshot
    assert stored_ef_before.emailed_payment_intent_ids == []

    # Stale timestamp, mismatched failure_event_id, or missing event_id do not re-enqueue.
    for bad_event in (
        _failed_pi_event(
            event_id="evt_rep_ef_fail",
            pi_id="pi_rep_ef",
            workspace_id=ws_ef,
            initiating_user_id=u_ef.id,
            created=t0 - 6,
        ),
        _failed_pi_event(
            event_id="evt_rep_ef_other",
            pi_id="pi_rep_ef",
            workspace_id=ws_ef,
            initiating_user_id=u_ef.id,
            created=t0 - 6,
        ),
        # Same timestamp and PaymentIntent, different (lexicographically earlier)
        # event id: loses the tie and must not re-enqueue.
        _failed_pi_event(
            event_id="evt_rep_ea_fail",
            pi_id="pi_rep_ef",
            workspace_id=ws_ef,
            initiating_user_id=u_ef.id,
            created=t0 - 5,
        ),
        _failed_pi_event(
            event_id="not_a_stripe_event_id",
            pi_id="pi_rep_ef",
            workspace_id=ws_ef,
            initiating_user_id=u_ef.id,
            created=t0 - 6,
        ),
    ):
        bg_bad = BackgroundTasks()
        webhook_route._handle_stripe_event(bad_event, settings, bg_bad)
        assert bg_bad.tasks == []
    assert _mem_store().topup_failure_notices[ws_ef] is stored_ef_before

    # Even if live_credit_summary reports a lower total on replay (e.g. refund), the stored notice
    # and its credit snapshot are not rewritten, and the duplicate re-enqueues and sends once.
    with monkeypatch.context() as mp:
        mp.setattr(
            topup_failure_notice,
            "live_credit_summary",
            lambda ws_id, **kw: (
                {**(orig_summary(ws_id, **kw) or {}), "total_credits": ef_snapshot - 1_000_000}
                if ws_id == ws_ef
                else orig_summary(ws_id, **kw)
            ),
        )
        bg2 = BackgroundTasks()
        webhook_route._handle_stripe_event(fail_ef, settings, bg2)
    assert _mem_store().topup_failure_notices[ws_ef] is stored_ef_before
    assert stored_ef_before.credits_at_failure_microdollars == ef_snapshot
    assert len(bg2.tasks) == 1
    _run_tasks(bg2)
    assert len(ses_calls) == 1
    assert ses_calls[0]["Destination"] == {"ToAddresses": ["rep-ef@example.com"]}

    # After email is sent, exact duplicate replay does not re-enqueue.
    bg3 = BackgroundTasks()
    webhook_route._handle_stripe_event(fail_ef, settings, bg3)
    assert bg3.tasks == []
    assert len(ses_calls) == 1

    # 1b. Expiry-first after a credit commits: duplicate replay neither rewrites snapshot nor enqueues.
    u_paid = STORE.ensure_user("rep-ef-paid@example.com", email_verified=True)
    ws_paid = STORE.list_workspaces_for_user(u_paid.id)[0].id
    paid_summary = live_credit_summary(ws_paid)
    assert paid_summary is not None
    paid_snapshot = paid_summary["total_credits"]
    fail_paid = _failed_pi_event(
        event_id="evt_rep_paid_fail",
        pi_id="pi_rep_paid",
        workspace_id=ws_paid,
        initiating_user_id=u_paid.id,
        created=t0 - 5,
    )
    webhook_route._handle_stripe_event(
        _expired_session_event(event_id="evt_rep_paid_exp", pi_id="pi_rep_paid", workspace_id=ws_paid, created=t0),
        settings,
        BackgroundTasks(),
    )
    fail_first_lookup[0] = True
    with monkeypatch.context() as mp:
        mp.setitem(STORE.__dict__, "is_email_blocked", _flaky_blocked)
        bg_p1 = BackgroundTasks()
        webhook_route._handle_stripe_event(fail_paid, settings, bg_p1)
        assert len(bg_p1.tasks) == 1
        _run_tasks(bg_p1)
    stored_paid_before = _mem_store().topup_failure_notices[ws_paid]
    assert STORE.credit_workspace_typed_direct(
        ws_paid,
        10_000_000,
        "rep_ef_paid_credit",
        provenance=CreditProvenance(source="grant", provider="system", external_ref=None, occurred_at=base_time),
    ) is True
    bg_p2 = BackgroundTasks()
    webhook_route._handle_stripe_event(fail_paid, settings, bg_p2)
    assert _mem_store().topup_failure_notices[ws_paid] is stored_paid_before
    assert stored_paid_before.credits_at_failure_microdollars == paid_snapshot
    assert bg_p2.tasks == []
    assert len(ses_calls) == 1

    # 1c. Failures without a valid failure_event_id are not matched as exact duplicates (None != None).
    u_noid = STORE.ensure_user("rep-ef-noid@example.com", email_verified=True)
    ws_noid = STORE.list_workspaces_for_user(u_noid.id)[0].id
    webhook_route._handle_stripe_event(
        _expired_session_event(event_id="evt_rep_noid_exp", pi_id="pi_rep_noid", workspace_id=ws_noid, created=t0),
        settings,
        BackgroundTasks(),
    )
    noid_pi = {
        "id": "pi_rep_noid",
        "amount": 2659,
        "metadata": {"workspace_id": ws_noid, "credit_amount_microdollars": "25000000", "initiating_user_id": u_noid.id},
    }
    bg_n1 = BackgroundTasks()
    topup_failure_notice.handle_manual_topup_failure(
        noid_pi, event_created=t0 - 5, event_id=None, settings=settings, background=bg_n1
    )
    assert len(bg_n1.tasks) == 1
    bg_n2 = BackgroundTasks()
    topup_failure_notice.handle_manual_topup_failure(
        noid_pi, event_created=t0 - 5, event_id=None, settings=settings, background=bg_n2
    )
    assert bg_n2.tasks == []

    # 2. Failure-first: replaying either the expiry event or the exact duplicate failure event after
    # a pre-dispatch failure succeeds once without rewriting the stored notice.
    for replay_kind in ("expiry", "failure"):
        u_ff = STORE.ensure_user(f"rep-ff-{replay_kind}@example.com", email_verified=True)
        ws_ff = STORE.list_workspaces_for_user(u_ff.id)[0].id
        pi_ff = f"pi_rep_ff_{replay_kind}"
        fail_ff = _failed_pi_event(
            event_id=f"evt_rep_ff_fail_{replay_kind}",
            pi_id=pi_ff,
            workspace_id=ws_ff,
            initiating_user_id=u_ff.id,
            created=t0 - 5,
        )
        exp_ff = _expired_session_event(
            event_id=f"evt_rep_ff_exp_{replay_kind}",
            pi_id=pi_ff,
            workspace_id=ws_ff,
            created=t0,
        )
        bg_f0 = BackgroundTasks()
        webhook_route._handle_stripe_event(fail_ff, settings, bg_f0)
        assert bg_f0.tasks == []

        fail_first_lookup[0] = True
        with monkeypatch.context() as mp:
            mp.setitem(STORE.__dict__, "is_email_blocked", _flaky_blocked)
            bg_f1 = BackgroundTasks()
            webhook_route._handle_stripe_event(exp_ff, settings, bg_f1)
            assert len(bg_f1.tasks) == 1
            _run_tasks(bg_f1)
        stored_ff_before = _mem_store().topup_failure_notices[ws_ff]
        assert stored_ff_before.emailed_payment_intent_ids == []

        ses_before = len(ses_calls)
        bg_f2 = BackgroundTasks()
        webhook_route._handle_stripe_event(exp_ff if replay_kind == "expiry" else fail_ff, settings, bg_f2)
        assert _mem_store().topup_failure_notices[ws_ff] is stored_ff_before
        assert len(bg_f2.tasks) == 1
        _run_tasks(bg_f2)
        assert len(ses_calls) == ses_before + 1

        bg_f3 = BackgroundTasks()
        webhook_route._handle_stripe_event(exp_ff if replay_kind == "expiry" else fail_ff, settings, bg_f3)
        assert bg_f3.tasks == []
        assert len(ses_calls) == ses_before + 1


def test_wallet_only_topup_failure_notice_omits_card_and_bank_advice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = dt.datetime(2026, 12, 15, 10, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)
    monkeypatch.setattr(credits_route, "list_workspace_payments", lambda **_kw: [])
    client = _stripe_client()

    for idx, unverified_email in enumerate((None, "wallet-unver@example.com"), start=1):
        wallet_user = STORE.create_wallet_user(f"0x{idx:040x}")
        if unverified_email is not None:
            updated = STORE.set_user_email(wallet_user.id, unverified_email)
            assert updated is not None
            wallet_user = updated
        ws = STORE.list_workspaces_for_user(wallet_user.id)[0]
        summary = live_credit_summary(ws.id)
        assert summary is not None
        STORE.record_topup_failure(
            ws.id,
            payment_intent_id=f"pi_wallet_{idx}",
            failure_event_created=int(now.timestamp()) - 10,
            failure_event_id=f"evt_wallet_{idx}",
            credit_amount_microdollars=25_000_000,
            credits_at_failure_microdollars=summary["total_credits"],
            reason="payment_failed",
            initiating_user_id=wallet_user.id,
        )
        token, _ = STORE.create_auth_session(
            user_id=wallet_user.id,
            provider="metamask",
            label=wallet_user.wallet_address or "wallet",
            workspace_id=ws.id,
            ttl_seconds=3600,
            state="active",
        )
        client.cookies.set("tr_session", token)
        resp = client.get("/console/credits")
        assert resp.status_code == 200
        match = re.search(r"data-topup-failure-notice.*?</p>", resp.text)
        assert match is not None
        notice_html = match.group(0)
        assert "Try again below." in notice_html
        assert "card" not in notice_html.lower()
        assert "bank account" not in notice_html.lower()

        if unverified_email is not None:
            assert STORE.mark_user_email_verified(wallet_user.id) is not None
            unlocked = client.get("/console/credits")
            assert unlocked.status_code == 200
            unlocked_match = re.search(r"data-topup-failure-notice.*?</p>", unlocked.text)
            assert unlocked_match is not None
            assert (
                "Try again below, or try a different card or bank account."
                in unlocked_match.group(0)
            )


@pytest.mark.parametrize("backend", ["memory", "spanner", "postgres"])
def test_release_bound_to_claim_token_leaves_newer_claim_intact(backend: str) -> None:
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    t_fail = int(now.timestamp()) - 60
    ws_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    email = "tok@example.com"
    store, sp_writes, meta = _seed_claim_store(
        backend,
        ws_id=ws_id,
        user_id=user_id,
        email=email,
        pi_id="pi_tok_1",
        event_id="evt_tok_1",
        t_fail=t_fail,
    )
    real_ws = meta["ws_id"]

    def _clear_writes() -> None:
        sp_writes.clear()
        if backend == "postgres":
            meta["ops"].clear()

    def _write_count() -> int:
        if backend == "spanner":
            return len(sp_writes)
        if backend == "postgres":
            return sum(1 for op, _, _ in meta["ops"] if op in {"insert_once", "upsert"})
        return 0

    def _user_last_sent_and_token(uid: str) -> tuple[str | None, str | None]:
        if backend == "memory":
            row = store.topup_failure_email_users.get(uid)
            return (row.last_sent_at, row.last_claim_token) if row is not None else (None, None)
        if backend == "spanner":
            row_d = store._read_entity(TOPUP_FAILURE_EMAIL_USER_KIND, uid, dict)
            return (row_d.get("last_sent_at"), row_d.get("last_claim_token")) if row_d else (None, None)
        raw = meta["rows"].get((TOPUP_FAILURE_EMAIL_USER_KIND, uid))
        if raw is None:
            return (None, None)
        parsed = json.loads(raw)
        return (parsed.get("last_sent_at"), parsed.get("last_claim_token"))

    c1 = store.claim_topup_failure_email(
        real_ws,
        user_id,
        "pi_tok_1",
        now,
        expected_failure_event_id="evt_tok_1",
        expected_recipient_email=email,
    )
    assert c1 is not None
    assert c1.claimed_at in c1.token and "pi_tok_1" in c1.token

    # Wrong token, empty token, bare timestamp, wrong PI, and wrong workspace all leave c1 intact with zero writes.
    for bad_ws, bad_pi, bad_tok in (
        (real_ws, "pi_tok_1", ""),
        (real_ws, "pi_tok_1", "not-a-token"),
        (real_ws, "pi_tok_1", c1.claimed_at),
        (real_ws, "pi_tok_other", c1.token),
        (str(uuid.uuid4()), "pi_tok_1", c1.token),
    ):
        _clear_writes()
        store.release_topup_failure_email_claim(
            bad_ws, user_id, bad_pi, claim_token=bad_tok, previous_last_sent_at="2020-01-01T00:00:00Z"
        )
        assert _write_count() == 0, (backend, bad_pi, bad_tok)
        notice = store.get_topup_failure_notice(real_ws)
        assert notice is not None and notice.emailed_payment_intent_ids == ["pi_tok_1"]
        assert _user_last_sent_and_token(user_id) == (c1.claimed_at, c1.token)

    # Matching release clears marker and restores prior last_sent_at.
    store.release_topup_failure_email_claim(
        real_ws, user_id, "pi_tok_1", claim_token=c1.token, previous_last_sent_at=c1.previous_last_sent_at
    )
    notice = store.get_topup_failure_notice(real_ws)
    assert notice is not None and notice.emailed_payment_intent_ids == []
    assert notice.emailed_payment_intent_tokens == {}
    assert _user_last_sent_and_token(user_id) == (None, None)

    # Re-claiming the exact same PI at the exact same timestamp yields a distinct token.
    c2 = store.claim_topup_failure_email(
        real_ws,
        user_id,
        "pi_tok_1",
        now,
        expected_failure_event_id="evt_tok_1",
        expected_recipient_email=email,
    )
    assert c2 is not None and c2.token != c1.token

    # Stale release with c1's token (even with same PI and timestamp) leaves c2 completely intact and writes nothing.
    _clear_writes()
    store.release_topup_failure_email_claim(
        real_ws, user_id, "pi_tok_1", claim_token=c1.token, previous_last_sent_at=None
    )
    assert _write_count() == 0
    notice = store.get_topup_failure_notice(real_ws)
    assert notice is not None and notice.emailed_payment_intent_ids == ["pi_tok_1"]
    assert notice.emailed_payment_intent_tokens == {"pi_tok_1": c2.token}
    assert _user_last_sent_and_token(user_id) == (c2.claimed_at, c2.token)

    # Newer failure preserves emailed_payment_intent_tokens for pi_tok_1; claiming pi_tok_2 at +6h is safe from c2's token.
    later = now + dt.timedelta(hours=6)
    store.record_topup_failure(
        real_ws,
        payment_intent_id="pi_tok_2",
        failure_event_created=t_fail + 60,
        failure_event_id="evt_tok_2",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=0,
        reason="card_declined",
        initiating_user_id=user_id,
    )
    c3 = store.claim_topup_failure_email(
        real_ws,
        user_id,
        "pi_tok_2",
        later,
        expected_failure_event_id="evt_tok_2",
        expected_recipient_email=email,
    )
    assert c3 is not None and c3.previous_last_sent_at == c2.claimed_at
    _clear_writes()
    store.release_topup_failure_email_claim(
        real_ws, user_id, "pi_tok_2", claim_token=c2.token, previous_last_sent_at=None
    )
    assert _write_count() == 0
    notice = store.get_topup_failure_notice(real_ws)
    assert notice is not None and notice.emailed_payment_intent_ids == ["pi_tok_1", "pi_tok_2"]
    assert notice.emailed_payment_intent_tokens == {"pi_tok_1": c2.token, "pi_tok_2": c3.token}
    assert _user_last_sent_and_token(user_id) == (c3.claimed_at, c3.token)

    # Legacy notice/user rows without stored tokens fail closed on release.
    if backend == "memory":
        store.topup_failure_notices[real_ws].emailed_payment_intent_tokens.clear()
        store.topup_failure_email_users[user_id].last_claim_token = None
    elif backend == "spanner":
        raw_n = store._read_entity(TOPUP_FAILURE_NOTICE_KIND, real_ws, dict)
        assert raw_n is not None
        raw_n.pop("emailed_payment_intent_tokens", None)
        store._write_entity(TOPUP_FAILURE_NOTICE_KIND, real_ws, raw_n)
        raw_u = store._read_entity(TOPUP_FAILURE_EMAIL_USER_KIND, user_id, dict)
        assert raw_u is not None
        raw_u.pop("last_claim_token", None)
        store._write_entity(TOPUP_FAILURE_EMAIL_USER_KIND, user_id, raw_u)
    else:
        raw_n = json.loads(meta["rows"][(TOPUP_FAILURE_NOTICE_KIND, real_ws)])
        raw_n.pop("emailed_payment_intent_tokens", None)
        meta["rows"][(TOPUP_FAILURE_NOTICE_KIND, real_ws)] = json.dumps(raw_n)
        raw_u = json.loads(meta["rows"][(TOPUP_FAILURE_EMAIL_USER_KIND, user_id)])
        raw_u.pop("last_claim_token", None)
        meta["rows"][(TOPUP_FAILURE_EMAIL_USER_KIND, user_id)] = json.dumps(raw_u)
    _clear_writes()
    store.release_topup_failure_email_claim(
        real_ws, user_id, "pi_tok_2", claim_token=c3.token, previous_last_sent_at=None
    )
    assert _write_count() == 0
    notice = store.get_topup_failure_notice(real_ws)
    assert notice is not None and notice.emailed_payment_intent_ids == ["pi_tok_1", "pi_tok_2"]
    assert _user_last_sent_and_token(user_id) == (c3.claimed_at, None)


def test_stale_send_release_in_task_leaves_reclaimed_pi_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)
    settings = Settings(environment="test")

    user = STORE.ensure_user("stale-task@example.com", email_verified=True)
    ws = STORE.list_workspaces_for_user(user.id)[0].id
    summary = live_credit_summary(ws)
    assert summary is not None
    STORE.record_topup_failure(
        ws,
        payment_intent_id="pi_stale_task",
        failure_event_created=int(now.timestamp()) - 10,
        failure_event_id="evt_stale_task",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=summary["total_credits"],
        reason="card_declined",
        initiating_user_id=user.id,
    )

    orig_release = InMemoryStore.release_topup_failure_email_claim
    newer_claim: list[TopupFailureEmailClaim | None] = []
    injected = [0]

    def _supersede_before_stale_release(
        self: InMemoryStore,
        workspace_id: str,
        user_id: str,
        payment_intent_id: str,
        *,
        claim_token: str,
        previous_last_sent_at: str | None,
    ) -> None:
        if workspace_id == ws and injected[0] == 0:
            injected[0] += 1
            # Simulate c1 already having been released and superseded by c2 (same PI, same timestamp).
            orig_release(
                self,
                workspace_id,
                user_id,
                payment_intent_id,
                claim_token=claim_token,
                previous_last_sent_at=previous_last_sent_at,
            )
            newer_claim.append(
                self.claim_topup_failure_email(
                    workspace_id,
                    user_id,
                    payment_intent_id,
                    now,
                    expected_failure_event_id="evt_stale_task",
                    expected_recipient_email="stale-task@example.com",
                )
            )
        # Now run the delayed stale release with c1's token; it must be a no-op.
        orig_release(
            self,
            workspace_id,
            user_id,
            payment_intent_id,
            claim_token=claim_token,
            previous_last_sent_at=previous_last_sent_at,
        )

    false_svc = _CapturingEmailService(result=False)
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: false_svc)
    monkeypatch.setattr(InMemoryStore, "release_topup_failure_email_claim", _supersede_before_stale_release)
    topup_failure_notice.send_topup_failure_email(ws, "pi_stale_task", settings=settings)
    monkeypatch.setattr(InMemoryStore, "release_topup_failure_email_claim", orig_release)

    assert injected == [1]
    assert len(false_svc.messages) == 1
    assert len(newer_claim) == 1 and newer_claim[0] is not None
    notice = STORE.get_topup_failure_notice(ws)
    assert notice is not None and notice.emailed_payment_intent_ids == ["pi_stale_task"]
    assert notice.emailed_payment_intent_tokens == {"pi_stale_task": newer_claim[0].token}

    # A subsequent retry sees c2's intact marker and does not send a duplicate.
    retry_svc = _CapturingEmailService(result=True)
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: retry_svc)
    topup_failure_notice.send_topup_failure_email(ws, "pi_stale_task", settings=settings)
    assert retry_svc.messages == []


def test_topup_failure_email_names_and_escapes_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email_svc = _CapturingEmailService()
    monkeypatch.setattr(topup_failure_notice, "get_email_service", lambda _s: email_svc)
    now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(topup_failure_notice, "_utc_now", lambda: now)
    settings = Settings(environment="test", trusted_domain="router.example.com")

    user = STORE.ensure_user("wsname@example.com", email_verified=True)
    raw_name = 'Acme & <script>alert("x")</script> \'Co\'\r\nBcc: evil@example.com\u202e\x00'
    expected_plain = "Acme & <script>alert(\"x\")</script> 'Co' Bcc: evil@example.com"
    expected_html = (
        "Acme &amp; &lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; "
        "&#x27;Co&#x27; Bcc: evil@example.com"
    )
    ws = STORE.create_workspace(owner_user_id=user.id, name=raw_name, trial_credit_microdollars=0).id
    STORE.record_topup_failure(
        ws,
        payment_intent_id="pi_wsname_1",
        failure_event_created=int(now.timestamp()) - 10,
        failure_event_id="evt_wsname_1",
        credit_amount_microdollars=None,
        credits_at_failure_microdollars=0,
        reason="card_declined",
        initiating_user_id=user.id,
    )
    topup_failure_notice.send_topup_failure_email(ws, "pi_wsname_1", settings=settings)
    assert len(email_svc.messages) == 1
    msg = email_svc.messages[0]
    assert msg.subject == "Your TrustedRouter top-up didn't go through"
    assert "Acme" not in msg.subject
    lead_line = msg.text_body.split("\n\n", 1)[0]
    assert "\r" not in lead_line and "\n" not in lead_line
    assert "\u202e" not in msg.text_body and "\x00" not in msg.text_body
    assert f"Your top-up for workspace “{expected_plain}” didn't go through" in lead_line
    assert msg.html_body is not None
    assert "<script>" not in msg.html_body
    assert f"Your top-up for workspace “{expected_html}” didn&#x27;t go through" in msg.html_body
    assert re.findall(r'<a href="([^"]+)"', msg.html_body) == [
        "https://router.example.com/console/credits"
    ]

    # Anchor injection is rendered strictly as text; amount is included when valid.
    anchor_msg = topup_failure_notice.build_topup_failed_email(
        settings,
        recipient="wsname@example.com",
        workspace_name='<a href="https://evil.test">Pay here</a>',
        credit_amount_microdollars=25_000_000,
        reason_text="your card was declined by your bank",
    )
    assert anchor_msg.html_body is not None
    assert "Your $25.00 top-up for workspace “" in anchor_msg.text_body
    assert re.findall(r'<a href="([^"]+)"', anchor_msg.html_body) == [
        "https://router.example.com/console/credits"
    ]
    assert "&lt;a href=&quot;https://evil.test&quot;&gt;Pay here&lt;/a&gt;" in anchor_msg.html_body

    # Blank/control-only names fall back cleanly without empty quotes; overlong names are truncated.
    for blank in (None, "", "   \r\n\t\x00\u202e  "):
        blank_msg = topup_failure_notice.build_topup_failed_email(
            settings,
            recipient="wsname@example.com",
            workspace_name=blank,
            credit_amount_microdollars=None,
            reason_text="the payment couldn't be completed",
        )
        assert "Your TrustedRouter credit top-up didn't go through" in blank_msg.text_body
        assert "“" not in blank_msg.text_body

    long_msg = topup_failure_notice.build_topup_failed_email(
        settings,
        recipient="wsname@example.com",
        workspace_name="A" * 200,
        credit_amount_microdollars=None,
        reason_text="the payment couldn't be completed",
    )
    assert f"workspace “{'A' * 120}”" in long_msg.text_body
    assert "A" * 121 not in long_msg.text_body

    # Confirm GET /console/credits does not accept workspace_id query-param selection.
    client = _stripe_client()
    u_sel, _ws_first = _sign_in_user(client, "sel-check@example.com")
    ws_second = STORE.create_workspace(
        owner_user_id=u_sel.id, name="Second Workspace", trial_credit_microdollars=0
    ).id
    STORE.record_topup_failure(
        ws_second,
        payment_intent_id="pi_sel_second",
        failure_event_created=int(now.timestamp()) - 10,
        failure_event_id="evt_sel_second",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=0,
        reason="expired_card",
        initiating_user_id=u_sel.id,
    )
    monkeypatch.setattr(credits_route, "list_workspace_payments", lambda **_kw: [])
    resp = client.get(f"/console/credits?workspace_id={ws_second}")
    assert resp.status_code == 200
    assert "data-topup-failure-notice" not in resp.text
    # Control: switching via the POST switcher selects ws_second and shows its notice.
    switched = client.post(
        "/console/workspaces/select",
        data={"workspace_id": ws_second, "next": "/console/credits"},
        follow_redirects=True,
    )
    assert switched.status_code == 200
    assert "data-topup-failure-notice" in switched.text
