"""Docs must say how to read routing pool and orchestration rows in the catalog."""

from html.parser import HTMLParser

import pytest
from bs4 import BeautifulSoup
from fastapi import HTTPException
from fastapi.testclient import TestClient

from trusted_router import routing
from trusted_router.catalog import VARIABLE_PRICE, VARIABLE_PRICE_META_MODEL_IDS
from trusted_router.config import Settings

VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)


class _SectionBalance(HTMLParser):
    """Every block element must close in order; svg internals self-close."""

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        pass

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID_TAGS:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"</{tag}> at {self.getpos()} closes {self.stack[-1:]}")
        else:
            self.stack.pop()


def test_capabilities_section_explains_pool_prices(client: TestClient) -> None:
    response = client.get("/docs")
    assert response.status_code == 200
    note, = BeautifulSoup(response.text, "html.parser").select("#model-capabilities #routing-pool-prices")
    codes = {code.get_text() for code in note.select("code")}
    assert {"pricing.prompt", "pricing.completion", "pricing.prompt_max", "pricing.completion_max"} <= codes
    assert VARIABLE_PRICE in codes
    assert VARIABLE_PRICE_META_MODEL_IDS <= codes
    text = note.get_text(" ", strip=True)
    assert "estimate a pool's worst-case cost from the _max fields" in text
    assert "It is not a negative or free price" in text


def test_catalog_still_publishes_what_the_note_describes(client: TestClient) -> None:
    response = client.get("/v1/models")
    assert response.status_code == 200
    rows = {row["id"]: row for row in response.json()["data"]}
    pools = {
        model_id: row["pricing"]
        for model_id, row in rows.items()
        if "prompt_max" in row["pricing"] and model_id not in VARIABLE_PRICE_META_MODEL_IDS
    }
    assert {"trustedrouter/auto", "trustedrouter/cheap", "trustedrouter/zdr"} <= set(pools)
    for model_id, pricing in pools.items():
        assert float(pricing["prompt_max"]) >= float(pricing["prompt"]), model_id
        assert float(pricing["completion_max"]) >= float(pricing["completion"]), model_id
        assert not any("cache" in key for key in pricing), model_id
    auto = pools["trustedrouter/auto"]
    assert float(auto["prompt_max"]) > float(auto["prompt"]) > 0
    for model_id in VARIABLE_PRICE_META_MODEL_IDS:
        pricing = rows[model_id]["pricing"]
        assert pricing["prompt"] == pricing["completion"] == VARIABLE_PRICE


def test_docs_tags_balance_around_the_notes(client: TestClient) -> None:
    html = client.get("/docs").text
    parser = _SectionBalance()
    parser.feed(html)
    assert parser.errors == []
    assert parser.stack == []
    soup = BeautifulSoup(html, "html.parser")
    assert not soup.select("#model-capabilities #embeddings")


def test_empty_pool_note_is_scoped_to_pool_rows(client: TestClient) -> None:
    soup = BeautifulSoup(client.get("/docs").text, "html.parser")
    note, = soup.select("#model-capabilities #empty-routing-pools")
    text = note.get_text(" ", strip=True)
    assert "ends in _pool is a routing pool" in text
    assert "Skip that row and check again" in text
    assert "Do not apply this rule to other route kinds" in text
    rows = client.get("/v1/models").json()["data"]
    pools = {r["id"] for r in rows if r["trustedrouter"]["route_kind"].endswith("_pool")}
    assert {"trustedrouter/auto", "trustedrouter/free", "trustedrouter/zdr"} <= pools
    # The two counterexamples the note gives.
    synth = next(r for r in rows if r["id"] == "trustedrouter/synth")["trustedrouter"]
    assert synth["route_kind"] == "fusion_panel" and synth["auto_candidates"] == []
    ordinary = [r for r in rows if not r["id"].startswith("trustedrouter/") and r["trustedrouter"]["route_kind"] == "model"]
    assert ordinary and not any("auto_candidates" in r["trustedrouter"] for r in ordinary)


def test_empty_pool_request_fails_as_the_note_says(
    client: TestClient, test_settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    soup = BeautifulSoup(client.get("/docs").text, "html.parser")
    codes = {code.get_text() for code in soup.select("#empty-routing-pools code")}
    monkeypatch.setattr(routing, "meta_candidate_models", lambda model_id: [])
    for model_id in ("trustedrouter/free", "trustedrouter/cheap", "trustedrouter/zdr", "trustedrouter/eu"):
        with pytest.raises(HTTPException) as caught:
            routing.chat_route_endpoint_candidates({"model": model_id}, test_settings)
        assert caught.value.status_code == 400
        assert caught.value.detail["error"]["message"] in codes


def test_orchestration_note_matches_required_configuration(client: TestClient) -> None:
    soup = BeautifulSoup(client.get("/docs").text, "html.parser")
    note, = soup.select("#model-capabilities #orchestration-chat-support")
    text = note.get_text(" ", strip=True)
    assert "does not mean the model is unavailable" in text
    codes = {code.get_text() for code in note.select("code")}
    rows = {r["id"]: r["trustedrouter"] for r in client.get("/v1/models").json()["data"]}
    configured = {model_id for model_id, tr in rows.items() if "required_configuration" in tr}
    # Every row that needs configuration is named, and no other row is.
    assert configured == {code for code in codes if code.startswith("trustedrouter/")}
    assert all(rows[model_id]["supports_chat"] is False for model_id in configured)
    assert "controller_model" in rows["trustedrouter/subagent"]["required_configuration"]
    assert note.select("a[href]")
    for link in note.select("a[href]"):
        assert client.get(link["href"]).status_code == 200
