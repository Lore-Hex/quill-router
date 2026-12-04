"""The Turnstile human check on wallet verification-code requests (services/turnstile.py).

Siteverify is a fake (httpx.MockTransport); nothing reaches Cloudflare. Off
(the default) changes nothing. In enforce, a wallet session's code request
passes only with a token Cloudflare accepted for one of the service's own
hostnames, this form's action, solved under five minutes ago; the check runs
before any address check, count or send; an unreachable siteverify fails
closed; Google and GitHub sessions are never challenged; neither the token
nor the secret is ever logged.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import logging
import re
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.wallet_email_helpers import WalletMailbox
from trusted_router import middleware
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes import email_verify
from trusted_router.services import mail_domain, turnstile
from trusted_router.services.mail_domain import MailDomainChecker
from trusted_router.storage import STORE
from trusted_router.storage_models import AuthSession, User

ROOT = Path(__file__).resolve().parents[1]
NOW = dt.datetime(2026, 12, 2, 10, 15, tzinfo=dt.UTC)
SITE_KEY = "test-site-key-0000"
SECRET = "test-secret-value-1111"  # noqa: S105 - a test value, never a real key
TOKEN = "test-token-value-2222"  # noqa: S105 - a test value
CHALLENGE_PAGE_ERROR = "Complete the human check, then send the code again."
UNAVAILABLE_ERROR = "We could not run the human check. Try again in a minute."
_wallets = itertools.count(1)


class FakeSiteverify:
    """Records what the service sent; answers what the test set."""

    def __init__(self) -> None:
        self.requests: list[dict[str, list[str]]] = []
        self.answer: Callable[[], httpx.Response] = lambda: self.json()

    def json(self, **overrides: Any) -> httpx.Response:
        body = {
            "success": True,
            "hostname": "trustedrouter.com",
            "action": turnstile.ACTION,
            "challenge_ts": (NOW - dt.timedelta(seconds=30)).isoformat().replace("+00:00", "Z"),
            "error-codes": [],
        }
        body.update(overrides)
        return httpx.Response(200, json=body)

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == turnstile.SITEVERIFY_URL
        assert request.method == "POST"
        self.requests.append(parse_qs(request.content.decode()))
        return self.answer()


@pytest.fixture
def siteverify(monkeypatch: pytest.MonkeyPatch) -> FakeSiteverify:
    fake = FakeSiteverify()
    monkeypatch.setattr(turnstile, "_transport", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(turnstile, "utcnow", lambda: NOW)
    return fake


@pytest.fixture
def mailbox(monkeypatch: pytest.MonkeyPatch) -> WalletMailbox:
    box = WalletMailbox()
    monkeypatch.setattr(email_verify, "get_email_service", lambda _settings: box)
    return box


@pytest.fixture
def lookups() -> list[str]:
    """Every domain the address check looked up."""
    seen: list[str] = []

    def lookup(name: str, rdtype: str, _timeout: float) -> tuple[str, ...]:
        seen.append(name)
        return ("10 mx.mail.test.",) if rdtype == "MX" else ()

    mail_domain.set_mail_domain_checker(MailDomainChecker(lookup))
    return seen


def enforcing(**overrides: Any) -> FastAPI:
    return create_app(Settings(
        environment="local", turnstile_mode="enforce",
        turnstile_site_key=SITE_KEY, turnstile_secret_key=SECRET, **overrides,
    ), init_observability=False)


def off() -> FastAPI:
    return create_app(Settings(environment="local"), init_observability=False)


def _signed_in(app: FastAPI, user: User, provider: str, label: str) -> tuple[TestClient, AuthSession]:
    raw, session = STORE.create_auth_session(
        user_id=user.id, provider=provider, label=label, ttl_seconds=3600, state="active",
    )
    client = TestClient(app, client=("198.18.0.7", 50000))
    client.cookies.set("tr_session", raw)
    return client, session


def wallet(app: FastAPI) -> tuple[TestClient, AuthSession, User]:
    address = "0x" + f"{next(_wallets):040x}"
    user = STORE.create_wallet_user(address)
    client, session = _signed_in(app, user, "metamask", address)
    return client, session, user


def google(app: FastAPI, email: str = "person@example.org") -> tuple[TestClient, AuthSession, User]:
    user = STORE.ensure_user(str(uuid.uuid4()), email=email, email_verified=False)
    client, session = _signed_in(app, user, "google", email)
    return client, session, user


def ask(
    client: TestClient, session: AuthSession, email: str, *, token: str | None = TOKEN,
    path: str = "/auth/wallet/email",
) -> httpx.Response:
    data = {"email": email, "csrf_token": email_verify._attach_csrf_token(session)}
    if token is not None:
        data[turnstile.RESPONSE_FIELD] = token
    return client.post(path, data=data)


def counted_nothing() -> bool:
    target: Any = STORE.target
    return not target.rate_limit_store.buckets and not target.rate_limit_store.markers


def _csp(response: httpx.Response) -> str:
    return response.headers.get("content-security-policy-report-only", "")


# ── Off: unchanged ──────────────────────────────────────────────────────────


def test_off_is_the_default_and_changes_nothing(
    siteverify: FakeSiteverify, mailbox: WalletMailbox,
) -> None:
    assert Settings(environment="local").turnstile_mode == "off"
    app = off()
    client, session, _user = wallet(app)
    form = client.get("/auth/wallet/email")
    assert form.status_code == 200
    assert "cf-turnstile" not in form.text and "challenges.cloudflare.com" not in form.text
    assert "challenges.cloudflare.com" not in _csp(form)
    assert ask(client, session, "wallet@example.org", token=None).status_code == 200
    google_client, google_session, google_user = google(app)
    assert "cf-turnstile" not in google_client.get("/auth/verify-email").text
    assert ask(google_client, google_session, google_user.email or "", token=None,
               path="/auth/verify-email/request").status_code == 200
    assert len(mailbox.sent) == 2
    assert siteverify.requests == []


# ── Enforce: the page ───────────────────────────────────────────────────────


def test_enforce_renders_the_widget_for_wallets_only(
    siteverify: FakeSiteverify, mailbox: WalletMailbox,
) -> None:
    app = enforcing()
    client, _session, _user = wallet(app)
    form = client.get("/auth/wallet/email")
    assert form.status_code == 200
    assert f'<div class="cf-turnstile" data-sitekey="{SITE_KEY}" data-action="{turnstile.ACTION}"></div>' in form.text
    nonce = re.search(r"'nonce-([^']+)'", _csp(form))
    assert nonce is not None
    assert f'<script src="{turnstile.SCRIPT_URL}" async defer nonce="{nonce[1]}"></script>' in form.text
    directives = dict(part.strip().split(" ", 1) for part in _csp(form).split(";"))
    assert turnstile.ORIGIN in directives["script-src"].split()
    assert turnstile.ORIGIN in directives["frame-src"].split()
    assert SECRET not in form.text
    # Not on a Google session's form, nor on any other page. Their policy
    # allows the origin for the sign-in button's wallet sign-up check, which
    # loads the script only on click (tests/test_wallet_signup_turnstile.py).
    google_client, _google_session, _google_user = google(app)
    for page in (google_client.get("/auth/verify-email"), client.get("/")):
        assert "cf-turnstile" not in page.text and turnstile.SCRIPT_URL not in page.text
        assert _allows_turnstile(_csp(page))


def _csp_headers(response: httpx.Response) -> dict[str, str]:
    return {name: value for name, value in response.headers.items() if name.startswith("content-security-policy")}


def _allows_turnstile(policy: str) -> bool:
    directives = dict(part.strip().split(" ", 1) for part in policy.split(";"))
    return all(turnstile.ORIGIN in directives[name].split() for name in ("script-src", "frame-src"))


@pytest.mark.parametrize(
    "header_names",
    [
        ("content-security-policy-report-only",),
        ("content-security-policy",),
        ("content-security-policy", "content-security-policy-report-only"),
    ],
)
def test_every_csp_header_on_the_widget_page_allows_turnstile_whichever_the_middleware_sets(
    header_names: tuple[str, ...], siteverify: FakeSiteverify, mailbox: WalletMailbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the middleware moves to an enforcing header (or adds one), the widget
    page carries the origin in that header too, and so does every other page
    (the sign-in button's wallet sign-up check)."""
    monkeypatch.setattr(middleware, "CSP_HEADER_NAMES", header_names)
    app = enforcing()
    client, _session, _user = wallet(app)
    widget_page = _csp_headers(client.get("/auth/wallet/email"))
    other_page = _csp_headers(client.get("/"))
    assert set(widget_page) == set(other_page) == set(header_names)
    assert all(_allows_turnstile(policy) for policy in widget_page.values())
    assert all(_allows_turnstile(policy) for policy in other_page.values())


