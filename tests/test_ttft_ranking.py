from typing import Any

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.fixture_routes import serve_on_fixture_route
from trusted_router import dashboard
from trusted_router.config import Settings
from trusted_router.provider_contracts import PEANUT_ID, WALNUT_ID

PATH = "/ultra-low-latency-llm-api"


@pytest.mark.parametrize("model", [PEANUT_ID, WALNUT_ID])
def test_local_model_joins_public_host_without_changing_long_output_ranks(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, model: str,
) -> None:
    sample = dict(model=model, provider="hixtube", sample_count=10, rank_eligible=True,
                  ttft_sample_count=10, p50_ttft_ms=180, p95_ttft_ms=300, throughput_sample_count=2,
                  p50_tokens_per_second=123.4, p50_completion_ms=2000)
    snapshot = {"models": [sample, dict(sample, provider="trustedrouter", p50_ttft_ms=1)]}
    monkeypatch.setattr(dashboard, "performance_snapshot", lambda **kw: (snapshot, "7d"))
    page = BeautifulSoup(client.get(PATH).text, "html.parser")
    [row] = page.select(".ttft tbody tr")
    assert row.select_one(f'a[href="/models/{model}"]')
    assert row.select_one('a[href="/providers/hixtube"]')
    assert "180 ms" in row.text and "Trusted" in row.text
    speed = BeautifulSoup(client.get("/leaderboard/ultrafast").text, "html.parser")
    assert not speed.select(".ultra-metrics, #ultra-heading, #method, .ultra-head")
    short = speed.select_one(f'#short-output a[href="/models/{model}"]')
    assert short and "123.4" in short.find_parent("li").text
    assert not speed.select_one(f'.ultra-row a[href="/models/{model}"]')
    sample.update(throughput_sample_count=1, sample_count=9)
    settings = Settings(environment="test")
    assert not dashboard._latency_ranking(settings)["routes"]
    empty = BeautifulSoup(dashboard.public_ultrafast_html(settings), "html.parser")
    assert not empty.select("#short-output, .ultra-results h2")
    assert "123.4" not in empty.text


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
    assert response.status_code == 200
    latency = BeautifulSoup(response.text, "html.parser").select_one(".ttft")
    assert latency.select_one('a[href="/leaderboard"]')
    assert not latency.select("h2, table, .ttft-meta")
    assert "started streaming in" not in response.text
    for path in ("/llm-provider-latency-benchmarks", "/leaderboard", "/choose", "/performance-routing"):
        assert f'href="{PATH}"' in client.get(path).text
