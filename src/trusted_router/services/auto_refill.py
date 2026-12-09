"""Auto-refill: when a workspace's available balance drops below the
configured threshold, charge the saved Stripe payment method off-session
and credit the workspace via the existing webhook path.

Trigger surface: `maybe_charge_after_settle(workspace_id)` should be
called after every successful `STORE.settle(...)`, and
`check_after_fast_settle` after a fast-path or async settle. It's a no-op
for workspaces with auto_refill disabled, and a no-op while another refill
is in flight (idempotency-key gated). The available balance counts what the
workspace's open fast-path leases hold as unspent
(typed_balance.refill_available).

The actual credit happens via the `payment_intent.succeeded` webhook on
`/internal/stripe/webhook` — this function only kicks off the charge.
That keeps the credit ledger update behind the same idempotent code
path that one-off Checkout uses.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from trusted_router.config import Settings
from trusted_router.refill_claim import recent_block, refill_now
from trusted_router.services.paused_topup import abuse_paused
from trusted_router.services.stripe_fees import stripe_processing_fee
from trusted_router.storage import STORE
from trusted_router.typed_balance import UnbookedSettle, refill_available

if TYPE_CHECKING:
    from trusted_router.storage_models import GatewayAuthorization

log = logging.getLogger(__name__)

# Auto-refill charges the saved method off-session and books the result like
# an immediate card payment (Link wraps a card). Dynamic ("auto") Checkout can
# also be paid by bank debit, Cash App or Amazon Pay, and Checkout's
# setup_future_usage saves those too. The webhook saves only these types, and
# the off-session charge is restricted to them, so a bank account or wallet is
# never debited by an automatic top-up the customer did not choose.
AUTO_REFILL_PAYMENT_METHOD_TYPES: tuple[str, ...] = ("card", "link")


@dataclass(frozen=True)
class AutoRefillOutcome:
    fired: bool
    # "charged" | "disabled" | "threshold_not_below_amount" | "above_threshold"
    # | "pending" | "rate_limited" | "stripe_error:<code>"
    reason: str
    payment_intent_id: str | None = None
    retryable: bool = False


def settlement_auto_refill_idempotency_key(authorization_id: str) -> str:
    """Return the Stripe identity shared by every path for one settlement."""
    return f"auto-refill-settlement:{authorization_id}"


def settled_without_charge(authorization: GatewayAuthorization) -> bool:
    """Whether a settled authorization ended without a charge: refunded,
    released (recorded as refunded), or reaped at no cost. No refill check
    follows such an end, as none follows today's refund."""
    if not authorization.settled:
        return False
    if authorization.finalization_outcome == "refunded":
        return True
    return authorization.finalization_outcome == "reaped_snapshot" and authorization.finalized_cost_microdollars == 0


# A workspace whose check found auto-refill off (or no account) is not read
# again by check_after_fast_settle for this long. Turning auto-refill on takes
# effect for fast settles within it; turning it off is read by the check
# itself before any charge, so a stale entry can only skip a check.
DISABLED_RECHECK_SECONDS = 60.0
_DISABLED_CAP = 50_000
_disabled_until: dict[str, float] = {}
_checking: set[str] = set()
_checks_lock = threading.Lock()


