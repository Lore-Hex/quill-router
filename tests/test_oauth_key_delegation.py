from __future__ import annotations

import base64
import hashlib
import json
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from tests.fakes.spanner import make_fake_store
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.scopes import DEFAULT_DELEGATED_SCOPES
from trusted_router.storage import STORE, InMemoryStore


def _pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")


def _create_code(
    client: TestClient,
    headers: dict[str, str],
    *,
    verifier: str = "a" * 48,
    method: str = "S256",
    **overrides,
) -> tuple[str, dict]:
    body = {
        "callback_url": "https://app.example.com/callback",
        "code_challenge": _pkce_challenge(verifier) if method == "S256" else verifier,
        "code_challenge_method": method,
        "key_label": "Example app",
        "limit": "12.345678",
        "usage_limit_type": "monthly",
        "expires_at": "2099-01-01T00:00:00Z",
    }
    body.update(overrides)
    response = client.post("/v1/auth/keys/code", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"], body


def _consent_form(client: TestClient, params: dict[str, str]) -> dict[str, str]:
    params = {"code_challenge": _pkce_challenge("a" * 48), "code_challenge_method": "S256", **params}
    page = client.get("/auth", params=params)
    assert page.status_code == 200, page.text
    def value(name: str) -> str:
        return page.text.split(f'name="{name}" value="', 1)[1].split('"', 1)[0]
    return {"consent": value("consent"), "csrf_token": value("csrf_token")}


def test_oauth_code_exchange_creates_delegated_inference_key(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    verifier = "delegation-verifier-" + "a" * 43
    code, _ = _create_code(client, user_headers, verifier=verifier)

    exchange = client.post(
        "/v1/auth/keys",
        json={"code": code, "code_verifier": verifier, "code_challenge_method": "S256"},
    )

    assert exchange.status_code == 200, exchange.text
    payload = exchange.json()
    assert payload["key"].startswith("sk-tr-v1-")
    assert payload["user_id"] == STORE.find_user_by_email("alice@example.com").id
    api_key = STORE.get_key_by_raw(payload["key"])
    assert api_key is not None
    assert api_key.management is False
    assert api_key.name == "Example app"
    assert api_key.limit_microdollars == 12_345_678
    assert api_key.limit_reset == "monthly"
    assert api_key.expires_at == "2099-01-01T00:00:00Z"
    assert api_key.budget_alert_only is False
    assert api_key.scopes == DEFAULT_DELEGATED_SCOPES


def test_oauth_code_exchange_returns_signed_in_identity(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    """"Sign in with TrustedRouter" = key + identity: the exchange returns the
    approving user's identity so the app knows WHO signed in without a second
    round-trip."""
    verifier = "identity-verifier-" + "i" * 43
    code, _ = _create_code(client, user_headers, verifier=verifier)

    exchange = client.post("/v1/auth/keys", json={"code": code, "code_verifier": verifier})

    assert exchange.status_code == 200, exchange.text
    identity = exchange.json()["identity"]
    alice = STORE.find_user_by_email("alice@example.com")
    assert identity["sub"] == alice.id
    assert identity["email"] == "alice@example.com"
    assert "email_verified" in identity
    assert identity["phone_verified"] is False
    assert identity["identity_verified"] is False
    assert identity["verification_level"] == "none"
    assert identity["workspace_id"]
    assert identity["created_at"]


def test_userinfo_returns_identity_for_delegated_key(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    """A delegated key fetches its own user's identity via /v1/auth/userinfo —
    the key carries the approving user's id via creator_user_id."""
    verifier = "userinfo-verifier-" + "j" * 43
    code, _ = _create_code(client, user_headers, verifier=verifier)
    exchange = client.post(
        "/v1/auth/keys", json={"code": code, "code_verifier": verifier}
    )
    key = exchange.json()["key"]

    resp = client.get("/v1/auth/userinfo", headers={"authorization": f"Bearer {key}"})

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    alice = STORE.find_user_by_email("alice@example.com")
    assert data["sub"] == alice.id
    assert data["email"] == "alice@example.com"
    assert data["workspace_id"]
    assert data == exchange.json()["identity"]


def test_userinfo_requires_authentication(client: TestClient) -> None:
    resp = client.get("/v1/auth/userinfo")
    assert resp.status_code in {401, 403}


def test_oauth_code_response_matches_openrouter_compat_shape(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    code, _ = _create_code(client, user_headers)

    assert code.startswith("auth_code-")
    created = next(iter(STORE.oauth_code_store.codes.values()))
    assert created.app_id
    assert created.created_at


def test_oauth_authorization_code_raw_secret_is_not_stored(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    code, _ = _create_code(client, user_headers)
    stored = next(iter(STORE.oauth_code_store.codes.values()))

    assert code not in json.dumps(stored.__dict__)
    assert stored.lookup_hash == hashlib.sha256(code.encode("utf-8")).hexdigest()
    assert stored.secret_hash != stored.lookup_hash


def test_oauth_code_exchange_is_one_time(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    verifier = "replay-verifier-" + "b" * 43
    code, _ = _create_code(client, user_headers, verifier=verifier)

    first = client.post("/v1/auth/keys", json={"code": code, "code_verifier": verifier})
    second = client.post("/v1/auth/keys", json={"code": code, "code_verifier": verifier})

    assert first.status_code == 200
    assert second.status_code == 403
    assert second.json()["error"]["message"] == "Invalid or expired authorization code"
    assert len(STORE.list_keys(first.json()["data"]["workspace_id"])) == 1


def test_oauth_code_exchange_rejects_wrong_pkce_verifier(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    code, _ = _create_code(client, user_headers, verifier="correct-" + "c" * 43)

    response = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "wrong-" + "d" * 43})

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "Invalid code_verifier"
    assert not STORE.list_keys(STORE.find_user_by_email("alice@example.com").id)


def test_oauth_plain_pkce_creation_rejected(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    verifier = "plain-verifier-" + "e" * 43
    exchange = client.post(
        "/v1/auth/keys/code", headers=user_headers,
        json={"callback_url": "https://app.example.com/callback", "code_challenge": verifier, "code_challenge_method": "plain"},
    )

    assert exchange.status_code == 400, exchange.text
    assert not STORE.oauth_code_store.codes


def test_oauth_code_without_pkce_rejected(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    exchange = client.post(
        "/v1/auth/keys/code", headers=user_headers,
        json={"callback_url": "https://app.example.com/callback"},
    )

    assert exchange.status_code == 400, exchange.text


def test_oauth_code_exchange_rejects_method_mismatch(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    verifier = "method-verifier-" + "f" * 43
    code, _ = _create_code(client, user_headers, verifier=verifier)

    response = client.post(
        "/v1/auth/keys",
        json={"code": code, "code_verifier": verifier, "code_challenge_method": "plain"},
    )

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "code_challenge_method does not match authorization code"


def test_oauth_code_exchange_requires_code(client: TestClient) -> None:
    response = client.post("/v1/auth/keys", json={})

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "code is required"


def test_oauth_code_exchange_rejects_unknown_code(client: TestClient) -> None:
    response = client.post("/v1/auth/keys", json={"code": "auth_code-missing"})

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "Invalid or expired authorization code"


def test_oauth_key_exchange_has_browser_cors_preflight(client: TestClient) -> None:
    response = client.options(
        "/v1/auth/keys",
        headers={
            "origin": "https://web.lorehex.co",
            "access-control-request-method": "POST",
            "access-control-request-headers": "content-type",
        },
    )

    assert response.status_code == 204
    assert response.headers["access-control-allow-origin"] == "*"
    assert response.headers["access-control-allow-methods"] == "POST, OPTIONS"
    assert response.headers["access-control-allow-headers"] == "content-type"


def test_oauth_key_exchange_errors_are_browser_cors_readable(client: TestClient) -> None:
    response = client.post(
        "/v1/auth/keys",
        headers={"origin": "https://web.lorehex.co"},
        json={"code": "auth_code-missing"},
    )

    assert response.status_code == 403
    assert response.headers["access-control-allow-origin"] == "*"
    assert response.json()["error"]["message"] == "Invalid or expired authorization code"


def test_oauth_code_exchange_rejects_expired_code(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    code, _ = _create_code(client, user_headers)
    stored = next(iter(STORE.oauth_code_store.codes.values()))
    stored.code_expires_at = "2000-01-01T00:00:00Z"

    response = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "Invalid or expired authorization code"


def test_oauth_code_exchange_rejects_non_ascii_verifier(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    code, _ = _create_code(client, user_headers, verifier="ascii-" + "g" * 43)

    response = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "not-ascii-é"})

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "code_verifier must be ASCII"


def test_oauth_code_creation_requires_management_auth(client: TestClient) -> None:
    response = client.post(
        "/v1/auth/keys/code",
        json={"callback_url": "https://app.example.com/callback", "code_challenge": _pkce_challenge("a" * 48), "code_challenge_method": "S256"},
    )

    assert response.status_code == 401


def test_oauth_code_creation_rejects_inference_key(
    client: TestClient,
    inference_headers: dict[str, str],
) -> None:
    response = client.post(
        "/v1/auth/keys/code",
        headers=inference_headers,
        json={"callback_url": "https://app.example.com/callback", "code_challenge": _pkce_challenge("a" * 48), "code_challenge_method": "S256"},
    )

    assert response.status_code == 403


def test_oauth_code_creation_defaults_label_from_callback_host(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    code, _ = _create_code(
        client,
        user_headers,
        callback_url="https://my-coding-app.example/cb",
        key_label=None,
    )

    exchange = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})

    assert exchange.status_code == 200
    assert STORE.get_key_by_raw(exchange.json()["key"]).name == "my-coding-app.example delegated key"


def test_oauth_code_creation_stores_spawn_telemetry_without_returning_it(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    response = client.post(
        "/v1/auth/keys/code",
        headers=user_headers,
        json={
            "callback_url": "https://app.example.com/callback",
            "spawn_agent": "coding-assistant",
            "code_challenge": _pkce_challenge("a" * 48),
            "code_challenge_method": "S256",
            "spawn_cloud": "aws-us-east-1",
        },
    )

    assert response.status_code == 200
    assert set(response.json()["data"]) == {"id", "app_id", "created_at"}
    stored = next(iter(STORE.oauth_code_store.codes.values()))
    assert stored.spawn_agent == "coding-assistant"
    assert stored.spawn_cloud == "aws-us-east-1"


def test_oauth_code_creation_defaults_challenge_method_to_s256(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    verifier = "default-method-" + "h" * 43
    code, _ = _create_code(
        client,
        user_headers,
        verifier=verifier,
        code_challenge=_pkce_challenge(verifier),
        code_challenge_method=None,
    )

    assert next(iter(STORE.oauth_code_store.codes.values())).code_challenge_method == "S256"
    assert client.post("/v1/auth/keys", json={"code": code, "code_verifier": verifier}).status_code == 200


def test_oauth_code_creation_with_management_key_keeps_creator_user(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "mgmt", "management": True}).json()
    management_headers = {"authorization": f"Bearer {created['key']}"}

    code, _ = _create_code(client, management_headers)
    exchange = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})

    assert exchange.status_code == 200
    assert exchange.json()["user_id"] == STORE.find_user_by_email("alice@example.com").id


def test_oauth_code_creation_unprefixed_openrouter_compat_path(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    response = client.post(
        "/auth/keys/code",
        headers=user_headers,
        json={"callback_url": "https://app.example.com/callback", "code_challenge": _pkce_challenge("a" * 48), "code_challenge_method": "S256"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["id"].startswith("auth_code-")


def test_oauth_key_exchange_unprefixed_openrouter_compat_path(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    code, _ = _create_code(client, user_headers)

    response = client.post("/auth/keys", json={"code": code, "code_verifier": "a" * 48})

    assert response.status_code == 200
    assert response.json()["key"].startswith("sk-tr-v1-")


def test_oauth_app_id_is_stable_for_callback_url(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    first = client.post(
        "/v1/auth/keys/code",
        headers=user_headers,
        json={"callback_url": "https://app.example.com/callback", "code_challenge": _pkce_challenge("a" * 48), "code_challenge_method": "S256"},
    ).json()["data"]["app_id"]
    second = client.post(
        "/v1/auth/keys/code",
        headers=user_headers,
        json={"callback_url": "https://app.example.com/callback", "code_challenge": _pkce_challenge("a" * 48), "code_challenge_method": "S256"},
    ).json()["data"]["app_id"]
    third = client.post(
        "/v1/auth/keys/code",
        headers=user_headers,
        json={"callback_url": "https://other.example.com/callback", "code_challenge": _pkce_challenge("a" * 48), "code_challenge_method": "S256"},
    ).json()["data"]["app_id"]

    assert first == second
    assert third != first


@pytest.mark.parametrize(
    "callback_url",
    [
        "https://app.example.com/callback",
        "https://app.example.com:443/callback",
        "https://localhost:3000/callback",
        "http://localhost:3000/callback",
        "http://127.0.0.1:3000/callback",
        # RFC 8252 loopback redirects: any port the native app bound.
        "http://127.0.0.1:51234/oauth/callback/abc",
        "http://localhost:8765/callback",
        "http://[::1]:49152/callback",
    ],
)
def test_oauth_code_creation_accepts_openrouter_allowed_callback_ports(
    client: TestClient,
    user_headers: dict[str, str],
    callback_url: str,
) -> None:
    response = client.post("/v1/auth/keys/code", headers=user_headers, json={"callback_url": callback_url, "code_challenge": _pkce_challenge("a" * 48), "code_challenge_method": "S256"})

    assert response.status_code == 200, response.text


def test_oauth_code_creation_accepts_native_callback_with_pkce_s256(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    response = client.post(
        "/v1/auth/keys/code",
        headers=user_headers,
        json={
            "callback_url": "myapp://oauth-callback",
            "code_challenge": "challenge",
            "code_challenge_method": "S256",
        },
    )

    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "patch",
    [
        {},
        {"code_challenge": "challenge", "code_challenge_method": "plain"},
    ],
)
def test_oauth_code_creation_requires_s256_for_native_callback(
    client: TestClient,
    user_headers: dict[str, str],
    patch: dict[str, str],
) -> None:
    response = client.post(
        "/v1/auth/keys/code",
        headers=user_headers,
        json={"callback_url": "myapp://oauth-callback", **patch},
    )

    assert response.status_code == 400
    assert "S256" in response.json()["error"]["message"]


@pytest.mark.parametrize(
    "callback_url,message",
    [
        ("", "callback_url is required"),
        ("http://app.example.com/callback", "callback_url must be an https URL"),
        ("https://app.example.com:444/callback", "callback_url port must be 443 or 3000"),
        # The loopback exemption is http on a loopback host only.
        ("https://localhost:8765/callback", "callback_url port must be 443 or 3000"),
        ("http://127.0.0.2:8765/callback", "callback_url must be an https URL"),
        ("http://localhost.example.com:8765/callback", "callback_url must be an https URL"),
        ("https://user:pass@app.example.com/callback", "callback_url cannot contain credentials"),
        ("javascript://callback", "callback_url must be an https URL"),
        ("file://callback", "callback_url must be an https URL"),
        ("myapp://callback:444/path", "native callback_url cannot contain a port"),
        ("not-a-url", "callback_url must be an https URL"),
    ],
)
def test_oauth_code_creation_rejects_bad_callback_urls(
    client: TestClient,
    user_headers: dict[str, str],
    callback_url: str,
    message: str,
) -> None:
    response = client.post("/v1/auth/keys/code", headers=user_headers, json={"callback_url": callback_url, "code_challenge": _pkce_challenge("a" * 48), "code_challenge_method": "S256"})

    assert response.status_code == 400
    assert response.json()["error"]["message"] == message


@pytest.mark.parametrize(
    "patch,message",
    [
        ({"code_challenge_method": "S512", "code_challenge": "abc"}, "code_challenge_method must be S256"),
        ({"code_challenge_method": "S256", "code_challenge": ""}, "code_challenge is required for PKCE S256"),
        ({"limit": "-1"}, "limit must be non-negative"),
        ({"limit": "nan"}, "limit must be a dollar amount"),
        ({"usage_limit_type": "yearly"}, "usage_limit_type must be daily, weekly, or monthly"),
        ({"key_label": "x" * 101}, "key_label must be at most 100 characters"),
        ({"expires_at": "bad-date"}, "expires_at must be an ISO 8601 timestamp"),
        ({"expires_at": "2000-01-01T00:00:00Z"}, "expires_at must be in the future"),
    ],
)
def test_oauth_code_creation_rejects_bad_request_fields(
    client: TestClient,
    user_headers: dict[str, str],
    patch: dict[str, str],
    message: str,
) -> None:
    body = {"callback_url": "https://app.example.com/callback", "code_challenge": _pkce_challenge("a" * 48), **patch}

    response = client.post("/v1/auth/keys/code", headers=user_headers, json=body)

    assert response.status_code == 400
    assert response.json()["error"]["message"] == message


@pytest.mark.parametrize("reset", ["daily", "weekly", "monthly"])
def test_oauth_code_exchange_preserves_allowed_limit_reset(
    client: TestClient,
    user_headers: dict[str, str],
    reset: str,
) -> None:
    code, _ = _create_code(client, user_headers, usage_limit_type=reset)

    exchange = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})

    assert exchange.status_code == 200
    assert STORE.get_key_by_raw(exchange.json()["key"]).limit_reset == reset


def test_oauth_browser_auth_page_requires_signin_and_preserves_next() -> None:
    app = create_app(
        Settings(
            environment="test",
            google_client_id="google-client",
            google_client_secret="google-secret",  # noqa: S106 - test fixture secret.
            github_client_id="github-client",
            github_client_secret="github-secret",  # noqa: S106 - test fixture secret.
        ),
        init_observability=False,
    )
    local_client = TestClient(app)

    response = local_client.get(
        "/auth?callback_url=https://app.example.com/callback&key_label=Example&code_challenge=l9qsDumZjfytbJwJcNpcpBHIYjOpRMJbR1ZvanvB3dU&code_challenge_method=S256",
    )

    assert response.status_code == 401
    assert "/v1/auth/google/login?next=" in response.text
    assert "/v1/auth/github/login?next=" in response.text
    assert "%2Fauth%3Fcallback_url%3Dhttps%3A%2F%2Fapp.example.com%2Fcallback" in response.text


def test_oauth_browser_auth_page_rejects_invalid_callback_before_signin(client: TestClient) -> None:
    response = client.get("/auth?callback_url=http://app.example.com/callback&code_challenge=l9qsDumZjfytbJwJcNpcpBHIYjOpRMJbR1ZvanvB3dU&code_challenge_method=S256")

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "callback_url must be an https URL"


def test_oauth_browser_auth_page_rejects_non_management_bearer(
    client: TestClient,
    inference_headers: dict[str, str],
) -> None:
    response = client.get(
        "/auth?callback_url=https://app.example.com/callback&code_challenge=l9qsDumZjfytbJwJcNpcpBHIYjOpRMJbR1ZvanvB3dU&code_challenge_method=S256",
        headers=inference_headers,
    )

    assert response.status_code == 403
    assert response.json()["error"]["type"] == "forbidden"


def test_oauth_browser_consent_page_for_active_session(client: TestClient) -> None:
    user = STORE.ensure_user("alice@example.com")
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    response = client.get("/auth?callback_url=https://app.example.com/callback&key_label=Example&code_challenge=l9qsDumZjfytbJwJcNpcpBHIYjOpRMJbR1ZvanvB3dU&code_challenge_method=S256")

    assert response.status_code == 200
    assert "Authorize Example" in response.text
    assert 'action="/auth/approve"' in response.text
    assert 'name="consent" value="consent_' in response.text
    assert 'name="csrf_token"' in response.text
    assert 'name="callback_url"' not in response.text


def test_oauth_browser_consent_defaults_funding_and_key_limit(client: TestClient) -> None:
    user = STORE.ensure_user("alice@example.com", trial_credit_microdollars=0)
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    response = client.get(
        "/auth?callback_url=https://app.example.com/callback&key_label=Example&code_challenge=l9qsDumZjfytbJwJcNpcpBHIYjOpRMJbR1ZvanvB3dU&code_challenge_method=S256",
    )

    assert response.status_code == 200
    assert "$0.00 available" in response.text
    assert 'name="fund_amount" value="5"' in response.text
    assert 'name="fund_amount" value="20" checked' in response.text
    assert 'name="fund_amount" value="100"' in response.text
    assert 'name="limit"' in response.text
    assert 'value="20" required' in response.text
    assert "card is saved" in response.text
    assert 'href="https://app.example.com/callback?error=access_denied"' in response.text


def test_oauth_browser_cancel_preserves_app_state(client: TestClient) -> None:
    user = STORE.ensure_user("alice@example.com", trial_credit_microdollars=0)
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    response = client.get(
        "/auth?callback_url=https%3A%2F%2Fapp.example.com%2Fcallback%3Fstate%3Dcsrf&code_challenge=l9qsDumZjfytbJwJcNpcpBHIYjOpRMJbR1ZvanvB3dU&code_challenge_method=S256",
    )

    assert response.status_code == 200
    assert (
        'href="https://app.example.com/callback?state=csrf&amp;error=access_denied"'
        in response.text
    )


def test_oauth_funding_checkout_saves_card_and_preserves_authorization(client: TestClient) -> None:
    user = STORE.ensure_user("alice@example.com", trial_credit_microdollars=0)
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)
    settings = client.app.state.settings
    settings.stripe_secret_key = "sk_test_oauth_funding"  # noqa: S105
    captured: dict[str, Any] = {}

    def create_session(**kwargs: Any) -> dict[str, str]:
        captured.update(kwargs)
        return {"id": "cs_oauth", "url": "https://checkout.stripe.test/oauth"}

    with patch(
        "trusted_router.services.stripe_billing.stripe.checkout.Session.create",
        create_session,
    ):
        consent = _consent_form(client, {"callback_url": "https://slopnazi.com/editor?state=csrf", "code_challenge": "challenge", "code_challenge_method": "S256", "key_label": "SlopNazi", "limit": "7.50", "usage_limit_type": "monthly"})
        response = client.post(
            "/auth/fund",
            data={"consent": consent["consent"], "fund_amount": "20"},
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert response.headers["location"] == "https://checkout.stripe.test/oauth"
    assert captured["customer_creation"] == "always"
    assert captured["customer_email"] == "alice@example.com"
    assert captured["payment_method_types"] == ["card"]
    assert captured["payment_intent_data"]["setup_future_usage"] == "off_session"
    assert captured["metadata"]["workspace_id"] == workspace.id
    assert captured["metadata"]["credit_amount_microdollars"] == "20000000"
    success = urlsplit(captured["success_url"])
    success_query = parse_qs(success.query)
    assert success.path == "/auth"
    assert set(success_query) == {"consent", "checkout"}
    assert success_query["checkout"] == ["success"]


@pytest.mark.parametrize("amount", ["0", "10", "20.01", "1000", "not-money"])
def test_oauth_funding_rejects_unlisted_amounts(client: TestClient, amount: str) -> None:
    user = STORE.ensure_user("alice@example.com", trial_credit_microdollars=0)
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    consent = _consent_form(client, {"callback_url": "https://app.example.com/callback"})
    response = client.post(
        "/auth/fund",
        data={"consent": consent["consent"], "fund_amount": amount},
    )

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "fund_amount must be 5, 20, or 100"


def test_oauth_browser_user_selected_limit_is_issued_to_app(client: TestClient) -> None:
    user = STORE.ensure_user("alice@example.com", trial_credit_microdollars=0)
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    approved = client.post(
        "/auth/approve",
        data=_consent_form(client, {"callback_url": "https://app.example.com/callback", "key_label": "Example app", "limit": "3.25", "usage_limit_type": "weekly"}),
        follow_redirects=False,
    )
    code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
    exchanged = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})

    assert exchanged.status_code == 200
    key = STORE.get_key_by_raw(exchanged.json()["key"])
    assert key is not None
    assert key.management is False
    assert key.limit_microdollars == 3_250_000
    assert key.limit_reset == "weekly"


def test_oauth_browser_approve_honors_the_limit_the_user_chose(client: TestClient) -> None:
    # The consent page's "Maximum spend (USD)" field is what the user agrees
    # to. When the app suggests no limit (the Cowork desktop flow), the posted
    # value must cap the key -- it used to be discarded, minting an uncapped
    # key under a page that displayed a $20 maximum.
    user = STORE.ensure_user("alice@example.com")
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    form = _consent_form(
        client,
        {"callback_url": "https://app.example.com/callback", "key_label": "Example app"},
    )
    form["limit"] = "20"
    form["usage_limit_type"] = ""
    approved = client.post("/auth/approve", data=form, follow_redirects=False)

    code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
    exchanged = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})

    assert exchanged.status_code == 200
    key = STORE.get_key_by_raw(exchanged.json()["key"])
    assert key is not None
    assert key.limit_microdollars == 20_000_000
    assert key.limit_reset is None


def test_oauth_browser_approve_lets_the_user_edit_a_suggested_limit(client: TestClient) -> None:
    user = STORE.ensure_user("alice@example.com")
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    form = _consent_form(
        client,
        {
            "callback_url": "https://app.example.com/callback",
            "key_label": "Example app",
            "limit": "5",
            "usage_limit_type": "weekly",
        },
    )
    form["limit"] = "2.50"
    form["usage_limit_type"] = "monthly"
    approved = client.post("/auth/approve", data=form, follow_redirects=False)

    code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
    exchanged = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})

    assert exchanged.status_code == 200
    key = STORE.get_key_by_raw(exchanged.json()["key"])
    assert key is not None
    assert key.limit_microdollars == 2_500_000
    assert key.limit_reset == "monthly"


def test_oauth_browser_approve_rejects_oversized_and_overflowing_limits(client: TestClient) -> None:
    user = STORE.ensure_user("alice@example.com")
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    form = _consent_form(
        client,
        {"callback_url": "https://app.example.com/callback", "key_label": "Example app"},
    )
    for bad in ("10000.01", "20000", "1e400", "1e999999"):
        response = client.post(
            "/auth/approve",
            data={**form, "limit": bad},
            follow_redirects=False,
        )
        assert response.status_code == 400, f"{bad!r}: {response.status_code}"


def test_consent_page_clamps_an_oversized_suggestion_to_what_it_can_approve(
    client: TestClient,
) -> None:
    # An app may suggest more than the form's $10,000 ceiling. The page must
    # render the number the user can actually approve, and the approval must
    # mint exactly that -- not the app's larger suggestion.
    user = STORE.ensure_user("alice@example.com")
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    page = client.get(
        "/auth",
        params={
            "callback_url": "https://app.example.com/callback",
            "key_label": "Example app",
            "limit": "20000",
            "code_challenge": _pkce_challenge("a" * 48),
            "code_challenge_method": "S256",
        },
    )
    assert page.status_code == 200
    assert 'name="limit"' in page.text
    assert 'value="10000"' in page.text
    assert 'value="20000"' not in page.text

    def value(name: str) -> str:
        return page.text.split(f'name="{name}" value="', 1)[1].split('"', 1)[0]

    approved = client.post(
        "/auth/approve",
        data={
            "consent": value("consent"),
            "csrf_token": value("csrf_token"),
            "limit": "10000",
            "usage_limit_type": "",
        },
        follow_redirects=False,
    )
    assert approved.status_code == 302
    code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
    exchanged = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})
    assert exchanged.status_code == 200
    key = STORE.get_key_by_raw(exchanged.json()["key"])
    assert key is not None
    assert key.limit_microdollars == 10_000_000_000


def test_programmatic_limits_above_the_consent_ceiling_still_work(client: TestClient) -> None:
    # The $10,000 ceiling is consent-page policy. The query/JSON contract
    # documents no maximum, so a headless caller's $20,000 limit must still
    # mint -- bounded only by what the storage columns can hold.
    user = STORE.ensure_user("alice@example.com")
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    form = _consent_form(
        client,
        {
            "callback_url": "https://app.example.com/callback",
            "key_label": "Example app",
            "limit": "20000",
            "usage_limit_type": "monthly",
        },
    )
    approved = client.post("/auth/approve", data=form, follow_redirects=False)
    assert approved.status_code == 302
    code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
    exchanged = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})
    assert exchanged.status_code == 200
    key = STORE.get_key_by_raw(exchanged.json()["key"])
    assert key is not None
    assert key.limit_microdollars == 20_000_000_000

    # Storage safety still refuses what INT64 cannot hold, as a 400 not a 500.
    oversized = client.get(
        "/auth",
        params={
            "callback_url": "https://app.example.com/callback",
            "key_label": "Example app",
            "limit": "1e400",
        },
    )
    assert oversized.status_code == 400


