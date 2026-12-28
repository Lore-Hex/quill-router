"""Customer notification and credits-page notice for failed manual Stripe top-ups."""

from __future__ import annotations

import datetime as dt
import html
import logging
import unicodedata
from collections.abc import Mapping
from typing import Any

from fastapi import BackgroundTasks

from trusted_router.config import Settings
from trusted_router.domains import canonical_public_url
from trusted_router.money import format_money_display
from trusted_router.services.email import EmailMessage, get_email_service, sendable_address
from trusted_router.services.stripe_outcome_log import (
    valid_credit_amount_microdollars,
    valid_entity_uuid,
    valid_principal_and_fee,
    valid_stripe_event_id,
    valid_stripe_payment_intent_id,
)
from trusted_router.storage import STORE
from trusted_router.storage_models import (
    TOPUP_FAILURE_NOTICE_TTL,
    TopupFailureEmailClaim,
    TopupFailureNotice,
    Workspace,
    active_topup_failure_time,
)
from trusted_router.typed_balance import live_credit_summary

log = logging.getLogger(__name__)

USER_EMAIL_COOLDOWN_SECONDS = 6 * 3600
NOTICE_TTL_HOURS = 24
_MAX_EMAIL_WORKSPACE_NAME_LENGTH = 120

_EMAIL_SUBJECT = "Your TrustedRouter top-up didn't go through"
_IGNORE_IF_COMPLETED_SENTENCE = (
    "If you've already completed a top-up since then, you can ignore this."
)
_GENERIC_REASON = "the payment couldn't be completed"
_GENERIC_CARD_DECLINE_REASON = "your card was declined by your bank"
_THREE_DS_RETRY_TIP = (
    "If your bank asked you to confirm the payment, finish that step "
    "(it may be a code by text or a prompt in your bank's app)"
)

_REASON_TEXT: dict[str, str] = {
    "authentication_failed": "your bank didn't confirm the payment (the 3D Secure check)",
    "insufficient_funds": "your card didn't have enough available funds",
    "bank_insufficient_funds": "your bank account didn't have enough available funds",
    "do_not_honor": "your bank declined the charge",
    "expired_card": "your card has expired",
    "incorrect_cvc": "the card's security code wasn't accepted",
    "card_declined": _GENERIC_CARD_DECLINE_REASON,
    "bank_payment_failed": "your bank couldn't complete the payment",
    "payment_attempt_failed": "the payment attempt couldn't be completed",
    "bank_payment_expired": "the bank account payment expired before it could finish",
    "payment_attempt_expired": "the payment attempt expired before it could finish",
    "payment_failed": _GENERIC_REASON,
}

_BANK_FAILURE_CODES = frozenset(
    {
        "account_closed",
        "bank_account_declined",
        "debit_not_authorized",
        "invalid_account_number",
        "no_account",
    }
)


_PAID_SESSION_STATUSES = frozenset({"paid", "no_payment_required"})


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _current_total_credits(workspace_id: str) -> int | None:
    summary = live_credit_summary(workspace_id)
    return summary["total_credits"] if summary is not None else None


def _safe_warn(
    message: str,
    exc: Exception | None = None,
    *,
    extra: dict[str, str] | None = None,
) -> None:
    try:
        payload = dict(extra) if extra is not None else {}
        if exc is not None:
            payload["error_class"] = type(exc).__name__
        log.warning(message, extra=payload)
    except Exception:  # noqa: S110 - logging must never fail a webhook or background task.
        pass


