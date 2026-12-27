from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.providers import _direct_openai, tencent
from tests import catalog_vehicles
from trusted_router.provider_lifecycle import (
    TENCENT_OFF_PEAK_PRICES,
    ProviderPrice,
    provider_model_retired,
    provider_price_microdollars,
    provider_pricing_schedule,
)

FIXTURES = Path(__file__).parent / "fixtures/pricing"


def prices_html() -> str:
    return (FIXTURES / "tencent_pricing_2026-09-29.html").read_text()


def models_html() -> str:
    return (FIXTURES / "tencent_models_2026-09-29.html").read_text()


def test_tencent_uses_singapore_usd_not_cheaper_guangzhou_prices() -> None:
    prices = tencent.parse_prices(prices_html())
    assert prices["glm-5.3"].prompt_micro_per_m == 1_400_000
    assert prices["glm-5.3-flash"].completion_micro_per_m == 500_000
    assert prices["mimo-v2.6-pro"].tiers[0].prompt_cached_micro_per_m == 3_600
    assert prices["hy3"].prompt_micro_per_m == 132_000
    tiers = prices["minimax-m3"].tiers
    assert [t.max_prompt_tokens for t in tiers] == [512_000, None]
    assert [t.completion_micro_per_m for t in tiers] == [1_200_000, 2_400_000]
    assert prices["deepseek-v4.1-flash"].prompt_micro_per_m == 150_000
    assert all("vendor direct" not in key for key in prices)


def test_tencent_step5_october_price_matches_published_singapore_tariff() -> None:
    prices = tencent.parse_prices(
        (FIXTURES / "tencent_singapore_prices_2026-10-12.html").read_text(),
    )
    step = prices["step 5 preview"]
    assert step.prompt_micro_per_m == 1_000_000
    assert step.completion_micro_per_m == 2_700_000
    assert step.tiers[0].prompt_cached_micro_per_m == 50_000


def test_tencent_accepts_the_api_parameter_column() -> None:
    # Refresh run 42864346256 (2026-11-10) held Tencent: the Singapore table
    # gained a "Model (API Parameter)" second column.
    html = (FIXTURES / "tencent_singapore_prices_2026-11-10.html").read_text()
    prices = tencent.parse_prices(html)
    assert prices["glm-5.3"].prompt_micro_per_m == 1_400_000
    assert prices["hy4"].prompt_micro_per_m == 834_000
    assert [t.completion_micro_per_m for t in prices["minimax-m3"].tiers] == [1_200_000, 2_400_000]
    assert prices["deepseek-v4.1-flash"].prompt_micro_per_m == 150_000
    # Explicit cache-write tariffs still exclude the model; vendor-direct rows stay out.
    assert "kimi k3.1 pro" not in prices
    assert all("vendor direct" not in key for key in prices)
    # Only that exact column is dropped; any other new column still fails closed.
    with pytest.raises(ValueError, match="unexpected pricing columns"):
        tencent.parse_prices(html.replace("Model (API Parameter)", "Model (Region)"))


@pytest.mark.parametrize("old,new", [
    ("Singapore", "Somewhere"), ("USD / million tokens", "CNY / million tokens"),
    ("Input length 512k+", "Input length 256k+"),
])
def test_tencent_rejects_ambiguous_pricing(old: str, new: str) -> None:
    with pytest.raises(ValueError):
        tencent.parse_prices(prices_html().replace(old, new))


def test_tencent_rowspans_support_standard_html_and_vendor_placeholders() -> None:
    from bs4 import BeautifulSoup
    for placeholder in ("", '<td rowspan="0"></td>'):
        html = f'<table><tr><td rowspan="2">model</td><td>1</td></tr><tr>{placeholder}<td>2</td></tr></table>'
        table = BeautifulSoup(html, "html.parser").find("table")
        assert table is not None
        assert tencent._rows(table) == [["model", "1"], ["model", "2"]]


