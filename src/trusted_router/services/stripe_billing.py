from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import Mapping
from typing import Any, Literal, cast

import stripe

from trusted_router.acquisition import (
    record_checkout_started,
    record_payment_method_saved,
)
from trusted_router.config import Settings
from trusted_router.errors import api_error
from trusted_router.money import (
    MAX_CHECKOUT_DOLLARS,
    MICRODOLLARS_PER_CENT,
    dollars_to_cents,
    money_pair,
)
from trusted_router.schemas import CheckoutRequest
from trusted_router.services.checkout_fees import (
    FeeRail,
    rail_processing_fee,
    stripe_max_credit_cents,
)
from trusted_router.services.checkout_returns import default_checkout_returns
from trusted_router.services.email import sendable_address
from trusted_router.services.paused_topup import refuse_topup_if_abuse_paused
from trusted_router.services.stripe_outcome_log import (
    CHECKOUT_LINK_ARM_METADATA_KEY,
    valid_checkout_cents,
    valid_principal_and_fee,
)
from trusted_router.services.stripe_radar import (
    payment_account_signals,
    refuse_card_retry,
    request_card_authentication,
)
from trusted_router.signup_gate import require_non_disposable_billing_email
from trusted_router.storage import STORE
from trusted_router.types import ErrorType

INVALID_CHECKOUT_EMAIL_MESSAGE = (
    "Stripe did not accept the email address on this account. "
    "Contact support to change it, then try again."
)
CARD_CHECKOUT_EXPIRY_MINUTES = 60
_LINK_TEST_SALT = b"link-test-v1:"


def assign_checkout_link_arm(
    workspace_id: str, no_link_percent: int
) -> Literal["link", "no_link"]:
    """Deterministically assign a workspace to the Link on/off checkout arm."""
    bucket = int(hashlib.sha256(_LINK_TEST_SALT + workspace_id.encode()).hexdigest(), 16) % 100
    return "no_link" if bucket < no_link_percent else "link"


def _stripe_prefill_email(account_email: str | None) -> str | None:
    """The account email to hand Stripe, or None to let Stripe ask the payer.

    Stored emails were not all checked by us: older wallet emails were written
    unverified as free text, and Stripe refuses an address that is not one
    bare addr-spec. Omitting it takes the same path as an account with no
    email, so an address this stricter check wrongly flags still pays; the
    payer only types an email at Stripe. A usable address is passed through
    unchanged.

    A disposable-domain address never gets here: the callers refuse billing
    for such an account with a 403 before any Stripe call
    (``require_non_disposable_billing_email``). The 400 below remains for a
    permanent-domain address that Stripe still refuses.
    """
    if not account_email:
        return None
    if sendable_address(account_email) is None:
        return None
    return account_email


def _is_email_rejection(
    exc: stripe.InvalidRequestError, sent_args: dict[str, Any], email_param: str
) -> bool:
    """True only when Stripe refused the email we actually sent as email_param.

    A different code on our email field (for example ``parameter_unknown``) is
    a configuration error, and an email message about a different field is not
    ours either; both must keep raising so they reach Sentry as 500s.
    """
    if email_param not in sent_args:
        return False
    if exc.code == "email_invalid":
        return True
    if exc.param == email_param:
        return exc.code is None
    if exc.param or exc.code:
        return False
    # Stripe has returned this one without param/code; match it narrowly.
    return (exc.user_message or "").lower().startswith("invalid email address")


def _raise_if_email_rejected(
    exc: stripe.InvalidRequestError, sent_args: dict[str, Any], email_param: str
) -> None:
    """Answer Stripe's refusal of the account email as a 400, without the address.

    Returns for every other InvalidRequestError; the caller re-raises those.
    """
    if _is_email_rejection(exc, sent_args, email_param):
        raise api_error(400, INVALID_CHECKOUT_EMAIL_MESSAGE, ErrorType.BAD_REQUEST) from exc