def test_oauth_browser_approve_validation_failure_keeps_the_consent_usable(
    client: TestClient,
) -> None:
    # A 400 on a bad posted limit must not burn the consent: the user fixes the
    # field and resubmits the same form successfully.
    user = STORE.ensure_user("alice@example.com")
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    form = _consent_form(
        client,
        {"callback_url": "https://app.example.com/callback", "key_label": "Example app"},
    )
    rejected = client.post(
        "/auth/approve",
        data={**form, "limit": "not-a-number"},
        follow_redirects=False,
    )
    assert rejected.status_code == 400

    retried = client.post(
        "/auth/approve",
        data={**form, "limit": "20", "usage_limit_type": ""},
        follow_redirects=False,
    )
    assert retried.status_code == 302
    code = parse_qs(urlsplit(retried.headers["location"]).query)["code"][0]
    exchanged = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})
    assert exchanged.status_code == 200
    key = STORE.get_key_by_raw(exchanged.json()["key"])
    assert key is not None
    assert key.limit_microdollars == 20_000_000


def test_oauth_browser_approve_rejects_a_malformed_posted_limit(client: TestClient) -> None:
    user = STORE.ensure_user("alice@example.com")
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    form = _consent_form(
        client,
        {"callback_url": "https://app.example.com/callback", "key_label": "Example app"},
    )
    form["limit"] = "not-a-number"
    response = client.post("/auth/approve", data=form, follow_redirects=False)

    assert response.status_code == 400


