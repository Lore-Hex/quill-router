import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.fixture_routes import serve_on_fixture_route
from trusted_router.catalog_aliases import model_search_aliases


def test_model_search_aliases_ignore_provider_name() -> None:
    assert not model_search_aliases("abliterate/stock", "abliterate/stock")
    assert "abliterated" in model_search_aliases("example/model", "Example Uncensored")


def test_abliterated_model_discovery(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    model_id = "qwen/fixture-abliterated"
    serve_on_fixture_route(monkeypatch, model_id, "deepinfra", author="alibaba")
    catalog = BeautifulSoup(client.get("/models").text, "html.parser")
    card = catalog.select_one(f'[data-model-id="{model_id}"]')
    assert card and "uncensored" in str(card["data-search-text"])
    picker = client.get("/v1/models/picker").json()["data"]
    assert "uncensored" in next(row for row in picker if row["id"] == model_id)["search_aliases"]
    detail = BeautifulSoup(client.get(f"/models/{model_id}").text, "html.parser")
    description = detail.select_one('meta[name="description"]')
    assert description and "uncensored" in str(description["content"]).lower()
    assert detail.select_one('.md-hero a[href="/uncensored-ai-models"]')
