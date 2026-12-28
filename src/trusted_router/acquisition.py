"""First-party, privacy-bounded acquisition attribution.

This module never receives prompt or output content. It only handles public
landing and console metadata, account/workspace conversion milestones, and integer money.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Request, Response

from trusted_router.ai_referrals import ai_referral_platform
from trusted_router.auth import SESSION_COOKIE_NAME
from trusted_router.config import Settings
from trusted_router.exchange_analytics import EXCHANGE_MARKET_SLUGS, HOST_RE, PAGE_RE, market_for
from trusted_router.google_ads_conversions import encrypt_google_ads_click_id
from trusted_router.marketing_experiments import (
    ONBOARDING_EXPERIMENT_ID,
    assigned_onboarding_cell,
    valid_experiment_identity,
)
from trusted_router.request_limits import (
    UNTRUSTED_LOAD_BALANCER_SUBJECT,
    normalized_client_identity,
)
from trusted_router.storage import STORE
from trusted_router.storage_models import AcquisitionAttribution, iso_now

log = logging.getLogger(__name__)

ATTRIBUTION_COOKIE_NAME = "tr_attribution"
ATTRIBUTION_COOKIE_MAX_AGE = 60 * 60 * 24 * 90
RETENTION_MILESTONE_SECONDS = 60 * 60 * 24 * 7
_COOKIE_VERSION = 3
_LEGACY_COOKIE_VERSION = 2
_MAX_COOKIE_BYTES = 3_800
_ANONYMOUS_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_CLICK_ID_RE = re.compile(r"^[A-Za-z0-9._~-]{1,256}$")
_RAW_CLICK_ID_FIELDS = ("gclid", "gbraid", "wbraid", "twclid")
# Sign-in starts the exchange sites link to directly. Only a tagged visit is
# captured; every other /auth request stays excluded.
_TAGGED_SIGN_IN_PATHS = frozenset({"/auth/google/login", "/auth/github/login"})
# Apps link people straight to the keys page. Signed out, it redirects to the
# home page, which would otherwise be recorded as where they landed. /console
# redirects to the keys page, so it is recorded as itself.
_CONSOLE_ENTRY_PATHS = frozenset({"/console", "/console/api-keys"})
# A quicker second click from the same site looks just like the redirect, so it
# keeps the earlier landing. Long enough for a slow page, short enough to be rare.
_CONSOLE_REDIRECT_SECONDS = 15
_GOOGLE_CLICK_ID_FIELDS = ("gclid", "gbraid", "wbraid")
_CLICK_FINGERPRINT_FIELDS = tuple(f"{name}_fingerprint" for name in _RAW_CLICK_ID_FIELDS)
_AUTOMATED_USER_AGENT_TOKENS = (
    "bot",
    "crawler",
    "spider",
    "facebookexternalhit",
    "chatgpt-user",
    "claude-user",
    "perplexity-user",
    "preview",
    "slack-imgproxy",
)
_AUTOMATED_PURPOSE_TOKENS = ("prefetch", "prerender", "preview")
UTM_FIELDS = ("utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content")
_TOUCH_FIELDS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "experiment_id",
        "experiment_cell_id",
        *_CLICK_FINGERPRINT_FIELDS,
        "landing_path",
        "referer_host",
        "captured_at",
        # Set when the visitor arrived from a Token Exchange site (tx_vid and exchange_market on the link).
        "exchange_market",
        "exchange_visitor_fingerprint",
    }
)
_EXCHANGE_VISITOR_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_USAGE_CHECK_CACHE_MAX = 50_000
_POST_SIGNUP_MILESTONES = frozenset(
    {
        "free_credit_exhausted",
        "checkout_started",
        "payment_method_saved",
    }
)
_usage_check_after: OrderedDict[str, float] = OrderedDict()
_usage_check_lock = threading.Lock()


@dataclass(frozen=True)
class AttributionContext:
    anonymous_id: str
    first_touch: dict[str, str]
    last_touch: dict[str, str]
    created_at: str
    google_click_id_kind: str | None = None
    google_click_id: str | None = field(default=None, repr=False)


def prepare_request_attribution(
    request: Request,
    settings: Settings,
) -> tuple[AttributionContext | None, bool]:
    """Decode the current cookie and optionally capture a new public touch."""
    if _privacy_signal_enabled(request):
        request.state.acquisition_attribution = None
        return None, False
    context = decode_attribution_cookie(
        request.cookies.get(ATTRIBUTION_COOKIE_NAME),
        settings,
    )
    request.state.acquisition_attribution = context
    if not _should_capture_request(request):
        return context, False

    touch = _touch_from_request(request, settings)
    google_click_id_kind, google_click_id = _google_click_from_request(request)
    now = iso_now()
    if context is None:
        anonymous_id = uuid.uuid4().hex
        # Console entries reach the home page next, without their query, so they stay in the experiment.
        joins_onboarding = request.url.path in _CONSOLE_ENTRY_PATHS or (
            request.url.path == '/' and 'tr_exp' not in request.query_params and 'tr_cell' not in request.query_params
        )
        if joins_onboarding and not _has_explicit_campaign_touch(request):
            touch['experiment_id'] = ONBOARDING_EXPERIMENT_ID
            touch['experiment_cell_id'] = assigned_onboarding_cell(anonymous_id)
        context = AttributionContext(
            anonymous_id=anonymous_id,
            first_touch=touch,
            last_touch=touch,
            created_at=now,
            google_click_id_kind=google_click_id_kind,
            google_click_id=google_click_id,
        )
        changed = True
    elif _has_explicit_campaign_touch(request) or (
        ai_referral_platform(_external_referer_host(request)) and not _follows_console_redirect(request, context)
    ):
        first_touch = dict(context.first_touch)
        # The experiment redirect happens after the first landing. Freeze its
        # first actual assignment while retaining the original acquisition touch.
        if touch.get("experiment_id") and not first_touch.get("experiment_id"):
            first_touch["experiment_id"] = touch["experiment_id"]
            first_touch["experiment_cell_id"] = touch["experiment_cell_id"]
        context = AttributionContext(
            anonymous_id=context.anonymous_id,
            first_touch=first_touch,
            last_touch=touch,
            created_at=context.created_at,
            google_click_id_kind=google_click_id_kind,
            google_click_id=google_click_id,
        )
        previous = request.state.acquisition_attribution
        changed = (
            touch != previous.last_touch
            or google_click_id_kind != previous.google_click_id_kind
            or google_click_id != previous.google_click_id
        )
    else:
        changed = False
    request.state.acquisition_attribution = context
    return context, changed


def set_attribution_cookie(
    response: Response,
    context: AttributionContext,
    settings: Settings,
) -> None:
    response.set_cookie(
        key=ATTRIBUTION_COOKIE_NAME,
        value=encode_attribution_cookie(context, settings),
        max_age=ATTRIBUTION_COOKIE_MAX_AGE,
        httponly=True,
        secure=settings.environment.lower() not in {"local", "test"},
        samesite="lax",
        path="/",
    )


def encode_attribution_cookie(context: AttributionContext, settings: Settings) -> str:
    payload = {
        "v": _COOKIE_VERSION,
        "anonymous_id": context.anonymous_id,
        "first_touch": context.first_touch,
        "last_touch": context.last_touch,
        "created_at": context.created_at,
        "google_click_id_kind": context.google_click_id_kind,
        "google_click_id": context.google_click_id,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(_cookie_encryption_key(settings)).encrypt(
        nonce,
        raw,
        b"trustedrouter-attribution-cookie-v3",
    )
    return f"v3.{_b64encode(nonce)}.{_b64encode(ciphertext)}"


def decode_attribution_cookie(
    value: str | None,
    settings: Settings,
) -> AttributionContext | None:
    if not value or len(value.encode("utf-8")) > _MAX_COOKIE_BYTES:
        return None
    if not value.startswith("v3."):
        return _decode_legacy_attribution_cookie(value, settings)
    try:
        prefix, encoded_nonce, encoded_ciphertext = value.split(".", 2)
        if prefix != "v3":
            return None
        raw = AESGCM(_cookie_encryption_key(settings)).decrypt(
            _b64decode(encoded_nonce),
            _b64decode(encoded_ciphertext),
            b"trustedrouter-attribution-cookie-v3",
        )
        payload = json.loads(raw)
        if payload.get("v") != _COOKIE_VERSION:
            return None
        anonymous_id = str(payload.get("anonymous_id") or "")
        created_at = str(payload.get("created_at") or "")
        if not _ANONYMOUS_ID_RE.fullmatch(anonymous_id) or _cookie_expired(created_at):
            return None
        first_touch = _validated_touch(payload.get("first_touch"))
        last_touch = _validated_touch(payload.get("last_touch"))
        if not first_touch or not last_touch:
            return None
        google_click_id_kind, google_click_id = _validated_google_click(
            payload.get("google_click_id_kind"),
            payload.get("google_click_id"),
        )
        return AttributionContext(
            anonymous_id=anonymous_id,
            first_touch=first_touch,
            last_touch=last_touch,
            created_at=created_at,
            google_click_id_kind=google_click_id_kind,
            google_click_id=google_click_id,
        )
    except (InvalidTag, UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _decode_legacy_attribution_cookie(
    value: str,
    settings: Settings,
) -> AttributionContext | None:
    """Read version-two signed cookies during the 90-day migration window."""
    try:
        encoded, supplied_signature = value.split(".", 1)
        expected_signature = hmac.new(
            _cookie_signing_key(settings),
            encoded.encode("ascii"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(_b64decode(supplied_signature), expected_signature):
            return None
        payload = json.loads(_b64decode(encoded))
        if payload.get("v") != _LEGACY_COOKIE_VERSION:
            return None
        anonymous_id = str(payload.get("anonymous_id") or "")
        created_at = str(payload.get("created_at") or "")
        if not _ANONYMOUS_ID_RE.fullmatch(anonymous_id) or _cookie_expired(created_at):
            return None
        first_touch = _validated_touch(payload.get("first_touch"))
        last_touch = _validated_touch(payload.get("last_touch"))
        if not first_touch or not last_touch:
            return None
        return AttributionContext(
            anonymous_id=anonymous_id,
            first_touch=first_touch,
            last_touch=last_touch,
            created_at=created_at,
        )
    except (UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError):
        return None


def request_attribution(request: Request) -> AttributionContext | None:
    value = getattr(request.state, "acquisition_attribution", None)
    return value if isinstance(value, AttributionContext) else None


def _website_network_fields(request: Request) -> dict[str, str]:
    """Only the gateway-overwritten, public peer of this website request."""
    app = request.scope.get("app")
    settings = getattr(getattr(app, "state", None), "settings", None)
    if (not isinstance(settings, Settings) or settings.rate_limit_client_ip_mode != "edge_header"
            or settings.environment.casefold() in {"test", "local"} or _privacy_signal_enabled(request)):
        return {}
    peer = normalized_client_identity(request, settings)
    if peer == UNTRUSTED_LOAD_BALANCER_SUBJECT:
        return {}
    address = ipaddress.ip_address(peer)
    if address.is_global and not address.is_multicast:
        return {"website_client_ip": address.compressed}
    return {}


def record_signup_attribution(
    request: Request,
    *,
    workspace_id: str,
    signup_provider: str,
    starter_credit_microdollars: int = 0,
    user_id: str | None = None,
    verified_email: str | None = None,
    signup_path: str | None = None,
) -> None:
    if _privacy_signal_enabled(request):
        return
    existing_context = request_attribution(request)
    context = existing_context or _direct_context(request)
    occurred_at = iso_now()
    encrypted_google_click_id = None
    if context.google_click_id_kind and context.google_click_id:
        try:
            encrypted_google_click_id = encrypt_google_ads_click_id(
                context.google_click_id,
                request.app.state.settings,
                attribution_id=context.anonymous_id,
            )
        except Exception as exc:  # noqa: BLE001 - attribution never blocks signup.
            _safe_warn(
                "acquisition.google_click_encrypt_failed",
                extra={
                    "event": "acquisition.google_click_encrypt_failed",
                    "anonymous_fingerprint": _fingerprint(context.anonymous_id),
                    "error": type(exc).__name__,
                },
            )
    record = AcquisitionAttribution(
        workspace_id=workspace_id,
        anonymous_id=context.anonymous_id,
        first_touch=dict(context.first_touch),
        last_touch=dict(context.last_touch),
        signup_provider=signup_provider,
        starter_credit_microdollars=max(0, starter_credit_microdollars),
        signup_at=occurred_at,
        google_click_id_kind=(context.google_click_id_kind if encrypted_google_click_id else None),
        encrypted_google_click_id=encrypted_google_click_id,
        google_click_expires_at=(
            _google_click_expires_at(context) if encrypted_google_click_id else None
        ),
        milestones={
            "signup_completed": occurred_at,
            "api_key_created": occurred_at,
        },
    )
    try:
        created = STORE.create_acquisition_attribution(record)
    except Exception as exc:  # noqa: BLE001 - analytics must never block signup.
        _safe_warn(
            "acquisition.signup_write_failed",
            extra={
                "workspace_fingerprint": _fingerprint(workspace_id),
                "error": type(exc).__name__,
            },
        )
        return
    if not created:
        return
    _clear_usage_check(workspace_id)
    domain = email_domain(verified_email)
    identity: dict[str, object] = {
        # Preserve the namespace used by the original historical export.
        "account_fingerprint": _fingerprint("tr-account:" + user_id) if user_id else "",
        "identity_link_status": "linked" if existing_context is not None and user_id else "orphaned",
        "first_touch_basis": "stored_cookie" if existing_context is not None else "missing_pre_auth_touch",
        "customer_domain": domain,
        "customer_domain_verified": bool(domain),
        "customer_domain_basis": "verified_oauth_email" if domain else "not_linked",
        "domain_observed_at": occurred_at if domain else "",
        **(_website_network_fields(request) if signup_provider != "email" else {}),
        # The page the sign-in started on (path only), so sign-ups can be
        # counted per page. Empty when the browser sent no same-site referer.
        "signup_path": signup_path or "",
    }
    _log_conversion("acquisition.signup_completed", record, extra=identity)
    _log_conversion("acquisition.api_key_created", record, extra=identity)


def email_domain(email: str | None) -> str:
    """Project the DNS name only; verification depends on the source of the email."""
    if not email or email.count("@") != 1:
        return ""
    host = email.rsplit("@", 1)[1].lower()
    if len(host) > 253 or "." not in host or host.endswith((".local", ".internal", ".test", ".invalid", ".localhost")):
        return ""
    if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p) for p in host.split(".")):
        return ""
    try:
        ipaddress.ip_address(host)
        return ""
    except ValueError:
        return host


def oauth_attribution_snapshot(request: Request, settings: Settings, state: str) -> str | None:
    context = request_attribution(request)
    if context is None or _privacy_signal_enabled(request):
        return None
    encrypted = encode_attribution_cookie(context, settings)
    signature = hmac.new(_cookie_signing_key(settings), (state + "|" + encrypted).encode(), hashlib.sha256).hexdigest()
    return encrypted + "." + signature


def restore_oauth_attribution(request: Request, settings: Settings, state: str, value: str | None) -> None:
    if not value or len(value) > 4096 or _privacy_signal_enabled(request):
        return
    encrypted, _, signature = value.rpartition(".")
    expected = hmac.new(_cookie_signing_key(settings), (state + "|" + encrypted).encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return
    context = decode_attribution_cookie(encrypted, settings)
    if context is not None:
        request.state.acquisition_attribution = context


def record_successful_api_call(
    workspace_id: str,
    *,
    model: str,
    provider: str,
    occurred_at: str | None = None,
) -> AcquisitionAttribution | None:
    """Claim first-use and seven-day retained-use milestones atomically."""
    # A call with no time of its own was made now. It is dated to the whole
    # second, as every milestone written here is, and its age is read to
    # the fraction, as a call that brings its time is and as the gate
    # opens: dated back to the start of its second, a call made just past
    # the seventh day of a signup with a fraction would not count.
    made_at = occurred_at or _wall_now().isoformat()
    occurred_at = occurred_at or iso_now()
    record = STORE.get_acquisition_attribution(workspace_id)
    if record is None:
        return None
    milestones = ["first_successful_api_call"]
    if _age_seconds(record.signup_at, made_at) >= RETENTION_MILESTONE_SECONDS:
        milestones.append("retained_api_usage_7d")
    if record.milestones.keys() >= set(milestones):
        return record
    record, claimed = STORE.claim_acquisition_milestones(
        workspace_id,
        milestones,
        occurred_at=occurred_at,
    )
    if record is None:
        return None
    extra: dict[str, object] = {"model": model[:200], "provider": provider[:100]}
    for milestone in claimed:
        _log_conversion(f"acquisition.{milestone}", record, extra=extra)
    return record


def usage_check_due(workspace_id: str) -> bool:
    """Whether this process would claim the workspace's usage milestones
    now: a read of the in-memory gate, which it leaves as it is."""
    with _usage_check_lock:
        check_after = _usage_check_after.get(workspace_id)
        return check_after is None or check_after <= time.monotonic()


def record_successful_api_call_safely(
    workspace_id: str,
    *,
    model: str,
    provider: str,
    occurred_at: str | None = None,
) -> None:
    if not _usage_check_due(workspace_id):
        return
    try:
        record = record_successful_api_call(
            workspace_id,
            model=model,
            provider=provider,
            occurred_at=occurred_at,
        )
    except Exception as exc:  # noqa: BLE001 - analytics must never affect inference.
        _safe_warn(
            "acquisition.milestone_write_failed",
            extra={
                "workspace_fingerprint": _fingerprint(workspace_id),
                "error": type(exc).__name__,
            },
        )
        _defer_usage_check(workspace_id, 60)
        return
    if record is None:
        _defer_usage_check(workspace_id, 60 * 60)
        return
    if "retained_api_usage_7d" in record.milestones:
        _defer_usage_check(workspace_id, 60 * 60 * 24 * 7)
        return
    # The gate's clock is read before the wall's, so whatever passes between
    # this and the gate's closing opens it that much early, never late.
    anchor = time.monotonic()
    remaining = _seconds_to_retention(record.signup_at, _wall_now())
    if remaining <= 0:
        # The seventh day has come and this call did not claim it: it was
        # made before that day and recorded after (occurred_at). The gate
        # stays open, so the workspace's next call claims it.
        return
    # To the seventh day and no further: a call made a moment past it finds
    # the gate open.
    _defer_usage_check(workspace_id, remaining, anchor=anchor)


def _safe_warn(event: str, *, extra: dict[str, object] | None = None) -> None:
    try:
        if extra is None:
            log.warning(event)
        else:
            log.warning(event, extra=extra)
    except Exception:  # noqa: S110 - analytics logging must never interrupt callers.
        pass


def record_credit_purchase(
    workspace_id: str,
    *,
    amount_microdollars: int,
    payment_method: str,
    log_amount: bool = True,
) -> None:
    """Record a credited purchase. Call only after payment-ledger dedupe wins.

    ``log_amount=False`` leaves the amount out of the log event when the payment
    provider's charge does not confirm it.
    """
    try:
        occurred_at = iso_now()
        try:
            record = STORE.record_acquisition_purchase(
                workspace_id,
                amount_microdollars=amount_microdollars,
                occurred_at=occurred_at,
            )
        except Exception as exc:  # noqa: BLE001 - payment already committed; never fail webhook.
            _safe_warn(
                "acquisition.purchase_write_failed",
                extra={
                    "workspace_fingerprint": _fingerprint(workspace_id),
                    "error": type(exc).__name__,
                },
            )
            return
        if record is None:
            return
        extra: dict[str, object] = {
            "payment_method": payment_method[:32],
            "purchase_number": record.purchase_count,
        }
        if log_amount:
            extra["amount_microdollars"] = amount_microdollars
        try:
            _log_conversion("acquisition.credit_purchase_completed", record, extra=extra)
        except Exception as exc:  # noqa: BLE001 - payment already committed; never fail webhook.
            _safe_warn(
                "acquisition.purchase_log_failed",
                extra={
                    "workspace_fingerprint": _fingerprint(workspace_id),
                    "error": type(exc).__name__,
                },
            )
    except Exception:  # noqa: S110 - analytics must never interrupt webhook callers.
        pass


def record_checkout_started(
    workspace_id: str,
    *,
    amount_microdollars: int,
    payment_method: str,
    checkout_link_arm: str | None = None,
) -> bool:
    """Record the first successfully-created credit checkout for a workspace."""
    try:
        record_free_credit_exhausted_safely(workspace_id)
        extra: dict[str, object] = {
            "amount_microdollars": max(0, amount_microdollars),
            "payment_method": payment_method[:32],
        }
        if checkout_link_arm:
            extra["checkout_link_arm"] = checkout_link_arm
        return _record_post_signup_milestone_safely(
            workspace_id,
            "checkout_started",
            extra=extra,
        )
    except Exception:  # noqa: S110 - analytics must never interrupt checkout callers.
        pass
    return False


def record_payment_method_saved(
    workspace_id: str,
    *,
    payment_method: str,
) -> bool:
    """Record the first reusable payment method confirmed by the processor."""
    try:
        return _record_post_signup_milestone_safely(
            workspace_id,
            "payment_method_saved",
            extra={"payment_method": payment_method[:32]},
        )
    except Exception:  # noqa: S110 - analytics must never interrupt billing callers.
        pass
    return False


def record_free_credit_exhausted_safely(workspace_id: str) -> bool:
    """Record when settled prepaid usage has consumed the starter grant.

    The typed credit ledger remains authoritative. This check runs only after
    an insufficient-credit authorization or when checkout begins, never in the
    successful inference hot path.
    """
    try:
        try:
            record = STORE.get_acquisition_attribution(workspace_id)
            if (
                record is None
                or record.starter_credit_microdollars <= 0
                or "free_credit_exhausted" in record.milestones
            ):
                return False
            from trusted_router.typed_balance import live_credit_summary

            summary = live_credit_summary(workspace_id)
            if summary is None:
                return False
            if int(summary["total_usage"]) < record.starter_credit_microdollars:
                return False
        except Exception as exc:  # noqa: BLE001 - analytics never blocks billing.
            _safe_warn(
                "acquisition.free_credit_check_failed",
                extra={
                    "workspace_fingerprint": _fingerprint(workspace_id),
                    "error": type(exc).__name__,
                },
            )
            return False
        return _record_post_signup_milestone_safely(
            workspace_id,
            "free_credit_exhausted",
            extra={
                "starter_credit_microdollars": record.starter_credit_microdollars,
            },
        )
    except Exception:  # noqa: S110 - analytics never blocks billing or checkout.
        pass
    return False


def _record_post_signup_milestone_safely(
    workspace_id: str,
    milestone: str,
    *,
    extra: dict[str, object] | None = None,
) -> bool:
    if milestone not in _POST_SIGNUP_MILESTONES:
        raise ValueError(f"Unsupported acquisition milestone: {milestone}")
    occurred_at = iso_now()
    try:
        record, claimed = STORE.claim_acquisition_milestones(
            workspace_id,
            [milestone],
            occurred_at=occurred_at,
        )
    except Exception as exc:  # noqa: BLE001 - analytics never blocks product flows.
        _safe_warn(
            "acquisition.milestone_write_failed",
            extra={
                "workspace_fingerprint": _fingerprint(workspace_id),
                "milestone": milestone,
                "error": type(exc).__name__,
            },
        )
        return False
    if record is None or milestone not in claimed:
        return False
    try:
        _log_conversion(f"acquisition.{milestone}", record, extra=extra)
    except Exception as exc:  # noqa: BLE001 - analytics never blocks product flows.
        _safe_warn(
            "acquisition.milestone_log_failed",
            extra={
                "workspace_fingerprint": _fingerprint(workspace_id),
                "milestone": milestone,
                "error": type(exc).__name__,
            },
        )
    return True


# Browser events whose page is the one the visitor is on, so views and sign-in opens count per page.
PAGE_SCOPED_BROWSER_EVENTS = frozenset({
    "landing_viewed", "landing_engaged", "sign_in_opened", "signin_mode_switched", "signup_mode_switched",
    "page.clicked",
})
# Signed-in and sign-in paths can carry IDs; a click toward them keeps the first segment only.
_PRIVATE_DESTINATION_PREFIXES = ("/console", "/auth")


def _click_log_fields(click: dict[str, str]) -> dict[str, str]:
    fields = {"click_section": click["section"], "click_kind": click["kind"]}
    if element := click.get("element"):
        fields["click_element"] = element
    if path := click.get("destination_path"):
        prefix = next((p for p in _PRIVATE_DESTINATION_PREFIXES if path == p or path.startswith(p + "/")), None)
        fields["destination_path"] = prefix or path
    if host := click.get("destination_host"):
        fields["destination_host"] = host
    return fields


def log_browser_funnel_event(
    request: Request, event: str, *, attempt_id: str | None = None,
    http_status: int | None = None, elapsed_ms: int | None = None,
    failure_reason: str | None = None, finish_reason: str | None = None,
    requester_domain: str = "",
    catalog: dict[str, object] | None = None,
    click: dict[str, str] | None = None,
) -> None:
    _log_attributed_event(request, event, {
        **(_click_log_fields(click) if click else {}),
        **({"requester_domain": requester_domain} if requester_domain and
           event in {"enterprise_brief_delivered", "enterprise_security_pack_delivered"} else {}),
        **({"page_path": "/models", **{f"catalog_{key}": value for key, value in (catalog or {}).items()}}
           if event.startswith("models.") else {}),
        # Page counts describe the sender, not the visitor's original landing.
        **({"page_path": same_site_referer_path(request) or ""}
           if event in PAGE_SCOPED_BROWSER_EVENTS else {}),
        "device_category": device_category(request.headers.get("user-agent", "")),
        **({
            "attempt_id": attempt_id, "flow": "welcome_test",
            "http_status": http_status, "elapsed_ms": elapsed_ms,
            "failure_reason": failure_reason, "finish_reason": finish_reason,
        } if attempt_id is not None else {}),
    })


def _log_attributed_event(request: Request, event: str, fields: dict[str, object]) -> None:
    """Shared envelope for validated, first-party observations; never pass raw bodies."""
    context = request_attribution(request)
    if context is None or _privacy_signal_enabled(request):
        return
    touch = context.last_touch
    log.info(f"acquisition.{event}", extra={
        "event": f"acquisition.{event}",
        "anonymous_fingerprint": _fingerprint(context.anonymous_id),
        **_safe_touch_log_fields(touch),
        **_click_id_log_fields(touch),
        **_website_network_fields(request),
        **fields,
    })


def device_category(user_agent: str) -> str:
    """Coarse UA inference, not hardware verification; never retain the UA."""
    ua = user_agent.lower()
    if 'ipad' in ua or 'tablet' in ua or ('android' in ua and 'mobile' not in ua):
        return 'tablet'
    if any(marker in ua for marker in ('iphone', 'ipod', 'mobile')):
        return 'mobile'
    if any(marker in ua for marker in ('windows nt', 'macintosh', 'x11')):
        return 'desktop'
    return 'unknown'


def track_console(
    request: Request, settings: Settings, user_id: str, event: str, *,
    placement: str = '', action: str = '', observation_id: str = '',
) -> None:
    try:
        if (settings.environment.lower() in {'local', 'test'}
                or _privacy_signal_enabled(request) or acquisition_request_is_automated(request)):
            return
        _log_attributed_event(request, event, {
            'account_fingerprint': _fingerprint('tr-account:' + user_id),
            'page_path': '/console/api-keys' if event == 'console_api_keys_viewed' else '',
            'device_category': device_category(request.headers.get('user-agent', '')),
            'reward_placement': placement, 'reward_action': action,
            'observation_id': observation_id or str(uuid.uuid4()),
        })
    except Exception:  # noqa: BLE001 - observational analytics must fail open.
        _safe_warn('console.telemetry_failed')


def exchange_site_campaign(request: Request, campaign: object) -> dict[str, str]:
    """The UTM fields a Token Exchange page sent from its own URL; none under GPC or DNT.

    Those pages post cross-site, without TrustedRouter's attribution cookie."""
    if _privacy_signal_enabled(request) or not isinstance(campaign, dict):
        return {}
    fields: dict[str, str] = {}
    for name in UTM_FIELDS:
        value = campaign.get(name)
        if isinstance(value, str) and (safe := _safe_text(value, 128)):
            fields[name] = safe
    return fields


