from __future__ import annotations

import asyncio
import copy
import json
import shutil
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException

from scripts import check_price_coverage, check_price_spike
from scripts.pricing import base as pricing_base
from scripts.pricing import manifest as pricing_manifest
from scripts.pricing.base import ModelPrice, read_stale_provider_manifest
from scripts.pricing.providers import _direct_openai, river, subquadratic
from trusted_router import catalog_data, catalog_ingest, pricing_approvals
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
    ModelEndpoint,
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
    endpoint_retention_metadata,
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
from trusted_router.provider_manifest_policy import (
    EXPIRED_PROVIDER_MANIFEST,
    decision_manifest_price_is_valid,
    provider_manifest_row_price_is_valid,
    provider_manifest_row_pricing_deadlines,
    provider_manifest_valid_until,
)
from trusted_router.provider_og import provider_og_facts
from trusted_router.provider_precision import endpoint_quantization
from trusted_router.request_capabilities import endpoint_capabilities
from trusted_router.routing import chat_route_endpoint_candidates, decide_route_endpoint_candidates
from trusted_router.routing_candidates import zdr_candidate_models
from trusted_router.synthetic.probes import (
    SyntheticTarget,
    _rotation_max_tokens,
    _rotation_omits_temperature,
    _rotation_sampling_parameters,
    provider_rotation_probe,
    provider_throughput_probe,
)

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
            {"model": "zai-org/GLM-5.4", "input": 1.12, "cached_input": 0.208, "output": 3.52},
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
    assert river_manifest["model_count"] == len(river_manifest["models"]) == 14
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
    assert "pricing_valid_until" not in subq_manifest
    for row in subq_manifest["models"]:
        assert row["pricing_valid_until"] == subquadratic.SALE_ENDS_AT.isoformat()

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
        "z-ai/glm-5.4": ["minimal", "low", "medium", "high", "xhigh", "max"],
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
        if model_id == river.BASE_ID:
            assert not caps["tools"] and not caps["vision"] and not caps["reasoning_effort"]
            assert ep.context_length == 1_048_576 and ep.max_completion_tokens == 131_072
            assert ep.prompt_price_microdollars_per_million_tokens == 6_330_000
            assert ep.completion_price_microdollars_per_million_tokens == 31_650_000
            assert MODELS[model_id].documentation is not None
            continue
        assert caps["tools"] is True
        assert caps["vision"] is (model_id != "z-ai/glm-5.3")
        assert caps["reasoning_effort"] == expected_efforts[model_id]
        assert caps["confidential"] is False

    assert MODEL_ENDPOINTS["qwen/qwen4-35b-a3b@river/prepaid"].context_length == 262_144
    assert MODEL_ENDPOINTS["z-ai/glm-5.3@river/prepaid"].max_completion_tokens == 131_072
    assert MODEL_ENDPOINTS["z-ai/glm-5.3@river/prepaid"].input_modalities == ("text",)
    assert MODEL_ENDPOINTS["z-ai/glm-5.3-flash@river/prepaid"].input_modalities == ("text", "image")
    # River serves GLM 5.4 with a quarter of the context it gives the other GLM models.
    assert MODEL_ENDPOINTS["z-ai/glm-5.4@river/prepaid"].context_length == 262_144
    assert MODEL_ENDPOINTS["z-ai/glm-5.4@river/prepaid"].max_completion_tokens == 131_072


def test_river_pricing_validation_fails_closed() -> None:
    base = _river_pricing_payload()
    prices, unknown = river.parse_prices(base)
    assert set(prices) == set(RIVER_MODELS.values()) - {river.BASE_ID}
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


def test_river_base_price_source_transition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes.helpers import cost_microdollars

    model = MODELS[river.BASE_ID]
    assert cost_microdollars(model, 10_000, 1_000, cached_input_tokens=5_000) == 66_465
    path = tmp_path / "river.json"
    shutil.copyfile(river.MANIFEST_PATH, path)
    cat = river.RiverCatalog(river.CATALOG.spec, manifest_path=path)
    pricing = _river_pricing_payload()
    monkeypatch.setenv("RIVER_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": _river_inventory_rows()})
    monkeypatch.setattr(river, "fetch_json", lambda url: pricing)
    # The launch basis is fixed to twice each maximum in the Jan 1 fixture,
    # not derived from future changes to unrelated models at refresh time.
    def twice_max(key: str) -> int:
        return 2 * max(river._json_usd_per_million(row[key]) for row in pricing["inference"])

    assert river.BASE_ESTIMATE == ModelPrice(
        twice_max("input"), twice_max("output"), prompt_cached_micro_per_m=twice_max("cached_input"),
    )
    assert cat.fetch().prices[river.BASE_ID] == river.BASE_ESTIMATE
    pricing["inference"].append({"model": river.BASE_NATIVE, "input": 3, "cached_input": 1, "output": 8})
    result = cat.fetch()
    assert result.prices[river.BASE_ID] == ModelPrice(3_000_000, 8_000_000, prompt_cached_micro_per_m=1_000_000)
    cat.write_provider_manifest(result)
    row = next(r for r in json.loads(path.read_text())["models"] if r["id"] == river.BASE_ID)
    assert row["pricing_source"] == river.PRICING_URL
    assert "estimate" not in row["documentation"]["description"]
    pricing["inference"].pop()
    with pytest.raises(ValueError, match="previously published"):
        cat.fetch()


