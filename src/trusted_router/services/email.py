"""Transactional email via Amazon SES.

Every send is classified before it reaches SES. The classification is used
for reputation telemetry and bounce attribution, but never includes the raw
recipient address or message content.

Local-dev fallback: when SES credentials are absent the service logs the
verification URL to stdout instead of attempting an SMTP send. Routes
that depend on SES use `settings.ses_enabled` to decide whether to fall
back to the dev-only "copy this link" UX.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from botocore.config import Config
from botocore.exceptions import ClientError
from email_validator import EmailNotValidError, validate_email

from trusted_router.config import Settings
from trusted_router.storage import STORE

log = logging.getLogger(__name__)

SenderProfile = Literal["default", "alerts", "notices", "auth"]
_SES_TAG_VALUE_RE = re.compile(r"[^A-Za-z0-9_-]+")
# RFC 5321 path limits. Anything SES or a mail header could read as a
# display name, a second address, a comment, or a new header line is refused.
_MAX_ADDRESS_LENGTH = 254
_MAX_LOCAL_PART_LENGTH = 64
_ADDRESS_SPECIALS = frozenset('<>,;:"()[]\\')


# A send holds a request or a worker thread while it waits. botocore's own
# limits, a minute to connect and as long to answer, five times over, let one
# dropped packet hold it for minutes. SES answers in well under a second.
_SES_CLIENT_CONFIG = Config(
    connect_timeout=5,
    read_timeout=10,
    retries={"mode": "standard", "total_max_attempts": 2},
)
# Sends gated by a before_dispatch claim must reach SES at most once: a retry
# would reuse an authorization decided before the first attempt.
_SES_SINGLE_ATTEMPT_CONFIG = Config(
    connect_timeout=5,
    read_timeout=10,
    retries={"mode": "standard", "total_max_attempts": 1},
)


class EmailAddressRejected(Exception):
    """SES refused the recipient address (InvalidParameterValue)."""


def sendable_address(value: str) -> str | None:
    """The lowercase bare addr-spec in ``value``, or None if it is not exactly one.

    Rejects display names, angle brackets, address lists, quoted local parts,
    comments, domain literals, whitespace, control characters and non-ASCII,
    so the result is safe to pass as a single SES destination.
    """
    if not value or len(value) > _MAX_ADDRESS_LENGTH or not value.isascii():
        return None
    if any(ch in _ADDRESS_SPECIALS or ch.isspace() or not ch.isprintable() for ch in value):
        return None
    local, _, _ = value.rpartition("@")
    if len(local) > _MAX_LOCAL_PART_LENGTH:
        return None
    try:
        validate_email(
            value,
            check_deliverability=False,
            allow_smtputf8=False,
            allow_display_name=False,
            allow_quoted_local=False,
            allow_domain_literal=False,
        )
    except EmailNotValidError:
        return None
    return value.lower()


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    text_body: str
    html_body: str | None = None
    reply_to: str | None = None
    mail_class: str = "transactional"
    sender_profile: SenderProfile = "default"
    acquisition_source: str | None = None
    acquisition_medium: str | None = None
    acquisition_campaign: str | None = None


class EmailService:
    """Thin wrapper around boto3 SES. Constructed with the live settings;
    falls back to a stdout logger when SES isn't configured."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = None
        self._single_attempt_client: Any = None
        if settings.ses_enabled:
            try:
                import boto3

                self._client = boto3.client(
                    "ses",
                    region_name=settings.aws_region,
                    aws_access_key_id=settings.aws_access_key_id,
                    aws_secret_access_key=settings.aws_secret_access_key,
                    config=_SES_CLIENT_CONFIG,
                )
            except ImportError:  # pragma: no cover - boto3 is in dependencies.
                log.warning("boto3 not installed; email sending disabled")

    def _single_attempt_ses_client(self) -> Any:
        """SES client that never retries, created on first use."""
        if self._single_attempt_client is None and self._settings.ses_enabled:
            try:
                import boto3

                self._single_attempt_client = boto3.client(
                    "ses",
                    region_name=self._settings.aws_region,
                    aws_access_key_id=self._settings.aws_access_key_id,
                    aws_secret_access_key=self._settings.aws_secret_access_key,
                    config=_SES_SINGLE_ATTEMPT_CONFIG,
                )
            except Exception:
                return None
        return self._single_attempt_client

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def can_receive_product_email(self, email: str) -> bool:
        """Check local bounce/complaint feedback; SES enforces account suppression on send."""
        return not STORE.is_email_blocked(email)

    def send(
        self,
        message: EmailMessage,
        *,
        before_dispatch: Callable[[], bool] | None = None,
    ) -> bool:
        """Returns True iff the message was handed off to SES. False means
        the caller should display the URL inline (dev), refuse the action
        (prod with no SES configured), or skip silently (the address is on
        our suppression list from a prior bounce/complaint).

        ``before_dispatch`` runs immediately before the SES call; if it returns
        False or raises, nothing is sent and the result is False."""
        if STORE.is_email_blocked(message.to):
            block = STORE.get_email_block(message.to)
            log.warning(
                "email_send.suppressed recipient=%s reason=%s class=%s",
                _recipient_fingerprint(message.to),
                block.reason if block else "unknown",
                message.mail_class,
            )
            return False
        if self._client is None:
            log.info(
                "email_send.fallback recipient=%s class=%s subject_len=%d body_len=%d",
                _recipient_fingerprint(message.to),
                message.mail_class,
                len(message.subject),
                len(message.text_body),
            )
            return False
        body: dict[str, dict[str, str]] = {"Text": {"Data": message.text_body, "Charset": "UTF-8"}}
        if message.html_body:
            body["Html"] = {"Data": message.html_body, "Charset": "UTF-8"}
        sender = _sender_for_message(self._settings, message)
        if sender is None:
            log.error(
                "email_send.sender_unconfigured recipient=%s class=%s profile=%s",
                _recipient_fingerprint(message.to),
                message.mail_class,
                message.sender_profile,
            )
            return False
        from_name, from_email, configuration_set = sender
        from_address = f"{from_name} <{from_email}>"
        kwargs: dict[str, object] = {
            "Source": from_address,
            "Destination": {"ToAddresses": [message.to]},
            "Message": {
                "Subject": {"Data": message.subject, "Charset": "UTF-8"},
                "Body": body,
            },
            "Tags": _message_tags(message),
        }
        reply_to = _reply_to_for_message(self._settings, message)
        if reply_to:
            kwargs["ReplyToAddresses"] = [reply_to]
        # The configuration set wires bounce + complaint events to our SNS
        # topic so the suppression list above stays current. Skip on missing
        # config set so local dev with a half-set-up SES doesn't 400.
        if configuration_set:
            kwargs["ConfigurationSetName"] = configuration_set
        client = self._client
        if before_dispatch is not None:
            # A claimed send must never go through the retrying client, and the
            # client must exist before the claim is taken.
            client = self._single_attempt_ses_client()
            if client is None:
                log.warning(
                    "email_send.single_attempt_client_unavailable class=%s", message.mail_class
                )
                return False
            try:
                allowed = before_dispatch()
            except Exception:
                allowed = False
            if not allowed:
                log.info(
                    "email_send.cancelled_before_dispatch recipient=%s class=%s",
                    _recipient_fingerprint(message.to),
                    message.mail_class,
                )
                return False
        try:
            response = client.send_email(**kwargs)
        except ClientError as exc:
            error = exc.response.get("Error", {})
            if error.get("Code") != "InvalidParameterValue":
                raise
            # A caller-supplied address SES will not parse is bad input, not
            # an outage: warn (no Sentry event) and let the route answer 4xx.
            log.warning(
                "email_send.address_rejected recipient=%s class=%s profile=%s ses_message=%s",
                _recipient_fingerprint(message.to),
                message.mail_class,
                message.sender_profile,
                str(error.get("Message", ""))[:200],
            )
            raise EmailAddressRejected from None
        message_id = response.get("MessageId") if isinstance(response, dict) else None
        log.info(
            "email_send.accepted recipient=%s class=%s profile=%s message_id=%s",
            _recipient_fingerprint(message.to),
            message.mail_class,
            message.sender_profile,
            message_id or "unknown",
            extra={
                "event": "email_send.accepted",
                "ses_message_id": str(message_id or "unknown"),
                "mail_class": message.mail_class,
                "sender_profile": message.sender_profile,
                "acquisition_source": message.acquisition_source or "unknown",
                "acquisition_medium": message.acquisition_medium or "unknown",
                "acquisition_campaign": message.acquisition_campaign or "unknown",
            },
        )
        return True