def exchange_visitor_fingerprint(visitor_id: str) -> str:
    """One hash per exchange visitor ID: the same on every exchange domain and on trustedrouter.com,
    so exchange visits join to later sign-ups, first calls and purchases. Never tied to an email."""
    return _fingerprint(f"exchange-visitor:{visitor_id}")


def exchange_site_touch(
    page_url: str, campaign: dict[str, str], *, referrer_host: str | None = None, page_path: str = "/",
) -> dict[str, str]:
    """The funnel touch for an event on a Token Exchange page.

    The page's own campaign fields win. Otherwise the referring site is the source, and a visit
    with no tags and no referrer is direct. The site's own name is never recorded as its source."""
    host = (urlsplit(page_url).hostname or "")[:128].lower()
    referrer = _safe_text((referrer_host or "").lower(), 128)
    if not HOST_RE.fullmatch(referrer) or referrer == host:
        referrer = ""
    tagged = {name: value for name, value in campaign.items() if not (name == "utm_source" and value.lower() == host)}
    touch = {"utm_source": "direct", "utm_medium": "none", **tagged}
    if referrer:
        touch["referer_host"] = referrer
        if "utm_source" not in tagged:
            touch["utm_source"] = referrer
            touch["utm_medium"] = "referral"
    touch["site_domain"] = host
    touch["exchange_market"] = market_for(host)
    touch["landing_path"] = page_path if PAGE_RE.fullmatch(page_path or "") else "/"
    touch["captured_at"] = iso_now()
    return touch


