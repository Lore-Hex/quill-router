from __future__ import annotations

import time
from dataclasses import replace

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.fixture_routes import serve_on_fixture_route
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.storage import STORE, ProviderBenchmarkSample
from trusted_router.types import UsageType


def _settings() -> Settings:
    return Settings(
        environment="test",
        sentry_dsn=None,
        stripe_secret_key=None,
        stripe_webhook_secret=None,
        google_client_id=None,
        google_client_secret=None,
        google_oauth_redirect_url=None,
        github_client_id=None,
        github_client_secret=None,
        github_oauth_redirect_url=None,
    )


def _seed(provider: str, model: str, *, ttft: int, ttfb: int, count: int = 4) -> None:
    for i in range(count):
        STORE.record_provider_benchmark(
            ProviderBenchmarkSample(
                id=f"bench-measured-{provider}-{model}-{i}",
                model=model,
                provider=provider,
                provider_name=provider.title(),
                status="success",
                usage_type=UsageType.CREDITS,
                streamed=True,
                first_token_milliseconds=ttft,
                ttfb_milliseconds=ttfb,
                speed_tokens_per_second=120.0,
                source="synthetic",
            )
        )


def test_model_performance_page_shows_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    # The catalog carries the model on a fixture route, whoever lists it today
    # (the catalog files Meta's Llama models under Cerebras).
    serve_on_fixture_route(
        monkeypatch, "meta-llama/llama-3.3-70b-instruct", "deepinfra", author="cerebras"
    )
    client = TestClient(create_app(_settings(), init_observability=False))
    _seed("deepinfra", "meta-llama/llama-3.3-70b-instruct", ttft=150, ttfb=90, count=24)
    resp = client.get("/models/meta-llama/llama-3.3-70b-instruct/performance")
    assert resp.status_code == 200
    body = resp.text
    assert "Measured performance" in body
    assert "deepinfra" in body
    assert "150 ms" in body
    assert '<meta name="robots" content="noindex,follow">' not in body
    assert (
        '<link rel="canonical" href="https://trustedrouter.com/models/meta-llama/llama-3.3-70b-instruct/performance">'
        in body
    )


def test_provider_detail_page_shows_measured() -> None:
    client = TestClient(create_app(_settings(), init_observability=False))
    _seed("cerebras", "meta-llama/llama-3.3-70b-instruct", ttft=110, ttfb=70)
    resp = client.get("/providers/cerebras")
    assert resp.status_code == 200
    body = resp.text
    assert "Measured performance" in body
    assert "110 ms" in body


def test_provider_performance_page_indexes_with_enough_samples() -> None:
    client = TestClient(create_app(_settings(), init_observability=False))
    _seed("cerebras", "meta-llama/llama-3.3-70b-instruct", ttft=110, ttfb=70, count=24)
    resp = client.get("/providers/cerebras/performance")
    assert resp.status_code == 200
    assert "Cerebras performance" in resp.text
    assert "110 ms" in resp.text
    assert '<meta name="robots" content="noindex,follow">' not in resp.text
    assert '<script type="application/ld+json"' in resp.text


def test_model_performance_page_without_data_still_renders() -> None:
    # No seeded samples for this model → no measured table, page still 200.
    client = TestClient(create_app(_settings(), init_observability=False))
    resp = client.get("/models/openai/gpt-5.4-nano/performance")
    assert resp.status_code == 200
    assert '<meta name="robots" content="noindex,follow">' in resp.text