def test_the_middleware_writes_the_policy_only_under_the_shared_header_names(siteverify: FakeSiteverify) -> None:
    client, _session, _user = wallet(enforcing())
    assert set(_csp_headers(client.get("/"))) == set(middleware.CSP_HEADER_NAMES)


# ── Enforce: the check ──────────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/auth/wallet/email", "/auth/verify-email/request"])
def test_a_valid_token_passes_on_both_routes_and_sends_only_secret_and_token(
    path: str, siteverify: FakeSiteverify, mailbox: WalletMailbox,
) -> None:
    client, session, _user = wallet(enforcing())
    response = ask(client, session, "wallet@example.org", path=path)
    assert response.status_code == 200, response.text
    assert [message.to for message in mailbox.sent] == ["wallet@example.org"]
    # No remoteip, nothing else: the secret and the token.
    assert siteverify.requests == [{"secret": [SECRET], "response": [TOKEN]}]


@pytest.mark.parametrize("hostname", ["www.trustedrouter.com", "allyrouter.com", "www.uptimerouter.com"])
def test_every_own_hostname_is_accepted(
    hostname: str, siteverify: FakeSiteverify, mailbox: WalletMailbox,
) -> None:
    siteverify.answer = lambda: siteverify.json(hostname=hostname)
    client, session, _user = wallet(enforcing())
    assert ask(client, session, "wallet@example.org").status_code == 200


