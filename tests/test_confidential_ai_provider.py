"""Provider-owned availability and exact prices gate Confidential AI routes."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from scripts import check_price_coverage
from scripts.check_price_coverage import _DISCOVERABLE_MANIFEST_PROVIDERS
from scripts.pricing.base import ModelPrice
from scripts.pricing.providers import _direct_openai, confidential_ai
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider
from scripts.pricing.refresh import PROVIDER_SLUGS
from trusted_router.catalog import GATEWAY_PREPAID_PROVIDER_SLUGS, PROVIDERS
from trusted_router.catalog_data import PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_ZERO_RETENTION
from trusted_router.catalog_ingest import _supplemental_provider_models_and_endpoints
from trusted_router.catalog_privacy import endpoint_meets_privacy_requirement
from trusted_router.pricing import _customer_price
from trusted_router.provider_contracts import provider_model_operator_held
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.provider_manifest_policy import EXPIRING_PROVIDER_MANIFEST_SLUGS
from trusted_router.services.inference_errors import default_provider_secret_ref

FLASH = "deepseek/deepseek-v4.1-flash-1017"
LEGACY_FLASH = "deepseek/deepseek-v4-flash-0731"
M3 = "minimax/minimax-m3"
NATIVE_FLASH = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
PRICES = """
<table><tr><th>Model</th><th>Input (per 1M tokens)</th>
<th>Input Cached (per 1M tokens)</th><th>Output (per 1M tokens)</th></tr>
<tr><td>DeepSeek V4.1 Flash</td><td>$0.20</td><td>$0.018</td><td>$0.40</td></tr>
<tr><td>Kimi K3</td><td>$3.00</td><td>$0.30</td><td>$15.00</td></tr>
</table><table><tr><th>GPU</th><th>Per GPU-Hour</th></tr>
<tr><td>H100</td><td>$3.25</td></tr></table>
"""
ROWS = [{"id": NATIVE_FLASH}, {"id": "MiniMaxAI/MiniMax-M3-MXFP8"}]


def test_current_exact_release_joins_published_family_price(tmp_path, monkeypatch):
    native = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
    model = "deepseek/deepseek-v4.1-flash-1017"
    html = PRICES.replace("DeepSeek V4-Flash", "DeepSeek V4.1 Flash")
    catalog = _catalog(tmp_path, monkeypatch, rows=[{"id": native}], html=html)
    result = catalog.fetch()
    assert set(result.prices) == {model}
    assert catalog.upstream_id_map[model] == native
    assert "deepseek/deepseek-v4.1-flash-9999" not in confidential_ai._published_prices(html)


def test_reviewed_migration_quarantines_old_rows_without_remapping_them(tmp_path, monkeypatch):
    catalog = _catalog(tmp_path, monkeypatch, rows=[{"id": NATIVE_FLASH}])
    old_ids = [LEGACY_FLASH, "deepseek/deepseek-v4.1-flash"]
    catalog.manifest_path.write_text(json.dumps({
        "provider": "confidential-ai",
        "models": [{"id": model, "routable": True} for model in old_ids],
    }))
    catalog.write_provider_manifest(catalog.fetch())
    rows = {row["id"]: row for row in json.loads(catalog.manifest_path.read_text())["models"]}
    for model in old_ids:
        assert rows[model]["routable"] is False
        assert rows[model]["routable_reason"] == "provider-model-retired"
    assert rows[FLASH]["upstream_id"] == NATIVE_FLASH
    assert rows[FLASH]["routable"] is True


def test_reviewed_retirements_do_not_bypass_unrelated_mass_prune(tmp_path, monkeypatch):
    catalog = _catalog(tmp_path, monkeypatch, rows=[{"id": NATIVE_FLASH}])
    unrelated = "moonshotai/kimi-k3"
    catalog.manifest_path.write_text(json.dumps({
        "provider": "confidential-ai",
        "models": [
            {"id": unrelated, "routable": True, "missing_since": "2026-01-01"},
        ],
    }))
    catalog.write_provider_manifest(catalog.fetch())
    rows = json.loads(catalog.manifest_path.read_text())["models"]
    assert rows == [{"id": unrelated, "routable": True, "missing_since": "2026-01-01"}]


@pytest.mark.parametrize("model", [LEGACY_FLASH, "deepseek/deepseek-v4.1-flash"])
def test_retired_confidential_ai_ids_do_not_return_via_stale_catalog(model):
    assert provider_model_operator_held("confidential-ai", model)
    assert not provider_model_operator_held("deepseek", model)
    assert not provider_model_operator_held(
        "confidential-ai", "deepseek/deepseek-v4.1-flash-1017"
    )
    native = model.replace("deepseek/", "deepseek-ai/").upper()
    assert provider_model_operator_held("confidential-ai", "stale/alias", native)


def test_exact_input_cached_output_units_and_dated_alias() -> None:
    prices = confidential_ai._published_prices(PRICES)
    assert prices[FLASH] == ModelPrice(200_000, 400_000, prompt_cached_micro_per_m=18_000)
    assert "deepseek/deepseek-v4-flash-9999" not in prices
    assert M3 not in prices
    assert "h100" not in prices


def test_reordered_columns_do_not_swap_cached_and_output_prices() -> None:
    soup = BeautifulSoup(PRICES, "html.parser")
    for tr in soup.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        tr.insert(0, cells[-1].extract())
    assert confidential_ai._published_prices(str(soup)) == confidential_ai._published_prices(PRICES)


def test_status_column_is_not_a_price_or_availability_signal() -> None:
    html = PRICES.replace("<th>Model</th>", "<th>Model</th><th>Status</th>")
    html = html.replace("<td>DeepSeek V4.1 Flash</td>", "<td>DeepSeek V4.1 Flash</td><td>Live</td>")
    html = html.replace("<td>Kimi K3</td>", "<td>Kimi K3</td><td>Request access</td>")
    assert confidential_ai._published_prices(html) == confidential_ai._published_prices(PRICES)


def test_duplicate_price_headers_fail_closed() -> None:
    html = PRICES.replace("<th>Model</th>", "<th>Model</th><th>Input (per 1M tokens)</th>")
    with pytest.raises(RuntimeError, match="duplicate"):
        confidential_ai._published_prices(html)


@pytest.mark.parametrize("bad", ["$NaN", "$Infinity", "$-1", "$oops", "$0.0000001", "$0.21"])
def test_invalid_or_excessive_cached_prices_fail_closed(bad: str) -> None:
    with pytest.raises(RuntimeError, match="confidential-ai"):
        confidential_ai._published_prices(PRICES.replace("$0.018", bad))


@pytest.mark.parametrize(
    "html",
    [
        "",
        PRICES.replace("Input Cached", "Unknown"),
        PRICES.replace("<td>$0.40</td>", ""),
        PRICES + PRICES.replace("$0.40", "$0.80"),
        PRICES.replace("$0.40", "$0.00"),
    ],
)
def test_missing_malformed_or_conflicting_tables_fail_closed(html: str) -> None:
    with pytest.raises(RuntimeError, match="confidential-ai"):
        confidential_ai._published_prices(html)


def _catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    healthy: bool = True,
    rows=None,
    html: str = PRICES,
) -> DirectOpenAIProvider:
    monkeypatch.setenv("CONFIDENTIAL_AI_API_KEY", "test-only-key")
    monkeypatch.setattr(confidential_ai, "fetch_html", lambda url: html)
    monkeypatch.setattr(confidential_ai, "fetch_json", lambda url: {"data": []})

    def fetch(url, *, extra_headers):
        assert url == confidential_ai.URL
        assert extra_headers == {"Authorization": "Bearer test-only-key"}
        return {"data": ROWS if rows is None else rows}

    monkeypatch.setattr(_direct_openai, "fetch_json", fetch)

    def probe(**kwargs):
        assert kwargs["model"] != "MiniMaxAI/MiniMax-M3-MXFP8" or "MiniMax M3" in html
        assert kwargs["base_url"] == confidential_ai.BASE_URL
        return healthy

    monkeypatch.setattr(_direct_openai, "probe_openai_chat", probe)
    return DirectOpenAIProvider(
        replace(confidential_ai.CATALOG.spec), manifest_path=tmp_path / "confidential-ai.json"
    )


def _offer():
    return {
        "id": confidential_ai.NATIVE_1214,
        "hugging_face_id": confidential_ai.NATIVE_1214,
        "is_ready": True,
        "input_modalities": [{"type": "text", "pricing": [
            {"type": "cached_prompt", "unit": "token", "cost_usd": "0.0000000021"},
            {"type": "prompt", "unit": "token", "cost_usd": "0.00000021"},
        ]}],
        "output_modalities": [{"type": "text", "streaming": True, "pricing": [
            {"type": "completion", "unit": "token", "cost_usd": "0.0000011"},
        ]}],
    }


@pytest.mark.parametrize("listed,ready", [(False, True), (True, False), (True, "false")])
def test_1214_requires_both_catalogs(tmp_path, monkeypatch, listed, ready):
    rows = [{"id": NATIVE_FLASH}]
    if listed:
        rows.append({"id": confidential_ai.NATIVE_1214})
    catalog = _catalog(tmp_path, monkeypatch, rows=rows)
    offer = {**_offer(), "is_ready": ready}
    monkeypatch.setattr(confidential_ai, "fetch_json", lambda url: {"data": [offer]})
    assert set(catalog.fetch().prices) == {FLASH}
    assert catalog.upstream_id_map[FLASH] == NATIVE_FLASH


def test_1214_exact_tariff_stays_held_until_gateway_qualification(tmp_path, monkeypatch):
    model, native = confidential_ai.FLASH_1214, confidential_ai.NATIVE_1214
    catalog = _catalog(tmp_path, monkeypatch, rows=[{"id": native}])
    monkeypatch.setattr(confidential_ai, "fetch_json", lambda url: {"data": [_offer()]})
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: pytest.fail("held"))
    result = catalog.fetch()
    assert result.prices == {model: ModelPrice(210_000, 1_100_000, prompt_cached_micro_per_m=2100)}
    catalog.write_provider_manifest(result)
    row, = json.loads(catalog.manifest_path.read_text())["models"]
    assert (row["id"], row["upstream_id"]) == (model, native)
    assert row["routable"] is False
    assert row["routable_reason"] == "provider-route-unavailable"


@pytest.mark.parametrize("bad", ["identity", "unit", "duplicate", "missing", "overpriced", "precision"])
def test_invalid_1214_offer_never_inherits_a_family_price(bad):
    offer = _offer()
    prices = offer["input_modalities"][0]["pricing"]
    if bad == "identity":
        offer["hugging_face_id"] = NATIVE_FLASH
    elif bad == "unit":
        prices[0]["unit"] = "million"
    elif bad == "duplicate":
        prices.append(prices[0])
    elif bad == "missing":
        prices.pop(0)
    elif bad == "overpriced":
        prices[0]["cost_usd"] = "0.01"
    else:
        prices[0]["cost_usd"] = "0.0000000000001"
    with pytest.raises(RuntimeError, match="confidential-ai"):
        confidential_ai._flash_offer({"data": [offer]})


def test_discovery_publishes_only_available_priced_canary_and_preserves_pending(
    tmp_path, monkeypatch
):
    catalog = _catalog(tmp_path, monkeypatch)
    result = catalog.fetch()
    assert set(result.prices) == {FLASH}
    assert catalog.upstream_id_map[FLASH] == NATIVE_FLASH
    catalog.write_provider_manifest(result)
    manifest = json.loads(catalog.manifest_path.read_text())
    rows = {row["id"]: row for row in manifest["models"]}
    assert rows[FLASH].get("routable") is not False
    assert rows[FLASH]["cached_input_token_price_per_m"] == 18_000
    assert rows[M3]["routable"] is False
    assert rows[M3]["routable_reason"] == "price-unavailable"
    assert "moonshotai/kimi-k3" not in rows  # Public waitlist is not availability.


def test_failed_canary_keeps_route_dark(tmp_path, monkeypatch):
    catalog = _catalog(tmp_path, monkeypatch, healthy=False)
    catalog.write_provider_manifest(catalog.fetch())
    rows = json.loads(catalog.manifest_path.read_text())["models"]
    assert all(row["routable"] is False for row in rows)


def test_new_priced_model_is_automatically_discovered(tmp_path, monkeypatch):
    html = PRICES.replace("Kimi K3", "GLM 5.3")
    catalog = _catalog(tmp_path, monkeypatch, rows=[{"id": "zai-org/GLM-5.3"}], html=html)
    assert set(catalog.fetch().prices) == {"z-ai/glm-5.3"}


def test_m3_becomes_eligible_only_when_provider_publishes_price(tmp_path, monkeypatch):
    catalog = _catalog(tmp_path, monkeypatch)
    catalog.write_provider_manifest(catalog.fetch())
    html = PRICES.replace("Kimi K3", "MiniMax M3")
    catalog = _catalog(tmp_path, monkeypatch, html=html)
    result = catalog.fetch()
    assert set(result.prices) == {FLASH, M3}
    catalog.write_provider_manifest(result)
    row = next(r for r in json.loads(catalog.manifest_path.read_text())["models"] if r["id"] == M3)
    assert row["routable"] is True
    assert "routable_reason" not in row


def test_new_price_does_not_clear_hold_without_successful_canary(tmp_path, monkeypatch):
    catalog = _catalog(tmp_path, monkeypatch)
    catalog.write_provider_manifest(catalog.fetch())
    catalog = _catalog(
        tmp_path, monkeypatch, healthy=False, html=PRICES.replace("Kimi K3", "MiniMax M3")
    )
    catalog.write_provider_manifest(catalog.fetch())
    row = next(r for r in json.loads(catalog.manifest_path.read_text())["models"] if r["id"] == M3)
    assert row["routable"] is False
    assert row["routable_reason"] == "provider-canary-failed"


def test_explicit_operator_hold_is_never_cleared_by_a_published_price(tmp_path, monkeypatch):
    catalog = _catalog(tmp_path, monkeypatch, html=PRICES.replace("Kimi K3", "MiniMax M3"))
    catalog.spec = replace(
        catalog.spec, operator_hold_reasons={M3: "operator-hold: account disabled"}
    )
    catalog.write_provider_manifest(catalog.fetch())
    row = next(r for r in json.loads(catalog.manifest_path.read_text())["models"] if r["id"] == M3)
    assert row["routable"] is False
    assert row["routable_reason"] == "operator-hold: account disabled"


def test_missing_key_and_unpriced_only_catalog_fail_closed(tmp_path, monkeypatch):
    catalog = _catalog(tmp_path, monkeypatch, rows=[ROWS[1]])
    with pytest.raises(RuntimeError, match="no priced chat"):
        catalog.fetch()
    monkeypatch.delenv("CONFIDENTIAL_AI_API_KEY")
    with pytest.raises(RuntimeError, match="required for discovery"):
        catalog.fetch()


def test_provider_privacy_and_discovery_contracts() -> None:
    provider = PROVIDERS[confidential_ai.SLUG]
    assert provider.provider_zero_data_retention and not provider.stores_content
    assert provider.provider_e2ee is False
    assert provider.supports_prepaid and not provider.supports_byok
    assert confidential_ai.SLUG in GATEWAY_PREPAID_PROVIDER_SLUGS
    assert confidential_ai.SLUG in EXPIRING_PROVIDER_MANIFEST_SLUGS
    assert "confidential_ai" in PROVIDER_SLUGS
    assert confidential_ai.SLUG in {row[0] for row in _DISCOVERABLE_MANIFEST_PROVIDERS}
    assert default_provider_secret_ref(confidential_ai.SLUG) == "env://CONFIDENTIAL_AI_API_KEY"


def test_reviewed_missing_price_does_not_block_other_provider_refreshes(monkeypatch):
    monkeypatch.setattr(check_price_coverage, "_GLM_DISCOVERABLE_PROVIDER_APIS", ())
    monkeypatch.setattr(
        check_price_coverage,
        "_DISCOVERABLE_MANIFEST_PROVIDERS",
        tuple(row for row in _DISCOVERABLE_MANIFEST_PROVIDERS if row[0] == confidential_ai.SLUG),
    )
    warnings, _info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "GLM-5.3",
        fetch_json=lambda _url, _env: {"data": ROWS},
        published_model_ids={FLASH, M3, "z-ai/glm-5.3"},
    )
    assert not any(warning.startswith("confidential-ai:") for warning in warnings)


@pytest.mark.live_catalog
def test_live_manifest_preserves_cache_billing_and_scopes_attestation() -> None:
    # Each routable row of the committed manifest, and nothing else, becomes
    # one Credits route; a row the refresh tombstoned is simply not expected.
    manifest = json.loads(confidential_ai.MANIFEST_PATH.read_text(encoding="utf-8"))
    # A row past its scheduled retirement (1017 from 2026-12-25) builds no route.
    rows = {
        row["id"]: row for row in manifest["models"]
        if row.get("routable") is not False
        and not provider_model_retired(confidential_ai.SLUG, row["id"], row["upstream_id"])
    }
    _models, endpoints = _supplemental_provider_models_and_endpoints()
    matches = [e for e in endpoints.values() if e.provider == confidential_ai.SLUG]
    assert sorted(endpoint.model_id for endpoint in matches) == sorted(rows)
    for endpoint in matches:
        row = rows[endpoint.model_id]
        assert endpoint.upstream_id == row["upstream_id"]
        assert endpoint.usage_type == "Credits"
        assert endpoint.prompt_price_microdollars_per_million_tokens == _customer_price(
            row["input_token_price_per_m"]
        )
        assert endpoint.completion_price_microdollars_per_million_tokens == _customer_price(
            row["output_token_price_per_m"]
        )
        assert endpoint.price_tiers[
            0
        ].prompt_cached_price_microdollars_per_million_tokens == _customer_price(
            row["cached_input_token_price_per_m"]
        )
        assert endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_ZERO_RETENTION)
        qualified = endpoint.model_id == FLASH and endpoint.upstream_id == NATIVE_FLASH
        assert endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL) is qualified


@pytest.mark.parametrize("field", ["provider_zero_data_retention", "provider_confidential_compute"])
def test_attestation_cannot_replace_compute_or_retention(monkeypatch, field):
    from trusted_router.catalog_data import ModelEndpoint

    provider = PROVIDERS["confidential-ai"]
    assert provider.provider_e2ee is False
    endpoint = ModelEndpoint(
        id=f"{FLASH}@confidential-ai/prepaid", provider="confidential-ai", model_id=FLASH,
        upstream_id=NATIVE_FLASH, usage_type="Credits", input_modalities=("text",),
    )
    assert endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)
    monkeypatch.setitem(PROVIDERS, provider.slug, replace(provider, **{field: False}))
    assert not endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)


def test_hourly_refresh_has_narrow_secret_binding() -> None:
    root = Path(__file__).resolve().parents[1]
    resource_name = "trustedrouter-confidential-ai-api-key"
    assert (
        f"CONFIDENTIAL_AI_API_KEY:{resource_name}"
        in (root / ".github/workflows/refresh-prices.yml").read_text()
    )
    script = (root / "scripts/deploy/secrets.sh").read_text()
    assert f'grant_tr_deploy_secret_access "{resource_name}"' in script
    assert f'ensure_secret_from_env_file "CONFIDENTIAL_AI_API_KEY" "{resource_name}"' in script