def describe_failure_reason(
    code: str | None,
    decline_code: str | None = None,
    payment_method_type: str | None = None,
) -> tuple[str, str]:
    """Return ``(reason_code, plain_language_reason)`` safe to show a customer.

    Decline codes such as ``fraudulent`` intentionally collapse to the same
    neutral code and wording as ``generic_decline``.
    """
    is_bank = payment_method_type == "us_bank_account"
    if code == "payment_intent_authentication_failure":
        key = "authentication_failed"
    elif code == "card_declined":
        if decline_code in {"insufficient_funds", "do_not_honor", "expired_card", "incorrect_cvc"}:
            key = decline_code
        else:
            key = "card_declined"
    elif code == "insufficient_funds":
        key = "bank_insufficient_funds" if is_bank else "insufficient_funds"
    elif code in {"expired_card", "incorrect_cvc"}:
        key = code
    elif code == "payment_intent_payment_attempt_failed":
        key = "bank_payment_failed" if is_bank else "payment_attempt_failed"
    elif code == "payment_intent_payment_attempt_expired":
        key = "bank_payment_expired" if is_bank else "payment_attempt_expired"
    elif code and (code.startswith("payment_method_bank_account_") or code in _BANK_FAILURE_CODES):
        key = "bank_payment_failed"
    elif is_bank:
        key = "bank_payment_failed"
    else:
        key = "payment_failed"
    return key, _REASON_TEXT[key]


def _sanitize_workspace_name(value: str | None) -> str | None:
    """Return a bounded single-line plain-text workspace name, or ``None`` if blank."""
    if not isinstance(value, str):
        return None
    chars: list[str] = []
    for ch in value:
        category = unicodedata.category(ch)
        if ch.isspace() or category in {"Zl", "Zp", "Zs"}:
            chars.append(" ")
        elif category in {"Cc", "Cf", "Cs"}:
            continue
        else:
            chars.append(ch)
    cleaned = " ".join("".join(chars).split())
    if not cleaned:
        return None
    if len(cleaned) > _MAX_EMAIL_WORKSPACE_NAME_LENGTH:
        cleaned = cleaned[:_MAX_EMAIL_WORKSPACE_NAME_LENGTH].rstrip()
    return cleaned or None


def build_topup_failed_email(
    settings: Settings,
    *,
    recipient: str,
    workspace_name: str | None = None,
    credit_amount_microdollars: int | None,
    reason_text: str,
    reason_code: str | None = None,
) -> EmailMessage:
    credits_url = canonical_public_url(settings, "/console/credits")
    amount_display = _format_credit_amount(credit_amount_microdollars)
    safe_workspace_name = _sanitize_workspace_name(workspace_name)
    if amount_display and safe_workspace_name:
        subject_phrase = f"Your {amount_display} top-up for workspace “{safe_workspace_name}”"
    elif safe_workspace_name:
        subject_phrase = f"Your top-up for workspace “{safe_workspace_name}”"
    elif amount_display:
        subject_phrase = f"Your {amount_display} TrustedRouter credit top-up"
    else:
        subject_phrase = "Your TrustedRouter credit top-up"
    lead = (
        f"{subject_phrase} didn't go through because {reason_text}. "
        "Your payment wasn't completed and no credits were added. "
        f"{_IGNORE_IF_COMPLETED_SENTENCE}"
    )
    text_items = [
        f"Pay again from your credits page: {credits_url}",
        "Enter your card directly instead of a saved wallet",
        "Try a different card",
        "Pay by bank account",
    ]
    safe_url = html.escape(credits_url, quote=True)
    html_items = [
        f'<a href="{safe_url}">Pay again from your credits page</a>',
        "Enter your card directly instead of a saved wallet",
        "Try a different card",
        "Pay by bank account",
    ]
    if reason_code == "authentication_failed":
        text_items.insert(0, _THREE_DS_RETRY_TIP)
        html_items.insert(0, html.escape(_THREE_DS_RETRY_TIP))
    text_list = "\n".join(f"- {item}" for item in text_items)
    html_list = "".join(f"<li>{item}</li>" for item in html_items)
    text_body = (
        f"{lead}\n\n"
        "Here are a few things to try:\n"
        f"{text_list}\n\n"
        "Reply to this email if it keeps failing."
    )
    html_body = (
        f"<p>{html.escape(lead, quote=True)}</p>"
        "<p>Here are a few things to try:</p>"
        f"<ul>{html_list}</ul>"
        "<p>Reply to this email if it keeps failing.</p>"
    )
    return EmailMessage(
        to=recipient,
        subject=_EMAIL_SUBJECT,
        text_body=text_body,
        html_body=html_body,
        reply_to=settings.support_email or None,
        mail_class="transactional",
        sender_profile="default",
    )


