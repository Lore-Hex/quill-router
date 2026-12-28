"""Console Cmd+K search: the entries it offers and the data the layout embeds.

The dialog itself is the public site's (static/site-chrome.js); its browser
behaviour is covered by tests/browser/console-search.spec.js.
"""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route

from trusted_router.config import Settings
from trusted_router.console_search import console_search_payload
from trusted_router.main import create_app
from trusted_router.storage import STORE


def _hrefs(payload: dict, group: str) -> list[str]:
    return [entry["href"] for entry in payload["entries"] if entry["group"] == group]


def test_manager_gets_actions_and_keys_member_does_not() -> None:
    manager = console_search_payload(can_manage=True, pool_enabled=False)
    member = console_search_payload(can_manage=False, pool_enabled=False)
    assert "/console/api-keys#new-api-key" in _hrefs(manager, "Actions")
    assert manager["keys_url"] == "/v1/keys?limit=200&include_disabled=true"
    # The keys API refuses members, so their search asks for no keys.
    assert _hrefs(member, "Actions") == []
    assert member["keys_url"] is None
    assert _hrefs(member, "Console") == _hrefs(manager, "Console")


def test_pool_page_follows_the_sidebar_flag() -> None:
    assert "/console/pool" not in _hrefs(console_search_payload(can_manage=True, pool_enabled=False), "Console")
    assert "/console/pool" in _hrefs(console_search_payload(can_manage=True, pool_enabled=True), "Console")


def test_provider_mode_offers_no_workspace_pages() -> None:
    payload = console_search_payload(can_manage=True, pool_enabled=True, provider_mode=True)
    assert all(not href.startswith("/console/api-keys") for href in _hrefs(payload, "Console"))
    assert _hrefs(payload, "Actions") == []
    assert payload["keys_url"] is None


def test_every_entry_links_to_a_served_page() -> None:
    app = create_app(Settings(environment="local"), init_observability=False)
    patterns = [
        re.compile(route.path_regex.pattern)
        for route in app.routes
        if isinstance(route, Route) and route.methods and "GET" in route.methods
    ]
    # Pool pages register only with the exchange configured; the sidebar flag test covers them.
    payload = console_search_payload(can_manage=True, pool_enabled=False)
    assert len(_hrefs(payload, "Docs")) >= 20
    for entry in payload["entries"]:
        path = entry["href"].split("#")[0]
        assert any(pattern.match(path) for pattern in patterns), entry


@pytest.fixture
def signed_in(client: TestClient) -> tuple[TestClient, str]:
    user = STORE.ensure_user("console-search@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id, provider="test", label="t", ttl_seconds=3600,
        workspace_id=workspace.id, state="active",
    )
    client.cookies.set("tr_session", raw_session)
    _raw, key = STORE.create_api_key(workspace_id=workspace.id, name="e2ee transcription", creator_user_id=user.id)
    return client, key.hash


def _search_data(html: str) -> dict:
    match = re.search(r'<script id="site-chrome-data" type="application/json"[^>]*>(.*?)</script>', html, re.S)
    assert match, "search data missing"
    return json.loads(match.group(1))


def test_console_pages_embed_search_trigger_dialog_and_data(signed_in: tuple[TestClient, str]) -> None:
    client, key_hash = signed_in
    for path in ("/console/api-keys", "/console/settings"):
        html = client.get(path).text
        assert 'class="console-search" data-open-search' in html
        assert '<dialog id="model-search"' in html
        assert 'src="/static/site-chrome.js' in html
        assert 'href="/static/site-search.css' in html
        data = _search_data(html)
        assert data["search"]["keys_url"]
        assert any(entry["title"] == "Routing" for entry in data["search"]["entries"])
    # A key picked from search lands on its row.
    assert f'id="key-{key_hash}"' in client.get("/console/api-keys").text


def test_session_can_list_keys_for_search(signed_in: tuple[TestClient, str]) -> None:
    client, key_hash = signed_in
    response = client.get("/v1/keys?limit=200&include_disabled=true")
    assert response.status_code == 200
    rows = response.json()["data"]
    assert [(row["hash"], row["name"]) for row in rows] == [(key_hash, "e2ee transcription")]


def test_public_search_stays_models_only(client: TestClient) -> None:
    html = client.get("/pricing").text
    assert _search_data(html)["search"] is None
    assert 'href="/static/site-search.css' in html


def test_member_search_does_not_promise_key_results(client: TestClient) -> None:
    owner = STORE.ensure_user("search-owner@example.com", email="search-owner@example.com")
    workspace = STORE.list_workspaces_for_user(owner.id)[0]
    member = STORE.add_members(workspace.id, ["search-member@example.com"], role="member")[0]
    raw_session, _ = STORE.create_auth_session(
        user_id=member.user_id, provider="test", label="t", ttl_seconds=3600,
        workspace_id=workspace.id, state="active",
    )
    client.cookies.set("tr_session", raw_session)
    html = client.get("/console/settings").text
    assert _search_data(html)["search"]["keys_url"] is None
    assert 'aria-label="Search console, models and docs"' in html
    assert "API keys" not in re.sub(r'<script id="site-chrome-data".*?</script>', "", html, flags=re.S).split("<dialog")[1]