def test_performance_comparison_sort_summary_and_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_sitemap_seo_hygiene import _SeoParser
    from trusted_router import dashboard

    model = dashboard.MODELS["deepseek/deepseek-v4.1-flash-1017"]
    rows: list[dict[str, object]] = [
        {"provider": "wafer", "p50_tokens_per_second": None, "throughput_sample_count": 0},
        {"provider": "inceptron", "p50_tokens_per_second": 200.0, "throughput_sample_count": 3, "p50_ttft_ms": 378,
         "p50_completion_ms": 1234, "p95_completion_ms": 4000, "p50_completion_output_tokens": 246.8},
        {"provider": "pearl", "p50_tokens_per_second": 9999.0, "throughput_sample_count": 1, "p50_ttft_ms": 1, "p95_ttft_ms": 2, "ttft_sample_count": 1,
         "p50_completion_ms": 10, "p95_completion_ms": 20, "p50_completion_output_tokens": 100},
        {"provider": "lyceum", "p50_tokens_per_second": 315.0, "throughput_sample_count": 4, "p50_ttft_ms": 600,
         "p50_completion_ms": 1600, "p95_completion_ms": 2500, "p50_completion_output_tokens": 504},
        {"provider": "engy", "p50_tokens_per_second": None, "throughput_sample_count": 0},
    ]
    measured = [dict(model=model.id, sample_count=24, uptime=1, p50_ttft_ms=None, p95_ttft_ms=None, ttft_sample_count=4, excluded_count=0) | row for row in rows]
    monkeypatch.setattr(dashboard, "measured_for_model", lambda *_args, **_kwargs: measured)
    body = dashboard.public_model_section_html(_settings(), model.id, "performance")
    assert body is not None
    speed, completion = BeautifulSoup(body, "html.parser").select("figure.performance-chart")
    assert "Output speed by provider" in speed.get_text()
    assert "Time to complete a response" in completion.get_text()
    assert "Answer lengths differ" in completion.get_text()
    assert [a["href"] for a in speed.select("a")] == ["/providers/lyceum", "/providers/inceptron"]
    assert [a.get_text() for a in completion.select("a")] == ["Inceptron", "Lyceum"]
    assert [r["style"] for r in speed.select("[aria-hidden=true] .rollup-bar-fill")] == [
        "width: 100.00%", "width: 63.49%",
    ]
    # The fastest median has the longest tail. Both rows scale to its 4 s p95.
    assert [r["style"] for r in completion.select(".rollup-bar-fill:last-child")] == [
        "width: 30.85%", "width: 40.00%",
    ]
    assert [r["style"] for r in completion.select(".performance-p95")] == [
        "width: 100.00%", "width: 62.50%",
    ]
    assert "315 tok/s n=4" in speed.get_text(" ", strip=True)
    assert "1.23 s · ~247 tok p95 4.00 s · n=3" in completion.get_text(" ", strip=True)
    for chart in (speed, completion):
        assert "pearl" not in str(chart)
        assert "Top 15" not in chart.get_text()
        assert "Up to 24 hours of samples. Most recent 500 per provider, 10,000 overall." in chart.get_text()
        assert "Snapshot generated" not in chart.get_text()
    table = body.split('<table class="leaderboard-table">')[1].split('</table>')[0]
    positions = [table.index(f'/providers/{slug}"') for slug in ("lyceum", "inceptron", "wafer", "pearl", "engy")]
    assert positions == sorted(positions)
    assert '315 tok/s <span class="lb-sample-count">n=4</span>' in table
    assert '<th>Effective throughput</th><th>Time to complete response ' in table
    assert 'last token' not in table.split('</thead>')[0].lower()
    assert (
        'Time to complete response measures one answer from request start until the response finishes, '
        'including the final usage event;'
    ) in body
    assert 'One answer · token count below' in table
    assert '1.23 s <span class="lb-sample-count">p95 4.00 s · ~247 tok</span>' in table
    assert '1.60 s <span class="lb-sample-count">p95 2.50 s · ~504 tok</span>' in table
    assert '9999' not in table
    pearl_row = next(row for row in table.split('<tr>') if '/providers/pearl"' in row)
    assert pearl_row.count('<td>—</td>') >= 4
    assert '1 ms' not in pearl_row
    assert '2 ms' not in pearl_row
    assert '0.01 s' not in pearl_row
    assert '0.02 s' not in pearl_row
    assert '~100 tok' not in pearl_row
    assert (
        f"Fastest measured host for {model.name}: Lyceum at 315 tok/s; "
        "lowest p50 TTFT: Inceptron at 378 ms; "
        "fastest to complete a ~247-token response: Inceptron at 1.2 s."
    ) in body
    parser = _SeoParser()
    parser.feed(body)
    assert 0 < len(parser.title) <= 60
    assert "speed" in parser.title
    assert parser.description and '5 measured hosts' in parser.description
    assert 120 <= len(parser.description) <= 160
    assert parser.canonical == f"https://trustedrouter.com/models/{model.id}/performance"
    assert "Artificial Analysis" not in body
    # Rendering must not reorder the cached rows used by other pages.
    assert measured[0]["provider"] == "wafer"
    # An older snapshot may have throughput but no completion metrics.
    measured[1]["p50_completion_ms"] = None
    body = dashboard.public_model_section_html(_settings(), model.id, "performance")
    assert body and "Fastest measured host" in body
    assert "fastest to complete" not in body
    assert "Output speed by provider" in body
    assert "Time to complete a response" not in body
    measured[1]["throughput_sample_count"] = 1
    body = dashboard.public_model_section_html(_settings(), model.id, "performance")
    assert body and "Fastest measured host" not in body
    assert "fastest to complete" not in body
    assert "performance-charts" not in body
    assert "<figure" not in body