def handle_manual_topup_failure(
    payment_intent: Mapping[str, Any],
    *,
    event_created: Any = None,
    event_id: Any = None,
    settings: Settings | None = None,
    background: BackgroundTasks | None = None,
) -> None:
    """Record a failed manual top-up for the immediate credits-page notice.

    Email is normally deferred until ``checkout.session.expired`` arrives while
    this PaymentIntent is still the workspace's latest active failure. If the
    matching unpaid expiry already arrived first (recorded in
    ``expired_payment_intent_ids``), enqueue the email immediately. An exact
    duplicate replay (same ``failure_event_id`` and ``failure_event_created``)
    re-enqueues without rewriting the stored notice or its credit snapshot when
    its PaymentIntent is expired, still active, and not yet emailed.

    Best-effort: never raises.
    """
    try:
        if not isinstance(payment_intent, Mapping):
            return
        metadata = _mapping(payment_intent.get("metadata"))
        workspace_id = valid_entity_uuid(metadata.get("workspace_id"))
        if workspace_id is None:
            return
        now = _utc_now()
        failure_event_created = _resolve_event_created(event_created, payment_intent, now)
        if failure_event_created is None:
            return
        try:
            failed_at_dt = dt.datetime.fromtimestamp(failure_event_created, tz=dt.UTC)
        except (OverflowError, OSError, ValueError):
            return
        if now - failed_at_dt >= TOPUP_FAILURE_NOTICE_TTL:
            return

        current_credits = _current_total_credits(workspace_id)
        if current_credits is None:
            return

        payment_intent_id = valid_stripe_payment_intent_id(payment_intent.get("id"))
        failure_event_id = valid_stripe_event_id(event_id)
        credit_amount_microdollars, _ = valid_principal_and_fee(
            metadata.get("credit_amount_microdollars"),
            metadata.get("processing_fee_cents"),
            amount_cents=payment_intent.get("amount"),
        )
        initiator_present = "initiating_user_id" in metadata
        initiating_user_id = valid_entity_uuid(metadata.get("initiating_user_id"))
        initiating_user_invalid = initiator_present and initiating_user_id is None

        last_error = _mapping(payment_intent.get("last_payment_error"))
        error_pm = _mapping(last_error.get("payment_method"))
        payment_method_type = _str(error_pm.get("type")) or _str(
            last_error.get("payment_method_type")
        )
        reason_code, _reason_text = describe_failure_reason(
            _str(last_error.get("code")),
            _str(last_error.get("decline_code")),
            payment_method_type,
        )

        recorded = STORE.record_topup_failure(
            workspace_id,
            payment_intent_id=payment_intent_id,
            failure_event_created=failure_event_created,
            failure_event_id=failure_event_id,
            credit_amount_microdollars=credit_amount_microdollars,
            credits_at_failure_microdollars=current_credits,
            reason=reason_code,
            initiating_user_id=initiating_user_id,
            initiating_user_invalid=initiating_user_invalid,
            failed_at=_format_iso(failed_at_dt),
        )
        notice_to_check = recorded
        if (
            notice_to_check is None
            and settings is not None
            and payment_intent_id is not None
            and failure_event_id is not None
        ):
            existing = STORE.get_topup_failure_notice(workspace_id)
            if (
                existing is not None
                and existing.failure_event_id == failure_event_id
                and existing.failure_event_created == failure_event_created
                and existing.payment_intent_id == payment_intent_id
                and active_topup_failure_time(
                    existing,
                    now=now,
                    current_credits_microdollars=current_credits,
                )
                is not None
            ):
                notice_to_check = existing
        if (
            notice_to_check is not None
            and settings is not None
            and payment_intent_id is not None
            and notice_to_check.payment_intent_id == payment_intent_id
            and payment_intent_id in notice_to_check.expired_payment_intent_ids
            and payment_intent_id not in notice_to_check.emailed_payment_intent_ids
        ):
            _enqueue_topup_failure_email(
                workspace_id,
                payment_intent_id,
                settings=settings,
                background=background,
            )
    except Exception as exc:
        _safe_warn("topup_failed_notice.record_failed", exc)


