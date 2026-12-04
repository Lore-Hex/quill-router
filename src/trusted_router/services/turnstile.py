"""Cloudflare Turnstile: a human check before a wallet session can make the
service send an email verification code, and before a wallet can create an
account.

Wallet accounts cost nothing to create and are scriptable, so in "enforce"
mode (settings.turnstile_mode) every code request from a wallet (metamask)
session must carry a Turnstile token, on both request routes. Google and
GitHub sessions are not challenged: their address is provider-verified.

Wallet sign-up (its own switch, settings.turnstile_wallet_signup, which needs
turnstile_mode "enforce"): a signed SIWE verify that would create an
account must carry a token solved for WALLET_SIGNUP_ACTION
(routes/wallet_oauth.py), so each new wallet account costs one solved check.
The check runs only after the signature proves the caller holds the wallet,
so it reveals nothing about anyone else's address. Every challenge carries
the site key and action (wallet_signup_human_check), the same for every
address, and the browser solves the check before signing: the page itself
is often rendered by the public service, which has no Turnstile settings.
An existing account's token is never sent to Cloudflare, and a failed or
blocked check never stops that account signing in.

The route checks the token right after CSRF and before any address check,
rate-limit count or send, so a failed check costs nothing and reveals
nothing. Verification is one POST to Cloudflare's siteverify with the secret
and the token only (never the visitor's address: no ``remoteip``), bounded at
three seconds. A token passes only when Cloudflare says ``success`` for one of
the service's own hostnames, with this form's action, solved less than five
minutes ago. Siteverify unreachable, slow, answering 5xx or refusing the
secret fails closed for the challenged requests, with one WARNING line and a
fixed reason; the token and the secret are never logged.

"off" (the default) changes nothing: no widget, no third-party script, no
check. "enforce" refuses to start without both keys (config.py).
"""

from __future__ import annotations

import datetime as dt
import enum
import logging
from typing import Any, Final

import httpx

from trusted_router.config import Settings
from trusted_router.domains import configured_control_domains
from trusted_router.storage_models import AuthSession, utcnow

log = logging.getLogger(__name__)

ORIGIN: Final = "https://challenges.cloudflare.com"
SCRIPT_URL: Final = f"{ORIGIN}/turnstile/v0/api.js"
SITEVERIFY_URL: Final = f"{ORIGIN}/turnstile/v0/siteverify"
# The form field the widget adds to the form it sits in.
RESPONSE_FIELD: Final = "cf-turnstile-response"
# The widget's data-action; siteverify echoes it back and it must match, so a
# token solved for another page or site cannot be replayed here.
ACTION: Final = "email-verification"
# The sign-in button's action: a token for one form never passes the other.
WALLET_SIGNUP_ACTION: Final = "wallet-signup"
TIMEOUT_SECONDS: Final = 3.0
MAX_TOKEN_AGE: Final = dt.timedelta(minutes=5)
# A clock a little ahead of ours is not a replay.
_FUTURE_SKEW: Final = dt.timedelta(seconds=60)
# Cloudflare documents tokens of up to 2048 characters.
MAX_TOKEN_LENGTH: Final = 2048

# Tests swap in httpx.MockTransport; production uses the default transport.
_transport: httpx.BaseTransport | None = None


class Verdict(enum.Enum):
    PASSED = "passed"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


def challenged(settings: Settings, session: AuthSession) -> bool:
    """Whether this session must pass the check before a code is sent."""
    return settings.turnstile_mode == "enforce" and session.provider == "metamask"


def wallet_signup_challenged(settings: Settings) -> bool:
    """Whether a wallet must pass the check for its sign-in to create an account."""
    return settings.turnstile_mode == "enforce" and settings.turnstile_wallet_signup == "enforce"


def wallet_signup_human_check(settings: Settings) -> dict[str, str] | None:
    """What every wallet challenge tells the browser to solve, or None when off.

    The same for every address, so a challenge says nothing about whether an
    address has an account.
    """
    if not wallet_signup_challenged(settings):
        return None
    return {"sitekey": settings.turnstile_site_key, "action": WALLET_SIGNUP_ACTION}


def wallet_signin_page_origins(settings: Settings) -> tuple[str, ...]:
    """The origin a page's policy allows for the wallet sign-up widget.

    Only pages whose MetaMask button runs the handshake on this origin
    (Settings.wallet_signin_href is None). A service that serves the wallet
    routes knows its own settings, so it allows the origin only while the
    check is on. The public service renders most pages for the control
    service's routes, holds no Turnstile settings and cannot know, so it
    allows it; the script loads only when a challenge asks for a check.
    """
    if settings.wallet_signin_href is not None:
        return ()
    if settings.service_surface == "public" or wallet_signup_challenged(settings):
        return (ORIGIN,)
    return ()


def own_hostnames(settings: Settings) -> frozenset[str]:
    """The hostnames the email form is served from: each control domain and its www."""
    domains = configured_control_domains(settings)
    return frozenset(domains) | frozenset(f"www.{domain}" for domain in domains)


def verify(
    token: str, settings: Settings, *, action: str = ACTION, now: dt.datetime | None = None,
) -> Verdict:
    token = token.strip()
    if not token or len(token) > MAX_TOKEN_LENGTH:
        return _failed("missing")
    try:
        with httpx.Client(transport=_transport, timeout=TIMEOUT_SECONDS) as client:
            response = client.post(
                SITEVERIFY_URL,
                data={"secret": settings.turnstile_secret_key or "", "response": token},
            )
    except httpx.TimeoutException:
        return _unavailable("timeout")
    except httpx.HTTPError:
        return _unavailable("unreachable")
    if response.status_code >= 500:
        return _unavailable("server_error")
    if response.status_code != 200:
        return _unavailable("bad_status")
    try:
        body: Any = response.json()
    except ValueError:
        return _unavailable("bad_body")
    if not isinstance(body, dict):
        return _unavailable("bad_body")
    codes = body.get("error-codes")
    if isinstance(codes, list) and any(
        code in {"missing-input-secret", "invalid-input-secret"} for code in codes
    ):
        # Our misconfiguration, not the visitor's answer: retrying the
        # challenge cannot help, and the operator needs to hear about it.
        return _unavailable("secret_rejected")
    if body.get("success") is not True:
        return _failed("rejected")
    if body.get("hostname") not in own_hostnames(settings):
        return _failed("hostname")
    if body.get("action") != action:
        return _failed("action")
    solved_at = _timestamp(body.get("challenge_ts"))
    current = now or utcnow()
    if solved_at is None or not (current - MAX_TOKEN_AGE < solved_at <= current + _FUTURE_SKEW):
        return _failed("stale")
    return Verdict.PASSED


def _timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)


def _failed(reason: str) -> Verdict:
    log.info("turnstile.challenge_failed reason=%s", reason, extra={"event": "turnstile.challenge_failed"})
    return Verdict.FAILED


def _unavailable(reason: str) -> Verdict:
    log.warning(
        "turnstile.siteverify_unavailable reason=%s outcome=refused", reason,
        extra={"event": "turnstile.siteverify_unavailable"},
    )
    return Verdict.UNAVAILABLE