@pytest.mark.parametrize("missing", ["p95_completion_ms", "p50_tokens_per_second"])
def test_partial_snapshot_completion_ranking(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    from trusted_router import dashboard, measured

    model_id = "deepseek/deepseek-v4.1-flash-1017"
    rows: list[dict[str, object]] = [
        {
            "model": model_id, "provider": slug, "sample_count": 0,
            "throughput_sample_count": 2, "p50_tokens_per_second": 300 / seconds,
            "p50_completion_ms": seconds * 1000, "p95_completion_ms": seconds * 1500,
            "p50_completion_output_tokens": 300,
        }
        for seconds, slug in enumerate(("lyceum", "inceptron", "pearl"), start=1)
    ]
    rows[0][missing] = None
    monkeypatch.setattr(measured, "measured_snapshot", lambda **kwargs: {"models": rows})
    body = dashboard.public_model_section_html(_settings(), model_id, "performance")
    assert body is not None
    page = BeautifulSoup(body, "html.parser")
    order = [a["href"] for a in page.select(".performance-completion a")]
    cells = {
        tds[0].get_text(strip=True): tds[4].get_text(" ", strip=True)
        for tr in page.select(".leaderboard-table tbody tr")
        if (tds := tr.select("td"))
    }
    assert cells["inceptron"] == "2.00 s p95 3.00 s · ~300 tok"
    if missing == "p95_completion_ms":
        assert order == ["/providers/inceptron", "/providers/pearl"]
        assert "fastest to complete a ~300-token response: Inceptron at 2.0 s." in body
        assert cells["lyceum"] == "—"
    else:
        assert order == ["/providers/lyceum", "/providers/inceptron", "/providers/pearl"]
        assert "fastest to complete a ~300-token response: Lyceum at 1.0 s." in body
        assert cells["lyceum"] == "1.00 s p95 1.50 s · ~300 tok"
        # A completion comparison can also stand alone without a speed chart.
        rows[1]["p50_tokens_per_second"] = None
        body = dashboard.public_model_section_html(_settings(), model_id, "performance")
        assert body and "Output speed by provider" not in body
        assert "Time to complete a response" in body
        assert "Fastest to complete a ~300-token response: Lyceum at 1.0 s." in body


@pytest.mark.parametrize(
    ("generated_at", "expected"),
    [
        ("2026-12-12T17:45:00", "2026-12-12 17:45 UTC"),
        ("2026-12-13T01:45:00+08:00", "2026-12-12 17:45 UTC"),
        ("not-a-date", None),
        (None, None),
    ],
)
def test_performance_snapshot_time(
    monkeypatch: pytest.MonkeyPatch, generated_at: str | None, expected: str | None,
) -> None:
    from trusted_router import dashboard, measured

    model_id = "deepseek/deepseek-v4.1-flash-1017"
    rows = [
        {"model": model_id, "provider": slug, "throughput_sample_count": 2, "p50_tokens_per_second": 80}
        for slug in ("lyceum", "inceptron")
    ]
    snapshot: dict[str, object] = {"models": rows}
    if generated_at is not None:
        snapshot["generated_at"] = generated_at
    monkeypatch.setattr(measured, "measured_snapshot", lambda **kwargs: snapshot)
    try:
        with monkeypatch.context() as local:
            local.setenv("TZ", "America/Los_Angeles")
            time.tzset()
            body = dashboard.public_model_section_html(_settings(), model_id, "performance")
    finally:
        time.tzset()
    assert body is not None
    caption = BeautifulSoup(body, "html.parser").select_one(".performance-chart figcaption")
    assert caption and "Up to 24 hours of samples" in caption.get_text()
    assert "ending" not in caption.get_text()
    if expected:
        assert f"Snapshot generated {expected}." in caption.get_text()
    else:
        assert "Snapshot generated" not in caption.get_text()


def test_performance_chart_limits_and_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router import dashboard, measured

    model_id = "deepseek/deepseek-v4.1-flash-1017"
    name = 'Research & <em>"Compute"</em>'
    monkeypatch.setitem(dashboard.PROVIDERS, "lyceum", replace(dashboard.PROVIDERS["lyceum"], name=name))
    monkeypatch.setitem(
        dashboard.PROVIDERS, "host-8",
        replace(dashboard.PROVIDERS["lyceum"], slug="host-8", name="Private host", internal_only=True),
    )
    rows = [
        {
            "model": model_id, "provider": "lyceum" if i == 9 else f"host-{i}",
            "sample_count": 0, "throughput_sample_count": 2, "p50_tokens_per_second": i * 10,
            "p50_completion_ms": i * 100, "p95_completion_ms": i * 200,
            "p50_completion_output_tokens": i * i,
        }
        for i in range(1, 19)
    ]
    snapshot = {"models": rows, "generated_at": "2026-12-12T17:45:00.000Z"}
    monkeypatch.setattr(measured, "measured_snapshot", lambda **kwargs: snapshot)
    body = dashboard.public_model_section_html(_settings(), model_id, "performance")
    assert body is not None
    page = BeautifulSoup(body, "html.parser")
    speed, completion = page.select("figure.performance-chart")
    for chart in (speed, completion):
        assert "Top 15 of 18" in chart.get_text()
        assert "Snapshot generated 2026-12-12 17:45 UTC." in chart.get_text()
        assert len(chart.select(".performance-row")) == 15
        assert [a["href"] for a in chart.select("a")] == ["/providers/lyceum"]
        assert "Private host" in chart.get_text()
        assert name in chart.get_text()
        assert not chart.select("em")
    assert speed.select(".performance-provider")[-1].get_text() == "host-4"
    assert completion.select(".performance-provider")[-1].get_text() == "host-15"
    assert completion.select(".performance-p95")[-1]["style"] == "width: 100.00%"
    assert len(page.select(".leaderboard-table tbody tr")) == 18
    assert [a["href"] for a in page.select(".leaderboard-table tbody a")] == ["/providers/lyceum"]
    assert "snapshot_at" not in rows[0]

    # Older snapshots still support speed comparisons. Each completion field
    # is required, even when there are enough throughput samples.
    for field in ("p50_completion_ms", "p95_completion_ms", "p50_completion_output_tokens"):
        snapshot["models"] = [{k: v for k, v in row.items() if k != field} for row in rows]
        body = dashboard.public_model_section_html(_settings(), model_id, "performance")
        assert body and "Output speed by provider" in body
        assert "Time to complete a response" not in body
        assert "fastest to complete" not in body.lower()
        assert all(
            cell.get_text(strip=True) == "—"
            for cell in BeautifulSoup(body, "html.parser").select(".leaderboard-table tbody td:nth-child(5)")
        )


def test_all_hosts_models_enter_sitemap_only_with_measurements(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router import dashboard
    from trusted_router.synthetic.throughput import THROUGHPUT_ALL_HOSTS_MODELS

    models = [dashboard.MODELS[model_id] for model_id in THROUGHPUT_ALL_HOSTS_MODELS]
    # Exercise the real public-model inventory before narrowing rendering work.
    public_ids = {model.id for model in dashboard._public_models_for_seo()}
    assert set(THROUGHPUT_ALL_HOSTS_MODELS) <= public_ids
    monkeypatch.setattr(dashboard, "_public_models_for_seo", lambda: models)
    rows: list[dict[str, object]] = []
    monkeypatch.setattr(dashboard, "measured_for_model", lambda *_args, **_kwargs: rows)
    from tests.test_sitemap_seo_hygiene import _SeoParser

    for hosts, count, indexable in ((1, 0, False), (1, 1, False), (1, 2, False), (2, 1, False), (2, 2, True)):
        rows[:] = [
            {"provider": provider, "sample_count": 0, "p50_tokens_per_second": 100.0,
             "throughput_sample_count": count, "p50_ttft_ms": None, "p95_ttft_ms": None}
            for provider in ("inceptron", "lyceum")[:hosts]
        ]
        sitemap = dashboard.sitemap_models_xml(_settings())
        for model in models:
            assert (f"/models/{model.id}/performance</loc>" in sitemap) == indexable
            body = dashboard.public_model_section_html(_settings(), model.id, "performance")
            assert body is not None
            parser = _SeoParser()
            parser.feed(body)
            assert parser.robots == (None if indexable else "noindex,follow")
            base_url = f"https://trustedrouter.com/models/{model.id}"
            assert parser.canonical == (f"{base_url}/performance" if indexable else base_url)