def test_tencent_capabilities_do_not_mix_media_or_retiring_models() -> None:
    models = tencent.parse_models(models_html())
    assert models["mimo-v2.6-pro"]["context_length"] == 1_048_576
    assert models["hy3"]["context_length"] == 262_144
    assert models["glm-5.3-flash"]["input_modalities"] == ["text", "image"]
    assert "function-calling" in models["glm-5.3-flash"]["supported_features"]
    assert "hy-image-v3" not in models
    assert "glm-5" not in models
    assert "deepseek/deepseek-flash" not in models


@pytest.mark.live_catalog
def test_tencent_manifest_credits_route_only_priced_canary_successes() -> None:
    from trusted_router import tencent_media
    from trusted_router.catalog import PROVIDERS

    rows = json.loads(tencent.MANIFEST_PATH.read_text())["models"]
    # Scheduled retirements drop a route from the registry once they take effect.
    eligible = {
        row["id"]: row for row in rows
        if row.get("routable") is True
        and not provider_model_retired("tencent", row["id"], row.get("upstream_id"))
    }
    # Account canaries gate our Credits key, not a customer's BYOK entitlement.
    endpoints = [
        e for e in catalog_vehicles.registry_endpoints().values()
        if e.provider == "tencent" and e.usage_type == "Credits"
    ]
    assert eligible
    assert {e.model_id for e in endpoints} == set(eligible)
    image_prices = {
        "tencent/hy-image-v3.5-preview": 24_000,
        "tencent/hy-image-v3.5": 24_000,
        "tencent/seedream-image-v5.0-flash": 18_000,
        "tencent/seedream-image-v5.5": 20_000,
    }
    for endpoint in endpoints:
        row = eligible[endpoint.model_id]
        assert endpoint.upstream_id == row["upstream_id"]
        if endpoint.model_id in tencent_media.METERED:
            assert row["endpoints"] == (["videos"] if endpoint.model_id in tencent_media.VIDEO else ["images"])
            assert row["output_token_price_per_m"] == 1_600_000
            assert endpoint.prompt_price_microdollars_per_million_tokens == 0
            assert endpoint.completion_price_microdollars_per_million_tokens == 1_688_000
            continue
        if endpoint.model_id == tencent_media.MUREKA:
            assert row["endpoints"] == ["audio/music"]
            assert row["fixed_request_price_microdollars"] == 150_000
            assert endpoint.prompt_price_microdollars_per_million_tokens == 0
            assert endpoint.completion_price_microdollars_per_million_tokens == 0
            continue
        if endpoint.model_id in image_prices:
            assert row["endpoints"] == ["images"]
            assert row["fixed_output_price_microdollars"] == {"1k": image_prices[endpoint.model_id]}
            assert endpoint.prompt_price_microdollars_per_million_tokens == 0
            assert endpoint.completion_price_microdollars_per_million_tokens == 0
            continue
        assert endpoint.prompt_price_microdollars_per_million_tokens > 0
        if endpoint.upstream_id in {
            "kinfra-text-embedding-0.6b", "kinfra-text-embedding-4b",
            "kinfra-vl-embedding-2b", "kinfra-vl-embedding-8b",
        }:
            from trusted_router.catalog import MODELS
            model = MODELS[endpoint.model_id]
            assert row["endpoints"] == ["embeddings"] and row["model_type"] == "embedding"
            assert model.supports_embeddings and not model.supports_chat and not model.supports_messages
            assert endpoint.completion_price_microdollars_per_million_tokens == 0
            continue
        assert endpoint.completion_price_microdollars_per_million_tokens > 0
    provider = PROVIDERS["tencent"]
    assert provider.supports_prepaid and provider.supports_byok
    assert provider.provider_e2ee is not True
    assert provider.provider_confidential_compute is not True
    assert provider.provider_zero_data_retention is not True


