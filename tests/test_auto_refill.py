"""Tests for auto-refill billing.

Stripe is mocked because we don't want unit tests to hit the real API
or require live credentials. The webhook path is exercised against the
in-memory store via the existing /internal/stripe/webhook endpoint —
that confirms the credit ledger gets updated by `payment_intent.succeeded`
the same way `checkout.session.completed` already does.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from tests.patience import HANG, HOLD
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.services.auto_refill import AutoRefillOutcome, maybe_charge_after_settle
from trusted_router.storage import STORE
from trusted_router.typed_balance import live_credit_summary


def _credit_summary(workspace_id: str) -> dict[str, int]:
    summary = live_credit_summary(workspace_id)
    assert summary is not None
    return summary


@pytest.fixture
def stripe_settings() -> Settings:
    return Settings(
        environment="test",
        stripe_secret_key="sk_test_dummy",  # noqa: S106 - fixture key.
    )


@pytest.fixture
def configured_workspace(stripe_settings: Settings) -> str:
    """Workspace with $10 credit, payment method on file, and auto-refill
    set to fire when balance < $5 with a $20 top-up."""
    user = STORE.ensure_user("alice@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    STORE.update_auto_refill_settings(
        workspace.id,
        enabled=True,
        threshold_microdollars=5_000_000,
        amount_microdollars=20_000_000,
    )
    STORE.set_stripe_customer(
        workspace.id,
        customer_id="cus_test_123",
        payment_method_id="pm_test_456",
    )
    return workspace.id


def test_auto_refill_skips_when_disabled(stripe_settings: Settings) -> None:
    user = STORE.ensure_user("disabled@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    outcome = maybe_charge_after_settle(workspace.id, settings=stripe_settings)
    assert outcome == AutoRefillOutcome(fired=False, reason="disabled")


def test_account_closure_stops_refill_even_with_a_stale_enabled_account(
    configured_workspace: str, stripe_settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.storage import InMemoryStore

    workspace = STORE.get_workspace(configured_workspace)
    reservation = STORE.reserve(configured_workspace, "close-key", 9_000_000)
    STORE.settle(reservation.id, 9_000_000)
    stale_account = copy.deepcopy(STORE.get_credit_account(configured_workspace))
    assert stale_account.auto_refill_enabled
    STORE.close_user_account(workspace.owner_user_id)
    monkeypatch.setattr(InMemoryStore, "get_credit_account", lambda self, wid: stale_account)
    with patch("stripe.PaymentIntent.create") as create:
        outcome = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert outcome == AutoRefillOutcome(fired=False, reason="account_closed")
    create.assert_not_called()


def test_auto_refill_skips_when_above_threshold(
    configured_workspace: str, stripe_settings: Settings
) -> None:
    # Default trial is $10 (above the $5 threshold) so no charge.
    outcome = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert outcome.fired is False
    assert outcome.reason == "above_threshold"


def test_auto_refill_skips_when_exactly_at_threshold(
    configured_workspace: str, stripe_settings: Settings
) -> None:
    # The UI promise is "when balance drops below", not "at or below".
    # $10 trial - $5 settled usage = $5 available, exactly the threshold.
    reservation = STORE.reserve(configured_workspace, "fake-key-hash", 5_000_000)
    STORE.settle(reservation.id, 5_000_000)

    with patch("stripe.PaymentIntent.create") as create:
        outcome = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)

    assert outcome.fired is False
    assert outcome.reason == "above_threshold"
    create.assert_not_called()


def test_auto_refill_skips_reported_fifteen_dollar_balance_against_ten_dollar_threshold(
    stripe_settings: Settings,
) -> None:
    user = STORE.ensure_user("fifteen-above-threshold@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    STORE.credit_workspace_once(workspace.id, 5_000_000, "manual-extra-five")
    STORE.set_stripe_customer(
        workspace.id,
        customer_id="cus_reported",
        payment_method_id="pm_reported",
    )
    STORE.update_auto_refill_settings(
        workspace.id,
        enabled=True,
        threshold_microdollars=10_000_000,
        amount_microdollars=25_000_000,
    )

    with patch("stripe.PaymentIntent.create") as create:
        outcome = maybe_charge_after_settle(workspace.id, settings=stripe_settings)

    assert outcome.fired is False
    assert outcome.reason == "above_threshold"
    create.assert_not_called()


def test_auto_refill_skips_without_payment_method(stripe_settings: Settings) -> None:
    user = STORE.ensure_user("nopayment@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    STORE.update_auto_refill_settings(
        workspace.id,
        enabled=True,
        threshold_microdollars=5_000_000,
        amount_microdollars=20_000_000,
    )
    # Drain credits below threshold but never set a payment method.
    STORE.reserve(workspace.id, "fake-key-hash", 8_000_000)
    outcome = maybe_charge_after_settle(workspace.id, settings=stripe_settings)
    assert outcome.fired is False
    assert outcome.reason == "no_payment_method"


def test_auto_refill_fires_below_threshold(
    configured_workspace: str, stripe_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="trusted_router.services.auto_refill")
    # Drain credits to $1 (below $5 threshold).
    reservation = STORE.reserve(configured_workspace, "fake-key-hash", 9_000_000)
    STORE.settle(reservation.id, 9_000_000)

    fake_intent = MagicMock(id="pi_test_abc")
    with patch("stripe.PaymentIntent.create", return_value=fake_intent) as create:
        outcome = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert outcome.fired is True
    assert outcome.reason == "charged"
    assert outcome.payment_intent_id == "pi_test_abc"
    assert (
        f"auto_refill.charged workspace={configured_workspace} payment_intent=pi_test_abc"
        in caplog.messages
    )
    create.assert_called_once()
    kwargs = create.call_args.kwargs
    # The user receives $20.00 in credits. The card charge separately
    # includes 1.5x the grossed-up fee, rounded up to cents.
    assert kwargs["amount"] == 2137
    assert kwargs["currency"] == "usd"
    assert kwargs["customer"] == "cus_test_123"
    assert kwargs["payment_method"] == "pm_test_456"
    assert kwargs["off_session"] is True
    assert kwargs["confirm"] is True
    # Stripe refuses a saved bank account or wallet instead of debiting it.
    assert kwargs["payment_method_types"] == ["card", "link"]
    assert kwargs["metadata"]["workspace_id"] == configured_workspace
    workspace = STORE.get_workspace(configured_workspace)
    assert workspace is not None
    assert kwargs["metadata"]["initiating_user_id"] == workspace.owner_user_id
    assert kwargs["metadata"]["auto_refill"] == "true"
    assert kwargs["metadata"]["amount_microdollars"] == "20000000"
    assert kwargs["metadata"]["processing_fee_cents"] == "137"
    assert kwargs["metadata"]["charge_amount_cents"] == "2137"
    assert kwargs["metadata"]["fee_multiplier_basis_points"] == "15000"
    assert kwargs["amount_details"]["line_items"] == [
        {
            "product_name": "TrustedRouter credits",
            "quantity": 1,
            "unit_cost": 2000,
        },
        {
            "product_name": "Payment processing fee",
            "quantity": 1,
            "unit_cost": 137,
        },
    ]
    assert "auto-refill" in kwargs.get("idempotency_key", "")

    # Status should be pending until the webhook lands.
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None
    assert account.last_auto_refill_status == "pending"


def test_small_auto_refill_applies_card_fee_floor(stripe_settings: Settings) -> None:
    user = STORE.ensure_user("small-refill@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    STORE.set_stripe_customer(
        workspace.id,
        customer_id="cus_small",
        payment_method_id="pm_small",
    )
    STORE.update_auto_refill_settings(
        workspace.id,
        enabled=True,
        threshold_microdollars=2_000_000,
        amount_microdollars=3_000_000,
    )
    STORE.settle(STORE.reserve(workspace.id, "small-key", 9_000_000).id, 9_000_000)

    fake_intent = MagicMock(id="pi_small")
    with patch("stripe.PaymentIntent.create", return_value=fake_intent) as create:
        outcome = maybe_charge_after_settle(workspace.id, settings=stripe_settings)

    assert outcome.fired is True
    kwargs = create.call_args.kwargs
    assert kwargs["amount"] == 420
    assert kwargs["metadata"]["processing_fee_cents"] == "120"
    assert kwargs["metadata"]["fee_minimum_cents"] == "80"


def test_auto_refill_records_card_error(
    configured_workspace: str, stripe_settings: Settings
) -> None:
    import stripe

    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)

    error = stripe.CardError(
        message="Card declined",
        param="payment_method",
        code="card_declined",
    )
    with patch("stripe.PaymentIntent.create", side_effect=error):
        outcome = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert outcome.fired is False
    assert outcome.reason.startswith("stripe_error:")
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None
    assert account.last_auto_refill_status == "failed:card_declined"


def test_auto_refill_rate_limits_recent_failures(
    configured_workspace: str, stripe_settings: Settings
) -> None:
    import stripe

    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    error = stripe.CardError(message="Decline", param="pm", code="card_declined")
    with patch("stripe.PaymentIntent.create", side_effect=error):
        # First call records the failure.
        first = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
        assert first.reason.startswith("stripe_error:")
        # Immediate retry should be rate-limited (no second call to Stripe).
        second = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert second.fired is False
    assert second.reason == "rate_limited"



class _SteppedClock:
    """Each step moves the refill clock past the five-minute retry wait."""

    def __init__(self) -> None:
        import datetime as dt

        self._dt = dt
        self.offset = dt.timedelta(0)

    def step(self) -> None:
        self.offset += self._dt.timedelta(minutes=6)

    def __call__(self) -> Any:
        return self._dt.datetime.now(self._dt.UTC) + self.offset


def _decline_until_blocked(workspace_id: str, settings: Settings, clock: _SteppedClock) -> MagicMock:
    import stripe

    from trusted_router.refill_claim import MAX_CONSECUTIVE_DECLINES

    error = stripe.CardError(message="Decline", param="pm", code="card_declined")
    create = MagicMock(side_effect=error)
    with patch("stripe.PaymentIntent.create", create):
        for attempt in range(MAX_CONSECUTIVE_DECLINES):
            if attempt:
                clock.step()
            outcome = maybe_charge_after_settle(workspace_id, settings=settings)
            assert outcome.reason == "stripe_error:card_declined"
    # The clock stays at the last decline, inside its five-minute wait.
    return create


@pytest.fixture
def stepped_clock() -> Iterator[_SteppedClock]:
    clock = _SteppedClock()
    with (
        patch("trusted_router.services.auto_refill.refill_now", clock),
        patch("trusted_router.storage.refill_now", clock),
        # Outcomes are stamped on the same clock the five-minute wait reads.
        patch("trusted_router.storage.iso_now", lambda: clock().isoformat().replace("+00:00", "Z")),
    ):
        yield clock


def test_auto_refill_stops_after_consecutive_declines(
    configured_workspace: str, stripe_settings: Settings, stepped_clock: _SteppedClock
) -> None:
    from trusted_router.refill_claim import MAX_CONSECUTIVE_DECLINES

    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    create = _decline_until_blocked(configured_workspace, stripe_settings, stepped_clock)
    assert create.call_count == MAX_CONSECUTIVE_DECLINES
    with patch("stripe.PaymentIntent.create", create):
        for _ in range(3):
            blocked = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
            assert blocked == AutoRefillOutcome(fired=False, reason="declined_until_new_card")
            assert blocked.retryable is False
            stepped_clock.step()
    assert create.call_count == MAX_CONSECUTIVE_DECLINES
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None
    assert account.auto_refill_consecutive_declines == MAX_CONSECUTIVE_DECLINES
    assert account.last_auto_refill_status == "failed:card_declined"


def test_new_card_resumes_auto_refill_after_declines(
    configured_workspace: str, stripe_settings: Settings, stepped_clock: _SteppedClock
) -> None:
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    _decline_until_blocked(configured_workspace, stripe_settings, stepped_clock)
    # The same card saved again does not reset the count.
    STORE.set_stripe_customer(
        configured_workspace, customer_id="cus_test_123", payment_method_id="pm_test_456", reset_declines="now"
    )
    still = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert still.reason == "declined_until_new_card"
    STORE.set_stripe_customer(
        configured_workspace, customer_id="cus_test_123", payment_method_id="pm_test_new", reset_declines="now"
    )
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None
    assert account.auto_refill_consecutive_declines == 0
    intent = MagicMock(id="pi_after_new_card")
    with patch("stripe.PaymentIntent.create", return_value=intent) as create:
        resumed = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert resumed.fired is True
    assert create.call_args.kwargs["payment_method"] == "pm_test_new"


def test_turning_auto_refill_back_on_resumes_after_declines(
    configured_workspace: str, stripe_settings: Settings, stepped_clock: _SteppedClock
) -> None:
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    _decline_until_blocked(configured_workspace, stripe_settings, stepped_clock)
    settings_args = {"threshold_microdollars": 5_000_000, "amount_microdollars": 20_000_000}
    # Re-saving while still on keeps the stop; off then on lifts it.
    STORE.update_auto_refill_settings(configured_workspace, enabled=True, **settings_args)
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None and account.auto_refill_consecutive_declines == 3
    STORE.update_auto_refill_settings(configured_workspace, enabled=False, **settings_args)
    STORE.update_auto_refill_settings(configured_workspace, enabled=True, **settings_args)
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None and account.auto_refill_consecutive_declines == 0


def test_only_fenced_failures_of_the_saved_card_count() -> None:
    from trusted_router.refill_claim import RefillClaim, record_result
    from trusted_router.storage_models import CreditAccount

    stamp = "2026-12-21T00:00:00+00:00"
    account = CreditAccount(workspace_id="w", stripe_payment_method_id="pm_b", auto_refill_consecutive_declines=2)
    # An unkeyed legacy failure (may be delivered more than once) is recorded but not counted.
    changed, _ = record_result(account, None, key=None, status="failed:card_declined", stamp=stamp)
    assert changed and account.auto_refill_consecutive_declines == 2
    # A charge sent on the previous card says nothing about the card on file now.
    old_card = RefillClaim("k-old", "h", stamp, stamp, payment_method_id="pm_a")
    changed, _ = record_result(account, old_card, key="k-old", status="failed:card_declined", stamp=stamp)
    assert changed and account.auto_refill_consecutive_declines == 2
    # A claim written before the card was recorded on it never counts.
    legacy = RefillClaim("k-legacy", "h", stamp, stamp)
    record_result(account, legacy, key="k-legacy", status="failed:card_declined", stamp=stamp)
    assert account.auto_refill_consecutive_declines == 2
    # The saved card's own failure counts, once, whichever delivery comes second.
    claim = RefillClaim("k1", "h", stamp, stamp, payment_method_id="pm_b")
    changed, claim_after = record_result(account, claim, key="k1", status="failed:card_declined", stamp=stamp)
    assert changed and account.auto_refill_consecutive_declines == 3
    changed, _ = record_result(account, claim_after, key="k1", status="failed:card_declined", stamp=stamp)
    assert not changed and account.auto_refill_consecutive_declines == 3
    # A success resets the count.
    ok = RefillClaim("k2", "h", stamp, stamp, payment_method_id="pm_b")
    record_result(account, ok, key="k2", status="pending", stamp=stamp)
    assert account.auto_refill_consecutive_declines == 3
    changed, _ = record_result(account, replace(ok, state="accepted"), key="k2", status="succeeded", stamp=stamp)
    assert changed and account.auto_refill_consecutive_declines == 0


def test_a_success_webhook_card_does_not_lift_the_stop(
    configured_workspace: str, stripe_settings: Settings, stepped_clock: _SteppedClock
) -> None:
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    _decline_until_blocked(configured_workspace, stripe_settings, stepped_clock)
    # The auto-refill success webhook saves a card without reset_declines: a
    # replayed old success must not lift the stop.
    STORE.set_stripe_customer(configured_workspace, customer_id="cus_test_123", payment_method_id="pm_replayed")
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None and account.auto_refill_consecutive_declines == 3


def test_payment_intent_succeeded_webhook_credits_workspace(
    configured_workspace: str,
) -> None:
    # Local-mode webhook (no signing secret) so we can hand-craft an event.
    # Explicit None overrides whatever the local keys file has so the
    # webhook handler skips the construct_event signature check.
    settings = Settings(environment="local", stripe_webhook_secret=None)
    app = create_app(settings, init_observability=False, configure_store_arg=False)
    client_iter: Iterator[TestClient]
    with TestClient(app) as client:
        client_iter = iter([client])
        # Fire the payment_intent.succeeded webhook for our workspace.
        event: dict[str, Any] = {
            "id": "evt_test_pi_succeeded",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": "pi_test_xyz",
                    "currency": "usd",
                    "amount": 2000,
                    "customer": "cus_test_123",
                    "payment_method": "pm_test_456",
                    "metadata": {
                        "workspace_id": configured_workspace,
                        "auto_refill": "true",
                        "amount_microdollars": "20000000",
                    },
                }
            },
        }
        before_credits = _credit_summary(configured_workspace)["total_credits"]
        resp = client.post("/internal/stripe/webhook", json=event)
        next(client_iter)  # silence unused-iter warning.
    assert resp.status_code == 200
    assert resp.json()["data"]["credited"] is True
    assert resp.json()["data"]["auto_refill"] is True

    after = STORE.get_credit_account(configured_workspace)
    assert after is not None
    assert _credit_summary(configured_workspace)["total_credits"] == before_credits + 20_000_000
    assert after.last_auto_refill_status == "succeeded"


def test_payment_intent_failed_webhook_records_failure(
    configured_workspace: str,
) -> None:
    # Explicit None overrides whatever the local keys file has so the
    # webhook handler skips the construct_event signature check.
    settings = Settings(environment="local", stripe_webhook_secret=None)
    app = create_app(settings, init_observability=False, configure_store_arg=False)
    with TestClient(app) as client:
        event = {
            "id": "evt_test_pi_failed",
            "type": "payment_intent.payment_failed",
            "data": {
                "object": {
                    "id": "pi_test_failed",
                    "metadata": {
                        "workspace_id": configured_workspace,
                        "auto_refill": "true",
                    },
                    "last_payment_error": {"code": "card_declined"},
                }
            },
        }
        resp = client.post("/internal/stripe/webhook", json=event)
    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["auto_refill_failed"] is True
    assert body["code"] == "card_declined"

    account = STORE.get_credit_account(configured_workspace)
    assert account is not None
    assert account.last_auto_refill_status == "failed:card_declined"


def test_console_credits_save_auto_refill_persists_settings() -> None:
    # Explicit None overrides whatever the local keys file has so the
    # webhook handler skips the construct_event signature check.
    settings = Settings(environment="local", stripe_webhook_secret=None)
    app = create_app(settings, init_observability=False, configure_store_arg=False)
    with TestClient(app) as client:
        user = STORE.ensure_user("console@example.com")
        workspace = STORE.list_workspaces_for_user(user.id)[0]
        STORE.set_stripe_customer(
            workspace.id,
            customer_id="cus_console",
            payment_method_id="pm_console",
        )
        raw_token, _ = STORE.create_auth_session(
            user_id=user.id,
            provider="google",
            label="console@example.com",
            ttl_seconds=3600,
            state="active",
        )
        client.cookies.set("tr_session", raw_token)
        resp = client.post(
            "/console/credits/auto-refill",
            headers={"Origin": "http://testserver"},
            data={"enabled": "1", "threshold": "10", "amount": "30"},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/console/credits?saved=1"
    account = STORE.get_credit_account(workspace.id)
    assert account is not None
    assert account.auto_refill_enabled is True
    assert account.auto_refill_threshold_microdollars == 10_000_000
    assert account.auto_refill_amount_microdollars == 30_000_000


@pytest.mark.parametrize(
    "threshold,amount", [(20_000_000, 20_000_000), (500_000_000, 5_000_000)], ids=["equal", "above"],
)
def test_auto_refill_never_charges_a_saved_threshold_at_or_above_its_amount(
    configured_workspace: str, stripe_settings: Settings, threshold: int, amount: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A configuration saved before the rule (the store refuses it now) must
    not charge again after every small settle."""
    account = STORE.credits[configured_workspace]  # bypass the store's check, as old data does
    account.auto_refill_threshold_microdollars = threshold
    account.auto_refill_amount_microdollars = amount
    STORE.settle(STORE.reserve(configured_workspace, "fake-key-hash", 9_000_000).id, 9_000_000)

    with patch("stripe.PaymentIntent.create", return_value=MagicMock(id="pi_never")) as create:
        for _ in range(3):
            outcome = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
            assert outcome == AutoRefillOutcome(fired=False, reason="threshold_not_below_amount")
    create.assert_not_called()
    assert "auto_refill.threshold_not_below_amount" in caplog.text
    # Control: once the owner fixes it, the same balance charges.
    account.auto_refill_threshold_microdollars = amount - 1_000_000
    with patch("stripe.PaymentIntent.create", return_value=MagicMock(id="pi_fixed")) as create:
        assert maybe_charge_after_settle(configured_workspace, settings=stripe_settings).fired is True
    create.assert_called_once()


