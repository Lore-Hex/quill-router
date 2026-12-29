from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

PATHS = (
    "/claude-vs-chatgpt",
    "/gpt-vs-gemini",
    "/gemini-vs-claude",
    "/best-llm-for-coding",
    "/coding-agent-api-keys",
)


@pytest.mark.parametrize("path", PATHS)
def test_comparison_guide_is_indexable_and_connected(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    html = response.text
    assert f'<link rel="canonical" href="https://trustedrouter.com{path}">' in html
    assert len(re.findall(r"<h1\b", html)) == 1
    assert 'content="noindex' not in html
    assert 'data-action="open-signin"' in html
    assert "Wallet-only signups" in html
    for related in PATHS:
        assert f'href="{related}"' in html
    graphs = re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S)
    nodes = [node for graph in graphs for node in json.loads(graph).get("@graph", [])]
    assert any(node.get("@type") == "FAQPage" for node in nodes)


def test_guides_have_sitemap_entries_and_inbound_links(client: TestClient) -> None:
    sitemap = client.get("/sitemap-core.xml").text
    hub = client.get("/compare/models").text
    for path in PATHS:
        assert sitemap.count(f"<loc>https://trustedrouter.com{path}</loc>") == 1
        assert f'href="{path}"' in hub
    for path in ("/docs", "/docs/agent-setup"):
        html = client.get(path).text
        for related in ("/coding-agent-api-keys",):
            assert f'href="{related}"' in html


def test_guide_internal_links_resolve(client: TestClient) -> None:
    # Check article and related-guide destinations, excluding global account controls.
    targets: set[str] = set()
    for path in PATHS:
        html = client.get(path).text
        article = html.split('<article class="content-document">', 1)[1].split("</article>", 1)[0]
        targets.update(urlsplit(link).path for link in re.findall(r'href="(/[^\"]*)"', article))
    for target in sorted(targets):
        assert client.get(target, follow_redirects=True).status_code == 200, target


def test_client_examples_keep_protocols_and_secrets_separate(client: TestClient) -> None:
    keys = client.get("/coding-agent-api-keys").text
    assert 'wire_api = "responses"' in keys
    assert 'env_key = "TRUSTEDROUTER_API_KEY"' in keys
    # Codex offers its hosted web search tool by default, which the gateway refuses. The key is
    # top level, so it has to come before the first table.
    config = keys.split('model_provider = "trustedrouter"', 1)[1]
    assert 'web_search = "disabled"' in config.split("[model_providers.trustedrouter]", 1)[0]
    assert "Tab completion" in keys