def check_after_fast_settle(
    authorization_id: str,
    workspace_id: str,
    *,
    settings: Settings,
    reservation_id: str | None = None,
    charge: int = 0,
) -> AutoRefillOutcome | None:
    """The workspace's auto-refill check after a fast-path or async settle,
    run in a payment-owning process once the answer is sent.

    The authorization is read first, so a settle that ended without a charge
    (settled_without_charge) checks nothing, however it was answered. A settle
    not yet booked whose ``reservation_id`` holds credit is counted as booked
    at ``charge`` while that reservation is open (one snapshot), so neither
    its estimate hold nor an overrun misleads the threshold. A leased settle
    names no reservation: its booking moves its charge from the lease's
    holding to usage within a second, and the next settle's check sees it.

    One check per workspace at a time in this process (a concurrent one is
    skipped: the running check or the next settle's sees the balance), and a
    workspace found with auto-refill off is skipped for
    DISABLED_RECHECK_SECONDS. Never raises: a failure is logged and the next
    settle checks again."""
    now = time.monotonic()
    with _checks_lock:
        if _disabled_until.get(workspace_id, 0.0) > now or workspace_id in _checking:
            return None
        _checking.add(workspace_id)
    try:
        authorization = STORE.get_gateway_authorization(authorization_id)
        if authorization is None or settled_without_charge(authorization):
            return None
        unbooked = (
            UnbookedSettle(reservation_id, charge)
            if reservation_id is not None and not authorization.settled
            else None
        )
        outcome = maybe_charge_after_settle(
            workspace_id,
            settings=settings,
            idempotency_key=settlement_auto_refill_idempotency_key(authorization_id),
            unbooked=unbooked,
        )
        if outcome.reason in {"disabled", "no_account"}:
            with _checks_lock:
                if len(_disabled_until) >= _DISABLED_CAP:
                    for stale in [w for w, until in _disabled_until.items() if until <= now]:
                        del _disabled_until[stale]
                if len(_disabled_until) < _DISABLED_CAP:
                    _disabled_until[workspace_id] = time.monotonic() + DISABLED_RECHECK_SECONDS
        return outcome
    except Exception:  # noqa: BLE001 - a background check must not fail the request's task group.
        log.exception("auto_refill.fast_settle_check_failed workspace=%s", workspace_id)
        return None
    finally:
        with _checks_lock:
            _checking.discard(workspace_id)