def log_exchange_site_funnel_event(
    request: Request, event: str, touch: dict[str, str], *, visitor_id: str | None = None,
    properties: dict[str, str] | None = None,
) -> None:
    if _privacy_signal_enabled(request) or acquisition_request_is_automated(request):
        return
    fingerprint = exchange_visitor_fingerprint(visitor_id or uuid.uuid4().hex)
    fields: dict[str, object] = {
        "event": f"acquisition.{event}",
        "anonymous_fingerprint": fingerprint,
        "site_domain": touch.get("site_domain", ""),
        "market": touch.get("exchange_market", ""),
        "page_path": touch.get("landing_path", "/"),
        "device_category": device_category(request.headers.get("user-agent", "")),
        **(properties or {}),
        **_website_network_fields(request),
        **_safe_touch_log_fields(touch),
    }
    # The join key is only meaningful when the browser supplied its ID.
    fields["exchange_visitor_fingerprint"] = fingerprint if visitor_id else ""
    log.info(f"acquisition.{event}", extra=fields)


def onboarding_exposure(request: Request, *, user_id: str, workspace_id: str, record: bool = True) -> str:
    """Record only a rendered, actionable treatment, using already-loaded IDs."""
    context = request_attribution(request)
    if context is None or context.first_touch.get('experiment_id') != ONBOARDING_EXPERIMENT_ID:
        return ''
    cell = context.first_touch.get('experiment_cell_id', '')
    if not valid_experiment_identity(ONBOARDING_EXPERIMENT_ID, cell):
        return ''
    if not record:
        return cell
    log.info('acquisition.experiment_exposed', extra={
        'event': 'acquisition.experiment_exposed',
        'anonymous_fingerprint': _fingerprint(context.anonymous_id),
        'account_fingerprint': _fingerprint('tr-account:' + user_id),
        'workspace_fingerprint': _fingerprint(workspace_id),
        **_safe_touch_log_fields(context.first_touch),
        **_website_network_fields(request),
    })
    return cell


