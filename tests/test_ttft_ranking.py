from typing import Any

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.fixture_routes import serve_on_fixture_route
from trusted_router import dashboard
from trusted_router.config import Settings

PATH = "/ultra-low-latency-llm-api"


def test_ttft_ranking(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    model = "openai/gpt-4o-2024-11-20"
    for slug, price in (("deepinfra", 1), ("fireworks", 4)):
        serve_on_fixture_route(monkeypatch, model, slug, author="openai",
                               prompt_price_microdollars_per_million_tokens=price * 1_000_000)
    base: dict[str, Any] = dict(model=model, provider="fireworks", sample_count=11,
                                ttft_sample_count=5, p50_ttft_ms=310, p95_ttft_ms=700,
                                rank_eligible=True, p50_tokens_per_second=50,
                                throughput_sample_count=3, p50_completion_ms=1200)
    other = dict(base, provider="deepinfra", p50_ttft_ms=620,
                 p50_tokens_per_second=300, throughput_sample_count=1)
    snapshot = {"models": [other, base, dict(base, provider="missing-host", p50_ttft_ms=1)]}
    monkeypatch.setattr(dashboard, "performance_snapshot", lambda **kw: (snapshot, "7d"))
    page = BeautifulSoup(client.get(PATH).text, "html.parser")
    rows = page.select(".ttft tbody tr")
    assert len(rows) == 2
    assert "310 ms" in rows[0].get_text() and "$4" in rows[0].get_text()
    assert "50.0" in rows[0].get_text() and "300" not in rows[1].get_text()
    assert rows[0].select_one(f'a[href="/models/{model}/benchmarks#epoch-eci"]')
    assert "7-day evidence sample" in page.get_text()
    assert page.select_one('link[rel="canonical"]')["href"] == "https://trustedrouter.com" + PATH
    assert "https://trustedrouter.com" + PATH + "</loc>" in client.get("/sitemap-core.xml").text
    for change in (dict(ttft_sample_count=2), dict(sample_count=9), dict(rank_eligible=False),
                   dict(p50_ttft_ms=0), dict(p50_ttft_ms=None, p50_probe_ttft_ms=90)):
        snapshot["models"] = [dict(base, **change)]
        assert not dashboard._latency_ranking(Settings(environment="test"))["routes"]


def test_empty_ranking_and_links(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dashboard, "performance_snapshot", lambda **kw: ({"models": []}, "24h"))
    response = client.get(PATH)
    assert response.status_code == 200 and "Waiting for qualifying" in response.text
    assert "started streaming in" not in response.text
    for path in ("/llm-provider-latency-benchmarks", "/leaderboard", "/choose", "/performance-routing"):
        assert f'href="{PATH}"' in client.get(path).text