def maybe_charge_after_settle(
    workspace_id: str,
    *,
    settings: Settings,
    idempotency_key: str | None = None,
    unbooked: UnbookedSettle | None = None,
) -> AutoRefillOutcome:
    """Check the workspace's auto-refill state and fire a charge if due.

    Returns a structured outcome so callers can log without re-deriving
    the decision. Stripe failures are surfaced via `last_auto_refill_status`
    so retries are bounded by the next settle event; a store failure raises
    (check_after_fast_settle and the outbox drain catch it). ``unbooked`` is
    a settle answered before its booking: while its reservation is open its
    booking is counted as done (typed_balance.refill_available)."""
    # Typed-aware: for a typed workspace the authoritative usage/reserved live in
    # the typed table; reading stale JSON here would overstate available and the
    # threshold would never trip → the card never charges (underbill).
    account = STORE.get_credit_account(workspace_id)
    if account is None:
        return AutoRefillOutcome(fired=False, reason="no_account")
    account = replace(account)  # The memory backend returns a live metadata object.
    if not account.auto_refill_enabled:
        return AutoRefillOutcome(fired=False, reason="disabled")
    if account.auto_refill_amount_microdollars <= 0:
        return AutoRefillOutcome(fired=False, reason="disabled")
    # Unclamped (negative for an overdrawn balance): at threshold 0 a floored
    # balance would suppress a refill the overdraw was meant to cover. What
    # open fast-path leases hold is counted as unspent (refill_available).
    available = refill_available(workspace_id, store=STORE, unbooked=unbooked)
    if available is None:
        return AutoRefillOutcome(fired=False, reason="no_account")
    # The product promise is "when balance drops below the threshold".
    # Equal-to-threshold is still not below, so do not charge yet.
    if available >= account.auto_refill_threshold_microdollars:
        return AutoRefillOutcome(fired=False, reason="above_threshold")
    if not account.stripe_customer_id or not account.stripe_payment_method_id:
        return AutoRefillOutcome(fired=False, reason="no_payment_method")
    recent_attempt_reason = recent_block(account, refill_now())
    if recent_attempt_reason is not None:
        return AutoRefillOutcome(fired=False, reason=recent_attempt_reason, retryable=True)
    if not settings.stripe_secret_key:
        return AutoRefillOutcome(fired=False, reason="stripe_not_configured", retryable=True)

    # Closure archives the workspace and disables refill in the same commit.
    # Recheck here as an earlier account read may predate that commit.
    current_workspace = STORE.get_workspace(workspace_id)
    if current_workspace is None:
        return AutoRefillOutcome(fired=False, reason="account_closed")
    # An abuse-latched workspace cannot spend; charging its card only buys a
    # refund or a chargeback.
    if abuse_paused(current_workspace):
        return AutoRefillOutcome(fired=False, reason="abuse_paused")

    if account.auto_refill_threshold_microdollars >= account.auto_refill_amount_microdollars:
        # Saving this is refused now (money.check_auto_refill_settings), but a
        # configuration saved before that rule would charge again after
        # every small settle. Do not charge it; the owner must fix it. Checked
        # here, where a charge would otherwise go out, so a workspace above
        # its threshold does not log on every settle.
        log.warning(
            "auto_refill.threshold_not_below_amount workspace=%s threshold=%s amount=%s",
            workspace_id,
            account.auto_refill_threshold_microdollars,
            account.auto_refill_amount_microdollars,
        )
        return AutoRefillOutcome(fired=False, reason="threshold_not_below_amount")

    try:
        import stripe
    except ImportError:  # pragma: no cover - stripe is in dependencies.
        return AutoRefillOutcome(fired=False, reason="stripe_not_installed", retryable=True)

    stripe.api_key = settings.stripe_secret_key
    credit_amount_cents = max(50, account.auto_refill_amount_microdollars // 10_000)
    fee = stripe_processing_fee(
        credit_amount_cents=credit_amount_cents,
        variable_basis_points=settings.stripe_card_fee_basis_points,
        fixed_fee_cents=settings.stripe_card_fee_fixed_cents,
        minimum_fee_cents=settings.checkout_card_fee_minimum_cents,
        fee_multiplier_basis_points=settings.stripe_paypal_fee_multiplier_basis_points,
    )
    candidate = idempotency_key or f"auto-refill:{workspace_id}:{uuid.uuid4().hex}"
    metadata = fee.metadata(
        workspace_id=workspace_id,
        payment_method="card",
        initiating_user_id=(
            workspace.owner_user_id
            if (workspace := STORE.get_workspace(workspace_id)) is not None
            else None
        ),
    )
    metadata.update(
        {
            "auto_refill": "true",
            # Preserve the configured ledger principal even if a legacy
            # account somehow contains a sub-cent value.
            "amount_microdollars": str(account.auto_refill_amount_microdollars),
        }
    )
    params: dict[str, Any] = {
        "amount": fee.charge_amount_cents, "currency": "usd", "customer": account.stripe_customer_id,
        "payment_method": account.stripe_payment_method_id,
        "payment_method_types": list(AUTO_REFILL_PAYMENT_METHOD_TYPES),
        "off_session": True, "confirm": True, "description": "TrustedRouter auto-refill",
        "amount_details": {"line_items": fee.payment_intent_line_items()}, "metadata": metadata,
    }
    payload_hash = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()
    reason, key = STORE.claim_auto_refill(account, candidate=candidate, payload_hash=payload_hash)
    if key is None:
        return AutoRefillOutcome(
            False, reason, retryable=reason in {"pending", "account_changed", "rate_limited", "reconcile_required"},
        )
    metadata["refill_attempt_key"] = key
    try:
        intent = stripe.PaymentIntent.create(**params, idempotency_key=key)
    except stripe.CardError as exc:
        STORE.record_auto_refill_outcome(workspace_id, status=f"failed:{exc.code or 'card_error'}", attempt_key=key)
        log.warning("auto_refill.card_error workspace=%s code=%s", workspace_id, exc.code)
        return AutoRefillOutcome(fired=False, reason=f"stripe_error:{exc.code or 'card_error'}")
    except Exception as exc:  # noqa: BLE001 - any Stripe error blocks the refill.
        # Delivery is ambiguous. Keep the durable claim and its original Stripe key.
        log.exception("auto_refill.error workspace=%s", workspace_id)
        return AutoRefillOutcome(
            fired=False,
            reason=f"stripe_error:{type(exc).__name__}",
            retryable=True,
        )

    STORE.record_auto_refill_outcome(workspace_id, status="pending", attempt_key=key)
    return AutoRefillOutcome(fired=True, reason="charged", payment_intent_id=intent.id)
