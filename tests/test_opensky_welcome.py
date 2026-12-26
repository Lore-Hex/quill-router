"""Opensky's tagged link gets its own welcome page; everyone else keeps the usual one."""

from __future__ import annotations

import datetime as dt

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.acquisition import (
    ATTRIBUTION_COOKIE_NAME,
    AttributionContext,
    decode_attribution_cookie,
    encode_attribution_cookie,
)
from trusted_router.routes.console import welcome
from trusted_router.storage import STORE

KEY = "sk-tr-test-only"


def _open_welcome(client: TestClient, monkeypatch, source: str, available: int = 30_000) -> BeautifulSoup:
    user = STORE.ensure_user("opensky@example.test")
    token, _ = STORE.create_auth_session(
        user_id=user.id, provider="google", label="opensky", ttl_seconds=3600, state="active"
    )
    now = dt.datetime.now(dt.UTC).isoformat()
    touch = {"utm_source": source, "utm_medium": "app", "landing_path": "/console/api-keys", "captured_at": now}
    client.cookies.set("tr_session", token)
    client.cookies.set("tr_pending_reveal", KEY)
    client.cookies.set(
        ATTRIBUTION_COOKIE_NAME,
        encode_attribution_cookie(AttributionContext("a" * 32, touch, touch, now), client.app.state.settings),
    )
    monkeypatch.setattr(
        welcome, "live_credit_summary", lambda _: {"total_credits": available, "available": available}
    )
    response = client.get("/console/welcome?first=1")
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


def test_opensky_visitors_get_the_key_the_steps_and_a_five_dollar_link(client, monkeypatch) -> None:
    page = _open_welcome(client, monkeypatch, "opensky")
    assert page.select_one("[data-opensky-welcome]")
    assert page.select_one("code#welcome-api-key").get_text(strip=True) == KEY
    assert page.select_one('button[data-copy-secret="welcome-api-key"]')
    credit = page.select_one("[data-opensky-credit]")
    assert credit.select_one('a[href="/console/credits?amount=5"]')
    assert "about 39 requests" in credit.get_text()
    assert "about 6,500" in credit.get_text()


def test_the_apps_link_carries_its_source_through_the_sign_in_redirect(client) -> None:
    client.get("/console/api-keys?utm_source=opensky&utm_medium=app", follow_redirects=True)
    context = decode_attribution_cookie(
        client.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings
    )
    assert context is not None
    assert context.last_touch["utm_source"] == "opensky"
    assert context.first_touch["landing_path"] == "/console/api-keys"


def test_an_empty_balance_is_not_described_as_covering_requests(client, monkeypatch) -> None:
    page = _open_welcome(client, monkeypatch, "opensky", available=0)
    assert "Your balance covers" not in page.get_text()
    assert page.select_one('a[href="/console/credits?amount=5"]')


@pytest.mark.parametrize("source", ["direct", "github", "opensky.example"])
def test_other_visitors_keep_the_usual_page(client, monkeypatch, source) -> None:
    page = _open_welcome(client, monkeypatch, source)
    assert not page.select_one("[data-opensky-welcome]")
    assert page.select_one("[data-first-call-flow]")


@pytest.mark.parametrize(
    ("microdollars", "expected"), [(-5, 0), (0, 0), (30_000, 39), (5_000_000, 6_500), (100_000, 130)]
)
def test_request_estimate_rounds_down(microdollars, expected) -> None:
    assert welcome.opensky_requests(microdollars) == expected
