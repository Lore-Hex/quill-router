from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from google.api_core import exceptions as google_exceptions

from tests.fakes.postgres import postgres_store_on, sqlite_postgres_conn
from tests.fakes.spanner import make_fake_store
from tests.patience import HANG, until
from trusted_router import (
    brand_theme,
    catalog,
    request_limits,
    storage_gcp,  # noqa: F401 - bind real utcnow before any test patches storage_models.utcnow
    storage_models,
    storage_rate_limits,
)
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.money import DEFAULT_SIGNUP_CREDIT_MICRODOLLARS
from trusted_router.oauth_provider import OAUTH_PROVIDERS, OAuthUserInfo
from trusted_router.routes import helpers as route_helpers
from trusted_router.routes import oauth as oauth_routes
from trusted_router.routes import oauth_keys as oauth_keys_routes
from trusted_router.routes.oauth import (
    OAUTH_NEXT_COOKIE,
    _is_agent_login_target,
    _is_credit_delegation_target,
    _persist_login,
)
from trusted_router.routes.oauth_keys import (
    AGENT_APPROVAL_TTL_SECONDS,
    AGENT_CODE_PREFIX,
    AGENT_DEFAULT_NAME,
    AGENT_SIGNUP_COMMAND,
    AGENT_STARTER_MODEL,
)
from trusted_router.scopes import (
    DEFAULT_DELEGATED_SCOPES,
    SCOPE_INFERENCE,
)
from trusted_router.storage import (
    _STORE_PROXY,
    STORE,
    InMemoryStore,
    configure_store,
)
from trusted_router.typed_balance import live_credit_summary


def _pkce_challenge(verifier: str) -> str:
    return (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )


def _bearer(raw_key: str) -> dict[str, str]:
    return {"authorization": f"Bearer {raw_key}"}


def _session_for(
    email: str,
    *,
    balance_microdollars: int | None = None,
    workspace_id: str | None = None,
) -> tuple[str, str, str]:
    user = STORE.ensure_user(email)
    ws_id = workspace_id or STORE.list_workspaces_for_user(user.id)[0].id
    if balance_microdollars is not None:
        for table in (STORE.in_memory_target.credits, STORE.in_memory_target.credit_money):
            row = table.get(ws_id)
            if row is not None:
                row.total_credits_microdollars = balance_microdollars
                row.total_usage_microdollars = 0
                row.reserved_microdollars = 0
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label=email,
        ttl_seconds=3600,
        workspace_id=ws_id,
        state="active",
    )
    return raw_session, user.id, ws_id


def _hidden_input(html: str, name: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    tag = soup.find("input", {"name": name})
    assert tag is not None and tag.get("value") is not None, f"missing input {name}"
    return str(tag["value"])


def _approve_agent(
    client: TestClient,
    *,
    verifier: str,
    email: str = "agent-user@example.test",
    name: str | None = "Claude Code",
    limit: str = "0.03",
    balance_microdollars: int | None = None,
) -> tuple[str, dict[str, Any], str, str]:
    session_raw, user_id, ws_id = _session_for(email, balance_microdollars=balance_microdollars)
    client.cookies.set("tr_session", session_raw)
    challenge = _pkce_challenge(verifier)
    params = {"code_challenge": challenge}
    if name is not None:
        params["name"] = name
    page = client.get("/auth/agent", params=params)
    assert page.status_code == 200, page.text
    form: dict[str, str] = {
        "consent": _hidden_input(page.text, "consent"),
        "csrf_token": _hidden_input(page.text, "csrf_token"),
        "limit": limit,
    }
    approved = client.post("/auth/approve", data=form, follow_redirects=False)
    assert approved.status_code == 302, approved.text
    assert approved.headers["location"] == "/auth/agent/done"
    exchanged = client.post("/v1/auth/keys", json={"code_verifier": verifier})
    assert exchanged.status_code == 200, exchanged.text
    payload = exchanged.json()
    return payload["key"], payload, user_id, ws_id


# 1. End-to-end signed-in agent login flow, polling, replay, expiry, and security


def test_signed_in_agent_flow_pending_key_pending_again(client: TestClient) -> None:
    verifier = "agent-verifier-" + "a" * 32
    challenge = _pkce_challenge(verifier)

    # Before approval: 202 pending.
    before = client.post("/v1/auth/keys", json={"code_verifier": verifier})
    assert before.status_code == 202
    assert before.json() == {"status": "pending"}
    assert before.headers["cache-control"] == "no-store"

    # Signed-in user opens /auth/agent and inspects the consent page.
    session_raw, user_id, ws_id = _session_for("signedin@example.test", balance_microdollars=500_000)
    client.cookies.set("tr_session", session_raw)
    consent_resp = client.get(
        "/auth/agent",
        params={"code_challenge": challenge, "name": "Claude Code"},
    )
    assert consent_resp.status_code == 200, consent_resp.text
    html = consent_resp.text
    assert "calls itself" in html and "Claude Code" in html
    assert "Only continue if your own agent gave you this link." in html
    assert 'value="0.03"' in html
    assert [box["name"] for box in BeautifulSoup(html, "html.parser").select("input:not([type=hidden])")] == ["limit"]
    assert "which has $0.50" in html
    assert "will receive a delegated API key" not in html
    assert "trustedrouter.com" not in BeautifulSoup(html, "html.parser").get_text()
    assert 'name="usage_limit_type"' not in html

    # Approve via existing /auth/approve; redirect carries no code and no user_id.
    approved = client.post(
        "/auth/approve",
        data={
            "consent": _hidden_input(html, "consent"),
            "csrf_token": _hidden_input(html, "csrf_token"),
            "limit": "0.03",
        },
        follow_redirects=False,
    )
    assert approved.status_code == 302
    assert approved.headers["cache-control"] == "no-store"
    loc = urlsplit(approved.headers["location"])
    assert loc.path == "/auth/agent/done"
    assert loc.query == ""
    assert "code=" not in approved.headers["location"]
    assert "user_id=" not in approved.headers["location"]

    done = client.get(loc.path)
    assert done.status_code == 200
    assert "Done. Go back to your agent." in done.text

    # The answer has the key and nothing about the user: the page did not ask for that.
    exchanged = client.post("/v1/auth/keys", json={"code_verifier": verifier})
    assert exchanged.status_code == 200, exchanged.text
    payload = exchanged.json()
    assert payload["key"].startswith("sk-tr-v1-")
    assert set(payload) == {"key"}

    key = STORE.get_key_by_raw(payload["key"])
    assert key is not None
    assert (key.workspace_id, key.creator_user_id) == (ws_id, user_id)
    assert key.name == "Claude Code"
    assert key.management is False
    assert key.limit_microdollars == 30_000
    assert key.limit_reset is None
    assert key.scopes == [SCOPE_INFERENCE]
    assert client.get("/v1/credits", headers=_bearer(payload["key"])).status_code == 403

    # Polling again after consumption answers 202 pending.
    again = client.post("/v1/auth/keys", json={"code_verifier": verifier})
    assert again.status_code == 202
    assert again.json() == {"status": "pending"}


def test_link_only_attacker_cannot_consume_or_receive_approval(client: TestClient) -> None:
    verifier = "real-secret-verifier-" + "r" * 30
    challenge = _pkce_challenge(verifier)

    session_raw, _, _ = _session_for("victim@example.test")
    client.cookies.set("tr_session", session_raw)
    page = client.get("/auth/agent", params={"code_challenge": challenge, "name": "My Agent"})
    assert page.status_code == 200
    approved = client.post(
        "/auth/approve",
        data={
            "consent": _hidden_input(page.text, "consent"),
            "csrf_token": _hidden_input(page.text, "csrf_token"),
            "limit": "0.03",
        },
        follow_redirects=False,
    )
    assert approved.status_code == 302

    # Attacker who knows the link (and therefore the challenge and prefix) tries
    # to pass code=agent_pkce-<challenge> to /v1/auth/keys and /oauth/token.
    guessed_code = f"{AGENT_CODE_PREFIX}{challenge}"
    bad_keys = client.post(
        "/v1/auth/keys",
        json={"code": guessed_code, "code_verifier": "wrong-verifier-" + "w" * 35},
    )
    assert bad_keys.status_code == 400
    bad_token = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": guessed_code,
            "code_verifier": "wrong-verifier-" + "w" * 35,
            "client_id": "some-app",
            "redirect_uri": "https://trustedrouter.com/auth/agent/done",
        },
    )
    assert bad_token.status_code == 400

    # Wrong well-formed verifier gets 202 pending without consuming the real approval.
    wrong = client.post("/v1/auth/keys", json={"code_verifier": "wrong-verifier-" + "x" * 35})
    assert wrong.status_code == 202
    assert wrong.json() == {"status": "pending"}

    # Empty code with code_verifier is refused with 400 "code is required" and does not poll.
    for empty_code_body in (
        {"code": "", "code_verifier": verifier},
        {"code": None, "code_verifier": verifier},
    ):
        empty_resp = client.post("/v1/auth/keys", json=empty_code_body)
        assert empty_resp.status_code == 400
        assert empty_resp.json()["error"]["message"] == "code is required"

    # Missing or malformed verifiers get 400.
    for bad_body in (
        {},
        {"code_verifier": ""},
        {"code_verifier": None},
        {"code_verifier": "too-short"},
        {"code_verifier": "v" * 43, "code_challenge_method": ["S256"]},
        {"code_verifier": "bad space " + "a" * 40},
        {"code_verifier": "non-ascii-\u00e9" + "a" * 40},
        {"code_verifier": verifier, "code_challenge_method": "plain"},
    ):
        resp = client.post("/v1/auth/keys", json=bad_body)
        assert resp.status_code == 400, (bad_body, resp.status_code, resp.text)

    # Real agent still succeeds with the untouched approval.
    real = client.post("/v1/auth/keys", json={"code_verifier": verifier})
    assert real.status_code == 200, real.text
    assert real.json()["key"].startswith("sk-tr-v1-")


