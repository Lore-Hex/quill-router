"""Which email verification codes are sent at all (routes/email_verify.py).

A code goes only to the mailbox, so a code for somebody else's address grants
nothing. What a send can cost is reputation: every message the service sends,
receipts and alerts included, leaves from one SES account, and a code for a
made-up address is a hard bounce. SES reviews an account near a 5% bounce rate
and can pause its sending near 10%. Accounts (wallet accounts in particular)
cost nothing to create, so the per-account and per-recipient caps in the route
do not bound that on their own. These rules do, in the order the route asks:

1. Address (invalid-address page): no code to the service's own domains or
   their subdomains, unless allowlisted; no code to a domain that cannot
   receive mail (services/mail_domain.py, which fails open).
2. Account (rate-limit page, nothing counted): no code for 24 hours to an
   account whose earlier code bounced permanently, nor, unless the account is
   trusted, to the client network that asked for it; and while the bounce
   breaker is open, no code to an account that is not trusted.
3. Budget (rate-limit page): after the route's per-account cap, caps per
   client address and per client network, then one ceiling for the service.
   All are counted before the route's ownership check, so an address that
   already has an account costs the same as a free one.

The route answers every refusal with the page it already returns for that
class, so the response never says which rule fired. Each refusal writes one
line with a fixed reason code and nothing that identifies a person, account,
address or network.

State is the rate-limit store's: counters, and ephemeral markers for the
send-to-requester link, the bounce lockouts and the breaker. Each is one
keyed write or read on one row. Account, network and recipient appear only as
SHA-256 subjects, as in the rate-limit rows.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from ipaddress import IPv6Address, ip_address, ip_network
from typing import Final

from fastapi import Request

from trusted_router.config import Settings
from trusted_router.request_limits import (
    UNTRUSTED_LOAD_BALANCER_SUBJECT,
    fingerprint_subject,
    normalized_client_identity,
)
from trusted_router.services.mail_domain import MailDomain, mail_domain_checker
from trusted_router.storage import STORE
from trusted_router.storage_models import AuthSession, User, utcnow

log = logging.getLogger(__name__)

SEND_WINDOW_SECONDS: Final = 3600
BOUNCE_LOCK_SECONDS: Final = 24 * 3600
# SES reports a bounce within minutes; a day covers any delay.
SEND_LINK_SECONDS: Final = 24 * 3600
BREAKER_WINDOW_SECONDS: Final = 3600
BREAKER_PAUSE_SECONDS: Final = 3600
IPV4_NETWORK_PREFIX: Final = 24
IPV6_NETWORK_PREFIX: Final = 48

# Fixed reason codes, the only variable part of a refusal line.
OWN_DOMAIN: Final = "own_domain"
NO_MAIL_DOMAIN: Final = "no_mail_domain"
ACCOUNT_BOUNCED: Final = "account_bounced"
NETWORK_BOUNCED: Final = "network_bounced"
BREAKER_OPEN: Final = "breaker_open"
IP_RATE: Final = "ip_rate"
NETWORK_RATE: Final = "network_rate"
GLOBAL_RATE: Final = "global_rate"

# Mail the route sends. A permanent bounce of either locks out whoever asked.
ROUTE_MAIL_CLASSES: Final = frozenset({"email_verification", "email_in_use_notice"})
# The breaker and its alert count codes only.
BREAKER_MAIL_CLASS: Final = "email_verification"

_IP_NAMESPACE: Final = "email_verify_send_ip"
_NETWORK_NAMESPACE: Final = "email_verify_send_network"
_GLOBAL_NAMESPACE: Final = "email_verify_send_all"
_GLOBAL_SUBJECT: Final = "all"
_LINK_NAMESPACE: Final = "email_verify_sent_to"
_ACCOUNT_LOCK_NAMESPACE: Final = "email_verify_bounced_account"
_NETWORK_LOCK_NAMESPACE: Final = "email_verify_bounced_network"
_BOUNCE_NAMESPACE: Final = "email_verify_bounces"
_BREAKER_NAMESPACE: Final = "email_verify_breaker"


def current_time() -> dt.datetime:
    return utcnow()


@dataclass(frozen=True)
class ClientSource:
    """Hashed client address and network; None when the surface does not know them."""

    ip_subject: str | None
    network_subject: str | None


def client_source(request: Request, settings: Settings) -> ClientSource:
    identity = normalized_client_identity(request, settings)
    if identity == UNTRUSTED_LOAD_BALANCER_SUBJECT:
        # Every client shares this identity: a cap on it would be a second
        # global ceiling, so only the real one applies.
        return ClientSource(None, None)
    try:
        address = ip_address(identity)
    except ValueError:
        # Local/test peers that are not addresses (TestClient's "testclient").
        return ClientSource(fingerprint_subject(f"ip:{identity}"), None)
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    prefix = IPV4_NETWORK_PREFIX if address.version == 4 else IPV6_NETWORK_PREFIX
    network = ip_network(f"{address}/{prefix}", strict=False)
    return ClientSource(
        fingerprint_subject(f"ip:{address.compressed}"),
        fingerprint_subject(f"net:{network.compressed}"),
    )


def account_subject(user_id: str) -> str:
    # The subject the route's per-account send counter already uses.
    return fingerprint_subject(user_id)


def recipient_subject(email: str) -> str:
    # The subject the route's per-recipient send counter already uses.
    return fingerprint_subject(email.strip().lower())


def _listed(raw: str) -> frozenset[str]:
    return frozenset(
        item.strip().lower().lstrip("@").rstrip(".") for item in raw.split(",") if item.strip()
    )


def is_own_domain(email: str, settings: Settings) -> bool:
    """At one of the service's own domains or a subdomain, and not allowlisted."""
    if email.strip().lower() in _listed(settings.email_verify_own_domain_allowlist):
        return False
    labels = email.rsplit("@", 1)[-1].strip().lower().rstrip(".").split(".")
    own = _listed(settings.email_verify_own_domains)
    return any(".".join(labels[i:]) in own for i in range(len(labels)))