def handle_manual_topup_session_expired(
    session: Mapping[str, Any],
    *,
    settings: Settings,
    background: BackgroundTasks | None = None,
) -> None:
    """Schedule a deferred failure email when an unpaid expired session matches the notice.

    Ignores sessions whose ``payment_status`` is ``paid`` or
    ``no_payment_required``. When no matching active failure exists yet, records
    ``expired_payment_intent_ids`` on the workspace's notice so a later-arriving
    matching failure enqueues the email.

    Best-effort: never raises.
    """
    try:
        if not isinstance(session, Mapping):
            return
        payment_status = session.get("payment_status")
        if isinstance(payment_status, str) and payment_status in _PAID_SESSION_STATUSES:
            return
        metadata = _mapping(session.get("metadata"))
        workspace_id = valid_entity_uuid(metadata.get("workspace_id"))
        payment_intent_id = valid_stripe_payment_intent_id(_id(session.get("payment_intent")))
        if workspace_id is None or payment_intent_id is None:
            return

        current_credits = _current_total_credits(workspace_id)
        if current_credits is None:
            return
        now = _utc_now()
        should_enqueue = STORE.record_topup_session_expired(
            workspace_id,
            payment_intent_id=payment_intent_id,
            now=now,
            current_credits_microdollars=current_credits,
        )
        if not should_enqueue:
            return
        _enqueue_topup_failure_email(
            workspace_id,
            payment_intent_id,
            settings=settings,
            background=background,
        )
    except Exception as exc:
        _safe_warn("topup_failed_email.prepare_failed", exc)


def _enqueue_topup_failure_email(
    workspace_id: str,
    payment_intent_id: str,
    *,
    settings: Settings,
    background: BackgroundTasks | None,
) -> None:
    if background is not None:
        try:
            background.add_task(
                send_topup_failure_email,
                workspace_id,
                payment_intent_id,
                settings=settings,
            )
        except Exception as exc:
            _safe_warn("topup_failed_email.enqueue_failed", exc)
    else:
        send_topup_failure_email(workspace_id, payment_intent_id, settings=settings)