def test_river_base_qualifies_only_exact_metered_completions(monkeypatch: pytest.MonkeyPatch) -> None:
    event = {"id": "one", "model": river.BASE_NATIVE, "object": "text_completion"}
    choice = {"text": "answer", "index": 0, "finish_reason": "length"}
    usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "prompt_tokens_details": {"cached_tokens": 1}}
    first = {**event, "choices": [choice]}
    last = {**event, "choices": [], "usage": usage}
    calls = []

    def sse(*events: dict, done: bool = True) -> httpx.Response:
        text = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
        return httpx.Response(200, text=text + ("data: [DONE]\n\n" if done else ""))

    def post(url: str, **kw: object) -> httpx.Response:
        assert url == river.BASE_URL + "/completions" and not kw["follow_redirects"]
        wire = kw["json"]
        assert isinstance(wire, dict) and wire["model"] == river.BASE_NATIVE and wire["max_tokens"] == 8
        assert wire["prompt"] and "messages" not in wire
        calls.append(wire["stream"])
        if wire["stream"]:
            assert wire["stream_options"] == {"include_usage": True}
            return sse(first, last)
        return httpx.Response(200, json={**first, "usage": usage})

    monkeypatch.setattr(river.httpx, "post", post)
    assert river._probe_base("fixture")
    assert calls == [False, True]
    for bad in (
        sse(first, last, done=False), sse(first), sse(first, last, last),
        sse(first, {**last, "model": "GLM-5.3"}), sse(first, {**last, "id": "another"}),
        sse(first, {**last, "usage": {**usage, "total_tokens": 6}}),
        sse(first, {**last, "usage": {**usage, "prompt_tokens_details": {"cached_tokens": 4}}}),
        sse({**first, "choices": [{**choice, "text": ""}]}, last),
        sse({**first, "choices": [{**choice, "index": 1}]}, last),
    ):
        assert not river._base_response(bad, stream=True)
    with pytest.raises(river.ProviderCanaryRateLimited):
        river._base_response(httpx.Response(429), stream=True)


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

    pinned_now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        _direct_openai,
        "hourly_canary_window",
        lambda model_ids, *, limit: pricing_manifest.hourly_canary_window(
            model_ids, limit=limit, now=pinned_now,
        ),
    )
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", fake_probe)
    monkeypatch.setattr(river, "stream_check", fake_stream)
    def fake_base(key: str) -> bool:
        probed.append(river.BASE_NATIVE)
        streamed.append(river.BASE_NATIVE)
        return True

    monkeypatch.setattr(river, "_probe_base", fake_base)
    result = cat.fetch()

    assert len(probed) == 8
    assert streamed == probed
    assert "GLM-5.3" in streamed
    assert set(result.prices) == set(RIVER_MODELS.values())
    assert result.prices[river.BASE_ID] == river.BASE_ESTIMATE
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
    assert written["z-ai/glm-5.3"]["routable"] is False
    assert written["z-ai/glm-5.3"]["routable_reason"] == "provider-canary-failed"
    deferred = [r for r in written.values() if r.get("routable_reason") == "awaiting-canary"]
    assert len(deferred) == len(RIVER_MODELS) - 8  # one refresh tests eight

    # Missing inference price for a reviewed model in /models fails before any canary runs.
    before_count = len(probed)
    missing_pricing = {**pricing, "inference": [e for e in pricing["inference"] if e["model"] != "GLM-5.3"]}
    monkeypatch.setattr(river, "fetch_json", lambda url: missing_pricing)
    with pytest.raises(ValueError, match="missing inference price"):
        cat.fetch()
    assert len(probed) == before_count


