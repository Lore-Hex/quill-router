"""Structured, PII-free Axiom log extraction for Stripe webhook events.

Reads only allow-listed scalar/enum fields from the verified Stripe event dict,
validates every copied value (including free-text metadata), and never performs
Stripe API calls or emits emails, names, phone numbers, billing addresses, card
last4/fingerprints, or raw event payloads.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

from trusted_router.money import (
    MAX_CHECKOUT_DOLLARS,
    MICRODOLLARS_PER_CENT,
    MICRODOLLARS_PER_DOLLAR,
)

log = logging.getLogger(__name__)

CHECKOUT_LINK_ARM_METADATA_KEY = "tr_checkout_link_arm"

_MAX_CHECKOUT_CENTS = MAX_CHECKOUT_DOLLARS * 100
_MAX_CHECKOUT_MICRODOLLARS = MAX_CHECKOUT_DOLLARS * MICRODOLLARS_PER_DOLLAR
_VALID_LINK_ARMS = frozenset({"link", "no_link"})
_RESALE_METADATA_KINDS = frozenset({"resale_fill", "full_refund"})
# Manual Stripe Checkout metadata values written by create_checkout_session
# ("card" covers both card and dynamic "auto" checkout; "ach" covers bank;
# "stablecoin" covers Stripe crypto checkout, distinct from x402). "auto" is
# also accepted to match webhook.py's legacy payment_method check.
MANUAL_STRIPE_PAYMENT_METHODS = frozenset({"card", "ach", "stablecoin", "auto"})

# User and workspace IDs are canonical hyphenated UUID strings (str(uuid.uuid4())).
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_DIGITS_RE = re.compile(r"[0-9]+")
_CURRENCY_RE = re.compile(r"[A-Za-z]{3}")
_COUNTRY_RE = re.compile(r"[A-Za-z]{2}")
_STRIPE_ID_RE = re.compile(r"[a-z]{1,8}_[A-Za-z0-9_:-]{1,246}")
_EVENT_ID_RE = re.compile(r"evt_[A-Za-z0-9_:-]{1,253}")
_PAYMENT_INTENT_ID_RE = re.compile(r"pi_[A-Za-z0-9_:-]{1,253}")
_CHECKOUT_SESSION_ID_RE = re.compile(r"cs_[A-Za-z0-9_:-]{1,253}")
_EVENT_TYPE_RE = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+")
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_THREE_DS_VERSION_RE = re.compile(r"[0-9]{1,3}(\.[0-9]{1,3}){1,2}")

_EVENT_MESSAGES: dict[str, str] = {
    "payment_intent.payment_failed": "stripe.payment_failed",
    "payment_intent.processing": "stripe.payment_processing",
    "payment_intent.requires_action": "stripe.payment_requires_action",
    "payment_intent.canceled": "stripe.payment_canceled",
    "payment_intent.succeeded": "stripe.payment_succeeded",
    "setup_intent.succeeded": "stripe.setup_intent_succeeded",
    "charge.succeeded": "stripe.charge_succeeded",
    "charge.failed": "stripe.charge_failed",
    "checkout.session.completed": "stripe.checkout_completed",
    "checkout.session.expired": "stripe.checkout_expired",
    "checkout.session.async_payment_succeeded": "stripe.checkout_async_succeeded",
    "checkout.session.async_payment_failed": "stripe.checkout_async_failed",
    "charge.refunded": "stripe.refund",
    "refund.created": "stripe.refund",
    "refund.updated": "stripe.refund",
    "refund.failed": "stripe.refund",
    "charge.refund.updated": "stripe.refund",
    "charge.dispute.created": "stripe.dispute",
    "charge.dispute.updated": "stripe.dispute",
    "charge.dispute.closed": "stripe.dispute",
    "charge.dispute.funds_withdrawn": "stripe.dispute",
    "charge.dispute.funds_reinstated": "stripe.dispute",
}

_CHARGE_EVENT_TYPES = frozenset({"charge.succeeded", "charge.failed", "charge.refunded"})
_REFUND_OBJECT_EVENT_TYPES = frozenset(
    {"refund.created", "refund.updated", "refund.failed", "charge.refund.updated"}
)


def valid_entity_uuid(value: Any) -> str | None:
    """Return ``value`` if it is a canonical hyphenated UUID string, else ``None``."""
    return value if isinstance(value, str) and _UUID_RE.fullmatch(value) else None


def valid_checkout_link_arm(value: Any) -> str | None:
    """Return ``value`` if it is ``"link"`` or ``"no_link"``, else ``None``."""
    return value if isinstance(value, str) and value in _VALID_LINK_ARMS else None


def valid_currency(value: Any) -> str | None:
    """Return lowercased 3-letter ASCII currency code, else ``None``."""
    return value.lower() if isinstance(value, str) and _CURRENCY_RE.fullmatch(value) else None


def valid_checkout_cents(value: Any) -> int | None:
    """Return an integer cent amount within ``[0, MAX_CHECKOUT_DOLLARS * 100]``, else ``None``."""
    parsed = _non_negative_int(value)
    if parsed is None or parsed > _MAX_CHECKOUT_CENTS:
        return None
    return parsed


def valid_credit_amount_microdollars(value: Any) -> int | None:
    """Return a positive whole-cent microdollar amount within the checkout ceiling, else ``None``."""
    parsed = _non_negative_int(value)
    if (
        parsed is None
        or parsed < MICRODOLLARS_PER_CENT
        or parsed > _MAX_CHECKOUT_MICRODOLLARS
        or parsed % MICRODOLLARS_PER_CENT != 0
    ):
        return None
    return parsed


def valid_principal_and_fee(
    credit_amount_microdollars: Any,
    processing_fee_cents: Any,
    *,
    amount_cents: Any,
) -> tuple[int, int] | tuple[None, None]:
    """Return ``(principal_microdollars, fee_cents)`` iff both are valid and sum to ``amount_cents``.

    Both values must be present and valid (no absent-fee branch); otherwise
    returns ``(None, None)`` so callers omit both.
    """
    principal_micro = valid_credit_amount_microdollars(credit_amount_microdollars)
    fee_cents = valid_checkout_cents(processing_fee_cents)
    total_cents = valid_checkout_cents(amount_cents)
    if principal_micro is None or fee_cents is None or total_cents is None:
        return None, None
    if principal_micro // MICRODOLLARS_PER_CENT + fee_cents != total_cents:
        return None, None
    return principal_micro, fee_cents


def valid_stripe_event_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _EVENT_ID_RE.fullmatch(value) else None


def valid_stripe_payment_intent_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _PAYMENT_INTENT_ID_RE.fullmatch(value) else None


def valid_stripe_checkout_session_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _CHECKOUT_SESSION_ID_RE.fullmatch(value) else None


def _valid_stripe_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _STRIPE_ID_RE.fullmatch(value) else None


def _valid_event_type(value: Any) -> str | None:
    if isinstance(value, str) and len(value) <= 100 and _EVENT_TYPE_RE.fullmatch(value):
        return value
    return None


def _valid_token(value: Any) -> str | None:
    return value if isinstance(value, str) and _TOKEN_RE.fullmatch(value) else None


def _valid_country(value: Any) -> str | None:
    return value if isinstance(value, str) and _COUNTRY_RE.fullmatch(value) else None


def _valid_three_ds_version(value: Any) -> str | None:
    return value if isinstance(value, str) and _THREE_DS_VERSION_RE.fullmatch(value) else None


def _valid_risk_score(value: Any) -> int | None:
    parsed = _non_negative_int(value)
    if parsed is None or parsed > 100:
        return None
    return parsed


def classify_stripe_purpose(
    metadata: Mapping[str, Any] | None,
    *,
    mode: str | None = None,
) -> str:
    """Return the normalized billing purpose for a Stripe event object."""
    # Lazy imports avoid circular dependencies with billing/reserved-token services.
    from trusted_router.services.reserved_tokens import KIND as RESERVED_TOKENS_KIND
    from trusted_router.services.x402_billing import X402_PAYMENT_METHOD

    meta = metadata if isinstance(metadata, Mapping) else {}
    kind = meta.get("kind")
    if isinstance(kind, str) and (kind == RESERVED_TOKENS_KIND or kind in _RESALE_METADATA_KINDS):
        return "other"
    if meta.get("auto_refill") == "true":
        return "auto_refill"
    payment_method = meta.get("payment_method")
    if payment_method == X402_PAYMENT_METHOD:
        return "x402"
    if meta.get("purpose") == "payment_method_setup" or mode == "setup":
        return "payment_method_setup"
    if (
        valid_entity_uuid(meta.get("workspace_id")) is not None
        and isinstance(payment_method, str)
        and payment_method in MANUAL_STRIPE_PAYMENT_METHODS
    ):
        return "topup"
    return "other"


def extract_stripe_event(event: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Map a Stripe webhook event dict to ``(message, fields)``, or ``None`` if malformed."""
    if not isinstance(event, Mapping):
        return None
    event_type = _str(event.get("type"))
    if event_type is None:
        return None
    event_id = valid_stripe_event_id(event.get("id"))
    message = _EVENT_MESSAGES.get(event_type)
    if message is None:
        minimal: dict[str, Any] = {}
        if event_id is not None:
            minimal["stripe_event_id"] = event_id
        safe_event_type = _valid_event_type(event_type)
        if safe_event_type is not None:
            minimal["stripe_event_type"] = safe_event_type
        return "stripe.event_received", minimal

    is_checkout = event_type.startswith("checkout.session.")
    is_payment_intent = event_type.startswith("payment_intent.")
    is_dispute = event_type.startswith("charge.dispute.")
    is_refund_obj = event_type in _REFUND_OBJECT_EVENT_TYPES

    obj = _mapping(_mapping(event.get("data")).get("object"))
    expanded_charge = _mapping(obj.get("charge"))
    charge_obj = (
        obj
        if event_type in _CHARGE_EVENT_TYPES
        else (_mapping(obj.get("latest_charge")) or expanded_charge)
    )
    metadata = _mapping(obj.get("metadata"))
    if not metadata and expanded_charge:
        metadata = _mapping(expanded_charge.get("metadata"))

    raw_pi = (
        obj.get("id")
        if is_payment_intent
        else (_id(obj.get("payment_intent")) or _id(charge_obj.get("payment_intent")))
    )
    payment_intent_id = valid_stripe_payment_intent_id(raw_pi)
    checkout_session_id = valid_stripe_checkout_session_id(obj.get("id")) if is_checkout else None

    if is_checkout:
        amount_cents = valid_checkout_cents(obj.get("amount_total"))
        cross_check_amount: Any = obj.get("amount_total")
    elif event_type == "charge.refunded":
        raw_refunded = obj.get("amount_refunded")
        if raw_refunded is not None:
            amount_cents = valid_checkout_cents(raw_refunded)
        else:
            amount_cents = valid_checkout_cents(obj.get("amount"))
        cross_check_amount = obj.get("amount")
    else:
        amount_cents = valid_checkout_cents(obj.get("amount"))
        cross_check_amount = (
            obj.get("amount")
            if (is_payment_intent or event_type in _CHARGE_EVENT_TYPES)
            else (expanded_charge.get("amount") if expanded_charge else None)
        )

    currency = valid_currency(obj.get("currency"))

    last_error = _mapping(obj.get("last_payment_error"))
    error_pm = _mapping(last_error.get("payment_method"))
    error_card = _mapping(error_pm.get("card"))

    charge_pmd = _mapping(charge_obj.get("payment_method_details"))
    charge_card = _mapping(charge_pmd.get("card"))

    payment_method_type = (
        _valid_token(error_pm.get("type"))
        or _valid_token(last_error.get("payment_method_type"))
        or _valid_token(charge_pmd.get("type"))
        or _valid_token(_mapping(obj.get("payment_method")).get("type"))
        or _valid_token(_single_payment_method_type(obj.get("payment_method_types")))
    )

    next_action_sdk = _mapping(_mapping(obj.get("next_action")).get("use_stripe_sdk"))
    three_ds = _mapping(charge_card.get("three_d_secure"))
    outcome = _mapping(charge_obj.get("outcome"))

    refund_status: str | None = None
    if is_refund_obj:
        refund_status = _valid_token(obj.get("status"))
    elif event_type == "charge.refunded":
        refund_status = _valid_token(_first_refund_status(obj))

    credit_amount_microdollars, processing_fee_cents = valid_principal_and_fee(
        metadata.get("credit_amount_microdollars"),
        metadata.get("processing_fee_cents"),
        amount_cents=cross_check_amount,
    )

    raw_fields: dict[str, Any] = {
        "stripe_event_id": event_id,
        "stripe_event_type": event_type,
        "stripe_object_id": _valid_stripe_id(obj.get("id")),
        "stripe_payment_intent_id": payment_intent_id,
        "stripe_checkout_session_id": checkout_session_id,
        "workspace_id": valid_entity_uuid(metadata.get("workspace_id")),
        "initiating_user_id": valid_entity_uuid(metadata.get("initiating_user_id")),
        "stripe_purpose": classify_stripe_purpose(
            metadata,
            mode=_str(obj.get("mode")) if is_checkout else None,
        ),
        "amount_cents": amount_cents,
        "currency": currency,
        "credit_amount_microdollars": credit_amount_microdollars,
        "processing_fee_cents": processing_fee_cents,
        "checkout_link_arm": valid_checkout_link_arm(metadata.get(CHECKOUT_LINK_ARM_METADATA_KEY)),
        "stripe_status": _valid_token(obj.get("status")),
        "stripe_failure_code": (
            _valid_token(last_error.get("code")) or _valid_token(charge_obj.get("failure_code"))
        ),
        "stripe_decline_code": _valid_token(last_error.get("decline_code")),
        "stripe_failure_type": _valid_token(last_error.get("type")),
        "stripe_payment_method_type": payment_method_type,
        "card_brand": _valid_token(error_card.get("brand")) or _valid_token(charge_card.get("brand")),
        "card_country": (
            _valid_country(error_card.get("country")) or _valid_country(charge_card.get("country"))
        ),
        "card_funding": (
            _valid_token(error_card.get("funding")) or _valid_token(charge_card.get("funding"))
        ),
        "card_wallet": (
            _valid_token(_wallet_type(error_card.get("wallet")))
            or _valid_token(_wallet_type(charge_card.get("wallet")))
        ),
        "three_ds_network": _valid_token(next_action_sdk.get("directory_server_name")),
        "three_ds_result": _valid_token(three_ds.get("result")),
        "three_ds_result_reason": _valid_token(three_ds.get("result_reason")),
        "three_ds_flow": (
            _valid_token(three_ds.get("authentication_flow")) or _valid_token(three_ds.get("flow"))
        ),
        "three_ds_version": _valid_three_ds_version(three_ds.get("version")),
        "outcome_type": _valid_token(outcome.get("type")),
        "outcome_reason": _valid_token(outcome.get("reason")),
        "outcome_network_status": _valid_token(outcome.get("network_status")),
        "outcome_risk_level": _valid_token(outcome.get("risk_level")),
        "outcome_risk_score": _valid_risk_score(outcome.get("risk_score")),
        "outcome_rule": _valid_stripe_id(_id(outcome.get("rule"))),
        "refund_status": refund_status,
        "dispute_status": _valid_token(obj.get("status")) if is_dispute else None,
        "dispute_reason": _valid_token(obj.get("reason")) if is_dispute else None,
    }
    fields = {key: value for key, value in raw_fields.items() if value is not None}
    return message, fields


