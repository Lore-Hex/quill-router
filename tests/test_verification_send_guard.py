"""The email verification send's defenses, over HTTP (services/verification_send_guard.py).

Each rule is driven through the real route (wallet and non-wallet sessions)
and, for bounces, a real SES feedback notification through the real SNS
handler. DNS is a fake (tests/conftest.py installs one that accepts every
domain; tests here install their own). The clock is fixed and moved by hand,
so hourly windows never straddle a boundary by accident.

What is held:
  A. a domain that cannot take mail: the invalid-address page, nothing sent,
     nothing counted; a resolver failure sends as before;
  B. the service's own domains: the invalid-address page unless allowlisted;
  C. per client address and per client network caps, spent before the
     ownership check exactly as the per-account cap is;
  D. the service-wide ceiling; a permanent bounce locks the account (and its
     network) out for a day; the bounce breaker;
  and every refusal answers the page the route already gave for its class,
  with a log line that names a fixed reason and nothing else.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.wallet_email_helpers import WalletMailbox
from trusted_router import storage_rate_limits
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.request_limits import UNTRUSTED_LOAD_BALANCER_SUBJECT
from trusted_router.routes import email_verify
from trusted_router.services import mail_domain
from trusted_router.services import verification_send_guard as send_guard
from trusted_router.services.mail_domain import DomainNotFound, MailDomainChecker
from trusted_router.storage import STORE
from trusted_router.storage_models import AcquisitionAttribution, AuthSession, User

GUARD_LOGGER = send_guard.log.name
INVALID = "Enter a valid, non-disposable email address."
TOO_MANY = "Too many verification emails. Try again in an hour."
START = dt.datetime(2026, 12, 2, 10, 15, tzinfo=dt.UTC)
_wallets = itertools.count(1)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += dt.timedelta(**delta)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """One clock for the guard and for every rate-limit counter, the route's own included."""
    fixed = Clock()
    monkeypatch.setattr(send_guard, "current_time", fixed)
    monkeypatch.setattr(storage_rate_limits, "utcnow", fixed)
    return fixed


@pytest.fixture
def mailbox(monkeypatch: pytest.MonkeyPatch) -> WalletMailbox:
    box = WalletMailbox()
    monkeypatch.setattr(email_verify, "get_email_service", lambda _settings: box)
    return box


@pytest.fixture
def guard_log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger=GUARD_LOGGER)
    return caplog


def refusals(caplog: pytest.LogCaptureFixture) -> list[str]:
    lines = [r.getMessage() for r in caplog.records if r.name == GUARD_LOGGER]
    prefix = "email_verify.send_refused reason="
    return [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]


def make_app(**overrides: Any) -> FastAPI:
    return create_app(Settings(environment="local", **overrides), init_observability=False)


def install_dns(table: dict[tuple[str, str], Any]) -> list[tuple[str, str]]:
    """A fresh process checker over a table; domains not in it have an MX."""
    calls: list[tuple[str, str]] = []

    def lookup(name: str, rdtype: str, _timeout: float) -> tuple[str, ...]:
        calls.append((name, rdtype))
        answer = table.get((name, rdtype))
        if answer is None:
            answer = ("10 mx.mail.test.",) if rdtype == "MX" else ()
        if isinstance(answer, BaseException):
            raise answer
        return tuple(answer)

    mail_domain.set_mail_domain_checker(MailDomainChecker(lookup))
    return calls


@dataclass
class Browser:
    """One signed-in session, from one client address."""

    client: TestClient
    user: User
    session: AuthSession

    @property
    def path(self) -> str:
        return "/auth/wallet/email" if self.session.provider == "metamask" else "/auth/verify-email/request"

    def ask(self, email: str | None = None, **kwargs: Any) -> httpx.Response:
        address = email if email is not None else (self.user.email or "")
        csrf = email_verify._attach_csrf_token(self.session)
        return self.client.post(self.path, data={"email": address, "csrf_token": csrf}, **kwargs)


def _browser(app: FastAPI, ip: str, user: User, provider: str, label: str, workspace_id: str | None) -> Browser:
    raw, session = STORE.create_auth_session(
        user_id=user.id, provider=provider, label=label, ttl_seconds=3600,
        workspace_id=workspace_id, state="active",
    )
    client = TestClient(app, client=(ip, 50000))
    client.cookies.set("tr_session", raw)
    return Browser(client, user, session)


