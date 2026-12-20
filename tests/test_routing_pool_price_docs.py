"""Docs must say how to read a routing pool's prices and the -1 marker."""

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.catalog import VARIABLE_PRICE, VARIABLE_PRICE_META_MODEL_IDS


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
    rows = {row["id"]: row for row in client.get("/v1/models").json()["data"]}
    auto = rows["trustedrouter/auto"]["pricing"]
    assert float(auto["prompt_max"]) > float(auto["prompt"]) > 0
    assert float(auto["completion_max"]) > float(auto["completion"]) > 0
    assert not any("cache" in key for key in auto)
    for model_id in VARIABLE_PRICE_META_MODEL_IDS:
        pricing = rows[model_id]["pricing"]
        assert pricing["prompt"] == pricing["completion"] == VARIABLE_PRICE