def test_a_saved_threshold_at_or_above_its_amount_is_quiet_while_above_threshold(
    configured_workspace: str, stripe_settings: Settings, caplog: pytest.LogCaptureFixture,
) -> None:
    """The skip-and-warn is where a charge would otherwise go out: a workspace
    above its threshold settles without a warning each time."""
    account = STORE.credits[configured_workspace]  # bypass the store's check, as old data does
    account.auto_refill_threshold_microdollars = 9_000_000
    account.auto_refill_amount_microdollars = 5_000_000
    # $10 available, threshold $9: above it, so nothing would charge.
    with patch("stripe.PaymentIntent.create") as create:
        for _ in range(3):
            outcome = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
            assert outcome == AutoRefillOutcome(fired=False, reason="above_threshold")
    create.assert_not_called()
    assert "auto_refill.threshold_not_below_amount" not in caplog.text
    # Below it, the skip applies and is logged once per attempt.
    STORE.settle(STORE.reserve(configured_workspace, "fake-key-hash", 2_000_000).id, 2_000_000)
    with patch("stripe.PaymentIntent.create") as create:
        outcome = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert outcome == AutoRefillOutcome(fired=False, reason="threshold_not_below_amount")
    create.assert_not_called()
    assert caplog.text.count("auto_refill.threshold_not_below_amount") == 1


