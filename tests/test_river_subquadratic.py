from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from scripts import check_price_spike
from scripts.pricing.base import ModelPrice
from scripts.pricing.providers import _direct_openai, river, subquadratic
from trusted_router.catalog import (
    MODEL_ENDPOINTS,
    MODELS,
    PROVIDERS,
    model_to_openrouter_shape,
    provider_to_openrouter_shape,
)
from trusted_router.catalog_data import (
    MODEL_ORIGINS,
    PROVIDER_JURISDICTION_US,
    model_origin_for_model_id,
)
from trusted_router.catalog_privacy import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_NO_STORE,
    PRIVACY_TIER_STANDARD,
    PRIVACY_TIER_TRUSTED,
    PRIVACY_TIER_ZERO_RETENTION,
    endpoint_meets_privacy_requirement,
    endpoint_privacy_tier,
    endpoint_stores_content,
    endpoint_zero_data_retention,
    endpoint_zero_data_retention_scope,
    provider_privacy_tier,
)
from trusted_router.config import Settings
from trusted_router.managed_retention import managed_retention_policy
from trusted_router.pricing_approvals import approved_dated_price_transition
from trusted_router.provider_contracts import (
    EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER,
    RIVER_MODELS,
    SUBQ_MODELS,
    SUBQ_SNAP_1_3,
    SUBQ_SNAP_NATIVE,
    SYSTEM_ONE_ROUTES,
    provider_model_available_from_gateway_region,
    provider_model_operator_held,
)
from trusted_router.provider_locations import provider_inference_locations
from trusted_router.provider_og import provider_og_facts
from trusted_router.provider_precision import endpoint_quantization
from trusted_router.request_capabilities import endpoint_capabilities
from trusted_router.routing import chat_route_endpoint_candidates, decide_route_endpoint_candidates
from trusted_router.routing_candidates import zdr_candidate_models

_GCP_REGIONS = {"us-central1", "us-east4", "us-west1", "europe-west4"}

_SUBQ_SALE_MD = """---
title: Models
---

SubQ Savant and SubQ Snap token prices are 50% off until December 27, 11:59 PM PST.

## SubQ Snap 1.3

- Model ID: `subq-snap-1.3`
- Alias: `subq-snap-latest`
- Modalities: Text (input and output), Image (input only)
- Context window: 384K tokens
- Pricing: Text input ($0.02 / 1M tokens), Image input ($0.04 / 1M tokens), Output (Free)

## SubQ Savant 1.4

- Model ID: `subq-savant-1.4`
- Alias: `subq-savant-latest`
- Context window: 4M tokens
- Pricing: Text input ($0.05 / 1M tokens), Image input ($0.10 / 1M tokens), Cached input ($0.005 / 1M tokens), Output ($0.25 / 1M tokens)

## SubQ Savant 1.5

- Model ID: `subq-savant-1.5`
- Context window: 4M tokens
- Pricing: Text input ($0.05 / 1M tokens), Image input ($0.10 / 1M tokens), Cached input ($0.005 / 1M tokens), Output ($0.25 / 1M tokens)
"""

_SUBQ_LIST_MD = (
    _SUBQ_SALE_MD
    .replace("$0.02 / 1M tokens", "$0.04 / 1M tokens")
    .replace("$0.04 / 1M tokens), Output", "$0.08 / 1M tokens), Output")
    .replace("$0.05 / 1M tokens", "$0.10 / 1M tokens")
    .replace("$0.10 / 1M tokens), Cached", "$0.20 / 1M tokens), Cached")
    .replace("$0.005 / 1M tokens", "$0.01 / 1M tokens")
    .replace("$0.25 / 1M tokens", "$0.50 / 1M tokens")
)