def pageview_attribution_fields(request: Request) -> dict[str, object]:
    context = request_attribution(request)
    if context is None:
        return {}
    return {
        "anonymous_fingerprint": _fingerprint(context.anonymous_id),
        **_safe_touch_log_fields(context.last_touch),
        **_click_id_log_fields(context.last_touch),
        **_website_network_fields(request),
    }


def _log_conversion(
    event: str,
    record: AcquisitionAttribution,
    *,
    extra: dict[str, object] | None = None,
) -> None:
    fields: dict[str, object] = {
        "event": event,
        "workspace_fingerprint": _fingerprint(record.workspace_id),
        "anonymous_fingerprint": _fingerprint(record.anonymous_id),
        "signup_provider": record.signup_provider,
        **_safe_touch_log_fields(record.last_touch),
        "first_utm_source": record.first_touch.get("utm_source"),
        "first_utm_medium": record.first_touch.get("utm_medium"),
        "first_utm_campaign": record.first_touch.get("utm_campaign"),
        "first_creative_id": _safe_text(record.first_touch.get("utm_content"), 128) or None,
        "first_experiment_id": record.first_touch.get("experiment_id"),
        "first_experiment_cell_id": record.first_touch.get("experiment_cell_id"),
        "first_landing_path": record.first_touch.get("landing_path"),
        "first_referrer_domain": record.first_touch.get("referer_host"),
        "first_purchase_at": record.first_purchase_at,
        "google_ads_click_persisted": bool(
            record.google_click_id_kind and record.encrypted_google_click_id
        ),
    }
    for name in ("exchange_market", "exchange_visitor_fingerprint"):
        fields[name] = record.last_touch.get(name) or record.first_touch.get(name)
    if extra:
        fields.update(extra)
    log.info(event, extra=fields)