@pytest.mark.parametrize(
    ("chat_ok", "stream_ok", "reason"),
    [
        (True, True, None),
        (True, False, "provider-canary-failed"),
        (False, True, "provider-canary-failed"),
    ],
    ids=["passes", "stream-fails", "chat-fails"],
)
def test_river_model_held_for_gateway_support_is_sold_only_after_a_live_test(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, chat_ok: bool, stream_ok: bool, reason: str | None,
) -> None:
    manifest = json.loads(river.MANIFEST_PATH.read_text())
    held = {
        "id": "z-ai/glm-5.4", "upstream_id": "zai-org/GLM-5.4", "display_name": "z-ai/glm-5.4",
        "title": "zai-org/GLM-5.4", "model_type": "chat", "status": 1, "endpoints": [],
        "input_modalities": [], "output_modalities": [],
        "routable": False, "routable_reason": "awaiting-gateway-support",
    }
    manifest["models"] = [held if row["id"] == held["id"] else row for row in manifest["models"]]
    path = tmp_path / "river.json"
    path.write_text(json.dumps(manifest))
    pricing = _river_pricing_payload()
    # Priced, but the reader does not know it: it stays held, and is never tested.
    pricing["inference"].append({"model": "New-Org/Future-Model", "input": 1.0, "cached_input": 0.1, "output": 2.0})
    rows = [*_river_inventory_rows(), {"id": "New-Org/Future-Model"}]
    cat = river.RiverCatalog(river.CATALOG.spec, manifest_path=path)
    probed: list[str] = []

    def fake_probe(**kwargs: object) -> bool:
        probed.append(str(kwargs["model"]))
        return chat_ok

    monkeypatch.setenv("RIVER_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda url, **kw: {"data": rows})
    monkeypatch.setattr(river, "fetch_json", lambda url: pricing)
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", fake_probe)
    monkeypatch.setattr(river, "stream_check", lambda *args, **kw: stream_ok)

    for _ in range(2):  # The second refresh reads what the first one wrote.
        cat.write_provider_manifest(cat.fetch())
        written = {r["id"]: r for r in json.loads(path.read_text())["models"]}
        row = written["z-ai/glm-5.4"]
        assert row.get("routable_reason") == reason
        assert (row.get("routable") is not False) is (reason is None)
        assert written["new-org/future-model"]["routable"] is False
        assert written["new-org/future-model"]["routable_reason"] == "awaiting-gateway-support"
        assert written["z-ai/glm-5.3"]["routable"] is True
    assert set(probed) == {"zai-org/GLM-5.4"}
    if reason is None:
        assert row["input_token_price_per_m"] == 1_120_000
        assert row["cached_input_token_price_per_m"] == 208_000
        assert row["context_length"] == 262_144

    # A held model that River drops was never sold: it must not count as a lost route.
    rows.pop()
    pricing["inference"].pop()
    for _ in range(3):
        cat.write_provider_manifest(cat.fetch())
    gone = next(r for r in json.loads(path.read_text())["models"] if r["id"] == "new-org/future-model")
    assert gone["routable"] is False
    assert gone["missing_since"]
    assert gone["routable_reason"] == "awaiting-gateway-support"


def test_subquadratic_no_store_scope_eligibility_and_savant_snap_contracts(client) -> None:
    provider = PROVIDERS["subquadratic"]
    assert provider.name == "Subquadratic"
    assert provider.provider_headquarters_country == PROVIDER_JURISDICTION_US
    assert provider.stores_content is True
    assert provider.provider_zero_data_retention is False
    assert provider.prepaid_zero_data_retention is False
    assert provider.prepaid_zero_data_retention_effective_on is None
    assert provider.provider_policy_url == "https://docs.subq.ai/using-the-api/data-retention/"
    assert "not strict ZDR" in provider.provider_policy
    assert "2026-12-25" in provider.provider_policy
    assert "403 zero_data_retention" in provider.provider_policy
    assert "Chat Completions and Decisions" in provider.provider_policy
    assert "not other accounts" in provider.provider_policy
    assert "model, token counts and timing" in provider.provider_policy
    assert "flagged" in provider.provider_policy
    assert "violation" in provider.provider_policy
    assert "law requires" in provider.provider_policy
    assert "not used for training" in provider.provider_policy
    assert "https://subq.ai/terms" in provider.provider_policy
    assert provider_privacy_tier(provider) == PRIVACY_TIER_STANDARD
    assert provider_og_facts("subquadratic").privacy == "Policy documented"

    shape = provider_to_openrouter_shape(provider)
    assert shape["prepaid_zero_data_retention"] is False
    assert shape["prepaid_zero_data_retention_effective_on"] is None
    assert shape["provider_zero_data_retention"] is False
    assert shape["zero_data_retention_scope"] is None

    origin = model_origin_for_model_id("subquadratic/subq-savant-1.5")
    assert origin is MODEL_ORIGINS["subquadratic"]
    assert origin is not None and origin.country == PROVIDER_JURISDICTION_US and origin.lab_name == "Subquadratic"

    # Savant: text-only, 4M context, tools, reasoning always on, temperature omitted, No-store (not strict ZDR).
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
        assert endpoint_privacy_tier(ep) == PRIVACY_TIER_NO_STORE
        assert endpoint_zero_data_retention(ep) is False
        assert endpoint_zero_data_retention_scope(ep) is None
        assert endpoint_stores_content(ep) is False
        assert endpoint_meets_privacy_requirement(ep, PRIVACY_TIER_NO_STORE)
        assert not endpoint_meets_privacy_requirement(ep, PRIVACY_TIER_ZERO_RETENTION)
        meta = endpoint_retention_metadata(ep)
        assert meta is not None
        assert meta["mode"] == "no_store"
        assert meta["strict_zdr_eligible"] is False
        assert "ZDR" not in str(meta["label"])
        assert "No-store" in str(meta["label"])
        assert ep.catalog_valid_until == subquadratic.SALE_ENDS_AT
        assert ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT - timedelta(seconds=1))
        assert not ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT)
        model_shape = model_to_openrouter_shape(model)
        assert "temperature" not in model_shape["supported_parameters"]

        # BYOK or unreviewed upstream must never inherit No-store or ZDR.
        for other in (replace(ep, usage_type="BYOK"), replace(ep, upstream_id="subq-savant-2.0")):
            assert endpoint_privacy_tier(other) == PRIVACY_TIER_STANDARD
            assert endpoint_stores_content(other) is True
            assert not endpoint_meets_privacy_requirement(other, PRIVACY_TIER_NO_STORE)
            assert not endpoint_meets_privacy_requirement(other, PRIVACY_TIER_ZERO_RETENTION)
            other_meta = endpoint_retention_metadata(other)
            assert other_meta is not None
            assert other_meta["mode"] == "unverified"
            assert "No-store" not in str(other_meta["label"])

    # Snap: System One decision route, text-only, 393,216 context, output not billed, No-store (not strict ZDR).
    assert SYSTEM_ONE_ROUTES[SUBQ_SNAP_1_3] == ("subquadratic", SUBQ_SNAP_NATIVE)
    snap_model = MODELS[SUBQ_SNAP_1_3]
    snap_ep = MODEL_ENDPOINTS[f"{SUBQ_SNAP_1_3}@subquadratic/prepaid"]
    assert snap_model.supports_decide and not snap_model.supports_chat
    assert snap_model.input_modalities == ("text",)
    assert snap_model.output_modalities == ("decision",)
    assert snap_model.context_length == snap_ep.context_length == 393_216
    assert snap_ep.completion_price_microdollars_per_million_tokens == 0
    assert snap_ep.prompt_price_microdollars_per_million_tokens > 0
    assert endpoint_privacy_tier(snap_ep) == PRIVACY_TIER_NO_STORE
    assert endpoint_zero_data_retention(snap_ep) is False
    assert endpoint_zero_data_retention_scope(snap_ep) is None
    assert endpoint_stores_content(snap_ep) is False
    assert snap_ep.catalog_valid_until == subquadratic.SALE_ENDS_AT
    assert snap_ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT - timedelta(seconds=1))
    assert not snap_ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT)
    for other_snap in (replace(snap_ep, usage_type="BYOK"), replace(snap_ep, upstream_id="subq-snap-1.4")):
        assert endpoint_privacy_tier(other_snap) == PRIVACY_TIER_STANDARD
        assert not endpoint_meets_privacy_requirement(other_snap, PRIVACY_TIER_NO_STORE)
        other_snap_meta = endpoint_retention_metadata(other_snap)
        assert other_snap_meta is not None and "No-store" not in str(other_snap_meta["label"])

    # Routing eligibility for min_privacy filters and trustedrouter/zdr.
    settings = Settings(environment="test", storage_backend="memory")
    for floor in (None, "open", "no_store"):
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
    for floor in ("zdr", "confidential", "trusted"):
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

    with pytest.raises(HTTPException) as exc:
        chat_route_endpoint_candidates(
            {"model": "trustedrouter/zdr", "provider": {"only": ["subquadratic"], "allow_fallbacks": False}},
            settings,
        )
    assert exc.value.status_code == 400

    zdr_pool_ids = {m.id for m in zdr_candidate_models(limit=200)}
    assert zdr_pool_ids.isdisjoint(SUBQ_MODELS.values())
    zdr_api_providers = {item["provider"] for item in client.get("/v1/endpoints/zdr").json()["data"]}
    assert "subquadratic" not in zdr_api_providers
    assert managed_retention_policy("subquadratic", "subquadratic/subq-savant-2.0", "subq-savant-2.0", "Credits").mode == "unverified"
    assert client.get("/providers/river").status_code == 200
    subq_page = client.get("/providers/subquadratic")
    assert subq_page.status_code == 200
    assert 'data-privacy="zdr"' not in subq_page.text
    assert 'data-retention="no_store"' in subq_page.text
    for mid in SUBQ_MODELS.values():
        model_page = client.get(f"/models/{mid}")
        assert model_page.status_code == 200
        assert 'data-privacy="zdr"' not in model_page.text
        assert 'data-retention="no_store"' in model_page.text

    doc = " ".join(
        (Path(__file__).resolve().parents[1] / "docs" / "providers" / "subquadratic.md")
        .read_text(encoding="utf-8")
        .split()
    )
    assert "https://subq.ai/terms" in doc
    assert "not used to train" in doc
    assert "2026-12-25" in doc
    assert "flagged" in doc and "not strict ZDR" in doc
    assert '"min_privacy": "no_store"' in doc
    assert '"min_privacy": "zdr"' not in doc