def _river_pricing_payload() -> dict:
    return {
        "inference": [
            {"model": "GLM-5.3", "input": 1.12, "cached_input": 0.13, "output": 3.52},
            {"model": "zai-org/GLM-5.3-Flash", "input": 0.12, "cached_input": 0.024, "output": 0.4},
            {"model": "Qwen/Qwen3.8-27B-FP8", "input": 0.1, "cached_input": 0.02, "output": 2.0},
            {"model": "Qwen/Qwen4-35B-A3B-FP8", "input": 0.06, "cached_input": 0.003, "output": 0.36},
            {"model": "deepseek-ai/DeepSeek-V4.1-Flash", "input": 0.12, "cached_input": 0.0024, "output": 0.48},
            {"model": "deepseek-ai/DeepSeek-V4.1-Flash-1017", "input": 0.12, "cached_input": 0.0024, "output": 0.48},
            {"model": "deepseek-ai/DeepSeek-V4.1-Flash-1214", "input": 0.12, "cached_input": 0.0024, "output": 0.48},
            {"model": "moonshotai/Kimi-K3", "input": 3.0, "cached_input": 0.3, "output": 15.0},
            {"model": "moonshotai/Kimi-K3.1-Pro", "input": 2.0, "cached_input": 0.2, "output": 10.0},
            {"model": "nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-NVFP4", "input": 0.15, "cached_input": 0.02, "output": 0.45},
        ],
        "training_and_sampling": [
            {"model": "Qwen/Qwen3.5-9B", "sampling": {"input": 0.66, "cached_input": 0.132, "output": 1.99}, "training": 1.46},
        ],
        "full_weight": [
            {"rate_id": 11, "model": "Qwen/Qwen3.5-9B", "product": "sampling", "micro_usd_per_gpu_hour": 5_000_000},
        ],
    }


def _river_inventory_rows() -> list[dict]:
    return [
        {"id": native, "object": "model", "owned_by": "river"}
        for native in (*RIVER_MODELS, "Qwen/Qwen3.5-9B", "river-code-reviewer-v1")
    ]


def _subq_inventory_rows() -> list[dict]:
    return [
        {"id": native, "object": "model", "owned_by": "subquadratic"}
        for native in (
            "subq-savant-1.4",
            "subq-savant-1.5",
            "subq-snap-1.3",
            "subq-savant-latest",
            "subq-snap-latest",
            "subq-snap-1.1",
            "subq-snap-1.2",
            "subq-snap-preview",
        )
    ]


def test_river_and_subquadratic_managed_inventories_and_contracts() -> None:
    river_manifest = json.loads(river.MANIFEST_PATH.read_text())
    assert river_manifest["model_count"] == len(river_manifest["models"]) == 12
    river_routable = [r for r in river_manifest["models"] if r.get("routable") is True]
    river_held = [r for r in river_manifest["models"] if r.get("routable") is False]
    assert {r["upstream_id"]: r["id"] for r in river_routable} == RIVER_MODELS
    assert {r["upstream_id"] for r in river_held} == {"Qwen/Qwen3.5-9B", "river-code-reviewer-v1"}
    for row in river_held:
        assert row["routable_reason"] == "awaiting-price"
        assert "input_token_price_per_m" not in row
        assert f"{row['id']}@river/prepaid" not in MODEL_ENDPOINTS

    subq_manifest = json.loads(subquadratic.MANIFEST_PATH.read_text())
    assert subq_manifest["model_count"] == len(subq_manifest["models"]) == 3
    assert {r["upstream_id"]: r["id"] for r in subq_manifest["models"]} == SUBQ_MODELS
    assert subq_manifest["pricing_valid_until"] == subquadratic.SALE_ENDS_AT.isoformat()

    for slug, models in (("river", RIVER_MODELS), ("subquadratic", SUBQ_MODELS)):
        provider = PROVIDERS[slug]
        assert provider.supports_prepaid and not provider.supports_byok
        assert provider.provider_headquarters_country == PROVIDER_JURISDICTION_US
        assert provider.stores_content is True
        assert provider.provider_zero_data_retention is False
        assert provider.provider_confidential_compute is False
        assert provider.provider_e2ee is False
        assert not provider_inference_locations(slug).locations
        assert EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER[slug] == _GCP_REGIONS
        for model_id in models.values():
            ep_id = f"{model_id}@{slug}/prepaid"
            ep = MODEL_ENDPOINTS[ep_id]
            assert ep.usage_type == "Credits"
            assert ep.upstream_id == next(n for n, m in models.items() if m == model_id)
            assert f"{model_id}@{slug}/byok" not in MODEL_ENDPOINTS
            for region in _GCP_REGIONS:
                assert provider_model_available_from_gateway_region(slug, model_id, region)
            for region in ("", "aws-eu-west-1", "eu-west-1", "azure-uaenorth", "uaenorth"):
                assert not provider_model_available_from_gateway_region(slug, model_id, region)


