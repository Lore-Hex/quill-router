from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router import dashboard

PATH = "/digitalocean-vs-openrouter"


def test_comparison_discovery(client: TestClient) -> None:
    response = client.get(PATH, follow_redirects=False)
    assert response.status_code == 200
    assert client.head(PATH).status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    assert page.select_one("h1").get_text().startswith("DigitalOcean vs OpenRouter")
    canonical = "https://trustedrouter.com" + PATH
    assert page.select_one('link[rel="canonical"]')["href"] == canonical
    assert f"<loc>{canonical}</loc>" in client.get("/sitemap-core.xml").text
    assert canonical in client.get("/llms.txt").text
    assert canonical in client.get("/docs/llms.txt").text
    for path in ("/openrouter-alternative", "/compare/openrouter", "/providers/digitalocean",
                 "/docs/migrate-from-openrouter", "/ultra-low-latency-llm-api", "/docs/provider-routing", "/pricing"):
        assert page.select_one(f'main a[href="{path}"]')
    for path in ("/openrouter-alternative", "/compare/openrouter", "/compare", "/best-llm-router"):
        assert f'href="{PATH}"' in client.get(path).text


def test_quote_uses_only_digitalocean_credits(monkeypatch: pytest.MonkeyPatch) -> None:
    model = SimpleNamespace(id="example/test")
    monkeypatch.setattr(dashboard, "_public_models_for_seo", lambda: [model])
    monkeypatch.setattr(dashboard, "offers_chat", lambda m: True)
    monkeypatch.setattr(dashboard, "listing_provider", lambda ep: ep.provider)
    routes = [SimpleNamespace(provider="digitalocean", usage_type="BYOK"),
              SimpleNamespace(provider="other", usage_type="Credits")]
    monkeypatch.setattr(dashboard, "endpoints_for_model", lambda mid: routes)
    assert dashboard._digitalocean_chat_quote() is None
    routes.append(SimpleNamespace(provider="digitalocean", usage_type="Credits",
                                  prompt_price_microdollars_per_million_tokens=250000,
                                  completion_price_microdollars_per_million_tokens=1000000))
    quote = dashboard._digitalocean_chat_quote()
    assert quote and quote["total"] == "$4.50"
    routes.append(routes[-1])
    assert dashboard._digitalocean_chat_quote() is None
