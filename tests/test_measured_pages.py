from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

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
    monkeypatch.setattr(dashboard, "performance_snapshot", lambda **kw: ({"models": measured}, "24h"))
    body = dashboard.public_model_section_html(_settings(), model.id, "performance")
    assert body is not None
    speed, completion = BeautifulSoup(body, "html.parser").select("figure.performance-chart")
    assert "Output speed by provider" in speed.get_text()
    assert "Time to complete a response" in completion.get_text()
    assert "Answer lengths differ" in speed.get_text()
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
    assert '<th data-lb-key="throughput">Effective throughput</th>' in table
    assert '<th data-lb-key="duration">Time to complete response ' in table
    assert 'last token' not in table.split('</thead>')[0].lower()
    assert (
        'Time to complete response measures one answer from request start until the response finishes, '
        'including the final usage event;'
    ) in body
    assert 'One answer · token count below' in table
    assert '1.23 s <span class="lb-sample-count">p95 4.00 s · ~247 tok</span>' in table
    assert '1.60 s <span class="lb-sample-count">p95 2.50 s · ~504 tok</span>' in table
    assert '9999' not in table
    pearl_row = next(row for row in table.split('<tr ') if '/providers/pearl"' in row)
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
    assert body and "Fastest measured host" not in body
    assert "fastest to complete" not in body
    assert "Output speed by provider" not in body
    assert "Time to complete a response" not in body
    assert "200 tok/s" not in body
    measured[1]["p50_completion_ms"] = 1234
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
        {"model": model_id, "provider": slug, "throughput_sample_count": 2, "p50_tokens_per_second": 80, "p50_completion_ms": 3000}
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
        assert "Top 15 of 17" in chart.get_text()
        assert "Snapshot generated 2026-12-12 17:45 UTC." in chart.get_text()
        assert len(chart.select(".performance-row")) == 15
        assert [a["href"] for a in chart.select("a")] == ["/providers/lyceum"]
        assert "Private host" not in body
        assert "host-8" not in body
        assert name in chart.get_text()
        assert not chart.select("em")
    assert speed.select(".performance-provider")[-1].get_text() == "host-3"
    assert completion.select(".performance-provider")[-1].get_text() == "host-16"
    assert completion.select(".performance-p95")[-1]["style"] == "width: 100.00%"
    assert len(page.select(".leaderboard-table tbody tr")) == 17
    assert [a["href"] for a in page.select(".leaderboard-table tbody a")] == ["/providers/lyceum"]
    assert "snapshot_at" not in rows[0]

    # Only the median proves all speed samples were timed. The completion
    # chart also needs the tail and answer length.
    for field in ("p50_completion_ms", "p95_completion_ms", "p50_completion_output_tokens"):
        snapshot["models"] = [{k: v for k, v in row.items() if k != field} for row in rows]
        body = dashboard.public_model_section_html(_settings(), model_id, "performance")
        assert body and ("Output speed by provider" in body) == (field != "p50_completion_ms")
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
    monkeypatch.setattr(dashboard, "performance_snapshot", lambda **kw: ({"models": rows}, "7d"))
    from tests.test_sitemap_seo_hygiene import _SeoParser

    for hosts, count, indexable in ((1, 0, False), (1, 1, False), (1, 2, False), (2, 1, False), (2, 2, True)):
        rows[:] = [
            {"model": model.id, "provider": provider, "sample_count": 0, "p50_tokens_per_second": 100.0,
             "throughput_sample_count": count, "p50_completion_ms": 2500, "p50_ttft_ms": None, "p95_ttft_ms": None}
            for model in models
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


_PERF_MODEL = "deepseek/deepseek-v4.1-flash-1017"


def _timed_row(provider: str, speed: float, **kwargs: object) -> dict[str, object]:
    return {
        "model": _PERF_MODEL, "provider": provider, "throughput_sample_count": 2,
        "p50_tokens_per_second": speed, "p50_completion_ms": 2000,
        "p95_completion_ms": 3000, "p50_completion_output_tokens": speed * 2,
        "sample_count": 0, "uptime": 1, **kwargs,
    }


def test_speed_percentiles_use_distinct_timed_peers_for_exact_id(monkeypatch) -> None:
    from trusted_router import dashboard

    monkeypatch.setitem(
        dashboard.PROVIDERS, "private",
        replace(dashboard.PROVIDERS["lyceum"], slug="private", internal_only=True),
    )
    rows = [
        _timed_row("gemini", 60, throughput_sample_count=3),
        _timed_row("google-ai-studio", 999),
        _timed_row("lyceum", 100),
        _timed_row("wafer", 100),
        _timed_row("pearl", 150),
        _timed_row("inceptron", 180),
        _timed_row("untimed", 200, p50_completion_ms=None),
        _timed_row("one", 200, throughput_sample_count=1),
        _timed_row("zero", 0),
        _timed_row("private", 400),
        _timed_row("pearl", 300, model=_PERF_MODEL + "-fast"),
    ]
    expected = {
        (_PERF_MODEL, "gemini"): (0, 5),
        (_PERF_MODEL, "lyceum"): (38, 5),
        (_PERF_MODEL, "wafer"): (38, 5),
        (_PERF_MODEL, "pearl"): (75, 5),
        (_PERF_MODEL, "inceptron"): (100, 5),
    }
    hosts = dashboard._performance_hosts_by_model(rows)
    assert dashboard._speed_percentiles(hosts) == expected
    assert dashboard._speed_percentiles(dashboard._performance_hosts_by_model(reversed(rows))) == expected
    assert dashboard._speed_percentiles(hosts, "pearl") == {(_PERF_MODEL, "pearl"): (75, 5)}


@pytest.mark.parametrize(("window", "percentile"), [("7d", "0"), ("24h", "100")])
def test_speed_percentile_window_is_separate_from_recent_speeds(monkeypatch, window, percentile) -> None:
    from trusted_router import dashboard, measured

    daily = {
        "providers": [_timed_row("lyceum", 120, sample_count=5, uptime=0.8)],
        "models": [
            _timed_row("lyceum", 120, throughput_sample_count=1 if window == "7d" else 2),
            _timed_row("wafer", 110),
        ],
    }
    weekly = {
        "providers": [],
        "models": [
            _timed_row("lyceum", 100, sample_count=5, uptime=0.8, completion_rate=0.6),
            _timed_row("wafer", 110),
        ],
        "window": "7d",
    }
    read = Mock(return_value=daily)
    monkeypatch.setattr(measured, "measured_snapshot", read)
    comparison = Mock(return_value=(weekly if window == "7d" else daily, window))
    monkeypatch.setattr(dashboard, "performance_snapshot", comparison)
    for render in (dashboard.public_provider_detail_html, dashboard.public_provider_performance_html):
        read.reset_mock()
        comparison.reset_mock()
        html = render(_settings(), "lyceum")
        assert html
        read.assert_called_once_with(test_mode=True)
        comparison.assert_called_once_with(test_mode=True)
        table = BeautifulSoup(html, "html.parser").select_one("[data-lb-comparison]")
        assert table and table.select_one(f'tr[data-percentile="{percentile}"][data-throughput="120"]')
        assert f"Speed percentile ({window})" in table.get_text(" ", strip=True)
        assert f"P{percentile} 2 providers" in table.get_text(" ", strip=True)
    comparison.reset_mock()
    recent = BeautifulSoup(dashboard.public_leaderboard_html(_settings(), daily), "html.parser")
    comparison.assert_called_once_with(test_mode=True)
    row = recent.select_one('#lb-models tr[data-provider="lyceum"]')
    assert row and row["data-percentile"] == percentile and row["data-throughput"] == "120"
    assert row.select_one(f'[data-label="Speed percentile ({window})"]')
    # Even if only daily links are available, don't rank a weekly leaderboard against today.
    page = BeautifulSoup(dashboard.public_leaderboard_html(_settings(), weekly), "html.parser")
    row = page.select_one('#lb-models tr[data-provider="lyceum"]')
    assert row and row["data-percentile"] == "0"
    assert row.select_one('[data-label="Speed percentile (7d)"]')
    assert row.select_one('[data-label="Uptime"]').get_text(strip=True) == "80.00%"
    assert "60.00%" in row.select_one("details").get_text()
    assert all("percentile" not in r for r in daily["models"] + weekly["models"])


@pytest.mark.parametrize("base", ["deepseek/deepseek-v4.1-flash-1214", "moonshotai/kimi-k3.1-pro"])
def test_linkable_speed_comparisons(monkeypatch, base: str) -> None:
    from trusted_router import dashboard

    ultra = base + "-ultra"
    fast = base + "-ultrafast"
    rows = [
        _timed_row("lithosai", 123, model=base),
        _timed_row("fireworks", 180, model=base),
        _timed_row("lithosai", 450, model=ultra),
        _timed_row("fireworks", 990, model=fast, throughput_sample_count=1),
        _timed_row("fireworks", 2000, model=base + "-unknown"),
        _timed_row("baseten", 8000, model="deepseek/deepseek-v4.1-flash-1017-fast"),
    ]
    snapshot = Mock(return_value=({"models": rows}, "7d"))
    monkeypatch.setattr(dashboard, "performance_snapshot", snapshot)
    monkeypatch.setattr(dashboard, "_public_models_for_seo", lambda: [dashboard.MODELS[m] for m in (base, ultra, fast)])
    settings = _settings()
    path = f"/models/{base}/performance"
    url = "https://trustedrouter.com" + path
    body = dashboard.public_model_section_html(settings, base, "performance")
    snapshot.assert_called_once_with(test_mode=True)
    assert body
    page = BeautifulSoup(body, "html.parser")
    assert page.select_one('link[rel="canonical"]')["href"] == url
    assert page.select_one('meta[property="og:url"]')["content"] == url
    button = page.select_one("button[data-copy-target]")
    assert page.find(id=button["data-copy-target"]).get_text(strip=True) == url
    assert "noindex" not in body
    assert "LithosAI (Ultra) at 450 tok/s" in body
    assert "7 throughput samples and 0 availability samples" in body
    assert "990 tok/s" in page.select_one("#provider-speeds").get_text()
    assert "Single observation, unranked" in body
    assert "990 tok/s" not in page.select_one(".performance-charts").get_text()
    assert "2000 tok/s" not in body and "8000 tok/s" not in body
    assert len(page.select("#provider-speeds tbody tr")) == 4
    assert page.select_one(f'#provider-speeds a[href="/models/{fast}"]').text == "Ultrafast"
    assert all("tier" not in row for row in rows)

    snapshot.reset_mock()
    leaderboard = BeautifulSoup(dashboard.public_leaderboard_html(settings, {"models": rows}), "html.parser")
    snapshot.assert_called_once_with(test_mode=True)
    assert [a["href"] for a in leaderboard.select("#speed-comparisons a")] == [path]
    assert leaderboard.select_one(f'#lb-models a[href="{path}"]:-soup-contains("ultrafast")')
    sitemap = dashboard.sitemap_models_xml(settings)
    assert f"<loc>{url}</loc>" in sitemap and f"/models/{fast}/performance</loc>" not in sitemap
    detail = dashboard.public_model_detail_html(settings, fast)
    assert detail and f'href="{path}"' in detail
    # A standalone tier keeps its own evidence, never the parent or siblings.
    tier = dashboard.public_model_section_html(settings, ultra, "performance")
    assert tier and "noindex,follow" in tier and "123 tok/s" not in tier
    rows.pop(1)
    assert f"<loc>{url}</loc>" not in dashboard.sitemap_models_xml(settings)
    assert "noindex,follow" in dashboard.public_model_section_html(settings, base, "performance")


def test_speed_comparison_keeps_fine_tunes_separate(monkeypatch) -> None:
    from trusted_router import dashboard

    model = dashboard.DEEPSEEK_FLASH_1214
    rows = [
        _timed_row("pearl", 100, model=model),
        _timed_row("baseten", 170, model=model),
        _timed_row("baseten", 300, model=model + "-fast"),
        _timed_row("maple", 900, model=dashboard.MAPLE_UNCENSORED_1214_MODEL_ID),
    ]
    monkeypatch.setattr(dashboard, "performance_snapshot", lambda **kw: ({"models": rows}, "7d"))
    body = dashboard.public_model_section_html(_settings(), model, "performance")
    assert body and "Baseten (Fast) at 300 tok/s" in body
    assert "900 tok/s" in body.split("Related fine-tunes")[1]
    assert "900 tok/s" not in body.split("Related fine-tunes")[0]
    monkeypatch.setattr(dashboard, "_public_comparison_model", lambda model_id: False)
    hidden = dashboard.public_model_section_html(_settings(), model, "performance")
    assert hidden and "900 tok/s" not in hidden and "300 tok/s" not in hidden


@pytest.mark.parametrize("median, expected", [
    pytest.param(4000, 0, id="speed"),
    pytest.param(10**307, 83.33, id="completion"),
    pytest.param(10**308, 100, id="median-above-tail"),
])
def test_performance_chart_extreme_values(monkeypatch, median, expected) -> None:
    from trusted_router import dashboard, measured

    rows = [
        _timed_row("lyceum", 120),
        _timed_row(
            "inceptron", 1e307,
            p50_completion_ms=median,
            p95_completion_ms=1.2e307,
        ),
    ]
    snapshot = {"models": rows}
    monkeypatch.setattr(measured, "measured_snapshot", lambda **kw: snapshot)
    body = dashboard.public_model_section_html(_settings(), _PERF_MODEL, "performance")
    assert body
    speed, completion = BeautifulSoup(body, "html.parser").select("figure.performance-chart")
    assert speed.select_one(".rollup-bar-fill")["style"] == "width: 100.00%"
    assert completion.select(".performance-p95")[-1]["style"] == "width: 100.00%"
    assert completion.select(".rollup-bar-fill")[-1]["style"] == f"width: {expected:.2f}%"


@pytest.mark.parametrize("weekly", ["fresh", "absent", "stale", "empty", "thin"])
def test_performance_window_is_selected_once_for_page_and_sitemap(
    monkeypatch: pytest.MonkeyPatch, weekly: str,
) -> None:
    from trusted_router import dashboard, measured
    from trusted_router.routes import public

    settings = _settings().model_copy(update={"environment": "local"})
    now = datetime.now(UTC).replace(microsecond=0)
    week_at = now - timedelta(minutes=11 if weekly == "stale" else 1)
    day_at = now - timedelta(minutes=4)
    week_rows = [_timed_row("lyceum", 140), _timed_row("inceptron", 120)]
    day_rows = [_timed_row("wafer", 250), _timed_row("pearl", 180)]
    if weekly == "fresh":
        day_rows.pop()  # Only the weekly comparison qualifies.
    if weekly == "empty":
        week_rows.clear()  # Published, but no rows for this model.
    if weekly == "thin":
        week_rows.pop()
    snapshots: dict[str, dict[str, object] | None] = {
        "leaderboard": {"models": day_rows, "providers": [], "generated_at": day_at.isoformat()},
        "leaderboard_evidence": None if weekly == "absent" else {
            "models": week_rows, "providers": [], "generated_at": week_at.isoformat(),
        },
    }
    reads = []

    def read(name: str) -> dict[str, object] | None:
        reads.append(name)
        return snapshots[name]

    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=read))
    monkeypatch.setattr(measured._CACHE, "entry", None)
    monkeypatch.setattr(measured._EVIDENCE_CACHE, "entry", None)
    monkeypatch.setattr(measured, "public_benchmark_samples", lambda **kw: pytest.fail("raw scan"))
    monkeypatch.setattr(dashboard, "_public_models_for_seo", lambda: [dashboard.MODELS[_PERF_MODEL]])
    body = dashboard.public_model_section_html(settings, _PERF_MODEL, "performance")
    assert body is not None
    page = BeautifulSoup(body, "html.parser")
    sitemap = dashboard.sitemap_models_xml(settings)
    fallback = weekly in {"absent", "stale"}
    selected = day_rows if fallback else week_rows
    assert reads == ["leaderboard_evidence"] + (["leaderboard"] if fallback else [])
    assert [a.get_text(strip=True) for a in page.select(".leaderboard-table tbody a")] == [
        row["provider"] for row in selected
    ]
    description = page.select_one('meta[name="description"]')
    assert description and f"{len(selected)} measured host" in description["content"]
    indexable = len(selected) == 2
    assert (f"/models/{_PERF_MODEL}/performance</loc>" in sitemap) == indexable
    assert ('content="noindex,follow"' not in body) == indexable
    assert len(page.select("figure.performance-chart")) == (2 if indexable else 0)
    if selected:
        caption = (
            "Up to 24 hours of samples. Most recent 500 per provider, 10,000 overall."
            if fallback else
            "Up to 7 days of samples, balanced across models. At most 30 per route and probe type, 500 per provider and 10,000 overall."
        )
        expected_at = day_at if fallback else week_at
        assert body.count(f"{caption} Snapshot generated {expected_at:%Y-%m-%d %H:%M UTC}.") == len(selected)
        assert ("Up to 7 days" if fallback else "Up to 24 hours") not in body
    if indexable:
        assert ("Wafer at 250 tok/s" if fallback else "Lyceum at 140 tok/s") in body

    # The leaderboard shares the read but never substitutes the daily window.
    evidence = public._leaderboard_snapshot(settings, window="7d")
    assert evidence["models"] == ([] if fallback else week_rows)
    assert reads.count("leaderboard_evidence") == 1