def test_second_approval_of_same_agent_link_works_after_lost_answer(client: TestClient) -> None:
    verifier = "retry-after-lost-answer-" + "r" * 26
    challenge = _pkce_challenge(verifier)
    session_raw, _, ws_id = _session_for("retry-user@example.test")
    client.cookies.set("tr_session", session_raw)

    def approve_once(limit: str) -> None:
        page = client.get("/auth/agent", params={"code_challenge": challenge, "name": "Retry Agent"})
        assert page.status_code == 200
        resp = client.post(
            "/auth/approve",
            data={
                "consent": _hidden_input(page.text, "consent"),
                "csrf_token": _hidden_input(page.text, "csrf_token"),
                "limit": limit,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert resp.headers["cache-control"] == "no-store"

    # First approval is collected (e.g. response lost in transit); polling again is pending.
    approve_once("0.03")
    first = client.post("/v1/auth/keys", json={"code_verifier": verifier})
    assert first.status_code == 200
    assert client.post("/v1/auth/keys", json={"code_verifier": verifier}).status_code == 202

    # Approving the same link again replaces the used approval; collecting succeeds with a new key.
    approve_once("0.05")
    second = client.post("/v1/auth/keys", json={"code_verifier": verifier})
    assert second.status_code == 200
    assert second.json()["key"] != first.json()["key"]
    key2 = STORE.get_key_by_raw(second.json()["key"])
    assert key2 is not None and key2.limit_microdollars == 50_000
    assert len(STORE.list_keys(ws_id)) == 2


def test_agent_polling_uses_separate_rate_limit_from_ordinary_exchange(
    client: TestClient,
    user_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        storage_rate_limits,
        "utcnow",
        lambda: dt.datetime(2026, 9, 28, 12, 0, 30, tzinfo=dt.UTC),
    )
    route_helpers._CLIENT_EVENT_RATE_LIMITS.reset()
    monkeypatch.setattr(oauth_keys_routes, "OAUTH_TOKEN_RATE_LIMIT", 1)

    verifier = "separate-rate-limit-verifier-" + "s" * 20
    created = client.post(
        "/v1/auth/keys/code",
        headers=user_headers,
        json={
            "callback_url": "https://ordinary.example.test/cb",
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "key_label": "Ordinary App",
        },
    )
    assert created.status_code == 200
    ordinary_code = created.json()["data"]["id"]

    # Exhaust the agent polling limit (1/min).
    poll_ok = client.post("/v1/auth/keys", json={"code_verifier": verifier})
    poll_limited = client.post("/v1/auth/keys", json={"code_verifier": verifier})
    assert poll_ok.status_code == 202
    assert poll_limited.status_code == 429
    assert poll_limited.headers["retry-after"]

    # Ordinary code exchange still has its own untouched oauth_token budget.
    ordinary_ok = client.post(
        "/v1/auth/keys",
        json={"code": ordinary_code, "code_verifier": verifier},
    )
    assert ordinary_ok.status_code == 200, ordinary_ok.text

    # Now ordinary exchange is exhausted too, while a fresh agent bucket is unaffected by it.
    ordinary_limited = client.post(
        "/v1/auth/keys",
        json={"code": "auth_code-another", "code_verifier": verifier},
    )
    assert ordinary_limited.status_code == 429
    route_helpers._CLIENT_EVENT_RATE_LIMITS.reset()
    assert client.post("/v1/auth/keys", json={"code": "auth_code-1", "code_verifier": verifier}).status_code == 403
    assert client.post("/v1/auth/keys", json={"code": "auth_code-2", "code_verifier": verifier}).status_code == 429
    assert client.post("/v1/auth/keys", json={"code_verifier": verifier}).status_code == 202

    # Two people behind the same load balancer do not share the polling budget.
    route_helpers._CLIENT_EVENT_RATE_LIMITS.reset()
    monkeypatch.setattr(
        request_limits,
        "normalized_client_identity",
        lambda request, settings, *, ingress=False: request.headers["x-test-client"] if ingress else "shared",
    )
    answers = [
        client.post("/v1/auth/keys", headers={"x-test-client": who}, json={"code_verifier": verifier}).status_code
        for who in ("a", "b", "a")
    ]
    assert answers == [202, 202, 429]


def test_agent_approval_waits_one_hour_and_expired_answers_pending(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": dt.datetime(2026, 7, 1, 12, 0, tzinfo=dt.UTC)}
    monkeypatch.setattr(storage_models, "utcnow", lambda: clock["now"])
    from trusted_router import storage_oauth_codes

    monkeypatch.setattr(storage_oauth_codes, "utcnow", lambda: clock["now"])

    verifier1 = "ttl-verifier-1-" + "a" * 35
    verifier2 = "ttl-verifier-2-" + "b" * 35
    session_raw, _, _ = _session_for("ttl@example.test")
    client.cookies.set("tr_session", session_raw)

    for v in (verifier1, verifier2):
        page = client.get("/auth/agent", params={"code_challenge": _pkce_challenge(v)})
        assert page.status_code == 200
        assert (
            client.post(
                "/auth/approve",
                data={
                    "consent": _hidden_input(page.text, "consent"),
                    "csrf_token": _hidden_input(page.text, "csrf_token"),
                    "limit": "0.03",
                },
                follow_redirects=False,
            ).status_code
            == 302
        )

    # At 59m59s: approval is still valid.
    clock["now"] = clock["now"] + dt.timedelta(seconds=AGENT_APPROVAL_TTL_SECONDS - 1)
    still_ok = client.post("/v1/auth/keys", json={"code_verifier": verifier1})
    assert still_ok.status_code == 200

    # Past 1 hour: expired approval answers 202 pending.
    clock["now"] = clock["now"] + dt.timedelta(seconds=2)
    expired = client.post("/v1/auth/keys", json={"code_verifier": verifier2})
    assert expired.status_code == 202
    assert expired.json() == {"status": "pending"}


def test_cancel_edited_limit_html_name_and_validation(client: TestClient) -> None:
    # Bad code_challenge and bad name are rejected with 400.
    for params in (
        {},
        {"code_challenge": "too-short"},
        {"code_challenge": "a" * 44},
        {"code_challenge": "+" + "a" * 42},
        {"code_challenge": "A" * 42 + "B"},  # no 32 bytes encode to this
        {"code_challenge": "A" * 43, "name": "x" * 61},
        {"code_challenge": "A" * 43, "name": "bad\nname"},
    ):
        assert client.get("/auth/agent", params=params).status_code == 400, params

    # HTML in name is escaped on both signed-out and signed-in pages.
    xss_name = '<script>alert("x")</script>'
    challenge = _pkce_challenge("xss-verifier-" + "a" * 35)
    signed_out = client.get("/auth/agent", params={"code_challenge": challenge, "name": xss_name})
    assert signed_out.status_code == 401
    assert xss_name not in signed_out.text and "&lt;script&gt;" in signed_out.text

    session_raw, _, _ = _session_for("options@example.test")
    client.cookies.set("tr_session", session_raw)
    consent = client.get("/auth/agent", params={"code_challenge": challenge, "name": xss_name})
    assert consent.status_code == 200
    assert xss_name not in consent.text and "&lt;script&gt;" in consent.text

    # Default name when omitted.
    default_page = client.get("/auth/agent", params={"code_challenge": challenge})
    assert default_page.status_code == 200 and AGENT_DEFAULT_NAME in default_page.text

    # Cancel flow: clicking Cancel reaches /auth/agent/done?error=access_denied and leaves polling pending.
    soup = BeautifulSoup(consent.text, "html.parser")
    cancel_link = soup.find("a", string="Cancel")
    assert cancel_link is not None
    cancel_resp = client.get(str(cancel_link["href"]))
    assert cancel_resp.status_code == 200
    assert "Cancelled. You can close this page." in cancel_resp.text
    assert "If you approved this link before, your agent can still pick up that key" in cancel_resp.text
    assert client.post("/v1/auth/keys", json={"code_verifier": "xss-verifier-" + "a" * 35}).status_code == 202

    # Edited limit (and forged usage_limit_type is forced to None).
    v_edited = "edited-verifier-" + "u" * 30
    challenge_u = _pkce_challenge(v_edited)
    page_u = client.get("/auth/agent", params={"code_challenge": challenge_u, "name": "Custom Agent"})
    assert page_u.status_code == 200
    consent_u_id = _hidden_input(page_u.text, "consent")
    # The limit is this key's only bound: it can't be left out, and a refusal keeps the page usable.
    for bad_limit in ("", "none", "-1", "10001"):
        refused = client.post(
            "/auth/approve",
            data={"consent": consent_u_id, "csrf_token": _hidden_input(page_u.text, "csrf_token"), "limit": bad_limit},
        )
        assert refused.status_code == 400, bad_limit
    assert (
        client.post(
            "/auth/approve",
            data={
                "consent": consent_u_id,
                "csrf_token": _hidden_input(page_u.text, "csrf_token"),
                "limit": "1.50",
                "usage_limit_type": "monthly",
            },
            follow_redirects=False,
        ).status_code
        == 302
    )
    # Approving must not mutate the stored ConsentRequest in the memory store.
    stored_consent = STORE.get_consent_request(consent_u_id)
    assert stored_consent is not None
    assert stored_consent.limit_microdollars == 30_000
    assert stored_consent.limit_reset is None

    exchanged_u = client.post("/v1/auth/keys", json={"code_verifier": v_edited})
    assert exchanged_u.status_code == 200
    raw_edited = exchanged_u.json()["key"]
    key = STORE.get_key_by_raw(raw_edited)
    assert key is not None
    assert key.limit_microdollars == 1_500_000
    assert key.limit_reset is None
    assert key.management is False
    assert key.scopes == [SCOPE_INFERENCE]


def test_disabled_user_cannot_approve_or_exchange(client: TestClient) -> None:
    verifier_before = "disabled-before-" + "d" * 32
    verifier_after = "disabled-after-" + "e" * 32

    session_raw, user_id, _ = _session_for("blocked@example.test")
    client.cookies.set("tr_session", session_raw)

    # Approve verifier_after while active, then disable user before agent exchanges.
    page = client.get("/auth/agent", params={"code_challenge": _pkce_challenge(verifier_after)})
    assert page.status_code == 200
    assert (
        client.post(
            "/auth/approve",
            data={
                "consent": _hidden_input(page.text, "consent"),
                "csrf_token": _hidden_input(page.text, "csrf_token"),
                "limit": "0.03",
            },
            follow_redirects=False,
        ).status_code
        == 302
    )

    # Also open a second consent page while active, then disable user before approving.
    page_before = client.get(
        "/auth/agent", params={"code_challenge": _pkce_challenge(verifier_before)}
    )
    assert page_before.status_code == 200
    consent_id = _hidden_input(page_before.text, "consent")
    csrf = _hidden_input(page_before.text, "csrf_token")

    STORE.in_memory_target.users[user_id].disabled = True

    # Disabled user cannot open /auth/agent consent or submit /auth/approve.
    assert (
        client.get(
            "/auth/agent", params={"code_challenge": _pkce_challenge(verifier_before)}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/auth/approve",
            data={"consent": consent_id, "csrf_token": csrf, "limit": "0.03"},
        ).status_code
        == 401
    )
    # Disabled user even via dev header is refused.
    client.cookies.clear()
    assert (
        client.get(
            "/auth/agent",
            params={"code_challenge": _pkce_challenge(verifier_before)},
            headers={"x-trustedrouter-user": "blocked@example.test"},
        ).status_code
        == 403
    )
    closed = client.post(
        "/auth/approve",
        data={"consent": consent_id, "csrf_token": csrf, "limit": "0.03"},
        headers={"x-trustedrouter-user": "blocked@example.test"},
    )
    assert closed.status_code == 403 and "This account is closed." in closed.text

    # Previously approved code cannot mint a key once the user is disabled.
    exchanged = client.post("/v1/auth/keys", json={"code_verifier": verifier_after})
    assert exchanged.status_code == 403
    assert STORE.list_keys(STORE.list_workspaces_for_user(user_id)[0].id) == []


def _approve_link(client: TestClient, verifier: str, limit: str | None) -> httpx.Response:
    page = client.get("/auth/agent", params={"code_challenge": _pkce_challenge(verifier)})
    assert page.status_code == 200, page.text
    fields = {"consent": _hidden_input(page.text, "consent"), "csrf_token": _hidden_input(page.text, "csrf_token")}
    if limit is not None:
        fields["limit"] = limit
    return client.post("/auth/approve", data=fields, follow_redirects=False)


@pytest.mark.parametrize(("change", "status"), [("removed", 403), ("member", 403), ("paused", 503), ("closed", 403)])
def test_no_key_when_the_approval_no_longer_counts(client: TestClient, change: str, status: int) -> None:
    verifier = f"{change}-after-approval-" + "r" * 32
    owner = STORE.ensure_user("workspace-owner@example.test")
    workspace_id = STORE.list_workspaces_for_user(owner.id)[0].id
    STORE.add_members(workspace_id, ["other-admin@example.test"], "admin")
    session_raw, user_id, _ = _session_for("other-admin@example.test", workspace_id=workspace_id)
    client.cookies.set("tr_session", session_raw)
    assert _approve_link(client, verifier, "10000").status_code == 302

    if change == "paused":
        STORE.update_workspace(workspace_id, billing_paused=True)
    elif change == "closed":
        STORE.in_memory_target.users[user_id].disabled = True
    else:
        STORE.remove_members(workspace_id, [user_id])
        if change == "member":
            STORE.add_members(workspace_id, ["other-admin@example.test"], "member")
    refused = client.post("/v1/auth/keys", json={"code_verifier": verifier})
    assert refused.status_code == status, refused.text
    assert STORE.list_keys(workspace_id) == []


def test_approval_without_a_limit_field_keeps_the_default(client: TestClient) -> None:
    verifier = "no-limit-field-" + "n" * 32
    session_raw, _, _ = _session_for("no-limit-field@example.test")
    client.cookies.set("tr_session", session_raw)
    assert _approve_link(client, verifier, None).status_code == 302
    key = STORE.get_key_by_raw(client.post("/v1/auth/keys", json={"code_verifier": verifier}).json()["key"])
    assert key is not None and key.limit_microdollars == 30_000


# 2. New Google and GitHub sign-ups return to /auth/agent with starter credit and no management key


def test_is_credit_delegation_target_leaves_agent_path_alone() -> None:
    challenge = _pkce_challenge("delegation-check-" + "a" * 30)
    assert _is_credit_delegation_target(f"/auth/agent?code_challenge={challenge}&name=Codex") is False
    assert _is_credit_delegation_target(f"/v1/auth/agent?code_challenge={challenge}") is False
    assert _is_agent_login_target(f"/auth/agent?code_challenge={challenge}&name=Codex") is True
    assert _is_agent_login_target(f"/v1/auth/agent?code_challenge={challenge}") is True
    assert _is_agent_login_target("/auth/agent/done") is False
    assert (
        _is_credit_delegation_target(
            f"/auth?callback_url=https://app.example.test/cb&code_challenge={challenge}"
        )
        is True
    )
    assert (
        _is_agent_login_target(
            f"/auth?callback_url=https://app.example.test/cb&code_challenge={challenge}"
        )
        is False
    )


def test_new_google_account_gets_starter_credit_and_returns_to_agent_link() -> None:
    app = create_app(
        Settings(
            environment="local",
            google_client_id="google-id",
            google_client_secret="google-secret",  # noqa: S106
            google_oauth_redirect_url="http://testserver/google_oauth_callback",
        ),
        init_observability=False,
    )
    verifier = "google-new-user-verifier-" + "g" * 25
    challenge = _pkce_challenge(verifier)
    agent_link = f"/auth/agent?code_challenge={challenge}&name=Claude+Code"

    with TestClient(app) as client:
        # 1. Signed-out visit renders sign-in page with next back to the agent link,
        # without other parameters that could make the way back too long.
        signin = client.get(f"{agent_link}&utm_content={'x' * 2000}")
        assert signin.status_code == 401
        assert "Only continue if your own agent gave you this link." in signin.text
        soup = BeautifulSoup(signin.text, "html.parser")
        google_btn = soup.find("a", string="Continue with Google")
        assert google_btn is not None

        assert parse_qs(urlsplit(str(google_btn["href"])).query)["next"] == [agent_link]

        # 2. Start Google OAuth via that button.
        login = client.get(str(google_btn["href"]), follow_redirects=False)
        assert login.status_code == 302
        state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]

        # 3. Complete Google OAuth callback as a brand-new user.
        info = OAuthUserInfo(
            sub="g-sub-1",
            email="newgoogle@example.com",
            email_verified=True,
            display_name="New User",
        )
        with (
            patch("trusted_router.routes.oauth.exchange_code", new=AsyncMock(return_value="tok")),
            patch("trusted_router.routes.oauth.fetch_user", new=AsyncMock(return_value=info)),
        ):
            cb = client.get(
                "/google_oauth_callback",
                params={"code": "g-code", "state": state},
                follow_redirects=False,
            )
        assert cb.status_code == 302
        assert cb.headers["location"] == agent_link
        assert "tr_pending_reveal=" not in cb.headers.get("set-cookie", "")

        # 4. New account got normal $0.03 starter credit and NO unused management key.
        user = STORE.find_user_by_email("newgoogle@example.com")
        assert user is not None
        assert user.email_verified is True
        ws = STORE.list_workspaces_for_user(user.id)[0]
        assert live_credit_summary(ws.id)["available"] == DEFAULT_SIGNUP_CREDIT_MICRODOLLARS == 30_000
        assert STORE.list_keys(ws.id) == []
        attr = STORE.get_acquisition_attribution(ws.id)
        assert attr is not None
        assert attr.starter_credit_microdollars == DEFAULT_SIGNUP_CREDIT_MICRODOLLARS

        # 5. Follow redirect back to /auth/agent -> consent page shows $0.03 available -> approve -> exchange.
        consent = client.get(cb.headers["location"])
        assert consent.status_code == 200
        assert "which has $0.03" in consent.text
        assert "Claude Code" in consent.text
        approved = client.post(
            "/auth/approve",
            data={
                "consent": _hidden_input(consent.text, "consent"),
                "csrf_token": _hidden_input(consent.text, "csrf_token"),
                "limit": "0.03",
            },
            follow_redirects=False,
        )
        assert approved.status_code == 302
        assert approved.headers["location"] == "/auth/agent/done"
        assert approved.headers["cache-control"] == "no-store"
        exchanged = client.post("/v1/auth/keys", json={"code_verifier": verifier})
        assert exchanged.status_code == 200
        assert exchanged.json()["key"].startswith("sk-tr-v1-")
        keys = STORE.list_keys(ws.id)
        assert len(keys) == 1 and keys[0].management is False


@pytest.mark.parametrize("backend", ["memory", "spanner"])
def test_agent_signup_starter_credit_no_management_key_all_backends(
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store: Any = InMemoryStore() if backend == "memory" else make_fake_store()[0]

    prev = _STORE_PROXY.target
    configure_store(store)
    try:
        settings = Settings(
            environment="local",
            google_client_id="google-id",
            google_client_secret="google-secret",  # noqa: S106
            google_oauth_redirect_url="http://testserver/google_oauth_callback",
            social_rewards_enabled=True,
            social_rewards_plane_id="plane-test",
            social_rewards_issuer_id="plane-test",
        )
        monkeypatch.setattr(oauth_routes, "google_starter_credit_domain_limit", lambda _email: 1)
        provider = OAUTH_PROVIDERS["google"]
        agent_next = f"/auth/agent?code_challenge={'a' * 43}&name=Agent"

        # First Google sign-up on this domain gets starter credit, rewards, and NO management key.
        first_login = _persist_login(
            provider,
            settings,
            OAuthUserInfo(
                sub="g-first",
                email="first@domain-limit.com",
                email_verified=True,
                display_name="First",
            ),
            agent_next,
        )
        assert first_login.first_time is True
        assert first_login.pending_reveal_raw_key is None
        first_user = store.find_user_by_email("first@domain-limit.com")
        assert first_user is not None and first_user.email_verified is True
        first_ws = store.list_workspaces_for_user(first_user.id)[0]
        assert live_credit_summary(first_ws.id, store=store)["available"] == DEFAULT_SIGNUP_CREDIT_MICRODOLLARS
        assert store.list_keys(first_ws.id) == []
        assert store.get_social_reward_enrollment(first_user.id) is not None
        assert first_login.attribution == (first_ws.id, DEFAULT_SIGNUP_CREDIT_MICRODOLLARS)

        # The balance is read only for a statistic: without it the sign-in goes on.
        with monkeypatch.context() as unreadable:

            def unavailable(_workspace_id: str) -> Any:
                raise google_exceptions.NotFound("Session not found")

            unreadable.setattr(oauth_routes, "live_credit_summary", unavailable)
            unread = _persist_login(
                provider,
                settings,
                OAuthUserInfo(sub="g-other", email="user@other-domain.com", email_verified=True, display_name="Other"),
                agent_next,
            )
        assert unread.raw_token and unread.attribution is not None and unread.attribution[1] == 0

        # Second Google sign-up on the same domain hits the domain limit: 0 credit, no rewards,
        # no management key, and attribution records the 0 credit really granted.
        second_login = _persist_login(
            provider,
            settings,
            OAuthUserInfo(
                sub="g-second",
                email="second@domain-limit.com",
                email_verified=True,
                display_name="Second",
            ),
            agent_next,
        )
        assert second_login.pending_reveal_raw_key is None
        second_user = store.find_user_by_email("second@domain-limit.com")
        assert second_user is not None
        second_ws = store.list_workspaces_for_user(second_user.id)[0]
        assert live_credit_summary(second_ws.id, store=store)["available"] == 0
        assert store.list_keys(second_ws.id) == []
        assert store.get_social_reward_enrollment(second_user.id) is None
        assert second_login.attribution == (second_ws.id, 0)

        # Race condition: find_user_by_email misses a concurrently created disabled user;
        # ensure_user returns that user and _persist_login rejects with 403.
        raced_disabled = store.ensure_user("raced-disabled@other.com", email_verified=False)
        store.close_user_account(raced_disabled.id)
        raced_unverified = store.ensure_user("raced-unverified@other.com", email_verified=False)

        with patch.object(type(store), "find_user_by_email", return_value=None):
            with pytest.raises(oauth_routes.api_error(403, "", "forbidden").__class__) as exc_info:
                _persist_login(
                    provider,
                    settings,
                    OAuthUserInfo(
                        sub="g-raced-disabled",
                        email="raced-disabled@other.com",
                        email_verified=True,
                        display_name="Closed",
                    ),
                    agent_next,
                )
            assert exc_info.value.status_code == 403

            unverified_login = _persist_login(
                provider,
                settings,
                OAuthUserInfo(
                    sub="g-raced-unverified",
                    email="raced-unverified@other.com",
                    email_verified=True,
                    display_name="Raced",
                ),
                agent_next,
            )
            assert unverified_login.user_id == raced_unverified.id
        verified_after = store.get_user(raced_unverified.id)
        assert verified_after is not None and verified_after.email_verified is True

        # Ordinary sign-ups still create the Signup key, and /auth delegated sign-ups still
        # start at $0 with no key.
        delegated = _persist_login(
            provider,
            settings,
            OAuthUserInfo(
                sub="g-delegated",
                email="delegated@other.com",
                email_verified=True,
                display_name="Delegated",
            ),
            f"/auth?callback_url=https://app.example.test/cb&code_challenge={'b' * 43}",
        )
        del_ws = store.list_workspaces_for_user(delegated.user_id)[0]
        assert live_credit_summary(del_ws.id, store=store)["available"] == 0
        assert store.list_keys(del_ws.id) == []
        assert delegated.pending_reveal_raw_key is None

        ordinary = _persist_login(
            provider,
            settings,
            OAuthUserInfo(
                sub="g-ordinary",
                email="ordinary@ordinary-domain.com",
                email_verified=True,
                display_name="Ordinary",
            ),
            None,
        )
        ord_ws = store.list_workspaces_for_user(ordinary.user_id)[0]
        assert live_credit_summary(ord_ws.id, store=store)["available"] == DEFAULT_SIGNUP_CREDIT_MICRODOLLARS
        assert ordinary.pending_reveal_raw_key is not None
        ord_keys = store.list_keys(ord_ws.id)
        assert len(ord_keys) == 1 and ord_keys[0].management is True
    finally:
        if prev is not None:
            configure_store(prev)


def test_github_signup_returns_to_agent_link_and_clears_stale_next() -> None:
    app = create_app(
        Settings(
            environment="local",
            google_client_id="google-id",
            google_client_secret="google-secret",  # noqa: S106
            github_client_id="github-id",
            github_client_secret="github-secret",  # noqa: S106
            github_oauth_redirect_url="http://testserver/github_oauth_callback",
        ),
        init_observability=False,
    )
    verifier = "github-email-verifier-" + "h" * 28
    agent_link = f"/auth/agent?code_challenge={_pkce_challenge(verifier)}&name=Codex"

    with TestClient(app) as client:
        # GitHub new user comes back to agent_link with starter credit and no management key.
        login = client.get("/auth/github/login", params={"next": agent_link}, follow_redirects=False)
        assert login.status_code == 302
        state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
        gh_info = OAuthUserInfo(
            sub="gh-1",
            email="newgh@example.com",
            email_verified=True,
            display_name="GH User",
            provider_login="ghuser",
            provider_account_created_at="2020-01-01T00:00:00Z",
        )
        with (
            patch("trusted_router.routes.oauth.exchange_code", new=AsyncMock(return_value="tok")),
            patch("trusted_router.routes.oauth.fetch_user", new=AsyncMock(return_value=gh_info)),
        ):
            cb = client.get(
                "/github_oauth_callback",
                params={"code": "gh-code", "state": state},
                follow_redirects=False,
            )
        assert cb.status_code == 302 and cb.headers["location"] == agent_link
        gh_user = STORE.find_user_by_email("newgh@example.com")
        assert gh_user is not None
        gh_ws = STORE.list_workspaces_for_user(gh_user.id)[0]
        assert live_credit_summary(gh_ws.id)["available"] == DEFAULT_SIGNUP_CREDIT_MICRODOLLARS
        assert STORE.list_keys(gh_ws.id) == []

        # Fresh login without next clears any stale tr_oauth_next cookie.
        assert client.get("/auth/google/login", params={"next": agent_link}, follow_redirects=False).status_code == 302
        assert client.cookies.get(OAUTH_NEXT_COOKIE)
        assert client.get("/auth/google/login", follow_redirects=False).status_code == 302
        assert not client.cookies.get(OAUTH_NEXT_COOKIE)


# 3. Normal /auth app flow is unchanged


def test_normal_auth_flow_behaves_exactly_as_before(client: TestClient) -> None:
    verifier = "normal-app-verifier-" + "n" * 30
    challenge = _pkce_challenge(verifier)
    callback = "https://normal-app.example.test/callback"

    # Signed-out /auth keeps the normal $0 app-delegation copy.
    signed_out = client.get(
        "/auth",
        params={"callback_url": callback, "code_challenge": challenge, "key_label": "Normal App"},
    )
    assert signed_out.status_code == 401
    assert "New accounts created here start at $0." in signed_out.text

    # Signed-in /auth shows callback host, funding step, and reset selector.
    session_raw, user_id, _ = _session_for("normal@example.test")
    client.cookies.set("tr_session", session_raw)
    page = client.get(
        "/auth",
        params={
            "callback_url": callback,
            "code_challenge": challenge,
            "key_label": "Normal App",
            "limit": "5",
            "usage_limit_type": "monthly",
        },
    )
    assert page.status_code == 200
    assert "normal-app.example.test" in page.text
    assert 'name="usage_limit_type"' in page.text

    # Query param scopes on /auth cannot spoof agent mode.
    spoof = client.get(
        "/auth",
        params={
            "callback_url": "https://trustedrouter.com/auth/agent/done",
            "code_challenge": challenge,
            "scopes": SCOPE_INFERENCE,
        },
    )
    assert spoof.status_code == 200
    assert "Approve agent API key" not in spoof.text
    assert 'name="usage_limit_type"' in spoof.text
    spoofed = client.post(
        "/auth/approve",
        data={"consent": _hidden_input(spoof.text, "consent"), "csrf_token": _hidden_input(spoof.text, "csrf_token"), "limit": "5"},
        follow_redirects=False,
    )
    assert parse_qs(urlsplit(spoofed.headers["location"]).query)["code"][0].startswith("auth_code-")
    assert client.post("/v1/auth/keys", json={"code_verifier": verifier}).status_code == 202

    approved = client.post(
        "/auth/approve",
        data={
            "consent": _hidden_input(page.text, "consent"),
            "csrf_token": _hidden_input(page.text, "csrf_token"),
            "limit": "5",
            "usage_limit_type": "monthly",
        },
        follow_redirects=False,
    )
    assert approved.status_code == 302
    assert approved.headers["cache-control"] == "no-store"
    loc = urlsplit(approved.headers["location"])
    assert loc.netloc == "normal-app.example.test"
    qs = parse_qs(loc.query)
    code = qs["code"][0]
    assert code.startswith("auth_code-")
    assert qs["user_id"] == [user_id]

    exchanged = client.post("/v1/auth/keys", json={"code": code, "code_verifier": verifier})
    assert exchanged.status_code == 200
    key = STORE.get_key_by_raw(exchanged.json()["key"])
    assert key is not None
    assert key.scopes == DEFAULT_DELEGATED_SCOPES
    assert key.limit_microdollars == 5_000_000
    assert key.limit_reset == "monthly"


# 4. Store raw_code parity across memory, Spanner, and Postgres


@pytest.mark.parametrize("backend", ["memory", "spanner", "postgres"])
def test_create_oauth_authorization_code_raw_code_all_backends(backend: str) -> None:
    if backend == "memory":
        store: Any = InMemoryStore()
    elif backend == "spanner":
        store = make_fake_store()[0]
    else:
        store = postgres_store_on(sqlite_postgres_conn())

    user = store.ensure_user("rawcode@example.test")
    ws = store.create_workspace(user.id, "Agent WS")
    custom_raw = f"{AGENT_CODE_PREFIX}{'a' * 43}"
    raw, code = store.create_oauth_authorization_code(
        workspace_id=ws.id,
        user_id=user.id,
        callback_url="https://trustedrouter.com/auth/agent/done",
        key_label="Agent",
        ttl_seconds=3600,
        app_id=42,
        code_challenge="a" * 43,
        code_challenge_method="S256",
        scopes=[SCOPE_INFERENCE],
        raw_code=custom_raw,
    )
    assert raw == custom_raw
    consumed = store.consume_oauth_authorization_code(custom_raw)
    assert consumed is not None and consumed.hash == code.hash
    assert consumed.scopes == [SCOPE_INFERENCE]
    assert store.consume_oauth_authorization_code(custom_raw) is None

    # Re-approving the same agent link replaces the used code on every backend.
    raw2, code2 = store.create_oauth_authorization_code(
        workspace_id=ws.id,
        user_id=user.id,
        callback_url="https://trustedrouter.com/auth/agent/done",
        key_label="Agent Retry",
        ttl_seconds=3600,
        app_id=42,
        code_challenge="a" * 43,
        code_challenge_method="S256",
        scopes=[SCOPE_INFERENCE],
        raw_code=custom_raw,
    )
    assert raw2 == custom_raw
    consumed2 = store.consume_oauth_authorization_code(custom_raw)
    assert consumed2 is not None and consumed2.hash == code2.hash and consumed2.key_label == "Agent Retry"


# 5. The spending limit is the key's only restriction


def test_key_is_not_bound_to_low_cost_models_and_stops_at_its_limit(client: TestClient) -> None:
    raw, _, _, _ = _approve_agent(client, verifier="limit-verifier-" + "l" * 30, balance_microdollars=5_000_000)
    key = STORE.get_key_by_raw(raw)
    assert key is not None

    def authorize(model: str, max_tokens: int, input_tokens: int = 32) -> Any:
        return client.post(
            "/internal/gateway/authorize",
            json={
                "api_key_lookup_hash": key.lookup_hash,
                "model": model,
                "route_type": "chat.completions",
                "estimated_input_tokens": input_tokens,
                "max_tokens": max_tokens,
            },
        )

    dearest = max(
        (m for m in catalog.MODELS.values() if m.provider == "anthropic" and m.supports_chat),
        key=lambda m: m.completion_price_microdollars_per_million_tokens,
    ).id
    # A coding agent's first request has a long prompt and leaves room for a long answer.
    first = authorize(AGENT_STARTER_MODEL, 32_000, input_tokens=30_000)
    assert first.status_code == 200, first.text
    released = client.post(
        "/internal/gateway/refund",
        json={"authorization_id": first.json()["data"]["authorization_id"]},
    )
    assert released.status_code == 200, released.text

    # The workspace has $5, but the key may spend only $0.03: too much at once ...
    refused = authorize(dearest, 30_000)
    assert refused.status_code == 402, refused.text
    assert refused.json()["error"]["type"] == "key_limit_exceeded"

    # ... and little by little.
    spent = 0
    for number in range(100):
        allowed = authorize(dearest, 200)
        if allowed.status_code != 200:
            break
        settled = client.post(
            "/internal/gateway/settle",
            json={
                "authorization_id": allowed.json()["data"]["authorization_id"],
                "actual_input_tokens": 32,
                "actual_output_tokens": 200,
                "request_id": f"limit-{number}",
                "elapsed_seconds": 0.5,
            },
        )
        assert settled.status_code == 200, settled.text
        spent += settled.json()["data"]["cost_microdollars"]
    assert allowed.status_code == 402
    assert allowed.json()["error"]["type"] == "key_limit_exceeded"
    assert 15_000 < spent <= 30_000


def test_agent_pages_excluded_from_openapi_and_202_documented() -> None:
    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "src" / "trusted_router" / "static" / "openapi-public.json").read_text(
            encoding="utf-8"
        )
    )
    paths = schema["paths"]
    for hidden in ("/auth/agent", "/v1/auth/agent", "/auth/agent/done", "/v1/auth/agent/done"):
        assert hidden not in paths
    for exchange_path in ("/auth/keys", "/v1/auth/keys"):
        resp_202 = paths[exchange_path]["post"]["responses"]["202"]
        pending_schema = resp_202["content"]["application/json"]["schema"]
        assert pending_schema["properties"]["status"]["enum"] == ["pending"]


# 6. agent_login_public flag, /auth.md, /llms.txt, homepage, /docs/agent-setup


def test_agent_login_public_flag_gates_all_discovery_but_endpoints_stay_on(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    request.addfinalizer(brand_theme.brand_theme.cache_clear)
    monkeypatch.delenv("TR_AGENT_LOGIN_PUBLIC", raising=False)

    # Off: all discovery surfaces hidden, /auth/agent endpoints still work.
    off_settings = Settings(environment="test", storage_backend="memory", agent_login_public=False)
    with TestClient(create_app(off_settings, init_observability=False)) as off_client:
        assert off_client.get("/auth.md").status_code == 404
        for path in ("/llms.txt", "/docs/llms.txt", "/docs/llms-full.txt"):
            assert "## Get an API key in one command" not in off_client.get(path).text, path
        assert 'id="coding-agent"' not in off_client.get("/").text
        assert "/auth.md" not in off_client.get("/").text
        assert 'id="one-command-key"' not in off_client.get("/docs/agent-setup").text
        assert "/auth.md" not in off_client.get("/sitemap-core.xml").text
        assert "/auth.md" not in off_client.get("/nope-agent", headers={"accept": "*/*"}).text
        assert "agent_auth_documentation" not in off_client.get("/.well-known/oauth-authorization-server").json()
        # Endpoints themselves are always on.
        v = "always-on-verifier-" + "a" * 30
        assert off_client.post("/v1/auth/keys", json={"code_verifier": v}).status_code == 202
        assert off_client.get("/auth/agent", params={"code_challenge": _pkce_challenge(v)}).status_code == 401

    # On, the default: /auth.md, /llms.txt, homepage block, /docs/agent-setup panel all visible.
    pub_settings = Settings(environment="test", storage_backend="memory")
    assert pub_settings.agent_login_public is True
    with TestClient(create_app(pub_settings, init_observability=False)) as on_client:
        auth_resp = on_client.get("/auth.md")
        assert auth_resp.status_code == 200
        assert auth_resp.headers["content-type"].startswith("text/markdown")
        body = auth_resp.text
        assert len(body.splitlines()) < 50
        for needle in (
            "TRUSTEDROUTER_API_KEY",
            AGENT_SIGNUP_COMMAND,
            ".env",
            "openssl",
            "curl",
            "$0.03",
            "Show the link to your user. After they approve:",
            AGENT_STARTER_MODEL,
            "/console/api-keys",
            "Never print",
            "Never commit",
            "Never open",
        ):
            assert needle in body, needle
        assert "default model" not in body.lower()
        assert "/claim" not in body

        blocks = re.findall(r"```bash\n(.*?)\n```", body, re.DOTALL)
        assert len(blocks) == 2
        assert (
            body.index(blocks[0])
            < body.index("Show the link to your user. After they approve:")
            < body.index(blocks[1])
        )

        for path in ("/llms.txt", "/docs/llms.txt", "/docs/llms-full.txt"):
            text = on_client.get(path).text
            assert text.index("## Get an API key in one command") < text.index("## Make one call"), path
            section = text.split("## Get an API key in one command", 1)[1].split("\n## ", 1)[0].strip()
            lines = ["## Get an API key in one command", *[ln for ln in section.splitlines() if ln.strip()]]
            assert len(lines) <= 5, (path, lines)
            assert "export TRUSTEDROUTER_API_KEY=" in section
            assert AGENT_STARTER_MODEL in section
            assert "default" not in section.lower()
            assert "/auth.md" in section and "/claim" not in text
        assert len(on_client.get("/llms.txt").text) < 30_000

        assert "https://trustedrouter.com/auth.md" in on_client.get("/sitemap-core.xml").text
        assert "https://trustedrouter.com/auth.md" in on_client.get("/nope-agent", headers={"accept": "*/*"}).text
        assert on_client.get("/.well-known/oauth-authorization-server").json()["agent_auth_documentation"] == "https://trustedrouter.com/auth.md"

        for theme in ("trustedrouter", "nyte"):
            monkeypatch.setenv("TR_BRAND_THEME", theme)
            brand_theme.brand_theme.cache_clear()
            home = on_client.get("/")
            assert home.status_code == 200 and "/claim" not in home.text
            soup = BeautifulSoup(home.text, "html.parser")
            assert soup.find("link", rel="alternate", type="text/markdown", href="/auth.md") is not None
            sec = soup.select_one("section#coding-agent")
            assert sec is not None
            assert "Using a coding agent?" in sec.get_text()
            assert AGENT_SIGNUP_COMMAND in sec.get_text()
            assert sec.select_one("pre > code#agent-signup-command") is not None
            assert sec.select_one('a[href="/docs/agent-setup"]') is not None
        brand_theme.brand_theme.cache_clear()

        setup = on_client.get("/docs/agent-setup")
        assert setup.status_code == 200 and "/claim" not in setup.text
        first_panel = BeautifulSoup(setup.text, "html.parser").select_one("section.agent-setup > div.panel")
        assert first_panel is not None and first_panel.get("id") == "one-command-key"
        panel_text = first_panel.get_text()
        assert AGENT_SIGNUP_COMMAND in panel_text
        assert "Without Node" in panel_text
        assert "openssl" not in panel_text
        assert first_panel.select_one('a[href="/auth.md"]') is not None
        assert first_panel.select_one('a[href="/console/api-keys"]') is not None

    # /auth.md uses the configured domain in both shell blocks.
    custom_settings = Settings(
        environment="test",
        storage_backend="memory",
        agent_login_public=True,
        trusted_domain="custom.example.test",
    )
    with TestClient(create_app(custom_settings, init_observability=False)) as custom_client:
        custom_md = custom_client.get("/auth.md").text
        custom_blocks = re.findall(r"```bash\n(.*?)\n```", custom_md, re.DOTALL)
        assert len(custom_blocks) == 2
        assert "https://custom.example.test/auth/agent?" in custom_blocks[0]
        assert "https://custom.example.test/v1/auth/keys" in custom_blocks[1]
        assert "https://trustedrouter.com" not in custom_blocks[0]
        assert "https://trustedrouter.com" not in custom_blocks[1]


# 7. Real HTTP test server verification of the exact openssl + curl blocks from /auth.md


def test_documented_openssl_curl_shell_example_against_real_test_server(tmp_path: Path) -> None:
    app = create_app(
        Settings(environment="test", storage_backend="memory", agent_login_public=True),
        init_observability=False,
    )
    # Grab the exact two bash blocks from /auth.md and the .env loader from /llms.txt.
    with TestClient(app) as tc:
        md = tc.get("/auth.md").text
        llms = tc.get("/llms.txt").text
    blocks = re.findall(r"```bash\n(.*?)\n```", md, re.DOTALL)
    assert len(blocks) == 2
    assert (
        md.index(blocks[0])
        < md.index("Show the link to your user. After they approve:")
        < md.index(blocks[1])
    )
    start_snippet, finish_snippet = blocks

    loader_match = re.search(r"`(export TRUSTEDROUTER_API_KEY=[^`]+)`", llms)
    assert loader_match is not None
    loader_cmd = loader_match.group(1)

    # Bind an ephemeral localhost port and serve the real FastAPI app with uvicorn.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(16)

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{port}"
    base_env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}
    }
    base_env["NO_PROXY"] = "127.0.0.1,localhost"
    shells = [sh for sh in ("/bin/sh", "/bin/bash", "/bin/zsh") if Path(sh).is_file()]
    assert "/bin/sh" in shells
    try:
        until(lambda: server.started or not thread.is_alive(), "the server never started")
        assert server.started

        start_cmd = start_snippet.replace("https://trustedrouter.com", origin)
        finish_cmd = finish_snippet.replace("https://trustedrouter.com", origin)
        session_raw, _, _ = _session_for("shelluser@example.test")

        for idx, shell_path in enumerate(shells):
            home_dir = tmp_path / f"home_{idx}"
            work = tmp_path / f"work_{idx}"
            home_dir.mkdir()
            work.mkdir()
            shell_env = {**base_env, "HOME": str(home_dir)}
            # On the second shell, seed .env without a trailing newline to prove it stays intact.
            preseed_no_newline = idx == 1
            if preseed_no_newline:
                (work / ".env").write_text("EXISTING_VAR=keep-me", encoding="utf-8")

            # Step 1: run start block -> prints /auth/agent link and writes this project's verifier file (0600).
            step1 = subprocess.run(  # noqa: S603
                [shell_path, "-c", start_cmd],
                cwd=work,
                env=shell_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert step1.returncode == 0, (shell_path, step1.stderr)
            printed_url = step1.stdout.strip()
            assert printed_url.startswith(f"{origin}/auth/agent?code_challenge=")
            [verifier_file] = home_dir.glob(".trustedrouter-login-*")
            assert stat.S_IMODE(verifier_file.stat().st_mode) == 0o600
            verifier = verifier_file.read_text(encoding="utf-8").strip()
            assert verifier not in step1.stdout and verifier not in step1.stderr

            # Another project does not disturb this one, and a link in place of its file is not followed.
            other = tmp_path / f"other_{idx}"
            other.mkdir()
            subprocess.run([shell_path, "-c", start_cmd], cwd=other, env=shell_env, capture_output=True, check=True)  # noqa: S603
            [other_file] = [path for path in home_dir.glob(".trustedrouter-login-*") if path != verifier_file]
            (other / "notes").write_text("keep", encoding="utf-8")
            for umask in ("000", "777"):
                other_file.unlink()
                other_file.symlink_to(other / "notes")
                renewed = subprocess.run([shell_path, "-c", f"umask {umask}; set -C\n{start_cmd}"], cwd=other, env=shell_env, capture_output=True, text=True, check=True)  # noqa: S603
                assert (other / "notes").read_text(encoding="utf-8") == "keep"
                assert stat.S_IMODE(other_file.lstat().st_mode) == 0o600
                assert _pkce_challenge(other_file.read_text(encoding="utf-8").strip()) in renewed.stdout
            assert verifier_file.read_text(encoding="utf-8").strip() == verifier

            # Step 2 before approval: names the answer, keeps verifier, does not add key.
            step2_before = subprocess.run(  # noqa: S603
                [shell_path, "-c", f"set -C\n{finish_cmd}"],
                cwd=work,
                env=shell_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert step2_before.returncode == 1, (shell_path, step2_before.stderr)
            assert step2_before.stderr == "", (shell_path, step2_before.stderr)
            assert step2_before.stdout == "No key yet: HTTP 202 (202: no approval is waiting)\n"
            assert verifier_file.is_file()
            if preseed_no_newline:
                assert (work / ".env").read_text(encoding="utf-8") == "EXISTING_VAR=keep-me"
            else:
                assert (work / ".env").read_text(encoding="utf-8") == ""

            # Without a place for the verifier there is no link to show.
            no_home = subprocess.run([shell_path, "-c", start_cmd], cwd=work, env={**shell_env, "HOME": str(work / "missing")}, capture_output=True, text=True, check=False)  # noqa: S603
            assert no_home.returncode != 0 and no_home.stdout == ""
            verifier_file.rename(work / "kept")
            verifier_file.mkdir()
            blocked_start = subprocess.run([shell_path, "-c", start_cmd], cwd=work, env=shell_env, capture_output=True, text=True, check=False)  # noqa: S603
            assert blocked_start.returncode != 0 and blocked_start.stdout == ""
            verifier_file.rmdir()
            (work / "kept").rename(verifier_file)
            no_digest = 'openssl() { [ "$1" != dgst ] && command openssl "$@"; }\n' + start_cmd
            failed = subprocess.run([shell_path, "-c", no_digest], cwd=work, env=shell_env, capture_output=True, text=True, check=False)  # noqa: S603
            assert failed.returncode != 0 and failed.stdout == ""

            assert verifier_file.read_text(encoding="utf-8").strip() == verifier

            # User signs in and approves the exact printed link over real HTTP.
            with httpx.Client(cookies={"tr_session": session_raw}, trust_env=False) as http:
                consent = http.get(printed_url)
                assert consent.status_code == 200, consent.text
                approve = http.post(
                    f"{origin}/auth/approve",
                    data={
                        "consent": _hidden_input(consent.text, "consent"),
                        "csrf_token": _hidden_input(consent.text, "csrf_token"),
                        "limit": "0.03",
                        },
                    follow_redirects=False,
                )
                assert approve.status_code == 302

            # Where .env cannot keep the key, the approval is not used up.
            blocked_cmd = "answer='{\"key\":\"sk-tr-old\"}'\n" + finish_cmd.replace("$(pwd | cksum", f"$(echo '{work.resolve()}' | cksum")
            # root may write a read-only file, so for root there is no such case
            for kind in ("folder", "device", "read-only") if os.geteuid() else ("folder", "device"):
                blocked = tmp_path / f"{kind}_{idx}"
                blocked.mkdir()
                if kind == "folder":
                    (blocked / ".env").mkdir()
                elif kind == "device":
                    (blocked / ".env").symlink_to("/dev/null")
                else:
                    (blocked / ".env").touch(mode=0o400)
                refused = subprocess.run([shell_path, "-c", blocked_cmd], cwd=blocked, env=shell_env, capture_output=True, text=True, check=False)  # noqa: S603
                assert refused.returncode == 1, kind
                assert refused.stdout == ("" if kind == "read-only" else ".env is not a regular file\n"), kind
            assert verifier_file.is_file()

            # Step 2 after approval: writes .env, removes verifier, prints ZERO key material.
            step2_after = subprocess.run(  # noqa: S603
                [shell_path, "-c", f"set -C\n{finish_cmd}"],
                cwd=work,
                env=shell_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert step2_after.returncode == 0, (shell_path, step2_after.stderr)
            assert "The key is in .env" in step2_after.stdout
            assert not verifier_file.exists()
            env_file = work / ".env"
            assert env_file.is_file()
            if not preseed_no_newline:
                assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
            env_lines = [ln for ln in env_file.read_text(encoding="utf-8").splitlines() if ln]
            if preseed_no_newline:
                assert env_lines[0] == "EXISTING_VAR=keep-me"
            key_lines = [ln for ln in env_lines if ln.startswith("TRUSTEDROUTER_API_KEY=")]
            assert len(key_lines) == 1
            minted_key = key_lines[0].split("=", 1)[1]
            assert minted_key.startswith("sk-tr-v1-")
            assert minted_key not in step2_after.stdout
            assert minted_key not in step2_after.stderr
            assert "sk-tr-" not in step2_after.stdout
            assert "sk-tr-" not in step2_after.stderr

            # The /llms.txt loader command loads ONLY TRUSTEDROUTER_API_KEY without printing it.
            loaded = subprocess.run(  # noqa: S603
                [
                    shell_path,
                    "-c",
                    f'{loader_cmd} && test "$TRUSTEDROUTER_API_KEY" = "{minted_key}" && test -z "${{EXISTING_VAR:-}}"',
                ],
                cwd=work,
                env=shell_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert loaded.returncode == 0, (shell_path, loaded.stderr)
            assert loaded.stdout == "" and loaded.stderr == ""

            # The command line program uses .env.local where there is one: the same line reads it.
            local_only = work / "local-only"
            local_only.mkdir()
            for others in (None, "OTHER=1", "TRUSTEDROUTER_API_KEY=older\nOTHER=1"):
                (local_only / ".env.local").write_text("TRUSTEDROUTER_API_KEY=sk-local\n", encoding="utf-8")
                if others is not None:
                    (local_only / ".env").write_text(others, encoding="utf-8")
                from_local = subprocess.run(  # noqa: S603
                    [shell_path, "-c", f'{loader_cmd} && test "$TRUSTEDROUTER_API_KEY" = sk-local'],
                    cwd=local_only, env=shell_env, capture_output=True, text=True, check=False,
                )
                assert (from_local.returncode, from_local.stdout, from_local.stderr) == (0, "", ""), (shell_path, others)

            # The minted key from .env actually authenticates against the real server.
            with httpx.Client(trust_env=False) as http:
                key_info = http.get(f"{origin}/v1/key", headers=_bearer(minted_key))
                assert key_info.status_code == 200, key_info.text
    finally:
        server.should_exit = True
        thread.join(timeout=HANG)
        sock.close()