FAILURES: dict[str, tuple[str | None, Callable[[FakeSiteverify], httpx.Response] | None]] = {
    "missing": (None, None),
    "empty": ("", None),
    "too_long": ("x" * (turnstile.MAX_TOKEN_LENGTH + 1), None),
    "rejected": (TOKEN, lambda fake: fake.json(success=False, **{"error-codes": ["invalid-input-response"]})),
    "duplicate": (TOKEN, lambda fake: fake.json(success=False, **{"error-codes": ["timeout-or-duplicate"]})),
    "success_not_true": (TOKEN, lambda fake: fake.json(success="true")),
    "wrong_hostname": (TOKEN, lambda fake: fake.json(hostname="lookalike.example")),
    "subdomain_hostname": (TOKEN, lambda fake: fake.json(hostname="evil.trustedrouter.com")),
    "missing_hostname": (TOKEN, lambda fake: fake.json(hostname=None)),
    "wrong_action": (TOKEN, lambda fake: fake.json(action="login")),
    "stale": (TOKEN, lambda fake: fake.json(challenge_ts=(NOW - dt.timedelta(minutes=5, seconds=1)).isoformat())),
    "future": (TOKEN, lambda fake: fake.json(challenge_ts=(NOW + dt.timedelta(minutes=5)).isoformat())),
    "no_timestamp": (TOKEN, lambda fake: fake.json(challenge_ts="")),
    "bad_timestamp": (TOKEN, lambda fake: fake.json(challenge_ts="yesterday")),
}


