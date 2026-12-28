from dataclasses import replace

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.catalog import MODELS
from trusted_router.dashboard import _cheapest_priced_route, _summary_batch_price


@pytest.mark.parametrize("slug", [
    "embeddings", "model-license", "offline", "ollama-or-llama-cpp", "quantization", "tool-use",
])
def test_blog_successor_only_for_published_notes(client: TestClient, slug: str) -> None:
    tail = f"local-llm-{slug}?src=a%20b&src=c"
    for method in ("GET", "HEAD"):
        response = client.request(method, "/blog/" + tail, follow_redirects=False)
        assert response.status_code == 301
        assert response.headers["location"] == "/notes/" + tail
    assert client.get("/blog/local-llm-made-up", follow_redirects=False).status_code == 404


def test_archive_and_alias_redirect(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    old = "anthropic/claude-haiku-4.5-20251001-aws"
    monkeypatch.delitem(MODELS, old, raising=False)
    url = f"/compare/models/{old}/vs/deepseek/deepseek-v4.1-flash-1017"
    page = client.get(url)
    assert page.status_code == 200
    assert "2026-12-15" in page.text and "atlas-cloud" in page.text
    assert 'content="noindex,follow"' in page.text
    assert client.get(f"/compare/models/{old}/vs/missing/unknown").status_code == 404
    response = client.get("/compare/models/lightning-ai/glm-5.3-flash/vs/z-ai/glm-5.3-flash?x=1",
                          follow_redirects=False)
    assert response.headers["location"] == "/models/z-ai/glm-5.3-flash?x=1"


def test_summary_volume_uses_one_route() -> None:
    route = _cheapest_priced_route(MODELS["z-ai/glm-5.4"])
    assert route
    assert _summary_batch_price(replace(
        route, prompt_price_microdollars_per_million_tokens=500_000,
        completion_price_microdollars_per_million_tokens=3_000_000,
    )) == "$2.50"


@pytest.mark.parametrize(("path", "marker"), [
    ("/compare/models/deepseek/deepseek-v4.1-flash-1214/vs/z-ai/glm-5.4", "1,000 summaries"),
    ("/compare/models/inclusionai/ling-3.2-flash/vs/moonshotai/kimi-k3", "/models/moonshotai/kimi-k3-2-flash"),
    ("/providers/byteplus", "1,000 summaries"),
    ("/docs/freefall", "sample screenshot"),
    ("/abliterated-deepseek", "Check your first DeepSeek response"),
    ("/uncensored-ai-models", "Match the exact release"),
])
def test_search_pages_link_to_measurements(client: TestClient, path: str, marker: str) -> None:
    page = client.get(path)
    assert page.status_code == 200
    main = BeautifulSoup(page.text, "html.parser").select_one("main")
    assert main and marker in str(main)
    assert main.select_one('a[href^="/leaderboard/ultrafast"]')


@pytest.mark.parametrize(("source", "target"), [
    ("/providers/vercel-ai-gateway", "/compare/vercel-ai-gateway"),
    ("/models/thedrummer/unslopnemo-12b-v4.1", "/models/thedrummer/unslopnemo-12b"),
    ("/models/zai-org/glm-4.7-flash", "/models/z-ai/glm-4.7-flash"),
])
def test_missing_listing_redirects_to_specific_successor(
    client: TestClient, source: str, target: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(MODELS, source.removeprefix("/models/"), raising=False)
    response = client.get(source + "?ref=test", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == target + "?ref=test"
    assert client.get(target, follow_redirects=False).status_code == 200
