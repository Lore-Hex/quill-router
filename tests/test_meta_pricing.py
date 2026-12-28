from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.providers import _direct_openai, meta


def pricing_html() -> str:
    return """<h3>Standard tier</h3><p>Models: muse-spark-1.1, muse-spark-1.2, muse-spark-1.3</p>
    <table><tr><th>Usage</th><th>Price per 1M tokens</th></tr>
    <tr><td>Cached input</td><td>$0.15</td></tr>
    <tr><td>Input</td><td>$1.25</td></tr><tr><td>Output</td><td>$4.25</td></tr></table>
    <h3>Contributor tier</h3><p>muse-spark-1.3-contributor</p>
    <table><tr><td>Input</td><td>$0.10</td></tr><tr><td>Output</td><td>$0.20</td></tr></table>"""


def test_meta_prices_are_first_party_standard_rates() -> None:
    prices = meta._parse_prices(pricing_html())
    assert set(prices) == set(meta.EXPECTED_MODELS)
    for price in prices.values():
        assert price.prompt_micro_per_m == 1_250_000
        assert price.completion_micro_per_m == 4_250_000
        assert price.tiers[0].prompt_cached_micro_per_m == 150_000


@pytest.mark.parametrize("old,new", [
    ("Standard tier", "Other tier"), ("Price per 1M tokens", "Price per token"),
    ("$1.25", "$0"), ("$1.25", "$NaN"), ("$1.25", "$-1"),
    ("$1.25", "$1.0000001"), ("$0.15", "$2.00"),
    ("muse-spark-1.2,", ""), ("muse-spark-1.1,", "muse-spark-1.1-contributor,"),
    ("<tr><td>Output</td><td>$4.25</td></tr>", ""),
])
def test_meta_price_changes_fail_closed(old: str, new: str) -> None:
    with pytest.raises(RuntimeError):
        meta._parse_prices(pricing_html().replace(old, new))


def test_duplicate_standard_section_fails_closed() -> None:
    with pytest.raises(RuntimeError):
        meta._parse_prices(pricing_html() * 2)


def model_pricing_html() -> str:
    return """<h3>Standard mode</h3><p>No training.</p>
    <h3>Contributor mode</h3><p>Training allowed.</p><h2>Model pricing</h2>
    <h3>Other model</h3><p>unreviewed</p>
    <table><tr><th>Usage</th><th>Standard mode (per 1M tokens)</th></tr>
    <tr><td>Input</td><td>$4</td></tr><tr><td>Output</td><td>$20</td></tr></table>
    <h3>Muse Spark</h3><p>Standard: muse-spark-1.1, muse-spark-1.2, muse-spark-1.3.
    Contributor: muse-spark-1.3-contributor, muse-spark-1.2-contributor.</p>
    <table><tr><th>Usage</th><th>Standard mode (per 1M tokens)</th><th>Contributor mode (per 1M tokens)</th></tr>
    <tr><td>Cached input</td><td>$0.15</td><td>$0.002</td></tr>
    <tr><td>Input</td><td>$1.25</td><td>$0.10</td></tr>
    <tr><td>Output</td><td>$4.25</td><td>$0.20</td></tr></table>
    <h2>Rate limits</h2>"""


def test_model_pricing_selects_spark_standard_column() -> None:
    assert meta._parse_prices(model_pricing_html()) == meta._parse_prices(pricing_html())


def test_model_pricing_uses_headers_not_column_position() -> None:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(model_pricing_html(), "html.parser")
    for row in soup.select("table")[-1].select("tr"):
        cells = row.find_all(["th", "td"])
        row.append(cells[1].extract())
    assert meta._parse_prices(str(soup)) == meta._parse_prices(pricing_html())


@pytest.mark.parametrize("old,new", [
    ("<h3>Muse Spark</h3>", "<h3>Another model</h3>"),
    ("Standard mode (per 1M tokens)", "Standard mode (per token)"),
    ("Contributor mode (per 1M tokens)", "Standard mode (per 1M tokens)"),
    ("muse-spark-1.1,", "muse-spark-1.1-contributor,"),
    ("$1.25", "$NaN"), ("$1.25", "$0"), ("$1.25", "$1.0000001"),
    ("$0.15", "$2"),
    ("<tr><td>Output</td><td>$4.25</td><td>$0.20</td></tr>", ""),
])
def test_model_pricing_changes_fail_closed(old: str, new: str) -> None:
    with pytest.raises(RuntimeError):
        meta._parse_prices(model_pricing_html().replace(old, new))