def _sender_for_message(
    settings: Settings,
    message: EmailMessage,
) -> tuple[str, str, str | None] | None:
    if message.sender_profile == "alerts":
        if not settings.ses_alert_from_email or not settings.ses_alert_configuration_set:
            return None
        return (
            settings.ses_alert_from_name,
            settings.ses_alert_from_email,
            settings.ses_alert_configuration_set,
        )
    if message.sender_profile == "notices":
        if not settings.ses_notices_from_email or not settings.ses_notices_configuration_set:
            return None
        return (
            settings.ses_notices_from_name,
            settings.ses_notices_from_email,
            settings.ses_notices_configuration_set,
        )
    if message.sender_profile == "auth":
        # Verification codes go to addresses a stranger may have typed, so
        # they bounce far more than other mail. They never borrow the default
        # sender's identity or configuration set.
        if not settings.ses_auth_from_email or not settings.ses_auth_configuration_set:
            return None
        return (
            settings.ses_auth_from_name,
            settings.ses_auth_from_email,
            settings.ses_auth_configuration_set,
        )
    if message.sender_profile != "default" or not settings.ses_from_email:
        return None
    return settings.ses_from_name, settings.ses_from_email, settings.ses_configuration_set


def alert_sender_configured(settings: Settings) -> bool:
    """Whether an ``alerts`` message would have a sender to leave from."""
    return bool(
        (settings.ses_alert_from_email or "").strip()
        and (settings.ses_alert_configuration_set or "").strip()
    )


