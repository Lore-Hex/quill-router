"""Setup guides for apps that reach TrustedRouter through their generic
OpenAI-compatible provider or a built-in one, plus Claude Desktop,
which reaches the Anthropic Messages API."""

from __future__ import annotations

import json

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.test_catalog_count_claims import invalid_rendered_claims
from trusted_router.dashboard import SETUP_GUIDE_PAGES

CHECKED_ON = {
    "/docs/term-llm": "2026-12-16",
    "/docs/freefall": "2026-12-16",
    "/docs/open-multi-agent": "2026-12-16",
    "/docs/capy": "2026-12-19",
    "/docs/paperclip": "2026-12-29",
    "/docs/herdr": "2026-12-29",
    "/docs/claude-desktop": "2026-12-20",
    "/docs/cline": "2026-12-29",
    "/docs/strix": "2026-12-29",
    "/docs/coder": "2026-12-29",
    "/docs/sonarqube": "2026-12-29",
    "/docs/omnara": "2026-12-31",
}
MESSAGES_PATHS = ("/docs/claude-desktop",)
OPENAI_COMPATIBLE_PATHS = tuple(path for path in CHECKED_ON if path not in MESSAGES_PATHS)
PATHS = tuple(CHECKED_ON)


@pytest.mark.parametrize("path", PATHS)
def test_recipe_guide_renders_and_is_discoverable(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert client.get(path + "/").status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    assert soup.find("link", rel="canonical")["href"] == f"https://trustedrouter.com{path}"
    assert len(soup.find_all("h1")) == 1
    assert soup.find("time", datetime=CHECKED_ON[path])
    assert not invalid_rendered_claims(response.text)
    assert f"<loc>https://trustedrouter.com{path}</loc>" in client.get("/sitemap-core.xml").text
    for index in ("/llms.txt", "/llms-full.txt", "/docs/llms.txt", "/docs/llms-full.txt"):
        assert path in client.get(index).text
    assert f'href="{path}"' in client.get("/docs/agent-setup").text
    graphs = [json.loads(script.string) for script in soup.select('script[type="application/ld+json"]')]
    faqs = [node for graph in graphs for node in graph["@graph"] if node["@type"] == "FAQPage"]
    assert faqs and len(faqs[0]["mainEntity"]) > 1


@pytest.mark.parametrize("path", PATHS)
def test_recipe_guide_names_only_live_models(client: TestClient, path: str) -> None:
    soup = BeautifulSoup(client.get(path).text, "html.parser")
    catalog = {model["id"] for model in client.get("/v1/models").json()["data"]}
    table_ids = [code.get_text() for code in soup.select(".content-document table code")]
    assert table_ids
    for model_id in table_ids:
        assert model_id in catalog
    assert "trustedrouter/free" not in soup.get_text()


@pytest.mark.parametrize("path", OPENAI_COMPATIBLE_PATHS)
def test_recipe_guide_uses_the_public_api_base_url(client: TestClient, path: str) -> None:
    text = BeautifulSoup(client.get(path).text, "html.parser").get_text()
    assert "https://api.trustedrouter.com/v1" in text
    assert "sk-tr-" not in text


def test_claude_desktop_guide_uses_the_messages_base_url(client: TestClient) -> None:
    response = client.get("/docs/claude-desktop")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    text = soup.get_text()
    for label in ("Configure Third-Party Inference", "Gateway base URL", "bearer", "Static API key"):
        assert label in text
    table_ids = [code.get_text() for code in soup.select(".content-document table code")]
    assert table_ids and all(model_id.startswith("anthropic/claude-") for model_id in table_ids)
    setup = BeautifulSoup(client.get("/docs/agent-setup").text, "html.parser")
    row = setup.find("a", href="/docs/claude-desktop").find_parent("tr")
    assert "https://api.trustedrouter.com" in row.get_text()
    assert "/v1" not in row.get_text()
    assert "https://api.trustedrouter.com" in text
    assert "https://api.trustedrouter.com/v1" not in text
    assert "sk-tr-" not in text


STAR_LINE = "If this guide helped, please star TrustedRouter on GitHub."


@pytest.mark.parametrize("page_key", sorted(SETUP_GUIDE_PAGES))
def test_setup_guide_ends_with_one_star_line(client: TestClient, page_key: str) -> None:
    response = client.get(f"/{page_key}")
    assert response.status_code == 200
    main = BeautifulSoup(response.text, "html.parser").find("main")
    last = main.find_all(recursive=False)[-1]
    assert last.get_text() == STAR_LINE
    assert last.a["href"] == "https://github.com/Lore-Hex/quill-router"
    assert main.get_text().count(STAR_LINE) == 1


def test_every_recipe_guide_is_a_setup_guide() -> None:
    assert {path.removeprefix("/") for path in PATHS} <= SETUP_GUIDE_PAGES


@pytest.mark.parametrize("path", ("/", "/docs", "/docs/byok", "/pricing"))
def test_other_pages_have_no_star_line(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert STAR_LINE not in BeautifulSoup(response.text, "html.parser").get_text()