def standard_only_html() -> str:
    """The page since Contributor mode left the Model API (December 2026)."""
    return """<h2>Pricing modes</h2><h3>Contributor mode is no longer available on Model API</h3>
    <p>muse-spark-1.3-contributor was removed.</p><h2>Model pricing</h2>
    <h3>Muse Wonder</h3><p>muse-wonder-1.0</p>
    <table><tr><th>Usage</th><th>Standard mode (per 1M tokens)</th></tr>
    <tr><td>Cached input</td><td>$0.20</td></tr>
    <tr><td>Input</td><td>$4.00</td></tr><tr><td>Output</td><td>$20.00</td></tr></table>
    <h3>Muse Spark</h3><p>muse-spark-1.3, muse-spark-1.2, muse-spark-1.1</p>
    <table><tr><th>Usage</th><th>Standard mode (per 1M tokens)</th></tr>
    <tr><td>Cached input</td><td>$0.15</td></tr>
    <tr><td>Input</td><td>$1.25</td></tr><tr><td>Output</td><td>$4.25</td></tr></table>"""


def test_tables_without_the_contributor_column_keep_the_standard_rates() -> None:
    prices = meta._parse_prices(standard_only_html())
    assert prices.pop("meta/muse-wonder").tiers == [meta.PriceTier(None, 4_000_000, 20_000_000, 200_000)]
    assert prices == meta._parse_prices(pricing_html())


@pytest.mark.parametrize("column", [
    "Contributor mode (per 1M tokens)", "Batch mode (per 1M tokens)", "Standard mode (per token)",
])
def test_a_lone_column_that_is_not_the_standard_rate_fails_closed(column: str) -> None:
    with pytest.raises(RuntimeError):
        meta._parse_prices(standard_only_html().replace("Standard mode (per 1M tokens)", column))


def test_an_unknown_second_column_fails_closed() -> None:
    html = model_pricing_html().replace("Contributor mode (per 1M tokens)", "Batch mode (per 1M tokens)")
    with pytest.raises(RuntimeError):
        meta._parse_prices(html)


def test_duplicate_model_pricing_fails_closed() -> None:
    with pytest.raises(RuntimeError):
        meta._parse_prices(model_pricing_html() * 2)


