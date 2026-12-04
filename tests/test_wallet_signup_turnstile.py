"""The Turnstile human check on wallet sign-up (services/turnstile.py).

Siteverify is a fake (httpx.MockTransport); nothing reaches Cloudflare. In
enforce, a signed wallet sign-in that would create an account passes only
with a token Cloudflare accepted for the sign-up action; an address with an
account signs in with or without one, and its token is never sent to
Cloudflare. The challenge is unchanged, so it reveals nothing about an
address.
Off (the default) changes nothing: no site key on the button, no Turnstile
origin in the page policy, no check.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.services import turnstile
from trusted_router.storage import STORE

NOW = dt.datetime(2026, 12, 4, 6, 0, tzinfo=dt.UTC)
SITE_KEY = "test-site-key-0000"
SECRET = "test-secret-value-1111"  # noqa: S105 - a test value, never a real key
TOKEN = "test-token-value-2222"  # noqa: S105 - a test value
CHALLENGE = "/v1/auth/wallet/challenge"
VERIFY = "/v1/auth/wallet/verify"
HUMAN_CHECK_ERROR = "Complete the human check, then try again."
_clients = iter(range(1, 250))


class FakeSiteverify:
    def __init__(self) -> None:
        self.requests: list[dict[str, list[str]]] = []
        self.answer: Callable[[], httpx.Response] = lambda: self.json()

    def json(self, **overrides: Any) -> httpx.Response:
        body = {
            "success": True,
            "hostname": "trustedrouter.com",
            "action": turnstile.WALLET_SIGNUP_ACTION,
            "challenge_ts": (NOW - dt.timedelta(seconds=20)).isoformat().replace("+00:00", "Z"),
            "error-codes": [],
        }
        body.update(overrides)
        return httpx.Response(200, json=body)

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == turnstile.SITEVERIFY_URL
        self.requests.append(parse_qs(request.content.decode()))
        return self.answer()


@pytest.fixture
def siteverify(monkeypatch: pytest.MonkeyPatch) -> FakeSiteverify:
    fake = FakeSiteverify()
    monkeypatch.setattr(turnstile, "_transport", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(turnstile, "utcnow", lambda: NOW)
    return fake


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "new_signups_enabled": True,
        "wallet_signup_enabled": True,
        "turnstile_mode": "enforce",
        "turnstile_site_key": SITE_KEY,
        "turnstile_secret_key": SECRET,
        "turnstile_wallet_signup": "enforce",
    }
    values.update(overrides)
    return Settings(**values)


def _app(**overrides: Any) -> FastAPI:
    return create_app(_settings(**overrides), configure_store_arg=False, init_observability=False)


def _client(app: FastAPI) -> TestClient:
    # A fresh client address each time, so the per-client cap never decides a test
    # unless it means to.
    return TestClient(app, client=(f"198.18.1.{next(_clients)}", 50000))


def _signed(client: TestClient, account: Any) -> dict[str, str]:
    challenge = client.post(CHALLENGE, json={"address": account.address})
    assert challenge.status_code == 200, challenge.text
    data = challenge.json()["data"]
    signature = Account.sign_message(encode_defunct(text=data["message"]), account.key).signature.hex()
    return {"address": account.address, "signature": signature, "nonce": data["nonce"]}


def _sign_in(client: TestClient, account: Any, token: str | None = None) -> httpx.Response:
    body = _signed(client, account)
    if token is not None:
        body["turnstile_token"] = token
    return client.post(VERIFY, json=body)


def test_a_new_wallet_with_a_solved_check_creates_its_account(siteverify: FakeSiteverify) -> None:
    account = Account.create()
    response = _sign_in(_client(_app()), account, TOKEN)
    assert response.status_code == 200, response.text
    assert STORE.find_user_by_wallet(account.address) is not None
    assert "tr_session=" in response.headers.get("set-cookie", "")
    # The secret and the token only: never the visitor's address.
    assert siteverify.requests == [{"secret": [SECRET], "response": [TOKEN]}]


def test_a_new_wallet_without_a_token_gets_no_account(siteverify: FakeSiteverify) -> None:
    account = Account.create()
    response = _sign_in(_client(_app()), account)
    assert response.status_code == 403
    assert response.json()["error"]["message"] == HUMAN_CHECK_ERROR
    assert "tr_session=" not in response.headers.get("set-cookie", "")
    # An empty token is refused without asking Cloudflare.
    assert siteverify.requests == []
    assert STORE.find_user_by_wallet(account.address) is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"success": False, "error-codes": ["invalid-input-response"]},
        # A token solved for the email form cannot open a wallet account.
        {"action": turnstile.ACTION},
        {"hostname": "evil.example"},
        {"challenge_ts": (NOW - dt.timedelta(minutes=6)).isoformat().replace("+00:00", "Z")},
    ],
)
def test_a_new_wallet_with_a_rejected_token_is_refused(
    siteverify: FakeSiteverify, overrides: dict[str, Any],
) -> None:
    siteverify.answer = lambda: siteverify.json(**overrides)
    account = Account.create()
    response = _sign_in(_client(_app()), account, TOKEN)
    assert response.status_code == 403
    assert response.json()["error"]["message"] == HUMAN_CHECK_ERROR
    assert STORE.find_user_by_wallet(account.address) is None


def test_siteverify_unavailable_fails_closed_for_new_wallets_only(siteverify: FakeSiteverify) -> None:
    siteverify.answer = lambda: httpx.Response(502)
    app = _app()
    account = Account.create()
    response = _sign_in(_client(app), account, TOKEN)
    assert response.status_code == 503
    assert response.json()["error"]["message"] == "We could not run the human check. Try again in a minute."
    assert STORE.find_user_by_wallet(account.address) is None
    returning = Account.create()
    STORE.create_wallet_user(returning.address)
    assert _sign_in(_client(app), returning, TOKEN).status_code == 200


def test_an_existing_wallet_signs_in_without_a_check(siteverify: FakeSiteverify) -> None:
    app = _app()
    returning = Account.create()
    existing = STORE.create_wallet_user(returning.address)
    for token in (None, "", TOKEN):
        response = _sign_in(_client(app), returning, token)
        assert response.status_code == 200, response.text
        assert STORE.find_user_by_wallet(returning.address).id == existing.id
    # Its token is never sent to Cloudflare.
    assert siteverify.requests == []


def test_the_check_adds_nothing_a_challenge_could_tell_apart(siteverify: FakeSiteverify) -> None:
    # Anyone can ask for a challenge for any address. The check's part of the
    # answer is the same for an address with an account and one without; the
    # check itself waits for a signature only the wallet's holder can make.
    # (The challenge quotas, which count only addresses with no account, are
    # older than this check and not covered here.)
    app = _app()
    returning = Account.create()
    STORE.create_wallet_user(returning.address)
    answers = {}
    for name, address in (("existing", returning.address), ("new", Account.create().address)):
        response = _client(app).post(CHALLENGE, json={"address": address})
        data = response.json()["data"]
        answers[name] = (response.status_code, sorted(data), data["human_check"])
    expected_check = {"sitekey": SITE_KEY, "action": turnstile.WALLET_SIGNUP_ACTION}
    assert answers["existing"] == answers["new"] == (
        200, ["expires_at", "human_check", "message", "nonce"], expected_check,
    )
    assert siteverify.requests == []


def test_the_challenge_takes_no_token() -> None:
    response = _client(_app()).post(CHALLENGE, json={"address": Account.create().address, "turnstile_token": TOKEN})
    assert response.status_code == 400


def test_failed_checks_never_spend_the_shared_enrollment_budget(siteverify: FakeSiteverify) -> None:
    # Thirteen signed but unsolved sign-ups from four clients: more than the
    # service-wide enrollment budget (12 per 10 minutes) and than one client's
    # (3 an hour). All are refused by the check, and a solved one still gets in.
    app = _app()
    for count in (4, 3, 3, 3):
        client = _client(app)
        for _ in range(count):
            assert _sign_in(client, Account.create()).status_code == 403
    assert _sign_in(_client(app), Account.create(), TOKEN).status_code == 200


def test_off_changes_nothing(siteverify: FakeSiteverify) -> None:
    app = _app(turnstile_mode="off", turnstile_site_key="", turnstile_secret_key=None, turnstile_wallet_signup="off")
    client = _client(app)
    challenge = client.post(CHALLENGE, json={"address": Account.create().address})
    assert challenge.status_code == 200
    assert "human_check" not in challenge.json()["data"]
    account = Account.create()
    assert _sign_in(_client(app), account).status_code == 200
    assert STORE.find_user_by_wallet(account.address) is not None
    # A service that runs the wallet routes knows it is off: no origin.
    assert turnstile.ORIGIN not in _client(app).get("/").headers["content-security-policy-report-only"]
    assert siteverify.requests == []


def test_the_email_check_alone_leaves_wallet_sign_up_as_it_was(siteverify: FakeSiteverify) -> None:
    # The state this change ships in: the email-form check on, the wallet
    # sign-up switch off until the public service serves the new client.
    app = _app(turnstile_wallet_signup="off")
    challenge = _client(app).post(CHALLENGE, json={"address": Account.create().address})
    assert challenge.status_code == 200
    assert "human_check" not in challenge.json()["data"]
    account = Account.create()
    assert _sign_in(_client(app), account).status_code == 200
    assert STORE.find_user_by_wallet(account.address) is not None
    assert turnstile.ORIGIN not in _client(app).get("/").headers["content-security-policy-report-only"]
    assert siteverify.requests == []


def test_the_wallet_switch_needs_the_email_check_mode() -> None:
    with pytest.raises(ValueError, match="TR_TURNSTILE_WALLET_SIGNUP=enforce requires TR_TURNSTILE_MODE=enforce"):
        Settings(environment="test", turnstile_wallet_signup="enforce")


def _directive(policy: str, name: str) -> list[str]:
    return next(part for part in policy.split("; ") if part.startswith(name + " ")).split()


def _public_app(**overrides: Any) -> FastAPI:
    # The public service renders most pages in production and holds no
    # Turnstile settings: it cannot run "enforce" (its validator refuses
    # without the control-only secret).
    return create_app(
        Settings(environment="test", service_surface="public", **overrides),
        configure_store_arg=False, init_observability=False,
    )


@pytest.mark.parametrize("path", ["/", "/compare"])
@pytest.mark.parametrize("surface", ["combined", "public"])
def test_every_page_with_the_in_page_wallet_flow_can_show_the_widget(path: str, surface: str) -> None:
    # The page does not know whether the control service enforces the check:
    # the challenge says so. So every page whose MetaMask button runs the
    # handshake here allows the widget's origin and has a place for it, and
    # none loads the script up front.
    app = _app() if surface == "combined" else _public_app(wallet_login_available=True)
    page = _client(app).get(path)
    assert page.status_code == 200
    assert 'data-action="metamask-signin"' in page.text
    assert 'id="signinHumanCheck"' in page.text
    assert "challenges.cloudflare.com" not in page.text
    policy = page.headers["content-security-policy-report-only"]
    assert turnstile.ORIGIN in _directive(policy, "script-src")
    assert turnstile.ORIGIN in _directive(policy, "frame-src")


def test_page_origins_follow_the_surface_and_mode() -> None:
    assert turnstile.wallet_signin_page_origins(_settings()) == (turnstile.ORIGIN,)
    assert turnstile.wallet_signin_page_origins(_settings(turnstile_wallet_signup="off")) == ()
    # The public service cannot know the control service's mode.
    public = Settings(environment="test", service_surface="public", wallet_login_available=True)
    assert public.turnstile_mode == "off"
    assert turnstile.wallet_signin_page_origins(public) == (turnstile.ORIGIN,)


def test_a_page_whose_button_links_elsewhere_does_not_allow_the_widget() -> None:
    # AWS and Azure: the button links to the canonical site's sign-in.
    page = _client(_public_app(wallet_login_available=False)).get("/")
    assert page.status_code == 200
    assert 'data-action="metamask-signin"' not in page.text
    assert turnstile.ORIGIN not in page.headers["content-security-policy-report-only"]
    assert turnstile.wallet_signin_page_origins(_settings(service_surface="observer")) == ()


def test_the_human_check_is_the_same_for_every_challenge() -> None:
    assert turnstile.wallet_signup_human_check(_settings()) == {
        "sitekey": SITE_KEY, "action": turnstile.WALLET_SIGNUP_ACTION,
    }
    assert turnstile.wallet_signup_human_check(_settings(turnstile_wallet_signup="off")) is None


def test_the_verify_body_bounds_the_token() -> None:
    client = _client(_app())
    body = _signed(client, Account.create())
    assert client.post(VERIFY, json={**body, "turnstile_token": "t" * 4097}).status_code == 400