def test_auto_refill_exits_band_after_successful_credit(
    configured_workspace: str, stripe_settings: Settings
) -> None:
    """The infinite-loop guard. Drain below threshold → fire → webhook
    credits → next maybe_charge_after_settle must NOT fire because
    available is now above threshold. If this regresses we'd burn cards
    in a tight loop."""
    # Drain to $1 (below the $5 threshold, fires a $20 refill).
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)

    fake_intent = MagicMock(id="pi_band_1")
    with patch("stripe.PaymentIntent.create", return_value=fake_intent) as create:
        first = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert first.fired is True
    create.assert_called_once()

    # Webhook lands → credit the workspace by the refill amount.
    settings_local = Settings(environment="local", stripe_webhook_secret=None)
    app = create_app(settings_local, init_observability=False, configure_store_arg=False)
    with TestClient(app) as client:
        client.post(
            "/internal/stripe/webhook",
            json={
                "id": "evt_band_succeeded",
                "type": "payment_intent.succeeded",
                "data": {
                    "object": {
                        "id": "pi_band_1",
                        "currency": "usd",
                        "metadata": {
                            "workspace_id": configured_workspace,
                            "auto_refill": "true",
                            "amount_microdollars": "20000000",
                            "refill_attempt_key": create.call_args.kwargs["idempotency_key"],
                        },
                    }
                },
            },
        )

    account = STORE.get_credit_account(configured_workspace)
    assert account is not None
    assert account.last_auto_refill_status == "succeeded"
    available = _credit_summary(configured_workspace)["available"]
    # $1 + $20 refill = $21, well above $5 threshold.
    assert available > account.auto_refill_threshold_microdollars

    # Next settle (small additional usage) should NOT fire another charge.
    STORE.settle(STORE.reserve(configured_workspace, "k", 100_000).id, 100_000)
    with patch("stripe.PaymentIntent.create", return_value=fake_intent) as create:
        second = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert second.fired is False
    assert second.reason == "above_threshold"
    create.assert_not_called()

    # A later, genuine threshold crossing is not suppressed by the old claim.
    STORE.settle(STORE.reserve(configured_workspace, "k", 18_000_000).id, 18_000_000)
    with patch("stripe.PaymentIntent.create", return_value=MagicMock(id="pi_band_2")) as later:
        assert maybe_charge_after_settle(configured_workspace, settings=stripe_settings).fired
    later.assert_called_once()