def test_oauth_browser_approve_redirects_with_code_and_user_id(client: TestClient) -> None:
    user = STORE.ensure_user("alice@example.com")
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    response = client.post(
        "/auth/approve",
        data=_consent_form(client, {"callback_url": "https://app.example.com/callback?state=abc", "key_label": "Browser app"}),
        follow_redirects=False,
    )

    assert response.status_code == 302
    location = response.headers["location"]
    parsed = urlsplit(location)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "app.example.com"
    assert query["state"] == ["abc"]
    assert query["user_id"] == [user.id]
    exchange = client.post("/v1/auth/keys", json={"code": query["code"][0], "code_verifier": "a" * 48})
    assert exchange.status_code == 200
    assert STORE.get_key_by_raw(exchange.json()["key"]).name == "Browser app"


def test_oauth_browser_approve_requires_active_session(client: TestClient) -> None:
    response = client.post(
        "/auth/approve",
        data={"callback_url": "https://app.example.com/callback"},
    )

    assert response.status_code == 401
    assert response.json()["error"]["type"] == "unauthorized"


def test_oauth_browser_approve_rejects_invalid_form_without_creating_code(client: TestClient) -> None:
    user = STORE.ensure_user("alice@example.com")
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="alice@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    response = client.post("/auth/approve", data={"consent": "missing", "csrf_token": "missing"})

    assert response.status_code == 400
    assert STORE.oauth_code_store.codes == {}


