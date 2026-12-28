from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from scripts.pricing.base import ModelPrice
from scripts.pricing.providers import _direct_openai, hetzner, lithosai
from scripts.pricing.providers._reviewed_catalog import chat_price
from trusted_router.catalog import MODEL_ENDPOINTS, PROVIDERS
from trusted_router.provider_contracts import EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER


@pytest.mark.parametrize("mod, size", [(hetzner, 5), (lithosai, 10)])
def test_managed_inventory(mod, size):
    manifest = json.loads(mod.MANIFEST_PATH.read_text())
    assert manifest["model_count"] == len(manifest["models"])
    rows = []
    for item in manifest["models"]:
        if item["upstream_id"] in mod.MODELS:
            rows.append(item)
        else:
            assert item["routable"] is False
            assert f"{item['id']}@{mod.SLUG}/prepaid" not in MODEL_ENDPOINTS
    assert len(rows) == size
    assert {r["upstream_id"]: r["id"] for r in rows} == mod.MODELS
    for row in rows:
        endpoint_id = f"{row['id']}@{mod.SLUG}/prepaid"
        if row.get("routable") is False:
            assert endpoint_id not in MODEL_ENDPOINTS
        else:
            endpoint = MODEL_ENDPOINTS[endpoint_id]
            assert endpoint.upstream_id == row["upstream_id"]
            assert endpoint.usage_type == "Credits"
        if row.get("pricing_source") == "https://console.lithosai.cloud/models":
            assert row["pricing_valid_until"] == lithosai._CONSOLE_REVIEW_BY.isoformat()
    assert PROVIDERS[mod.SLUG].supports_prepaid and not PROVIDERS[mod.SLUG].supports_byok
    priced = [r for r in rows if r.get("routable_reason") != "price-unavailable"]
    assert all(r["input_token_price_per_m"] > 0 and r["context_length"] > 0 for r in priced)
    assert all((r["model_type"] == "embedding") == (r["output_token_price_per_m"] == 0) for r in priced)
    assert all(r["cached_input_token_price_per_m"] > 0 for r in priced if r["model_type"] == "chat")
    assert PROVIDERS[mod.SLUG].provider_confidential_compute is False
    assert PROVIDERS[mod.SLUG].provider_e2ee is False
    assert EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER[mod.SLUG] == {
        "us-central1", "us-east4", "us-west1", "europe-west4",
    }


def test_hetzner_embedding_is_additive_not_a_deepinfra_replacement():
    model = "baai/bge-m3"
    for suffix in ("deepinfra/byok", "deepinfra/prepaid", "hetzner/prepaid"):
        assert MODEL_ENDPOINTS[f"{model}@{suffix}"].upstream_id == hetzner.EMBEDDING
    assert f"{model}@hetzner/byok" not in MODEL_ENDPOINTS