def test_auto_refill_pending_payment_intent_blocks_duplicate_charge(
    configured_workspace: str, stripe_settings: Settings
) -> None:
    """Once an auto-refill PaymentIntent is created, do not create a second
    one while the first is waiting for the Stripe webhook to credit the
    workspace. This is the high-value double-charge guard."""
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)

    fake_intent = MagicMock(id="pi_idem")
    with patch("stripe.PaymentIntent.create", return_value=fake_intent) as create:
        first = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
        second = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert first.fired is True
    assert second.fired is False
    assert second.reason == "pending"
    create.assert_called_once()


def test_lost_stripe_response_preserves_the_claim(
    configured_workspace: str, stripe_settings: Settings,
) -> None:
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    with patch("stripe.PaymentIntent.create", side_effect=TimeoutError) as create:
        first = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
        second = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert first.reason == "stripe_error:TimeoutError" and first.retryable
    assert second.reason == "pending"
    create.assert_called_once()


def test_distinct_overlapping_settlements_send_one_refill(
    configured_workspace: str, stripe_settings: Settings,
) -> None:
    reservations = [STORE.reserve(configured_workspace, "k", 4_500_000) for _ in range(2)]
    for reservation in reservations:
        STORE.settle(reservation.id, 4_500_000)
    entered, release = Event(), Event()

    def create(**params: Any) -> MagicMock:
        entered.set()
        assert release.wait(HOLD)
        return MagicMock(id="pi_once")

    def run(key: str) -> AutoRefillOutcome:
        return maybe_charge_after_settle(
            configured_workspace, settings=stripe_settings, idempotency_key=key,
        )

    with patch("stripe.PaymentIntent.create", side_effect=create) as stripe_create:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(run, reservations[0].id)
            try:
                assert entered.wait(HANG)
                assert run(reservations[1].id).reason == "pending"
            finally:
                release.set()
            assert first.result(timeout=HANG).fired
        stripe_create.assert_called_once()