def test_oauth_google_login_stores_safe_next_cookie() -> None:
    app = create_app(
        Settings(environment="test", google_client_id="id", google_client_secret="secret"),  # noqa: S106
        init_observability=False,
    )
    local_client = TestClient(app)

    response = local_client.get(
        "/v1/auth/google/login?next=/auth?callback_url=https://app.example.com/callback",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "tr_oauth_next=" in response.headers["set-cookie"]


def test_oauth_google_login_rejects_external_next_cookie() -> None:
    app = create_app(
        Settings(environment="test", google_client_id="id", google_client_secret="secret"),  # noqa: S106
        init_observability=False,
    )
    local_client = TestClient(app)

    response = local_client.get(
        "/v1/auth/google/login?next=https://evil.example.com/auth",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "evil.example.com" not in response.headers["set-cookie"]
    assert not local_client.cookies.get("tr_oauth_next")


def test_oauth_github_login_stores_safe_next_cookie() -> None:
    app = create_app(
        Settings(environment="test", github_client_id="id", github_client_secret="secret"),  # noqa: S106
        init_observability=False,
    )
    local_client = TestClient(app)

    response = local_client.get(
        "/v1/auth/github/login?next=/auth?callback_url=https://app.example.com/callback",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "tr_oauth_next=" in response.headers["set-cookie"]


def test_oauth_github_login_rejects_external_next_cookie() -> None:
    app = create_app(
        Settings(environment="test", github_client_id="id", github_client_secret="secret"),  # noqa: S106
        init_observability=False,
    )
    local_client = TestClient(app)

    response = local_client.get(
        "/v1/auth/github/login?next=//evil.example.com/auth",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "evil.example.com" not in response.headers["set-cookie"]
    assert not local_client.cookies.get("tr_oauth_next")


def test_in_memory_oauth_code_expiry_removes_lookup() -> None:
    store = InMemoryStore()
    user = store.ensure_user("alice@example.com")
    workspace = store.list_workspaces_for_user(user.id)[0]
    raw, code = store.create_oauth_authorization_code(
        workspace_id=workspace.id,
        user_id=user.id,
        callback_url="https://app.example.com/callback",
        key_label="Expired",
        ttl_seconds=60,
        app_id=123,
    )
    code.code_expires_at = "2000-01-01T00:00:00Z"

    assert store.consume_oauth_authorization_code(raw) is None
    assert code.hash not in store.oauth_code_store.codes
    assert code.lookup_hash not in store.oauth_code_store.code_ids_by_lookup_hash


def test_gcp_oauth_code_consume_is_one_time_and_hash_only() -> None:
    store, db = make_fake_store()
    user = store.ensure_user("alice@example.com")
    workspace = store.list_workspaces_for_user(user.id)[0]

    raw, code = store.create_oauth_authorization_code(
        workspace_id=workspace.id,
        user_id=user.id,
        callback_url="https://app.example.com/callback",
        key_label="GCP app",
        ttl_seconds=600,
        app_id=123,
        code_challenge="plain-verifier",
        code_challenge_method="plain",
    )

    assert raw not in json.dumps([row.body for row in db.rows.values()])
    consumed = store.consume_oauth_authorization_code(raw)
    replay = store.consume_oauth_authorization_code(raw)
    assert consumed is not None
    assert consumed.hash == code.hash
    assert consumed.consumed_at is not None
    assert replay is None


def test_gcp_oauth_code_without_client_app_id_defaults_to_legacy() -> None:
    store, db = make_fake_store()
    user = store.ensure_user("old-oauth-code@example.com")
    workspace = store.list_workspaces_for_user(user.id)[0]
    raw, code = store.create_oauth_authorization_code(
        workspace_id=workspace.id,
        user_id=user.id,
        callback_url="https://legacy.example.com/callback",
        key_label="Old code row",
        ttl_seconds=600,
        app_id=123,
    )
    row = db.rows[("oauth_code", code.hash)]
    old_body = json.loads(row.body)
    old_body.pop("client_app_id")
    row.body = json.dumps(old_body)

    consumed = store.consume_oauth_authorization_code(raw)

    assert consumed is not None
    assert consumed.client_app_id == ""


def test_gcp_oauth_code_expiry_deletes_code_and_lookup() -> None:
    store, db = make_fake_store()
    user = store.ensure_user("alice@example.com")
    workspace = store.list_workspaces_for_user(user.id)[0]
    raw, code = store.create_oauth_authorization_code(
        workspace_id=workspace.id,
        user_id=user.id,
        callback_url="https://app.example.com/callback",
        key_label="GCP expired",
        ttl_seconds=600,
        app_id=123,
    )
    code.code_expires_at = "2000-01-01T00:00:00Z"
    store._write_entity("oauth_code", code.hash, code)

    assert store.consume_oauth_authorization_code(raw) is None
    assert ("oauth_code", code.hash) not in db.rows
    assert ("oauth_code_lookup", code.lookup_hash) not in db.rows


def test_exchange_mints_delegated_key_with_default_scopes(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    """The OAuth mint path is what makes every NEW delegated key scoped; a
    regression here silently reverts new grants to full-workspace legacy keys
    (increment A's central behavior change)."""
    from trusted_router.scopes import DEFAULT_DELEGATED_SCOPES
    from trusted_router.storage import STORE

    code, _ = _create_code(
        client,
        user_headers,
    )
    exchange = client.post("/v1/auth/keys", json={"code": code, "code_verifier": "a" * 48})
    assert exchange.status_code == 200, exchange.text

    data = exchange.json()["data"]
    assert data["scopes"] == DEFAULT_DELEGATED_SCOPES
    stored = STORE.api_keys.get_by_hash(data["hash"])
    assert list(stored.scopes) == DEFAULT_DELEGATED_SCOPES