def test_subquadratic_search_charge_is_read_and_any_other_new_charge_stops_the_reader() -> None:
    # On the page since 2026-12-30. The gateway never turns on SubQ's search tool.
    now = subquadratic.SALE_ENDS_AT - timedelta(days=1)
    output = "Output ($0.25 / 1M tokens)"
    assert _SUBQ_SALE_MD.count(output) == 2
    search = f"{output}, Web search ($0.005 / query)"
    assert subquadratic.parse_prices(_SUBQ_SALE_MD.replace(output, search), now) == subquadratic.parse_prices(
        _SUBQ_SALE_MD, now)
    for charge in ("Web search ($0.005 / 1M tokens)", "Web search ($0.005 / request)", "Web search (Free)",
                   "Web search ($0.005 / query), Web search ($0.005 / query)", "Requests ($0.005 / query)"):
        with pytest.raises(ValueError, match="pricing clause|duplicate pricing axis|unsupported Web search"):
            subquadratic.parse_prices(_SUBQ_SALE_MD.replace(output, f"{output}, {charge}"), now)


def test_subquadratic_sale_deadline_switch_and_spike_guard_with_fixed_clock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    before = subquadratic.SALE_ENDS_AT - timedelta(seconds=1)
    at_deadline = datetime(2027, 1, 4, 1, 0, 0, tzinfo=UTC)
    after = datetime(2027, 1, 4, 1, 6, 0, tzinfo=UTC)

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

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = clock_now[0]
            return instant if tz is None else instant.astimezone(tz)

    monkeypatch.setattr(pricing_approvals, "datetime", FixedDateTime)
    monkeypatch.setattr(pricing_manifest, "datetime", FixedDateTime)
    monkeypatch.setattr(pricing_base, "datetime", FixedDateTime)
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
    assert "pricing_valid_until" not in raw_before
    for row in raw_before["models"]:
        assert row["pricing_valid_until"] == subquadratic.SALE_ENDS_AT.isoformat()

    shutil.copyfile(before_dir / "subquadratic.json", after_dir / "subquadratic.json")
    clock_now[0] = at_deadline
    cat_after = subquadratic.SubquadraticCatalog(
        subquadratic.CATALOG.spec, manifest_path=after_dir / "subquadratic.json", clock=lambda: clock_now[0],
    )
    res_after = cat_after.fetch()
    cat_after.write_provider_manifest(res_after)
    raw_after = json.loads((after_dir / "subquadratic.json").read_text())
    assert "pricing_valid_until" not in raw_after
    for row in raw_after["models"]:
        assert row.get("pricing_valid_until") is None
    assert provider_manifest_row_pricing_deadlines("subquadratic", raw_after) == {}

    empty_snap = tmp_path / "snap.json"
    empty_snap.write_text(json.dumps({"models": []}))
    # Verify check_price_spike uses the fixed clock (before launch date it rejects the doubling).
    clock_now[0] = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    assert "subquadratic" in check_price_spike.spiking_providers(empty_snap, empty_snap, before_dir, after_dir)
    clock_now[0] = at_deadline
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