def test_console_credits_refuses_to_enable_without_payment_method() -> None:
    # Explicit None overrides whatever the local keys file has so the
    # webhook handler skips the construct_event signature check.
    settings = Settings(environment="local", stripe_webhook_secret=None)
    app = create_app(settings, init_observability=False, configure_store_arg=False)
    with TestClient(app) as client:
        user = STORE.ensure_user("nocard@example.com")
        workspace = STORE.list_workspaces_for_user(user.id)[0]
        # No payment method set.
        raw_token, _ = STORE.create_auth_session(
            user_id=user.id,
            provider="google",
            label="nocard@example.com",
            ttl_seconds=3600,
            state="active",
        )
        client.cookies.set("tr_session", raw_token)
        resp = client.post(
            "/console/credits/auto-refill",
            headers={"Origin": "http://testserver"},
            data={"enabled": "1", "threshold": "10", "amount": "30"},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("?error=no_payment_method")
    account = STORE.get_credit_account(workspace.id)
    assert account is not None
    assert account.auto_refill_enabled is False


def _capture_reconcile_alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    """Fresh per-workspace throttle; collect (message, fingerprint) alerts."""
    from collections import OrderedDict

    import trusted_router.services.auto_refill as auto_refill_mod

    monkeypatch.setattr(auto_refill_mod, "_reconcile_alerted", OrderedDict())
    alerts: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        auto_refill_mod, "ops_alert", lambda message, **kwargs: alerts.append((message, kwargs["fingerprint"])),
    )
    return alerts