@pytest.mark.parametrize("case", sorted(FAILURES))
def test_a_failed_check_refuses_before_anything_is_counted_looked_up_or_sent(
    case: str, siteverify: FakeSiteverify, mailbox: WalletMailbox, lookups: list[str],
) -> None:
    token, answer = FAILURES[case]
    if answer is not None:
        siteverify.answer = lambda: answer(siteverify)
    client, session, _user = wallet(enforcing())
    response = ask(client, session, "wallet@example.org", token=token)
    assert response.status_code == 403, response.text
    assert CHALLENGE_PAGE_ERROR in response.text
    assert mailbox.sent == [] and lookups == [] and counted_nothing()
    # A token that is absent or oversized never reaches Cloudflare.
    assert len(siteverify.requests) == (0 if token is None or not token or len(token) > 2048 else 1)


def test_every_failed_check_reads_the_same(siteverify: FakeSiteverify, mailbox: WalletMailbox) -> None:
    app = enforcing()
    client, session, _user = wallet(app)
    pages = set()
    for case in sorted(FAILURES):
        token, answer = FAILURES[case]
        siteverify.answer = (lambda a=answer: a(siteverify)) if answer is not None else siteverify.json
        response = ask(client, session, "wallet@example.org", token=token)
        # Only the per-response CSP nonce differs.
        pages.add((response.status_code, re.sub(r'nonce="[^"]+"', 'nonce=""', response.text)))
    assert len(pages) == 1


def _raise(exc: Exception) -> Callable[[], httpx.Response]:
    def answer() -> httpx.Response:
        raise exc
    return answer


UNAVAILABLE: dict[str, Callable[[FakeSiteverify], Callable[[], httpx.Response]]] = {
    "timeout": lambda fake: _raise(httpx.ReadTimeout("slow")),
    "unreachable": lambda fake: _raise(httpx.ConnectError("refused")),
    "server_error": lambda fake: lambda: httpx.Response(502, text="bad gateway"),
    "bad_status": lambda fake: lambda: httpx.Response(429, text="slow down"),
    "bad_body": lambda fake: lambda: httpx.Response(200, text="<html>"),
    "secret_rejected": lambda fake: lambda: fake.json(success=False, **{"error-codes": ["invalid-input-secret"]}),
}


@pytest.mark.parametrize("reason", sorted(UNAVAILABLE))
def test_siteverify_unavailable_fails_closed_with_one_warning(
    reason: str, siteverify: FakeSiteverify, mailbox: WalletMailbox, lookups: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    siteverify.answer = UNAVAILABLE[reason](siteverify)
    caplog.set_level(logging.INFO, logger=turnstile.log.name)
    client, session, _user = wallet(enforcing())
    response = ask(client, session, "wallet@example.org")
    assert response.status_code == 503, response.text
    assert UNAVAILABLE_ERROR in response.text
    assert mailbox.sent == [] and lookups == [] and counted_nothing()
    lines = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == turnstile.log.name]
    assert lines == [(logging.WARNING, f"turnstile.siteverify_unavailable reason={reason} outcome=refused")]


def test_google_and_github_sessions_are_not_challenged(
    siteverify: FakeSiteverify, mailbox: WalletMailbox,
) -> None:
    app = enforcing()
    for provider in ("google", "github"):
        email = f"{provider}-person@example.org"
        user = STORE.ensure_user(str(uuid.uuid4()), email=email, email_verified=False)
        client, session = _signed_in(app, user, provider, email)
        response = ask(client, session, email, token=None, path="/auth/verify-email/request")
        assert response.status_code == 200, response.text
    assert len(mailbox.sent) == 2
    assert siteverify.requests == []