def _subq_endpoints_from_dir(monkeypatch: pytest.MonkeyPatch, manifest_dir: Path) -> dict[str, ModelEndpoint]:
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", manifest_dir)
    _, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints(
        at=datetime(2026, 12, 25, 20, 0, tzinfo=UTC),
    )
    return catalog_ingest._apply_provider_manifest_expiry(endpoints)


def _subq_row_fixture(model_id: str, *, sale: bool, deadline: object = "DEFAULT") -> dict:
    if model_id == SUBQ_SNAP_1_3:
        row: dict = {
            "id": SUBQ_SNAP_1_3,
            "upstream_id": SUBQ_SNAP_NATIVE,
            "display_name": "SubQ Snap 1.3",
            "title": SUBQ_SNAP_NATIVE,
            "model_type": "decision",
            "endpoints": ["decide"],
            "input_modalities": ["text"],
            "output_modalities": ["decision"],
            "context_length": 393_216,
            "pricing_source": subquadratic.PRICING_URL,
            "input_token_price_per_m": 20_000 if sale else 40_000,
            "output_token_price_per_m": 0,
            "routable": True,
        }
    else:
        native = model_id.removeprefix("subquadratic/")
        row = {
            "id": model_id,
            "upstream_id": native,
            "display_name": native,
            "title": native,
            "model_type": "chat",
            "endpoints": ["chat/completions"],
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "context_length": 4_000_000,
            "input_token_price_per_m": 50_000 if sale else 100_000,
            "output_token_price_per_m": 250_000 if sale else 500_000,
            "cached_input_token_price_per_m": 5_000 if sale else 10_000,
            "routable": True,
        }
    if deadline == "DEFAULT":
        row["pricing_valid_until"] = subquadratic.SALE_ENDS_AT.isoformat() if sale else None
    elif deadline != "OMIT":
        row["pricing_valid_until"] = deadline
    return row


@pytest.mark.parametrize("bad_deadline", ["OMIT", None, "2027-01-04T01:00:00", "2027-01-04T01:00:01+00:00", "2027-01-05T00:00:00Z"])
@pytest.mark.parametrize("model_id", tuple(SUBQ_MODELS.values()))
def test_subquadratic_policy_and_price_checks_refuse_sale_without_valid_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model_id: str, bad_deadline: object,
) -> None:
    bad_row = _subq_row_fixture(model_id, sale=True, deadline=bad_deadline)
    if model_id == SUBQ_SNAP_1_3:
        assert not decision_manifest_price_is_valid(bad_row)
    assert not provider_manifest_row_price_is_valid(bad_row)

    other_rows = [_subq_row_fixture(mid, sale=False) for mid in SUBQ_MODELS.values() if mid != model_id]
    manifest = {
        "provider": "subquadratic",
        "generated_at": "2026-12-25T20:00:00Z",
        "models": [bad_row, *other_rows],
    }
    assert provider_manifest_valid_until("subquadratic", manifest) == EXPIRED_PROVIDER_MANIFEST
    assert provider_manifest_row_pricing_deadlines("subquadratic", manifest)[model_id] == EXPIRED_PROVIDER_MANIFEST

    path = tmp_path / "subquadratic.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    if model_id != SUBQ_SNAP_1_3:
        stale_res, stale_err = read_stale_provider_manifest(
            slug="subquadratic", manifest_path=path, include_in_price_index=True,
        )
        assert stale_res is None and stale_err is not None
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)
    warning, covered = check_price_coverage._audit_fallback_manifest(
        "subquadratic", max_age_days=14, now=datetime(2026, 12, 26, 0, 0, tzinfo=UTC),
    )
    assert warning is not None and covered is None

    endpoints = _subq_endpoints_from_dir(monkeypatch, tmp_path)
    ep = endpoints.get(f"{model_id}@subquadratic/prepaid")
    assert ep is None or not ep.catalog_is_current(at=datetime(2026, 12, 26, 0, 0, tzinfo=UTC))


