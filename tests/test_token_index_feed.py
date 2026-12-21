from __future__ import annotations

from datetime import date, timedelta

import pytest
from bs4 import BeautifulSoup

from trusted_router import token_index_feed as feed
from trusted_router.content.token_index import AS_OF_ISO, QUOTES
from trusted_router.storage import InMemoryStore

BACKLINK = "https://nytokenexchange.com/index"


def rpc(client, method, params=None, **extra):
    return client.post(
        "/mcp/index", json={"jsonrpc": "2.0", "id": 0, "method": method, "params": params or {}, **extra}
    )


def call(client, name, arguments=None):
    response = rpc(client, "tools/call", {"name": name, "arguments": arguments or {}})
    assert response.status_code == 200
    return response.json()["result"]


def test_latest_matches_the_published_page_and_links_back(client):
    response = client.get("/index/latest.json")
    assert response.status_code == 200
    data = response.json()
    assert {row["series"]: (row["value"], row["change_7d_percent"]) for row in data["series"]} == {
        code: (quote["value"], quote["change_7d"]) for code, quote in QUOTES.items()
    }
    assert data["as_of"] == AS_OF_ISO
    assert data["attribution"]["url"] == BACKLINK
    assert "Not for trading" in data["notice"]
    assert response.headers["access-control-allow-origin"] == "*"
    assert response.headers["cache-control"] == "public, max-age=300, s-maxage=3600"


@pytest.mark.parametrize("series", ["ALL", "AAA", "A", "B", "C"])
def test_history_ends_at_the_latest_level(client, series):
    data = client.get("/index/history.json", params={"series": series}).json()
    assert data["closes"][-1]["date"] == AS_OF_ISO
    assert round(data["closes"][-1]["value"]) == QUOTES[series]["value"]
    days = [row["date"] for row in data["closes"]]
    assert days == sorted(set(days)) and days[0] >= data["first_available"] == "2025-10-01"


def test_history_range_is_inclusive_and_matches_the_chart_file(client):
    data = client.get("/index/history.json?series=B&start=2026-01-10&end=2026-01-12").json()
    chart = client.get("/static/token-index/series.json").json()
    offset = (date(2026, 1, 10) - date.fromisoformat(chart["start"])).days
    assert [row["date"] for row in data["closes"]] == ["2026-01-10", "2026-01-11", "2026-01-12"]
    assert [row["value"] for row in data["closes"]] == chart["series"]["B"][offset : offset + 3]


def test_history_rejects_bad_input(client):
    assert client.get("/index/history.json?start=2026-02-01&end=2026-01-01").status_code == 400
    for query in ("series=D", "start=yesterday"):
        response = client.get(f"/index/history.json?{query}")
        assert response.status_code == 400
        assert response.headers["access-control-allow-origin"] == "*"


@pytest.mark.parametrize("path", ["/index/latest.json", "/index/history.json"])
def test_feed_sets_no_cookie_so_the_cdn_can_cache_it(client, path):
    client.cookies.clear()
    response = client.get(path, headers={"user-agent": "Mozilla/5.0"})
    assert response.status_code == 200
    assert "set-cookie" not in response.headers
    assert client.head(path).status_code == 200


def test_days_without_a_value_are_left_out(client, monkeypatch):
    published = {"start": "2026-01-01", "series": {"C": [None, 20.5, None, 22]}}
    monkeypatch.setattr(feed, "_published", lambda: published)
    data = client.get("/index/history.json?series=C").json()
    assert data["first_available"] == "2026-01-02"
    assert [row["date"] for row in data["closes"]] == ["2026-01-02", "2026-01-04"]


def test_a_missed_refresh_is_flagged(client, monkeypatch):
    as_of = date.fromisoformat(AS_OF_ISO)
    monkeypatch.setattr(feed, "_today", lambda: as_of + timedelta(days=3))
    assert client.get("/index/latest.json").json()["stale"] is False
    monkeypatch.setattr(feed, "_today", lambda: as_of + timedelta(days=4))
    assert client.get("/index/latest.json").json()["stale"] is True


def test_mcp_needs_no_key_and_never_reads_accounts(client, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("the public index MCP attempted credential storage")

    monkeypatch.setattr(InMemoryStore, "api_key_auth_context", forbidden)
    assert rpc(client, "initialize").json()["result"]["serverInfo"]["name"] == "nyte-token-index"
    tools = rpc(client, "tools/list").json()["result"]["tools"]
    assert {tool["name"] for tool in tools} == {"get_token_index", "get_token_index_history"}
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["inputSchema"]["additionalProperties"] is False


def test_mcp_tools_return_the_same_data_as_the_json(client):
    assert call(client, "get_token_index")["structuredContent"] == client.get("/index/latest.json").json()
    arguments = {"series": "AAA", "start": "2026-12-01"}
    assert (
        call(client, "get_token_index_history", arguments)["structuredContent"]
        == client.get("/index/history.json", params=arguments).json()
    )


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("get_token_index", {"secret-sentinel": 1}),
        ("get_token_index_history", {"series": "secret-sentinel"}),
        ("get_token_index_history", {"start": "secret-sentinel"}),
        ("get_token_index_history", {"start": "2026-02-01", "end": "2026-01-01"}),
        ("chat-send", {}),
    ],
)
def test_mcp_rejects_bad_calls_without_echo(client, name, arguments):
    result = call(client, name, arguments)
    assert result["isError"] is True
    assert "secret-sentinel" not in result["content"][0]["text"]


def test_mcp_protocol_errors(client):
    for arguments in ([], "", 0, False):
        params = {"name": "get_token_index", "arguments": arguments}
        assert rpc(client, "tools/call", params).json()["result"]["isError"] is True
    assert client.post("/mcp/index", content=b"{").status_code == 400
    assert client.post("/mcp/index", content=b"[" * 10_000).status_code == 400
    assert client.post("/mcp/index", content=b"x" * 20_000).status_code == 413
    assert client.post("/mcp/index", json=[]).json()["error"]["code"] == -32600
    assert rpc(client, "resources/list").json()["error"]["code"] == -32601
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert client.post("/mcp/index", json=note).status_code == 202


def test_setup_page_shows_the_endpoints_and_the_credit_link(client):
    response = client.get("/docs/token-index")
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    text = page.get_text(" ", strip=True)
    for path in ("/mcp/index", "/index/latest.json", "/index/history.json"):
        assert f"https://trustedrouter.com{path}" in text
    assert page.find("a", href=BACKLINK) is not None
    assert "not for trading" in text.lower()
    assert "/docs/token-index" in client.get("/llms.txt").text


@pytest.mark.parametrize(
    "requested,answered",
    [("2025-03-26", "2025-03-26"), ("1999-01-01", "2025-06-18"), ({}, "2025-06-18"), (None, "2025-06-18")],
)
def test_mcp_answers_in_a_version_the_client_knows(client, requested, answered):
    result = rpc(client, "initialize", {"protocolVersion": requested}).json()["result"]
    assert result["protocolVersion"] == answered


def test_browser_mcp_clients_can_connect(client):
    preflight = client.options("/mcp/index")
    assert preflight.status_code == 204
    assert "mcp-protocol-version" in preflight.headers["access-control-allow-headers"]
    assert rpc(client, "ping").headers["access-control-allow-origin"] == "*"