@pytest.mark.parametrize("canary_ok,operator_held,expected_usage", [
    (True, False, {"Credits", "BYOK"}),
    (False, False, {"BYOK"}),
    (True, True, set()),
    (False, True, set()),
])
def test_tencent_refreshed_snapshot_preserves_usage_scoped_canary_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    canary_ok: bool, operator_held: bool, expected_usage: set[str],
) -> None:
    from trusted_router import catalog_ingest, provider_contracts

    model_id = "minimax/minimax-m3"
    upstream_id = "minimax-m3"
    manifest_dir = tmp_path / "provider_models"
    manifest_dir.mkdir()
    (manifest_dir / "tencent.json").write_text(json.dumps({
        "provider": "tencent",
        "models": [{
            "id": model_id, "upstream_id": upstream_id, "routable": canary_ok,
            **({"routable_reason": "provider-canary-failed"} if not canary_ok else {}),
        }],
    }))
    snapshot = tmp_path / "snapshot.json"
    # A refresh retains known prices even when our account's canary failed.
    snapshot.write_text(json.dumps({"models": [{
        "id": model_id,
        "endpoints": [{
            "tr_provider_slug": "tencent", "model_id": upstream_id,
            "pricing": {"prompt": "0.0000003", "completion": "0.0000012"},
        }],
    }]}))
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", manifest_dir)
    monkeypatch.setattr(catalog_ingest, "_INGEST_PATH", snapshot)
    if operator_held:
        monkeypatch.setattr(
            provider_contracts, "OPERATOR_HELD_PROVIDER_MODELS",
            provider_contracts.OPERATOR_HELD_PROVIDER_MODELS | {("tencent", model_id)},
        )
    _, endpoints = catalog_ingest._ingested_models_and_endpoints()
    assert {endpoint.usage_type for endpoint in endpoints.values()} == {"Credits", "BYOK"}
    retained = catalog_ingest._filter_unserved_provider_endpoints(endpoints)
    assert {endpoint.usage_type for endpoint in retained.values()} == expected_usage
    assert len(retained) == len(expected_usage)
    assert all(endpoint.upstream_id == upstream_id for endpoint in retained.values())
    assert all(
        endpoint.prompt_price_microdollars_per_million_tokens > 0
        and endpoint.completion_price_microdollars_per_million_tokens > 0
        for endpoint in retained.values()
    )


def test_tencent_discovery_joins_exact_catalog_prices_and_canaries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("TENCENT_API_KEY", "test-key")
    monkeypatch.setattr(tencent.CATALOG, "manifest_path", tmp_path / "tencent.json")
    monkeypatch.setattr(tencent, "fetch_html", lambda url: models_html() if url == tencent.MODELS_DOC_URL else prices_html())
    rows = [
        {"id": "hy3", "status": "online"},
        {"id": "glm-5.3-flash", "status": "online"},
        {"id": "mimo-v2.6-pro", "status": "online"},
        {"id": "deepseek-v4-pro-0813", "status": "online"},
        {"id": "deepseek-v4-flash", "status": "discontinued"},
        {"id": "glm-5.1", "status": "pre-offline"},
        {"id": "hy-image-v3", "status": "online"},
        {"id": "hy-image-v3.5-preview", "status": "online"},
        {"id": "hy999-unpriced", "status": "online"},
    ]
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": rows})
    probes: list[dict[str, Any]] = []

    def probe(**kwargs: Any) -> bool:
        probes.append(kwargs)
        return kwargs["model"] != "glm-5.3-flash"

    monkeypatch.setattr(_direct_openai, "probe_openai_chat", probe)
    result = tencent.fetch()
    assert set(result.prices) == {"tencent/hy3", "z-ai/glm-5.3-flash", "xiaomi/mimo-v2.6-pro", "deepseek/deepseek-v4-pro-0813"}
    assert {p["model"] for p in probes} == {"hy3", "glm-5.3-flash", "mimo-v2.6-pro"}
    assert all(p["base_url"] == "https://tokenhub-intl.tencentcloudmaas.com/v1" for p in probes)
    assert tencent.CATALOG.discovered_rows["z-ai/glm-5.3-flash"]["routable"] is False
    frozen = tencent.CATALOG.discovered_rows["deepseek/deepseek-v4-pro-0813"]
    assert frozen["routable"] is False
    assert frozen["routable_reason"] == "immutable-release-route-set"
    assert tencent.CATALOG.discovered_rows["xiaomi/mimo-v2.6-pro"]["max_output_tokens"] == 131_072
    assert "function-calling" in tencent.CATALOG.discovered_rows["tencent/hy3"]["supported_features"]
    tencent.write_provider_manifest(result)
    import json
    manifest = json.loads((tmp_path / "tencent.json").read_text())
    assert manifest["provider"] == "tencent"
    image = next(r for r in manifest["models"] if r["id"] == "tencent/hy-image-v3.5-preview")
    assert image["endpoints"] == ["images"] and image["routable"] is True
    assert image["fixed_output_price_microdollars"] == {"1k": 24000}
    assert "input_token_price_per_m" not in image and "output_token_price_per_m" not in image
    next(r for r in rows if r["id"] == "hy-image-v3.5-preview")["status"] = "discontinued"
    assert "test-key" not in json.dumps(manifest)
    probes.clear()
    tencent.fetch()
    assert [p["model"] for p in probes] == ["glm-5.3-flash"]
    assert "tencent/hy-image-v3.5-preview" not in tencent.CATALOG.discovered_rows