def test_subquadratic_valid_sale_and_list_rows_respect_deadline_in_policy_and_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    snap_sale = _subq_row_fixture(SUBQ_SNAP_1_3, sale=True)
    snap_list = _subq_row_fixture(SUBQ_SNAP_1_3, sale=False)
    assert decision_manifest_price_is_valid(snap_sale)
    assert decision_manifest_price_is_valid(snap_list)
    assert decision_manifest_price_is_valid(_subq_row_fixture(SUBQ_SNAP_1_3, sale=False, deadline="OMIT"))
    for mid in SUBQ_MODELS.values():
        assert provider_manifest_row_price_is_valid(_subq_row_fixture(mid, sale=True))
        assert provider_manifest_row_price_is_valid(_subq_row_fixture(mid, sale=False))

    # All-sale manifest fails closed at/after SALE_ENDS_AT in both runtime and coverage audit.
    all_sale = {
        "provider": "subquadratic",
        "generated_at": "2026-12-25T20:00:00Z",
        "models": [_subq_row_fixture(mid, sale=True) for mid in SUBQ_MODELS.values()],
    }
    (tmp_path / "subquadratic.json").write_text(json.dumps(all_sale), encoding="utf-8")
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)
    before_warn, before_ok = check_price_coverage._audit_fallback_manifest(
        "subquadratic", max_age_days=14, now=datetime(2026, 12, 24, 0, 0, tzinfo=UTC),
    )
    assert before_warn is None and before_ok is not None
    near_warn, near_ok = check_price_coverage._audit_fallback_manifest(
        "subquadratic", max_age_days=14, now=subquadratic.SALE_ENDS_AT - timedelta(days=1),
    )
    assert near_warn is not None and "expires in" in near_warn and near_ok is None
    after_warn, after_ok = check_price_coverage._audit_fallback_manifest(
        "subquadratic", max_age_days=14, now=subquadratic.SALE_ENDS_AT,
    )
    assert after_warn is not None and "quarantined" in after_warn and after_ok is None

    # List-price manifest stays current after SALE_ENDS_AT.
    all_list = {
        "provider": "subquadratic",
        "generated_at": "2027-01-04T01:06:00Z",
        "models": [_subq_row_fixture(mid, sale=False) for mid in SUBQ_MODELS.values()],
    }
    (tmp_path / "subquadratic.json").write_text(json.dumps(all_list), encoding="utf-8")
    endpoints = _subq_endpoints_from_dir(monkeypatch, tmp_path)
    after = datetime(2027, 1, 4, 1, 6, tzinfo=UTC)
    for mid in SUBQ_MODELS.values():
        ep = endpoints[f"{mid}@subquadratic/prepaid"]
        assert ep.catalog_is_current(at=after)