def test_river_capabilities_limits_quantization_and_privacy() -> None:
    provider = PROVIDERS["river"]
    assert provider.name == "River AI"
    assert provider.prepaid_zero_data_retention is False
    assert provider.provider_policy_url == "https://console.river.ai/terms"
    assert "2 days" in provider.provider_policy
    assert "not used for training" in provider.provider_policy
    assert provider_og_facts("river").privacy == "Policy documented"

    expected_quant = {
        "qwen/qwen3.8-27b": "fp8",
        "qwen/qwen4-35b-a3b": "fp8",
        "nvidia/nemotron-3.5-super-vl": "nvfp4",
    }
    expected_efforts = {
        "z-ai/glm-5.3": ["minimal", "low", "medium", "high", "xhigh", "max"],
        "z-ai/glm-5.3-flash": ["minimal", "low", "medium", "high", "xhigh", "max"],
        "qwen/qwen3.8-27b": ["none", "low", "medium", "xhigh"],
        "qwen/qwen4-35b-a3b": None,
        "deepseek/deepseek-v4.1-flash": ["none", "low", "high", "max"],
        "deepseek/deepseek-v4.1-flash-1017": ["none", "low", "high", "max"],
        "deepseek/deepseek-v4.1-flash-1214": ["none", "low", "high", "max"],
        "moonshotai/kimi-k3": ["none", "low", "high", "max"],
        "moonshotai/kimi-k3.1-pro": ["none", "low", "high", "max"],
        "nvidia/nemotron-3.5-super-vl": ["none", "medium", "high"],
    }
    for model_id in RIVER_MODELS.values():
        ep = MODEL_ENDPOINTS[f"{model_id}@river/prepaid"]
        assert endpoint_privacy_tier(ep) == PRIVACY_TIER_STANDARD
        assert endpoint_zero_data_retention(ep) is False
        assert endpoint_stores_content(ep) is True
        for floor in (
            PRIVACY_TIER_NO_STORE,
            PRIVACY_TIER_ZERO_RETENTION,
            PRIVACY_TIER_CONFIDENTIAL,
            PRIVACY_TIER_TRUSTED,
        ):
            assert not endpoint_meets_privacy_requirement(ep, floor)
        assert endpoint_quantization(ep) == expected_quant.get(model_id)
        caps = endpoint_capabilities(MODELS[model_id], ep)
        assert caps["tools"] is True
        assert caps["vision"] is (model_id != "z-ai/glm-5.3")
        assert caps["reasoning_effort"] == expected_efforts[model_id]
        assert caps["confidential"] is False

    assert MODEL_ENDPOINTS["qwen/qwen4-35b-a3b@river/prepaid"].context_length == 262_144
    assert MODEL_ENDPOINTS["z-ai/glm-5.3@river/prepaid"].max_completion_tokens == 131_072
    assert MODEL_ENDPOINTS["z-ai/glm-5.3@river/prepaid"].input_modalities == ("text",)
    assert MODEL_ENDPOINTS["z-ai/glm-5.3-flash@river/prepaid"].input_modalities == ("text", "image")


