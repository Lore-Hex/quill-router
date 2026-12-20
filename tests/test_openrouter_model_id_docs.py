"""The OpenRouter migration guide must say that model IDs need checking, and how."""

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.catalog import MODELS

EXAMPLES = (
    "anthropic/claude-sonnet-5.5",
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
    assert 'select(.id == $id)' in code


@pytest.mark.parametrize("model_id", EXAMPLES)
def test_example_ids_exist_in_the_catalog(model_id: str) -> None:
    assert model_id in MODELS


@pytest.mark.parametrize("path", ["/llms.txt", "/llms-full.txt", "/docs/llms.txt", "/docs/llms-full.txt"])
def test_agent_indexes_point_at_the_id_section(client: TestClient, path: str) -> None:
    text = client.get(path).text
    assert "/docs/migrate-from-openrouter#model-ids" in text
    assert "some differ in punctuation, author prefix or version suffix" in text