def _check_again_after(
    monkeypatch: pytest.MonkeyPatch, configured_workspace: str, stripe_settings: Settings, *, minutes: int,
) -> tuple[AutoRefillOutcome, list[tuple[str, list[str]]]]:
    """Charge once (Stripe accepts, no webhook yet), then check again
    `minutes` later; return the second outcome and the alerts raised."""
    from datetime import UTC, datetime, timedelta

    import trusted_router.services.auto_refill as auto_refill_mod
    import trusted_router.storage as storage_mod

    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    alerts = _capture_reconcile_alerts(monkeypatch)
    with patch("stripe.PaymentIntent.create", return_value=MagicMock(id="pi_accepted")):
        first = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    assert first.fired is True
    later = datetime.now(UTC) + timedelta(minutes=minutes)
    monkeypatch.setattr(storage_mod, "refill_now", lambda: later)
    monkeypatch.setattr(auto_refill_mod, "refill_now", lambda: later)
    with patch("stripe.PaymentIntent.create") as create:
        second = maybe_charge_after_settle(configured_workspace, settings=stripe_settings)
    create.assert_not_called()
    return second, alerts


def test_an_accepted_charge_with_no_webhook_after_half_an_hour_alerts_for_reconciliation(
    monkeypatch: pytest.MonkeyPatch, configured_workspace: str, stripe_settings: Settings,
) -> None:
    second, alerts = _check_again_after(monkeypatch, configured_workspace, stripe_settings, minutes=31)

    assert second.reason == "reconcile_required" and second.retryable
    assert [(m.split(" workspace_id=")[0], f) for m, f in alerts] == [
        ("ALERT auto-refill reconcile required", ["auto-refill", "reconcile", configured_workspace]),
    ]


def test_an_accepted_charge_waiting_for_its_webhook_does_not_alert(
    monkeypatch: pytest.MonkeyPatch, configured_workspace: str, stripe_settings: Settings,
) -> None:
    second, alerts = _check_again_after(monkeypatch, configured_workspace, stripe_settings, minutes=10)

    assert second.reason == "pending"
    assert alerts == []


@pytest.mark.parametrize("status", ["pending", "failed:card_error"])
def test_an_unreadable_last_refill_time_alerts_for_reconciliation(
    monkeypatch: pytest.MonkeyPatch, configured_workspace: str, stripe_settings: Settings, status: str,
) -> None:
    from dataclasses import replace

    alerts = _capture_reconcile_alerts(monkeypatch)
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None
    STORE.credits[configured_workspace] = replace(
        account, last_auto_refill_status=status, last_auto_refill_at="not-a-time",
    )

    with patch("stripe.PaymentIntent.create") as create:
        outcome = maybe_charge_after_settle(
            configured_workspace, settings=stripe_settings,
            idempotency_key="auto-refill-settlement:gwa-trigger",
        )

    create.assert_not_called()
    assert outcome.reason == "reconcile_required" and outcome.retryable
    assert len(alerts) == 1
    assert f"workspace_id={configured_workspace} trigger_authorization_id=gwa-trigger;" in alerts[0][0]