# Bodies served for both 1300/78934 and 1300/78937 after intl.cloud.tencent.com
# began to 301 to www.tencentcloud.com: the EdgeOne cookie script from
# 2026-11-19 13:35Z, then the EOJsChallengeSDK interstitial (fetched
# 2026-11-30/12-01; refresh run 46381297398 held on "missing language model
# capabilities table" because it carries neither cookie name).
BOT_CHALLENGE_FIXTURES = (
    "tencent_docs_bot_challenge_2026-11-19.html",
    "tencent_docs_js_challenge_sdk_2026-11-30.html",
)


def bot_challenge_html(fixture: str = BOT_CHALLENGE_FIXTURES[0]) -> str:
    return (FIXTURES / fixture).read_text()


@pytest.mark.parametrize("fixture", BOT_CHALLENGE_FIXTURES)
@pytest.mark.parametrize("challenged", [tencent.MODELS_DOC_URL, tencent.PRICING_URL])
def test_tencent_bot_challenge_holds_with_its_own_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, challenged: str, fixture: str,
) -> None:
    # Refresh runs 44601888558 and 46381297398 held Tencent on "missing
    # language model capabilities table". The page had not changed shape: the
    # docs host answered with a JavaScript bot challenge. Keep failing closed,
    # and say so.
    monkeypatch.setenv("TENCENT_API_KEY", "test-key")
    monkeypatch.setattr(tencent.CATALOG, "manifest_path", tmp_path / "tencent.json")
    pages = {tencent.MODELS_DOC_URL: models_html(), tencent.PRICING_URL: prices_html(), challenged: bot_challenge_html(fixture)}
    monkeypatch.setattr(tencent, "fetch_html", lambda url: pages[url])
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": [{"id": "hy3", "status": "online"}]})
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: True)
    with pytest.raises(ValueError, match="^tencent: documentation host served a JavaScript bot challenge"):
        tencent.fetch()
    assert not (tmp_path / "tencent.json").exists()


@pytest.mark.parametrize("fixture", BOT_CHALLENGE_FIXTURES)
def test_tencent_bot_challenge_is_detected_by_document_fetch(monkeypatch: pytest.MonkeyPatch, fixture: str) -> None:
    monkeypatch.setattr(tencent, "fetch_html", lambda url: bot_challenge_html(fixture))
    with pytest.raises(ValueError, match="^tencent: documentation host served a JavaScript bot challenge"):
        tencent._document(tencent.MODELS_DOC_URL)


def test_tencent_real_documents_are_not_mistaken_for_a_challenge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tencent, "fetch_html", lambda url: models_html())
    assert tencent._document(tencent.MODELS_DOC_URL) == models_html()
    for markers in ("__tst_status EO_Bot_Ssid", "TEOJsChallengeSdk-global.js EOJsChallengeSDK"):
        mentions = models_html() + f"<p>{markers}</p>"
        assert "<table" in mentions
        monkeypatch.setattr(tencent, "fetch_html", lambda url, page=mentions: page)
        assert tencent._document(tencent.MODELS_DOC_URL) == mentions