def test_failed_refresh_keeps_performance_page_and_links_until_evidence_expires(monkeypatch) -> None:
    from trusted_router import dashboard, measured
    from trusted_router.public_analytics_snapshots import current_public_analytics_snapshot

    settings = _settings().model_copy(update={"environment": "local"})
    start = datetime.now(UTC)
    clock = 0
    weekly = {"models": [_timed_row("lyceum", 140), _timed_row("inceptron", 120)], "generated_at": start.isoformat()}
    daily = {"models": [_timed_row("wafer", 250)], "generated_at": (start + timedelta(seconds=601)).isoformat()}
    read = Mock(side_effect=[weekly, TimeoutError, TimeoutError, daily])
    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=read))
    monkeypatch.setattr(measured, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(measured._CACHE, "entry", None)
    monkeypatch.setattr(measured._EVIDENCE_CACHE, "entry", None)
    monkeypatch.setattr(
        measured, "current_public_analytics_snapshot",
        lambda name, reader: current_public_analytics_snapshot(
            name, reader=reader, now=start + timedelta(seconds=clock),
        ),
    )

    assert measured.performance_snapshot()[1] == "7d"
    for clock in (300, 601):
        body = dashboard.public_model_section_html(settings, _PERF_MODEL, "performance")
        assert body and ("Up to 7 days" if clock == 300 else "Up to 24 hours") in body
        assert (_PERF_MODEL in dashboard._performance_hrefs(settings)) == (clock == 300)
    assert [call.args[0] for call in read.call_args_list] == ["leaderboard_evidence"] * 3 + ["leaderboard"]


@pytest.mark.parametrize("weekly_qualifies", [True, False])
def test_performance_links_match_sitemap_and_robots(
    monkeypatch: pytest.MonkeyPatch, weekly_qualifies: bool,
) -> None:
    from trusted_router import dashboard

    daily = [_timed_row("lyceum", 123)]
    weekly = [_timed_row("lyceum", 140)]
    if weekly_qualifies:
        weekly.append(_timed_row("inceptron", 120))
    else:
        daily.append(_timed_row("inceptron", 110))
        weekly.append(_timed_row("lyceum", 130))  # Still only one public host.
    snapshot = Mock(return_value=({"models": weekly}, "7d"))
    monkeypatch.setattr(dashboard, "performance_snapshot", snapshot)
    monkeypatch.setattr(dashboard, "measured_for_model", lambda *args, **kw: daily)
    monkeypatch.setattr(dashboard, "_public_models_for_seo", lambda: [dashboard.MODELS[_PERF_MODEL]])

    settings = _settings()
    path = f"/models/{_PERF_MODEL}/performance"
    performance = dashboard.public_model_section_html(settings, _PERF_MODEL, "performance")
    snapshot.assert_called_once_with(test_mode=True)
    assert performance is not None
    assert ('content="noindex,follow"' not in performance) == weekly_qualifies
    assert (f"{path}</loc>" in dashboard.sitemap_models_xml(settings)) == weekly_qualifies

    overview = dashboard.public_model_detail_html(settings, _PERF_MODEL)
    assert overview is not None
    link = f'a[href="{path}"]'
    page = BeautifulSoup(overview, "html.parser")
    assert bool(page.select_one(link)) == weekly_qualifies
    for section in dashboard.MODEL_SEO_SECTIONS:
        body = performance if section == "performance" else dashboard.public_model_section_html(
            settings, _PERF_MODEL, section
        )
        assert body is not None
        page = BeautifulSoup(body, "html.parser")
        # The page being viewed always keeps its own tab.
        shown = weekly_qualifies or section == "performance"
        assert bool(page.select_one(link)) == shown, section


def test_other_model_and_provider_views_still_use_daily_measurements(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router import dashboard, measured
    from trusted_router.routes import public

    settings = _settings().model_copy(update={"environment": "local"})
    daily: dict[str, object] = {
        "models": [_timed_row("lyceum", 123)], "providers": [], "generated_at": datetime.now(UTC).isoformat(),
    }

    def read(name: str) -> dict[str, object]:
        assert name == "leaderboard"
        return daily

    monkeypatch.setattr(measured._CACHE, "entry", None)
    monkeypatch.setattr(measured._EVIDENCE_CACHE, "entry", None)
    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=read))
    monkeypatch.setattr(public, "_LEADERBOARD_CACHE", None)
    monkeypatch.setattr(public, "_precomputed_public_analytics_snapshot", read)
    dashboard._model_detail_view(dashboard.MODELS[_PERF_MODEL], include_section_links=False)
    assert dashboard.public_provider_detail_html(settings, "lyceum")
    assert measured.measured_for_provider("lyceum")["models"] == daily["models"]
    assert measured.measured_for_model(_PERF_MODEL) == daily["models"]
    assert public._leaderboard_snapshot(settings) is daily
    assert measured._EVIDENCE_CACHE.entry is None

    # Section links use weekly evidence, but the endpoint measurements stay daily.
    serve_on_fixture_route(monkeypatch, _PERF_MODEL, "lyceum", author="deepseek")
    monkeypatch.setattr(dashboard, "performance_snapshot", lambda **kw: ({"models": []}, "7d"))
    overview = dashboard.public_model_detail_html(settings, _PERF_MODEL)
    assert overview and "123.0 tokens/s" in overview
    assert dashboard.public_model_section_html(settings, _PERF_MODEL, "pricing")