# Accepted residual races (this is a courtesy email/notice worded to be
# harmless if the customer has already paid):
# - A credit committing, or workspace/recipient authorization changing, between
#   the claim transaction (run via EmailService.send's before_dispatch hook,
#   immediately before the provider call) and the provider accepting/delivering
#   the message.
# - On Postgres, a credit or an authorization change committing between the
#   claim's reads and its commit: the claim locks only its own notice and
#   cooldown rows, so an email can never block or deadlock a payment, refund or
#   account closure.
# - An address being added to the local suppression list between
#   EmailService.send's suppression check and the provider call.
# - A workspace being renamed between building the message and dispatching it.
# - An exception raised after the claim transaction succeeds (e.g., an ambiguous
#   provider timeout) leaving the claim in place to preserve at-most-once delivery.
# - Refunds lowering the workspace's total credited amount so a later top-up
#   does not rise above credits_at_failure_microdollars.
# - Overlapping checkout sessions (e.g., more than 10 concurrent/recent expired
#   or emailed PaymentIntents, or an older failure arriving after a newer one).
def send_topup_failure_email(
    workspace_id: str,
    payment_intent_id: str,
    *,
    settings: Settings,
) -> None:
    """Re-validate and send a deferred failure email, claiming atomically at dispatch time.

    Never raises and never logs recipient email addresses.
    """
    try:
        try:
            now = _utc_now()
            notice = STORE.get_topup_failure_notice(workspace_id)
            if (
                notice is None
                or notice.payment_intent_id != payment_intent_id
                or payment_intent_id in notice.emailed_payment_intent_ids
                or notice.credits_at_failure_microdollars is None
                or active_topup_failure_time(
                    notice,
                    now=now,
                    current_credits_microdollars=notice.credits_at_failure_microdollars,
                )
                is None
            ):
                return
            workspace = STORE.get_workspace(workspace_id)
            if workspace is None or workspace.deleted:
                return
            resolved = _resolve_recipient(
                workspace,
                notice.initiating_user_id,
                initiating_user_invalid=notice.initiating_user_invalid,
            )
            if resolved is None:
                return
            recipient_user_id, recipient_email = resolved
            expected_failure_event_id = notice.failure_event_id
            reason_code, reason_text = _resolve_reason(notice.reason)
            message = build_topup_failed_email(
                settings,
                recipient=recipient_email,
                workspace_name=workspace.name,
                credit_amount_microdollars=notice.credit_amount_microdollars,
                reason_code=reason_code,
                reason_text=reason_text,
            )
            email_service = get_email_service(settings)
        except Exception as exc:
            _safe_warn("topup_failed_email.prepare_failed", exc)
            return

        # Claim immediately before the provider call (after EmailService.send's
        # suppression, client-availability, and sender-config checks). The claim
        # transaction atomically checks credits, workspace, membership, user,
        # verified normalized address, and exact failure_event_id.
        claimed: TopupFailureEmailClaim | None = None

        def _claim_now() -> bool:
            nonlocal claimed
            try:
                claim = STORE.claim_topup_failure_email(
                    workspace_id,
                    recipient_user_id,
                    payment_intent_id,
                    _utc_now(),
                    expected_failure_event_id=expected_failure_event_id,
                    expected_recipient_email=message.to,
                )
            except Exception as exc:
                _safe_warn("topup_failed_email.claim_failed", exc)
                return False
            if claim is None:
                return False
            claimed = claim
            return True

        # Raising after a claim keeps delivery at-most-once because the provider
        # may already have accepted the message; raising or returning False with
        # no claim leaves nothing to release so a later delivery can retry.
        # Returning False after a claim means nothing was accepted (see
        # EmailService.send), so release the claim.
        try:
            sent = email_service.send(message, before_dispatch=_claim_now)
        except Exception as exc:
            _safe_warn("topup_failed_email.send_failed", exc)
            return
        if sent:
            return
        if claimed is not None:
            _safe_warn("topup_failed_email.send_failed", extra={"reason": "send_returned_false"})
            _release_claim(workspace_id, recipient_user_id, payment_intent_id, claimed)
    except Exception:  # noqa: S110 - background send must never propagate.
        pass


def get_active_topup_failure_notice(
    workspace_id: str,
    *,
    now: dt.datetime | None = None,
    current_credits_microdollars: int | None = None,
    wallet_only_billing: bool = False,
) -> dict[str, str] | None:
    """Load and format the workspace's active failure notice for /console/credits. Never raises."""
    try:
        if not isinstance(workspace_id, str) or not workspace_id:
            return None
        total_credits = (
            current_credits_microdollars
            if current_credits_microdollars is not None
            else _current_total_credits(workspace_id)
        )
        if total_credits is None:
            return None
        return active_topup_failure_notice(
            STORE.get_topup_failure_notice(workspace_id),
            current_credits_microdollars=total_credits,
            now=now,
            wallet_only_billing=wallet_only_billing,
        )
    except Exception as exc:
        _safe_warn("topup_failed_notice.read_failed", exc)
        return None