def address_refusal(email: str, settings: Settings) -> str | None:
    if is_own_domain(email, settings):
        return OWN_DOMAIN
    if mail_domain_checker().check(email.rsplit("@", 1)[-1]) is MailDomain.NO_MAIL:
        return NO_MAIL_DOMAIN
    return None


def account_refusal(
    session: AuthSession, user: User, source: ClientSource, at: dt.datetime,
) -> str | None:
    if _marker(_ACCOUNT_LOCK_NAMESPACE, account_subject(user.id), at):
        return ACCOUNT_BOUNCED
    network_locked = source.network_subject is not None and _marker(
        _NETWORK_LOCK_NAMESPACE, source.network_subject, at,
    )
    breaker_open = _marker(_BREAKER_NAMESPACE, _GLOBAL_SUBJECT, at)
    if not (network_locked or breaker_open) or is_trusted_account(session, user):
        return None
    return NETWORK_BOUNCED if network_locked else BREAKER_OPEN


def is_trusted_account(session: AuthSession, user: User) -> bool:
    """The cheapest signs of a paying or verified account; keyed reads only.

    A verified email (which never reaches the send route), phone or identity
    on the user row; a captured PayPal top-up, which is the only writer of
    ``paypal_payer_email_matches``; or a purchase recorded on the session's
    workspace attribution row. Anything else is treated as new.
    """
    if (user.email and user.email_verified) or user.phone_verified or user.identity_verified:
        return True
    if user.paypal_payer_email_matches is not None:
        return True
    if not session.workspace_id:
        return False
    try:
        attribution = STORE.get_acquisition_attribution(session.workspace_id)
    except NotImplementedError:
        # Postgres keeps no acquisition records.
        return False
    return bool(attribution is not None and attribution.first_purchase_at)