@pytest.mark.parametrize("body", [
    "<html><body><p>Moved</p></body></html>",
    # One marker of a variant is not that variant's challenge.
    "<html><script src='TEOJsChallengeSdk-global.js'></script></html>",
    "<html><script>document.cookie='__tst_status=1'</script></html>",
])
def test_tencent_tableless_non_challenge_still_reports_missing_table(
    monkeypatch: pytest.MonkeyPatch, body: str,
) -> None:
    monkeypatch.setattr(tencent, "fetch_html", lambda url: body)
    with pytest.raises(ValueError, match="^tencent: missing language model capabilities table$"):
        tencent.parse_models(tencent._document(tencent.MODELS_DOC_URL))


@pytest.mark.parametrize("at,peak", [
    ("2026-09-29T00:59:59Z", False), ("2026-09-29T01:00:00Z", True),
    ("2026-09-29T03:59:59Z", True), ("2026-09-29T04:00:00Z", False),
    ("2026-09-29T06:00:00Z", True), ("2026-09-29T09:59:59Z", True),
    ("2026-09-29T10:00:00Z", False), ("2026-10-03T02:00:00Z", False),
    ("2026-10-04T02:00:00Z", False), ("2026-10-05T02:00:00Z", True),
])
def test_tencent_prices_every_billable_direction_on_its_own_schedule(at: str, peak: bool) -> None:
    for model_id, price in TENCENT_OFF_PEAK_PRICES.items():
        factor = 2 if peak else 1
        assert provider_price_microdollars("tencent", model_id, at=at) == ProviderPrice(
            price.prompt_microdollars_per_million_tokens * factor,
            price.completion_microdollars_per_million_tokens * factor,
            (price.prompt_cached_microdollars_per_million_tokens or 0) * factor,
        )
        schedule = provider_pricing_schedule("tencent", model_id, at=at)
        assert schedule is not None
        assert schedule["current_period"] == ("peak" if peak else "off_peak")
        assert schedule["rate_locked_at"] == "authorization"
        assert schedule["timezone"] == "Asia/Shanghai"
    # Tencent Pro remains its own model and price, not DeepSeek direct's Flash redirect.
    assert provider_price_microdollars("tencent", "deepseek/deepseek-v4-pro-0813", at=at) != provider_price_microdollars("deepseek", "deepseek/deepseek-v4-pro-0813", at=at)
    assert provider_price_microdollars("tencent", "z-ai/glm-5.3", at=at) is None


def test_tencent_billing_uses_authorization_time_not_settlement_time(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.catalog import effective_endpoint
    from trusted_router.catalog_data import ModelEndpoint
    from trusted_router.pricing import _customer_price
    from trusted_router.routes.internal.gateway import _endpoint_cost_microdollars
    endpoint = ModelEndpoint(
        id="deepseek/deepseek-v4.1-flash@tencent:credits",
        model_id="deepseek/deepseek-v4.1-flash", provider="tencent", usage_type="Credits",
        prompt_price_microdollars_per_million_tokens=150_000,
        completion_price_microdollars_per_million_tokens=600_000,
    )
    # Verify the existing cost selector contract rather than introducing a
    # Tencent-specific reserve/settle path.
    peak = effective_endpoint(endpoint, at=datetime(2026, 9, 29, 2, tzinfo=UTC))
    assert peak.prompt_price_microdollars_per_million_tokens == _customer_price(300_000)
    monkeypatch.setattr("trusted_router.provider_lifecycle._utc_now", lambda: datetime(2026, 9, 29, 12, tzinfo=UTC))
    cost = _endpoint_cost_microdollars(endpoint, 1_000_000, 1_000_000, effective_at=datetime(2026, 9, 29, 2, tzinfo=UTC))
    assert cost == _customer_price(300_000) + _customer_price(1_200_000)