def log_stripe_event(
    event: Mapping[str, Any],
    *,
    logger: logging.Logger | None = None,
) -> None:
    """Emit one structured INFO log for ``event``. Never raises."""
    try:
        target = logger or log
        try:
            extracted = extract_stripe_event(event)
            if extracted is None:
                return
            message, fields = extracted
            target.info(message, extra=fields)
        except Exception as exc:
            target.warning(
                "stripe.outcome_log_failed",
                extra={"error_class": type(exc).__name__},
            )
    except Exception:  # noqa: S110 - observability must never affect webhooks.
        pass


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _id(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, Mapping):
        return _str(value.get("id"))
    return None


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and len(value) <= 20 and _DIGITS_RE.fullmatch(value):
        return int(value)
    return None


def _wallet_type(value: Any) -> str | None:
    if isinstance(value, Mapping):
        return _str(value.get("type"))
    return _str(value)


def _single_payment_method_type(value: Any) -> str | None:
    if isinstance(value, list) and len(value) == 1:
        return _str(value[0])
    return None


def _first_refund_status(charge: Mapping[str, Any]) -> str | None:
    refunds = _mapping(charge.get("refunds"))
    data = refunds.get("data")
    if isinstance(data, list) and data:
        return _str(_mapping(data[0]).get("status"))
    return None
