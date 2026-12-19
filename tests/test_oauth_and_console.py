"""Tests for OAuth + SIWE + email verify + console-pages presence.

These tests cover commits 3-7 from the console UX overhaul. They're
grouped here rather than per-flow because the OAuth providers, wallet
flow, and console all touch the same session-cookie infrastructure and
share fixtures.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from bs4 import BeautifulSoup
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi.testclient import TestClient

from tests.real_time_free import GUARD, FakeTimeLoop, record_waits
from tests.wallet_email_helpers import WalletMailbox
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.console.activity import _USAGE_CACHE
from trusted_router.storage import STORE, Generation, InMemoryStore
from trusted_router.typed_balance import live_credit_summary


@pytest.fixture
def google_settings() -> Settings:
    return Settings(
        environment="local",
        google_client_id="google-test-client",
        google_client_secret="google-test-secret",  # noqa: S106 - test fixture
        google_oauth_redirect_url="http://testserver/google_oauth_callback",
    )


@pytest.fixture
def github_settings() -> Settings:
    return Settings(
        environment="local",
        github_client_id="github-test-client",
        github_client_secret="github-test-secret",  # noqa: S106 - test fixture
        github_oauth_redirect_url="http://testserver/github_oauth_callback",
    )


@pytest.fixture
def google_client(google_settings: Settings) -> Iterator[TestClient]:
    app = create_app(google_settings, init_observability=False)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def github_client(github_settings: Settings) -> Iterator[TestClient]:
    app = create_app(github_settings, init_observability=False)
    with TestClient(app) as client:
        yield client


def _begin_oauth(client: TestClient, provider: str, *, next_path: str | None = None) -> str:
    response = client.get(
        f"/auth/{provider}/login",
        params={"next": next_path} if next_path else None,
        follow_redirects=False,
    )
    assert response.status_code == 302
    state = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    assert client.cookies.get("tr_oauth_state") == state
    return state


# ── Provider availability ───────────────────────────────────────────────────


def test_marketing_modal_hides_disabled_providers(client: TestClient) -> None:
    page = client.get("/")
    assert page.status_code == 200
    # Default settings have no Google or GitHub configured.
    assert "Continue with Google" not in page.text
    assert "Continue with GitHub" not in page.text
    # MetaMask is always available.
    assert "Continue with MetaMask" in page.text


def test_marketing_modal_renders_google_when_configured(google_client: TestClient) -> None:
    page = google_client.get("/")
    assert page.status_code == 200
    assert "Continue with Google" in page.text


def test_google_login_404s_when_unconfigured(client: TestClient) -> None:
    resp = client.get("/auth/google/login", follow_redirects=False)
    assert resp.status_code == 404


def test_github_login_404s_when_unconfigured(client: TestClient) -> None:
    resp = client.get("/auth/github/login", follow_redirects=False)
    assert resp.status_code == 404


# ── Google OAuth ────────────────────────────────────────────────────────────


def test_google_login_redirects_with_state_cookie(google_client: TestClient) -> None:
    resp = google_client.get("/auth/google/login", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("https://accounts.google.com/")
    assert "state=" in resp.headers["location"]
    assert "tr_oauth_state" in resp.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_google_oauth_helpers_use_expected_http_contract(httpx_mock) -> None:
    from trusted_router.oauth_provider import GOOGLE, exchange_code, fetch_user

    httpx_mock.add_response(
        method="POST",
        url=GOOGLE.token_url,
        json={"access_token": "google-access-token"},
    )
    token = await exchange_code(
        provider=GOOGLE,
        code="auth-code",
        client_id="client-id",
        client_secret="client-secret",  # noqa: S106 - test fixture secret.
        redirect_uri="https://trustedrouter.com/google_oauth_callback",
    )
    assert token == "google-access-token"  # noqa: S105 - expected test token.
    token_request = httpx_mock.get_request(method="POST", url=GOOGLE.token_url)
    assert token_request is not None
    assert b"grant_type=authorization_code" in token_request.content
    assert b"code=auth-code" in token_request.content

    httpx_mock.add_response(
        method="GET",
        url="https://openidconnect.googleapis.com/v1/userinfo",
        json={
            "sub": "google-subject",
            "email": "alice@example.com",
            "email_verified": True,
            "name": "Alice",
            "picture": "https://example.test/alice.png",
        },
    )
    info = await fetch_user(provider=GOOGLE, access_token=token)
    userinfo_request = httpx_mock.get_request(
        method="GET", url="https://openidconnect.googleapis.com/v1/userinfo"
    )
    assert userinfo_request is not None
    assert userinfo_request.headers["authorization"] == "Bearer google-access-token"
    assert info.email == "alice@example.com"
    assert info.email_verified is True


def test_google_callback_rejects_state_mismatch(google_client: TestClient) -> None:
    _begin_oauth(google_client, "google")
    resp = google_client.get(
        "/google_oauth_callback?code=abc&state=evil-state",
        follow_redirects=False,
    )
    assert resp.status_code == 400


@pytest.mark.parametrize(
    ("slug", "status", "error"),
    [("google", 400, "invalid_grant"), ("github", 200, "bad_verification_code"),
     ("github", 400, "bad_verification_code")],
)
def test_oauth_invalid_code_is_client_error_without_session(
    request: pytest.FixtureRequest, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch,
    slug: str, status: int, error: str,
) -> None:
    from trusted_router.oauth_provider import OAUTH_PROVIDERS

    client = request.getfixturevalue(f"{slug}_client")
    state = _begin_oauth(client, slug)
    def no_signup(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Rejected OAuth code reached account creation")
    monkeypatch.setattr(InMemoryStore, "signup", no_signup)
    httpx_mock.add_response(method="POST", url=OAUTH_PROVIDERS[slug].token_url,
        status_code=status, json={"error": error, "error_description": "sensitive-provider-detail"})

    response = client.get(f"/{slug}_oauth_callback", params={"code": "bogus123", "state": state},
                          follow_redirects=False)

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Invalid or expired sign-in code; please sign in again"
    assert "tr_session=" not in response.headers.get("set-cookie", "")
    assert "tr_pending_reveal=" not in response.headers.get("set-cookie", "")
    assert "sensitive-provider-detail" not in response.text
    assert "bogus123" not in response.text
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("slug", "failing_url", "exc"),
    [("google", "token", httpx.ReadTimeout("timed out")),
     ("google", "user", httpx.ConnectTimeout("timed out")),
     ("github", "token", httpx.ConnectError("refused")),
     ("github", "user", httpx.RemoteProtocolError("dropped"))],
)
def test_oauth_provider_unreachable_is_retryable_without_session(
    request: pytest.FixtureRequest, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, slug: str, failing_url: str, exc: Exception,
) -> None:
    """QUILL-ROUTER-GB: a provider timeout was an unhandled 500."""
    from trusted_router.oauth_provider import OAUTH_PROVIDERS

    client = request.getfixturevalue(f"{slug}_client")
    state = _begin_oauth(client, slug)
    def no_signup(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Unreachable provider reached account creation")
    monkeypatch.setattr(InMemoryStore, "signup", no_signup)
    token_url = OAUTH_PROVIDERS[slug].token_url
    user_url = {"google": "https://openidconnect.googleapis.com/v1/userinfo",
                "github": "https://api.github.com/user"}[slug]
    if failing_url == "token":
        httpx_mock.add_exception(exc, method="POST", url=token_url)
    else:
        httpx_mock.add_response(method="POST", url=token_url, json={"access_token": "provider-token"})
        httpx_mock.add_exception(exc, method="GET", url=user_url)

    from trusted_router.errors import ExpectedHTTPException
    from trusted_router.routes import oauth as oauth_routes

    raised: list[Exception] = []
    real_expected = oauth_routes.expected_api_error
    def recording_expected(*args: Any, **kwargs: Any) -> Exception:
        raised.append(real_expected(*args, **kwargs))
        return raised[-1]
    monkeypatch.setattr(oauth_routes, "expected_api_error", recording_expected)

    with caplog.at_level(logging.WARNING, logger="trusted_router.routes.oauth"):
        response = client.get(f"/{slug}_oauth_callback", params={"code": "spent-code", "state": state},
                              follow_redirects=False)

    assert response.status_code == 503
    # The warning is the outage signal; the 503 is not a Sentry error (QUILL-ROUTER-H3).
    assert len(raised) == 1 and isinstance(raised[0], ExpectedHTTPException)
    assert response.json()["error"]["message"] == f"{slug.title()} did not respond; please sign in again"
    assert response.json()["error"]["type"] == "service_unavailable"
    assert "tr_session=" not in response.headers.get("set-cookie", "")
    assert "spent-code" not in response.text
    assert "provider-token" not in response.text
    logged = [r.getMessage() for r in caplog.records if r.name == "trusted_router.routes.oauth"]
    assert logged == [f"oauth provider unreachable provider={slug} error_class={type(exc).__name__}"]
    assert "spent-code" not in caplog.text and "provider-token" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("slug", "status", "error"),
    [("google", 400, "invalid_client"), ("google", 429, "invalid_grant"),
     ("google", 500, "invalid_grant"), ("github", 503, "bad_verification_code"),
     ("google", 401, "invalid_grant"), ("google", 400, {"invalid_grant": True})],
)
async def test_oauth_invalid_code_mapping_preserves_real_provider_failures(
    httpx_mock: Any, slug: str, status: int, error: Any,
) -> None:
    from trusted_router.oauth_provider import OAUTH_PROVIDERS, exchange_code

    httpx_mock.add_response(method="POST", url=OAUTH_PROVIDERS[slug].token_url,
                            status_code=status, json={"error": error})
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await exchange_code(provider=OAUTH_PROVIDERS[slug], code="code", client_id="id",
                            client_secret="test-secret", redirect_uri="https://example.test/callback")  # noqa: S106
    assert caught.value.response.status_code == status


@pytest.mark.asyncio
async def test_google_callback_creates_session_for_new_user(google_client: TestClient) -> None:
    state = _begin_oauth(google_client, "google")

    async def fake_exchange(**_: Any) -> str:
        return "access-token"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> Any:
        from trusted_router.oauth_provider import OAuthUserInfo

        return OAuthUserInfo(
            sub="google-123",
            email="alice@example.com",
            email_verified=True,
            display_name="Alice",
        )

    with (
        patch("trusted_router.routes.oauth.exchange_code", fake_exchange),
        patch("trusted_router.routes.oauth.fetch_user", fake_fetch_user),
    ):
        resp = google_client.get(
            f"/google_oauth_callback?code=auth-code&state={state}",
            follow_redirects=False,
        )
    assert resp.status_code == 302
    assert resp.headers["location"] == "/console/welcome?first=1"
    set_cookie = resp.headers.get("set-cookie", "")
    assert "tr_session=" in set_cookie
    # Regression: the OAuth callback must hand off the freshly-minted raw
    # API key to the welcome page via the `tr_pending_reveal` cookie.
    # Without this, /console/welcome shows the "this key has already been
    # displayed" fallback on every first-login — which is exactly the
    # 2026-05-23 Gabriella bug.
    assert "tr_pending_reveal=sk-tr-" in set_cookie, (
        f"expected tr_pending_reveal=sk-tr-... in Set-Cookie for first login; got {set_cookie!r}"
    )
    # Path scope: cookie must only echo on /console/welcome so the raw
    # key isn't sent on every console-page request (limits log exposure).
    assert "Path=/console/welcome" in set_cookie or "path=/console/welcome" in set_cookie
    user = STORE.find_user_by_email("alice@example.com")
    assert user is not None
    assert user.email_verified is True
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    assert live_credit_summary(workspace.id)["total_credits"] == 300_000


@pytest.mark.parametrize("provider", ["google", "github"])
@pytest.mark.parametrize(("referer", "expected"), [
    (None, None),
    ("https://other.example/pricing", None),
    ("http://testserver//invalid", None),
    ("http://testserver/docs?query=private", "/docs"),
])
def test_restarted_oauth_does_not_reuse_an_abandoned_signup_page(
    request: pytest.FixtureRequest, provider: str, referer: str | None, expected: str | None,
) -> None:
    client: TestClient = request.getfixturevalue(f"{provider}_client")
    first = client.get(
        f"/auth/{provider}/login", headers={"referer": "http://testserver/pricing"},
        follow_redirects=False,
    )
    assert first.status_code == 302
    assert client.cookies.get("tr_oauth_from", "").strip('"') == "/pricing"
    first_state = client.cookies.get("tr_oauth_state")
    retry = client.get(
        f"/auth/{provider}/login", headers={"referer": referer} if referer else {},
        follow_redirects=False,
    )
    assert retry.status_code == 302
    assert client.cookies.get("tr_oauth_state") != first_state
    value = client.cookies.get("tr_oauth_from")
    assert (value.strip('"') if value else None) == expected


@pytest.mark.asyncio
async def test_google_signup_records_the_page_it_started_on(
    google_client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    response = google_client.get(
        "/auth/google/login",
        headers={"referer": "http://testserver/pricing?plan=team#compare"},
        follow_redirects=False,
    )
    assert response.status_code == 302
    state = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    # Path only: the query and fragment never leave the browser. (The cookie
    # jar keeps the quoted wire value; the server unquotes it on read.)
    assert google_client.cookies.get("tr_oauth_from", "").strip('"') == "/pricing"

    async def fake_exchange(**_: Any) -> str:
        return "access-token"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> Any:
        from trusted_router.oauth_provider import OAuthUserInfo

        return OAuthUserInfo(
            sub="google-456",
            email="bob@example.com",
            email_verified=True,
            display_name="Bob",
        )

    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    with (
        patch("trusted_router.routes.oauth.exchange_code", fake_exchange),
        patch("trusted_router.routes.oauth.fetch_user", fake_fetch_user),
    ):
        resp = google_client.get(
            f"/google_oauth_callback?code=auth-code&state={state}",
            follow_redirects=False,
        )
    assert resp.status_code == 302
    signup = next(r for r in caplog.records if r.getMessage() == "acquisition.signup_completed")
    assert signup.signup_path == "/pricing"


def test_wallet_signup_records_the_page_it_started_on(
    client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    private_key = "0x" + "2" * 64
    address = Account.from_key(private_key).address
    challenge = client.post("/v1/auth/wallet/challenge", json={"address": address}).json()["data"]
    signature = Account.sign_message(
        encode_defunct(text=challenge["message"]), private_key=private_key
    ).signature.hex()
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    verify = client.post(
        "/v1/auth/wallet/verify",
        json={"address": address, "signature": "0x" + signature, "nonce": challenge["nonce"]},
        headers={"referer": "http://testserver/docs/mcp"},
    )
    assert verify.status_code == 200, verify.text
    signup = next(r for r in caplog.records if r.getMessage() == "acquisition.signup_completed")
    assert signup.signup_path == "/docs/mcp"


@pytest.mark.asyncio
async def test_google_callback_delegated_signup_starts_at_zero_without_management_key(
    google_client: TestClient,
) -> None:
    next_path = (
        "/auth?callback_url=https%3A%2F%2Fslopnazi.com%2Feditor"
        "&key_label=SlopNazi&limit=5&usage_limit_type=monthly"
        "&code_challenge=l9qsDumZjfytbJwJcNpcpBHIYjOpRMJbR1ZvanvB3dU&code_challenge_method=S256"
    )
    state = _begin_oauth(google_client, "google", next_path=next_path)

    async def fake_exchange(**_: Any) -> str:
        return "access-token"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> Any:
        from trusted_router.oauth_provider import OAuthUserInfo

        return OAuthUserInfo(
            sub="google-slopnazi-user",
            email="writer@example.com",
            email_verified=True,
            display_name="Writer",
        )

    with (
        patch("trusted_router.routes.oauth.exchange_code", fake_exchange),
        patch("trusted_router.routes.oauth.fetch_user", fake_fetch_user),
    ):
        response = google_client.get(
            f"/google_oauth_callback?code=auth-code&state={state}",
            follow_redirects=False,
        )

    assert response.status_code == 302
    assert response.headers["location"] == next_path
    assert "tr_pending_reveal=" not in response.headers.get("set-cookie", "")
    user = STORE.find_user_by_email("writer@example.com")
    assert user is not None
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    assert live_credit_summary(workspace.id)["total_credits"] == 0
    assert STORE.list_keys(workspace.id) == []

    consent = google_client.get(response.headers["location"])
    assert consent.status_code == 200
    assert "$0.00 available" in consent.text
    assert "This account starts at $0" in consent.text
    assert 'value="5"' in consent.text
    assert '<option value="monthly" selected>' in consent.text


@pytest.mark.asyncio
async def test_google_callback_for_returning_user_sets_no_pending_reveal(
    google_client: TestClient,
) -> None:
    """Returning users (existing_user is not None) skipped the signup path,
    so `result.raw_key` is None and we MUST NOT set a pending-reveal cookie
    pointing at a stale value. A returning user already has API keys; the
    welcome page's one-shot reveal is meaningless for them and the cookie
    would only widen the log-exposure surface."""
    state = _begin_oauth(google_client, "google")

    # Seed an existing user so first_time=False
    seeded = STORE.signup(email="bob@example.com")
    assert seeded is not None

    async def fake_exchange(**_: Any) -> str:
        return "access-token"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> Any:
        from trusted_router.oauth_provider import OAuthUserInfo

        return OAuthUserInfo(
            sub="google-bob",
            email="bob@example.com",
            email_verified=True,
            display_name="Bob",
        )

    with (
        patch("trusted_router.routes.oauth.exchange_code", fake_exchange),
        patch("trusted_router.routes.oauth.fetch_user", fake_fetch_user),
    ):
        resp = google_client.get(
            f"/google_oauth_callback?code=c&state={state}",
            follow_redirects=False,
        )
    assert resp.status_code == 302
    assert resp.headers["location"] == "/console/api-keys"  # not welcome
    assert "tr_pending_reveal=" not in resp.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_google_callback_rejects_unverified_email(google_client: TestClient) -> None:
    state = _begin_oauth(google_client, "google")

    async def fake_exchange(**_: Any) -> str:
        return "tok"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> Any:
        from trusted_router.oauth_provider import OAuthUserInfo

        return OAuthUserInfo(
            sub="g-456",
            email="bob@example.com",
            email_verified=False,
            display_name=None,
        )

    with (
        patch("trusted_router.routes.oauth.exchange_code", fake_exchange),
        patch("trusted_router.routes.oauth.fetch_user", fake_fetch_user),
    ):
        resp = google_client.get(
            f"/google_oauth_callback?code=x&state={state}",
            follow_redirects=False,
        )
    assert resp.status_code == 400


# ── GitHub OAuth ────────────────────────────────────────────────────────────


def test_github_login_redirects_with_state_cookie(github_client: TestClient) -> None:
    resp = github_client.get("/auth/github/login", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("https://github.com/login/oauth/authorize")


@pytest.mark.asyncio
async def test_github_oauth_helpers_use_verified_primary_email(httpx_mock) -> None:
    from trusted_router.oauth_provider import GITHUB, exchange_code, fetch_user

    github_user_url = "https://api.github.com/user"
    github_emails_url = "https://api.github.com/user/emails"

    httpx_mock.add_response(
        method="POST",
        url=GITHUB.token_url,
        json={"access_token": "github-access-token"},
    )
    token = await exchange_code(
        provider=GITHUB,
        code="github-code",
        client_id="client-id",
        client_secret="client-secret",  # noqa: S106 - test fixture secret.
        redirect_uri="https://trustedrouter.com/github_oauth_callback",
    )
    assert token == "github-access-token"  # noqa: S105 - expected test token.
    token_request = httpx_mock.get_request(method="POST", url=GITHUB.token_url)
    assert token_request is not None
    assert b"code=github-code" in token_request.content

    httpx_mock.add_response(
        method="GET",
        url=github_user_url,
        json={
            "id": 123,
            "login": "alice",
            "email": "fallback@example.com",
            "name": "Alice",
            "avatar_url": "https://example.test/alice.png",
            "created_at": "2011-01-25T18:44:36Z",
        },
    )
    httpx_mock.add_response(
        method="GET",
        url=github_emails_url,
        json=[
            {"email": "secondary@example.com", "primary": False, "verified": True},
            {"email": "primary@example.com", "primary": True, "verified": True},
        ],
    )
    info = await fetch_user(provider=GITHUB, access_token=token)
    assert info.email == "primary@example.com"
    assert info.email_verified is True
    assert info.provider_login == "alice"
    assert info.provider_account_created_at == "2011-01-25T18:44:36Z"
    for request in httpx_mock.get_requests():
        if str(request.url) in {github_user_url, github_emails_url}:
            assert request.headers["authorization"] == "Bearer github-access-token"
            assert request.headers["user-agent"] == "TrustedRouter"


@pytest.mark.asyncio
async def test_github_oauth_helper_marks_fallback_email_unverified(httpx_mock) -> None:
    from trusted_router.oauth_provider import GITHUB, fetch_user

    github_user_url = "https://api.github.com/user"
    github_emails_url = "https://api.github.com/user/emails"
    httpx_mock.add_response(
        method="GET",
        url=github_user_url,
        json={"id": 123, "login": "alice", "email": "fallback@example.com"},
    )
    httpx_mock.add_response(method="GET", url=github_emails_url, json=[])

    info = await fetch_user(provider=GITHUB, access_token="github-access-token")  # noqa: S106

    assert info.email == "fallback@example.com"
    assert info.email_verified is False


@pytest.mark.asyncio
async def test_github_callback_creates_session(github_client: TestClient) -> None:
    state = _begin_oauth(github_client, "github")

    async def fake_exchange(**_: Any) -> str:
        return "gh-tok"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> Any:
        from trusted_router.oauth_provider import OAuthUserInfo

        return OAuthUserInfo(
            sub="42",
            email="gh@example.com",
            email_verified=True,
            display_name="Alice",
        )

    with (
        patch("trusted_router.routes.oauth.exchange_code", fake_exchange),
        patch("trusted_router.routes.oauth.fetch_user", fake_fetch_user),
    ):
        resp = github_client.get(
            f"/github_oauth_callback?code=c&state={state}",
            follow_redirects=False,
        )
    assert resp.status_code == 302
    assert resp.headers["location"] == "/console/welcome?first=1"


@pytest.mark.asyncio
@pytest.mark.parametrize(("email", "account_age_days", "expected_credit"), [
    ("gh@example.com", 400, 300_000),
    ("gh@example.com", 31, 300_000),
    ("gh@example.com", 29, 0),
    ("gh@example.com", 0, 0),
    ("gh@example.com", None, 0),
    ("farmsignup364852@hotmail.com", 400, 0),
    ("Someone@HOTMAIL.co.uk", 400, 0),
])
async def test_github_signup_records_account_age_and_gates_starter_credit(
    github_client: TestClient, email: str, account_age_days: int | None, expected_credit: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from datetime import UTC, datetime, timedelta

    caplog.set_level("INFO", logger="trusted_router.services.abuse_tripwires")

    created_at = (
        None if account_age_days is None
        else (datetime.now(UTC) - timedelta(days=account_age_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    state = _begin_oauth(github_client, "github")

    async def fake_exchange(**_: Any) -> str:
        return "gh-tok"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> Any:
        from trusted_router.oauth_provider import OAuthUserInfo

        return OAuthUserInfo(
            sub="42",
            email=email,
            email_verified=True,
            display_name="Alice",
            provider_login="alice-gh",
            provider_account_created_at=created_at,
        )

    with (
        patch("trusted_router.routes.oauth.exchange_code", fake_exchange),
        patch("trusted_router.routes.oauth.fetch_user", fake_fetch_user),
    ):
        resp = github_client.get(
            f"/github_oauth_callback?code=c&state={state}",
            # Privacy opt-out skips acquisition tracking, never abuse review.
            headers={"DNT": "1", "Sec-GPC": "1"},
            follow_redirects=False,
        )
    assert resp.status_code == 302
    user = STORE.find_user_by_email(email)
    assert user is not None
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    assert live_credit_summary(workspace.id)["total_credits"] == expected_credit
    user = STORE.get_user(user.id)
    assert user is not None
    assert user.github_login == "alice-gh"
    assert user.github_account_created_at == created_at
    new_account = account_age_days is not None and account_age_days < 1
    assert (f"new_github_account workspace={workspace.id}" in caplog.text) is new_account


# ── Wallet / SIWE ───────────────────────────────────────────────────────────


def test_wallet_challenge_returns_siwe_message(client: TestClient) -> None:
    address = "0x" + "a" * 40
    resp = client.post("/v1/auth/wallet/challenge", json={"address": address})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert "wants you to sign in" in data["message"]
    assert data["nonce"] in data["message"]
    assert data["expires_at"]


def test_wallet_verify_success_creates_active_wallet_only_session_with_zero_credits(
    client: TestClient,
) -> None:
    private_key = "0x" + "1" * 64
    address = Account.from_key(private_key).address
    challenge = client.post("/v1/auth/wallet/challenge", json={"address": address})
    message = challenge.json()["data"]["message"]
    nonce = challenge.json()["data"]["nonce"]
    signature = Account.sign_message(
        encode_defunct(text=message), private_key=private_key
    ).signature.hex()

    verify = client.post(
        "/v1/auth/wallet/verify",
        json={"address": address, "signature": "0x" + signature, "nonce": nonce},
    )
    assert verify.status_code == 200, verify.text
    data = verify.json()["data"]
    assert data["redirect"] == "/console/api-keys"
    assert data["state"] == "active"
    assert data["email_required"] is False
    assert "tr_session=" in verify.headers.get("set-cookie", "")
    user = STORE.find_user_by_wallet(address)
    assert user is not None
    assert user.email is None
    assert user.email_verified is False
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    assert data["workspace_id"] == workspace.id
    assert live_credit_summary(workspace.id)["total_credits"] == 0
    session_cookie = client.cookies.get("tr_session")
    assert session_cookie is not None
    session = STORE.get_auth_session_by_raw(session_cookie)
    assert session is not None
    assert session.state == "active"
    assert session.workspace_id == workspace.id

    console = client.get("/console/api-keys")
    assert console.status_code == 200
    assert "API Keys" in console.text

    second_challenge = client.post(
        "/v1/auth/wallet/challenge",
        json={"address": address},
    ).json()["data"]
    second_signature = Account.sign_message(
        encode_defunct(text=second_challenge["message"]),
        private_key=private_key,
    ).signature.hex()
    second_verify = client.post(
        "/v1/auth/wallet/verify",
        json={
            "address": address,
            "signature": "0x" + second_signature,
            "nonce": second_challenge["nonce"],
        },
    )
    assert second_verify.status_code == 200
    assert len(STORE.list_workspaces_for_user(user.id)) == 1
    assert live_credit_summary(workspace.id)["total_credits"] == 0


def test_wallet_verify_replay_rejects_second_use(client: TestClient) -> None:
    private_key = "0x" + "2" * 64
    address = Account.from_key(private_key).address
    challenge = client.post("/v1/auth/wallet/challenge", json={"address": address})
    message = challenge.json()["data"]["message"]
    nonce = challenge.json()["data"]["nonce"]
    signature = (
        "0x"
        + Account.sign_message(
            encode_defunct(text=message), private_key=private_key
        ).signature.hex()
    )
    first = client.post(
        "/v1/auth/wallet/verify",
        json={"address": address, "signature": signature, "nonce": nonce},
    )
    assert first.status_code == 200
    second = client.post(
        "/v1/auth/wallet/verify",
        json={"address": address, "signature": signature, "nonce": nonce},
    )
    assert second.status_code == 400


def test_wallet_user_created_workspaces_do_not_receive_trial_credits(
    client: TestClient,
) -> None:
    private_key = "0x" + "7" * 64
    address = Account.from_key(private_key).address
    challenge = client.post("/v1/auth/wallet/challenge", json={"address": address})
    message = challenge.json()["data"]["message"]
    nonce = challenge.json()["data"]["nonce"]
    signature = (
        "0x"
        + Account.sign_message(
            encode_defunct(text=message), private_key=private_key
        ).signature.hex()
    )

    verify = client.post(
        "/v1/auth/wallet/verify",
        json={"address": address, "signature": signature, "nonce": nonce},
    )
    assert verify.status_code == 200

    created = client.post("/v1/workspaces", json={"name": "Wallet org"})

    assert created.status_code == 201, created.text
    workspace_id = created.json()["data"]["id"]
    assert live_credit_summary(workspace_id)["total_credits"] == 0


def test_wallet_verify_rejects_wrong_address(client: TestClient) -> None:
    private_key = "0x" + "3" * 64
    real_address = Account.from_key(private_key).address
    fake_address = "0x" + "f" * 40
    challenge = client.post("/v1/auth/wallet/challenge", json={"address": fake_address})
    message = challenge.json()["data"]["message"]
    nonce = challenge.json()["data"]["nonce"]
    signature = (
        "0x"
        + Account.sign_message(
            encode_defunct(text=message), private_key=private_key
        ).signature.hex()
    )
    # Signed by `real_address`, but we tell the server it's `fake_address`.
    resp = client.post(
        "/v1/auth/wallet/verify",
        json={"address": fake_address, "signature": signature, "nonce": nonce},
    )
    assert resp.status_code == 400
    assert real_address  # silence unused-warning


def test_wallet_email_page_requires_pending_metamask_session(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session

    response = client.get("/auth/wallet/email")

    assert response.status_code == 401
    assert response.json()["error"]["type"] == "unauthorized"


def _wallet_email_csrf(client: TestClient) -> str:
    form = client.get("/auth/wallet/email")
    assert form.status_code == 200, form.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', form.text)
    assert match is not None
    return match.group(1)


def test_wallet_email_submit_does_not_attach_or_reveal_a_taken_email(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("trusted_router.routes.email_verify.get_email_service", lambda _: WalletMailbox())
    STORE.ensure_user("taken@example.com")
    user = STORE.create_wallet_user("0x" + "7" * 40)
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="metamask",
        label=user.wallet_address or "",
        ttl_seconds=3600,
        state="pending_email",
    )
    client.cookies.set("tr_session", raw_token)

    response = client.post(
        "/auth/wallet/email",
        data={"email": "Taken@Example.com", "csrf_token": _wallet_email_csrf(client)},
    )

    assert response.status_code == 200
    assert "already has an account" not in response.text
    assert 'action="/auth/verify-email"' in response.text
    assert STORE.get_user(user.id).email is None


def test_wallet_email_code_upgrades_only_the_pending_session(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mailbox = WalletMailbox()
    monkeypatch.setattr("trusted_router.routes.email_verify.get_email_service", lambda _: mailbox)
    user = STORE.create_wallet_user("0x" + "8" * 40)
    raw_token, session = STORE.create_auth_session(
        user_id=user.id,
        provider="metamask",
        label=user.wallet_address or "",
        ttl_seconds=3600,
        state="pending_email",
    )
    client.cookies.set("tr_session", raw_token)

    response = client.post(
        "/auth/wallet/email",
        data={"email": "Wallet.User@Example.com", "csrf_token": _wallet_email_csrf(client)},
    )

    assert response.status_code == 200
    fields = mailbox.confirmation(response.text)
    updated = STORE.get_user(user.id)
    assert updated.email is None and not updated.email_verified
    verify = client.post("/auth/wallet/email/verify", data=fields, follow_redirects=False)
    assert verify.status_code == 302
    assert verify.headers["location"] == "/console/welcome?first=1"
    refreshed = STORE.get_user(user.id)
    assert refreshed.email == "wallet.user@example.com"
    assert refreshed.email_verified is True
    assert STORE.get_auth_session_by_raw(raw_token).state == "active"
    assert session.hash


# ── Email verification ──────────────────────────────────────────────────────


@pytest.mark.parametrize("prefix", ["", "/v1"])
def test_legacy_signup_link_never_verifies_or_upgrades_session(client: TestClient, prefix: str) -> None:
    user = STORE.ensure_user("legacy@example.com", email="legacy@example.com", email_verified=False)
    raw, _ = STORE.create_auth_session(user_id=user.id, provider="email", label="legacy@example.com",
                                       ttl_seconds=3600, state="pending_email")
    client.cookies.set("tr_session", raw)
    token, _ = STORE.create_verification_token(user_id=user.id, purpose="signup", ttl_seconds=3600)
    result = client.get(prefix + "/auth/verify-email", params={"token": token}, follow_redirects=False)
    assert result.status_code == 410 and token not in result.text
    assert not STORE.get_user(user.id).email_verified
    assert STORE.get_auth_session_by_raw(raw).state == "pending_email"
    assert STORE.consume_verification_token(token, purpose="signup") is not None


def test_signed_in_non_wallet_verifies_only_address_on_file(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    mailbox = WalletMailbox()
    monkeypatch.setattr("trusted_router.routes.email_verify.get_email_service", lambda _: mailbox)
    user = STORE.ensure_user("existing@example.com", email="existing@example.com", email_verified=False)
    raw, _ = STORE.create_auth_session(user_id=user.id, provider="email", label="existing@example.com",
                                       ttl_seconds=3600, state="active")
    assert client.get("/auth/verify-email").status_code == 401
    client.cookies.set("tr_session", raw)
    assert 'href="/auth/verify-email"' in client.get("/console/account/preferences").text
    form = client.get("/auth/verify-email")
    assert form.status_code == 200 and 'value="existing@example.com"' in form.text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', form.text)
    assert csrf is not None
    request_path = "/auth/verify-email/request"
    assert client.post(request_path, data={"email": user.email, "csrf_token": "wrong"}).status_code == 403
    assert client.post(request_path, data={"email": "other@example.com", "csrf_token": csrf[1]}).status_code == 400
    assert not mailbox.sent
    issued = client.post(request_path, data={"email": user.email, "csrf_token": csrf[1]})
    assert issued.status_code == 200
    fields = mailbox.confirmation(issued.text)
    assert not STORE.get_user(user.id).email_verified
    client.cookies.clear()
    assert client.post("/auth/verify-email", data=fields).status_code == 401
    other_raw, _ = STORE.create_auth_session(user_id=user.id, provider="email", label="existing@example.com",
                                             ttl_seconds=3600, state="active")
    client.cookies.set("tr_session", other_raw)
    other_form = client.get("/auth/verify-email")
    other_csrf = re.search(r'name="csrf_token" value="([^"]+)"', other_form.text)
    assert other_csrf is not None and other_csrf[1] != fields["csrf_token"]
    assert client.post("/auth/verify-email", data={**fields, "csrf_token": other_csrf[1]}).status_code == 400
    assert not STORE.get_user(user.id).email_verified
    client.cookies.set("tr_session", raw)
    assert client.post("/auth/verify-email", data={**fields, "csrf_token": ""}).status_code == 403
    assert client.post("/auth/verify-email", data={**fields, "email": "other@example.com"}).status_code == 400
    assert client.post("/auth/verify-email", data=fields, follow_redirects=False).status_code == 303
    assert STORE.get_user(user.id).email == "existing@example.com" and STORE.get_user(user.id).email_verified
    assert client.post("/auth/verify-email", data=fields).status_code == 400


# ── Console pages ───────────────────────────────────────────────────────────


# Console key mutations require a same-origin POST, as a browser sends.
_SAME_ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def console_session() -> tuple[TestClient, str]:
    settings = Settings(environment="local")
    app = create_app(settings, init_observability=False)
    client = TestClient(app)
    user = STORE.ensure_user("alice@example.com")
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_token)
    return client, raw_token


@pytest.mark.parametrize(
    "path,marker",
    [
        ("/console/api-keys", "API Keys"),
        ("/console/credits", "Credits"),
        ("/console/activity", "Recent activity"),
        ("/console/byok", "BYOK"),
        ("/console/routing", "Routing"),
        ("/console/settings", "Workspace settings"),
        ("/console/account/preferences", "Account preferences"),
    ],
)
def test_console_pages_render_with_session(
    console_session: tuple[TestClient, str], path: str, marker: str
) -> None:
    client, _ = console_session
    resp = client.get(path)
    assert resp.status_code == 200
    assert marker in resp.text
    assert "Sign out" in resp.text
    assert "/static/charter.css?v=" in resp.text
    assert 'class="brand-mark"' in resp.text


@pytest.mark.parametrize(
    "path",
    [
        "/console/api-keys",
        "/console/credits",
        "/console/activity",
        "/console/byok",
        "/console/routing",
        "/console/settings",
        "/console/account/preferences",
    ],
)
def test_console_pages_redirect_without_session(client: TestClient, path: str) -> None:
    resp = client.get(path, follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/?reason=signin"


def test_console_root_redirects_to_api_keys(console_session: tuple[TestClient, str]) -> None:
    client, _ = console_session
    resp = client.get("/console", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/console/api-keys"


def test_console_activity_renders_usage_panel(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    resp = client.get("/console/activity")
    console_css = (
        Path(__file__).resolve().parents[1] / "src" / "trusted_router" / "static" / "console.css"
    ).read_text(encoding="utf-8")

    assert resp.status_code == 200
    assert '<section class="panel usage-panel" data-usage-panel>' in resp.text
    assert '<input type="radio" name="usage-range" value="1h">' in resp.text
    assert '<input type="radio" name="usage-range" value="6h">' in resp.text
    assert '<input type="radio" name="usage-range" value="24h">' in resp.text
    assert '<input type="radio" name="usage-range" value="7d">' in resp.text
    assert '<input type="radio" name="usage-range" value="30d" checked>' in resp.text
    assert '<input type="radio" name="usage-range" value="90d">' in resp.text
    assert 'name="usage-days"' not in resp.text
    assert "<span>1h</span>" in resp.text
    assert "<span>6h</span>" in resp.text
    assert "<span>24h</span>" in resp.text
    assert "<span>7d</span>" in resp.text
    assert "<span>30d</span>" in resp.text
    assert "<span>90d</span>" in resp.text
    assert "data-usage-chart" in resp.text
    assert "data-usage-breakdown" in resp.text
    assert "/console/activity/usage.json" in resp.text
    assert "range: state.range" in resp.text
    assert 'by_model: "1"' in resp.text
    assert 'setStatus("0 requests", "")' in resp.text
    assert "No usage in ${rangeText.toLowerCase()}" in resp.text
    assert "data-usage-empty-message" in resp.text
    assert "data-usage-expand-range" in resp.text
    assert 'const truncatedPrefix = data.truncated ? "≥" : "";' in resp.text
    assert (
        "Partial data — some rows were not scanned; narrow the range for an exact total"
        in resp.text
    )
    assert "Spend" in resp.text
    assert "Tokens" in resp.text
    assert "Requests" in resp.text
    assert resp.text.index("<h2>Usage</h2>") < resp.text.index("<h2>Recent activity</h2>")
    assert ".usage-layout[hidden]" in console_css


def test_console_activity_usage_endpoint_uses_range_param(
    console_session: tuple[TestClient, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _USAGE_CACHE.clear()
    client, _ = console_session
    user = STORE.find_user_by_email("alice@example.com")
    assert user is not None
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    calls: list[tuple[str, int, str, str | None, bool]] = []

    def spy_usage_series(
        self: InMemoryStore,
        workspace_id: str,
        *,
        window_minutes: int,
        granularity: str,
        api_key_hash: str | None = None,
        by_model: bool = False,
    ) -> dict[str, Any]:
        _ = self
        calls.append((workspace_id, window_minutes, granularity, api_key_hash, by_model))
        return {
            "granularity": granularity,
            "start_day": "2026-07-08",
            "end_day": "2026-07-08",
            "truncated": False,
            "buckets": [],
            "by_model": {"model-a": []} if by_model else {},
        }

    monkeypatch.setattr(InMemoryStore, "usage_series", spy_usage_series)

    response = client.get("/console/activity/usage.json?range=1h&by_model=1&api_key_hash=key_a")

    assert response.status_code == 200
    assert response.json()["range"] == "1h"
    assert response.json()["granularity"] == "minute"
    assert calls == [(workspace.id, 60, "minute", "key_a", True)]


def test_console_activity_usage_endpoint_rejects_invalid_range(
    console_session: tuple[TestClient, str],
) -> None:
    _USAGE_CACHE.clear()
    client, _ = console_session

    response = client.get("/console/activity/usage.json?range=2h")

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "invalid range"


def test_console_welcome_reveals_raw_key_from_pending_reveal_cookie(
    console_session: tuple[TestClient, str],
) -> None:
    """The /console/welcome reveal flow MUST honor the `tr_pending_reveal`
    cookie when `first=1` is in the URL. Without this assertion the
    template's "this key has already been displayed" fallback ships every
    first login — that was the 2026-05-23 Gabriella bug.

    Also asserts the cookie is cleared on read so a refresh of the same
    URL falls through to the static fallback (one-shot reveal semantics)."""
    client, _ = console_session
    fake_raw_key = "sk-tr-v1-test-reveal-secret-abc123"  # noqa: S105 - test fixture
    client.cookies.set("tr_pending_reveal", fake_raw_key, domain="testserver.local", path="/console/welcome")

    resp = client.get("/console/welcome?first=1", follow_redirects=False)
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "private, no-store"
    assert resp.text.count(fake_raw_key) == 2, (
        "the raw API key must appear in the direct reveal and the visible "
        "Claude Code / Codex message"
    )
    page = BeautifulSoup(resp.text, "html.parser")
    assert page.select_one("code#welcome-api-key").get_text(strip=True) == fake_raw_key
    assert page.select_one('button[data-copy-secret="welcome-api-key"][aria-label="Copy API key"]')
    assert page.select_one(
        'button[data-copy-template-target="welcome-agent-message"][data-secret-source="welcome-api-key"]'
    )
    agent_message = page.select_one("pre#welcome-agent-message[data-copy-lines]")
    assert agent_message is not None
    assert fake_raw_key in agent_message.get_text()
    assert "YOUR_TRUSTEDROUTER_API_KEY" not in agent_message.get_text()
    assert resp.text.index('id="welcome-agent-message"') < resp.text.index('id="welcome-api-key"')
    # The page marks the reveal as one time only, and shows no "already
    # displayed" fallback while the key is on screen.
    assert page.select_one(".activation-key-panel [data-one-time-reveal]")
    assert not page.select_one("[data-key-already-revealed]")
    # The live first call goes through the session-scoped chat proxy.
    flow = page.select_one("[data-first-call-flow]")
    assert flow is not None
    assert flow["data-endpoint"] == "https://api.trustedrouter.com/v1/chat/completions"
    assert flow["data-key-source"] == "welcome-api-key"
    assert page.select_one('button[data-action="run-first-call"]')
    # Each setup tab controls a panel whose copy button inserts this key, and
    # every snippet targets the configured API base URL.
    tabs = page.select('[role="tab"][data-setup-tab]')
    assert tabs
    api_base_url = client.app.state.settings.api_base_url
    for tab in tabs:
        panel = page.select_one(f'[data-setup-panel]#{tab["aria-controls"]}')
        assert panel is not None, tab["aria-controls"]
        assert panel.select_one('button[data-secret-source="welcome-api-key"]')
        assert api_base_url in panel.select_one("pre").get_text()
    assert page.select_one('a[href="https://trust.trustedrouter.com"]')
    # One-shot: cookie must be cleared on the response so a refresh
    # doesn't re-reveal the key.
    set_cookie = resp.headers.get("set-cookie", "")
    assert "tr_pending_reveal=" in set_cookie
    # delete_cookie sets value to "" with Max-Age=0 (or expired Expires)
    assert (
        'tr_pending_reveal=""' in set_cookie
        or "tr_pending_reveal=;" in set_cookie
        or "Max-Age=0" in set_cookie
        or "max-age=0" in set_cookie
    ), f"expected tr_pending_reveal cookie to be cleared; got {set_cookie!r}"
    refreshed = client.get("/console/welcome?first=1")
    assert fake_raw_key not in refreshed.text
    assert BeautifulSoup(refreshed.text, "html.parser").select_one("[data-key-already-revealed]")
    assert "data-rewards-key-card" not in resp.text


def test_console_specific_styles_load_after_shared_charter_styles() -> None:
    layout = (
        Path(__file__).resolve().parents[1] / "src/trusted_router/templates/console/_layout.html"
    ).read_text(encoding="utf-8")

    assert layout.index("/static/charter.css") < layout.index("/static/console.css")


def test_console_welcome_without_first_query_does_not_read_pending_reveal(
    console_session: tuple[TestClient, str],
) -> None:
    """If the user re-visits /console/welcome without `?first=1` (e.g.
    bookmark, browser back), the reveal cookie MUST NOT be consumed.
    This protects the one-shot invariant for the case where the user
    arrived at the welcome page out-of-order."""
    client, _ = console_session
    fake_raw_key = "sk-tr-v1-test-noconsume-xyz"  # noqa: S105 - test fixture
    client.cookies.set("tr_pending_reveal", fake_raw_key)

    resp = client.get("/console/welcome", follow_redirects=False)
    assert resp.status_code == 200
    # The page renders the fallback message; the cookie is left for a
    # later legitimate `?first=1` request to consume.
    assert fake_raw_key not in resp.text
    assert 'id="welcome-agent-message"' not in resp.text
    assert "data-key-already-revealed" in resp.text
    # Cookie not cleared — the response should NOT include a delete-cookie
    # header for tr_pending_reveal.
    set_cookie = resp.headers.get("set-cookie", "")
    assert "tr_pending_reveal" not in set_cookie or (
        "tr_pending_reveal=" + fake_raw_key in set_cookie  # tolerated no-op
    )


def test_console_create_api_key_form_repeats_raw_key_in_agent_message(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    resp = client.post(
        "/console/api-keys",
        data={"name": "console-created", "limit": "0.000001"},
        headers=_SAME_ORIGIN,
    )

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "private, no-store"
    assert "console-created" in resp.text
    match = re.search(r"sk-tr-v1-[A-Za-z0-9_-]+", resp.text)
    assert match is not None
    # Shown twice on this one response (the key itself and the agent
    # message), with the one-time warning, and never again.
    assert resp.text.count(match.group(0)) == 2
    page = BeautifulSoup(resp.text, "html.parser")
    assert page.select_one("code#created-api-key").get_text(strip=True) == match.group(0)
    assert page.select_one('button[data-copy-secret="created-api-key"][aria-label="Copy API key"]')
    assert page.select_one("[data-one-time-reveal]")
    agent_message = page.select_one("#created-agent-message[data-copy-lines]")
    assert agent_message is not None
    assert match.group(0) in agent_message.get_text()
    assert "YOUR_TRUSTEDROUTER_API_KEY" not in agent_message.get_text()
    assert resp.text.index('id="created-agent-message"') < resp.text.index('id="created-api-key"')
    assert match.group(0) not in client.get("/console/api-keys").text
    workspace_id = next(iter(STORE.workspaces))
    keys = STORE.list_keys(workspace_id)
    assert len(keys) == 1
    assert keys[0].limit_microdollars == 1


def test_console_welcome_without_credits_routes_to_funding(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    workspace = next(iter(STORE.workspaces.values()))
    STORE.credit_money[workspace.id].total_credits_microdollars = 0
    fake_raw_key = "sk-tr-v1-zero-credit-reveal"  # noqa: S105 - test fixture
    client.cookies.set("tr_pending_reveal", fake_raw_key)

    response = client.get("/console/welcome?first=1")

    assert response.status_code == 200
    assert fake_raw_key in response.text
    assert 'data-copy-secret="welcome-api-key"' in response.text
    page = BeautifulSoup(response.text, "html.parser")
    # With no spendable balance the live check is replaced by a route to
    # funding; the key is still revealed so it is not lost.
    assert page.select_one('.activation-credit-needed a[href="/console/credits"]')
    assert 'class="console-balance is-empty"' in response.text
    assert "data-rewards-key-card" not in response.text
    assert "data-key-onboarding" not in response.text
    assert "key-list-panel" not in response.text
    assert 'data-action="run-first-call"' not in response.text


def test_console_create_api_key_uses_decimal_money_and_rejects_invalid_limit(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    precise = client.post(
        "/console/api-keys",
        data={"name": "precise-limit", "limit": "25.123456"},
        headers=_SAME_ORIGIN,
    )

    assert precise.status_code == 200
    workspace_id = next(iter(STORE.workspaces))
    keys = STORE.list_keys(workspace_id)
    assert len(keys) == 1
    assert keys[0].limit_microdollars == 25_123_456

    invalid = client.post(
        "/console/api-keys",
        data={"name": "bad-limit", "limit": "not-a-number"},
        headers=_SAME_ORIGIN,
        follow_redirects=False,
    )

    assert invalid.status_code == 303
    assert invalid.headers["location"] == "/console/api-keys?error=limit"
    assert [key.name for key in STORE.list_keys(workspace_id)] == ["precise-limit"]


def test_console_api_key_budget_can_be_edited_and_cleared(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    created = client.post(
        "/console/api-keys",
        data={"name": "editable-budget", "limit": "1"},
        headers=_SAME_ORIGIN,
    )
    assert created.status_code == 200
    workspace_id = next(iter(STORE.workspaces))
    key = STORE.list_keys(workspace_id)[0]

    page = client.get("/console/api-keys")
    assert page.status_code == 200
    assert f'action="/console/api-keys/{key.hash}/limit"' in page.text
    assert 'value="1"' in page.text

    updated = client.post(
        f"/console/api-keys/{key.hash}/limit",
        data={"limit": "25.123456"},
        headers=_SAME_ORIGIN,
        follow_redirects=False,
    )
    assert updated.status_code == 303
    assert updated.headers["location"] == "/console/api-keys?saved=limit"
    refreshed = STORE.get_key_by_hash(key.hash)
    assert refreshed is not None
    assert refreshed.limit_microdollars == 25_123_456

    updated_page = client.get("/console/api-keys")
    assert 'value="25.123456"' in updated_page.text
    assert "Used $0.00 of $25.12" in updated_page.text

    cleared = client.post(
        f"/console/api-keys/{key.hash}/limit",
        data={"limit": ""},
        headers=_SAME_ORIGIN,
        follow_redirects=False,
    )
    assert cleared.status_code == 303
    refreshed = STORE.get_key_by_hash(key.hash)
    assert refreshed is not None
    assert refreshed.limit_microdollars is None


def test_console_api_key_budget_rejects_invalid_and_wrong_workspace_keys(
    console_session: tuple[TestClient, str],
) -> None:
    client, raw_token = console_session
    session = STORE.get_auth_session_by_raw(raw_token)
    assert session is not None
    workspace_id = STORE.list_workspaces_for_user(session.user_id)[0].id
    _, key = STORE.create_api_key(
        workspace_id=workspace_id,
        name="unchanged-budget",
        creator_user_id=session.user_id,
        limit_microdollars=12_000_000,
    )

    invalid = client.post(
        f"/console/api-keys/{key.hash}/limit",
        data={"limit": "not-a-number"},
        headers=_SAME_ORIGIN,
        follow_redirects=False,
    )
    assert invalid.status_code == 303
    assert invalid.headers["location"] == "/console/api-keys?error=limit"
    refreshed = STORE.get_key_by_hash(key.hash)
    assert refreshed is not None
    assert refreshed.limit_microdollars == 12_000_000

    other_user = STORE.ensure_user("other@example.com", email="other@example.com")
    other_workspace = STORE.create_workspace(owner_user_id=other_user.id, name="Other Workspace")
    _, other_key = STORE.create_api_key(
        workspace_id=other_workspace.id,
        name="other-workspace-key",
        creator_user_id=other_user.id,
    )
    blocked = client.post(
        f"/console/api-keys/{other_key.hash}/limit",
        data={"limit": "99"},
        headers=_SAME_ORIGIN,
        follow_redirects=False,
    )
    assert blocked.status_code == 404
    other_refreshed = STORE.get_key_by_hash(other_key.hash)
    assert other_refreshed is not None
    assert other_refreshed.limit_microdollars is None


def test_console_workspace_selector_persists_session_workspace(
    console_session: tuple[TestClient, str],
) -> None:
    client, raw_token = console_session
    session = STORE.get_auth_session_by_raw(raw_token)
    assert session is not None
    personal = STORE.list_workspaces_for_user(session.user_id)[0]
    org = STORE.create_workspace(owner_user_id=session.user_id, name="Org Workspace")

    page = client.get("/console/api-keys")
    assert page.status_code == 200
    assert "Org Workspace" in page.text

    selected = client.post(
        "/console/workspaces/select",
        data={"workspace_id": org.id, "next": "/console/byok"},
        follow_redirects=False,
    )
    assert selected.status_code == 303
    assert selected.headers["location"] == "/console/byok"
    refreshed = STORE.get_auth_session_by_raw(raw_token)
    assert refreshed is not None
    assert refreshed.workspace_id == org.id

    console_pages = (
        "/console/api-keys",
        "/console/byok",
        "/console/routing",
        "/console/activity",
        "/console/broadcast",
        "/console/settings",
        "/console/credits",
        "/console/account/verification",
        "/console/account/preferences",
    )
    for path in console_pages:
        workspace_page = client.get(path)
        assert workspace_page.status_code == 200, path
        assert f'<option value="{org.id}" selected>' in workspace_page.text, path
        assert f'<option value="{personal.id}" selected>' not in workspace_page.text, path

    credits_page = client.get("/console/credits")
    normalized_credits = " ".join(credits_page.text.split())
    assert "with a $1.20 minimum fee" in normalized_credits
    assert "ACH fee is capped at $7.50" in normalized_credits

    created = client.post(
        "/console/api-keys",
        data={"name": "org-key", "limit": ""},
        headers=_SAME_ORIGIN,
    )
    assert created.status_code == 200
    assert [key.name for key in STORE.list_keys(org.id)] == ["org-key"]
    assert STORE.list_keys(personal.id) == []


def test_console_workspace_selector_rejects_open_redirect(
    console_session: tuple[TestClient, str],
) -> None:
    client, raw_token = console_session
    session = STORE.get_auth_session_by_raw(raw_token)
    assert session is not None
    workspace = STORE.list_workspaces_for_user(session.user_id)[0]

    selected = client.post(
        "/console/workspaces/select",
        data={"workspace_id": workspace.id, "next": "https://evil.example"},
        follow_redirects=False,
    )

    assert selected.status_code == 303
    assert selected.headers["location"] == "/console/api-keys"


def test_console_byok_rejects_environment_references(console_session: tuple[TestClient, str]) -> None:
    client, _ = console_session
    response = client.post(
        "/console/byok", data={"provider": "mistral", "secret_ref": "env://TEST_OPERATOR"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/console/byok?error=secret_ref"


def test_console_byok_form_stores_only_secret_reference_and_hint(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    resp = client.post(
        "/console/byok",
        data={
            "provider": "mistral",
            "api_key": "synthetic-mistral-test-key",
            "key_hint": "mis...1234",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/console/byok"
    page = client.get("/console/byok")
    assert "Mistral" in page.text
    assert "mis...1234" in page.text
    assert "MISTRAL_API_KEY" not in page.text


def test_console_byok_raw_key_is_envelope_encrypted(
    console_session: tuple[TestClient, str],
    test_settings,
) -> None:
    from trusted_router.byok_crypto import decrypt_byok_secret

    client, _ = console_session
    raw_key = "sk-ant-console-user-key-4321"
    resp = client.post(
        "/console/byok",
        data={"provider": "anthropic", "api_key": raw_key},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    workspace_id = next(iter(STORE.workspaces))
    config = STORE.get_byok_provider(workspace_id, "anthropic")
    assert config is not None
    assert config.secret_ref.startswith("byok://")
    assert config.key_hint == "sk-ant...4321"
    assert config.encrypted_secret is not None
    assert raw_key not in str(STORE.byok_store.providers)
    assert (
        decrypt_byok_secret(
            config.encrypted_secret,
            test_settings,
            workspace_id=workspace_id,
            provider="anthropic",
        )
        == raw_key
    )


def test_console_activity_displays_microdollar_costs(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    workspace_id = next(iter(STORE.workspaces))
    STORE.add_generation(
        Generation(
            id="gen-tiny-cost",
            request_id="req-tiny-cost",
            workspace_id=workspace_id,
            key_hash="key_missing",
            model="openai/gpt-5.4-nano",
            provider_name="OpenAI",
            app="tiny-cost-test",
            tokens_prompt=1,
            tokens_completion=1,
            total_cost_microdollars=1,
            usage_type="Credits",
            speed_tokens_per_second=1.0,
            finish_reason="stop",
            status="success",
            streamed=False,
        )
    )

    page = client.get("/console/activity")

    assert page.status_code == 200
    assert "$0.000001" in page.text
    assert "openai/gpt-5.4-nano" in page.text


def test_console_routing_credits_settings_and_preferences_show_operational_controls(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session

    routing = client.get("/console/routing")
    credits = client.get("/console/credits")
    settings = client.get("/console/settings")
    preferences = client.get("/console/account/preferences")

    assert routing.status_code == 200
    assert 'model="trustedrouter/auto"' in routing.text
    assert "trustedrouter/eu" in routing.text
    assert "us-central1" in routing.text
    assert "europe-west4" in routing.text
    assert "api-europe-west4.quillrouter.com" in routing.text

    assert credits.status_code == 200
    assert '<option value="auto">Card, instant</option>' in credits.text
    assert '<option value="stablecoin">USDC, usually within minutes</option>' in credits.text
    assert "Payment methods" in credits.text
    assert "Add a card" in credits.text
    assert "Auto refill" in credits.text
    assert "Continue to checkout" in credits.text

    assert settings.status_code == 200
    assert "Prompt and output handling" in settings.text
    assert "never logged" in settings.text
    assert "never logs prompt or output content" in settings.text
    assert "opt-in Batch API" in settings.text

    assert preferences.status_code == 200
    assert "alice@example.com" in preferences.text
    assert "google" in preferences.text


def test_console_credits_shows_pending_stripe_setup_state(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    workspace_id = next(iter(STORE.workspaces))
    STORE.set_stripe_customer(workspace_id, customer_id="cus_pending_setup")

    credits = client.get("/console/credits")

    assert credits.status_code == 200
    assert "Complete setup" in credits.text
    assert "Add a card" not in credits.text
    assert "data-checkout-change" not in credits.text
    assert 'data-auto-refill-switch' in credits.text
    assert 'disabled data-auto-refill-switch' in credits.text


def test_console_checkbox_inputs_are_not_full_width() -> None:
    css = (
        Path(__file__).resolve().parents[1] / "src" / "trusted_router" / "static" / "dashboard.css"
    ).read_text(encoding="utf-8")

    assert '.checkbox-row input[type="checkbox"]' in css
    assert "width:auto" in css
    assert "min-height:16px" in css


def test_console_checkout_post_does_not_404_in_local_mock_mode(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session

    resp = client.post(
        "/console/credits/checkout",
        data={"amount": "25", "payment_method": "auto"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/console/credits?checkout=mock"


def test_console_checkout_exposes_and_enforces_paypal_minimum(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    # A new workspace the PayPal guard admits: verified phone, one card top-up.
    user = STORE.ensure_user("alice@example.com")
    user.phone_verified = True
    assert STORE.add_lifetime_topup(user.id, 10_000_000, f"card-topup-{user.id}")
    page = client.get("/console/credits")

    assert page.status_code == 200
    assert 'data-paypal-minimum="20"' in page.text
    assert '<option value="paypal">PayPal, usually instant</option>' in page.text

    too_small = client.post(
        "/console/credits/checkout",
        data={"amount": "19.99", "payment_method": "paypal"},
        follow_redirects=False,
    )
    assert too_small.status_code == 400
    assert "at least 20" in too_small.json()["error"]["message"]

    minimum = client.post(
        "/console/credits/checkout",
        data={"amount": "20", "payment_method": "paypal"},
        follow_redirects=False,
    )
    assert minimum.status_code == 303
    assert minimum.headers["location"] == "/console/credits?checkout=mock"


def test_console_paypal_review_is_pending_not_success_or_failure(
    console_session: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.services.paypal_billing import PayPalCaptureResult

    client, _ = console_session
    monkeypatch.setattr(
        "trusted_router.routes.console.credits.capture_paypal_order_for_workspace",
        lambda **kwargs: PayPalCaptureResult(
            order_id="ORDER-PENDING", capture_id="CAPTURE-PENDING",
            workspace_id=kwargs["workspace_id"], amount_microdollars=25_000_000,
            credited=False, status="PENDING",
        ),
    )
    response = client.get(
        "/console/credits/paypal/capture?token=ORDER-PENDING", follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/console/credits?checkout=paypal_pending"
    page = client.get(response.headers["location"])
    assert page.status_code == 200
    assert "PayPal is reviewing your payment" in page.text
    assert "No credits have been added yet" in page.text
    assert "PayPal is reviewing your payment" not in client.get("/console/credits").text


def test_console_checkout_get_redirects_back_to_credits(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session

    resp = client.get("/console/credits/checkout", follow_redirects=False)

    assert resp.status_code == 302
    assert resp.headers["location"] == "/console/credits"


def test_console_checkout_redirects_to_stripe_stablecoin_session(monkeypatch) -> None:
    settings = Settings(
        environment="local",
        stripe_secret_key="sk_test_console_checkout",  # noqa: S106 - test fixture.
    )
    app = create_app(settings, init_observability=False)
    client = TestClient(app)
    user = STORE.ensure_user("checkout@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label="checkout@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_token)
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_console", "url": "https://checkout.stripe.test/session"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create", create_session
    )

    resp = client.post(
        "/console/credits/checkout",
        data={"amount": "25", "payment_method": "stablecoin"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "https://checkout.stripe.test/session"
    assert captured["payment_method_types"] == ["crypto"]
    assert captured["customer_email"] == "checkout@example.com"
    assert captured["metadata"]["workspace_id"] == workspace.id
    assert captured["metadata"]["payment_method"] == "stablecoin"
    assert captured["metadata"]["credit_amount_microdollars"] == "25000000"
    assert captured["metadata"]["processing_fee_cents"] == "59"
    assert captured["metadata"]["charge_amount_cents"] == "2559"
    assert captured["success_url"].endswith("/console/credits?checkout=success")
    assert captured["cancel_url"].endswith("/console/credits?checkout=cancel")


def test_console_add_payment_method_mock_saves_method(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    workspace_id = next(iter(STORE.workspaces))

    resp = client.post(
        "/console/credits/payment-methods/add",
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/console/credits?payment_method=mock"
    account = STORE.get_credit_account(workspace_id)
    assert account is not None
    assert account.stripe_customer_id
    assert account.stripe_payment_method_id
    page = client.get("/console/credits")
    details = client.get("/console/credits/stripe-details")
    assert "data-checkout-change" in page.text
    assert '<option value="card">Another card, instant</option>' in page.text
    assert "Manage in Stripe" in page.text
    assert "Test ····" in details.text
    assert "Remove" in page.text


def test_console_add_payment_method_redirects_to_stripe_setup_session(monkeypatch) -> None:
    settings = Settings(
        environment="local",
        stripe_secret_key="sk_test_console_setup",  # noqa: S106 - test fixture.
    )
    app = create_app(settings, init_observability=False)
    client = TestClient(app)
    user = STORE.ensure_user("setup@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label="setup@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_token)
    captured: dict[str, Any] = {}
    created_customer: dict[str, Any] = {}

    def create_customer(**kwargs: Any) -> dict[str, str]:
        created_customer.update(kwargs)
        return {"id": "cus_console_created"}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_setup_console", "url": "https://checkout.stripe.test/setup"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.Customer.create", create_customer
    )
    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create", create_session
    )

    resp = client.post(
        "/console/credits/payment-methods/add",
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "https://checkout.stripe.test/setup"
    assert captured["mode"] == "setup"
    assert captured["payment_method_types"] == ["card"]
    assert captured["customer"] == "cus_console_created"
    assert "customer_email" not in captured
    assert created_customer["email"] == "setup@example.com"
    assert created_customer["metadata"]["workspace_id"] == workspace.id
    assert created_customer["metadata"]["purpose"] == "payment_method_setup"
    assert captured["setup_intent_data"]["metadata"]["workspace_id"] == workspace.id
    assert captured["success_url"].endswith("/console/credits?payment_method=success")
    assert captured["cancel_url"].endswith("/console/credits?payment_method=cancel")


def test_console_manage_payment_methods_redirects_to_stripe_portal(monkeypatch) -> None:
    settings = Settings(
        environment="local",
        stripe_secret_key="sk_test_console_portal",  # noqa: S106 - test fixture.
    )
    app = create_app(settings, init_observability=False)
    client = TestClient(app)
    user = STORE.ensure_user("portal@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    STORE.set_stripe_customer(
        workspace.id,
        customer_id="cus_console_portal",
        payment_method_id="pm_console_portal",
    )
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label="portal@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_token)
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"url": "https://billing.stripe.test/portal"}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.billing_portal.Session.create",
        create_session,
    )

    resp = client.post(
        "/console/credits/payment-methods/manage",
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "https://billing.stripe.test/portal"
    assert captured["customer"] == "cus_console_portal"
    assert captured["return_url"].endswith("/console/credits")


def test_console_credits_lists_saved_stripe_card(monkeypatch) -> None:
    settings = Settings(
        environment="local",
        stripe_secret_key="sk_test_console_card",  # noqa: S106 - test fixture.
    )
    app = create_app(settings, init_observability=False)
    client = TestClient(app)
    user = STORE.ensure_user("card-list@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    STORE.set_stripe_customer(
        workspace.id,
        customer_id="cus_console_card",
        payment_method_id="pm_console_card",
    )
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label="card-list@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_token)

    def retrieve(payment_method_id: str) -> dict[str, Any]:
        assert payment_method_id == "pm_console_card"
        return {
            "id": payment_method_id,
            "type": "card",
            "card": {
                "brand": "visa",
                "last4": "4242",
                "exp_month": 12,
                "exp_year": 2031,
            },
        }

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.PaymentMethod.retrieve", retrieve
    )

    page = client.get("/console/credits")
    details = client.get("/console/credits/stripe-details")

    assert page.status_code == 200
    assert details.status_code == 200
    assert "Saved card" in page.text
    assert "pm_console_card" not in page.text
    assert "Visa ····4242" in details.text
    assert "pm_console_card" not in details.text
    assert "Remove" in page.text


def test_console_remove_payment_method_detaches_and_clears(monkeypatch) -> None:
    settings = Settings(
        environment="local",
        stripe_secret_key="sk_test_console_remove",  # noqa: S106 - test fixture.
    )
    app = create_app(settings, init_observability=False)
    client = TestClient(app)
    user = STORE.ensure_user("card-remove@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    STORE.set_stripe_customer(
        workspace.id,
        customer_id="cus_console_remove",
        payment_method_id="pm_console_remove",
    )
    STORE.update_auto_refill_settings(
        workspace.id,
        enabled=True,
        threshold_microdollars=10_000_000,
        amount_microdollars=25_000_000,
    )
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label="card-remove@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_token)
    detached: list[str] = []

    def detach(payment_method_id: str) -> dict[str, str]:
        detached.append(payment_method_id)
        return {"id": payment_method_id}

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.PaymentMethod.detach", detach
    )

    resp = client.post(
        "/console/credits/payment-methods/remove",
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/console/credits?payment_method=removed"
    assert detached == ["pm_console_remove"]
    account = STORE.get_credit_account(workspace.id)
    assert account is not None
    assert account.stripe_customer_id == "cus_console_remove"
    assert account.stripe_payment_method_id is None
    assert account.auto_refill_enabled is False
    assert account.last_auto_refill_status == "disabled:payment_method_removed"


def test_console_remove_payment_method_keeps_local_state_when_stripe_fails(monkeypatch) -> None:
    settings = Settings(
        environment="local",
        stripe_secret_key="sk_test_console_remove_fail",  # noqa: S106 - test fixture.
    )
    app = create_app(settings, init_observability=False)
    client = TestClient(app)
    user = STORE.ensure_user("card-remove-fail@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    STORE.set_stripe_customer(
        workspace.id,
        customer_id="cus_console_remove_fail",
        payment_method_id="pm_console_remove_fail",
    )
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label="card-remove-fail@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_token)

    def detach(_payment_method_id: str) -> None:
        raise RuntimeError("stripe unavailable")

    monkeypatch.setattr(
        "trusted_router.services.stripe_billing.stripe.PaymentMethod.detach", detach
    )

    resp = client.post(
        "/console/credits/payment-methods/remove",
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/console/credits?error=payment_method_remove_failed"
    account = STORE.get_credit_account(workspace.id)
    assert account is not None
    assert account.stripe_customer_id == "cus_console_remove_fail"
    assert account.stripe_payment_method_id == "pm_console_remove_fail"


def test_logout_clears_cookie(console_session: tuple[TestClient, str]) -> None:
    client, _ = console_session
    resp = client.post("/auth/logout")
    assert resp.status_code == 200
    set_cookie = resp.headers.get("set-cookie", "")
    assert "tr_session=" in set_cookie
    # The clear sets max-age=0 / expires in the past.
    assert "Max-Age=0" in set_cookie or "expires=" in set_cookie.lower()


def test_browser_logout_redirects_instead_of_showing_raw_json(
    console_session: tuple[TestClient, str],
) -> None:
    client, _ = console_session
    resp = client.post(
        "/auth/logout",
        headers={"accept": "text/html,application/xhtml+xml"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"
    set_cookie = resp.headers.get("set-cookie", "")
    assert "tr_session=" in set_cookie
    assert "Max-Age=0" in set_cookie or "expires=" in set_cookie.lower()


# ── Wallet auth helpers (unit tests) ────────────────────────────────────────


def test_build_siwe_message_format() -> None:
    from trusted_router.wallet_auth import build_siwe_message

    message, record = build_siwe_message(
        domain="trustedrouter.com",
        address="0x" + "a" * 40,
        nonce="abc-nonce",
        issued_at=dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC),
    )
    assert message.startswith("trustedrouter.com wants you to sign in with your Ethereum account:")
    assert "Nonce: abc-nonce" in message
    assert "Issued At: 2026-01-02T03:04:05Z" in message
    assert record.expiration_time is not None


def test_recover_address_round_trip() -> None:
    from trusted_router.wallet_auth import build_siwe_message, recover_address

    private_key = "0x" + "5" * 64
    address = Account.from_key(private_key).address
    message, _ = build_siwe_message(
        domain="trustedrouter.com",
        address=address,
        nonce="round-trip",
        issued_at=dt.datetime.now(dt.UTC),
    )
    signed = Account.sign_message(encode_defunct(text=message), private_key=private_key)
    recovered = recover_address(message=message, signature="0x" + signed.signature.hex())
    assert recovered == address.lower()


# ── Signup path cost and event-loop isolation ─────────────────────────────────
#
# /google_oauth_callback measured 2026-09-01: p50 0.47s but p90 3.09s, and the
# tail was entirely first-time signups (p90 2.32s vs 1.03s returning). The
# callback ran five sequential Spanner commits inline in an async handler:
# create (ensure_user txn), api key, attribution, mark-email-verified, session.
# Two of those were avoidable, and all of them blocked the event loop.


def _count_calls(monkeypatch: pytest.MonkeyPatch, name: str) -> dict[str, int]:
    from trusted_router.storage import STORE

    target = STORE.target
    original = getattr(target, name)
    counter = {"n": 0}

    def counted(*args: Any, **kwargs: Any) -> Any:
        counter["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, counted)
    return counter


def _google_callback(client: TestClient, email: str) -> Any:
    state = _begin_oauth(client, "google")

    async def fake_exchange(**_: Any) -> str:
        return "access-token"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> Any:
        from trusted_router.oauth_provider import OAuthUserInfo

        return OAuthUserInfo(
            sub=f"google-{email}", email=email, email_verified=True, display_name="X"
        )

    with (
        patch("trusted_router.routes.oauth.exchange_code", fake_exchange),
        patch("trusted_router.routes.oauth.fetch_user", fake_fetch_user),
    ):
        return client.get(
            f"/google_oauth_callback?code=auth-code&state={state}",
            follow_redirects=False,
        )


def test_first_time_oauth_signup_is_created_verified_without_a_separate_commit(
    google_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trusted_router.storage import STORE

    marks = _count_calls(monkeypatch, "mark_user_email_verified")

    response = _google_callback(google_client, "fresh@example.com")

    assert response.status_code == 302
    user = STORE.find_user_by_email("fresh@example.com")
    assert user is not None and user.email_verified is True
    # The provider asserted the address; the account is created verified and
    # the old post-creation write is gone.
    assert marks["n"] == 0


def test_returning_verified_user_skips_the_verified_write(
    google_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _google_callback(google_client, "again@example.com")
    marks = _count_calls(monkeypatch, "mark_user_email_verified")

    response = _google_callback(google_client, "again@example.com")

    assert response.status_code == 302
    assert marks["n"] == 0


def test_legacy_unverified_user_is_marked_verified_once_on_login(
    google_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trusted_router.storage import STORE

    # An account from before verified-at-creation: exists, not yet verified.
    STORE.ensure_user("legacy@example.com", email="legacy@example.com")
    assert STORE.find_user_by_email("legacy@example.com").email_verified is False
    marks = _count_calls(monkeypatch, "mark_user_email_verified")

    response = _google_callback(google_client, "legacy@example.com")

    assert response.status_code == 302
    assert marks["n"] == 1
    assert STORE.find_user_by_email("legacy@example.com").email_verified is True


def test_signup_attribution_is_still_recorded_after_the_redirect(
    google_client: TestClient,
) -> None:
    """Attribution moved to a background task; it must still land."""
    from trusted_router.storage import STORE

    response = _google_callback(google_client, "attrib@example.com")

    assert response.status_code == 302
    user = STORE.find_user_by_email("attrib@example.com")
    assert user is not None
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    record = STORE.get_acquisition_attribution(workspace.id)
    assert record is not None
    assert record.signup_provider == "google"


def test_oauth_lost_marketing_cookie_retains_tagged_signup(google_client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    import hashlib
    import logging

    from trusted_router.acquisition import ATTRIBUTION_COOKIE_NAME
    from trusted_router.marketing_experiments import build_google_search_cells
    from trusted_router.oauth_provider import OAuthUserInfo
    from trusted_router.storage import STORE

    cell = build_google_search_cells()[0]
    google_client.get('/vibe-coders?utm_source=google&utm_medium=paid_search&utm_campaign=trial&utm_content=creative_a',
                      headers={'referer': 'https://www.google.com/search?q=private'})
    google_client.get(f'/openrouter-alternative/test/{cell.cell_id}?tr_exp={cell.experiment_id}&tr_cell={cell.cell_id}')
    state = _begin_oauth(google_client, 'google')
    google_client.cookies.delete(ATTRIBUTION_COOKIE_NAME)
    caplog.set_level(logging.INFO, logger='trusted_router.acquisition')

    async def exchange(**_: Any) -> str:
        return 'fixture-access'  # noqa: S105

    async def user(**_: Any) -> OAuthUserInfo:
        return OAuthUserInfo(sub='new-oauth-join', email='join@example.com', email_verified=True, display_name='X')

    with patch('trusted_router.routes.oauth.exchange_code', exchange), patch('trusted_router.routes.oauth.fetch_user', user):
        response = google_client.get(f'/google_oauth_callback?code=fixture&state={state}', follow_redirects=False)
    assert response.status_code == 302
    account = STORE.find_user_by_email('join@example.com')
    signup = next(r for r in caplog.records if r.getMessage() == 'acquisition.signup_completed')
    assert signup.account_fingerprint == hashlib.sha256(('tr-account:' + account.id).encode()).hexdigest()
    assert signup.first_utm_source == 'google'
    assert signup.first_utm_campaign == 'trial'
    assert signup.first_creative_id == 'creative_a'
    assert signup.first_landing_path == '/vibe-coders'
    assert signup.first_referrer_domain == 'www.google.com'
    assert signup.first_experiment_cell_id == cell.cell_id
    assert signup.customer_domain == 'example.com'
    assert signup.customer_domain_verified is True
    assert signup.identity_link_status == 'linked'


def test_slow_signup_runs_off_the_event_loop(
    google_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signup blocked in storage must not stop the loop from serving others.

    Same shape as test_console_event_loop_isolation: block the store call on an
    Event, prove it runs on a non-loop thread, and prove the loop keeps ticking
    while it is blocked.
    """
    import asyncio
    import http.cookiejar
    import threading
    from types import SimpleNamespace

    import httpx

    from trusted_router import storage_auth_sessions, storage_models
    from trusted_router.storage import InMemoryStore

    app = create_app(google_settings, init_observability=False)
    target_store = STORE.target
    fixed_now = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    fixed_epoch = fixed_now.timestamp()
    real_cookie_time = http.cookiejar.time
    real_wall = real_cookie_time.time
    loop_owner = threading.current_thread()
    monkeypatch.setattr(storage_models, "utcnow", lambda: fixed_now)
    monkeypatch.setattr(storage_auth_sessions, "utcnow", lambda: fixed_now)
    monkeypatch.setattr(
        http.cookiejar,
        "time",
        SimpleNamespace(
            **{
                **vars(real_cookie_time),
                "time": lambda: fixed_epoch if threading.current_thread() is loop_owner else real_wall(),
            }
        ),
    )
    release = threading.Event()
    seen: dict[str, int] = {}
    worker_errors: list[str] = []
    original = InMemoryStore.signup

    async def fake_exchange(**_: Any) -> str:
        return "access-token"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> Any:
        from trusted_router.oauth_provider import OAuthUserInfo

        return OAuthUserInfo(
            sub="google-slow", email="slow@example.com", email_verified=True, display_name="S"
        )

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        assert isinstance(loop, FakeTimeLoop)
        loop_obj = threading.current_thread()
        loop_thread = threading.get_ident()
        started = asyncio.Event()

        with record_waits() as waits:
            with loop.watch_workers(waits), pytest.MonkeyPatch.context() as mp:
                def blocking_signup(self: InMemoryStore, **kwargs: Any) -> Any:
                    current = threading.current_thread()
                    if self is not target_store or (
                        current is not loop_obj and not loop.owns_worker(current)
                    ):
                        return original(self, **kwargs)
                    tid = threading.get_ident()
                    seen["thread"] = tid
                    loop.call_soon_threadsafe(started.set)
                    if tid == loop_thread:
                        worker_errors.append("signup ran on the event loop")
                        return original(self, **kwargs)
                    with waits.unwatched():
                        if not release.wait(timeout=GUARD):
                            worker_errors.append("signup ran on the blocked event loop")
                    return original(self, **kwargs)

                mp.setattr(InMemoryStore, "signup", blocking_signup)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    # Measured from before the login, so time either step
                    # spends on a timer shows.
                    began = loop.time()
                    login = await client.get("/auth/google/login", follow_redirects=False)
                    assert login.status_code == 302
                    assert loop.time() - began == 0
                    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
                    with (
                        patch("trusted_router.routes.oauth.exchange_code", fake_exchange),
                        patch("trusted_router.routes.oauth.fetch_user", fake_fetch_user),
                    ):
                        request = asyncio.create_task(
                            client.get(
                                f"/google_oauth_callback?code=c&state={state}",
                                follow_redirects=False,
                            )
                        )
                        request.add_done_callback(lambda _: started.set())
                        try:
                            # Wait for the store call to begin, then prove the loop is alive.
                            await started.wait()
                            assert not request.done(), "signup never started"
                            ticks = 0
                            for _ in range(5):
                                await asyncio.sleep(0)
                                ticks += 1
                            assert ticks == 5
                            assert not request.done()
                            assert seen["thread"] != loop_thread
                            assert loop.time() - began == 0
                        except BaseException:
                            release.set()
                            await asyncio.gather(request, return_exceptions=True)
                            raise
                        release.set()
                        response = await request
                        assert loop.time() - began == 0
            assert response.status_code == 302
        assert waits.waits == []
        assert sum(waits.waits) == 0

    asyncio.run(scenario(), loop_factory=FakeTimeLoop)
    assert worker_errors == []
