"""Receive SES bounce/complaint notifications via SNS.

How this hangs together:

1. We verify the domain identity in Amazon SES (DKIM/SPF/DMARC).
2. We create an SNS topic, e.g. `arn:aws:sns:us-east-1:…:ses-feedback`.
3. In SES we configure the verified identity to publish bounce and
   complaint events to that topic.
4. We subscribe this endpoint (`/internal/ses/notifications`) to the
   topic. SNS first POSTs a `SubscriptionConfirmation` with a
   `SubscribeURL`; this handler GETs the URL to confirm.
5. From then on, each bounce/complaint arrives as a `Notification` whose
   `Message` is the JSON SES feedback envelope. We parse the recipient
   email out and call `STORE.block_email_sending(...)` so the EmailService
   skips future sends to that address. A permanent bounce of mail the
   verification route sent also locks out the account that asked for it,
   and bounces of verification codes feed the send breaker
   (services/verification_send_guard.py).

Signature verification is mandatory (see `sns_verify.py`). So is the topic:
a signed message is acted on only when its TopicArn is in
`settings.ses_feedback_topic_arns`, because any AWS account can subscribe
this endpoint to a topic of its own and publish signed fake feedback.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from trusted_router.config import Settings
from trusted_router.errors import api_error
from trusted_router.services import verification_send_guard as send_guard
from trusted_router.sns_verify import SnsVerificationError, verify_sns_message
from trusted_router.storage import STORE
from trusted_router.types import ErrorType
from trusted_router.url_validation import parse_url

log = logging.getLogger(__name__)
_SNS_CONFIRM_MAX_CONCURRENT = 2
_SNS_CONFIRM_SLOTS = threading.BoundedSemaphore(_SNS_CONFIRM_MAX_CONCURRENT)


def register_ses_notification_routes(router: APIRouter, settings: Settings) -> None:
    allowed_topics = settings.ses_feedback_topic_arn_set

    @router.post("/internal/ses/notifications")
    async def ses_notification(request: Request) -> JSONResponse:
        raw = await request.body()
        try:
            envelope: dict[str, Any] = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise api_error(400, "invalid JSON", ErrorType.BAD_REQUEST) from exc
        if not isinstance(envelope, dict):
            # Valid JSON that is not an object (a bare number, list or string)
            # is not an SNS envelope. Reject it here: every later step,
            # including the signature-failure log line, reads it as a mapping.
            raise api_error(400, "SNS envelope must be a JSON object", ErrorType.BAD_REQUEST)

        try:
            # Verification may fetch/cache an AWS signing certificate. It is
            # synchronous cryptographic/network work and must not block the
            # shared control-plane event loop.
            await run_in_threadpool(verify_sns_message, envelope)
        except SnsVerificationError as exc:
            log.warning("ses_notification.signature_invalid reason=%s", exc)
            # TEMP(2026-07-05): mirror the failure to stderr so it reaches
            # Cloud Logging — module logs ship to Axiom only, and this 403
            # has been rejecting every SNS delivery for days. Metadata only
            # (field names, type, cert host); never the Message content.
            cert_url = str(envelope.get("SigningCertURL") or envelope.get("SigningCertUrl") or "")
            parsed_cert_url = parse_url(cert_url)
            cert_host = parsed_cert_url.hostname if parsed_cert_url is not None else "<unparseable>"
            print(
                "ses_notification.signature_invalid "
                f"reason={str(exc)!r} keys={sorted(envelope.keys())} "
                f"type={envelope.get('Type')!r} "
                f"sig_version={envelope.get('SignatureVersion')!r} "
                f"cert_host={cert_host!r}",
                file=sys.stderr,
                flush=True,
            )
            raise api_error(403, "SNS signature verification failed", ErrorType.FORBIDDEN) from exc

        msg_type = envelope.get("Type")
        # A valid signature proves only that AWS sent the message: any AWS
        # account can create a topic, subscribe this endpoint and publish
        # signed fake feedback. Act only on our own topics, and never confirm
        # a subscription to anyone else's. Checked after the signature, so the
        # TopicArn is the one AWS signed. The line names the type (one of
        # three after verification) and never the attacker-chosen topic.
        if envelope.get("TopicArn") not in allowed_topics:
            log.warning(
                "ses_notification.topic_refused reason=topic_not_allowed type=%s", msg_type,
                extra={"event": "ses_notification.topic_refused"},
            )
            raise api_error(403, "SNS topic is not allowed", ErrorType.FORBIDDEN)

        message_id = str(envelope.get("MessageId") or "")

        if msg_type == "SubscriptionConfirmation":
            subscribe_url = envelope.get("SubscribeURL")
            if not isinstance(subscribe_url, str) or parse_url(subscribe_url) is None:
                raise api_error(400, "missing SubscribeURL", ErrorType.BAD_REQUEST)
            if not _SNS_CONFIRM_SLOTS.acquire(blocking=False):
                raise api_error(
                    429,
                    "SNS subscription confirmation is busy; retry",
                    ErrorType.RATE_LIMITED,
                    headers={"Retry-After": "1"},
                )
            try:
                try:
                    await run_in_threadpool(_confirm_subscription, subscribe_url)
                finally:
                    _SNS_CONFIRM_SLOTS.release()
            except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
                # httpx raises InvalidURL for some URLs that urllib parses, and the
                # resolver UnicodeError for an empty or overlong host label. Neither
                # is an HTTPError. A broken redirect raises them for a good URL too,
                # so this is a 502, which SNS retries; it never retries a 400.
                log.exception("ses_notification.subscribe_failed url=%s", subscribe_url)
                raise api_error(502, "failed to confirm SNS subscription", ErrorType.INTERNAL_ERROR) from exc
            log.info("ses_notification.subscribed topic=%s", envelope.get("TopicArn"))
            if message_id:
                await run_in_threadpool(STORE.record_sns_message_once, message_id)
            return JSONResponse({"data": {"confirmed": True, "topic_arn": envelope.get("TopicArn")}})

        if msg_type == "UnsubscribeConfirmation":
            if message_id:
                await run_in_threadpool(STORE.record_sns_message_once, message_id)
            return JSONResponse({"data": {"unsubscribed": True}})

        # Notification path: parse the SES feedback envelope.
        feedback_raw = envelope.get("Message")
        if not isinstance(feedback_raw, str):
            return JSONResponse({"data": {"ignored": True, "reason": "non-string Message"}})
        try:
            feedback: dict[str, Any] = json.loads(feedback_raw)
        except json.JSONDecodeError:
            return JSONResponse({"data": {"ignored": True, "reason": "Message is not JSON"}})
        if not isinstance(feedback, dict):
            return JSONResponse({"data": {"ignored": True, "reason": "Message is not a JSON object"}})

        kind = str(feedback.get("notificationType") or feedback.get("eventType") or "")
        # Apply the suppression first so a transient storage failure leaves the
        # SNS message retryable. The message-id claim only controls reporting:
        # suppression writes are idempotent, while duplicate SNS deliveries
        # must not inflate bounce/complaint counts.
        # The suppression write and the replay check both talk to the Store;
        # keep them off the event loop (the bounded-verification contract).
        # SES itself adds bounced and complaining recipients to the account
        # suppression list (account and configuration-set SuppressedReasons
        # are BOUNCE and COMPLAINT), so nothing is mirrored there from here.
        blocked_count = await run_in_threadpool(
            _apply_feedback,
            kind,
            feedback,
            emit_log=False,
        )
        replayed = bool(
            message_id
            and not await run_in_threadpool(STORE.record_sns_message_once, message_id)
        )
        if replayed:
            blocked_count = 0
        else:
            _log_feedback(kind, feedback, blocked_count)
            # Counted once per delivered message, after the replay claim, so
            # an SNS redelivery never counts a bounce twice.
            await run_in_threadpool(_count_verification_bounce, kind, feedback, settings)
        return JSONResponse(
            {
                "data": {
                    "kind": kind,
                    "blocked_count": blocked_count,
                    "replayed": replayed,
                }
            }
        )


def _confirm_subscription(url: str) -> None:
    response = httpx.get(url, timeout=10.0)
    response.raise_for_status()


def _apply_feedback(
    kind: str,
    feedback: dict[str, Any],
    *,
    emit_log: bool = True,
) -> int:
    """Inspect a parsed SES feedback envelope and add email blocks.

    Returns a count, never recipient identities. Both the legacy
    `notificationType` and new EventBridge-style `eventType` field names are
    supported. Processing is idempotent because suppression writes use the
    normalized recipient as their key.
    """
    blocked_count = 0
    tags = _mail_tags(feedback)
    if kind in {"Bounce", "bounce"}:
        raw_bounce = feedback.get("bounce")
        bounce = raw_bounce if isinstance(raw_bounce, dict) else {}
        raw_bounce_type = bounce.get("bounceType")
        bounce_type = str(raw_bounce_type) if raw_bounce_type else None
        raw_recipients = bounce.get("bouncedRecipients")
        recipients = raw_recipients if isinstance(raw_recipients, list) else []
        # Only PERMANENT bounces stop sends. Transient bounces (mailbox full,
        # greylisting) self-resolve and shouldn't suppress permanently.
        if bounce_type and bounce_type.lower() != "permanent":
            recipients = []
        else:
            feedback_id = bounce.get("feedbackId") or _mail_message_id(feedback)
            # A bounce SES calls Permanent, and not one SES raised itself for
            # an address already on its suppression list (nothing was sent).
            permanent = bool(
                bounce_type and bounce_type.lower() == "permanent"
                and bounce.get("bounceSubType") != send_guard.SUPPRESSED_BOUNCE_SUBTYPE
            )
            for recipient in recipients:
                email = recipient.get("emailAddress") if isinstance(recipient, dict) else None
                if isinstance(email, str) and email:
                    STORE.block_email_sending(
                        email=email,
                        reason="bounce",
                        bounce_type=bounce_type,
                        feedback_id=str(feedback_id) if feedback_id else None,
                        **tags,
                    )
                    blocked_count += 1
                    if permanent:
                        # A verification send that bounced: its requester
                        # gets no more codes for a day. Idempotent, and before
                        # the replay claim, so a failed write is retried.
                        send_guard.lock_out_requester(email, tags["mail_class"])
    elif kind in {"Complaint", "complaint"}:
        raw_complaint = feedback.get("complaint")
        complaint = raw_complaint if isinstance(raw_complaint, dict) else {}
        raw_recipients = complaint.get("complainedRecipients")
        recipients = raw_recipients if isinstance(raw_recipients, list) else []
        feedback_id = complaint.get("feedbackId") or _mail_message_id(feedback)
        for recipient in recipients:
            email = recipient.get("emailAddress") if isinstance(recipient, dict) else None
            if isinstance(email, str) and email:
                STORE.block_email_sending(
                    email=email,
                    reason="complaint",
                    feedback_id=str(feedback_id) if feedback_id else None,
                    **tags,
                )
                blocked_count += 1
    if emit_log:
        _log_feedback(kind, feedback, blocked_count)
    return blocked_count


def _count_verification_bounce(kind: str, feedback: dict[str, Any], settings: Settings) -> None:
    """Feed a permanent bounce of a verification code to the send breaker."""
    if kind not in {"Bounce", "bounce"}:
        return
    raw_bounce = feedback.get("bounce")
    bounce = raw_bounce if isinstance(raw_bounce, dict) else {}
    if str(bounce.get("bounceType") or "").lower() != "permanent":
        return
    if bounce.get("bounceSubType") == send_guard.SUPPRESSED_BOUNCE_SUBTYPE:
        return
    if _mail_tags(feedback)["mail_class"] != send_guard.BREAKER_MAIL_CLASS:
        return
    try:
        send_guard.count_verification_bounce(settings)
    except Exception as exc:  # noqa: BLE001 - the feedback itself is already applied
        log.warning("email_verify.breaker_count_failed error=%s", type(exc).__name__)


def _log_feedback(kind: str, feedback: dict[str, Any], blocked_count: int) -> None:
    if kind not in {"Bounce", "bounce", "Complaint", "complaint"}:
        return
    tags = _mail_tags(feedback)
    raw_bounce = feedback.get("bounce")
    bounce = raw_bounce if isinstance(raw_bounce, dict) else {}
    raw_complaint = feedback.get("complaint")
    complaint = raw_complaint if isinstance(raw_complaint, dict) else {}
    bounce_type = str(bounce.get("bounceType") or "none")
    raw_recipients = (
        bounce.get("bouncedRecipients")
        if kind in {"Bounce", "bounce"}
        else complaint.get("complainedRecipients")
    )
    recipient_count = len(raw_recipients) if isinstance(raw_recipients, list) else 0
    feedback_id = bounce.get("feedbackId") or complaint.get("feedbackId")
    ses_message_id = _mail_message_id(feedback)
    log.warning(
        "ses_feedback.received kind=%s bounce_type=%s recipients=%d blocked=%d "
        "class=%s profile=%s source=%s medium=%s campaign=%s message_id=%s feedback_id=%s",
        kind.lower(),
        bounce_type,
        recipient_count,
        blocked_count,
        tags["mail_class"] or "unknown",
        tags["sender_profile"] or "unknown",
        tags["acquisition_source"] or "unknown",
        tags["acquisition_medium"] or "unknown",
        tags["acquisition_campaign"] or "unknown",
        ses_message_id or "unknown",
        feedback_id or "unknown",
        extra={
            "event": "ses_feedback.received",
            "feedback_kind": kind.lower(),
            "bounce_type": bounce_type,
            "recipient_count": recipient_count,
            "blocked_count": blocked_count,
            "ses_message_id": ses_message_id or "unknown",
            "feedback_id": str(feedback_id or "unknown"),
            **{name: value or "unknown" for name, value in tags.items()},
        },
    )


def _mail_tags(feedback: dict[str, Any]) -> dict[str, str | None]:
    mail = feedback.get("mail")
    raw_tags = mail.get("tags") if isinstance(mail, dict) else None
    if not isinstance(raw_tags, dict):
        raw_tags = {}

    def first(name: str) -> str | None:
        value = raw_tags.get(name)
        if isinstance(value, list) and value and isinstance(value[0], str):
            return value[0][:256]
        if isinstance(value, str):
            return value[:256]
        return None

    return {
        "mail_class": first("mail_class"),
        "sender_profile": first("sender_profile"),
        "acquisition_source": first("acquisition_source"),
        "acquisition_medium": first("acquisition_medium"),
        "acquisition_campaign": first("acquisition_campaign"),
    }


def _mail_message_id(feedback: dict[str, Any]) -> str | None:
    mail = feedback.get("mail")
    if not isinstance(mail, dict):
        return None
    message_id = mail.get("messageId")
    return str(message_id) if message_id else None