def test_river_pricing_validation_fails_closed() -> None:
    base = _river_pricing_payload()
    prices, unknown = river.parse_prices(base)
    assert set(prices) == set(RIVER_MODELS.values())
    assert unknown == set()
    assert prices["z-ai/glm-5.3"] == ModelPrice(1_120_000, 3_520_000, prompt_cached_micro_per_m=130_000)
    assert prices["deepseek/deepseek-v4.1-flash"] == ModelPrice(120_000, 480_000, prompt_cached_micro_per_m=2_400)
    assert "qwen/qwen3.5-9b" not in prices

    bad_payloads = [
        [],
        {"inference": []},
        {**base, "unit": "per_1k_tokens"},
        {**base, "currency": "EUR"},
        {"inference": [*base["inference"], base["inference"][0]]},
        {"inference": [{**base["inference"][0], "input": 0}, *base["inference"][1:]]},
        {"inference": [{**base["inference"][0], "output": -1}, *base["inference"][1:]]},
        {"inference": [{**base["inference"][0], "cached_input": 2.0}, *base["inference"][1:]]},
        {"inference": [{**base["inference"][0], "input": "1.12"}, *base["inference"][1:]]},
        {"inference": [{**base["inference"][0], "input": True}, *base["inference"][1:]]},
        {"inference": [{**base["inference"][0], "input": float("nan")}, *base["inference"][1:]]},
        {"inference": [{**base["inference"][0], "input": 0.0000001}, *base["inference"][1:]]},
        {"inference": [{**base["inference"][0], "unit": "per_1k"}, *base["inference"][1:]]},
        {"inference": [{k: v for k, v in base["inference"][0].items() if k != "cached_input"}, *base["inference"][1:]]},
    ]
    for bad in bad_payloads:
        with pytest.raises(ValueError):
            river.parse_prices(bad)