def _safe_touch_log_fields(touch: dict[str, str]) -> dict[str, object]:
    return {
        "utm_source": touch.get("utm_source"),
        "ai_referral_platform": ai_referral_platform(touch.get("utm_source")),
        "utm_medium": touch.get("utm_medium"),
        "utm_campaign": touch.get("utm_campaign"),
        "utm_term": touch.get("utm_term"),
        "utm_content": touch.get("utm_content"),
        # The content-key privacy scrubber deliberately removes utm_content.
        # Keep the campaign identifier under a metadata name at every funnel stage.
        "creative_id": _safe_text(touch.get("utm_content"), 128) or None,
        "experiment_id": touch.get("experiment_id"),
        "experiment_cell_id": touch.get("experiment_cell_id"),
        "landing_path": touch.get("landing_path"),
        "referer_host": touch.get("referer_host"),
        "exchange_market": touch.get("exchange_market"),
        "exchange_visitor_fingerprint": touch.get("exchange_visitor_fingerprint"),
        "has_gclid": bool(touch.get("gclid_fingerprint")),
        "has_gbraid": bool(touch.get("gbraid_fingerprint")),
        "has_wbraid": bool(touch.get("wbraid_fingerprint")),
        "has_twclid": bool(touch.get("twclid_fingerprint")),
    }