def _reply_to_for_message(settings: Settings, message: EmailMessage) -> str | None:
    """The message's own Reply-To, else the support inbox for default-profile mail.

    The default sender's address receives no mail, so a reply to account or
    form mail without a Reply-To of its own would bounce instead of reaching
    a person.
    """
    if message.reply_to:
        return message.reply_to
    if message.sender_profile == "default":
        return settings.support_email or None
    return None


def _recipient_fingerprint(email: str) -> str:
    normalized = email.strip().lower().encode("utf-8")
    return hashlib.sha256(normalized).hexdigest()[:16]


def _ses_tag_value(value: str) -> str:
    normalized = _SES_TAG_VALUE_RE.sub("-", value.strip()).strip("-_")
    return (normalized or "unknown")[:256]


def _message_tags(message: EmailMessage) -> list[dict[str, str]]:
    values = {
        "mail_class": message.mail_class,
        "sender_profile": message.sender_profile,
        "acquisition_source": message.acquisition_source,
        "acquisition_medium": message.acquisition_medium,
        "acquisition_campaign": message.acquisition_campaign,
    }
    return [
        {"Name": name, "Value": _ses_tag_value(value)}
        for name, value in values.items()
        if value
    ]


def build_verification_email(
    *, to: str, code: str, ttl_minutes: int, from_name: str = "TrustedRouter",
    acquisition_source: str | None = None, acquisition_medium: str | None = None,
    acquisition_campaign: str | None = None,
) -> EmailMessage:
    return EmailMessage(
        to=to, subject=f"Your {from_name} email verification code",
        text_body=(
            f"Your verification code is {code}.\n\n"
            f"Enter it in the signed-in session where you requested it within {ttl_minutes} minutes. "
            "Do not share this code. If you did not request it, ignore this email; nothing has changed."
        ),
        mail_class="email_verification", sender_profile="auth",
        acquisition_source=acquisition_source, acquisition_medium=acquisition_medium,
        acquisition_campaign=acquisition_campaign,
    )


def build_email_in_use_notice(*, to: str, from_name: str = "TrustedRouter") -> EmailMessage:
    """Sent instead of a verification code when an account asks to add
    an address another account already owns, so the form itself never says
    whether an address has an account."""
    subject = f"Your email address and {from_name}"
    text = (
        f"Someone signed in to {from_name} asked to add this "
        "email address to their account.\n\n"
        f"This address already belongs to a {from_name} account, so nothing was "
        "changed. If that was you, sign in with the provider you used to create "
        "that account instead.\n\n"
        "If you didn't ask for this, you can ignore this email."
    )
    html = (
        f"<p>Someone signed in to {from_name} asked to add this "
        "email address to their account.</p>"
        f"<p>This address already belongs to a {from_name} account, so nothing was "
        "changed. If that was you, sign in with the provider you used to create "
        "that account instead.</p>"
        "<p>If you didn't ask for this, you can ignore this email.</p>"
    )
    return EmailMessage(
        to=to,
        subject=subject,
        text_body=text,
        html_body=html,
        mail_class="email_in_use_notice",
        sender_profile="auth",
    )


def get_email_service(settings: Settings) -> EmailService:
    return EmailService(settings)