def test_reconcile_alert_is_sent_once_per_workspace_per_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    import trusted_router.services.auto_refill as auto_refill_mod

    alerts = _capture_reconcile_alerts(monkeypatch)
    now = [1000.0]
    for _ in range(60):
        auto_refill_mod.alert_reconcile_required("ws-burst-a", idempotency_key=None, clock=lambda: now[0])
    auto_refill_mod.alert_reconcile_required("ws-burst-b", idempotency_key=None, clock=lambda: now[0])
    now[0] += auto_refill_mod.RECONCILE_ALERT_INTERVAL_SECONDS
    auto_refill_mod.alert_reconcile_required("ws-burst-a", idempotency_key=None, clock=lambda: now[0])

    assert [fingerprint[-1] for _message, fingerprint in alerts] == ["ws-burst-a", "ws-burst-b", "ws-burst-a"]
    assert "trigger_authorization_id=none;" in alerts[0][0]


def _post_stripe_event(event: dict[str, Any], *, stripe_secret_key: str | None = None) -> Any:
    settings = Settings(environment="local", stripe_webhook_secret=None, stripe_secret_key=stripe_secret_key)
    app = create_app(settings, init_observability=False, configure_store_arg=False)
    with TestClient(app) as client:
        resp = client.post("/internal/stripe/webhook", json=event)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _setup_event(workspace_id: str, payment_method: str, created: int) -> dict[str, Any]:
    return {
        "id": f"evt_setup_{payment_method}_{created}",
        "type": "setup_intent.succeeded",
        "created": created,
        "data": {
            "object": {
                "id": f"seti_{payment_method}_{created}",
                "customer": "cus_test_123",
                "payment_method": payment_method,
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }


def test_setup_webhook_for_a_new_card_lifts_the_stop(
    configured_workspace: str, stripe_settings: Settings, stepped_clock: _SteppedClock
) -> None:
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    _decline_until_blocked(configured_workspace, stripe_settings, stepped_clock)
    # Saving the same card again is not a new card: the stop stays.
    _post_stripe_event(_setup_event(configured_workspace, "pm_test_456", 1))
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None and account.auto_refill_consecutive_declines == 3
    # The owner saves a different card: charges resume, on that card.
    _post_stripe_event(_setup_event(configured_workspace, "pm_fresh", 2))
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None
    assert account.stripe_payment_method_id == "pm_fresh"
    assert account.auto_refill_consecutive_declines == 0
    with patch("stripe.PaymentIntent.create", return_value=MagicMock(id="pi_fresh")) as create:
        assert maybe_charge_after_settle(configured_workspace, settings=stripe_settings).fired is True
    assert create.call_args.kwargs["payment_method"] == "pm_fresh"


def test_a_late_auto_refill_success_keeps_the_owners_current_card(configured_workspace: str) -> None:
    STORE.set_stripe_customer(
        configured_workspace, customer_id="cus_test_123", payment_method_id="pm_current", reset_declines="now"
    )
    data = _post_stripe_event({
        "id": "evt_late_success",
        "type": "payment_intent.succeeded",
        "data": {
            "object": {
                "id": "pi_late",
                "currency": "usd",
                "amount": 2000,
                "customer": "cus_test_123",
                "payment_method": "pm_older",
                "metadata": {
                    "workspace_id": configured_workspace,
                    "auto_refill": "true",
                    "amount_microdollars": "20000000",
                },
            }
        },
    })
    assert data["auto_refill"] is True
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None and account.stripe_payment_method_id == "pm_current"


def test_a_new_card_charges_at_once_even_within_the_wait(
    configured_workspace: str, stripe_settings: Settings, stepped_clock: _SteppedClock
) -> None:
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    _decline_until_blocked(configured_workspace, stripe_settings, stepped_clock)
    # No new settle will come (the balance is spent), and the last decline may
    # be under five minutes old: the card-save webhook itself runs the check.
    with (
        patch("trusted_router.routes.internal.webhook._auto_refill_ineligible_method_type", return_value=None),
        patch("stripe.PaymentIntent.create", return_value=MagicMock(id="pi_new_card")) as create,
    ):
        _post_stripe_event(
            _setup_event(configured_workspace, "pm_fixed", 3),
            stripe_secret_key="sk_test_dummy",  # noqa: S106 - fixture key.
        )
    assert create.call_count == 1
    assert create.call_args.kwargs["payment_method"] == "pm_fixed"
    account = STORE.get_credit_account(configured_workspace)
    assert account is not None and account.last_auto_refill_status == "pending"


def test_turning_auto_refill_back_on_in_the_console_charges_at_once(
    configured_workspace: str, stripe_settings: Settings, stepped_clock: _SteppedClock
) -> None:
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    _decline_until_blocked(configured_workspace, stripe_settings, stepped_clock)
    settings = Settings(environment="local", stripe_secret_key="sk_test_dummy")  # noqa: S106 - fixture key.
    app = create_app(settings, init_observability=False, configure_store_arg=False)
    user = STORE.ensure_user("alice@example.com")
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id, provider="google", label="alice@example.com", ttl_seconds=3600, state="active",
    )
    form = {"threshold": "10", "amount": "20"}
    with TestClient(app) as client, patch(
        "stripe.PaymentIntent.create", return_value=MagicMock(id="pi_retry")
    ) as create:
        client.cookies.set("tr_session", raw_token)
        # Saving while it stays on runs no check: the stop holds.
        assert client.post("/console/credits/auto-refill", headers={"Origin": "http://testserver"}, data={**form, "enabled": "1"},
                           follow_redirects=False).status_code == 303
        assert create.call_count == 0
        client.post("/console/credits/auto-refill", headers={"Origin": "http://testserver"}, data=form, follow_redirects=False)
        assert create.call_count == 0
        # Off, then on: the stop lifts and the check runs at once, inside the
        # five-minute wait after the last decline.
        client.post("/console/credits/auto-refill", headers={"Origin": "http://testserver"}, data={**form, "enabled": "1"}, follow_redirects=False)
    assert create.call_count == 1


def test_a_purchase_lifts_the_stop_but_keeps_the_wait(
    configured_workspace: str, stripe_settings: Settings, stepped_clock: _SteppedClock
) -> None:
    STORE.settle(STORE.reserve(configured_workspace, "k", 9_000_000).id, 9_000_000)
    _decline_until_blocked(configured_workspace, stripe_settings, stepped_clock)
    # A purchase saved a new card: the count resets, but a check racing the
    # purchase's own credit inside the wait must not charge again.
    STORE.set_stripe_customer(
        configured_workspace, customer_id="cus_test_123", payment_method_id="pm_bought", reset_declines="keep_wait"
    )
    with patch("stripe.PaymentIntent.create") as create:
        assert maybe_charge_after_settle(configured_workspace, settings=stripe_settings).reason == "rate_limited"
        stepped_clock.step()
        create.return_value = MagicMock(id="pi_after_wait")
        assert maybe_charge_after_settle(configured_workspace, settings=stripe_settings).fired is True
    assert create.call_args.kwargs["payment_method"] == "pm_bought"



def test_a_redelivered_card_save_does_not_charge_twice(
    configured_workspace: str, stripe_settings: Settings, stepped_clock: _SteppedClock
) -> None:
    # A refill that does not lift the balance above the threshold: any second
    # check would charge again, so only the event key stops a redelivery.
    STORE.settle(STORE.reserve(configured_workspace, "k", 10_000_000).id, 10_000_000)
    STORE.update_auto_refill_settings(
        configured_workspace, enabled=True, threshold_microdollars=10_000_000, amount_microdollars=11_000_000
    )
    event = _setup_event(configured_workspace, "pm_saved", 1)
    with (
        patch("trusted_router.routes.internal.webhook._auto_refill_ineligible_method_type", return_value=None),
        patch("stripe.PaymentIntent.create", return_value=MagicMock(id="pi_first")) as create,
    ):
        _post_stripe_event(event, stripe_secret_key="sk_test_dummy")  # noqa: S106 - fixture key.
        assert create.call_count == 1
        STORE.record_auto_refill_outcome(
            configured_workspace, status="succeeded", attempt_key=create.call_args.kwargs["idempotency_key"]
        )
        stepped_clock.step()
        _post_stripe_event(event, stripe_secret_key="sk_test_dummy")  # noqa: S106 - fixture key.
    assert create.call_count == 1



def test_a_redelivered_card_save_after_a_console_charge_does_not_charge(
    configured_workspace: str, stripe_settings: Settings, stepped_clock: _SteppedClock
) -> None:
    from trusted_router.services.auto_refill import maybe_charge_after_settle as check

    STORE.settle(STORE.reserve(configured_workspace, "k", 10_000_000).id, 10_000_000)
    settings_args = {"threshold_microdollars": 10_000_000, "amount_microdollars": 11_000_000}
    STORE.update_auto_refill_settings(configured_workspace, enabled=False, **settings_args)
    event = _setup_event(configured_workspace, "pm_saved", 1)
    with (
        patch("trusted_router.routes.internal.webhook._auto_refill_ineligible_method_type", return_value=None),
        patch("stripe.PaymentIntent.create", return_value=MagicMock(id="pi_console")) as create,
    ):
        _post_stripe_event(event, stripe_secret_key="sk_test_dummy")  # noqa: S106 - fixture key.
        assert create.call_count == 0  # auto-refill is off
        STORE.update_auto_refill_settings(configured_workspace, enabled=True, **settings_args)
        check(configured_workspace, settings=stripe_settings)  # the console's check
        assert create.call_count == 1
        STORE.record_auto_refill_outcome(
            configured_workspace, status="succeeded", attempt_key=create.call_args.kwargs["idempotency_key"]
        )
        stepped_clock.step()
        _post_stripe_event(event, stripe_secret_key="sk_test_dummy")  # noqa: S106 - fixture key.
    assert create.call_count == 1
