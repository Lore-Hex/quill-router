"""A broken log sink never changes what a payment does, and logs carry only checked metadata.

Every test that breaks logging asserts that the broken handler really ran.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import stripe
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.test_billing import (
    _auto_refill_succeeded_event,
    _checkout_pm_event,
    _credit_summary,
    _FakePaymentMethod,
    _stripe_keyed_client,
)
from tests.test_reserved_tokens import fee_event
from tests.test_trust_p1_operability import _balance, _seed_scan_fact, _spanner_workspace
from trusted_router import acquisition
from trusted_router.config import Settings
from trusted_router.safe_logging import safe_log
from trusted_router.services import paused_topup, stripe_radar
from trusted_router.services import reserved_tokens as reserve
from trusted_router.storage import STORE
from trusted_router.storage_models import AdverseTrustEvent, CreditProvenance
from trusted_router.synthetic import alerts

NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)
WEBHOOK = "/v1/internal/stripe/webhook"


@contextlib.contextmanager
def broken_log(name: str) -> Iterator[list[str]]:
    """Attach a handler that raises to ``name``; yields the messages it raised on."""
    raised: list[str] = []

    class _RaisingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raised.append(record.getMessage())
            raise RuntimeError("log sink down")

    logger = logging.getLogger(name)
    handler = _RaisingHandler(level=logging.NOTSET)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield raised
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


def _ran(raised: list[str], message: str) -> bool:
    return any(line.startswith(message) for line in raised)


@pytest.fixture
def sentry_messages(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    import sentry_sdk

    captured: list[str] = []
    monkeypatch.setattr(sentry_sdk, "capture_message", lambda message, **_k: captured.append(message))
    return captured


def _workspace(client: TestClient, headers: dict[str, str]) -> str:
    return str(client.get("/v1/workspaces", headers=headers).json()["data"][0]["id"])


def test_safe_log_swallows_a_broken_handler_and_keeps_the_callers_location(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger("tests.safe_log")
    with caplog.at_level(logging.INFO, logger=logger.name):
        safe_log(logger, logging.INFO, "hello %s", "there", extra={"workspace_id": "w"})
    record, = caplog.records
    assert record.getMessage() == "hello there"
    assert record.funcName == "test_safe_log_swallows_a_broken_handler_and_keeps_the_callers_location"
    assert vars(record)["workspace_id"] == "w"
    with broken_log(logger.name) as raised:
        safe_log(logger, logging.INFO, "hello again")
    assert raised == ["hello again"]


# ---------------------------------------------------------------- Stripe webhook


def test_ineligible_method_is_answered_when_logging_breaks(
    monkeypatch: pytest.MonkeyPatch, user_headers: dict[str, str], test_settings: Settings
) -> None:
    monkeypatch.setattr(
        "stripe.PaymentMethod.retrieve", lambda *_a, **_k: _FakePaymentMethod("us_bank_account")
    )
    client = _stripe_keyed_client(test_settings)
    workspace_id = _workspace(client, user_headers)
    with broken_log("trusted_router.routes.internal.webhook") as raised:
        resp = client.post(WEBHOOK, json=_checkout_pm_event(workspace_id, "pm_bank"))
    assert _ran(raised, "stripe_webhook.payment_method_not_saved")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["payment_method_saved"] is False
    assert resp.json()["data"]["payment_method_type"] == "us_bank_account"


def test_refill_is_credited_when_the_method_lookup_and_logging_both_fail(
    monkeypatch: pytest.MonkeyPatch, user_headers: dict[str, str], test_settings: Settings
) -> None:
    def unreachable(*_a: Any, **_k: Any) -> None:
        raise stripe.APIConnectionError("stripe unreachable")

    monkeypatch.setattr("stripe.PaymentMethod.retrieve", unreachable)
    client = _stripe_keyed_client(test_settings)
    workspace_id = _workspace(client, user_headers)
    before = _credit_summary(workspace_id)["total_credits"]
    with broken_log("trusted_router.routes.internal.webhook") as raised:
        resp = client.post(WEBHOOK, json=_auto_refill_succeeded_event(workspace_id, "pm_x"))
    assert _ran(raised, "stripe_webhook.auto_refill_pm_lookup_failed")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["credited"] is True
    assert _credit_summary(workspace_id)["total_credits"] == before + 20_000_000


def _checkout_paid(workspace_id: str) -> dict[str, Any]:
    return {
        "id": "evt_held",
        "type": "checkout.session.completed",
        "created": 1,
        "data": {"object": {
            "id": "cs_held", "mode": "payment", "payment_status": "paid", "amount_total": 2500,
            "currency": "usd", "payment_intent": "pi_held", "customer": "cus_held",
            "metadata": {"workspace_id": workspace_id, "payment_method": "card"},
        }},
    }


def test_held_payment_still_alerts_and_saves_the_customer_when_logging_breaks(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    user_headers: dict[str, str],
    sentry_messages: list[str],
) -> None:
    workspace_id = _workspace(client, user_headers)
    monkeypatch.setattr(paused_topup, "abuse_paused", lambda _workspace: True)
    with broken_log(alerts.__name__) as raised:
        resp = client.post(WEBHOOK, json=_checkout_paid(workspace_id))
    assert _ran(raised, "paused_topup.held")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["credited"] is True
    # The operator still hears about it, and the work after the alert still runs.
    assert [line.split()[0] for line in sentry_messages] == ["paused_topup.held"]
    account = STORE.get_credit_account(workspace_id)
    assert account is not None and account.stripe_customer_id == "cus_held"


def test_customer_is_saved_when_the_held_alert_and_its_warning_both_fail(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, user_headers: dict[str, str]
) -> None:
    workspace_id = _workspace(client, user_headers)
    monkeypatch.setattr(paused_topup, "abuse_paused", lambda _workspace: True)
    monkeypatch.setattr(paused_topup, "ops_alert", Mock(side_effect=RuntimeError("alerting down")))
    with broken_log(paused_topup.__name__) as raised:
        resp = client.post(WEBHOOK, json=_checkout_paid(workspace_id))
    assert raised == ["paused_topup.alert_failed"]
    assert resp.status_code == 200, resp.text
    account = STORE.get_credit_account(workspace_id)
    assert account is not None and account.stripe_customer_id == "cus_held"


# ---------------------------------------------------------------- services


def test_paused_checkout_is_still_refused_with_403_when_logging_breaks() -> None:
    workspace = SimpleNamespace(id="ws", billing_pause_causes=["abuse"])
    with broken_log(paused_topup.__name__) as raised, pytest.raises(HTTPException) as refused:
        paused_topup.refuse_topup_if_abuse_paused(workspace)
    assert raised == ["paused_topup.refused"]
    assert refused.value.status_code == 403


def test_failed_radar_read_returns_the_other_signals_when_logging_breaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(STORE.__dict__, "get_user", Mock(side_effect=RuntimeError("store down")))
    workspace: Any = SimpleNamespace(id="ws", created_at="2026-01-01T00:00:00Z")
    with broken_log(stripe_radar.__name__) as raised:
        signals = stripe_radar.payment_account_signals(workspace, "user")
    assert _ran(raised, "stripe_radar.account_signals_partial")
    assert set(signals) == {"tr_workspace_age_minutes"}


@pytest.mark.parametrize("failure", ["none", "claim", "peer", "capture"])
def test_ops_alert_never_raises_when_logging_breaks(
    monkeypatch: pytest.MonkeyPatch, sentry_messages: list[str], failure: str
) -> None:
    if failure == "capture":
        import sentry_sdk

        monkeypatch.setattr(sentry_sdk, "capture_message", Mock(side_effect=RuntimeError("down")))
    claim = {
        "claim": Mock(side_effect=RuntimeError("claim store down")),
        "peer": Mock(return_value=False),
    }.get(failure)
    token = alerts._ALERT_CLAIM.set(claim)
    try:
        with broken_log(alerts.__name__) as raised:
            sent = alerts.ops_alert("payment.held", fingerprint=["payment"])
    finally:
        alerts._ALERT_CLAIM.reset(token)
    assert raised == {
        "none": ["payment.held"],
        "claim": ["alert claim failed; emitting", "payment.held"],
        "peer": ["alert already emitted by a peer: payment.held"],
        "capture": ["payment.held", "ops alert capture failed"],
    }[failure]
    assert sent is (failure in {"none", "claim"})
    assert sentry_messages == (["payment.held"] if sent else [])


# ---------------------------------------------------------------- ledgers


def test_spanner_credit_commits_when_the_missed_credit_warning_breaks() -> None:
    store, database, workspace_id = _spanner_workspace()
    _seed_scan_fact(store, database, workspace_id)
    with broken_log("trusted_router.storage_gcp") as raised:
        credited = store.credit_workspace_typed_direct(
            workspace_id, 5_000_000, "evt_late",
            provenance=CreditProvenance("checkout", "stripe", "pi_1", NOW),
            payment_amount_microdollars=5_000_000, currency="usd",
        )
    assert _ran(raised, "credit.uncredited_trust_fact_credited")
    assert credited is True
    assert _balance(database, workspace_id) == 5_000_000


def test_postgres_credit_commits_when_the_missed_credit_warning_breaks() -> None:
    from tests.test_trust_p1_operability import postgres_store_on, sqlite_postgres_conn

    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace = store.create_workspace("owner", "pg", trial_credit_microdollars=0)
    provenance = CreditProvenance("checkout", "stripe", "pi_pg", NOW)
    assert store._run_transaction(
        lambda tx: store._insert_credit_trust_event_tx(
            tx, workspace_id=workspace.id, event_id="scan:pi_pg", amount_microdollars=2_000_000,
            provenance=provenance, recorded_at=NOW, payment_amount_microdollars=2_000_000,
            currency="USD",
        )
    )
    with broken_log("trusted_router.storage_postgres") as raised:
        credited = store.credit_workspace_typed_direct(
            workspace.id, 2_000_000, "evt_late", provenance=provenance,
            payment_amount_microdollars=2_000_000, currency="usd",
        )
    assert _ran(raised, "credit.uncredited_trust_fact_credited")
    assert credited is True
    assert conn.balance(workspace.id)[0] == 2_000_000


def test_spanner_late_refund_update_returns_its_outcome_when_logging_breaks() -> None:
    store, _database, workspace_id = _spanner_workspace()
    assert store.credit_workspace_typed_direct(
        workspace_id, 1_000_000, "evt_paid",
        provenance=CreditProvenance("checkout", "stripe", "pi_1", NOW),
        payment_amount_microdollars=1_000_000, currency="usd",
    )
    newer = AdverseTrustEvent(
        event_id="evt_refund_2", provider="stripe", kind="refund", adverse_ref="re_1",
        original_payment_ref="pi_1", amount_micro=1_000_000, provider_subtype="refund.updated",
        lifecycle_status="succeeded", occurred_at=NOW, provider_ordering_watermark="2", payload="{}",
    )
    assert store.record_adverse_trust_event(newer).outcome == "applied"
    older = dataclasses.replace(
        newer, event_id="evt_refund_1", lifecycle_status="pending", provider_ordering_watermark="1"
    )
    with broken_log("trusted_router.storage_gcp") as raised:
        result = store.record_adverse_trust_event(older)
    assert result.outcome in {"stale", "illegal"}
    assert _ran(raised, f"trust.adverse_transition_{result.outcome}")


# ---------------------------------------------------------------- auto-refill amount


@pytest.mark.parametrize(
    ("charged_cents", "metadata", "logged"),
    [
        pytest.param(2000, {}, True, id="legacy-no-fee-matches"),
        pytest.param(2137, {}, False, id="legacy-no-fee-differs"),
        pytest.param(2137, {"processing_fee_cents": "137"}, True, id="legacy-fee-matches"),
        pytest.param(2138, {"processing_fee_cents": "137"}, False, id="legacy-fee-differs"),
        pytest.param(2000, {"processing_fee_cents": "free"}, False, id="legacy-fee-not-a-number"),
        pytest.param(2000, {"processing_fee_cents": "٠"}, False, id="legacy-fee-not-ascii"),
        pytest.param(None, {}, False, id="legacy-no-charge-amount"),
        pytest.param((2137, 1500), {"processing_fee_cents": "137"}, False, id="legacy-collected-less"),
        pytest.param((2137, 2137), {"processing_fee_cents": "137"}, True, id="legacy-collected-in-full"),
        pytest.param((2137, 0), {"processing_fee_cents": "137"}, False, id="legacy-collected-nothing"),
        pytest.param(2137, {
            "charge_amount_cents": "2137", "processing_fee_cents": "137",
            "credit_amount_microdollars": "20000000",
        }, True, id="explicit-fee"),
        pytest.param((2137, 1500), {
            "charge_amount_cents": "2137", "processing_fee_cents": "137",
            "credit_amount_microdollars": "20000000",
        }, False, id="explicit-fee-collected-less"),
        pytest.param(1_030_000, {
            "amount_microdollars": "10000000000", "charge_amount_cents": "1030000",
            "processing_fee_cents": "30000", "credit_amount_microdollars": "10000000000",
        }, True, id="explicit-fee-largest-refill"),
    ],
)
def test_refill_logs_its_amount_only_when_the_charge_confirms_it(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    user_headers: dict[str, str],
    charged_cents: int | tuple[int, int] | None,
    metadata: dict[str, str],
    logged: bool,
) -> None:
    workspace_id = _workspace(client, user_headers)
    record = SimpleNamespace(purchase_count=1)
    stored = Mock(return_value=record)
    emitted = Mock()
    monkeypatch.setitem(STORE.__dict__, "record_acquisition_purchase", stored)
    monkeypatch.setattr(acquisition, "_log_conversion", emitted)
    event = _auto_refill_succeeded_event(workspace_id, "pm_card")
    obj = event["data"]["object"]
    if isinstance(charged_cents, tuple):
        obj["amount"], obj["amount_received"] = charged_cents
    else:
        obj["amount"] = charged_cents
    obj["metadata"].update(metadata)
    amount = int(obj["metadata"]["amount_microdollars"])
    before = _credit_summary(workspace_id)["total_credits"]

    resp = client.post(WEBHOOK, json=event)

    assert resp.status_code == 200, resp.text
    # Crediting is unchanged whether or not the amount may be logged.
    assert _credit_summary(workspace_id)["total_credits"] == before + amount
    assert stored.call_args.kwargs["amount_microdollars"] == amount
    emitted.assert_called_once()
    extra = emitted.call_args.kwargs["extra"]
    assert extra["payment_method"] == "stripe_auto_refill"
    assert extra.get("amount_microdollars") == (amount if logged else None)
    assert ("amount_microdollars" in extra) is logged


def test_growth_export_keeps_a_purchase_without_an_amount_and_rejects_a_bad_one() -> None:
    from scripts.axiom_growth.model import project_event

    row = {
        "_time": "2026-12-16T12:00:00Z", "event": "acquisition.credit_purchase_completed",
        "anonymous_fingerprint": "a" * 64, "payment_method": "stripe_auto_refill",
    }
    assert "amount_microdollars" not in project_event(row, source="axiom")
    assert project_event({**row, "amount_microdollars": 5}, source="axiom")["amount_microdollars"] == 5
    for bad in (0, -1, "5", True, 10**15):
        with pytest.raises(ValueError, match="Purchase amount"):
            project_event({**row, "amount_microdollars": bad}, source="axiom")
    with pytest.raises(ValueError, match="Purchase amount"):
        project_event({**row, "event": "acquisition.reserved_tokens_recorded"}, source="cloud_logging")


# ---------------------------------------------------------------- reserved tokens


@pytest.fixture
def reservation_mail(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(reserve, "_utc_now", lambda: datetime(2026, 10, 27, 12, tzinfo=UTC))
    mail = Mock(return_value=True)
    monkeypatch.setattr(reserve, "get_email_service", lambda _settings: SimpleNamespace(send=mail))
    return mail


def test_reservation_email_is_sent_when_logging_breaks(client: TestClient, reservation_mail: Mock) -> None:
    with broken_log("trusted_router.acquisition") as raised:
        first = client.post(WEBHOOK, json=fee_event())
        again = client.post(WEBHOOK, json=fee_event())
    assert raised == ["acquisition.reserved_tokens_recorded"]
    assert first.status_code == 200, first.text
    assert first.json()["data"]["recorded"] is True
    assert again.json()["data"]["duplicate"] is True
    reservation_mail.assert_called_once()


def test_unsent_reservation_email_still_makes_stripe_retry_when_logging_breaks(
    client: TestClient, reservation_mail: Mock
) -> None:
    reservation_mail.return_value = False
    with broken_log("trusted_router.acquisition") as raised:
        refused = client.post(WEBHOOK, json=fee_event())
    assert raised == ["acquisition.reserved_tokens_recorded"]
    assert refused.status_code == 503
    reservation_mail.return_value = True
    assert client.post(WEBHOOK, json=fee_event()).json()["data"]["recorded"] is True


def _reservation_outputs(
    client: TestClient, mail: Mock, caplog: pytest.LogCaptureFixture, **metadata: Any
) -> tuple[logging.LogRecord, dict[str, Any], str]:
    event = fee_event()
    event["data"]["object"]["metadata"].update(metadata)
    with caplog.at_level(logging.INFO, logger="trusted_router.acquisition"):
        resp = client.post(WEBHOOK, json=event)
    assert resp.status_code == 200, resp.text
    record, = [r for r in caplog.records if r.message == "acquisition.reserved_tokens_recorded"]
    body = mail.call_args.args[0].text_body
    return record, json.loads(body.split("\n", 1)[1]), body


def test_free_text_reservation_metadata_reaches_neither_log_nor_email(
    client: TestClient, reservation_mail: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    free_text = "write to someone@example.com"
    record, details, body = _reservation_outputs(
        client, reservation_mail, caplog, site_domain=free_text, market=free_text, index_as_of=free_text,
    )
    assert free_text not in body
    assert free_text not in repr(vars(record))
    assert "index_as_of" not in details and not hasattr(record, "index_as_of")
    assert (record.site_domain, record.market) == ("", "")  # type: ignore[attr-defined]
    assert details["total_cents"] == "1681"


@pytest.mark.parametrize("index_as_of", ["deleted", None, 20261026, ["2026-10-26"], "October 26"])
def test_paid_reservation_is_recorded_without_an_invalid_index_date(
    client: TestClient, reservation_mail: Mock, index_as_of: Any
) -> None:
    event = fee_event()
    metadata = event["data"]["object"]["metadata"]
    if index_as_of == "deleted":
        del metadata["index_as_of"]
    else:
        metadata["index_as_of"] = index_as_of
    resp = client.post(WEBHOOK, json=event)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["recorded"] is True
    assert "index_as_of" not in reservation_mail.call_args.args[0].text_body


def test_reservation_numbers_are_written_as_plain_digits(
    client: TestClient, reservation_mail: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    record, details, _body = _reservation_outputs(
        client, reservation_mail, caplog, list_price_cents=" 1_000 ", discount_bps="+2000",
    )
    for written in (details, vars(record)):
        assert (written["list_price_cents"], written["discount_bps"]) == ("1000", "2000")


def test_valid_reservation_metadata_is_kept(
    client: TestClient, reservation_mail: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    record, details, _body = _reservation_outputs(
        client, reservation_mail, caplog, site_domain="nytokenexchange.com", market="new-york",
    )
    assert details["index_as_of"] == vars(record)["index_as_of"] == "2026-10-26"
    assert (vars(record)["site_domain"], vars(record)["market"]) == ("nytokenexchange.com", "new-york")


@pytest.mark.parametrize(
    ("site", "market", "expected"),
    [
        ("nytokenexchange.com", "new-york", ("nytokenexchange.com", "new-york")),
        ("nytokenexchange.com", "global", ("nytokenexchange.com", "")),
        ("nytokenexchange.com", None, ("nytokenexchange.com", "")),
        ("evil.example", "new-york", ("", "new-york")),
        ("NYTOKENEXCHANGE.COM", "New-York", ("", "")),
        (["nytokenexchange.com"], {"a": 1}, ("", "")),
    ],
)
def test_reservation_site_and_market_come_from_the_registry(
    site: Any, market: Any, expected: tuple[str, str]
) -> None:
    fields = reserve.purchase_attribution({"site_domain": site, "market": market}, 5000)
    assert (fields["site_domain"], fields["market"]) == expected


@pytest.mark.parametrize(
    "value", ["", "20261026", "2026-W44-1", "2026-02-30", "2026-10-26T00:00", " 2026-10-26", "2026-10-2", None, 20261026]
)
def test_only_an_exact_calendar_date_is_an_index_date(value: Any) -> None:
    assert reserve.valid_index_date(value) is None
    assert reserve.valid_index_date("2026-10-26") == "2026-10-26"