def budget_refusal(source: ClientSource, settings: Settings, at: dt.datetime) -> str | None:
    """Spend one send from each cap in turn; the first one that is spent refuses."""

    def spend(namespace: str, subject: str, limit: int) -> bool:
        return STORE.hit_rate_limit(
            namespace=namespace, subject=subject, limit=limit,
            window_seconds=SEND_WINDOW_SECONDS, now=at,
        ).allowed

    if source.ip_subject is not None and not spend(
        _IP_NAMESPACE, source.ip_subject, settings.email_verify_sends_per_ip_per_hour,
    ):
        return IP_RATE
    if source.network_subject is not None and not spend(
        _NETWORK_NAMESPACE, source.network_subject, settings.email_verify_sends_per_network_per_hour,
    ):
        return NETWORK_RATE
    if not spend(_GLOBAL_NAMESPACE, _GLOBAL_SUBJECT, settings.email_verify_sends_per_hour):
        return GLOBAL_RATE
    return None


def record_send(recipient: str, user_id: str, source: ClientSource, at: dt.datetime) -> None:
    """Remember, for a day, who asked for mail to this recipient.

    Keyed by the recipient's hash; the value is the account's and the
    network's hashes. The SES feedback handler reads it on a permanent bounce.
    The mail has already gone, so a failed write only loses the lockout.
    """
    try:
        STORE.put_ephemeral_marker(
            namespace=_LINK_NAMESPACE,
            subject=recipient_subject(recipient),
            value=f"{account_subject(user_id)}|{source.network_subject or ''}",
            ttl_seconds=SEND_LINK_SECONDS,
            now=at,
        )
    except Exception as exc:  # noqa: BLE001 - the send already happened
        log.warning("email_verify.send_link_failed error=%s", type(exc).__name__)


def lock_out_requester(recipient: str, mail_class: str | None, at: dt.datetime | None = None) -> bool:
    """A permanent bounce of mail this route sent: no codes for 24 hours to the
    account (and the network) that asked for it. Idempotent."""
    if mail_class not in ROUTE_MAIL_CLASSES:
        return False
    at = at or current_time()
    link = STORE.get_ephemeral_marker(
        namespace=_LINK_NAMESPACE, subject=recipient_subject(recipient), now=at,
    )
    if not link:
        return False
    account, _, network = link.partition("|")
    for namespace, subject in ((_ACCOUNT_LOCK_NAMESPACE, account), (_NETWORK_LOCK_NAMESPACE, network)):
        if subject:
            STORE.put_ephemeral_marker(
                namespace=namespace, subject=subject, value="bounced",
                ttl_seconds=BOUNCE_LOCK_SECONDS, now=at,
            )
    return True


def count_verification_bounce(settings: Settings, at: dt.datetime | None = None) -> bool:
    """One new permanent bounce of a verification code. True when it trips the breaker.

    The count is per clock hour. Exactly one bounce sees it reach the
    threshold, so each trip opens the breaker for an hour and writes one
    WARNING line, which the alert in infra/email_verification_alerts.tf
    matches. Bounces that keep coming trip it again the next hour.
    """
    at = at or current_time()
    threshold = settings.email_verify_bounce_breaker_threshold
    hit = STORE.hit_rate_limit(
        namespace=_BOUNCE_NAMESPACE, subject=_GLOBAL_SUBJECT, limit=threshold,
        window_seconds=BREAKER_WINDOW_SECONDS, now=at,
    )
    if not (hit.allowed and hit.remaining == 0):
        return False
    STORE.put_ephemeral_marker(
        namespace=_BREAKER_NAMESPACE, subject=_GLOBAL_SUBJECT, value="open",
        ttl_seconds=BREAKER_PAUSE_SECONDS, now=at,
    )
    log.warning(
        "email_verify.breaker_tripped threshold=%d window_seconds=%d pause_seconds=%d",
        threshold, BREAKER_WINDOW_SECONDS, BREAKER_PAUSE_SECONDS,
        extra={"event": "email_verify.breaker_tripped"},
    )
    return True


def log_refusal(reason: str) -> None:
    log.info(
        "email_verify.send_refused reason=%s", reason,
        extra={"event": "email_verify.send_refused", "reason": reason},
    )


def _marker(namespace: str, subject: str, at: dt.datetime) -> bool:
    return STORE.get_ephemeral_marker(namespace=namespace, subject=subject, now=at) is not None