def wallet(app: FastAPI, ip: str, *, paypal: bool = False, purchased: bool = False) -> Browser:
    address = "0x" + f"{next(_wallets):040x}"
    user = STORE.create_wallet_user(address)
    workspace_id = STORE.list_workspaces_for_user(user.id)[0].id
    if paypal:
        user = STORE.set_user_paypal_payer_match(user.id, True) or user
    if purchased:
        assert STORE.create_acquisition_attribution(AcquisitionAttribution(
            workspace_id=workspace_id, anonymous_id="anonymous", first_touch={}, last_touch={},
            signup_provider="metamask", purchase_count=1, first_purchase_at="2026-11-30T00:00:00Z",
        ))
    return _browser(app, ip, user, "metamask", address, workspace_id)


def email_account(app: FastAPI, ip: str, email: str, *, verified: bool = False) -> Browser:
    user = STORE.ensure_user(str(uuid.uuid4()), email=email, email_verified=verified)
    return _browser(app, ip, user, "google", email, None)


def ses_feedback(
    client: TestClient, recipient: str, *, bounce_type: str = "Permanent",
    mail_class: str = "email_verification", message_id: str | None = None,
    subtype: str = "General",
) -> None:
    message = {
        "notificationType": "Bounce",
        "bounce": {
            "bounceType": bounce_type,
            "bounceSubType": subtype,
            "feedbackId": "feedback-1",
            "bouncedRecipients": [{"emailAddress": recipient}],
        },
        "mail": {"messageId": "ses-message-1", "tags": {"mail_class": [mail_class]}},
    }
    envelope = {
        "Type": "Notification",
        "MessageId": message_id or uuid.uuid4().hex,
        # The real ses-feedback topic (infra/ses_notices.tf), which the SNS
        # topic allowlist in the companion change accepts.
        "TopicArn": "arn:aws:sns:us-east-1:330422590279:ses-feedback",
        "Message": json.dumps(message),
        "Timestamp": "2026-12-02T10:15:00Z",
        "SignatureVersion": "1",
        "Signature": "fake",
        "SigningCertURL": "https://sns.us-east-1.amazonaws.com/SimpleNotificationService-x.pem",
    }
    with patch("trusted_router.routes.ses_notifications.verify_sns_message"):
        response = client.post("/internal/ses/notifications", json=envelope)
    assert response.status_code == 200, response.text


def normalized(response: httpx.Response) -> tuple[int, str, str | None]:
    body = re.sub(r'name="csrf_token" value="[^"]+"', 'name="csrf_token" value="CSRF"', response.text)
    body = re.sub(r"0x[0-9a-f]{40}", "WALLET", body)
    return response.status_code, body, response.headers.get("content-type")


# ── A. Domains that cannot receive mail ─────────────────────────────────────