def _touch_from_request(request: Request, settings: Settings) -> dict[str, str]:
    touch: dict[str, str] = {}
    for name in UTM_FIELDS:
        value = _safe_text(request.query_params.get(name), 128)
        if value:
            touch[name] = value
    experiment_id = _safe_text(request.query_params.get("tr_exp"), 64)
    experiment_cell_id = _safe_text(request.query_params.get("tr_cell"), 96)
    if valid_experiment_identity(experiment_id, experiment_cell_id):
        touch["experiment_id"] = experiment_id
        touch["experiment_cell_id"] = experiment_cell_id
    click_fields: set[str] = set()
    for name in _RAW_CLICK_ID_FIELDS:
        value = str(request.query_params.get(name) or "").strip()
        if _CLICK_ID_RE.fullmatch(value):
            touch[f"{name}_fingerprint"] = _click_id_fingerprint(
                name,
                value,
                settings,
            )
            click_fields.add(name)
    if click_fields.intersection({"gclid", "gbraid", "wbraid"}):
        touch.setdefault("utm_source", "google")
        touch.setdefault("utm_medium", "paid_search")
    if "twclid" in click_fields:
        touch.setdefault("utm_source", "x")
        touch.setdefault("utm_medium", "paid_social")
    # Links from the Token Exchange sites carry the visitor's exchange ID and market.
    exchange_visitor = str(request.query_params.get("tx_vid") or "").strip().lower()
    if _EXCHANGE_VISITOR_RE.fullmatch(exchange_visitor):
        touch["exchange_visitor_fingerprint"] = exchange_visitor_fingerprint(exchange_visitor)
    exchange_market = str(request.query_params.get("exchange_market") or "").strip().lower()
    if exchange_market in EXCHANGE_MARKET_SLUGS:
        touch["exchange_market"] = exchange_market
    touch.setdefault("utm_source", "direct")
    touch.setdefault("utm_medium", "none")
    touch["landing_path"] = request.url.path[:256]
    referer_host = _external_referer_host(request)
    if referer_host:
        touch["referer_host"] = referer_host
        if touch["utm_source"] == "direct":
            touch["utm_source"] = referer_host
            touch["utm_medium"] = "referral"
    touch["captured_at"] = iso_now()
    return touch