@pytest.mark.parametrize("missing_native", ("subq-savant-1.4", "subq-savant-1.5", "subq-snap-1.3"))
@pytest.mark.parametrize(
    ("scenario", "refresh_at", "markdown"),
    [
        ("at_deadline", datetime(2027, 1, 4, 1, 0, tzinfo=UTC), _SUBQ_SALE_MD),
        ("after_deadline", datetime(2027, 1, 4, 1, 6, tzinfo=UTC), _SUBQ_SALE_MD),
        ("early_list_switch", datetime(2026, 12, 26, 12, 0, tzinfo=UTC), _SUBQ_LIST_MD),
    ],
    ids=["at_deadline", "after_deadline", "early_list_switch"],
)
def test_subquadratic_first_miss_preserves_sale_deadline_and_list_rows_stay_live(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    missing_native: str,
    scenario: str,
    refresh_at: datetime,
    markdown: str,
) -> None:
    clock_now = [datetime(2026, 12, 25, 20, 0, tzinfo=UTC)]

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = clock_now[0]
            return instant if tz is None else instant.astimezone(tz)

    monkeypatch.setattr(pricing_manifest, "datetime", FixedDateTime)
    monkeypatch.setattr(pricing_base, "datetime", FixedDateTime)
    monkeypatch.setenv("SUBQ_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: True)
    monkeypatch.setattr(subquadratic, "stream_check", lambda *a, **kw: True)
    monkeypatch.setattr(subquadratic, "_probe_snap", lambda key: True)

    manifest_path = tmp_path / "subquadratic.json"
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda url, **kw: {"data": _subq_inventory_rows()})
    monkeypatch.setattr(subquadratic, "fetch_html", lambda url: _SUBQ_SALE_MD)
    cat = subquadratic.SubquadraticCatalog(
        subquadratic.CATALOG.spec, manifest_path=manifest_path, clock=lambda: clock_now[0],
    )
    cat.write_provider_manifest(cat.fetch())

    # Second refresh: omit one model (1st miss) while the other two switch to list prices.
    clock_now[0] = refresh_at
    partial_rows = [r for r in _subq_inventory_rows() if r["id"] != missing_native]
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda url, **kw: {"data": partial_rows})
    monkeypatch.setattr(subquadratic, "fetch_html", lambda url: markdown)
    cat_after = subquadratic.SubquadraticCatalog(
        subquadratic.CATALOG.spec, manifest_path=manifest_path, clock=lambda: clock_now[0],
    )
    cat_after.write_provider_manifest(cat_after.fetch())

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "pricing_valid_until" not in raw
    by_id = {row["id"]: row for row in raw["models"]}
    missing_mid = SUBQ_MODELS[missing_native]
    kept = by_id[missing_mid]
    assert kept["routable"] is True
    assert kept["missing_since"] == refresh_at.date().isoformat()
    assert kept["pricing_valid_until"] == subquadratic.SALE_ENDS_AT.isoformat()
    expected_sale_input = 20_000 if missing_mid == SUBQ_SNAP_1_3 else 50_000
    assert kept["input_token_price_per_m"] == expected_sale_input

    for mid in set(SUBQ_MODELS.values()) - {missing_mid}:
        present = by_id[mid]
        assert present["routable"] is True
        assert present.get("pricing_valid_until") is None
        expected_list_input = 40_000 if mid == SUBQ_SNAP_1_3 else 100_000
        assert present["input_token_price_per_m"] == expected_list_input

    assert provider_manifest_row_pricing_deadlines("subquadratic", raw) == {
        missing_mid: subquadratic.SALE_ENDS_AT,
    }
    endpoints = _subq_endpoints_from_dir(monkeypatch, tmp_path)
    after_deadline = datetime(2027, 1, 4, 1, 6, tzinfo=UTC)
    before_deadline = subquadratic.SALE_ENDS_AT - timedelta(seconds=1)
    kept_ep = endpoints[f"{missing_mid}@subquadratic/prepaid"]
    assert kept_ep.catalog_valid_until == subquadratic.SALE_ENDS_AT
    assert kept_ep.catalog_is_current(at=before_deadline)
    assert not kept_ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT)
    assert not kept_ep.catalog_is_current(at=after_deadline)

    for mid in set(SUBQ_MODELS.values()) - {missing_mid}:
        live_ep = endpoints[f"{mid}@subquadratic/prepaid"]
        assert live_ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT)
        assert live_ep.catalog_is_current(at=after_deadline)

    # Verify runtime routing actually refuses the kept sale route and accepts list routes after deadline.
    settings = Settings(environment="test", storage_backend="memory")
    for mid in SUBQ_MODELS.values():
        ep_id = f"{mid}@subquadratic/prepaid"
        monkeypatch.setitem(MODEL_ENDPOINTS, ep_id, endpoints[ep_id])
    monkeypatch.setattr(catalog_data, "_utc_now", lambda: after_deadline)
    route_fn = decide_route_endpoint_candidates if missing_mid == SUBQ_SNAP_1_3 else chat_route_endpoint_candidates
    with pytest.raises(HTTPException) as exc:
        route_fn({"model": missing_mid, "provider": {"only": ["subquadratic"], "allow_fallbacks": False}}, settings)
    assert exc.value.status_code == 400
    for mid in set(SUBQ_MODELS.values()) - {missing_mid}:
        ok_fn = decide_route_endpoint_candidates if mid == SUBQ_SNAP_1_3 else chat_route_endpoint_candidates
        cands = ok_fn({"model": mid, "provider": {"only": ["subquadratic"], "allow_fallbacks": False}}, settings)
        assert [e.id for _, e in cands] == [f"{mid}@subquadratic/prepaid"]