def active_topup_failure_notice(
    notice: TopupFailureNotice | None,
    *,
    current_credits_microdollars: int,
    now: dt.datetime | None = None,
    wallet_only_billing: bool = False,
) -> dict[str, str] | None:
    """Return display data for an active manual top-up failure within the last 24 hours."""
    try:
        failed_at = active_topup_failure_time(
            notice,
            now=now or _utc_now(),
            current_credits_microdollars=current_credits_microdollars,
        )
        if notice is None or failed_at is None:
            return None
        amount_display = _format_credit_amount(notice.credit_amount_microdollars)
        reason_key, reason_text = _resolve_reason(notice.reason)
        subject_phrase = f"Your {amount_display} top-up" if amount_display else "Your recent top-up"
        retry_sentence = (
            "Try again below."
            if wallet_only_billing
            else "Try again below, or try a different card or bank account."
        )
        return {
            "message": (
                f"{subject_phrase} didn't go through because {reason_text}. "
                f"{_IGNORE_IF_COMPLETED_SENTENCE} "
                f"{retry_sentence}"
            ),
            "occurred_at": _format_iso(failed_at),
            "occurred_at_display": failed_at.strftime("%Y-%m-%d %H:%M UTC"),
            "reason": reason_key,
        }
    except Exception:  # noqa: S110 - display helper must never raise.
        return None


def _resolve_reason(reason: str | None) -> tuple[str, str]:
    key = reason or "payment_failed"
    if key in _REASON_TEXT:
        return key, _REASON_TEXT[key]
    return "payment_failed", _GENERIC_REASON


def _release_claim(
    workspace_id: str,
    user_id: str,
    payment_intent_id: str,
    claim: TopupFailureEmailClaim,
) -> None:
    try:
        STORE.release_topup_failure_email_claim(
            workspace_id,
            user_id,
            payment_intent_id,
            claim_token=claim.token,
            previous_last_sent_at=claim.previous_last_sent_at,
        )
    except Exception as exc:
        _safe_warn("topup_failed_email.release_failed", exc)


def _resolve_recipient(
    workspace: Workspace,
    initiating_user_id: str | None,
    *,
    initiating_user_invalid: bool = False,
) -> tuple[str, str] | None:
    # Fall back to the workspace owner only when initiating_user_id was absent.
    # Reuse STORE.user_can_manage (same owner/admin membership check as console can_manage).
    if initiating_user_invalid or (initiating_user_id is not None and not initiating_user_id):
        return None
    target_user_id = initiating_user_id if initiating_user_id is not None else workspace.owner_user_id
    if not target_user_id:
        return None
    user = STORE.get_user(target_user_id)
    if user is None or user.disabled or not user.email_verified:
        return None
    if not STORE.user_can_manage(user.id, workspace.id):
        return None
    if not user.email or not user.email.strip():
        return None
    address = sendable_address(user.email.strip())
    return (user.id, address) if address is not None else None


def _format_credit_amount(credit_amount_microdollars: int | None) -> str | None:
    valid = valid_credit_amount_microdollars(credit_amount_microdollars)
    if valid is None:
        return None
    return format_money_display(valid)


def _resolve_event_created(
    event_created: Any,
    payment_intent: Mapping[str, Any],
    now: dt.datetime,
) -> int | None:
    if event_created is not None:
        return _coerce_timestamp(event_created)
    raw_pi_created = payment_intent.get("created")
    if raw_pi_created is not None:
        return _coerce_timestamp(raw_pi_created)
    return int(now.timestamp())


def _coerce_timestamp(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, dt.datetime):
        aware = value.astimezone(dt.UTC) if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)
        ts = int(aware.timestamp())
        return ts if ts > 0 else None
    if isinstance(value, str) and value:
        try:
            parsed = _parse_iso(value)
        except ValueError:
            return None
        ts = int(parsed.timestamp())
        return ts if ts > 0 else None
    return None


def _format_iso(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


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