def create_checkout_session(
    *,
    body: CheckoutRequest,
    workspace_id: str,
    initiating_user_id: str | None,
    customer_email: str | None,
    customer_id: str | None,
    settings: Settings,
) -> dict[str, Any]:
    require_non_disposable_billing_email(customer_email)
    workspace = STORE.get_workspace(workspace_id)
    if workspace is None:
        raise api_error(404, "Workspace not found", ErrorType.NOT_FOUND)
    refuse_topup_if_abuse_paused(workspace)

    default_success, default_cancel = default_checkout_returns(
        f"https://{settings.trusted_domain}",
        payment_method=body.payment_method,
        workspace_id=workspace_id,
    )
    success_url = body.success_url or default_success
    cancel_url = body.cancel_url or default_cancel
    amount_cents = dollars_to_cents(body.amount)
    amount_microdollars = amount_cents * 10_000
    stablecoin_requested = body.payment_method in {"stablecoin", "crypto", "usdc"}
    ach_requested = body.payment_method in {"ach", "bank", "us_bank_account"}
    if stablecoin_requested and not settings.stablecoin_checkout_enabled:
        raise api_error(400, "Stablecoin checkout is not enabled", ErrorType.BAD_REQUEST)
    payment_method: FeeRail = (
        "ach" if ach_requested else "stablecoin" if stablecoin_requested else "card"
    )
    fee = rail_processing_fee(settings, payment_method, amount_cents)
    maximum_cents = stripe_max_credit_cents(settings, payment_method)
    amount_message = (
        f"Checkout amount must be at most ${maximum_cents // 100:,}.{maximum_cents % 100:02d} "
        f"in credits for {payment_method}; the total including processing fees "
        f"must not exceed ${MAX_CHECKOUT_DOLLARS:,}.00."
    )
    if fee.charge_amount_cents > MAX_CHECKOUT_DOLLARS * 100:
        raise api_error(400, amount_message, ErrorType.BAD_REQUEST)
    payment_metadata = fee.metadata(
        workspace_id=workspace_id,
        payment_method=payment_method,
        initiating_user_id=initiating_user_id,
    )
    if settings.stripe_secret_key:
        if payment_method == "card":
            refuse_card_retry(workspace_id)
        stripe.api_key = settings.stripe_secret_key
        payment_metadata.update(payment_account_signals(workspace, initiating_user_id))
        session_args: dict[str, Any] = {
            "mode": "payment",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "line_items": fee.checkout_line_items(),
            "metadata": payment_metadata,
        }
        checkout_link_arm: Literal["link", "no_link"] | None = None
        prefill_email = _stripe_prefill_email(customer_email)
        if stablecoin_requested:
            session_args["payment_method_types"] = ["crypto"]
            session_args["payment_intent_data"] = {"metadata": payment_metadata}
            if prefill_email:
                session_args["customer_email"] = prefill_email
        else:
            if customer_id:
                session_args["customer"] = customer_id
            else:
                session_args["customer_creation"] = "always"
                if prefill_email:
                    session_args["customer_email"] = prefill_email
            if ach_requested:
                session_args["payment_method_types"] = ["us_bank_account"]
                session_args["payment_method_options"] = {
                    "us_bank_account": {"verification_method": "automatic"}
                }
                # ACH is a one-time top-up. Saved-card auto refill remains
                # card-only because bank debits settle asynchronously.
                session_args["payment_intent_data"] = {"metadata": payment_metadata}
            else:
                if request_card_authentication(payment_metadata):
                    session_args["payment_method_options"] = {"card": {"request_three_d_secure": "any"}}
                if body.payment_method == "card":
                    session_args["payment_method_types"] = ["card"]
                else:
                    link_config_id = settings.stripe_no_link_payment_method_configuration.strip()
                    link_percent = max(0, min(100, settings.stripe_no_link_test_percent))
                    if link_config_id and link_percent > 0:
                        checkout_link_arm = assign_checkout_link_arm(workspace_id, link_percent)
                        payment_metadata[CHECKOUT_LINK_ARM_METADATA_KEY] = checkout_link_arm
                        if checkout_link_arm == "no_link":
                            session_args["payment_method_configuration"] = link_config_id
                session_args["expires_at"] = int(time.time()) + CARD_CHECKOUT_EXPIRY_MINUTES * 60
                session_args["payment_intent_data"] = {
                    "setup_future_usage": "off_session",
                    "metadata": payment_metadata,
                }
        try:
            session = stripe.checkout.Session.create(**session_args)
        except stripe.InvalidRequestError as exc:
            # Do not mislabel customer, currency, URL or configuration errors
            # as user input. Stripe sometimes omits param/code for its session
            # total cap, so recognize that specific message as well.
            message = (exc.user_message or "").lower()
            if exc.code in {"amount_too_large", "amount_too_small"} or (
                "checkout session's total amount due must be" in message
                and ("no more than" in message or "at least" in message)
            ):
                raise api_error(
                    400, f"Stripe could not accept this amount. {amount_message}", ErrorType.BAD_REQUEST
                ) from exc
            _raise_if_email_rejected(exc, session_args, "customer_email")
            raise
        mode = (
            "stripe_stablecoin"
            if stablecoin_requested
            else "stripe_ach"
            if ach_requested
            else "stripe"
        )
        record_checkout_started(
            workspace_id,
            amount_microdollars=amount_microdollars,
            payment_method=payment_method,
            checkout_link_arm=checkout_link_arm,
        )
        return {
            "id": session["id"],
            "url": session["url"],
            "workspace_id": workspace_id,
            **money_pair("amount", amount_microdollars),
            **money_pair("processing_fee", fee.processing_fee_microdollars),
            **money_pair("total", fee.charge_amount_microdollars),
            "mode": mode,
        }

    mock_mode = (
        "mock_stablecoin"
        if stablecoin_requested
        else "mock_ach"
        if ach_requested
        else "mock"
    )
    record_checkout_started(
        workspace_id,
        amount_microdollars=amount_microdollars,
        payment_method=payment_method,
    )
    return {
        "id": f"cs_test_{uuid.uuid4().hex}",
        "url": f"https://{settings.trusted_domain}/billing/mock-checkout",
        "workspace_id": workspace_id,
        **money_pair("amount", amount_microdollars),
        **money_pair("processing_fee", fee.processing_fee_microdollars),
        **money_pair("total", fee.charge_amount_microdollars),
        "mode": mock_mode,
    }