def test_hetzner_api_prices_aliases_and_separate_embedding(monkeypatch, tmp_path):
    rows = [{"id": n, "max_model_len": 8192} for n in (*hetzner.MODELS, *hetzner.ALIASES, "new/chat")]
    products = [
        {"apiName": name, "prices": {"unbatched": {
            "input": {"EUR": "0.1", "USD": "0.12"},
            "output": None if name == hetzner.EMBEDDING else {"USD": "0.47"},
            "cached": None if name == hetzner.EMBEDDING else {"USD": "0.03"},
        }}}
        for name in hetzner.MODELS
    ]
    cat = hetzner.HetznerCatalog(hetzner.CATALOG.spec, manifest_path=tmp_path / "inventory.json")
    monkeypatch.setenv("HETZNER_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda url, **kwargs: {"data": rows})
    monkeypatch.setattr(hetzner, "fetch_json", lambda url: products)
    probes = []
    def probe(**kwargs):
        probes.append(kwargs["model"])
        return kwargs["model"] != "zai-org/GLM-5.3"
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", probe)
    monkeypatch.setattr(hetzner, "_probe_embedding", lambda key: True)
    result = cat.fetch()
    assert sorted(probes) == sorted(set(hetzner.MODELS) - {hetzner.EMBEDDING})
    assert set(result.prices) == set(hetzner.MODELS.values())
    assert result.prices["baai/bge-m3"] == ModelPrice(120_000, 0)
    assert result.prices["z-ai/glm-5.3"] == ModelPrice(120_000, 470_000, prompt_cached_micro_per_m=30_000)
    assert result.price_index_model_ids == set(hetzner.MODELS.values()) - {"baai/bge-m3"}
    assert any("1 new native" in note for note in result.notes)
    cat.write_provider_manifest(result)
    held = [r for r in json.loads(cat.manifest_path.read_text())["models"] if not r["routable"]]
    assert {r["id"] for r in held} == {"z-ai/glm-5.3", "new/chat"}
    pending = next(r for r in held if r["id"] == "new/chat")
    assert pending["upstream_id"] == "new/chat" and pending["endpoints"] == []
    assert "input_token_price_per_m" not in pending
    assert pending["routable_reason"] == "awaiting-price"
    products.append(products[0])
    with pytest.raises(ValueError, match="duplicate"):
        cat.fetch()
    with pytest.raises(RuntimeError, match="fetch must succeed"):
        cat.write_provider_manifest(result)


def test_bge_probe_rejects_bad_dimensions_and_usage(monkeypatch):
    body = {"model": "BAAI/bge-m3", "usage": {"prompt_tokens": 4, "total_tokens": 4},
            "data": [{"index": 0, "embedding": [0.0] * 1024}]}
    response = Mock(status_code=200)
    response.json.return_value = body
    post = Mock(return_value=response)
    monkeypatch.setattr(hetzner.httpx, "post", post)
    assert hetzner._probe_embedding("fixture")
    assert post.call_args.kwargs["follow_redirects"] is False
    body["usage"]["total_tokens"] = 5
    assert not hetzner._probe_embedding("fixture")
    body["usage"]["total_tokens"] = 4
    body["data"][0]["embedding"].pop()
    assert not hetzner._probe_embedding("fixture")


def test_lithos_console_rates_stop_at_their_review_date():
    before = lithosai._CONSOLE_REVIEW_BY - timedelta(seconds=1)
    prices = lithosai.console_prices(before)
    assert set(prices) == set(lithosai.MODELS.values())
    assert prices[lithosai.DEEPSEEK_FLASH_1214] == ModelPrice(150_000, 600_000, prompt_cached_micro_per_m=3000)
    assert prices["z-ai/glm-5.3-ultra-chat"] == ModelPrice(3_150_000, 9_900_000, prompt_cached_micro_per_m=585_000)
    with pytest.raises(RuntimeError, match="console.lithosai.cloud/models again"):
        lithosai.console_prices(lithosai._CONSOLE_REVIEW_BY)


def test_lithos_rows_sell_at_the_console_rates_until_the_review_date():
    rows = {row["id"]: row for row in json.loads(lithosai.MANIFEST_PATH.read_text())["models"]}
    for model, price in lithosai.console_prices(lithosai._CONSOLE_REVIEW_BY - timedelta(days=1)).items():
        row, (tier,) = rows[model], price.tiers
        assert (row["input_token_price_per_m"], row["output_token_price_per_m"], row["cached_input_token_price_per_m"]) == (
            tier.prompt_micro_per_m, tier.completion_micro_per_m, tier.prompt_cached_micro_per_m)
        assert row["pricing_source"] == lithosai.PRICING_URL
        assert row["pricing_valid_until"] == lithosai._CONSOLE_REVIEW_BY.isoformat()


def test_lithos_refresh_discovers_unknown_but_does_not_assume_rate(monkeypatch, tmp_path):
    cat = lithosai.LithosCatalog(lithosai.CATALOG.spec, manifest_path=tmp_path / "inventory.json")
    rows = [{"id": lithosai.GLM}, {"id": "New-Org/New-Model"}]
    monkeypatch.setenv("LITHOS_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda url, **kw: {"data": rows})
    monkeypatch.setattr(lithosai, "_CONSOLE_REVIEW_BY", datetime.max.replace(tzinfo=UTC))
    probe = Mock(return_value=True)
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", probe)
    result = cat.fetch()
    assert set(result.prices) == {"z-ai/glm-5.3"}
    assert probe.call_count == 1 and probe.call_args.kwargs["model"] == lithosai.GLM
    priced = cat.discovered_rows["z-ai/glm-5.3"]
    assert priced["pricing_valid_until"] == lithosai._CONSOLE_REVIEW_BY.isoformat()
    assert priced["pricing_source"] == lithosai.PRICING_URL
    assert "pricing_valid_until" not in cat.discovered_rows["new-org/new-model"]
    pending = cat.discovered_rows["new-org/new-model"]
    assert pending["upstream_id"] == "New-Org/New-Model" and pending["routable"] is False
    rows[0]["pricing"] = {}
    with pytest.raises(ValueError, match="unexpected API tariff"):
        cat.fetch()
    assert probe.call_count == 1
    del rows[0]["pricing"]
    rows[1]["id"] = "z-ai/glm-5.3"
    with pytest.raises(ValueError, match="ambiguous new native"):
        cat.fetch()
    assert probe.call_count == 1


@pytest.mark.parametrize("bad", ["", "NaN", "-0.12", "0.0000001", "0", "9.00", "1e-3"])
def test_reject_invalid_cached_prices(bad):
    with pytest.raises(ValueError):
        chat_price("0.12", "0.47", bad)