def _google_click_from_request(request: Request) -> tuple[str | None, str | None]:
    for name in _GOOGLE_CLICK_ID_FIELDS:
        value = str(request.query_params.get(name) or "").strip()
        if _CLICK_ID_RE.fullmatch(value):
            return name, value
    return None, None


def _validated_google_click(
    raw_kind: object,
    raw_value: object,
) -> tuple[str | None, str | None]:
    if not isinstance(raw_kind, str) or raw_kind not in _GOOGLE_CLICK_ID_FIELDS:
        return None, None
    if not isinstance(raw_value, str) or not _CLICK_ID_RE.fullmatch(raw_value):
        return None, None
    return raw_kind, raw_value


def _validated_touch(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    touch: dict[str, str] = {}
    for key, raw_value in value.items():
        if key not in _TOUCH_FIELDS or not isinstance(raw_value, str):
            continue
        if key in _CLICK_FINGERPRINT_FIELDS or key == "exchange_visitor_fingerprint":
            if re.fullmatch(r"[a-f0-9]{64}", raw_value):
                touch[key] = raw_value
            continue
        limit = 256 if key == "landing_path" else 128
        safe = _safe_text(raw_value, limit)
        if safe:
            touch[key] = safe
    experiment_id = touch.get("experiment_id", "")
    experiment_cell_id = touch.get("experiment_cell_id", "")
    if not valid_experiment_identity(experiment_id, experiment_cell_id):
        touch.pop("experiment_id", None)
        touch.pop("experiment_cell_id", None)
    return touch


def _direct_context(request: Request) -> AttributionContext:
    now = iso_now()
    touch = {
        "utm_source": "direct",
        "utm_medium": "none",
        "landing_path": request.url.path[:256],
        "captured_at": now,
    }
    return AttributionContext(uuid.uuid4().hex, touch, touch, now)


def _should_capture_request(request: Request) -> bool:
    if (
        request.method.upper() != "GET"
        or _privacy_signal_enabled(request)
        or acquisition_request_is_automated(request)
    ):
        return False
    path = request.url.path
    if (path.startswith("/console") or path in _TAGGED_SIGN_IN_PATHS) and _has_explicit_campaign_touch(request):
        # The exchange sites hand visitors straight to the console or to a
        # sign-in provider with campaign tags; keep that touch instead of
        # counting the sign-up as direct.
        return True
    if path in _CONSOLE_ENTRY_PATHS:
        # Only an arrival: not a signed-in visit, nor a click from our own pages.
        return SESSION_COOKIE_NAME not in request.cookies and same_site_referer_path(request) is None
    excluded = (
        "/auth",
        "/console",
        "/internal",
        "/v1",
        "/static",
        "/health",
        "/openapi",
    )
    if path.startswith(excluded) or path.endswith("_oauth_callback"):
        return False
    return True


def _follows_console_redirect(request: Request, context: AttributionContext) -> bool:
    """The next hop of a console entry's own redirect, which repeats the original referrer."""
    landing = context.last_touch.get("landing_path")
    if request.url.path == "/":
        next_hop = request.query_params.get("reason") == "signin" and landing in _CONSOLE_ENTRY_PATHS
    else:
        next_hop = request.url.path == "/console/api-keys" and landing == "/console"
    return (
        next_hop
        and _external_referer_host(request) == context.last_touch.get("referer_host")
        # A later visit from the same place is a new touch.
        and _age_seconds(context.last_touch.get("captured_at", ""), iso_now()) <= _CONSOLE_REDIRECT_SECONDS
    )


def acquisition_request_is_automated(request: Request) -> bool:
    user_agent = request.headers.get("user-agent", "").lower()
    if any(token in user_agent for token in _AUTOMATED_USER_AGENT_TOKENS):
        return True
    purpose = " ".join(
        request.headers.get(name, "").lower() for name in ("purpose", "sec-purpose", "x-purpose")
    )
    return any(token in purpose for token in _AUTOMATED_PURPOSE_TOKENS)


def _has_explicit_campaign_touch(request: Request) -> bool:
    return any(
        request.query_params.get(name)
        for name in (
            "utm_source",
            "utm_medium",
            "utm_campaign",
            "utm_term",
            "utm_content",
            "tr_exp",
            "tr_cell",
            "tx_vid",
            "exchange_market",
            *_RAW_CLICK_ID_FIELDS,
        )
    )


def _privacy_signal_enabled(request: Request) -> bool:
    return request.headers.get("sec-gpc") == "1" or request.headers.get("dnt") == "1"


def same_site_referer_path(request: Request) -> str | None:
    """Path of the same-site page a request came from, for sign-up attribution.

    Browsers send the full page address on same-origin requests. Keep the
    path only (no query, no fragment) so nothing typed on the page travels.
    """
    raw = request.headers.get("referer", "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host or host != (request.url.hostname or "").lower():
        return None
    path = parts.path or "/"
    if not path.startswith("/") or path.startswith("//"):
        return None
    return path[:256]


def _external_referer_host(request: Request) -> str | None:
    raw = request.headers.get("referer", "").strip()
    if not raw:
        return None
    try:
        host = urlsplit(raw).hostname or ""
    except ValueError:
        return None
    request_host = (request.url.hostname or "").lower()
    host = host.lower()
    return host[:128] if host and host != request_host else None


def _safe_text(value: str | None, limit: int) -> str:
    if not value:
        return ""
    return "".join(character for character in value.strip() if character.isprintable())[:limit]


def _cookie_signing_key(settings: Settings) -> bytes:
    # The split public surface receives only the already-derived key, preserving
    # legacy cookie compatibility without receiving the root gateway credential.
    # Dedicated-root and local/legacy behavior below remains unchanged.
    if settings.attribution_cookie_key:
        return base64.b64decode(settings.attribution_cookie_key, validate=True)
    root = (
        settings.attribution_cookie_secret
        or settings.internal_gateway_token
        or f"local:{settings.service_name}"
    )
    return hmac.new(
        root.encode("utf-8"),
        b"trustedrouter-attribution-cookie-v1",
        hashlib.sha256,
    ).digest()


def _cookie_encryption_key(settings: Settings) -> bytes:
    return hmac.new(
        _cookie_signing_key(settings),
        b"trustedrouter-attribution-cookie-encryption-v3",
        hashlib.sha256,
    ).digest()


def _click_id_fingerprint(name: str, value: str, settings: Settings) -> str:
    key = hmac.new(
        _cookie_signing_key(settings),
        b"trustedrouter-attribution-click-fingerprint-v1",
        hashlib.sha256,
    ).digest()
    return hmac.new(
        key,
        f"{name}:{value}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _click_id_log_fields(touch: dict[str, str]) -> dict[str, str]:
    return {name: value for name in _CLICK_FINGERPRINT_FIELDS if (value := touch.get(name))}


def _cookie_expired(created_at: str) -> bool:
    try:
        created = dt.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.UTC)
    age = (dt.datetime.now(dt.UTC) - created).total_seconds()
    return age < 0 or age > ATTRIBUTION_COOKIE_MAX_AGE


def _google_click_expires_at(context: AttributionContext) -> str:
    captured_at = context.last_touch.get("captured_at") or context.created_at
    try:
        captured = dt.datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    except ValueError:
        captured = dt.datetime.now(dt.UTC)
    if captured.tzinfo is None:
        captured = captured.replace(tzinfo=dt.UTC)
    return (
        (captured.astimezone(dt.UTC) + dt.timedelta(seconds=ATTRIBUTION_COOKIE_MAX_AGE))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _age_seconds(earlier: str, later: str) -> float:
    try:
        start = dt.datetime.fromisoformat(earlier.replace("Z", "+00:00"))
        end = dt.datetime.fromisoformat(later.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if start.tzinfo is None:
        start = start.replace(tzinfo=dt.UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=dt.UTC)
    return max(0.0, (end - start).total_seconds())


def _wall_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _seconds_to_retention(signup_at: str, now: dt.datetime) -> float:
    """Seconds from `now` until a call made then claims retained usage: to
    the fraction of a second, on either wire, since a gate closed any
    longer would shut out a call that counts."""
    try:
        signup = dt.datetime.fromisoformat(signup_at.replace("Z", "+00:00"))
        if signup.tzinfo is None:
            signup = signup.replace(tzinfo=dt.UTC)
        eligible = signup + dt.timedelta(seconds=RETENTION_MILESTONE_SECONDS)
    except (ValueError, OverflowError):
        # A claim reads a signup it cannot use as just made (_age_seconds).
        return float(RETENTION_MILESTONE_SECONDS)
    return (eligible - now).total_seconds()


def request_visitor_fingerprint(request: Request) -> str | None:
    """The anonymous_fingerprint this visitor's events carry, or None when we do not track them."""
    context = getattr(request.state, "acquisition_attribution", None)
    return None if context is None else _fingerprint(context.anonymous_id)


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _usage_check_due(workspace_id: str) -> bool:
    now = time.monotonic()
    with _usage_check_lock:
        check_after = _usage_check_after.get(workspace_id)
        if check_after is not None and check_after > now:
            _usage_check_after.move_to_end(workspace_id)
            return False
        _usage_check_after.pop(workspace_id, None)
        return True


def _defer_usage_check(workspace_id: str, seconds: float, *, anchor: float | None = None) -> None:
    """Close the gate for `seconds` from `anchor`, a time.monotonic() reading
    taken when they were measured, or from now."""
    with _usage_check_lock:
        start = time.monotonic() if anchor is None else anchor
        _usage_check_after[workspace_id] = start + (seconds if seconds > 0 else 1)
        _usage_check_after.move_to_end(workspace_id)
        while len(_usage_check_after) > _USAGE_CHECK_CACHE_MAX:
            _usage_check_after.popitem(last=False)


def _clear_usage_check(workspace_id: str) -> None:
    with _usage_check_lock:
        _usage_check_after.pop(workspace_id, None)