@pytest.mark.parametrize("healthy", [True, False])
def test_direct_discovery_requires_usage_and_never_admits_contributor_or_media(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, healthy: bool,
) -> None:
    catalog = _direct_openai.DirectOpenAIProvider(meta.CATALOG.spec, manifest_path=tmp_path / "meta.json")
    monkeypatch.setenv("META_API_KEY", "meta-test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "must-not-use")
    rows = [{"id": native} for native in meta.EXPLICIT_MODEL_MAP]
    rows.extend({"id": native} for native in ("muse-spark-1.3-contributor", "muse-image-1.0", "sam-3.1", "muse-voice-transcribe-1.0", "muse-spark-9.9"))
    calls: list[dict[str, Any]] = []

    def fetch(url: str, **kwargs: Any) -> dict[str, Any]:
        assert url == "https://api.meta.ai/v1/models"
        assert kwargs["extra_headers"] == {"Authorization": "Bearer meta-test-key"}
        return {"data": rows}

    def canary(**kwargs: Any) -> bool:
        calls.append(kwargs)
        assert kwargs["base_url"] == meta.BASE_URL
        assert kwargs["api_key"] == "meta-test-key"
        assert kwargs["require_usage"] and kwargs["require_message"]
        assert kwargs["expected_content"] == "PONG"
        assert kwargs["max_tokens"] == 512
        assert kwargs["extra_body"] == {"reasoning_effort": "minimal"}
        return healthy

    monkeypatch.setattr(_direct_openai, "fetch_json", fetch)
    monkeypatch.setattr(meta, "fetch_html", lambda _url: pricing_html())
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", canary)
    result = catalog.fetch()
    catalog.write_provider_manifest(result)
    data = json.loads(catalog.manifest_path.read_text())
    assert {row["id"] for row in data["models"]} == set(meta.EXPECTED_MODELS)
    assert len(calls) == 3
    for row in data["models"]:
        assert row["upstream_id"] in meta.EXPLICIT_MODEL_MAP
        assert row["routable"] is healthy
        assert row["context_length"] == 1_048_576
        assert row["input_modalities"] == ["text", "image"]


def test_openrouter_key_cannot_replace_missing_meta_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("META_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "must-not-use")
    with pytest.raises(RuntimeError, match="META_API_KEY"):
        meta.fetch()


def test_wonder_and_ember_use_their_own_standard_rates() -> None:
    # Deliberately place the long-context column first.
    html = pricing_html() + """<h3>Muse Wonder</h3><p>muse-wonder-1.0</p>
    <table><tr><th>Usage</th><th>Contributor mode (per 1M tokens)</th><th>Standard mode (per 1M tokens)</th></tr>
    <tr><td>Cached input</td><td>Not available</td><td>$0.20</td></tr>
    <tr><td>Input</td><td>Not available</td><td>$4.00</td></tr><tr><td>Output</td><td>Not available</td><td>$20.00</td></tr></table>
    <h3>Muse Ember</h3><p>muse-ember-1.0</p><table>
    <tr><th>Usage</th><th>Over 200K input tokens (per 1M tokens)</th><th>Up to 200K input tokens (per 1M tokens)</th></tr>
    <tr><td>Cached input</td><td>$0.012</td><td>$0.004</td></tr><tr><td>Input</td><td>$0.30</td><td>$0.10</td></tr>
    <tr><td>Output</td><td>$1.50</td><td>$0.50</td></tr></table>"""
    prices = meta._parse_prices(html)
    assert prices["meta/muse-wonder"].tiers == [meta.PriceTier(None, 4_000_000, 20_000_000, 200_000)]
    ember = prices["meta/muse-ember"].tiers
    assert ember == [meta.PriceTier(200_000, 100_000, 500_000, 4_000), meta.PriceTier(None, 300_000, 1_500_000, 12_000)]
    for changed in (html.replace("muse-ember-1.0", "muse-ember-1.0-contributor"), html.replace("Over 200K", "Over 500K"), html.replace("$0.012", "Not available")):
        with pytest.raises(RuntimeError):
            meta._parse_prices(changed)


def test_committed_ember_prepaid_tier_changes_after_200k() -> None:
    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.pricing import select_price_tier

    endpoint, = (e for e in MODEL_ENDPOINTS.values() if e.provider == "meta" and e.model_id == "meta/muse-ember" and not e.is_byok)
    short, long = (select_price_tier(endpoint.price_tiers, n) for n in (200_000, 200_001))
    assert (short.prompt_price_microdollars_per_million_tokens, short.completion_price_microdollars_per_million_tokens) == (105_500, 527_500)
    assert (long.prompt_price_microdollars_per_million_tokens, long.completion_price_microdollars_per_million_tokens) == (316_500, 1_582_500)


def test_two_ember_tables_are_bound_to_versions_not_position() -> None:
    v11 = """<p>Muse Ember 1.1 (<code>muse-ember-1.1</code>) rates:</p><div><table>
    <tr><th>Usage</th><th>Standard mode (per 1M tokens)</th></tr>
    <tr><td>Input</td><td>$0.07</td></tr><tr><td>Output</td><td>$0.35</td></tr>
    <tr><td>Cached input</td><td>$0.002</td></tr></table></div>"""
    v10 = """<p><code>muse-ember-1.0</code> has two price tiers.</p><div><table>
    <tr><th>Usage</th><th>Over 200K input tokens (per 1M tokens)</th><th>Up to 200K input tokens (per 1M tokens)</th></tr>
    <tr><td>Input</td><td>$0.30</td><td>$0.10</td></tr><tr><td>Output</td><td>$1.50</td><td>$0.50</td></tr>
    <tr><td>Cached input</td><td>$0.012</td><td>$0.004</td></tr></table></div>"""
    prefix = pricing_html() + "<h3>Muse Ember</h3>"
    for tables in (v11 + v10, v10 + v11):
        prices = meta._parse_prices(prefix + tables, now=meta.EMBER_PAID_FROM)
        assert prices[meta.EMBER_11].tiers == [meta.PriceTier(None, 70_000, 350_000, 2_000)]
        assert len(prices["meta/muse-ember"].tiers) == 2
        assert meta.EMBER_11 not in meta._parse_prices(prefix + tables, now=datetime(2026, 12, 15, tzinfo=UTC))
        assert meta.EMBER_11 not in meta._parse_prices(prefix + "<p>1.1 is free for launch</p>" + tables, now=meta.EMBER_PAID_FROM)
    for bad in (v10 + v11 + v11, v10 + v11.replace("muse-ember-1.1", "muse-ember-1.0"), v11):
        with pytest.raises(RuntimeError):
            meta._parse_prices(prefix + bad, now=meta.EMBER_PAID_FROM)