@pytest.mark.parametrize("reverse", [True, False])
def test_performance_resolves_hosts_before_ranking_and_indexing(
    monkeypatch: pytest.MonkeyPatch, reverse: bool,
) -> None:
    from trusted_router import dashboard, measured

    monkeypatch.setitem(
        dashboard.PROVIDERS, "private-slug",
        replace(dashboard.PROVIDERS["lyceum"], slug="private-slug", name="Hidden name", internal_only=True),
    )
    invalid: list[object] = [None, "", " ", 123, [], {}]
    rows: list[dict[str, object]] = [
        _timed_row("gemini", 135, throughput_sample_count=3, sample_count=12, last_seen="2026-12-09T15:00:00Z"),
        _timed_row("google-ai-studio", 950, sample_count=12, last_seen="2026-12-10T12:00:00Z"),
        _timed_row("private-slug", 999, sample_count=80),
        {"model": _PERF_MODEL}, {"model": _PERF_MODEL, "provider": None},
        *[dict(_timed_row("invalid", 999), provider=value) for value in invalid],
    ]
    if reverse:
        rows.reverse()
    monkeypatch.setattr(measured, "measured_snapshot", lambda **kw: {"models": rows})
    monkeypatch.setattr(dashboard, "_public_models_for_seo", lambda: [dashboard.MODELS[_PERF_MODEL]])
    body = dashboard.public_model_section_html(_settings(), _PERF_MODEL, "performance")
    assert body and "1 measured host" in body
    assert "Fastest" not in body and "<figure" not in body
    assert "Hidden name" not in body and "private-slug" not in body
    assert "135 tok/s" in body and "950 tok/s" not in body
    assert len(BeautifulSoup(body, "html.parser").select(".leaderboard-table tbody tr")) == 1
    assert 'content="noindex,follow"' in body
    assert f"/models/{_PERF_MODEL}/performance</loc>" not in dashboard.sitemap_models_xml(_settings())

    # At equal counts, newest last_seen wins. The other host has left the catalog.
    canonical = next(row for row in rows if row.get("provider") == "google-ai-studio")
    canonical["throughput_sample_count"] = 3
    rows.append(_timed_row("former-host", 180))
    body = dashboard.public_model_section_html(_settings(), _PERF_MODEL, "performance")
    assert body and "2 measured hosts" in body
    assert "Google AI Studio at 950 tok/s" in body and "135 tok/s" not in body
    assert "/providers/former-host" not in body
    page = BeautifulSoup(body, "html.parser")
    assert len(page.select(".leaderboard-table tbody tr")) == 2
    assert len(page.select('figure a[href="/providers/google-ai-studio"]')) == 2
    assert len(page.select(".performance-row")) == 4
    assert all("former-host" in chart.get_text() for chart in page.select("figure"))
    assert 'content="noindex,follow"' not in body
    assert f"/models/{_PERF_MODEL}/performance</loc>" in dashboard.sitemap_models_xml(_settings())

    canonical["last_seen"] = "2026-12-09T16:00:00+02:00"  # 14:00 UTC, earlier than the alias.
    body = dashboard.public_model_section_html(_settings(), _PERF_MODEL, "performance")
    assert body and "135 tok/s" in body and "950 tok/s" not in body