def create_payment_method_session(
    *,
    workspace_id: str,
    customer_email: str | None,
    customer_id: str | None,
    success_url: str,
    cancel_url: str,
    settings: Settings,
) -> dict[str, Any]:
    require_non_disposable_billing_email(customer_email)
    workspace = STORE.get_workspace(workspace_id)
    if workspace is None:
        raise api_error(404, "Workspace not found", ErrorType.NOT_FOUND)

    if settings.stripe_secret_key:
        refuse_topup_if_abuse_paused(workspace)
        refuse_card_retry(workspace_id)
        stripe.api_key = settings.stripe_secret_key
        checkout_customer_id = customer_id
        if checkout_customer_id is None:
            customer_args: dict[str, Any] = {
                "metadata": {
                    "workspace_id": workspace_id,
                    "purpose": "payment_method_setup",
                }
            }
            prefill_email = _stripe_prefill_email(customer_email)
            if prefill_email:
                customer_args["email"] = prefill_email
            try:
                customer = stripe.Customer.create(**customer_args)
            except stripe.InvalidRequestError as exc:
                _raise_if_email_rejected(exc, customer_args, "email")
                raise
            checkout_customer_id = str(customer["id"])
        session_args: dict[str, Any] = {
            "mode": "setup",
            "payment_method_types": ["card"],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "metadata": {"workspace_id": workspace_id, "purpose": "payment_method_setup"},
            "setup_intent_data": {
                "metadata": {"workspace_id": workspace_id, "purpose": "payment_method_setup"}
            },
            "customer": checkout_customer_id,
        }
        session = stripe.checkout.Session.create(**session_args)
        return {
            "id": session["id"],
            "url": session["url"],
            "workspace_id": workspace_id,
            "mode": "stripe_setup",
        }

    mock_customer_id = customer_id or f"cus_mock_{uuid.uuid4().hex}"
    mock_payment_method_id = f"pm_mock_{uuid.uuid4().hex}"
    STORE.set_stripe_customer(
        workspace_id,
        customer_id=mock_customer_id,
        payment_method_id=mock_payment_method_id,
        reset_declines="now",
    )
    record_payment_method_saved(workspace_id, payment_method="stripe_card")
    return {
        "id": f"cs_setup_mock_{uuid.uuid4().hex}",
        "url": f"https://{settings.trusted_domain}/billing/mock-payment-method",
        "workspace_id": workspace_id,
        "mode": "mock_setup",
    }


def create_billing_portal_session(
    *,
    customer_id: str | None,
    return_url: str,
    settings: Settings,
) -> dict[str, str]:
    if settings.stripe_secret_key:
        if not customer_id:
            raise api_error(400, "No saved Stripe customer", ErrorType.BAD_REQUEST)
        stripe.api_key = settings.stripe_secret_key
        session = stripe.billing_portal.Session.create(
            customer=customer_id,
            return_url=return_url,
        )
        return {"url": session["url"], "mode": "stripe"}
    return {"url": f"https://{settings.trusted_domain}/billing/mock-portal", "mode": "mock"}