def test_the_token_and_secret_are_never_logged(
    siteverify: FakeSiteverify, mailbox: WalletMailbox, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    app = enforcing()
    client, session, _user = wallet(app)
    for answer in (
        siteverify.json,
        lambda: siteverify.json(success=False),
        lambda: siteverify.json(hostname="lookalike.example"),
        _raise(httpx.ReadTimeout("slow")),
        lambda: httpx.Response(500),
    ):
        siteverify.answer = answer
        ask(client, session, "wallet@example.org")
    everything = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "turnstile." in everything
    assert TOKEN not in everything and SECRET not in everything
    assert SECRET not in repr(Settings(environment="local", turnstile_mode="enforce",
                                       turnstile_site_key=SITE_KEY, turnstile_secret_key=SECRET))


# ── Enforce without keys refuses to start ───────────────────────────────────


@pytest.mark.parametrize(
    "keys",
    [{}, {"turnstile_site_key": SITE_KEY}, {"turnstile_secret_key": SECRET},
     {"turnstile_site_key": " ", "turnstile_secret_key": SECRET}],
)
def test_enforce_without_both_keys_refuses_to_start(keys: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="TR_TURNSTILE_MODE=enforce requires"):
        Settings(environment="local", turnstile_mode="enforce", **keys)


def test_the_mode_has_no_silent_spelling() -> None:
    with pytest.raises(ValidationError):
        Settings(environment="local", turnstile_mode="on")


# ── Deploy wiring and the subprocessor list ─────────────────────────────────


def _env_values(script: str, name: str) -> list[str]:
    return re.findall(rf'^\s*"{name}=([^"]*)"\s*$', script, re.M)


def test_deploy_wires_the_real_widget_and_enforces_it() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text(encoding="utf-8")
    secrets = (ROOT / "scripts/deploy/secrets.sh").read_text(encoding="utf-8")
    assert _env_values(rollout, "TR_TURNSTILE_MODE") == ["enforce"]
    # The widget's public site key; the secret is never in the repository.
    assert _env_values(rollout, "TR_TURNSTILE_SITE_KEY") == ["0x4AAAAAAGdYmybjI4WSNJeh"]
    assert "TR_TURNSTILE_SECRET_KEY=" not in rollout
    # The secret is bound by the optional helper, so a deploy cannot fail on it.
    assert 'add_secret_env_if_exists "TR_TURNSTILE_SECRET_KEY" "trustedrouter-turnstile-secret"' in rollout
    assert "trustedrouter-turnstile-secret:" not in rollout
    # The settings the deploy renders load: enforce, with a site key and a secret.
    settings = Settings(environment="local", turnstile_mode="enforce",
                        turnstile_site_key="0x4AAAAAAGdYmybjI4WSNJeh", turnstile_secret_key=SECRET)
    assert settings.turnstile_mode == "enforce"
    # Re-creatable from the local keys file, under either name; the runtime
    # reads it through its project-level accessor role, so no grant.
    assert re.search(
        r'ensure_secret_from_env_file \\\n\s+"TURNSTILE_SECRET_KEY" \\\n\s+"trustedrouter-turnstile-secret" \\\n'
        r'\s+"TR_TURNSTILE_SECRET_KEY"\n',
        secrets,
    )
    assert 'grant_tr_deploy_secret_access "trustedrouter-turnstile-secret"' not in secrets


def test_turnstile_is_a_listed_subprocessor() -> None:
    client = TestClient(off())
    rows = client.get("/legal/subprocessors.json").json()["system_subprocessors"]
    row = next(item for item in rows if item["name"] == "Cloudflare Turnstile")
    assert "human check" in row["purpose"].lower()
    # Both places it runs: MetaMask sign-in and the wallet email form.
    assert "metamask sign-in" in row["purpose"].lower()
    assert "email verification form" in row["purpose"].lower()
    assert "never the visitor's IP address, email address or wallet address" in row["data_access"]
    assert "Cloudflare Turnstile" in client.get("/legal/subprocessors").text


def test_the_unit_check_reads_the_clock_it_is_given() -> None:
    settings = Settings(environment="local", turnstile_mode="enforce",
                        turnstile_site_key=SITE_KEY, turnstile_secret_key=SECRET)
    fake = FakeSiteverify()
    original = turnstile._transport
    turnstile._transport = httpx.MockTransport(fake.handler)
    try:
        assert turnstile.verify(TOKEN, settings, now=NOW) is turnstile.Verdict.PASSED
        later = NOW + dt.timedelta(minutes=6)
        assert turnstile.verify(TOKEN, settings, now=later) is turnstile.Verdict.FAILED
    finally:
        turnstile._transport = original
    assert json.dumps(fake.requests).count(TOKEN) == 2