@pytest.mark.parametrize(
    ("refresh_at", "markdown"),
    [
        (datetime(2027, 1, 4, 1, 6, tzinfo=UTC), _SUBQ_SALE_MD),
        (datetime(2026, 12, 26, 12, 0, tzinfo=UTC), _SUBQ_LIST_MD),
    ],
    ids=["after_deadline", "early_list_switch"],
)
@pytest.mark.parametrize("legacy_top_level", [False, True])
def test_subquadratic_operator_hold_only_write_preserves_sale_row_deadlines(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    refresh_at: datetime,
    markdown: str,
    legacy_top_level: bool,
) -> None:
    clock_now = [datetime(2026, 12, 25, 20, 0, tzinfo=UTC)]

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = clock_now[0]
            return instant if tz is None else instant.astimezone(tz)

    monkeypatch.setattr(pricing_manifest, "datetime", FixedDateTime)
    monkeypatch.setattr(pricing_base, "datetime", FixedDateTime)
    monkeypatch.setenv("SUBQ_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda url, **kw: {"data": _subq_inventory_rows()})
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: True)
    monkeypatch.setattr(subquadratic, "stream_check", lambda *a, **kw: True)
    monkeypatch.setattr(subquadratic, "_probe_snap", lambda key: True)

    manifest_path = tmp_path / "subquadratic.json"
    monkeypatch.setattr(subquadratic, "fetch_html", lambda url: _SUBQ_SALE_MD)
    cat = subquadratic.SubquadraticCatalog(
        subquadratic.CATALOG.spec, manifest_path=manifest_path, clock=lambda: clock_now[0],
    )
    cat.write_provider_manifest(cat.fetch())
    if legacy_top_level:
        legacy = json.loads(manifest_path.read_text(encoding="utf-8"))
        legacy["pricing_valid_until"] = subquadratic.SALE_ENDS_AT.isoformat()
        for row in legacy["models"]:
            row.pop("pricing_valid_until", None)
        manifest_path.write_text(json.dumps(legacy, indent=2) + "\n", encoding="utf-8")

    # Holding 2 of 3 baseline routes trips guard_manifest_prune with operator_hold_changes == 2,
    # exercising the operator_hold_only write path that keeps old sale rows on disk.
    clock_now[0] = refresh_at
    monkeypatch.setattr(subquadratic, "fetch_html", lambda url: markdown)
    held_spec = replace(
        subquadratic.CATALOG.spec,
        operator_hold_reasons={
            "subquadratic/subq-savant-1.4": "manual-review-hold",
            "subquadratic/subq-savant-1.5": "manual-review-hold",
        },
    )
    cat_held = subquadratic.SubquadraticCatalog(
        held_spec, manifest_path=manifest_path, clock=lambda: clock_now[0],
    )
    notes = cat_held.write_provider_manifest(cat_held.fetch())
    assert any("operator hold(s); kept all other old rows" in note for note in notes)

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "pricing_valid_until" not in raw
    by_id = {row["id"]: row for row in raw["models"]}
    assert by_id["subquadratic/subq-savant-1.4"]["routable"] is False
    assert by_id["subquadratic/subq-savant-1.5"]["routable"] is False
    snap = by_id[SUBQ_SNAP_1_3]
    assert snap["routable"] is True
    assert snap["input_token_price_per_m"] == 20_000
    assert snap["pricing_valid_until"] == subquadratic.SALE_ENDS_AT.isoformat()
    for row in raw["models"]:
        assert row["pricing_valid_until"] == subquadratic.SALE_ENDS_AT.isoformat()

    endpoints = _subq_endpoints_from_dir(monkeypatch, tmp_path)
    snap_ep = endpoints[f"{SUBQ_SNAP_1_3}@subquadratic/prepaid"]
    assert snap_ep.catalog_valid_until == subquadratic.SALE_ENDS_AT
    assert not snap_ep.catalog_is_current(at=subquadratic.SALE_ENDS_AT)


def test_synthetic_probes_savant_and_qwen4_parameters_and_budgets() -> None:
    for version in ("1.4", "1.5"):
        mid = f"subquadratic/subq-savant-{version}"
        assert _rotation_omits_temperature("subquadratic", mid) is True
        assert _rotation_sampling_parameters("subquadratic", mid) == {}
        assert _rotation_max_tokens("subquadratic", mid) == 512

    for provider, model in (
        ("river", "qwen/qwen4-35b-a3b"),
        ("deepinfra", "qwen/qwen4-35b-a3b"),
        ("alibaba", "qwen/qwen4-max"),
        ("venice", "qwen/qwen-4-35b-a3b"),
        ("venice", "qwen/qwen-4-max"),
        ("other", "qwen/qwen4-35b-a3b"),
    ):
        assert _rotation_max_tokens(provider, model) == 512
        assert _rotation_omits_temperature(provider, model) is False
        assert _rotation_sampling_parameters(provider, model) == {"temperature": 0}

    # Unrelated providers and models remain unchanged.
    assert _rotation_max_tokens("together", "meta-llama/llama-3.1-8b-instruct") == 16
    assert _rotation_sampling_parameters("together", "meta-llama/llama-3.1-8b-instruct") == {"temperature": 0}
    assert _rotation_max_tokens("anthropic", "anthropic/claude-haiku-4.5") == 16
    assert _rotation_sampling_parameters("deepseek", "deepseek/deepseek-v4-pro") == {"temperature": 0}

    # Verify both rotation and throughput probes actually omit temperature and send reasoning budget.
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        sse = (
            'data: {"id":"c1","model":"subq-savant-1.5","choices":[{"delta":{"content":"PONG"},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":8,"completion_tokens":32,"total_tokens":40}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={
                "content-type": "text/event-stream",
                "x-trustedrouter-provider": "subquadratic",
                "x-trustedrouter-served-model": "subquadratic/subq-savant-1.5",
            },
            content=sse.encode("utf-8"),
        )

    async def _run() -> None:
        target = SyntheticTarget("canonical", "https://api.trustedrouter.com/v1", "us-central1")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            for version in ("1.4", "1.5"):
                mid = f"subquadratic/subq-savant-{version}"
                rot = await provider_rotation_probe(
                    http_client, target, monitor_region="us-central1",
                    api_key="test-key", provider="subquadratic", model=mid,
                )
                assert rot.status == "success"
                thr = await provider_throughput_probe(
                    http_client, target, monitor_region="us-central1",
                    api_key="test-key", provider="subquadratic", model=mid,
                )
                assert thr.status == "success"

    asyncio.run(_run())
    assert len(seen_bodies) == 4
    for body in seen_bodies:
        assert "temperature" not in body
        assert body["max_tokens"] == 512