def test_river_refresh_holds_unpriced_priced_unreviewed_unknown_and_failed_canary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    rows = [*_river_inventory_rows(), {"id": "New-Org/Future-Model"}, {"id": "future-flat-model"}]
    pricing = copy.deepcopy(_river_pricing_payload())
    # Even if River later adds an inference price for Qwen3.5-9B, it must wait for gateway support.
    pricing["inference"].append({"model": "Qwen/Qwen3.5-9B", "input": 0.05, "cached_input": 0.01, "output": 0.15})

    cat = river.RiverCatalog(river.CATALOG.spec, manifest_path=tmp_path / "river.json")
    assert cat.spec.canary_batch_limit == 8
    monkeypatch.setenv("RIVER_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda url, **kw: {"data": rows})
    monkeypatch.setattr(river, "fetch_json", lambda url: pricing)
    probed: list[str] = []
    streamed: list[str] = []

    def fake_probe(**kwargs: object) -> bool:
        model = str(kwargs["model"])
        assert kwargs["require_usage"] is True
        assert kwargs["require_model_match"] is True
        probed.append(model)
        return True

    def fake_stream(base_url: str, key: str, model: str, limit: int, *, prompt: str) -> bool:
        streamed.append(model)
        return model != "GLM-5.3"

    monkeypatch.setattr(_direct_openai, "probe_openai_chat", fake_probe)
    monkeypatch.setattr(river, "stream_check", fake_stream)
    result = cat.fetch()

    assert len(probed) == 8
    assert streamed == probed
    assert set(result.prices) == set(RIVER_MODELS.values())
    assert "qwen/qwen3.5-9b" not in result.prices
    assert "river/river-code-reviewer-v1" not in result.prices
    assert "new-org/future-model" not in result.prices
    assert "river/future-flat-model" not in result.prices

    cat.write_provider_manifest(result)
    written = {r["id"]: r for r in json.loads(cat.manifest_path.read_text())["models"]}
    assert written["qwen/qwen3.5-9b"]["routable"] is False
    assert written["qwen/qwen3.5-9b"]["routable_reason"] == "awaiting-gateway-support"
    assert "input_token_price_per_m" not in written["qwen/qwen3.5-9b"]
    assert written["river/river-code-reviewer-v1"]["routable"] is False
    assert written["river/river-code-reviewer-v1"]["routable_reason"] == "awaiting-price"
    assert written["new-org/future-model"]["routable"] is False
    assert written["new-org/future-model"]["routable_reason"] == "awaiting-price"
    assert written["river/future-flat-model"]["routable"] is False
    assert written["river/future-flat-model"]["routable_reason"] == "awaiting-price"
    assert provider_model_operator_held("river", "qwen/qwen3.5-9b", "Qwen/Qwen3.5-9B")
    assert provider_model_operator_held("river", "river/river-code-reviewer-v1", "river-code-reviewer-v1")
    assert not provider_model_operator_held("river", "z-ai/glm-5.3", "GLM-5.3")
    if "GLM-5.3" in streamed:
        assert written["z-ai/glm-5.3"]["routable"] is False
        assert written["z-ai/glm-5.3"]["routable_reason"] == "provider-canary-failed"
    deferred = [r for r in written.values() if r.get("routable_reason") == "awaiting-canary"]
    assert len(deferred) == 2

    # Missing inference price for a reviewed model in /models fails before any canary runs.
    before_count = len(probed)
    missing_pricing = {**pricing, "inference": [e for e in pricing["inference"] if e["model"] != "GLM-5.3"]}
    monkeypatch.setattr(river, "fetch_json", lambda url: missing_pricing)
    with pytest.raises(ValueError, match="missing inference price"):
        cat.fetch()
    assert len(probed) == before_count


def test_subquadratic_zdr_scope_eligibility_and_savant_snap_contracts(client) -> None:
    provider = PROVIDERS["subquadratic"]
    assert provider.name == "Subquadratic"
    assert provider.provider_headquarters_country == PROVIDER_JURISDICTION_US
    assert provider.stores_content is True
    assert provider.provider_zero_data_retention is False
    assert provider.prepaid_zero_data_retention is True
    assert provider.prepaid_zero_data_retention_effective_on == "2026-12-25"
    assert provider.provider_policy_url == "https://docs.subq.ai/using-the-api/data-retention/"
    assert "403 zero_data_retention" in provider.provider_policy
    assert "Chat Completions and Decisions" in provider.provider_policy
    assert "not other accounts" in provider.provider_policy
    assert "model, token counts and timing" in provider.provider_policy
    assert "violation" in provider.provider_policy
    assert "law requires" in provider.provider_policy
    assert "not used for training" in provider.provider_policy
    assert provider_privacy_tier(provider) == PRIVACY_TIER_STANDARD
    assert provider_og_facts("subquadratic").privacy == "TR-funded ZDR"

    shape = provider_to_openrouter_shape(provider)
    assert shape["prepaid_zero_data_retention"] is True
    assert shape["prepaid_zero_data_retention_effective_on"] == "2026-12-25"
    assert shape["provider_zero_data_retention"] is False
    assert shape["zero_data_retention_scope"] == "trustedrouter_prepaid"

    origin = model_origin_for_model_id("subquadratic/subq-savant-1.5")
    assert origin is MODEL_ORIGINS["subquadratic"]
    assert origin is not None and origin.country == PROVIDER_JURISDICTION_US and origin.lab_name == "Subquadratic"

    # Savant: text-only, 4M context, tools, reasoning always on, temperature omitted.
    for version in ("1.4", "1.5"):
        mid = f"subquadratic/subq-savant-{version}"
        model = MODELS[mid]
        ep = MODEL_ENDPOINTS[f"{mid}@subquadratic/prepaid"]
        assert model.context_length == ep.context_length == 4_000_000
        assert model.input_modalities == ep.input_modalities == ("text",)
        assert "temperature" not in model.supported_parameters
        assert "temperature" not in ep.supported_parameters
        assert "tools" in ep.supported_parameters
        assert "reasoning" in ep.supported_parameters
        caps = endpoint_capabilities(model, ep)
        assert caps == {
            "reasoning_effort": ["low", "high", "max"],
            "tools": True,
            "seed": False,
            "vision": False,
            "confidential": False,
        }
        assert endpoint_privacy_tier(ep) == PRIVACY_TIER_ZERO_RETENTION
        assert endpoint_zero_data_retention(ep) is True
        assert endpoint_zero_data_retention_scope(ep) == "trustedrouter_prepaid"
        assert endpoint_stores_content(ep) is False
        assert ep.catalog_valid_until == subquadratic.SALE_ENDS_AT
        assert ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT - timedelta(seconds=1))
        assert not ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT)
        model_shape = model_to_openrouter_shape(model)
        assert "temperature" not in model_shape["supported_parameters"]

        # BYOK or unreviewed upstream must never inherit ZDR.
        for other in (replace(ep, usage_type="BYOK"), replace(ep, upstream_id="subq-savant-2.0")):
            assert endpoint_privacy_tier(other) == PRIVACY_TIER_STANDARD
            assert not endpoint_meets_privacy_requirement(other, PRIVACY_TIER_ZERO_RETENTION)

    # Snap: System One decision route, text-only, 393,216 context, output not billed, ZDR on Credits.
    assert SYSTEM_ONE_ROUTES[SUBQ_SNAP_1_3] == ("subquadratic", SUBQ_SNAP_NATIVE)
    snap_model = MODELS[SUBQ_SNAP_1_3]
    snap_ep = MODEL_ENDPOINTS[f"{SUBQ_SNAP_1_3}@subquadratic/prepaid"]
    assert snap_model.supports_decide and not snap_model.supports_chat
    assert snap_model.input_modalities == ("text",)
    assert snap_model.output_modalities == ("decision",)
    assert snap_model.context_length == snap_ep.context_length == 393_216
    assert snap_ep.completion_price_microdollars_per_million_tokens == 0
    assert snap_ep.prompt_price_microdollars_per_million_tokens > 0
    assert endpoint_privacy_tier(snap_ep) == PRIVACY_TIER_ZERO_RETENTION
    assert endpoint_zero_data_retention_scope(snap_ep) == "trustedrouter_prepaid"
    assert snap_ep.catalog_valid_until == subquadratic.SALE_ENDS_AT
    assert snap_ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT - timedelta(seconds=1))
    assert not snap_ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT)

    # Routing eligibility for min_privacy filters and trustedrouter/zdr.
    settings = Settings(environment="test", storage_backend="memory")
    for floor in (None, "open", "no_store", "zdr"):
        req = {
            "model": "subquadratic/subq-savant-1.5",
            "provider": {"only": ["subquadratic"], "allow_fallbacks": False, **({"min_privacy": floor} if floor else {})},
        }
        cands = chat_route_endpoint_candidates(req, settings)
        assert [e.id for _, e in cands] == ["subquadratic/subq-savant-1.5@subquadratic/prepaid"]
        d_req = {
            "model": SUBQ_SNAP_1_3,
            "provider": {"only": ["subquadratic"], "allow_fallbacks": False, **({"min_privacy": floor} if floor else {})},
        }
        d_cands = decide_route_endpoint_candidates(d_req, settings)
        assert [e.id for _, e in d_cands] == [f"{SUBQ_SNAP_1_3}@subquadratic/prepaid"]
    for floor in ("confidential", "trusted"):
        with pytest.raises(HTTPException) as exc:
            chat_route_endpoint_candidates(
                {"model": "subquadratic/subq-savant-1.5",
                 "provider": {"only": ["subquadratic"], "allow_fallbacks": False, "min_privacy": floor}},
                settings,
            )
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            decide_route_endpoint_candidates(
                {"model": SUBQ_SNAP_1_3,
                 "provider": {"only": ["subquadratic"], "allow_fallbacks": False, "min_privacy": floor}},
                settings,
            )
        assert exc.value.status_code == 400

    zdr_pool_ids = {m.id for m in zdr_candidate_models(limit=200)}
    assert {"subquadratic/subq-savant-1.4", "subquadratic/subq-savant-1.5"} <= zdr_pool_ids
    assert SUBQ_SNAP_1_3 not in zdr_pool_ids
    assert managed_retention_policy("subquadratic", "subquadratic/subq-savant-2.0", "subq-savant-2.0", "Credits").mode == "unverified"
    assert client.get("/providers/river").status_code == 200
    assert client.get("/providers/subquadratic").status_code == 200
    assert client.get(f"/models/{SUBQ_SNAP_1_3}").status_code == 200


