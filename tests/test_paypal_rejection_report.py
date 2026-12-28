from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import BackgroundTasks, HTTPException

from scripts import paypal_rejection_report as analytics
from trusted_router.config import Settings
from trusted_router.main import _ApplicationConsoleFormatter
from trusted_router.routes.internal.webhook import _handle_stripe_event
from trusted_router.services import paypal_funnel
from trusted_router.services.paypal_topup_guard import check_paypal_checkout
from trusted_router.storage import STORE

START = datetime(2026, 12, 1, tzinfo=UTC)
NOW = START + timedelta(days=10)


def _entry(key: str, second: int, kind: str, **fields: Any) -> dict[str, Any]:
    return {
        "timestamp": (START + timedelta(seconds=second)).isoformat(), "insertId": key,
        "jsonPayload": {"event": paypal_funnel.EVENT, "kind": kind, **fields},
    }


def _block(key: str, second: int = 1, **fields: Any) -> dict[str, Any]:
    return _entry(key, second, "refused", **{
        "stage": "checkout", "user": "a", "workspace": "w", "credit_cents": 2000,
        "gross_cents": 2100, "reasons": ["phone_unverified", "paypal_first_topup"], **fields,
    })


def _credit(key: str, **fields: Any) -> dict[str, Any]:
    return _entry(key, 100, "stripe_credit", **{
        "payment": key, "user": "a", "workspace": "w", "credit_cents": 1000, "gross_cents": 1050,
        "paid_at": int(START.timestamp()) + 90, "started_at": int(START.timestamp()) + 50, **fields,
    })


def _summary(*rows: dict[str, Any]) -> dict[str, Any]:
    return analytics.report(rows, START, NOW - timedelta(hours=1), NOW)


def test_coverage_retries_overlap_and_mature_cohorts() -> None:
    old = {"insertId": "legacy", "timestamp": START.isoformat(), "textPayload": analytics.GUARD_WARNING}
    assert _summary(old)["unique_users"] is None
    retry = _block("retry", 2, reasons=["phone_unverified"])
    result = _summary(
        old, retry, retry, _block("first"), _block("other", 9 * analytics.DAY, user="b"),
        _credit("payment", card=True), _credit("replay", payment="payment", card=True),
        _credit("new", card=True, paid_at=int(START.timestamp()) + 95),
    )
    assert result["coverage_warning"] and result["guard_warnings"] == 1
    assert result["structured_guard_refusals"] == 3
    assert result["unique_users"] == 2 and result["unique_workspaces"] == 1
    assert result["attempts"]["credit_usd"] == "60.00"
    assert result["first_request_per_user"]["gross_usd"] == "42.00"
    assert result["by_enforced_reason_overlapping"]["phone_unverified"]["users"] == 2
    assert result["by_enforced_reason_overlapping"]["paypal_first_topup"]["count"] == 2
    assert result["card_within_24h_users"] == 1
    assert result["first_card_within_7d_so_far"]["gross_usd"] == "10.50"
    assert result["full_7d_card_users"] == result["full_7d_users"] == 1
    assert result["still_observing_users"] == 1
    assert len(result["by_first_rule_combination"]) == 1


def test_matching_requires_same_user_workspace_actual_card_and_later_checkout() -> None:
    result = _summary(
        _block("first"), _credit("other", user="b", card=True), _credit("different", workspace="z", card=True),
        _credit("late", started_at=int(START.timestamp()) - 1, card=True),
        _credit("before", paid_at=int(START.timestamp()), card=True),
        _credit("outside", paid_at=int(START.timestamp()) + analytics.HORIZON + 2, card=True),
        _credit("unknown"), _credit("link"),
        _entry("charge", 20, "charge", payment="link", card=False),
        _entry("paypal", 15, "paypal_credit", payment="pp", user="a", workspace="w"),
        _entry("orphan", 25, "charge", payment="uncredited", card=True),
    )
    assert result["first_card_within_7d_so_far"]["count"] == 0
    assert result["unconfirmed_rail_users"] == result["paypal_within_7d_users"] == 1


def test_late_charge_event_after_cohort_and_unknown_values() -> None:
    unknown = _entry("missing", 1, "refused", reasons=["workspace_paused"], workspace="z", stage="capture")
    result = analytics.report([
        unknown, _block("first"), _credit("pi"),
        _entry("charge", 105, "charge", payment="pi", card=True, paid_at=int(START.timestamp()) + 90),
        _block("outside", 10, user="b"),
    ], START, START + timedelta(seconds=10), NOW)
    assert result["unknown_user_attempts"] == result["by_stage"]["capture"]["unknown_credit_count"] == 1
    assert result["unique_users"] == result["card_within_24h_users"] == 1
    assert result["first_card_within_7d_so_far"]["credit_usd"] == "10.00"


def test_guard_through_paid_webhook_and_console_formatter(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=paypal_funnel.__name__)
    settings = Settings(environment="test", paypal_topup_guard_log_only_rules="phone_unverified")
    account = STORE.signup(email="payer@example.com")
    assert account
    user, ws = account.user.id, account.workspace.id
    with pytest.raises(HTTPException) as exc:
        check_paypal_checkout(
            STORE, workspace_id=ws, initiating_user_id=user, credit_amount_cents=3000,
            charge_amount_cents=3100, settings=settings,
        )
    assert exc.value.status_code == 403
    obj = {
        "mode": "payment", "created": int(START.timestamp()) + 5,
        "metadata": {"payment_method": "card", "initiating_user_id": user, "workspace_id": ws},
        "payment_intent": "pi_test_funnel", "payment_method_types": ["card", "link"],
        "amount_total": 1000, "payment_status": "paid", "currency": "usd",
    }
    event: dict[str, Any] = {
        "id": "evt_funnel", "livemode": True, "created": int(START.timestamp()) + 8,
        "type": "checkout.session.completed", "data": {"object": obj},
    }
    for expected in (True, False):
        result = _handle_stripe_event(event, settings, BackgroundTasks())
        assert result["data"]["credited"] is expected
    _handle_stripe_event(
        {**event, "type": "charge.succeeded", "id": "evt_charge",
         "data": {"object": {**obj, "paid": True, "payment_method_details": {"type": "card"}}}},
        settings, BackgroundTasks(),
    )
    formatter = _ApplicationConsoleFormatter()
    lines = [formatter.format(r) for r in caplog.records if r.name == paypal_funnel.__name__]
    assert all(value not in str(lines) for value in (user, ws, "payer@example.com", "pi_test_funnel"))
    events = [json.loads(line) for line in lines]
    assert [e["kind"] for e in events] == ["refused", "stripe_credit", "charge"]
    assert events[0]["reasons"] == ["new_workspace_amount_cap", "paypal_first_topup"]
    assert "card" not in events[1]
    rows = [_entry(str(i), i + 1, **payload) for i, payload in enumerate(events)]
    assert _summary(*rows)["card_within_24h_users"] == 1


def test_telemetry_failure_never_changes_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("sink down")

    monkeypatch.setattr(paypal_funnel.log, "log", broken)
    account = STORE.signup(email="buyer@example.com")
    assert account
    with pytest.raises(HTTPException) as exc:
        check_paypal_checkout(
            STORE, workspace_id=account.workspace.id, initiating_user_id=account.user.id,
            credit_amount_cents=2000, settings=Settings(environment="test"),
        )
    assert exc.value.status_code == 403
