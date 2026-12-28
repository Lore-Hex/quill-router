from __future__ import annotations

from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.public import (
    LEADERBOARD_RECENT_WINDOW_MINUTES,
    LEADERBOARD_SAMPLE_LIMIT,
    _status_page_html,
)
from trusted_router.storage import STORE, ProviderBenchmarkSample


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


def _seed(provider: str, model: str, ttft: int, ttfb: int) -> None:
    for index in range(3):
        STORE.record_provider_benchmark(
            ProviderBenchmarkSample(
                id=f"bench-page-{provider}-{model}-{ttft}-{index}",
                model=model,
                provider=provider,
                provider_name=provider.title(),
                status="success",
                usage_type="Credits",
                streamed=True,
                first_token_milliseconds=ttft,
                ttfb_milliseconds=ttfb,
                speed_tokens_per_second=250.0,
                source="synthetic",
            )
        )
    STORE.record_provider_benchmark(
        ProviderBenchmarkSample(
            id=f"bench-page-throughput-{provider}-{model}",
            model=model,
            provider=provider,
            provider_name=provider.title(),
            status="success",
            usage_type="Credits",
            streamed=True,
            output_tokens=200,
            elapsed_milliseconds=1000,
            speed_tokens_per_second=9000.0,
            source="synthetic_throughput",
        )
    )


def _seed_excluded(provider: str, model: str) -> None:
    STORE.record_provider_benchmark(
        ProviderBenchmarkSample(
            id=f"bench-page-excluded-{provider}-{model}",
            model=model,
            provider=provider,
            provider_name=provider.title(),
            status="unsupported",
            usage_type="Credits",
            streamed=True,
            error_type="unsupported_route",
            error_status=400,
            source="synthetic",
        )
    )


def test_leaderboard_page_renders_measurements() -> None:
    client = TestClient(create_app(_settings(), init_observability=False))
    # Seed after app creation: the route reads STORE at request time, and app
    # construction may reset the in-memory store.
    _seed("cerebras", "meta/llama-3.3-70b", ttft=120, ttfb=80)
    STORE.record_provider_benchmark(
        ProviderBenchmarkSample(
            id="short-reply", model="meta/llama-3.3-70b", provider="cerebras",
            provider_name="Cerebras", status="success", usage_type="Credits",
            streamed=True, source="synthetic_throughput", output_tokens=16, elapsed_milliseconds=243,
        )
    )
    resp = client.get("/leaderboard")
    assert resp.status_code == 200
    body = resp.text
    assert "Provider &amp; model performance" in body
    assert "30-day window" in body
    assert 'href="/leaderboard" data-lb-window aria-current="page"' in body
    assert "rolling benchmark set of up to 10,000 samples" in client.get("/leaderboard?window=24h").text
    assert "p50 TTFT" in body  # table header
    assert "Effective throughput" in body
    assert "200 tok/s" in body
    assert "3 timed responses with at least 128 output tokens each" in body
    assert "1 below 128 tokens, excluded from throughput" in body
    assert "1 sample, limited evidence" in body
    assert "n=1" not in body
    assert "Ranked by p50 time-to-first-token" in body
    assert "Capacity accepted" in body
    assert "Provider availability" in body
    assert "TTFB" not in body
    assert "time-to-first-byte" not in body.lower()
    assert "cerebras" in body  # seeded provider row
    assert "meta/llama-3.3-70b" in body  # seeded model row
    assert "Limited evidence" in body
    assert "not provider activation, and does not disable routing" in body
    assert ">warming<" not in body
    assert "Not enough measurements in this window to assign a rank" in body


def test_leaderboard_page_separates_config_exclusions_from_errors() -> None:
    client = TestClient(create_app(_settings(), init_observability=False))
    _seed("openai", "openai/o4-mini", ttft=150, ttfb=100)
    _seed_excluded("openai", "openai/o4-mini")

    resp = client.get("/leaderboard")

    assert resp.status_code == 200
    assert "Excluded from provider availability" in resp.text
    assert "unsupported_route" in resp.text
    assert "Unsupported route and probe-configuration rows" in resp.text


def test_leaderboard_in_sitemap() -> None:
    client = TestClient(create_app(_settings(), init_observability=False))
    resp = client.get("/sitemap-core.xml")
    assert resp.status_code == 200
    assert "/leaderboard" in resp.text


def test_leaderboard_uses_a_bounded_full_day_sample_window() -> None:
    assert LEADERBOARD_SAMPLE_LIMIT == 10_000
    assert LEADERBOARD_RECENT_WINDOW_MINUTES == 24 * 60


def test_status_page_surfaces_upstream_provider_errors() -> None:
    # The rotation-probe error data feeds an informational provider-health
    # section on /status (separate from the router-core SLO). Render the page
    # function directly to bypass the HTTP response cache.
    STORE.record_provider_benchmark(
        ProviderBenchmarkSample(
            id="bench-status-err-1",
            model="meta/some-model",
            provider="cerebras",
            provider_name="Cerebras",
            status="error",
            usage_type="Credits",
            streamed=True,
            error_type="http_404",
            source="synthetic",
        )
    )
    html = _status_page_html(_settings(), host="trustedrouter.com")
    assert "Upstream provider health" in html
    assert "rolling benchmark set of up to 10,000 samples" in html
    assert "cerebras" in html
    assert "http_404" in html  # the captured error type is surfaced


def test_status_page_separates_config_exclusions_from_provider_errors() -> None:
    _seed("openai", "openai/o4-mini", ttft=150, ttfb=100)
    _seed_excluded("openai", "openai/o4-mini")

    html = _status_page_html(_settings(), host="trustedrouter.com")

    assert "Config excluded" in html
    assert "unsupported_route" in html
    assert "Unsupported route and probe-configuration rows" in html


def test_status_page_links_wandb_samples_to_coreweave() -> None:
    _seed("wandb", "openai/gpt-oss-120b", ttft=150, ttfb=100)

    html = _status_page_html(_settings(), host="trustedrouter.com")

    assert 'href="/providers/coreweave"' in html
    assert 'href="/providers/wandb"' not in html


def test_status_page_sorts_healthiest_provider_first() -> None:
    _seed("reliable", "reliable/model", ttft=500, ttfb=400)
    _seed("flaky", "flaky/model", ttft=50, ttfb=40)
    STORE.record_provider_benchmark(
        ProviderBenchmarkSample(
            id="bench-page-flaky-error",
            model="flaky/model",
            provider="flaky",
            provider_name="Flaky",
            status="error",
            usage_type="Credits",
            streamed=True,
            error_type="ReadTimeout",
            source="synthetic",
        )
    )

    html = _status_page_html(_settings(), host="trustedrouter.com")

    assert "Ranked by success rate, then p50 TTFT" in html
    assert "<th>p50 TTFT</th>" in html
    assert "500 ms" in html
    assert html.index('href="/providers/reliable"') < html.index(
        'href="/providers/flaky"'
    )