def describe_saved_payment_method(
    *,
    payment_method_id: str | None,
    settings: Settings,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """Return masked card display fields for a saved payment method.

    Callers rendering a best-effort inline view keep the default fallback on
    Stripe errors. Deferred loaders can request ``raise_on_error`` so they can
    distinguish an empty value from a temporarily unavailable Stripe read.
    """
    if not payment_method_id:
        return None
    fallback = {
        "id_tail": payment_method_id[-6:],
        "brand": None,
        "last4": None,
        "exp_month": None,
        "exp_year": None,
        "details_available": False,
    }
    if not settings.stripe_secret_key:
        if payment_method_id.startswith("pm_mock_"):
            return {
                **fallback,
                "brand": "test",
                "last4": payment_method_id[-4:],
            }
        return fallback
    stripe.api_key = settings.stripe_secret_key
    try:
        payment_method = stripe.PaymentMethod.retrieve(payment_method_id)
    except Exception:
        if raise_on_error:
            raise
        return fallback

    data = (
        cast(dict[str, Any], payment_method)
        if isinstance(payment_method, dict)
        else cast(Any, payment_method)._to_dict_recursive()
    )
    if data.get("type") == "link":
        return {**fallback, "type": "link"}
    card = data.get("card") if data.get("type") == "card" else None
    if not isinstance(card, dict):
        return fallback
    return {
        **fallback,
        "brand": card.get("brand"),
        "last4": card.get("last4"),
        "exp_month": card.get("exp_month"),
        "exp_year": card.get("exp_year"),
        "details_available": True,
    }


def remove_saved_payment_method(
    *,
    workspace_id: str,
    settings: Settings,
) -> dict[str, Any]:
    account = STORE.get_credit_account(workspace_id)
    if account is None:
        raise api_error(404, "Credit account not found", ErrorType.NOT_FOUND)
    payment_method_id = account.stripe_payment_method_id
    if not payment_method_id:
        return {"removed": False, "reason": "no_payment_method"}

    if settings.stripe_secret_key:
        stripe.api_key = settings.stripe_secret_key
        try:
            stripe.PaymentMethod.detach(payment_method_id)
        except Exception as exc:
            raise api_error(
                503,
                "Could not remove Stripe payment method",
                ErrorType.SERVICE_UNAVAILABLE,
            ) from exc

    STORE.clear_stripe_payment_method(workspace_id)
    return {"removed": True, "payment_method_id_tail": payment_method_id[-6:]}


def list_workspace_payments(
    *,
    workspace_id: str,
    settings: Settings,
    limit: int = 20,
    raise_on_error: bool = False,
) -> list[dict[str, Any]]:
    """Return the recent Stripe payments for this workspace.

    Source of truth for "what did the user actually pay" is Stripe, not
    TR — we don't track per-payment metadata in tr_entities today
    (`stripe_event` rows only store `{"created_at": ...}` for
    idempotency dedup). So this function pulls live from Stripe's
    PaymentIntent Search API filtered by `metadata['workspace_id']:'...'`.

    Why PaymentIntent search (not checkout.Session): Stripe's Search API
    is only enabled on certain resources — PaymentIntent yes, Charge yes,
    checkout.Session NO. Our `create_checkout_session()` stamps
    `payment_intent_data.metadata.workspace_id` on every Stripe
    checkout, so the resulting PaymentIntent IS searchable by workspace.

    Returns up to `limit` rows newest-first, each with the shape:
        {
          "payment_intent": "pi_...",
          "created_at": <unix ts>,
          "amount_cents": int | None,
          "credit_amount_cents": int | None,
          "processing_fee_cents": int | None,
          "currency": "usd",
          "status": "succeeded" | "processing" | "requires_payment_method" | ...,
          "payment_status": (
              "paid" | "processing" | "requires_action" | "requires_confirmation"
              | "authorised" | "failed" | "canceled" | "not_completed" | ...
          ),
          "status_label": (
              "Paid" | "Processing" | "Action required" | "Awaiting confirmation"
              | "Authorised" | "Didn't go through" | "Canceled" | "Not completed" | ...
          ),
          "receipt_url": str | None,
          "payment_method_type": "card" | "ach" | "stablecoin" | None,
          "card_brand": "visa" | "mastercard" | ... | None,
          "card_last4": "4242" | None,
          "bank_name": str | None,
          "bank_last4": "6789" | None,
        }

    Failures (Stripe API down, missing key) return an empty list by default
    rather than raising — the credits page falls back to "no payment history
    yet" copy, which is the right UX in both legitimate-empty and
    transient-failure cases. The page still renders the balance section
    so the page isn't blocked on Stripe API uptime. Deferred loaders can set
    ``raise_on_error`` to distinguish an outage from a legitimate empty list.
    """
    if not settings.stripe_secret_key:
        return []
    stripe.api_key = settings.stripe_secret_key
    try:
        # Search syntax: `metadata['workspace_id']:'<value>'` — single
        # quotes around the UUID are required because dashes would
        # otherwise be lexed as operator tokens. `expand` pulls the
        # latest_charge inline so we don't need a second round-trip
        # just to get card details and the hosted receipt URL.
        results = stripe.PaymentIntent.search(
            query=f"metadata['workspace_id']:'{workspace_id}'",
            limit=min(limit, 100),
            expand=["data.latest_charge"],
        )
    except Exception:
        if raise_on_error:
            raise
        # Stripe down, search quota exceeded, or the workspace has
        # never paid yet — all collapse to "no payments to show right
        # now." Page still renders the rest of credits view.
        return []

    out: list[dict[str, Any]] = []
    for pi in results.data[:limit]:
        pi_data = (
            cast(dict[str, Any], pi)
            if isinstance(pi, dict)
            else cast(Any, pi)._to_dict_recursive()
        )
        raw_charge = pi_data.get("latest_charge")
        has_charge = (isinstance(raw_charge, str) and bool(raw_charge.strip())) or (
            isinstance(raw_charge, Mapping) and bool(raw_charge)
        )
        charge = None if isinstance(raw_charge, str) else raw_charge
        card_brand: str | None = None
        card_last4: str | None = None
        bank_name: str | None = None
        bank_last4: str | None = None
        receipt_url: str | None = None
        if isinstance(charge, dict):
            receipt_url = charge.get("receipt_url")
            pmd = charge.get("payment_method_details") or {}
            card = pmd.get("card") if isinstance(pmd, dict) else None
            bank = pmd.get("us_bank_account") if isinstance(pmd, dict) else None
            if isinstance(card, dict):
                card_brand = card.get("brand")
                card_last4 = card.get("last4")
            if isinstance(bank, dict):
                bank_name = bank.get("bank_name")
                bank_last4 = bank.get("last4")
        metadata = pi_data.get("metadata")
        meta = metadata if isinstance(metadata, dict) else {}
        amount_cents = valid_checkout_cents(pi_data.get("amount"))
        credit_micro, processing_fee_cents = valid_principal_and_fee(
            meta.get("credit_amount_microdollars"),
            meta.get("processing_fee_cents"),
            amount_cents=pi_data.get("amount"),
        )
        last_payment_error = pi_data.get("last_payment_error")
        # Stripe clears last_payment_error when the intent is updated, so an
        # expanded failed latest_charge is also evidence of a failed attempt.
        has_payment_error = (
            isinstance(last_payment_error, Mapping) and bool(last_payment_error)
        ) or (isinstance(charge, Mapping) and charge.get("status") == "failed")
        payment_status, status_label = _payment_history_status(
            pi_data.get("status"),
            has_payment_error=has_payment_error,
            has_charge=has_charge,
        )
        # PaymentIntent.amount is in cents already.
        out.append({
            "payment_intent": pi_data.get("id"),
            "created_at": pi_data.get("created"),
            "amount_cents": amount_cents,
            "credit_amount_cents": (
                credit_micro // MICRODOLLARS_PER_CENT if credit_micro is not None else None
            ),
            "processing_fee_cents": processing_fee_cents,
            "currency": pi_data.get("currency") or "usd",
            "status": pi_data.get("status"),
            # Display-shaped synonyms so the template doesn't need raw
            # last_payment_error payloads or the full Stripe state machine.
            "payment_status": payment_status,
            "status_label": status_label,
            "receipt_url": receipt_url,
            "payment_method_type": (
                metadata.get("payment_method") if isinstance(metadata, dict) else None
            ),
            "card_brand": card_brand,
            "card_last4": card_last4,
            "bank_name": bank_name,
            "bank_last4": bank_last4,
        })
    return out


def _payment_history_status(
    raw_status: Any,
    *,
    has_payment_error: bool = False,
    has_charge: bool = False,
) -> tuple[str | None, str]:
    """Map a Stripe PaymentIntent status to ``(payment_status, status_label)``."""
    if not isinstance(raw_status, str) or not raw_status:
        return None, ""
    if raw_status == "succeeded":
        return "paid", "Paid"
    if raw_status == "processing":
        return "processing", "Processing"
    if raw_status == "requires_action":
        return raw_status, "Action required"
    if raw_status == "requires_confirmation":
        return raw_status, "Awaiting confirmation"
    if raw_status == "requires_capture":
        return "authorised", "Authorised"
    if raw_status == "requires_payment_method":
        if has_payment_error:
            return "failed", "Didn't go through"
        return "not_completed", "Not completed"
    if raw_status == "canceled":
        if has_payment_error or has_charge:
            return "failed", "Didn't go through"
        return "canceled", "Canceled"
    if raw_status == "failed":
        return "failed", "Didn't go through"
    return raw_status, raw_status.replace("_", " ").capitalize()