def test_subquadratic_sale_deadline_switch_and_spike_guard_with_fixed_clock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    before = datetime(2026, 12, 28, 7, 58, 59, tzinfo=UTC)
    at_deadline = datetime(2026, 12, 28, 7, 59, 0, tzinfo=UTC)
    after = datetime(2026, 12, 28, 8, 5, 0, tzinfo=UTC)

    # Before deadline: publishes whichever approved tariff the page currently states.
    sale_prices, sale_until = subquadratic.parse_prices(_SUBQ_SALE_MD, before)
    assert sale_until == subquadratic.SALE_ENDS_AT
    assert sale_prices["subquadratic/subq-savant-1.4"] == ModelPrice(50_000, 250_000, prompt_cached_micro_per_m=5_000)
    assert sale_prices["subquadratic/subq-savant-1.5"] == ModelPrice(50_000, 250_000, prompt_cached_micro_per_m=5_000)
    assert sale_prices[SUBQ_SNAP_1_3] == ModelPrice(20_000, 0)

    early_list_prices, early_until = subquadratic.parse_prices(_SUBQ_LIST_MD, before)
    assert early_until is None
    assert early_list_prices["subquadratic/subq-savant-1.4"] == ModelPrice(100_000, 500_000, prompt_cached_micro_per_m=10_000)
    assert early_list_prices[SUBQ_SNAP_1_3] == ModelPrice(40_000, 0)

    # At and after deadline: moves to list price even if the page still shows sale prices.
    for instant in (at_deadline, after):
        switched, until = subquadratic.parse_prices(_SUBQ_SALE_MD, instant)
        assert until is None
        assert switched == early_list_prices
        listed, listed_until = subquadratic.parse_prices(_SUBQ_LIST_MD, instant)
        assert listed_until is None
        assert listed == early_list_prices

    # Unapproved tariffs fail closed.
    for bad_md in (
        _SUBQ_SALE_MD.replace("$0.05", "$0.06"),
        _SUBQ_SALE_MD.replace("$0.02", "$0.03"),
        _SUBQ_SALE_MD.replace("1M tokens", "1K tokens"),
        _SUBQ_SALE_MD.replace("Output (Free)", "Output ($0.01 / 1M tokens)"),
        _SUBQ_SALE_MD + "\n## SubQ Snap 1.3\n- Model ID: `subq-snap-1.3`\n- Pricing: Text input ($0.02 / 1M tokens), Output (Free)\n",
        _SUBQ_SALE_MD.replace("subq-savant-1.5", "subq-other"),
    ):
        with pytest.raises(ValueError):
            subquadratic.parse_prices(bad_md, before)

    # End-to-end manifest switch from sale to list passes the spike guard with zero holds.
    clock_now = [before]
    before_dir = tmp_path / "before"
    after_dir = tmp_path / "after"
    before_dir.mkdir()
    after_dir.mkdir()

    monkeypatch.setenv("SUBQ_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda url, **kw: {"data": _subq_inventory_rows()})
    monkeypatch.setattr(subquadratic, "fetch_html", lambda url: _SUBQ_SALE_MD)
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: True)
    monkeypatch.setattr(subquadratic, "stream_check", lambda *a, **kw: True)
    monkeypatch.setattr(subquadratic, "_probe_snap", lambda key: True)

    cat_before = subquadratic.SubquadraticCatalog(
        subquadratic.CATALOG.spec, manifest_path=before_dir / "subquadratic.json", clock=lambda: clock_now[0],
    )
    res_before = cat_before.fetch()
    cat_before.write_provider_manifest(res_before)
    raw_before = json.loads((before_dir / "subquadratic.json").read_text())
    assert raw_before["pricing_valid_until"] == subquadratic.SALE_ENDS_AT.isoformat()

    clock_now[0] = at_deadline
    cat_after = subquadratic.SubquadraticCatalog(
        subquadratic.CATALOG.spec, manifest_path=after_dir / "subquadratic.json", clock=lambda: clock_now[0],
    )
    res_after = cat_after.fetch()
    cat_after.write_provider_manifest(res_after)
    raw_after = json.loads((after_dir / "subquadratic.json").read_text())
    assert "pricing_valid_until" not in raw_after

    empty_snap = tmp_path / "snap.json"
    empty_snap.write_text(json.dumps({"models": []}))
    assert check_price_spike.spiking_providers(empty_snap, empty_snap, before_dir, after_dir) == {}

    # A subsequent unapproved doubling from list price still fails closed.
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad_raw = copy.deepcopy(raw_after)
    bad_raw["models"][0]["input_token_price_per_m"] = 200_000
    (bad_dir / "subquadratic.json").write_text(json.dumps(bad_raw))
    assert "subquadratic" in check_price_spike.spiking_providers(empty_snap, empty_snap, after_dir, bad_dir)

    route = "subquadratic/subq-savant-1.4 [subquadratic:subquadratic:subq-savant-1.4]"
    assert not approved_dated_price_transition(route, (50_000, 250_000), (100_000, 500_000), today=date(2026, 12, 24))
    assert approved_dated_price_transition(route, (50_000, 250_000), (100_000, 500_000), today=date(2026, 12, 28))
    assert not approved_dated_price_transition(route, (100_000, 500_000), (200_000, 1_000_000), today=date(2026, 12, 28))


