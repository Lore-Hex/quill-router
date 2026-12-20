"""The OpenRouter migration guide must say that model IDs need checking, and how."""

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.catalog import MODELS
from trusted_router.model_aliases import canonical_router_model_id

EXAMPLES = (
    "black-forest-labs/flux-2-pro",
    "voyage/voyage-4",
    "google/gemini-3.1-flash-lite",
    "trustedrouter/auto",
)


def test_guide_explains_id_differences_and_the_lookup(client: TestClient) -> None:
    response = client.get("/docs/migrate-from-openrouter")
    assert response.status_code == 200
    section, = BeautifulSoup(response.text, "html.parser").select("section#model-ids")
    text = section.get_text(" ", strip=True)
    assert "Not every OpenRouter ID exists here" in text
    assert "It needs no API key." in text
    for example in EXAMPLES:
        assert example in text
    code = section.select_one("pre").get_text()
    assert "https://api.trustedrouter.com/v1/models" in code
    assert "select(.id == $id or" in code
    assert "(.trustedrouter.aliases // []) | index($id)" in code
    assert section.select_one('a[href="/models"]')


@pytest.mark.parametrize("alias", ["deepseek/deepseek-chat", "qwen/qwen3-coder"])
def test_alias_examples_resolve_and_are_listed_as_aliases(client: TestClient, alias: str) -> None:
    section, = BeautifulSoup(client.get("/docs/migrate-from-openrouter").text, "html.parser").select("section#model-ids")
    assert alias in section.get_text(" ", strip=True)
    canonical = canonical_router_model_id(alias)
    assert canonical != alias and canonical in MODELS
    response = client.get("/v1/models")
    assert response.status_code == 200
    rows = {row["id"]: row for row in response.json()["data"]}
    assert alias not in rows
    assert alias in rows[canonical]["trustedrouter"]["aliases"]


@pytest.mark.parametrize("model_id", EXAMPLES)
def test_example_ids_exist_in_the_catalog(model_id: str) -> None:
    assert model_id in MODELS


@pytest.mark.parametrize("path", ["/llms.txt", "/llms-full.txt", "/docs/llms.txt", "/docs/llms-full.txt"])
def test_agent_indexes_point_at_the_id_section(client: TestClient, path: str) -> None:
    text = client.get(path).text
    assert "/docs/migrate-from-openrouter#model-ids" in text
    assert "some differ in punctuation, author prefix or version suffix" in text