def test_a_domain_that_takes_no_mail_gets_the_invalid_page_and_counts_nothing(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    install_dns({
        ("made-up.example", "MX"): DomainNotFound(),
        ("null-mx.example", "MX"): ("0 .",),
        ("bare.example", "MX"): (),
    })
    browser = wallet(make_app(), "198.18.0.1")
    for address in ("someone@made-up.example", "someone@null-mx.example", "someone@bare.example"):
        response = browser.ask(address)
        assert response.status_code == 400, response.text
        assert INVALID in response.text
    assert mailbox.sent == []
    assert refusals(guard_log) == ["no_mail_domain"] * 3
    # Nothing was counted: the account and its client still have every send.
    for n in range(5):
        assert browser.ask(f"user{n}@good.example").status_code == 200
    assert len(mailbox.sent) == 5


def test_an_address_record_alone_still_gets_a_code(clock: Clock, mailbox: WalletMailbox) -> None:
    install_dns({("a-only.example", "MX"): (), ("a-only.example", "A"): ("192.0.2.1",)})
    assert wallet(make_app(), "198.18.0.1").ask("someone@a-only.example").status_code == 200
    assert [message.to for message in mailbox.sent] == ["someone@a-only.example"]


def test_a_resolver_timeout_sends_as_before_and_logs(
    clock: Clock, mailbox: WalletMailbox, caplog: pytest.LogCaptureFixture,
) -> None:
    calls = install_dns({("slow.example", "MX"): TimeoutError("no answer")})
    caplog.set_level(logging.INFO, logger=mail_domain.log.name)
    browser = wallet(make_app(), "198.18.0.1")
    for n in range(5):
        assert browser.ask(f"user{n}@slow.example").status_code == 200
    assert len(mailbox.sent) == 5
    failures = [r.getMessage() for r in caplog.records if r.name == mail_domain.log.name]
    assert failures == ["mail_domain.lookup_failed reason=timeout error=TimeoutError outcome=send"] * 5
    assert len(calls) == 5  # never cached
    # The other limits still apply to a send that failed open.
    assert browser.ask("user9@slow.example").status_code == 429


def test_a_refused_domain_is_answered_from_the_cache(clock: Clock, mailbox: WalletMailbox) -> None:
    calls = install_dns({("made-up.example", "MX"): DomainNotFound()})
    browser = wallet(make_app(), "198.18.0.1")
    assert browser.ask("one@made-up.example").status_code == 400
    assert browser.ask("two@made-up.example").status_code == 400
    assert calls == [("made-up.example", "MX")]


# ── B. The service's own domains ────────────────────────────────────────────


@pytest.mark.parametrize("address", [
    "help@trustedrouter.com",
    "Someone@TrustedRouter.COM",
    "alerts@alerts.trustedrouter.com",
    "notices@notices.trustedrouter.com",
    "anyone@quillrouter.com",
    "anyone@nytokenexchange.com",
    "anyone@mail.nytokenexchange.com",
    "anyone@allyrouter.com",
])
def test_the_services_own_domains_get_the_invalid_page_without_a_lookup(
    address: str, clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    calls = install_dns({})
    response = wallet(make_app(), "198.18.0.1").ask(address)
    assert response.status_code == 400 and INVALID in response.text
    assert mailbox.sent == [] and calls == []
    assert refusals(guard_log) == ["own_domain"]


@pytest.mark.parametrize("address", [
    "anyone@nottrustedrouter.com", "anyone@trustedrouter.com.example.org", "anyone@trustedrouter.co",
])
def test_lookalike_domains_are_not_the_services_own(address: str, clock: Clock, mailbox: WalletMailbox) -> None:
    assert wallet(make_app(), "198.18.0.1").ask(address).status_code == 200


def test_an_allowlisted_operator_test_address_gets_a_code(clock: Clock, mailbox: WalletMailbox) -> None:
    app = make_app(email_verify_own_domain_allowlist=" Ops-Test@TrustedRouter.com , qa@quillrouter.com")
    assert wallet(app, "198.18.0.1").ask("ops-test@trustedrouter.com").status_code == 200
    assert wallet(app, "198.18.1.1").ask("qa@quillrouter.com").status_code == 200
    assert wallet(app, "198.18.2.1").ask("someone-else@trustedrouter.com").status_code == 400
    assert [message.to for message in mailbox.sent] == ["ops-test@trustedrouter.com", "qa@quillrouter.com"]


def test_own_domains_on_a_non_wallet_account(clock: Clock, mailbox: WalletMailbox) -> None:
    app = make_app()
    # Not yet verified: refused like any unusable address.
    unverified = email_account(app, "198.18.0.1", "someone@trustedrouter.com")
    assert unverified.ask().status_code == 400
    # Already verified there: unaffected, the route says so as before.
    verified = email_account(app, "198.18.1.1", "help@trustedrouter.com", verified=True)
    response = verified.ask(follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/console/account/preferences"
    assert mailbox.sent == []


# ── C. Per client address and per client network ────────────────────────────


def test_five_sends_per_client_address_an_hour_across_accounts(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app()
    first, second = wallet(app, "198.18.0.7"), wallet(app, "198.18.0.7")
    for n in range(3):
        assert first.ask(f"first{n}@example.org").status_code == 200
    for n in range(2):
        assert second.ask(f"second{n}@example.org").status_code == 200
    refused = second.ask("second9@example.org")
    assert refused.status_code == 429 and TOO_MANY in refused.text
    assert refusals(guard_log) == ["ip_rate"]
    assert len(mailbox.sent) == 5
    # Another client on another network is not affected; the next hour resets it.
    assert wallet(app, "198.18.1.7").ask("other@example.org").status_code == 200
    clock.advance(hours=1)
    assert second.ask("second8@example.org").status_code == 200


def test_twenty_sends_per_ipv4_slash_24_an_hour(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app()
    for host in range(1, 5):
        browser = wallet(app, f"198.18.0.{host}")
        for n in range(5):
            assert browser.ask(f"host{host}-{n}@example.org").status_code == 200
    assert len(mailbox.sent) == 20
    refused = wallet(app, "198.18.0.200").ask("one-more@example.org")
    assert refused.status_code == 429 and TOO_MANY in refused.text
    assert refusals(guard_log) == ["network_rate"]
    assert wallet(app, "198.18.1.1").ask("next-door@example.org").status_code == 200


def test_ipv6_clients_share_a_slash_48(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app(email_verify_sends_per_network_per_hour=2)
    assert wallet(app, "2001:db8:1:1::1").ask("a@example.org").status_code == 200
    assert wallet(app, "2001:db8:1:ffff::2").ask("b@example.org").status_code == 200
    assert wallet(app, "2001:db8:1:2::3").ask("c@example.org").status_code == 429
    assert wallet(app, "2001:db8:2::1").ask("d@example.org").status_code == 200
    assert refusals(guard_log) == ["network_rate"]


def test_a_taken_address_spends_the_client_budget_like_a_free_one(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app()
    STORE.ensure_user(str(uuid.uuid4()), email="taken@example.org", email_verified=True)
    taker = wallet(app, "198.18.0.7")
    taken = [taker.ask("taken@example.org") for _ in range(5)]
    assert [response.status_code for response in taken] == [200] * 5
    assert [message.mail_class for message in mailbox.sent] == ["email_in_use_notice"] * 5
    # The in-use path spent the client's five sends: the next account there is refused.
    assert wallet(app, "198.18.0.7").ask("free@example.org").status_code == 429
    assert refusals(guard_log) == ["ip_rate"]
    # And the page for a taken address is the page for a free one.
    free = wallet(app, "198.18.1.7").ask("free@example.org")

    def shape(response: httpx.Response, address: str) -> str:
        return re.sub(r'value="[^"]*"', 'value=""', response.text).replace(address, "EMAIL")

    assert free.status_code == taken[0].status_code == 200
    assert shape(free, "free@example.org") == shape(taken[0], "taken@example.org")


def test_a_non_wallet_session_is_counted_by_client_too(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app(email_verify_sends_per_ip_per_hour=1)
    assert email_account(app, "198.18.0.7", "first@example.org").ask().status_code == 200
    assert email_account(app, "198.18.0.7", "second@example.org").ask().status_code == 429
    assert refusals(guard_log) == ["ip_rate"]


def test_an_untrusted_front_door_skips_the_client_caps(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every client of a surface that cannot see client addresses shares one
    identity (rate_limit_client_ip_mode=untrusted); a cap on it would refuse
    everybody, so only the per-account caps and the ceiling apply."""
    monkeypatch.setattr(
        send_guard, "normalized_client_identity",
        lambda _request, _settings: UNTRUSTED_LOAD_BALANCER_SUBJECT,
    )
    app = make_app(email_verify_sends_per_hour=7)
    first, second = wallet(app, "198.18.0.7"), wallet(app, "198.18.0.7")
    for n in range(5):
        assert first.ask(f"first{n}@example.org").status_code == 200
    for n in range(2):
        assert second.ask(f"second{n}@example.org").status_code == 200
    assert second.ask("second9@example.org").status_code == 429
    assert refusals(guard_log) == ["global_rate"]


# ── D. Service-wide ceiling ─────────────────────────────────────────────────


def test_the_service_wide_ceiling(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    assert Settings(environment="local").email_verify_sends_per_hour == 60
    app = make_app(email_verify_sends_per_hour=3)
    for n in range(3):
        assert wallet(app, f"198.18.{n}.1").ask(f"user{n}@example.org").status_code == 200
    refused = wallet(app, "198.18.9.1").ask("user9@example.org")
    assert refused.status_code == 429 and TOO_MANY in refused.text
    assert refusals(guard_log) == ["global_rate"]
    clock.advance(hours=1)
    assert wallet(app, "198.18.10.1").ask("user10@example.org").status_code == 200


# ── D. A permanent bounce locks out who asked ───────────────────────────────


def moved(browser: Browser, app: FastAPI, ip: str) -> Browser:
    """The same session from another client address."""
    client = TestClient(app, client=(ip, 50000))
    client.cookies.set("tr_session", browser.client.cookies["tr_session"])
    return Browser(client, browser.user, browser.session)


def test_a_permanent_bounce_locks_the_account_out_for_an_hour_and_its_network_for_a_day(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app()
    asker = wallet(app, "198.18.0.7")
    assert asker.ask("gone@example.org").status_code == 200
    neighbour = wallet(app, "198.18.0.8")
    elsewhere = wallet(app, "198.18.1.9")
    trusted_neighbour = wallet(app, "198.18.0.9", paypal=True)

    ses_feedback(asker.client, "Gone@Example.org")

    assert asker.ask("next@example.org").status_code == 429
    assert neighbour.ask("neighbour@example.org").status_code == 429
    assert refusals(guard_log) == ["account_bounced", "network_bounced"]
    # Another network, and a trusted account on the same one, are not affected.
    assert elsewhere.ask("elsewhere@example.org").status_code == 200
    assert trusted_neighbour.ask("trusted@example.org").status_code == 200
    clock.advance(minutes=59)
    assert asker.ask("still@example.org").status_code == 429
    # The other accounts on the network stay locked out for the day.
    clock.advance(hours=23)
    assert neighbour.ask("neighbour@example.org").status_code == 429
    clock.advance(minutes=1, seconds=1)
    assert neighbour.ask("neighbour@example.org").status_code == 200


def test_the_account_that_bounced_can_ask_again_after_an_hour_from_the_same_network(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    """The page says "Try again in an hour"; one mistyped address costs that
    much, not a day, even from the network it locked."""
    app = make_app()
    asker = wallet(app, "198.18.0.7")
    assert asker.ask("typo@example.org").status_code == 200
    ses_feedback(asker.client, "typo@example.org")
    refused = asker.ask("right@example.org")
    assert refused.status_code == 429 and TOO_MANY in refused.text
    clock.advance(minutes=59, seconds=59)
    assert asker.ask("right@example.org").status_code == 429
    clock.advance(seconds=1)
    assert asker.ask("right@example.org").status_code == 200
    assert refusals(guard_log) == ["account_bounced", "account_bounced"]
    # Its neighbours on that network are still held.
    assert wallet(app, "198.18.0.8").ask("neighbour@example.org").status_code == 429


def test_the_account_lock_holds_trusted_accounts_too(clock: Clock, mailbox: WalletMailbox) -> None:
    app = make_app()
    paying = wallet(app, "198.18.0.7", paypal=True)
    assert paying.ask("typo@example.org").status_code == 200
    ses_feedback(paying.client, "typo@example.org")
    assert paying.ask("right@example.org").status_code == 429
    clock.advance(hours=1)
    assert paying.ask("right@example.org").status_code == 200


def test_a_refused_request_does_not_spend_the_account_counter(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app()
    asker = wallet(app, "198.18.0.7")
    assert asker.ask("gone@example.org").status_code == 200
    ses_feedback(asker.client, "gone@example.org")
    neighbour = wallet(app, "198.18.0.8")
    for n in range(3):
        assert neighbour.ask(f"held{n}@example.org").status_code == 429
    assert refusals(guard_log) == ["network_bounced"] * 3
    # Within the same hour, from another network, all five sends are left.
    elsewhere = moved(neighbour, app, "198.18.1.8")
    for n in range(5):
        assert elsewhere.ask(f"free{n}@example.org").status_code == 200
    assert elsewhere.ask("free9@example.org").status_code == 429


def test_a_bounce_from_the_ses_suppression_list_locks_nobody_and_feeds_no_breaker(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    """SES refused the send itself: nothing was delivered and no reputation
    was spent, and the person may own an address that once bounced."""
    app = make_app()
    asker = wallet(app, "198.18.0.7")
    assert asker.ask("listed@example.org").status_code == 200
    for n in range(5):
        ses_feedback(asker.client, "listed@example.org", subtype="OnAccountSuppressionList",
                     message_id=f"listed-{n}")
    assert _breaker_lines(guard_log) == []
    assert asker.ask("next@example.org").status_code == 200
    assert wallet(app, "198.18.0.8").ask("neighbour@example.org").status_code == 200
    # The address is still suppressed for every later send, as before.
    assert STORE.is_email_blocked("listed@example.org")


def test_the_in_use_notice_bouncing_locks_out_who_asked(clock: Clock, mailbox: WalletMailbox) -> None:
    app = make_app()
    STORE.ensure_user(str(uuid.uuid4()), email="taken@example.org", email_verified=True)
    asker = wallet(app, "198.18.0.7")
    assert asker.ask("taken@example.org").status_code == 200
    ses_feedback(asker.client, "taken@example.org", mail_class="email_in_use_notice")
    assert asker.ask("next@example.org").status_code == 429


@pytest.mark.parametrize(
    ("bounce_type", "mail_class"),
    [
        ("Transient", "email_verification"),
        ("Undetermined", "email_verification"),
        # No bounce type at all: the handler still suppresses the address,
        # but only a bounce SES calls Permanent locks anybody out.
        ("", "email_verification"),
        ("Permanent", "receipt"),
    ],
)
def test_other_bounces_lock_nobody(
    bounce_type: str, mail_class: str, clock: Clock, mailbox: WalletMailbox,
) -> None:
    app = make_app()
    asker = wallet(app, "198.18.0.7")
    assert asker.ask("soft@example.org").status_code == 200
    ses_feedback(asker.client, "soft@example.org", bounce_type=bounce_type, mail_class=mail_class)
    assert asker.ask("next@example.org").status_code == 200
    assert wallet(app, "198.18.0.8").ask("neighbour@example.org").status_code == 200


def test_the_send_link_holds_hashes_only(clock: Clock, mailbox: WalletMailbox) -> None:
    app = make_app()
    asker = wallet(app, "198.18.0.7")
    assert asker.ask("gone@example.org").status_code == 200
    markers: dict[tuple[str, str], tuple[str, int]] = STORE.target.rate_limit_store.markers  # type: ignore[attr-defined]
    stored = json.dumps([[*key, value] for key, (value, _expiry) in markers.items()])
    assert len(markers) == 1
    for plaintext in ("gone@example.org", "198.18.0", asker.user.id):
        assert plaintext not in stored
    ((namespace, subject), (value, expiry)), = markers.items()
    assert namespace == "email_verify_sent_to"
    assert subject == send_guard.recipient_subject("gone@example.org")
    assert value.split("|")[0] == send_guard.account_subject(asker.user.id)
    assert expiry == int(START.timestamp()) + 24 * 3600
    # Past a day the link is gone, and a late bounce locks nobody.
    clock.advance(hours=24, seconds=1)
    ses_feedback(asker.client, "gone@example.org")
    assert asker.ask("next@example.org").status_code == 200


# ── D. The bounce breaker ───────────────────────────────────────────────────


def _breaker_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.name == GUARD_LOGGER and r.getMessage().startswith("email_verify.breaker_tripped")
    ]


def test_the_breaker_trips_at_the_threshold_pauses_new_accounts_logs_once_and_clears(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app()
    feed = TestClient(app)
    for n in range(4):
        ses_feedback(feed, f"made-up{n}@example.org", message_id=f"bounce-{n}")
    assert _breaker_lines(guard_log) == []
    assert wallet(app, "198.18.0.1").ask("before@example.org").status_code == 200

    # Bounces that do not count: transient, another mail class, an SNS redelivery.
    ses_feedback(feed, "soft@example.org", bounce_type="Transient")
    ses_feedback(feed, "receipt@example.org", mail_class="receipt")
    ses_feedback(feed, "made-up0@example.org", message_id="bounce-0")
    assert _breaker_lines(guard_log) == []

    ses_feedback(feed, "made-up4@example.org")
    tripped = _breaker_lines(guard_log)
    assert [r.getMessage() for r in tripped] == [
        "email_verify.breaker_tripped threshold=5 window_seconds=3600 pause_seconds=3600"
    ]
    assert tripped[0].levelno == logging.WARNING
    ses_feedback(feed, "made-up5@example.org")
    assert len(_breaker_lines(guard_log)) == 1

    # New accounts, wallet or not, are paused; trusted ones are not.
    assert wallet(app, "198.18.1.1").ask("paused@example.org").status_code == 429
    assert email_account(app, "198.18.2.1", "paused@example.org").ask().status_code == 429
    assert wallet(app, "198.18.3.1", paypal=True).ask("paid@example.org").status_code == 200
    assert wallet(app, "198.18.4.1", purchased=True).ask("bought@example.org").status_code == 200
    assert refusals(guard_log) == ["breaker_open", "breaker_open"]

    clock.advance(minutes=59)
    assert wallet(app, "198.18.5.1").ask("paused@example.org").status_code == 429
    clock.advance(minutes=1)
    assert wallet(app, "198.18.6.1").ask("after@example.org").status_code == 200


def test_the_breaker_threshold_is_a_setting(clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture) -> None:
    assert Settings(environment="local").email_verify_bounce_breaker_threshold == 5
    app = make_app(email_verify_bounce_breaker_threshold=2)
    feed = TestClient(app)
    ses_feedback(feed, "a@example.org")
    assert _breaker_lines(guard_log) == []
    ses_feedback(feed, "b@example.org")
    assert len(_breaker_lines(guard_log)) == 1
    assert wallet(app, "198.18.0.1").ask("paused@example.org").status_code == 429


def test_the_breaker_counts_verification_codes_only_not_in_use_notices(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app()
    feed = TestClient(app)
    for n in range(6):
        ses_feedback(feed, f"owner{n}@example.org", mail_class="email_in_use_notice")
    assert _breaker_lines(guard_log) == []
    assert wallet(app, "198.18.0.1").ask("open@example.org").status_code == 200


def _trip_breaker(app: FastAPI) -> None:
    feed = TestClient(app)
    for n in range(5):
        ses_feedback(feed, f"made-up{n}@example.org")


@pytest.mark.parametrize("signal", ["phone", "identity"])
def test_a_verified_phone_or_identity_is_trusted_through_the_breaker(
    signal: str, clock: Clock, mailbox: WalletMailbox,
) -> None:
    app = make_app()
    _trip_breaker(app)
    browser = wallet(app, "198.18.0.1")
    assert browser.ask("before@example.org").status_code == 429
    user = STORE.get_user(browser.user.id)
    assert user is not None
    if signal == "phone":
        user.phone_verified = True
    else:
        user.identity_status = "approved"
    assert browser.ask("after@example.org").status_code == 200


def test_a_paypal_payer_mismatch_is_not_trust(clock: Clock, mailbox: WalletMailbox) -> None:
    """A capture whose payer email did not match is a fraud tripwire."""
    app = make_app()
    _trip_breaker(app)
    browser = wallet(app, "198.18.0.1")
    assert STORE.set_user_paypal_payer_match(browser.user.id, False) is not None
    assert browser.ask("mismatch@example.org").status_code == 429


def test_a_purchase_counts_only_on_a_workspace_the_account_owns(clock: Clock, mailbox: WalletMailbox) -> None:
    app = make_app()
    _trip_breaker(app)
    payer = wallet(app, "198.18.0.1", purchased=True)
    assert payer.ask("payer@example.org").status_code == 200
    # Another account whose session names the payer's workspace gains nothing.
    address = "0x" + f"{next(_wallets):040x}"
    borrower = STORE.create_wallet_user(address)
    visitor = _browser(app, "198.18.1.1", borrower, "metamask", address, payer.session.workspace_id)
    assert visitor.ask("borrowed@example.org").status_code == 429


def _ceiling_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.name == GUARD_LOGGER and r.getMessage().startswith("email_verify.global_ceiling_reached")
    ]


def test_the_ceiling_logs_one_warning_per_clock_hour(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app(email_verify_sends_per_hour=1)
    assert wallet(app, "198.18.0.1").ask("first@example.org").status_code == 200
    for n in range(3):
        assert wallet(app, f"198.18.{n + 1}.1").ask(f"over{n}@example.org").status_code == 429
    lines = _ceiling_lines(guard_log)
    assert [r.getMessage() for r in lines] == ["email_verify.global_ceiling_reached limit=1 window_seconds=3600"]
    assert lines[0].levelno == logging.WARNING
    assert refusals(guard_log) == ["global_rate"] * 3
    clock.advance(hours=1)
    assert wallet(app, "198.18.9.1").ask("next-hour@example.org").status_code == 200
    assert wallet(app, "198.18.10.1").ask("next-over@example.org").status_code == 429
    assert len(_ceiling_lines(guard_log)) == 2


def test_trusted_accounts_count_toward_the_ceiling_but_are_never_refused_by_it(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app(email_verify_sends_per_hour=2)
    # A trusted send spends the ceiling like any other...
    assert wallet(app, "198.18.0.1", paypal=True).ask("paid@example.org").status_code == 200
    assert wallet(app, "198.18.1.1").ask("new1@example.org").status_code == 200
    assert wallet(app, "198.18.2.1").ask("new2@example.org").status_code == 429
    # ...and passes once it is spent.
    assert wallet(app, "198.18.3.1", paypal=True).ask("paid2@example.org").status_code == 200
    assert wallet(app, "198.18.4.1", purchased=True).ask("bought@example.org").status_code == 200
    assert refusals(guard_log) == ["global_rate"]


# ── Every refusal reads like the page the route already gave ────────────────


def test_every_refusal_answers_the_existing_page_for_its_class(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    pages: dict[str, tuple[int, str, str | None]] = {}

    def scenario(name: str, **overrides: Any) -> FastAPI:
        STORE.reset()
        clock.now = START
        return make_app(**overrides)

    app = scenario("user_rate")
    browser = wallet(app, "198.18.0.1")
    for n in range(5):
        assert browser.ask(f"user{n}@example.org").status_code == 200
    pages["user_rate"] = normalized(browser.ask("user9@example.org"))

    app = scenario("ip_rate", email_verify_sends_per_ip_per_hour=1)
    wallet(app, "198.18.1.1").ask("first@example.org")
    pages["ip_rate"] = normalized(wallet(app, "198.18.1.1").ask("second@example.org"))

    app = scenario("network_rate", email_verify_sends_per_network_per_hour=1)
    wallet(app, "198.18.2.1").ask("first@example.org")
    pages["network_rate"] = normalized(wallet(app, "198.18.2.2").ask("second@example.org"))

    app = scenario("global_rate", email_verify_sends_per_hour=1)
    wallet(app, "198.18.3.1").ask("first@example.org")
    pages["global_rate"] = normalized(wallet(app, "198.18.4.1").ask("second@example.org"))

    app = scenario("bounced")
    asker = wallet(app, "198.18.5.1")
    asker.ask("gone@example.org")
    ses_feedback(asker.client, "gone@example.org")
    pages["account_bounced"] = normalized(asker.ask("next@example.org"))
    pages["network_bounced"] = normalized(wallet(app, "198.18.5.2").ask("next@example.org"))

    app = scenario("breaker_open")
    for n in range(5):
        ses_feedback(TestClient(app), f"made-up{n}@example.org")
    pages["breaker_open"] = normalized(wallet(app, "198.18.6.1").ask("next@example.org"))

    assert refusals(guard_log) == [
        "ip_rate", "network_rate", "global_rate", "account_bounced", "network_bounced", "breaker_open",
    ]
    reference = pages["user_rate"]
    assert reference[0] == 429 and TOO_MANY in reference[1]
    assert {name: page == reference for name, page in pages.items()} == {name: True for name in pages}

    # The invalid-address class: malformed, disposable, own domain, no mail.
    sent_before = len(mailbox.sent)
    app = scenario("invalid")
    install_dns({("made-up.example", "MX"): DomainNotFound()})
    browser = wallet(app, "198.18.7.1")
    invalid = {
        name: normalized(browser.ask(address))
        for name, address in {
            "malformed": "someone@made@example.org",
            "disposable": "someone@qtymail.com",
            "own_domain": "someone@trustedrouter.com",
            "no_mail_domain": "someone@made-up.example",
        }.items()
    }
    assert {page[0] for page in invalid.values()} == {400}
    assert len(set(invalid.values())) == 1
    assert INVALID in invalid["malformed"][1]
    assert len(mailbox.sent) == sent_before


def test_refusal_lines_name_a_reason_and_nothing_else(
    clock: Clock, mailbox: WalletMailbox, guard_log: pytest.LogCaptureFixture,
) -> None:
    app = make_app(email_verify_sends_per_ip_per_hour=1)
    install_dns({("made-up.example", "MX"): DomainNotFound()})
    first = wallet(app, "198.18.0.7")
    first.ask("someone@made-up.example")
    first.ask("someone@trustedrouter.com")
    first.ask("first@example.org")
    second = wallet(app, "198.18.0.7")
    second.ask("second@example.org")
    records = [r for r in guard_log.records if r.name == GUARD_LOGGER]
    assert [r.getMessage() for r in records] == [
        "email_verify.send_refused reason=no_mail_domain",
        "email_verify.send_refused reason=own_domain",
        "email_verify.send_refused reason=ip_rate",
    ]
    everything = " ".join(
        f"{r.getMessage()} {r.__dict__}" for r in guard_log.records
        if r.name in {GUARD_LOGGER, email_verify.__name__, mail_domain.log.name}
    )
    for identifying in ("made-up.example", "trustedrouter.com", "example.org", "198.18.0",
                        first.user.id, second.user.id):
        assert identifying not in everything