@pytest.mark.parametrize("elapsed", [None, 1000])
def test_mixed_legacy_speed_is_never_a_timed_comparison(
    monkeypatch: pytest.MonkeyPatch, elapsed: int | None,
) -> None:
    from tests.test_leaderboard import _sample
    from trusted_router import dashboard
    from trusted_router.synthetic.leaderboard import aggregate_leaderboard

    snapshot = aggregate_leaderboard([
        _sample(provider="lyceum", model=_PERF_MODEL, source="synthetic_throughput",
                elapsed_milliseconds=6000, output_tokens=240),
        _sample(provider="lyceum", model=_PERF_MODEL, source="synthetic_throughput", tps=4000,
                elapsed_milliseconds=elapsed, output_tokens=0),
    ])
    assert snapshot["models"][0]["p50_tokens_per_second"] == 2020
    assert snapshot["models"][0]["p50_completion_ms"] is None
    snapshot["models"].append(_timed_row("inceptron", 120))
    monkeypatch.setattr(dashboard, "performance_snapshot", lambda **kw: (snapshot, "7d"))
    body = dashboard.public_model_section_html(_settings(), _PERF_MODEL, "performance")
    assert body and "2020 tok/s" not in body and "Fastest measured host" not in body
    assert 'content="noindex,follow"' in body
    snapshot["models"].append(_timed_row("pearl", 80))
    body = dashboard.public_model_section_html(_settings(), _PERF_MODEL, "performance")
    assert body and "Inceptron at 120 tok/s" in body
    page = BeautifulSoup(body, "html.parser")
    assert len(page.select(".performance-row")) == 4
    assert not page.select('figure a[href="/providers/lyceum"]')
    assert page.select_one('.leaderboard-table a[href="/providers/lyceum"]')