def test_subquadratic_aliases_retired_and_unknown_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    rows = [*_subq_inventory_rows(), {"id": "subq-savant-1.6"}, {"id": "subq-future-latest"}]
    cat = subquadratic.SubquadraticCatalog(
        subquadratic.CATALOG.spec,
        manifest_path=tmp_path / "subquadratic.json",
        clock=lambda: datetime(2026, 12, 25, 20, 0, tzinfo=UTC),
    )
    monkeypatch.setenv("SUBQ_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda url, **kw: {"data": rows})
    monkeypatch.setattr(subquadratic, "fetch_html", lambda url: _SUBQ_SALE_MD)
    probed = []
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: probed.append(kw["model"]) or True)
    monkeypatch.setattr(subquadratic, "stream_check", lambda *a, **kw: True)
    monkeypatch.setattr(subquadratic, "_probe_snap", lambda key: True)

    result = cat.fetch()
    assert sorted(probed) == ["subq-savant-1.4", "subq-savant-1.5"]
    assert result.price_index_model_ids == {"subquadratic/subq-savant-1.4", "subquadratic/subq-savant-1.5"}
    assert set(result.prices) == set(SUBQ_MODELS.values())
    assert any("1 new native" in note for note in result.notes)

    cat.write_provider_manifest(result)
    written = {r["id"]: r for r in json.loads(cat.manifest_path.read_text())["models"]}
    assert set(written) == set(SUBQ_MODELS.values()) | {"subquadratic/subq-savant-1.6"}
    pending = written["subquadratic/subq-savant-1.6"]
    assert pending["upstream_id"] == "subq-savant-1.6"
    assert pending["routable"] is False
    assert pending["routable_reason"] == "awaiting-price"
    assert pending["endpoints"] == []
    assert "input_token_price_per_m" not in pending
    assert provider_model_operator_held("subquadratic", "subquadratic/subq-savant-1.6", "subq-savant-1.6")

    # Aliases and retired IDs normalize to None so coverage checks ignore them.
    for ignored in ("subq-savant-latest", "subq-snap-latest", "subq-snap-1.1", "subq-snap-1.2", "subq-snap-preview"):
        assert cat.model_id(ignored) is None


def test_subquadratic_snap_probe_sends_store_false_and_validates_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {
        "model": SUBQ_SNAP_NATIVE,
        "answers": {"blue": {"type": "noul", "noul": 0.99}},
        "usage": {"input_tokens": 42, "output_tokens": 0},
    }
    response = Mock(status_code=200)
    response.json.return_value = body
    post = Mock(return_value=response)
    monkeypatch.setattr(subquadratic.httpx, "post", post)
    assert subquadratic._probe_snap("fixture")
    assert post.call_args.kwargs["follow_redirects"] is False
    assert post.call_args.kwargs["json"]["store"] is False
    assert post.call_args.kwargs["json"]["model"] == SUBQ_SNAP_NATIVE
    body["usage"]["output_tokens"] = 1
    assert not subquadratic._probe_snap("fixture")
    body["usage"]["output_tokens"] = 0
    body["model"] = "wrong-model"
    assert not subquadratic._probe_snap("fixture")
    assert Decimal("0.02") > 0  # sanity