@pytest.mark.parametrize("models", [None, {}, "invalid", [
    {"provider": "lyceum"}, 42, {"model": [], "provider": "lyceum"},
    {"model": "  ", "provider": "lyceum"}, {"model": _PERF_MODEL, "provider": []},
    _timed_row("wafer", 999, throughput_sample_count="bad"),
    _timed_row("wafer", 999, sample_count=-1),
    _timed_row("pearl", 999, p50_completion_ms=-0.5),
    _timed_row("pearl", 999, p50_completion_ms="bad"),
    _timed_row("engy", 999, p50_tokens_per_second=float("nan")),
    _timed_row("lyceum", 140), _timed_row("inceptron", 120),
]])
def test_malformed_weekly_rows_are_isolated(monkeypatch, models) -> None:
    from trusted_router import dashboard, measured

    settings = _settings().model_copy(update={"environment": "local"})
    weekly = {"generated_at": datetime.now(UTC).isoformat(), "providers": []}
    if models is not None:
        weekly["models"] = models
    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=lambda _: weekly))
    monkeypatch.setattr(measured._EVIDENCE_CACHE, "entry", None)
    monkeypatch.setattr(measured, "measured_snapshot", lambda **kw: {"models": [], "providers": []})
    monkeypatch.setattr(dashboard, "_public_models_for_seo", lambda: [dashboard.MODELS[_PERF_MODEL]])
    snapshot, window = measured.performance_snapshot()
    assert window == "7d"
    assert snapshot["models"] == (models[-2:] if isinstance(models, list) else [])
    assert dashboard.public_leaderboard_html(settings, weekly)
    assert dashboard.public_model_detail_html(settings, _PERF_MODEL)
    assert dashboard.public_model_section_html(settings, _PERF_MODEL, "pricing")
    body = dashboard.public_model_section_html(settings, _PERF_MODEL, "performance")
    assert body and ("140 tok/s" in body) == bool(snapshot["models"])
    sitemap = dashboard.sitemap_models_xml(settings)
    assert (f"/models/{_PERF_MODEL}/performance</loc>" in sitemap) == bool(snapshot["models"])


@pytest.mark.parametrize("eligible", [False, True])
def test_all_performance_hrefs_follow_the_sitemap(monkeypatch, eligible) -> None:
    from tests.test_leaderboard import _sample
    from trusted_router import dashboard, measured
    from trusted_router.synthetic.leaderboard import aggregate_leaderboard

    settings = _settings()
    flash = "abliteration/abliterated-model-large-flash"
    uncensored = "benthecarman/deepseek-v4.1-flash-1214-uncensored"
    gemini = "google/gemini-3.6-flash"
    kimi = "moonshotai/kimi-k2.7-code"
    latency = ["moonshotai/kimi-k2.6", gemini, "openai/gpt-5.4-nano"]
    ids = [flash, uncensored, kimi, *latency]
    daily = aggregate_leaderboard([
        _sample(provider="lyceum", model=model) for model in ids for _ in range(24)
    ])
    monkeypatch.setattr(measured, "measured_snapshot", lambda **kw: daily)
    snapshot = Mock(return_value=({"models": daily["models"] if eligible else []}, "7d"))
    monkeypatch.setattr(dashboard, "performance_snapshot", snapshot)
    monkeypatch.setattr(dashboard, "_public_models_for_seo", lambda: [dashboard.MODELS[m] for m in ids])
    sitemap = dashboard.sitemap_models_xml(settings)

    def check(html, locations, text):
        assert html and text in html
        page = BeautifulSoup(html, "html.parser")
        link = 'a[href*="/models/"][href$="/performance"]'
        total = 0
        for location, targets in locations.items():
            paths = [f"/models/{m}/performance" for m in targets]
            expected = [path for path in paths if f"{path}</loc>" in sitemap]
            assert expected == (paths if eligible else [])
            actual = [a["href"] for a in page.select(f"{location} {link}")]
            assert sorted(actual) == sorted(expected), location
            total += len(expected)
        assert len(page.select(link)) == total

    check(dashboard.public_model_detail_html(settings, flash), {
        ".md-note": [flash],
        ".md-more-data": [flash],
    }, "measured Large Flash latency")
    check(dashboard.public_model_section_html(settings, flash, "benchmarks"), {
        ".section-tabs": [flash],
        ".seo-two-col > div:first-child": [flash],
        ".seo-two-col > div:last-child": [flash],
    }, "TrustedRouter performance page")
    for render in (dashboard.public_provider_detail_html, dashboard.public_provider_performance_html):
        snapshot.reset_mock()
        check(render(settings, "lyceum"), {".leaderboard-table": ids}, flash)
        snapshot.assert_called_once_with(test_mode=True)
    snapshot.reset_mock()
    check(dashboard.public_leaderboard_html(settings, daily), {
        ".lb-hero": [flash, uncensored],
        "#lb-models": ids,
    }, "Abliterated Large Flash performance")
    snapshot.assert_called_once_with(test_mode=True)
    for key, targets, text in [
        ("uncensored-ai-models", [flash], "performance page"),
        ("llm-provider-latency-benchmarks", latency, "GPT Nano performance"),
        ("gemini-flash-alternative", [gemini], "Gemini measurements"),
        ("kimi-k2-api", [kimi], "Kimi performance"),
    ]:
        snapshot.reset_mock()
        html = dashboard.public_page_html(settings, key)
        check(html, {"body": targets}, text)
        if key == "gemini-flash-alternative":
            assert ('<span class="card-link">Open performance</span>' in html) == eligible
        snapshot.assert_called_once_with(test_mode=True)
