from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tests.fixture_routes import drop_routes
from tests.lifecycle_clock import catalog_predates
from tests.pinned_manifests import (
    GLM_5_2_ROUTES,
    GROK_47,
    NOVITA_TENCENT_HY3,
    OPENROUTER_GLM_5_2,
    OPENROUTER_QWEN_3_5_397B,
    OPENROUTER_TENCENT_HY3,
    PARASAIL_QWEN_3_5_397B,
    build_manifest_rows,
)
from tests.provider_holds import assert_provider_still_serves, assert_still_served
from trusted_router import catalog_ingest, provider_lifecycle
from trusted_router.catalog import (
    ADVISOR_CATALOG_MODEL_ORDERS,
    ADVISOR_MODEL_ID,
    ARCHIMEDES_1_0_BACKING_MODEL_ID,
    ARCHIMEDES_1_0_MODEL_ID,
    ARISTOTLE_1_0_MODEL_ID,
    ARISTOTLE_1_1_MODEL_ID,
    ARISTOTLE_2_0_MODEL_ID,
    ARISTOTLE_MODEL_ID,
    ATHENA_1_0_MODEL_ID,
    ATHENA_2_0_MODEL_ID,
    ATHENA_MODEL_ID,
    AUTO_MODEL_ID,
    CONFIDENTIAL_MODEL_ID,
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
    E2E_MODEL_ID,
    EU_FOCUSED_PROVIDER_ORDER,
    EU_MODEL_ID,
    FUSION_MODEL_ID,
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    IRIS_1_0_MODEL_ID,
    IRIS_2_0_MODEL_ID,
    IRIS_3_0_MODEL_ID,
    IRIS_MODEL_ID,
    LIBERTY_1_0_1M_MODEL_ID,
    LIBERTY_1_0_MODEL_ID,
    LIBERTY_2_0_MODEL_ID,
    LIBERTY_3_0_MODEL_ID,
    LIBERTY_4_0_MODEL_ID,
    LIBERTY_4_1_MODEL_ID,
    MAPREDUCE_MODEL_ID,
    META_MODEL_IDS,
    MODEL_ENDPOINTS,
    MODELS,
    OPEN_PATCHER_A1_MODEL_ID,
    OPEN_PATCHER_FAST1_MODEL_ID,
    OPEN_PATCHER_G1_MODEL_ID,
    OPEN_PATCHER_G2_MODEL_ID,
    OPEN_PATCHER_G3_MODEL_ID,
    OPEN_PATCHER_S1_MODEL_ID,
    OPEN_PATCHER_S2_MODEL_ID,
    OPEN_PATCHER_S3_MODEL_ID,
    PARASAIL_LIBERTY_2_0_MODEL_ID,
    PLATO_1_0_MODEL_ID,
    PLATO_3_0_MODEL_ID,
    PLATO_4_0_MODEL_ID,
    PLATO_MODEL_ID,
    PLATO_PRO_1_0_MODEL_ID,
    PLATO_PRO_2_0_MODEL_ID,
    PLATO_PRO_MODEL_ID,
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_STANDARD,
    PRIVACY_TIER_ZERO_RETENTION,
    PROMETHEUS_1_0_1M_MODEL_ID,
    PROMETHEUS_1_0_MODEL_ID,
    PROMETHEUS_2_0_MODEL_ID,
    PROMETHEUS_3_0_MODEL_ID,
    PROMETHEUS_4_0_MODEL_ID,
    PROMETHEUS_MODEL_ID,
    PROVIDER_JURISDICTION_US,
    PROVIDERS,
    SELECTOR_MODEL_ID,
    SOCRATES_1_0_MODEL_ID,
    SOCRATES_1_1_MODEL_ID,
    SOCRATES_2_0_MODEL_ID,
    SOCRATES_3_0_MODEL_ID,
    SOCRATES_MODEL_ID,
    SOCRATES_PRO_1_0_MODEL_ID,
    SOCRATES_PRO_MODEL_ID,
    SOCRATES_PRO_PLUS_1_0_MODEL_ID,
    SOCRATES_PRO_PLUS_MODEL_ID,
    SYNTH_MODEL_ID,
    VERIFIED_MODEL_ID,
    ZDR_MODEL_ID,
    ZEUS_1_0_MINI_MODEL_ID,
    ZEUS_1_0_MODEL_ID,
    ZEUS_2_0_MODEL_ID,
    ZEUS_3_0_MODEL_ID,
    ZEUS_MODEL_ID,
    InvalidAutoModelOrder,
    Model,
    ModelEndpoint,
    auto_candidate_models,
    canonical_orchestration_model_id,
    endpoint_privacy_tier,
    endpoint_stores_content,
    endpoint_zero_data_retention,
    endpoints_for_model,
    meta_candidate_models,
    model_eu_focused_provider_available,
    model_open_weights,
    model_to_openrouter_shape,
    model_us_provider_available,
    orchestration_primitive,
    orchestration_role,
    provider_privacy_tier,
)
from trusted_router.catalog_data import (
    PLATO_4_0_CATALOG_MODEL_ORDER,
    SOCRATES_3_0_CATALOG_MODEL_ORDER,
    SYNTH_PROMETHEUS_4_MODEL_ORDER,
    SYNTH_QUALITY_1M_MODEL_ORDER,
    SYNTH_ZEUS_3_MODEL_ORDER,
)
from trusted_router.catalog_ingest import (
    _PROVIDER_MODELS_DIR,
    _author_provider,
    _authoritative_provider_model_ids,
    _is_provider_deprecated_model,
    _modalities,
)
from trusted_router.config import Settings
from trusted_router.gateway_confidential_routes import local_gateway_endpoint
from trusted_router.main import create_app
from trusted_router.open_weight_checkpoints import API_ONLY_MODELS, PUBLISHED_CHECKPOINTS
from trusted_router.pricing import _customer_price
from trusted_router.provider_lifecycle import (
    BASETEN_SEPTEMBER_2026_RETIREMENT_AT,
    CONFIDENTIAL_AI_FLASH_1017_RETIREMENT_AT,
    FIREWORKS_SEPTEMBER_2026_RETIREMENT_AT,
    TOGETHER_NOVEMBER_6_RETIREMENT_AT,
    WAFER_KIMI_K26_RETIREMENT_AT,
    XIAOMI_MIMO_V25_PRO_ULTRASPEED_RETIREMENT_AT,
)
from trusted_router.routes.internal.gateway import _gateway_provider_route_payload
from trusted_router.routing import chat_route_candidates, chat_route_endpoint_candidates


def _cataloged_model_ids(model_ids: list[str]) -> list[str]:
    return [model_id for model_id in model_ids if model_id in MODELS]


def _listed_row(provider: str, model_id: str) -> dict[str, Any] | None:
    """The provider's committed manifest row for a model it still lists. The
    hourly refresh marks a delisted row unroutable, so it has no route to check."""
    raw = json.loads((_PROVIDER_MODELS_DIR / f"{provider}.json").read_text(encoding="utf-8"))
    return next(
        (
            row
            for row in raw.get("models", [])
            if isinstance(row, dict)
            and row.get("id") == model_id
            and row.get("routable") is not False
            and not _is_provider_deprecated_model(
                provider, model_id, row.get("upstream_id") or model_id
            )
        ),
        None,
    )


def _delisted(endpoint_id: str) -> bool:
    """Whether the route's provider no longer lists its model."""
    model_id, _, route = endpoint_id.partition("@")
    return _listed_row(route.split("/")[0], model_id) is None


def _serve_on_fixture_routes(
    monkeypatch: pytest.MonkeyPatch, model_id: str, *routes: tuple[str, str],
) -> Model:
    """Serve a chat model on these (provider, usage type) fixture routes, in
    order, beside any the catalog has; a model the catalog lost is put back.
    Privacy posture comes from the catalog's own provider and per-model rules."""
    model = MODELS.get(model_id)
    if model is None:
        model = Model(
            id=model_id,
            name=model_id,
            provider=_author_provider(model_id, [{"tr_provider_slug": routes[0][0]}]) or "",
            context_length=128_000,
        )
        monkeypatch.setitem(MODELS, model_id, model)
    for provider, usage_type in routes:
        suffix = "prepaid" if usage_type == "Credits" else "byok"
        endpoint = ModelEndpoint(
            id=f"{model_id}@{provider}/{suffix}",
            model_id=model_id,
            provider=provider,
            usage_type=usage_type,
            upstream_id=f"fixture-{provider}",
            prompt_price_microdollars_per_million_tokens=1_000_000,
            completion_price_microdollars_per_million_tokens=3_000_000,
            published_prompt_price_microdollars_per_million_tokens=1_000_000,
            published_completion_price_microdollars_per_million_tokens=3_000_000,
        )
        monkeypatch.setitem(MODEL_ENDPOINTS, endpoint.id, endpoint)
    return model


def test_archimedes_private_proxy_tracks_mistral_large_without_exposing_it() -> None:
    if ARCHIMEDES_1_0_BACKING_MODEL_ID not in MODELS:
        # Without its backing model the proxy is not offered at all.
        assert ARCHIMEDES_1_0_MODEL_ID not in MODELS
        return
    archimedes = MODELS[ARCHIMEDES_1_0_MODEL_ID]
    backing = MODELS[ARCHIMEDES_1_0_BACKING_MODEL_ID]
    archimedes_shape = model_to_openrouter_shape(archimedes)
    backing_shape = model_to_openrouter_shape(backing)

    assert [candidate.id for candidate in meta_candidate_models(archimedes.id)] == [backing.id]
    assert archimedes.context_length == backing.context_length
    assert archimedes.supported_parameters == backing.supported_parameters
    assert archimedes.input_modalities == backing.input_modalities
    assert archimedes.output_modalities == backing.output_modalities
    assert archimedes.price_tiers == backing.price_tiers
    assert archimedes_shape["pricing"] == backing_shape["pricing"]

    metadata = archimedes_shape["trustedrouter"]
    assert metadata["route_kind"] == "private_proxy"
    assert metadata["configuration_hidden"] is True
    assert metadata["auto_candidates"] is None
    assert metadata["byok_available"] is False
    assert metadata["orchestration_primitive"] is None
    assert metadata["orchestration_role"] == "private_proxy"
    assert metadata["provider_zero_data_retention"] is False
    assert metadata["provider_confidential_compute"] is False
    assert metadata["provider_e2ee"] is False
    assert metadata["privacy_tier"] == PRIVACY_TIER_STANDARD

    encoded = json.dumps(archimedes_shape)
    assert ARCHIMEDES_1_0_BACKING_MODEL_ID not in encoded
    assert "mistral-large-4" not in encoded


def test_kimi_routes_carry_their_manifests_ids_and_prices() -> None:
    assert "kimi" in PROVIDERS
    # Each host that lists Kimi K3 serves it on the exact upstream id its
    # manifest names, and Moonshot's own route at Moonshot's price, marked up.
    for provider in ("kimi", "novita", "siliconflow", "baseten", "nebius", "fireworks"):
        row = _listed_row(provider, "moonshotai/kimi-k3")
        if row is None:
            continue
        endpoint = MODEL_ENDPOINTS[f"moonshotai/kimi-k3@{provider}/prepaid"]
        assert endpoint.upstream_id == row["upstream_id"], provider
        if provider == "kimi":
            assert endpoint.prompt_price_microdollars_per_million_tokens == _customer_price(
                int(row["input_token_price_per_m"])
            )
            assert endpoint.completion_price_microdollars_per_million_tokens == _customer_price(
                int(row["output_token_price_per_m"])
            )
            assert endpoint.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == (
                _customer_price(int(row["cached_input_token_price_per_m"]))
            )
    highspeed = _listed_row("kimi", "moonshotai/kimi-k2.7-code-highspeed")
    if highspeed is not None:
        assert (
            MODEL_ENDPOINTS["moonshotai/kimi-k2.7-code-highspeed@kimi/prepaid"].upstream_id
            == highspeed["upstream_id"]
        )
    # A headline price is one of the model's own routes' prices.
    if "moonshotai/kimi-k3" in MODELS:
        kimi_k3 = MODELS["moonshotai/kimi-k3"]
        kimi_k3_endpoints = endpoints_for_model(kimi_k3.id)
        assert kimi_k3.prompt_price_microdollars_per_million_tokens in {
            endpoint.prompt_price_microdollars_per_million_tokens for endpoint in kimi_k3_endpoints
        }
        assert kimi_k3.completion_price_microdollars_per_million_tokens in {
            endpoint.completion_price_microdollars_per_million_tokens
            for endpoint in kimi_k3_endpoints
        }


@pytest.mark.live_catalog
def test_every_catalog_model_has_integer_prices_and_valid_provider() -> None:
    assert len(PROVIDERS) >= 8
    assert len(MODELS) >= 100
    for model in MODELS.values():
        assert model.provider in PROVIDERS
        assert isinstance(model.prompt_price_microdollars_per_million_tokens, int)
        assert isinstance(model.completion_price_microdollars_per_million_tokens, int)
        assert isinstance(model.minimum_charge_microdollars, int)
        assert model.prompt_price_microdollars_per_million_tokens >= 0
        assert model.completion_price_microdollars_per_million_tokens >= 0
        assert model.minimum_charge_microdollars >= 0
        assert (
            model.prompt_price_microdollars_per_million_tokens
            <= model.published_prompt_price_microdollars_per_million_tokens
        )
        assert (
            model.completion_price_microdollars_per_million_tokens
            <= model.published_completion_price_microdollars_per_million_tokens
        )


@pytest.mark.catalog_as_built
def test_parasail_liberty_catalog_publishes_fixed_credits_only_price() -> None:
    model = MODELS[PARASAIL_LIBERTY_2_0_MODEL_ID]
    shape = model_to_openrouter_shape(model)

    assert shape["pricing"]["prompt"] == "0.000002"
    assert shape["pricing"]["completion"] == "0.000019"
    assert shape["pricing"]["minimum"] == "0.001"
    assert shape["trustedrouter"]["prompt_price_microdollars_per_million_tokens"] == 2_000_000
    assert shape["trustedrouter"]["completion_price_microdollars_per_million_tokens"] == 19_000_000
    assert shape["trustedrouter"]["minimum_charge_microdollars"] == 1_000
    assert shape["trustedrouter"]["prepaid_available"] is True
    assert shape["trustedrouter"]["byok_available"] is False
    assert shape["trustedrouter"]["route_kind"] == "advisor_orchestration"
    assert [candidate.id for candidate in meta_candidate_models(model.id)] == [
        "nvidia/nemotron-3-ultra-550b-a55b",
        LIBERTY_1_0_1M_MODEL_ID,
        LIBERTY_1_0_MODEL_ID,
    ]


@pytest.mark.live_catalog
def test_every_prepaid_endpoint_is_backed_by_attested_gateway_dispatch() -> None:
    # Only the measured local worker has no external provider adapter.
    assert "trustedrouter" not in GATEWAY_PREPAID_PROVIDER_SLUGS
    for endpoint in MODEL_ENDPOINTS.values():
        if endpoint.usage_type != "Credits":
            continue
        if endpoint.provider == "trustedrouter":
            assert endpoint.id in {"hixtube/peanut@trustedrouter/prepaid", "hixtube/walnut@trustedrouter/prepaid"}
            assert local_gateway_endpoint(endpoint)
        else:
            assert endpoint.provider in GATEWAY_PREPAID_PROVIDER_SLUGS


def test_model_storage_flag_is_gateway_scoped_endpoint_flag_is_provider_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = _serve_on_fixture_routes(
        monkeypatch, "fixture/openai-chat", ("openai", "Credits"), ("openai", "BYOK"),
    )
    shape = model_to_openrouter_shape(model)
    meta = shape["trustedrouter"]

    # Top-level trustedrouter.stores_content is the router's own retention
    # contract: the attested gateway does not persist prompts or outputs.
    assert meta["stores_content"] is False

    # Endpoint rows still expose upstream-provider posture separately, so
    # dashboards can distinguish TR no-retention from provider ZDR/unknown.
    openai_endpoints = [
        endpoint for endpoint in meta["endpoints"] if endpoint["provider"] == "openai"
    ]
    by_usage = {endpoint["usage_type"]: endpoint for endpoint in openai_endpoints}
    # An unreviewed model remains conservative even on a managed ZDR account.
    assert by_usage["Credits"]["stores_content"] is True
    assert by_usage["Credits"]["provider_zero_data_retention"] is False
    assert by_usage["Credits"]["zero_data_retention_scope"] is None
    assert by_usage["Credits"]["retention"]["mode"] == "unverified"
    assert by_usage["BYOK"]["stores_content"] is True
    assert by_usage["BYOK"]["provider_zero_data_retention"] is False
    assert by_usage["BYOK"]["zero_data_retention_scope"] is None


_NATIVE_PROVIDER_LINEUPS = [
    (
        "nebius",
        18,
        [
            # Nebius retired Meta-Llama-3.1-8B + gemma-2-2b-it earlier, then
            # announced 11 more Token Factory model retirements for
            # 2026-06-22 and 12 more for 2026-08-31. Those are intentionally
            # absent after their cutovers; this contract keeps representative
            # non-deprecated Nebius routes alive. Qwen3.5-397B-A17B and
            # DeepSeek-V4-Pro retired on 2026-11-09 (October 30 notice); these
            # canaries follow the successors that notice names.
            "qwen/qwen3.8-27b",
            "deepseek/deepseek-v4.1-flash-1017",
            # M3 retires on Dec 21; keep both funding modes under test.
            "z-ai/glm-5.3",
            "moonshotai/kimi-k3",
        ],
    ),
    (
        "minimax",
        2,
        [
            # MiniMax's /v1/models stopped listing the M2.x family on
            # 2026-10-19; M3 and M3.1 Flash are its lineup today.
            "minimax/minimax-m3",
            "minimax/minimax-m3.1-flash",
        ],
    ),
    (
        "google-ai-studio",
        5,
        [
            # gemini-3.5-flash retired on AI Studio on 2026-10-10.
            "google/gemini-3.6-flash",
            "google/gemini-3.8-flash",
            "google/gemini-3.1-flash-image-preview",
        ],
    ),
    (
        "grok",
        5,
        [
            "x-ai/grok-4.6",
            "x-ai/grok-4.5",
            "x-ai/grok-4.3",
        ],
    ),
    (
        "zai",
        6,
        [
            "z-ai/glm-5.2",
            "z-ai/glm-5.1",
            "z-ai/glm-5",
        ],
    ),
]


@pytest.mark.parametrize(
    ("provider", "sample_ids"),
    [(provider, sample_ids) for provider, _count, sample_ids in _NATIVE_PROVIDER_LINEUPS],
)
def test_native_provider_catalog_preserves_live_model_ids(
    provider: str,
    sample_ids: list[str],
) -> None:
    """Provider-native `/models` feeds can be ahead of OpenRouter's
    endpoint feed. TR should publish those routes with exact upstream
    IDs so the enclave can dispatch them without strip-author bugs."""
    from tests import catalog_vehicles

    built = catalog_vehicles.registry_endpoints()
    for model_id in sample_ids:
        row = _listed_row(provider, model_id)
        if row is None:
            continue
        for usage in ("prepaid", "byok"):
            assert built[f"{model_id}@{provider}/{usage}"].upstream_id == (
                row.get("upstream_id") or model_id
            )


@pytest.mark.provider_health
@pytest.mark.parametrize(("provider", "min_model_count", "sample_ids"), _NATIVE_PROVIDER_LINEUPS)
def test_native_provider_catalogs_still_serve_their_lineups(
    provider: str,
    min_model_count: int,
    sample_ids: list[str],
) -> None:
    provider_model_ids = {
        endpoint.model_id for endpoint in MODEL_ENDPOINTS.values() if endpoint.provider == provider
    }

    assert len(provider_model_ids) >= min_model_count
    for model_id in sample_ids:
        assert_still_served(f"{model_id}@{provider}/prepaid")
        assert_still_served(f"{model_id}@{provider}/byok")


@pytest.mark.live_catalog
def test_novita_native_catalog_preserves_every_eligible_manifest_row() -> None:
    from tests import catalog_vehicles
    from trusted_router.catalog_ingest import (
        _PROVIDER_MODELS_DIR,
        _is_provider_deprecated_model,
        _supplemental_provider_models_and_endpoints,
    )

    raw = json.loads((_PROVIDER_MODELS_DIR / "novita.json").read_text(encoding="utf-8"))
    expected = {
        row["id"]: row.get("upstream_id") or row["id"]
        for row in raw["models"]
        if row.get("routable") is not False
        and row.get("model_type") in (None, "chat")
        and "chat/completions" in row.get("endpoints", [])
        and row.get("input_token_price_per_m", 0) > 0
        and row.get("output_token_price_per_m", 0) > 0
        and not _is_provider_deprecated_model(
            "novita", row["id"], row.get("upstream_id") or row["id"],
        )
    }
    # Test the complete priced native feed before the separate account/health
    # filters. A fixed count rejects legitimate retirements yet misses dropped
    # routes whenever enough other models remain.
    _, endpoints = _supplemental_provider_models_and_endpoints()
    for usage in ("Credits", "BYOK"):
        actual = {
            endpoint.model_id: endpoint.upstream_id
            for endpoint in endpoints.values()
            if endpoint.provider == "novita" and endpoint.usage_type == usage
        }
        assert actual == expected
    built = catalog_vehicles.registry_endpoints()
    for model_id in (
        "moonshotai/kimi-k2.6", "deepseek/deepseek-ocr-2", "tencent/hy3",
        "xiaomimimo/mimo-v2.5-pro", "zai-org/glm-5.1", "Sao10K/L3-8B-Stheno-v3.2",
    ):
        if model_id not in expected:
            continue
        for usage in ("prepaid", "byok"):
            assert built[f"{model_id}@novita/{usage}"].upstream_id == expected[model_id]


def test_cerebras_native_catalog_preserves_every_live_model_id() -> None:
    expected = _authoritative_provider_model_ids("cerebras")
    provider_model_ids = {
        endpoint.model_id
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == "cerebras"
    }

    assert provider_model_ids == expected
    for model_id in expected:
        assert f"{model_id}@cerebras/prepaid" in MODEL_ENDPOINTS
        assert f"{model_id}@cerebras/byok" in MODEL_ENDPOINTS


@pytest.mark.live_catalog
def test_non_chat_deepseek_ocr_is_not_routable_as_chat() -> None:
    assert "deepseek/deepseek-ocr-2@deepseek/prepaid" not in MODEL_ENDPOINTS
    assert "deepseek/deepseek-ocr-2@deepseek/byok" not in MODEL_ENDPOINTS


def test_minimax_public_ids_map_to_exact_upstream_ids() -> None:
    # MiniMax's upstream ids are case-sensitive (MiniMax-M3): each route uses
    # the exact id MiniMax's own feed names.
    from tests import catalog_vehicles

    built = catalog_vehicles.registry_endpoints()
    for endpoint_id in (
        "minimax/minimax-m3@minimax/prepaid",
        "minimax/minimax-m3@minimax/byok",
        "minimax/minimax-m3.1-flash@minimax/prepaid",
        "minimax/minimax-m3.1-flash@minimax/byok",
    ):
        model_id = endpoint_id.partition("@")[0]
        row = _listed_row("minimax", model_id)
        if row is not None:
            assert built[endpoint_id].upstream_id == (row.get("upstream_id") or model_id)


def test_grok_45_uses_xai_native_model_id_and_pricing() -> None:
    row = _listed_row("grok", "x-ai/grok-4.5")
    if row is None:
        return
    model = MODELS["x-ai/grok-4.5"]
    prepaid = MODEL_ENDPOINTS["x-ai/grok-4.5@grok/prepaid"]
    byok = MODEL_ENDPOINTS["x-ai/grok-4.5@grok/byok"]

    assert model.provider == "grok"
    assert model.context_length == row["context_length"]
    assert prepaid.upstream_id == row["upstream_id"]
    assert byok.upstream_id == row["upstream_id"]
    assert prepaid.prompt_price_microdollars_per_million_tokens > 0
    assert prepaid.completion_price_microdollars_per_million_tokens > 0
    assert prepaid.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens is not None


@pytest.mark.parametrize("native_id", ["grok-4.6", "grok-4.7"])
def test_grok_uses_xai_native_model_id_and_long_context_pricing(native_id: str) -> None:
    row = _listed_row("grok", f"x-ai/{native_id}")
    if row is None:
        return
    model = MODELS[f"x-ai/{native_id}"]
    prepaid = MODEL_ENDPOINTS[f"x-ai/{native_id}@grok/prepaid"]
    byok = MODEL_ENDPOINTS[f"x-ai/{native_id}@grok/byok"]

    assert model.provider == "grok"
    assert model.context_length == row["context_length"]
    assert prepaid.upstream_id == native_id
    assert byok.upstream_id == native_id
    assert set(model.input_modalities) == set(row["input_modalities"])
    assert "tools" in model.supported_parameters
    assert [tier.max_prompt_tokens for tier in prepaid.price_tiers] == [
        tier["max_prompt_tokens"] for tier in row["price_tiers"]
    ]
    for tier in prepaid.price_tiers:
        assert tier.prompt_price_microdollars_per_million_tokens > 0
        assert tier.completion_price_microdollars_per_million_tokens > 0
        assert tier.prompt_cached_price_microdollars_per_million_tokens is not None


@pytest.mark.provider_health
@pytest.mark.parametrize("native_id", ["grok-4.5", "grok-4.6", "grok-4.7"])
def test_xai_discounts_cached_input_on_grok(native_id: str) -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    endpoint_id = f"x-ai/{native_id}@grok/prepaid"
    if endpoint_id not in MODEL_ENDPOINTS:
        return
    for tier in MODEL_ENDPOINTS[endpoint_id].price_tiers:
        assert tier.prompt_cached_price_microdollars_per_million_tokens is not None
        assert (
            0
            < tier.prompt_cached_price_microdollars_per_million_tokens
            < tier.prompt_price_microdollars_per_million_tokens
        )


def test_grok_47_advertises_verified_capabilities(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The catalog's own ingestion of a pinned row: the expected parameters are
    # fixed, not derived from the feature mapping this checks.
    models, endpoints = build_manifest_rows(monkeypatch, tmp_path, "grok", [GROK_47])
    expected = {
        "tools", "tool_choice", "reasoning_effort", "temperature", "top_p", "seed",
        "response_format", "structured_outputs",
    }
    for parameters in (
        models["x-ai/grok-4.7"].supported_parameters,
        endpoints["x-ai/grok-4.7@grok/prepaid"].supported_parameters,
    ):
        assert expected <= set(parameters)
        # xAI explicitly ignores these for Grok 4.20 and newer.
        assert not {"logprobs", "top_logprobs"} & set(parameters)


def test_openai_astra_uses_first_party_long_context_vision_route() -> None:
    row = _listed_row("openai", "openai/gpt-6-astra")
    if row is None:
        return
    model = MODELS["openai/gpt-6-astra"]
    prepaid = MODEL_ENDPOINTS["openai/gpt-6-astra@openai/prepaid"]
    byok = MODEL_ENDPOINTS["openai/gpt-6-astra@openai/byok"]

    assert model.provider == "openai"
    assert model.context_length == row["context_length"]
    assert set(model.input_modalities) == {"text", "image"}
    assert {"tools", "reasoning", "reasoning_effort", "structured_outputs"} <= set(
        model.supported_parameters
    )
    assert prepaid.upstream_id == row["upstream_id"]
    assert byok.upstream_id == row["upstream_id"]
    # OpenAI's long-context tiers, marked up.
    assert [
        (
            tier.max_prompt_tokens,
            tier.prompt_price_microdollars_per_million_tokens,
            tier.prompt_cached_price_microdollars_per_million_tokens,
            tier.completion_price_microdollars_per_million_tokens,
        )
        for tier in prepaid.price_tiers
    ] == [
        (
            tier["max_prompt_tokens"],
            _customer_price(tier["input_token_price_per_m"]),
            _customer_price(tier["cached_input_token_price_per_m"]),
            _customer_price(tier["output_token_price_per_m"]),
        )
        for tier in row["price_tiers"]
    ]


def test_qwen_38_routes_only_through_hosts_with_verified_pricing() -> None:
    model_id = "qwen/qwen3.8-max"

    for provider in ("novita", "atlas-cloud", "fireworks"):
        endpoint_id = f"{model_id}@{provider}/prepaid"
        assert endpoint_id in MODEL_ENDPOINTS or _delisted(endpoint_id), endpoint_id
    assert f"{model_id}@alibaba/prepaid" not in MODEL_ENDPOINTS
    assert f"{model_id}@alibaba/byok" not in MODEL_ENDPOINTS


def test_novita_hy3_uses_live_provider_id_and_price_floor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Novita's routes built from its pinned manifest row, whatever Novita lists
    # today. Tencent has several independent hosts, so this checks the Novita
    # endpoint itself; the model's window is its first host's (see
    # test_a_model_whose_author_has_no_route_advertises_its_first_hosts_window).
    _models, endpoints = build_manifest_rows(monkeypatch, tmp_path, "novita", [NOVITA_TENCENT_HY3])
    prepaid = endpoints["tencent/hy3@novita/prepaid"]
    byok = endpoints["tencent/hy3@novita/byok"]

    assert prepaid.upstream_id == "tencent/hy3"
    assert byok.upstream_id == "tencent/hy3"
    # Novita's feed prices 100x below its public table ($0.14, $0.58 and
    # $0.035 per million); its manifest's scale restores them before the 5.5%
    # markup, instead of the $0.01/M floor.
    assert prepaid.prompt_price_microdollars_per_million_tokens == 147_700
    assert prepaid.completion_price_microdollars_per_million_tokens == 611_900
    assert prepaid.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == 36_925


@pytest.mark.live_catalog
def test_minimax_empty_operator_routes_are_not_prepaid() -> None:
    for model_id in ("minimax/minimax-m2.1", "minimax/minimax-m2.5"):
        assert f"{model_id}@minimax/prepaid" not in MODEL_ENDPOINTS
        byok = f"{model_id}@minimax/byok"
        assert byok in MODEL_ENDPOINTS or _delisted(byok), byok


@pytest.mark.parametrize(
    ("provider", "model_ids"),
    [
        (
            "gmi",
            ("google/gemma-4-26b-a4b-it", "google/gemma-4-31b-it"),
        ),
        (
            "parasail",
            (
                "deepseek/deepseek-v3.2",
                "moonshotai/kimi-k2.5",
                "qwen/qwen3-235b-a22b-2507",
                "stepfun/step-3.5-flash",
                "z-ai/glm-4.7",
                "z-ai/glm-5",
            ),
        ),
        (
            "novita",
            (
                "deepseek/deepseek-prover-v2-671b",
                "meta-llama/llama-3-8b-instruct",
                "qwen/qwen2.5-vl-72b-instruct",
                "qwen/qwen3-4b-fp8",
            ),
        ),
    ],
)
def test_operator_unavailable_provider_routes_are_not_prepaid(
    provider: str, model_ids: tuple[str, ...]
) -> None:
    from tests import catalog_vehicles

    built = catalog_vehicles.registry_endpoints()
    for model_id in model_ids:
        if f"{model_id}@{provider}/byok" not in built:
            # Provider feeds may retire the route entirely. The suppression
            # contract applies only while the provider still advertises it.
            continue
        assert f"{model_id}@{provider}/prepaid" not in built
        assert f"{model_id}@{provider}/byok" in built


def test_minimax_m3_uses_provider_native_context_tiers() -> None:
    from tests import catalog_vehicles

    row = _listed_row("minimax", "minimax/minimax-m3")
    if row is None:
        return
    prepaid = catalog_vehicles.registry_endpoints()["minimax/minimax-m3@minimax/prepaid"]

    # The model row can come from the OpenRouter snapshot when that snapshot
    # catches up, but the provider-native MiniMax endpoint must still carry
    # MiniMax's exact context-tier billing data, marked up.
    assert [
        (
            tier.max_prompt_tokens,
            tier.prompt_price_microdollars_per_million_tokens,
            tier.completion_price_microdollars_per_million_tokens,
            tier.prompt_cached_price_microdollars_per_million_tokens,
        )
        for tier in prepaid.price_tiers
    ] == [
        (
            tier["max_prompt_tokens"],
            _customer_price(tier["input_token_price_per_m"]),
            _customer_price(tier["output_token_price_per_m"]),
            _customer_price(tier["cached_input_token_price_per_m"]),
        )
        for tier in row["price_tiers"]
    ]


@pytest.mark.live_catalog
def test_prompt_price_equals_published_under_uniform_markup() -> None:
    """Under the uniform pricing formula (cost+5.5%, $0.01/M floor), TR no
    longer carries a separate 1¢/M discount. `prompt_price_*` and
    `published_*` are the same number — the customer pays the headline
    price. Any model where they differ is either pre-formula leftover
    code or a bug."""
    for model in MODELS.values():
        if model.id == AUTO_MODEL_ID:
            # Auto's pricing is 0 — billing happens at the chosen
            # candidate's price. /v1/models surfaces a min/max range
            # derived from the candidate set.
            continue
        assert (
            model.prompt_price_microdollars_per_million_tokens
            == model.published_prompt_price_microdollars_per_million_tokens
        ), f"{model.id}: prompt_price != published_prompt"
        assert (
            model.completion_price_microdollars_per_million_tokens
            == model.published_completion_price_microdollars_per_million_tokens
        ), f"{model.id}: completion_price != published_completion"


def test_auto_candidate_order_rejects_meta_and_orchestration_models() -> None:
    with pytest.raises(InvalidAutoModelOrder, match="TR_AUTO_MODEL_ORDER"):
        auto_candidate_models(
            ",".join(
                [
                    AUTO_MODEL_ID,
                    SYNTH_MODEL_ID,
                    SOCRATES_1_1_MODEL_ID,
                    ADVISOR_MODEL_ID,
                    SELECTOR_MODEL_ID,
                    "mistralai/mistral-small-2603",
                ]
            )
        )


def test_app_startup_rejects_orchestration_in_auto_model_order() -> None:
    with pytest.raises(InvalidAutoModelOrder, match=SYNTH_MODEL_ID):
        create_app(
            Settings(environment="test", auto_model_order=SYNTH_MODEL_ID),
            configure_store_arg=False,
            init_observability=False,
        )


def test_auto_candidate_order_dedupes_unknowns() -> None:
    candidates = auto_candidate_models(
        ",".join(
            [
                "missing/provider",
                "mistralai/mistral-small-2603",
                "mistralai/mistral-small-2603",
                "deepseek/deepseek-v4-flash",
            ]
        )
    )

    assert [model.id for model in candidates] == [
        "mistralai/mistral-small-2603",
        "deepseek/deepseek-v4-flash",
    ]


def test_privacy_meta_models_expand_to_expected_provider_pools() -> None:
    assert ZDR_MODEL_ID in MODELS
    assert E2E_MODEL_ID in MODELS
    assert CONFIDENTIAL_MODEL_ID in MODELS
    assert VERIFIED_MODEL_ID in MODELS
    assert EU_MODEL_ID in MODELS
    assert SYNTH_MODEL_ID in MODELS
    assert FUSION_MODEL_ID in MODELS

    zdr = meta_candidate_models(ZDR_MODEL_ID)
    e2e = meta_candidate_models(E2E_MODEL_ID)
    confidential = meta_candidate_models(CONFIDENTIAL_MODEL_ID)
    eu = meta_candidate_models(EU_MODEL_ID)

    assert zdr
    assert e2e
    assert [model.id for model in confidential] == [model.id for model in e2e]
    assert [model.id for model in meta_candidate_models(VERIFIED_MODEL_ID)] == [model.id for model in e2e]
    assert eu
    assert eu[0].provider == "mistral"
    assert all(model.supports_chat for model in zdr + e2e)

    zdr_shape = model_to_openrouter_shape(MODELS[ZDR_MODEL_ID])
    e2e_shape = model_to_openrouter_shape(MODELS[E2E_MODEL_ID])
    confidential_shape = model_to_openrouter_shape(MODELS[CONFIDENTIAL_MODEL_ID])
    eu_shape = model_to_openrouter_shape(MODELS[EU_MODEL_ID])
    assert zdr_shape["trustedrouter"]["route_kind"] == "zdr_pool"
    assert e2e_shape["trustedrouter"]["route_kind"] == "e2e_pool"
    assert confidential_shape["trustedrouter"]["route_kind"] == "e2e_pool"
    assert confidential_shape["trustedrouter"]["canonical_model_id"] == E2E_MODEL_ID
    assert eu_shape["trustedrouter"]["route_kind"] == "eu_pool"
    assert zdr_shape["trustedrouter"]["auto_candidates"]
    assert e2e_shape["trustedrouter"]["auto_candidates"]
    assert eu_shape["trustedrouter"]["auto_candidates"]


@pytest.mark.live_catalog
def test_closed_provider_zdr_claims_are_route_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep public ZDR claims fail-closed for major closed providers.

    Amazon/Bedrock, Anthropic, and Google AI Studio remain outside
    trustedrouter/zdr until reviewed again. The managed Vertex account is
    contractually ZDR, but only its prepaid credential path may qualify.
    """
    provider_slugs_requiring_reverification = {
        "amazon",
        "anthropic",
        "aws",
        "bedrock",
        "amazon-bedrock",
        "google-ai-studio",
    }
    configured = provider_slugs_requiring_reverification & set(PROVIDERS)

    assert {"anthropic", "google-ai-studio"} <= configured
    for provider in sorted(configured):
        assert PROVIDERS[provider].provider_zero_data_retention is not True
        assert provider_privacy_tier(PROVIDERS[provider]) < PRIVACY_TIER_ZERO_RETENTION

    # Fixture routes of each kind stand beside whatever Vertex and OpenAI list.
    _serve_on_fixture_routes(monkeypatch, "fixture/vertex-chat", ("google-vertex", "Credits"))
    _serve_on_fixture_routes(
        monkeypatch, "fixture/openai-chat", ("openai", "Credits"), ("openai", "BYOK"),
    )
    vertex = PROVIDERS["google-vertex"]
    assert vertex.provider_zero_data_retention is False
    assert vertex.prepaid_zero_data_retention is True
    assert vertex.prepaid_zero_data_retention_effective_on == "2026-07-28"
    assert provider_privacy_tier(vertex) < PRIVACY_TIER_ZERO_RETENTION
    vertex_endpoints = [
        endpoint for endpoint in MODEL_ENDPOINTS.values() if endpoint.provider == "google-vertex"
    ]
    assert vertex_endpoints
    # Vertex BYOK routes (native service-account credentials) carry no
    # TrustedRouter retention claim; the prepaid ones are checked below.
    assert not any(
        endpoint_zero_data_retention(endpoint) for endpoint in vertex_endpoints if endpoint.usage_type == "BYOK"
    )
    vertex_endpoints = [endpoint for endpoint in vertex_endpoints if endpoint.usage_type == "Credits"]
    assert vertex_endpoints
    from trusted_router.managed_retention import managed_retention_policy

    for endpoint in vertex_endpoints:
        retention = managed_retention_policy(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, endpoint.usage_type,
        )
        assert retention is not None
        assert endpoint_zero_data_retention(endpoint) is retention.permits_strict_zdr
    assert not any(endpoint_zero_data_retention(endpoint) for endpoint in vertex_endpoints
                   if endpoint.model_id == "fixture/vertex-chat")

    # OpenAI's guarantee is deliberately narrower: it belongs to
    # TrustedRouter's managed prepaid account, starts on July 28, and was
    # activated only after a live retention smoke passed.
    assert PROVIDERS["openai"].provider_zero_data_retention is False
    assert PROVIDERS["openai"].prepaid_zero_data_retention is True
    assert PROVIDERS["openai"].prepaid_zero_data_retention_effective_on == "2026-07-28"
    openai_endpoints = [
        endpoint for endpoint in MODEL_ENDPOINTS.values() if endpoint.provider == "openai"
    ]
    assert any(endpoint.usage_type == "Credits" for endpoint in openai_endpoints)
    assert any(endpoint.usage_type == "BYOK" for endpoint in openai_endpoints)
    # The account commitment is not evidence for unreviewed or future models.
    for endpoint in openai_endpoints:
        retention = managed_retention_policy(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, endpoint.usage_type,
        )
        assert retention is not None
        assert endpoint_zero_data_retention(endpoint) is retention.permits_strict_zdr
    assert not any(endpoint_zero_data_retention(endpoint) for endpoint in openai_endpoints
                   if endpoint.model_id == "fixture/openai-chat")


@pytest.mark.live_catalog
def test_provider_deprecated_models_have_no_catalog_endpoints() -> None:
    from tests import catalog_vehicles

    built = catalog_vehicles.registry_endpoints()
    quarantined_routes = [
        ("xiaomi", "xiaomi/mimo-v2-flash"),
        ("xiaomi", "xiaomi/mimo-v2-pro"),
        ("friendli", "meta-llama/llama-3.3-70b-instruct"),
        ("google-ai-studio", "google/gemini-3.1-flash-lite-preview"),
        ("google-ai-studio", "google/gemini-2.5-flash-lite"),
        ("google-vertex", "google/gemini-3.1-flash-lite-preview"),
        ("novita", "baidu/ernie-4.5-vl-28b-a3b"),
        ("novita", "meta-llama/llama-3-70b-instruct"),
        ("makora", "amd/llama-3.3-70b-instruct-fp8-kv"),
        ("gmi", "anthropic/claude-fable-5"),
        ("gmi", "anthropic/claude-sonnet-5"),
        ("gmi", "anthropic/claude-opus-4.1"),
        ("deepinfra", "anthropic/claude-fable-5"),
        ("deepinfra", "anthropic/claude-sonnet-5"),
        ("phala", "anthropic/claude-sonnet-5"),
        ("phala", "anthropic/claude-opus-4.1"),
        ("together", "z-ai/glm-5"),
        ("deepseek", "deepseek/deepseek-r1-0528"),
        ("kimi", "moonshotai/kimi-k2-thinking"),
        ("mistral", "mistralai/mixtral-8x22b-instruct"),
        ("lightning", "openai/gpt-5-mini"),
        # atlas-cloud (#244) advertises these openai/* models but its router
        # returns 400 "router not found"; provider-scoped quarantine.
        ("atlas-cloud", "openai/gpt-4.1"),
        # Removed from /models and authenticated chat returns 400 not found (2026-10-24).
        ("atlas-cloud", "openai/gpt-4.1-mini"),
        ("atlas-cloud", "openai/gpt-4o"),
        ("atlas-cloud", "openai/gpt-5.1-codex"),
        ("atlas-cloud", "openai/o3-pro"),
    ]

    for provider, model_id in quarantined_routes:
        assert not [
            endpoint
            for endpoint in built.values()
            if endpoint.provider == provider and endpoint.model_id == model_id
        ], f"{provider}/{model_id} should be quarantined"

    # Availability is not admission for closed weights: even working atlas-cloud
    # GPT routes are refused, independently of what its feed lists.
    for held_model in ("openai/gpt-5.5", "openai/gpt-5.6-sol"):
        assert not [
            endpoint
            for endpoint in built.values()
            if endpoint.provider == "atlas-cloud" and endpoint.model_id == held_model
        ], f"atlas-cloud/{held_model} is a closed-weight reseller route"

    # Claude routes only through Anthropic and its authorized clouds, for
    # Credits and BYOK alike (closed_weight_routes).
    assert "anthropic/claude-fable-5@lightning/prepaid" not in built
    assert "anthropic/claude-fable-5@lightning/byok" not in built
    # Residue quarantine is provider-scoped: healthy siblings survive while
    # their providers list them.
    for endpoint_id in (
        "anthropic/claude-fable-5@anthropic/prepaid",
        "z-ai/glm-5@zai/prepaid",
        "deepseek/deepseek-v4-pro@deepseek/prepaid",
    ):
        assert endpoint_id in built or _delisted(endpoint_id), endpoint_id
    assert [
        endpoint
        for endpoint in built.values()
        if endpoint.model_id == "google/gemini-2.5-flash-lite"
        and endpoint.provider != "google-ai-studio"
    ] or _delisted("google/gemini-2.5-flash-lite@google-vertex/prepaid"), (
        "provider-scoped AI Studio retirement must preserve healthy routes"
    )


@pytest.mark.live_catalog
def test_anthropic_opus_41_is_never_prepaid_during_retirement_transition() -> None:
    endpoints = [
        endpoint
        for endpoint in endpoints_for_model("anthropic/claude-opus-4.1")
        if endpoint.provider == "anthropic"
    ]

    assert not [endpoint for endpoint in endpoints if endpoint.usage_type == "Credits"]
    # Anthropic retired Opus 4.1 on 2026-08-05. A committed snapshot from
    # before retirement may retain its BYOK route until the next successful
    # hourly refresh; a fresh provider catalog may remove the route entirely.
    # Either state is safe, but it must never regain a prepaid operator route.
    assert not endpoints or [
        endpoint for endpoint in endpoints if endpoint.usage_type == "BYOK"
    ]


def test_deepseek_v4_pro_release_routes_are_keyed_and_credits_only() -> None:
    from trusted_router.provider_lifecycle import DEEPSEEK_V4_PRO_REDIRECT_AT

    old_routes = endpoints_for_model(DEEPSEEK_V4_PRO_0423_MODEL_ID)
    current_routes = endpoints_for_model(DEEPSEEK_V4_PRO_0813_MODEL_ID)

    # A release leaf is an immutable Credits-only product while the catalog
    # offers it; one it cannot build on its full route set has no routes (the
    # installer's cases are in tests/test_deepseek_release_leaves.py).
    for model_id in (DEEPSEEK_V4_PRO_0423_MODEL_ID, DEEPSEEK_V4_PRO_0813_MODEL_ID):
        if model_id in MODELS:
            assert MODELS[model_id].byok_available is False
        else:
            assert endpoints_for_model(model_id) == []
    assert all(endpoint.usage_type == "Credits" for endpoint in old_routes)
    assert all(endpoint.provider != "deepseek" for endpoint in old_routes)
    assert {endpoint.provider for endpoint in old_routes} <= (
        GATEWAY_PREPAID_PROVIDER_SLUGS - {"deepseek"}
    )
    if DEEPSEEK_V4_PRO_0813_MODEL_ID not in MODELS:
        return
    assert all(endpoint.usage_type == "Credits" for endpoint in current_routes)
    direct_is_pro = catalog_predates(DEEPSEEK_V4_PRO_REDIRECT_AT)
    fireworks_is_live = catalog_predates(FIREWORKS_SEPTEMBER_2026_RETIREMENT_AT)
    doubleword_row = _listed_row("doubleword", DEEPSEEK_V4_PRO_0813_MODEL_ID)
    doubleword_id = "deepseek-ai/DeepSeek-V4-Pro-0813"
    doubleword_live = doubleword_row is not None and doubleword_row["upstream_id"] == doubleword_id
    assert {endpoint.provider for endpoint in current_routes} == (
        {"baseten"}
        | ({"doubleword"} if doubleword_live else set())
        | ({"fireworks"} if fireworks_is_live else set())
        | ({"deepseek"} if direct_is_pro else set())
    )
    assert [
        endpoint.upstream_id for endpoint in current_routes if endpoint.provider == "doubleword"
    ] == ([doubleword_id] if doubleword_live else [])
    assert {endpoint.provider for endpoint in current_routes} <= GATEWAY_PREPAID_PROVIDER_SLUGS
    assert [
        (endpoint.provider, endpoint.upstream_id)
        for endpoint in current_routes
        if endpoint.provider == "deepseek"
    ] == ([("deepseek", "deepseek-v4-pro")] if direct_is_pro else [])
    baseten_row = _listed_row("baseten", DEEPSEEK_V4_PRO_0813_MODEL_ID)
    assert baseten_row is not None, "0813 is offered only on Baseten's listed route"
    assert [
        (endpoint.provider, endpoint.upstream_id)
        for endpoint in current_routes
        if endpoint.provider == "baseten"
    ] == [("baseten", baseten_row["upstream_id"])]
    fireworks_row = _listed_row("fireworks", DEEPSEEK_V4_PRO_0813_MODEL_ID)
    assert [
        (endpoint.provider, endpoint.upstream_id)
        for endpoint in current_routes
        if endpoint.provider == "fireworks"
    ] == (
        [("fireworks", fireworks_row["upstream_id"])]
        if fireworks_is_live and fireworks_row is not None else []
    )
    baseten = next(
        endpoint for endpoint in current_routes if endpoint.provider == "baseten"
    )
    # Public prepaid rates include the normal 5.5% TrustedRouter markup over
    # Baseten's provider-native prices, asserted exactly in the parser test.
    assert baseten.prompt_price_microdollars_per_million_tokens == _customer_price(
        baseten_row["input_token_price_per_m"]
    )
    assert baseten.completion_price_microdollars_per_million_tokens == _customer_price(
        baseten_row["output_token_price_per_m"]
    )
    assert endpoint_zero_data_retention(baseten) is True
    assert endpoint_privacy_tier(baseten) >= PRIVACY_TIER_ZERO_RETENTION


_ORCHESTRATION_BACKUP_IDS = ["moonshotai/kimi-k3", "z-ai/glm-5.2", "minimax/minimax-m3"]


@pytest.mark.parametrize("model_id", _ORCHESTRATION_BACKUP_IDS)
def test_a_zdr_floor_keeps_only_the_zdr_routes_of_orchestration_backups(
    model_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each backup on a ZDR host (Parasail) and on a host with no retention
    # guarantee (Novita), fixture routes both, whoever lists it today. Whether
    # each still has a ZDR route is test_current_orchestration_backups_have_zdr_routes.
    drop_routes(monkeypatch, model_id)
    _serve_on_fixture_routes(monkeypatch, model_id, ("parasail", "Credits"), ("novita", "Credits"))
    candidates = chat_route_endpoint_candidates(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "PONG"}],
            "provider": {"min_privacy": "zdr"},
        },
        Settings(environment="test"),
    )

    assert candidates
    assert [endpoint.id for _model, endpoint in candidates] == [f"{model_id}@parasail/prepaid"]
    assert all(
        endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_ZERO_RETENTION
        for _model, endpoint in candidates
    )


def test_synth_alias_is_cataloged_but_not_silent_auto_route() -> None:
    model = MODELS[SYNTH_MODEL_ID]
    shape = model_to_openrouter_shape(model)

    assert model.name == "TrustedRouter Synth"
    assert shape["trustedrouter"]["route_kind"] == "fusion_panel"
    assert meta_candidate_models(SYNTH_MODEL_ID) == []
    assert meta_candidate_models(FUSION_MODEL_ID) == []
    for model_id in (SYNTH_MODEL_ID, FUSION_MODEL_ID):
        with pytest.raises(Exception) as exc:
            chat_route_candidates({"model": model_id}, Settings(environment="test"))
        assert getattr(exc.value, "status_code", None) == 501
        assert "attested gateway" in str(exc.value)


def test_selector_and_mapreduce_primitives_are_cataloged_but_gateway_only() -> None:
    expected: dict[str, tuple[str, list[str]]] = {
        SELECTOR_MODEL_ID: (
            "selector_orchestration",
            [
                "minimax/minimax-m3",
                "moonshotai/kimi-k2.6",
                "z-ai/glm-5.2",
                "google/gemma-4-31b-it",
                DEEPSEEK_V4_PRO_0813_MODEL_ID,
                "moonshotai/kimi-k2.7-code",
            ],
        ),
        MAPREDUCE_MODEL_ID: (
            "mapreduce_orchestration",
            [
                "deepseek/deepseek-v4-flash",
                "minimax/minimax-m3",
                "cerebras/gpt-oss-120b",
                "moonshotai/kimi-k2.6",
                "z-ai/glm-5.2",
                "google/gemma-4-31b-it",
                DEEPSEEK_V4_PRO_0813_MODEL_ID,
            ],
        ),
    }
    for model_id, (route_kind, candidates) in expected.items():
        model = MODELS[model_id]
        shape = model_to_openrouter_shape(model)
        available_candidates = _cataloged_model_ids(candidates)

        assert model.provider == "trustedrouter"
        assert shape["trustedrouter"]["route_kind"] == route_kind
        assert shape["trustedrouter"]["stores_content"] is False
        assert shape["trustedrouter"]["auto_candidates"] == available_candidates
        assert [model.id for model in meta_candidate_models(model_id)] == available_candidates

        with pytest.raises(Exception) as exc:
            chat_route_candidates({"model": model_id}, Settings(environment="test"))
        assert getattr(exc.value, "status_code", None) == 501
        assert "attested gateway" in str(exc.value)


def test_socrates_aliases_are_cataloged_with_advisor_candidates() -> None:
    socrates_1_0_candidates = [
        "cerebras/gpt-oss-120b",
        "deepseek/deepseek-v4-flash",
        "cerebras/zai-glm-4.7",
        "xiaomi/mimo-v2.5-pro-ultraspeed",
        "anthropic/claude-opus-4.8",
    ]
    socrates_1_1_candidates = [
        "xiaomi/mimo-v2.5-pro-ultraspeed",
        "minimax/minimax-m3",
        "z-ai/glm-5.3-fast",
        "deepseek/deepseek-v4-flash",
        "trustedrouter/zeus-1.0",
    ]
    socrates_2_0_candidates = [
        "xiaomi/mimo-v2.5-pro-ultraspeed",
        "minimax/minimax-m3",
        "z-ai/glm-5.3-fast",
        DEEPSEEK_V4_PRO_0813_MODEL_ID,
        ZEUS_2_0_MODEL_ID,
    ]

    for model_id, candidates in (
        (SOCRATES_1_0_MODEL_ID, socrates_1_0_candidates),
        (SOCRATES_1_1_MODEL_ID, socrates_1_1_candidates),
        (SOCRATES_2_0_MODEL_ID, socrates_2_0_candidates),
        (SOCRATES_MODEL_ID, list(SOCRATES_3_0_CATALOG_MODEL_ORDER)),
        (ADVISOR_MODEL_ID, socrates_1_0_candidates),
    ):
        model = MODELS[model_id]
        shape = model_to_openrouter_shape(model)
        available_candidates = _cataloged_model_ids(candidates)

        assert ADVISOR_CATALOG_MODEL_ORDERS[model_id] == tuple(candidates)
        assert model.provider == "trustedrouter"
        assert shape["trustedrouter"]["route_kind"] == "advisor_orchestration"
        assert shape["trustedrouter"]["orchestration_primitive"] == "advisor"
        assert shape["trustedrouter"]["stores_content"] is False
        assert shape["trustedrouter"]["auto_candidates"] == available_candidates
        assert [model.id for model in meta_candidate_models(model_id)] == available_candidates

    assert orchestration_role(ADVISOR_MODEL_ID) == "primitive"
    assert canonical_orchestration_model_id(ADVISOR_MODEL_ID) == ADVISOR_MODEL_ID
    assert orchestration_role(SOCRATES_MODEL_ID) == "rolling_alias"
    assert canonical_orchestration_model_id(SOCRATES_MODEL_ID) == SOCRATES_3_0_MODEL_ID
    assert orchestration_role(SOCRATES_1_1_MODEL_ID) == "named_preset"
    assert canonical_orchestration_model_id(SOCRATES_1_1_MODEL_ID) == SOCRATES_1_1_MODEL_ID


def test_orchestration_taxonomy_distinguishes_primitives_presets_and_legacy_aliases() -> None:
    expected = {
        ADVISOR_MODEL_ID: ("advisor", "primitive", ADVISOR_MODEL_ID),
        SYNTH_MODEL_ID: ("synth", "primitive", SYNTH_MODEL_ID),
        FUSION_MODEL_ID: ("synth", "legacy_alias", SYNTH_MODEL_ID),
        SELECTOR_MODEL_ID: ("selector", "primitive", SELECTOR_MODEL_ID),
        MAPREDUCE_MODEL_ID: ("mapreduce", "primitive", MAPREDUCE_MODEL_ID),
        SOCRATES_MODEL_ID: ("advisor", "rolling_alias", SOCRATES_3_0_MODEL_ID),
        SOCRATES_1_1_MODEL_ID: ("advisor", "named_preset", SOCRATES_1_1_MODEL_ID),
        SOCRATES_2_0_MODEL_ID: ("advisor", "named_preset", SOCRATES_2_0_MODEL_ID),
        ARISTOTLE_MODEL_ID: ("advisor", "rolling_alias", ARISTOTLE_2_0_MODEL_ID),
        ARISTOTLE_1_1_MODEL_ID: (
            "advisor",
            "named_preset",
            ARISTOTLE_1_1_MODEL_ID,
        ),
        ARISTOTLE_1_0_MODEL_ID: (
            "advisor",
            "named_preset",
            ARISTOTLE_1_0_MODEL_ID,
        ),
        ARISTOTLE_2_0_MODEL_ID: (
            "advisor",
            "named_preset",
            ARISTOTLE_2_0_MODEL_ID,
        ),
        PLATO_MODEL_ID: ("advisor", "rolling_alias", PLATO_4_0_MODEL_ID),
        PLATO_1_0_MODEL_ID: ("advisor", "named_preset", PLATO_1_0_MODEL_ID),
        PLATO_3_0_MODEL_ID: ("advisor", "named_preset", PLATO_3_0_MODEL_ID),
        PLATO_PRO_MODEL_ID: ("advisor", "rolling_alias", PLATO_PRO_2_0_MODEL_ID),
        PLATO_PRO_1_0_MODEL_ID: (
            "advisor",
            "named_preset",
            PLATO_PRO_1_0_MODEL_ID,
        ),
        PLATO_PRO_2_0_MODEL_ID: (
            "advisor",
            "named_preset",
            PLATO_PRO_2_0_MODEL_ID,
        ),
        IRIS_MODEL_ID: ("synth", "rolling_alias", IRIS_3_0_MODEL_ID),
        IRIS_2_0_MODEL_ID: ("synth", "named_preset", IRIS_2_0_MODEL_ID),
        IRIS_3_0_MODEL_ID: ("synth", "named_preset", IRIS_3_0_MODEL_ID),
        PROMETHEUS_MODEL_ID: ("synth", "rolling_alias", PROMETHEUS_4_0_MODEL_ID),
        PROMETHEUS_2_0_MODEL_ID: (
            "synth",
            "named_preset",
            PROMETHEUS_2_0_MODEL_ID,
        ),
        PROMETHEUS_3_0_MODEL_ID: (
            "synth",
            "named_preset",
            PROMETHEUS_3_0_MODEL_ID,
        ),
        ZEUS_MODEL_ID: ("synth", "rolling_alias", ZEUS_3_0_MODEL_ID),
        ZEUS_2_0_MODEL_ID: ("synth", "named_preset", ZEUS_2_0_MODEL_ID),
        OPEN_PATCHER_S1_MODEL_ID: ("synth", "named_preset", OPEN_PATCHER_S1_MODEL_ID),
        OPEN_PATCHER_S2_MODEL_ID: ("synth", "named_preset", OPEN_PATCHER_S2_MODEL_ID),
        OPEN_PATCHER_G2_MODEL_ID: (
            "advisor",
            "named_preset",
            OPEN_PATCHER_G2_MODEL_ID,
        ),
        OPEN_PATCHER_G3_MODEL_ID: (
            "advisor",
            "named_preset",
            OPEN_PATCHER_G3_MODEL_ID,
        ),
        ATHENA_MODEL_ID: ("advisor", "rolling_alias", ATHENA_2_0_MODEL_ID),
        ATHENA_1_0_MODEL_ID: ("advisor", "named_preset", ATHENA_1_0_MODEL_ID),
        ATHENA_2_0_MODEL_ID: ("advisor", "named_preset", ATHENA_2_0_MODEL_ID),
    }

    for model_id, (primitive, role, canonical) in expected.items():
        shape = model_to_openrouter_shape(MODELS[model_id])
        tr_meta = shape["trustedrouter"]

        assert orchestration_primitive(model_id) == primitive
        assert tr_meta["orchestration_primitive"] == primitive
        assert orchestration_role(model_id) == role
        assert tr_meta["orchestration_role"] == role
        assert canonical_orchestration_model_id(model_id) == canonical
        assert tr_meta["canonical_model_id"] == canonical


_OPEN_WEIGHT_BADGE_IDS = [
    "deepseek/deepseek-v4-pro",
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
    "z-ai/glm-5.2",
    "moonshotai/kimi-k2.6",
    "moonshotai/kimi-k3",
    "google/gemma-4-31b-it",
    "amazon/ergo",
    "coralbricks/amazon-ergo-1.0",
    "coralbricks/amazon-ergo-1.0-value",
    PROMETHEUS_MODEL_ID,
    PROMETHEUS_1_0_MODEL_ID,
    PROMETHEUS_2_0_MODEL_ID,
    PROMETHEUS_3_0_MODEL_ID,
    IRIS_2_0_MODEL_ID,
    IRIS_3_0_MODEL_ID,
    PLATO_MODEL_ID,
    PLATO_3_0_MODEL_ID,
    PLATO_1_0_MODEL_ID,
    PLATO_PRO_MODEL_ID,
    PLATO_PRO_1_0_MODEL_ID,
    PLATO_PRO_2_0_MODEL_ID,
    OPEN_PATCHER_S1_MODEL_ID,
    OPEN_PATCHER_A1_MODEL_ID,
    OPEN_PATCHER_FAST1_MODEL_ID,
    OPEN_PATCHER_G2_MODEL_ID,
    OPEN_PATCHER_G3_MODEL_ID,
    OPEN_PATCHER_S2_MODEL_ID,
]
_CLOSED_WEIGHT_BADGE_IDS = [
    "anthropic/claude-opus-4.8",
    SOCRATES_1_1_MODEL_ID,
    SOCRATES_PRO_PLUS_1_0_MODEL_ID,
    ZEUS_MODEL_ID,
    ZEUS_1_0_MODEL_ID,
    ZEUS_2_0_MODEL_ID,
    ARISTOTLE_MODEL_ID,
    ARISTOTLE_1_1_MODEL_ID,
    ARISTOTLE_1_0_MODEL_ID,
    ARISTOTLE_2_0_MODEL_ID,
]


def test_open_weights_badge_is_recursive_for_combo_models() -> None:
    # A model's badge follows its own weights. A combo shows it exactly when
    # every model the catalog carries beneath it does, and fails closed with
    # none left beneath it.
    for model_id in _cataloged_model_ids(_OPEN_WEIGHT_BADGE_IDS + _CLOSED_WEIGHT_BADGE_IDS):
        model = MODELS[model_id]
        if model_id in META_MODEL_IDS:
            candidates = meta_candidate_models(model_id)
            expected = bool(candidates) and all(model_open_weights(c) for c in candidates)
        else:
            expected = model_id in _OPEN_WEIGHT_BADGE_IDS
        assert model_open_weights(model) is expected, model_id
        assert model_to_openrouter_shape(model)["trustedrouter"]["open_weights"] is expected


def test_ergo_badge_does_not_reach_other_amazon_models() -> None:
    # Only the published Ergo 1.0 checkpoint is open. A later Ergo, or a Nova
    # model, needs its own evidence before it carries the badge.
    template = MODELS[_cataloged_model_ids(_OPEN_WEIGHT_BADGE_IDS)[0]]
    assert model_open_weights(replace(template, id="amazon/ergo"))
    for model_id in ("amazon/ergo-2.0", "amazon/nova-pro-v1"):
        assert not model_open_weights(replace(template, id=model_id)), model_id


def test_audited_checkpoints_carry_the_badge_and_lookalikes_do_not() -> None:
    # The badge is a public claim. Published checkpoints carry it by exact id;
    # a closed or unverified model from the same lab, host or family does not.
    template = MODELS[_cataloged_model_ids(_OPEN_WEIGHT_BADGE_IDS)[0]]
    for model_id in (
        "nousresearch/hermes-3-llama-3.1-70b",
        "mistralai/mistral-7b-instruct-v0.3",
        "mistralai/mistral-large-2512",
        "microsoft/phi-3-mini-4k-instruct",
        "swiss-ai/apertus-70b-instruct-2509",
        "tinyllama/tinyllama-1.1b-chat-v1.0",
        "baai/bge-m3",
        "openai/whisper-large-v3",
        "zai-org/glm-4.6",
    ):
        assert model_open_weights(replace(template, id=model_id)), model_id
    for model_id in (
        # Closed or API-only models from labs that also publish weights.
        "mistralai/mistral-5-flash",
        "mistralai/mistral-embed",
        "mistralai/codestral-embed",
        "microsoft/mai-voice-2.1",
        "nvidia/some-hosted-model",
        "openai/whisper-1",
        "upstage/solar-pro4",
        "stepfun-ai/step-5",
        "minimax/hailuo-3",
        "x-ai/grok-4.7",
        # Closed embedding and rerank APIs.
        "voyage/voyage-4",
        "cohere/rerank-5-pro",
        "jina-ai/jina-embeddings-v4",
        # Hosted variants and tiers without a verified repo of their own.
        "baai/bge-m3-multi",
        "coralbricks/deepseek-v4.1-flash-abliterated",
        "swiss-ai/apertus-70b-instruct",
        "minimax/minimax-m3.1-flash",
        # An unlisted release from an audited author is not open by association.
        "nousresearch/hermes-5-api",
        "mistralai/mistral-7b-instruct-v9",
    ):
        assert not model_open_weights(replace(template, id=model_id)), model_id
    for model_id, repo in PUBLISHED_CHECKPOINTS.items():
        assert model_id == model_id.lower(), model_id
        assert repo.count("/") == 1 and " " not in repo, model_id


def test_api_only_tiers_of_open_families_carry_no_badge() -> None:
    # A family prefix must not badge the lab's hosted-only tiers. Their dated
    # and suffixed variants follow them; the open siblings keep the badge.
    template = MODELS[_cataloged_model_ids(_OPEN_WEIGHT_BADGE_IDS)[0]]
    for model_id in (
        "qwen/qwen4-max",
        "qwen/qwen4-max-spot",
        "qwen/qwen-4-max",
        "qwen/qwen3.6-max-preview",
        "qwen/qwen3.7-max-2026-06-08",
        "qwen/qwen3.7-plus",
        "qwen/qwen3.6-plus-2026-04-02",
        "qwen/qwen-image-2.1-pro",
        "z-ai/glm-5v-turbo",
        "z-ai/glm-5v-turbo-20260401",
    ):
        assert not model_open_weights(replace(template, id=model_id)), model_id
    for model_id in (
        "qwen/qwen4-35b-a3b",
        "qwen/qwen3.8-2.4t-a95b",
        "qwen/qwen3.8-flash-next",
        "qwen/qwen3.6-35b-a3b",
        "qwen/qwen3.6-27b",
        "qwen/qwen-image-2.1-turbo",
        "qwen/qwen-image-2512",
        "z-ai/glm-5.3",
        "z-ai/glm-5.3-flash",
        "z-ai/glm-5",
    ):
        assert model_open_weights(replace(template, id=model_id)), model_id
    for model_id, source in API_ONLY_MODELS.items():
        assert model_id == model_id.lower(), model_id
        assert source.startswith("https://"), model_id
    # The exclusion covers suffixed variants, so it must not reach a published row.
    for model_id in PUBLISHED_CHECKPOINTS:
        assert model_open_weights(replace(template, id=model_id)), model_id


def test_advisor_combo_models_are_cataloged_with_concrete_candidates() -> None:
    expected: dict[str, list[str]] = {
        ARISTOTLE_1_0_MODEL_ID: [
            "deepseek/deepseek-v4-flash",
            "anthropic/claude-opus-4.8",
            "openai/gpt-5.5",
            "google/gemini-3.1-pro-preview",
            "google/gemini-3.5-flash",
            "minimax/minimax-m3",
            "z-ai/glm-5.2",
            "xiaomi/mimo-v2.5-pro",
            DEEPSEEK_V4_PRO_0423_MODEL_ID,
        ],
        ARISTOTLE_1_1_MODEL_ID: [
            "z-ai/glm-5.3-fast",
            "z-ai/glm-5.2",
            "trustedrouter/zeus-1.0",
        ],
        ARISTOTLE_MODEL_ID: [
            "z-ai/glm-5.3-fast",
            "z-ai/glm-5.2",
            ZEUS_2_0_MODEL_ID,
        ],
        ARISTOTLE_2_0_MODEL_ID: [
            "z-ai/glm-5.3-fast",
            "z-ai/glm-5.2",
            ZEUS_2_0_MODEL_ID,
        ],
        PLATO_1_0_MODEL_ID: [
            "deepseek/deepseek-v4-flash",
            "z-ai/glm-5.2",
            "minimax/minimax-m3",
            "moonshotai/kimi-k2.6",
            "google/gemma-4-31b-it",
            DEEPSEEK_V4_PRO_0423_MODEL_ID,
        ],
        PLATO_MODEL_ID: list(PLATO_4_0_CATALOG_MODEL_ORDER),
        PLATO_3_0_MODEL_ID: [
            DEEPSEEK_V4_PRO_0813_MODEL_ID,
            PROMETHEUS_3_0_MODEL_ID,
        ],
        PLATO_PRO_1_0_MODEL_ID: [
            "z-ai/glm-5.2",
            "trustedrouter/prometheus-1.0-1m",
        ],
        PLATO_PRO_2_0_MODEL_ID: [
            "z-ai/glm-5.2",
            "trustedrouter/prometheus-2.0",
        ],
        PLATO_PRO_MODEL_ID: [
            "z-ai/glm-5.2",
            "trustedrouter/prometheus-2.0",
        ],
        SOCRATES_PRO_1_0_MODEL_ID: [
            "cerebras/zai-glm-4.7",
            "xiaomi/mimo-v2.5-pro-ultraspeed",
            "anthropic/claude-opus-4.8",
        ],
        SOCRATES_PRO_MODEL_ID: [
            "cerebras/zai-glm-4.7",
            "xiaomi/mimo-v2.5-pro-ultraspeed",
            "anthropic/claude-opus-4.8",
        ],
        SOCRATES_PRO_PLUS_1_0_MODEL_ID: [
            "xiaomi/mimo-v2.5-pro-ultraspeed",
            "minimax/minimax-m3",
            "z-ai/glm-5.3-fast",
            "deepseek/deepseek-v4-flash",
            "trustedrouter/zeus-1.0",
        ],
        SOCRATES_1_1_MODEL_ID: [
            "xiaomi/mimo-v2.5-pro-ultraspeed",
            "minimax/minimax-m3",
            "z-ai/glm-5.3-fast",
            "deepseek/deepseek-v4-flash",
            "trustedrouter/zeus-1.0",
        ],
        SOCRATES_2_0_MODEL_ID: [
            "xiaomi/mimo-v2.5-pro-ultraspeed",
            "minimax/minimax-m3",
            "z-ai/glm-5.3-fast",
            DEEPSEEK_V4_PRO_0813_MODEL_ID,
            ZEUS_2_0_MODEL_ID,
        ],
        SOCRATES_MODEL_ID: list(SOCRATES_3_0_CATALOG_MODEL_ORDER),
        SOCRATES_PRO_PLUS_MODEL_ID: [
            "xiaomi/mimo-v2.5-pro-ultraspeed",
            "minimax/minimax-m3",
            "z-ai/glm-5.3-fast",
            "deepseek/deepseek-v4-flash",
            "trustedrouter/zeus-1.0",
        ],
        OPEN_PATCHER_A1_MODEL_ID: [
            "trustedrouter/openpatcher-s1",
            "trustedrouter/prometheus-1.0",
        ],
        OPEN_PATCHER_FAST1_MODEL_ID: [
            "z-ai/glm-5.3-fast",
            "trustedrouter/openpatcher-a1",
        ],
        OPEN_PATCHER_G1_MODEL_ID: [
            "z-ai/glm-5.3-fast",
            "z-ai/glm-5.2",
            "moonshotai/kimi-k2.7-code",
            "trustedrouter/prometheus-1.0-1m",
        ],
        OPEN_PATCHER_G2_MODEL_ID: [
            "moonshotai/kimi-k3",
            "google/gemma-4-31b-it",
            "trustedrouter/prometheus-2.0",
        ],
        OPEN_PATCHER_G3_MODEL_ID: [
            "moonshotai/kimi-k3",
            "google/gemma-4-31b-it",
            PROMETHEUS_3_0_MODEL_ID,
        ],
    }
    for model_id, candidates in expected.items():
        shape = model_to_openrouter_shape(MODELS[model_id])
        available_candidates = _cataloged_model_ids(candidates)

        assert shape["trustedrouter"]["route_kind"] == "advisor_orchestration"
        assert shape["trustedrouter"]["stores_content"] is False
        assert shape["trustedrouter"]["auto_candidates"] == available_candidates
        assert [model.id for model in meta_candidate_models(model_id)] == available_candidates
    assert MODELS[PLATO_PRO_1_0_MODEL_ID].context_length == 1_048_576
    assert MODELS[PLATO_PRO_2_0_MODEL_ID].context_length == 1_048_576
    assert MODELS[PLATO_PRO_MODEL_ID].context_length == 1_048_576
    assert MODELS[OPEN_PATCHER_G1_MODEL_ID].context_length == 1_048_576
    assert MODELS[OPEN_PATCHER_G2_MODEL_ID].context_length == 1_048_576
    assert MODELS[ARISTOTLE_1_1_MODEL_ID].context_length == 1_048_576
    assert MODELS[ARISTOTLE_MODEL_ID].context_length == 1_048_576


@pytest.mark.catalog_as_built
def test_liberty_models_publish_verified_components_and_honest_context_limits() -> None:
    inkling_1m_available = catalog_predates(BASETEN_SEPTEMBER_2026_RETIREMENT_AT)
    expected = {
        LIBERTY_1_0_MODEL_ID: (
            "fusion_panel",
            262_144,
            [
                "thinkingmachines/inkling",
                "nvidia/nemotron-3-ultra-550b-a55b",
                "google/gemma-4-31b-it",
            ],
        ),
        LIBERTY_1_0_1M_MODEL_ID: (
            "fusion_panel",
            1_048_576,
            [
                "thinkingmachines/inkling-1m",
                "nvidia/nemotron-3-ultra-550b-a55b",
            ],
        ),
        LIBERTY_2_0_MODEL_ID: (
            "advisor_orchestration",
            262_144,
            [
                "nvidia/nemotron-3-ultra-550b-a55b",
                LIBERTY_1_0_1M_MODEL_ID,
                LIBERTY_1_0_MODEL_ID,
            ],
        ),
        LIBERTY_3_0_MODEL_ID: (
            "advisor_orchestration",
            1_048_576,
            [
                "nvidia/nemotron-3-ultra-550b-a55b",
                "google/gemma-4-31b-it",
                "openai/gpt-oss-120b",
                LIBERTY_1_0_1M_MODEL_ID,
                "thinkingmachines/inkling",
            ],
        ),
        LIBERTY_4_0_MODEL_ID: (
            "fusion_panel",
            1_048_576,
            [
                "nvidia/nemotron-3-ultra-550b-a55b",
                "reflection/beam-1.0",
                "meta-models/muse-spark-open",
            ],
        ),
        LIBERTY_4_1_MODEL_ID: (
            "fusion_panel",
            1_048_576,
            [
                "nvidia/nemotron-3-ultra-550b-a55b",
                "reflection/beam-1.0",
                "meta-models/muse-spark-open",
                "thinkingmachines/inkling-2-small",
            ],
        ),
    }

    for model_id, (route_kind, context_length, candidates) in expected.items():
        model = MODELS[model_id]
        metadata = model_to_openrouter_shape(model)["trustedrouter"]
        if not inkling_1m_available:
            candidates = [c for c in candidates if c != "thinkingmachines/inkling-1m"]
        available_candidates = _cataloged_model_ids(candidates)

        assert model.context_length == context_length
        assert metadata["route_kind"] == route_kind
        assert metadata["auto_candidates"] == available_candidates
        assert [candidate.id for candidate in meta_candidate_models(model_id)] == (
            available_candidates
        )
        # Open weights while it has a component; with none the badge fails closed.
        assert metadata["open_weights"] is bool(available_candidates)

    if "thinkingmachines/inkling" in MODELS:
        inkling = MODELS["thinkingmachines/inkling"]
        endpoints = endpoints_for_model(inkling.id)
        provider_ids = {endpoint.provider for endpoint in endpoints}
        # Together is Inkling's listed provider until its route retires.
        if catalog_predates(TOGETHER_NOVEMBER_6_RETIREMENT_AT):
            assert inkling.provider in provider_ids
        # Tinker is Inkling's last host until its 2026-12-14 retirement, after
        # which the model leaves the catalog and this block does not run.
        assert "thinkingmachines" in provider_ids or _delisted(
            inkling.id + "@thinkingmachines/prepaid"
        )
        assert all(endpoint.upstream_id for endpoint in endpoints)

    if inkling_1m_available:
        inkling_1m = MODELS["thinkingmachines/inkling-1m"]
        assert inkling_1m.context_length == 1_048_576
        assert inkling_1m.provider == "baseten"
        assert {
            (endpoint.provider, endpoint.upstream_id)
            for endpoint in endpoints_for_model(inkling_1m.id)
        } == {("baseten", "thinkingmachines/inkling")}
    else:
        assert "thinkingmachines/inkling-1m" not in MODELS
        assert endpoints_for_model("thinkingmachines/inkling-1m") == []

    if "thinkingmachines/inkling-small" not in MODELS:
        return
    inkling_small = MODELS["thinkingmachines/inkling-small"]
    inkling_small_shape = model_to_openrouter_shape(inkling_small)
    assert inkling_small.input_modalities == ("text", "image")
    assert inkling_small.output_modalities == ("text",)
    assert inkling_small_shape["architecture"]["modality"] == "text+image->text"
    assert inkling_small_shape["architecture"]["input_modalities"] == [
        "text",
        "image",
    ]
    assert inkling_small_shape["trustedrouter"]["open_weights"] is True
    inkling_small_endpoints = endpoints_for_model(inkling_small.id)
    assert all(endpoint.provider and endpoint.upstream_id for endpoint in inkling_small_endpoints)
    row = _listed_row("thinkingmachines", inkling_small.id)
    if row is not None:
        # Thinking Machines' own route, on its id and at its price, marked up.
        first_party = [
            endpoint for endpoint in inkling_small_endpoints
            if endpoint.provider == "thinkingmachines"
        ]
        assert first_party
        assert {endpoint.upstream_id for endpoint in first_party} == {row["upstream_id"]}
        for endpoint in first_party:
            assert endpoint.prompt_price_microdollars_per_million_tokens == _customer_price(
                row["input_token_price_per_m"]
            )
            assert endpoint.completion_price_microdollars_per_million_tokens == _customer_price(
                row["output_token_price_per_m"]
            )
        assert (
            inkling_small.prompt_price_microdollars_per_million_tokens
            <= first_party[0].prompt_price_microdollars_per_million_tokens
        )


def test_catalog_modalities_publish_only_gateway_supported_capabilities() -> None:
    assert _modalities(
        ["Text", "image", "audio", "image", "", 7],
        default=("text",),
    ) == ("text", "image")
    assert _modalities(["audio"], default=("text",)) == ("text",)


def test_liberty_nemotron_resolves_only_to_working_canonical_prepaid_routes() -> None:
    model_id = "nvidia/nemotron-3-ultra-550b-a55b"
    # Hosts' own spellings of the id never become catalog models.
    assert "nvidia/nvidia-nemotron-3-ultra-550b-a55b" not in MODELS
    assert "nvidia/Nemotron-3-Ultra-550b-a55b" not in MODELS

    prepaid = {
        endpoint.provider: endpoint.upstream_id
        for endpoint in endpoints_for_model(model_id)
        if endpoint.usage_type == "Credits"
    }
    # A host that lists the model (and has not retired it) serves it on its
    # exact upstream id; one that does not has no route.
    for provider in ("baseten", "nebius"):
        row = _listed_row(provider, model_id)
        assert prepaid.get(provider) == (row["upstream_id"] if row is not None else None), provider
    assert "gmi" not in prepaid


def test_athena_catalog_hides_orchestration_configuration() -> None:
    expected = {
        ATHENA_1_0_MODEL_ID: [
            "z-ai/glm-5.3-fast",
            "z-ai/glm-5.2",
            ZEUS_1_0_MINI_MODEL_ID,
            "moonshotai/kimi-k2.7-code",
            "moonshotai/kimi-k2.6",
        ],
        ATHENA_2_0_MODEL_ID: [
            "z-ai/glm-5.3-fast",
            "z-ai/glm-5.2",
            ZEUS_2_0_MODEL_ID,
            "moonshotai/kimi-k2.7-code",
            "moonshotai/kimi-k2.6",
        ],
        ATHENA_MODEL_ID: [
            "z-ai/glm-5.3-fast",
            "z-ai/glm-5.2",
            ZEUS_2_0_MODEL_ID,
            "moonshotai/kimi-k2.7-code",
            "moonshotai/kimi-k2.6",
        ],
    }

    for model_id, candidates in expected.items():
        model = MODELS[model_id]
        shape = model_to_openrouter_shape(model)

        assert model.hidden_public_metadata is True
        assert model.context_length == 1_048_576
        assert shape["trustedrouter"]["route_kind"] == "private_orchestration"
        assert shape["trustedrouter"]["configuration_hidden"] is True
        assert shape["trustedrouter"]["auto_candidates"] is None
        assert [candidate.id for candidate in meta_candidate_models(model_id)] == (
            _cataloged_model_ids(candidates)
        )
        assert shape["trustedrouter"]["open_weights"] is False

    assert canonical_orchestration_model_id(ATHENA_MODEL_ID) == ATHENA_2_0_MODEL_ID


@pytest.mark.provider_health
def test_frozen_synth_presets_have_no_unreviewed_member_loss() -> None:
    """Never substitute different weights in a frozen graph. Check the exact
    remaining execution order as well as every unreviewed loss."""
    from tests.provider_holds import committed_row, row_delisted_by_refresh
    from trusted_router import catalog_data
    from trusted_router.provider_lifecycle import provider_model_retired

    orders = {
        name: order
        for name, order in sorted(vars(catalog_data).items())
        if name.startswith("SYNTH_") and name.endswith("_MODEL_ORDER")
    }
    # Atlas, the last host, delisted MiMo 2.5 Pro on Dec 15. No other
    # model or future preset inherits this exception; a relisting ends it.
    mimo = "xiaomi/mimo-v2.5-pro"
    affected = {
        "SYNTH_QUALITY_1M_MODEL_ORDER": PROMETHEUS_1_0_1M_MODEL_ID,
        "SYNTH_PROMETHEUS_2_MODEL_ORDER": PROMETHEUS_2_0_MODEL_ID,
        "SYNTH_PROMETHEUS_3_MODEL_ORDER": PROMETHEUS_3_0_MODEL_ID,
        "SYNTH_FRONTIER_1_MODEL_ORDER": ZEUS_1_0_MODEL_ID,
        "SYNTH_FRONTIER_MINI_MODEL_ORDER": ZEUS_1_0_MINI_MODEL_ID,
        "SYNTH_FRONTIER_MODEL_ORDER": ZEUS_2_0_MODEL_ID,
    }
    expected_missing = {}
    if mimo not in MODELS:
        row = committed_row("atlas-cloud", mimo)
        assert row and row_delisted_by_refresh(row) and row["missing_since"] == "2026-12-15"
        assert provider_model_retired("xiaomi", mimo)
        expected_missing = {name: [mimo] for name in affected}
    missing = {name: [m for m in order if m not in MODELS] for name, order in orders.items()}
    assert {name: ids for name, ids in missing.items() if ids} == expected_missing
    for name, preset in affected.items():
        expected = _cataloged_model_ids(list(orders[name]))
        if preset == PROMETHEUS_1_0_1M_MODEL_ID:
            expected = [mid for mid in expected if MODELS[mid].context_length >= 1_000_000]
        assert expected and [m.id for m in meta_candidate_models(preset)] == expected, preset


def test_zeus_versions_are_frozen_and_rolling_alias_uses_3_0() -> None:
    assert MODELS[ZEUS_MODEL_ID].context_length == 1_000_000
    assert MODELS[ZEUS_1_0_MODEL_ID].context_length == 1_048_576
    assert MODELS[ZEUS_1_0_MINI_MODEL_ID].context_length == 1_048_576
    zeus_1_0 = [
        "anthropic/claude-opus-4.8",
        "openai/gpt-5.5",
        "google/gemini-3.1-pro-preview",
        "google/gemini-3.5-flash",
        "minimax/minimax-m3",
        "z-ai/glm-5.2",
        "xiaomi/mimo-v2.5-pro",
        DEEPSEEK_V4_PRO_0423_MODEL_ID,
    ]
    zeus_2_0 = [*zeus_1_0[:-1], DEEPSEEK_V4_PRO_0813_MODEL_ID]
    assert [model.id for model in meta_candidate_models(ZEUS_1_0_MODEL_ID)] == (
        _cataloged_model_ids(zeus_1_0)
    )
    assert [model.id for model in meta_candidate_models(ZEUS_2_0_MODEL_ID)] == (
        _cataloged_model_ids(zeus_2_0)
    )
    assert [model.id for model in meta_candidate_models(ZEUS_MODEL_ID)] == _cataloged_model_ids(
        list(SYNTH_ZEUS_3_MODEL_ORDER)
    )
    zeus_shape = model_to_openrouter_shape(MODELS[ZEUS_1_0_MODEL_ID])
    assert zeus_shape["trustedrouter"]["us_provider_available"] is True
    assert zeus_shape["trustedrouter"]["eu_focused_provider_available"] is True
    assert [model.id for model in meta_candidate_models(ZEUS_1_0_MINI_MODEL_ID)] == (
        _cataloged_model_ids([
            "google/gemini-3.1-pro-preview",
            "google/gemini-3.5-flash",
            "minimax/minimax-m3",
            "z-ai/glm-5.2",
            "xiaomi/mimo-v2.5-pro",
            DEEPSEEK_V4_PRO_0423_MODEL_ID,
        ])
    )
    assert model_us_provider_available(MODELS[ZEUS_1_0_MINI_MODEL_ID]) is True
    assert model_eu_focused_provider_available(MODELS[ZEUS_1_0_MINI_MODEL_ID]) is True
    assert canonical_orchestration_model_id(ZEUS_MODEL_ID) == ZEUS_3_0_MODEL_ID


@pytest.mark.catalog_as_built
def test_openpatcher_s1_is_cataloged_as_custom_synth_preset() -> None:
    model = MODELS[OPEN_PATCHER_S1_MODEL_ID]
    shape = model_to_openrouter_shape(model)

    assert model.name == "TrustedRouter OpenPatcher-S1"
    assert shape["trustedrouter"]["route_kind"] == "fusion_panel"
    assert shape["trustedrouter"]["stores_content"] is False
    assert shape["trustedrouter"]["auto_candidates"] == [
        "moonshotai/kimi-k2.7-code",
        "z-ai/glm-5.2",
    ]
    assert [model.id for model in meta_candidate_models(OPEN_PATCHER_S1_MODEL_ID)] == [
        "moonshotai/kimi-k2.7-code",
        "z-ai/glm-5.2",
    ]


@pytest.mark.catalog_as_built
def test_openpatcher_s2_replaces_k2_with_k3_without_mutating_s1() -> None:
    s1_candidates = [model.id for model in meta_candidate_models(OPEN_PATCHER_S1_MODEL_ID)]
    s2 = MODELS[OPEN_PATCHER_S2_MODEL_ID]
    s2_candidates = [model.id for model in meta_candidate_models(OPEN_PATCHER_S2_MODEL_ID)]

    assert s1_candidates == ["moonshotai/kimi-k2.7-code", "z-ai/glm-5.2"]
    assert s2.name == "TrustedRouter OpenPatcher-S2"
    assert s2.context_length == 1_048_576
    assert s2_candidates == ["moonshotai/kimi-k3", "z-ai/glm-5.2"]
    assert model_to_openrouter_shape(s2)["trustedrouter"]["auto_candidates"] == s2_candidates


def test_openpatcher_s3_uses_glm_and_deepseek_0813() -> None:
    model = MODELS[OPEN_PATCHER_S3_MODEL_ID]
    candidates = [candidate.id for candidate in meta_candidate_models(model.id)]

    assert model.name == "TrustedRouter OpenPatcher-S3"
    assert model.context_length == 1_048_576
    assert candidates == _cataloged_model_ids(["z-ai/glm-5.2", DEEPSEEK_V4_PRO_0813_MODEL_ID])
    assert model_to_openrouter_shape(model)["trustedrouter"]["auto_candidates"] == candidates


def test_iris_versions_are_frozen_and_rolling_alias_uses_3_0() -> None:
    iris_2_0 = [
        "minimax/minimax-m3",
        "moonshotai/kimi-k3",
        DEEPSEEK_V4_PRO_0423_MODEL_ID,
    ]
    iris_3_0 = [*iris_2_0[:-1], DEEPSEEK_V4_PRO_0813_MODEL_ID]

    assert [model.id for model in meta_candidate_models(IRIS_1_0_MODEL_ID)] == (
        _cataloged_model_ids([
            "minimax/minimax-m3",
            "moonshotai/kimi-k2.6",
            DEEPSEEK_V4_PRO_0423_MODEL_ID,
        ])
    )
    assert [model.id for model in meta_candidate_models(IRIS_2_0_MODEL_ID)] == (
        _cataloged_model_ids(iris_2_0)
    )
    for model_id in (IRIS_MODEL_ID, IRIS_3_0_MODEL_ID):
        assert MODELS[model_id].context_length == 1_048_576
        assert [model.id for model in meta_candidate_models(model_id)] == (
            _cataloged_model_ids(iris_3_0)
        )
        assert (
            model_to_openrouter_shape(MODELS[model_id])["trustedrouter"]["auto_candidates"]
            == _cataloged_model_ids(iris_3_0)
        )

    assert canonical_orchestration_model_id(IRIS_MODEL_ID) == IRIS_3_0_MODEL_ID


@pytest.mark.catalog_as_built
def test_prometheus_1m_uses_only_long_context_open_weight_components() -> None:
    model = MODELS[PROMETHEUS_1_0_1M_MODEL_ID]
    candidates = meta_candidate_models(PROMETHEUS_1_0_1M_MODEL_ID)
    candidate_ids = [candidate.id for candidate in candidates]

    assert model.name == "TrustedRouter Prometheus 1.0 1M"
    assert model.context_length == 1_048_576
    # Members come from the frozen order, in it. Which of them serve 1M today
    # is provider state: test_prometheus_1m_keeps_all_four_members_today.
    assert candidate_ids == [m for m in SYNTH_QUALITY_1M_MODEL_ORDER if m in candidate_ids]
    assert all(candidate.context_length >= 1_000_000 for candidate in candidates)
    assert all(model_open_weights(candidate) for candidate in candidates)

    shape = model_to_openrouter_shape(model)
    assert shape["context_length"] == 1_048_576
    assert shape["trustedrouter"]["route_kind"] == "fusion_panel"
    assert shape["trustedrouter"]["auto_candidates"] == candidate_ids
    assert shape["trustedrouter"]["open_weights"] is True


def test_prometheus_1m_drops_a_member_whose_window_falls_below_1m(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fixture windows: which members serve 1M today is provider state.
    minimax, mimo, glm, deepseek = SYNTH_QUALITY_1M_MODEL_ORDER

    def serve(model_id: str, window: int) -> None:
        model = MODELS.get(model_id) or Model(
            id=model_id, name=model_id, provider=model_id.split("/")[0], context_length=window,
        )
        monkeypatch.setitem(MODELS, model_id, replace(model, context_length=window))

    def members() -> list[str]:
        return [candidate.id for candidate in meta_candidate_models(PROMETHEUS_1_0_1M_MODEL_ID)]

    serve(minimax, 524_288)
    serve(mimo, 1_048_576)
    serve(glm, 999_999)
    serve(deepseek, 1_000_000)
    assert members() == [mimo, deepseek]
    shape = model_to_openrouter_shape(MODELS[PROMETHEUS_1_0_1M_MODEL_ID])
    assert shape["trustedrouter"]["auto_candidates"] == [mimo, deepseek]
    assert shape["context_length"] == 1_048_576

    # Back at 1M, each member returns to its place.
    serve(glm, 1_000_000)
    assert members() == [mimo, glm, deepseek]
    serve(minimax, 1_000_000)
    assert members() == [minimax, mimo, glm, deepseek]


@pytest.mark.provider_health
@pytest.mark.catalog_as_built
def test_prometheus_1m_keeps_every_member_that_still_has_a_1m_window() -> None:
    """Live provider state: a member leaves Prometheus 1.0 1M when its window
    falls below 1M or the catalog no longer offers it. provider-catalog-health.yml
    reports it hourly, and the price refresh does not wait on it. Since
    2026-11-06 MiniMax M3 (524,288) falls below. MiMo-V2.5-Pro fell below with
    it (262,144 on DigitalOcean) until DigitalOcean retired its route on
    2026-11-23; Atlas Cloud's 1,024,000 window puts it back."""
    frozen = [
        "minimax/minimax-m3",
        "xiaomi/mimo-v2.5-pro",
        "z-ai/glm-5.2",
        DEEPSEEK_V4_PRO_0423_MODEL_ID,
    ]
    expected = [
        model_id for model_id in frozen
        if model_id in MODELS and MODELS[model_id].context_length >= 1_000_000
    ]
    assert expected, "Prometheus 1.0 1M has no member with a 1M window"
    assert [
        candidate.id for candidate in meta_candidate_models(PROMETHEUS_1_0_1M_MODEL_ID)
    ] == expected


def test_prometheus_versions_are_frozen_and_rolling_alias_uses_4_0() -> None:
    prometheus_2_0 = [
        "minimax/minimax-m3",
        "moonshotai/kimi-k3",
        "z-ai/glm-5.2",
        DEEPSEEK_V4_PRO_0423_MODEL_ID,
        "xiaomi/mimo-v2.5-pro",
    ]
    prometheus_3_0 = [
        *prometheus_2_0[:3],
        DEEPSEEK_V4_PRO_0813_MODEL_ID,
        *prometheus_2_0[4:],
    ]
    assert [
        candidate.id for candidate in meta_candidate_models(PROMETHEUS_2_0_MODEL_ID)
    ] == _cataloged_model_ids(prometheus_2_0)
    for model_id in (PROMETHEUS_3_0_MODEL_ID,):
        model = MODELS[model_id]
        shape = model_to_openrouter_shape(model)

        assert model.context_length == 1_048_576
        assert [candidate.id for candidate in meta_candidate_models(model_id)] == (
            _cataloged_model_ids(prometheus_3_0)
        )
        assert shape["trustedrouter"]["auto_candidates"] == _cataloged_model_ids(prometheus_3_0)
        assert shape["trustedrouter"]["open_weights"] is True

    assert canonical_orchestration_model_id(PROMETHEUS_MODEL_ID) == PROMETHEUS_4_0_MODEL_ID
    assert [model.id for model in meta_candidate_models(PROMETHEUS_MODEL_ID)] == (
        _cataloged_model_ids(list(SYNTH_PROMETHEUS_4_MODEL_ORDER))
    )
    prometheus_4_ids = [model.id for model in meta_candidate_models(PROMETHEUS_4_0_MODEL_ID)]
    assert "moonshotai/kimi-k3.1-pro" in prometheus_4_ids
    assert "moonshotai/kimi-k3" not in prometheus_4_ids


@pytest.mark.live_catalog
def test_trustedrouter_meta_models_are_credits_only_not_byok() -> None:
    # Every meta model the catalog offers: a proxy whose backing model is gone
    # (Archimedes without Mistral Large) is not offered at all.
    for model_id in sorted(META_MODEL_IDS & MODELS.keys()):
        shape = model_to_openrouter_shape(MODELS[model_id])
        tr_meta = shape["trustedrouter"]

        assert tr_meta["prepaid_available"] is True, model_id
        assert tr_meta["byok_available"] is False, model_id
        assert not [
            endpoint for endpoint in endpoints_for_model(model_id) if endpoint.usage_type == "BYOK"
        ], model_id


@pytest.mark.parametrize(
    "model_id",
    [
        ZDR_MODEL_ID,
        E2E_MODEL_ID,
        EU_MODEL_ID,
        SOCRATES_1_1_MODEL_ID,
        SOCRATES_2_0_MODEL_ID,
        SOCRATES_PRO_PLUS_1_0_MODEL_ID,
        OPEN_PATCHER_G1_MODEL_ID,
        OPEN_PATCHER_G2_MODEL_ID,
        OPEN_PATCHER_G3_MODEL_ID,
        OPEN_PATCHER_S2_MODEL_ID,
        OPEN_PATCHER_S3_MODEL_ID,
        IRIS_2_0_MODEL_ID,
        IRIS_3_0_MODEL_ID,
        PLATO_PRO_2_0_MODEL_ID,
        ZEUS_1_0_MODEL_ID,
        ZEUS_2_0_MODEL_ID,
        PROMETHEUS_1_0_1M_MODEL_ID,
        PROMETHEUS_2_0_MODEL_ID,
        PROMETHEUS_3_0_MODEL_ID,
    ],
)
@pytest.mark.catalog_as_built
def test_trustedrouter_meta_route_expansion_is_credits_only(model_id: str) -> None:
    endpoints = chat_route_endpoint_candidates(
        {"model": model_id},
        Settings(environment="test"),
    )

    assert endpoints
    assert all(endpoint.usage_type == "Credits" for _model, endpoint in endpoints)

    with pytest.raises(Exception) as exc:
        chat_route_endpoint_candidates(
            {"model": model_id, "provider": {"usage": "byok"}},
            Settings(environment="test"),
        )
    assert getattr(exc.value, "status_code", None) == 400
    assert "do not support BYOK" in str(exc.value)


@pytest.mark.live_catalog
@pytest.mark.parametrize(
    "model_id",
    [
        OPEN_PATCHER_S1_MODEL_ID,
        OPEN_PATCHER_A1_MODEL_ID,
        OPEN_PATCHER_FAST1_MODEL_ID,
        OPEN_PATCHER_G1_MODEL_ID,
        ATHENA_1_0_MODEL_ID,
        ATHENA_2_0_MODEL_ID,
        ATHENA_MODEL_ID,
    ],
)
def test_openpatcher_and_athena_force_us_provider_routes(
    model_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    shape = model_to_openrouter_shape(MODELS[model_id])
    assert shape["trustedrouter"]["required_provider_jurisdiction"] == PROVIDER_JURISDICTION_US

    if model_id == OPEN_PATCHER_A1_MODEL_ID:
        # A1 is meta-on-meta: the enclave decomposes it into OpenPatcher-S1
        # and Prometheus sub-orchestrations. There is no direct control-plane
        # endpoint list to inspect here; Go tests pin the subrequest policy.
        return

    # A US host and a Singapore host for the GLM models every one of these
    # presets routes to: only the US host may serve.
    for candidate in ("z-ai/glm-5.3-fast", "z-ai/glm-5.2"):
        _serve_on_fixture_routes(monkeypatch, candidate, ("deepinfra", "Credits"), ("zai", "Credits"))
    endpoints = chat_route_endpoint_candidates(
        {"model": model_id},
        Settings(environment="test"),
    )

    assert endpoints
    assert all(
        PROVIDERS[endpoint.provider].provider_headquarters_country == PROVIDER_JURISDICTION_US
        for _model, endpoint in endpoints
    )
    assert {"kimi", "zai", "xiaomi", "minimax", "siliconflow"}.isdisjoint(
        {endpoint.provider for _model, endpoint in endpoints}
    )


@pytest.mark.catalog_as_built
def test_openpatcher_g2_explicitly_uses_global_moonshot_k3_route() -> None:
    shape = model_to_openrouter_shape(MODELS[OPEN_PATCHER_G2_MODEL_ID])

    assert shape["trustedrouter"]["required_provider_jurisdiction"] is None
    assert shape["trustedrouter"]["auto_candidates"] == [
        "moonshotai/kimi-k3",
        "google/gemma-4-31b-it",
        "trustedrouter/prometheus-2.0",
    ]


def test_openpatcher_g1_and_g2_stay_frozen_while_g3_uses_prometheus_3() -> None:
    expected = {
        OPEN_PATCHER_G1_MODEL_ID: [
            "z-ai/glm-5.3-fast",
            "z-ai/glm-5.2",
            "moonshotai/kimi-k2.7-code",
            PROMETHEUS_1_0_1M_MODEL_ID,
        ],
        OPEN_PATCHER_G2_MODEL_ID: [
            "moonshotai/kimi-k3",
            "google/gemma-4-31b-it",
            PROMETHEUS_2_0_MODEL_ID,
        ],
        OPEN_PATCHER_G3_MODEL_ID: [
            "moonshotai/kimi-k3",
            "google/gemma-4-31b-it",
            PROMETHEUS_3_0_MODEL_ID,
        ],
    }

    for model_id, candidates in expected.items():
        assert [candidate.id for candidate in meta_candidate_models(model_id)] == (
            _cataloged_model_ids(candidates)
        )

    s2_shape = model_to_openrouter_shape(MODELS[OPEN_PATCHER_S2_MODEL_ID])
    assert s2_shape["trustedrouter"]["required_provider_jurisdiction"] is None
    assert s2_shape["trustedrouter"]["auto_candidates"] == _cataloged_model_ids([
        "moonshotai/kimi-k3",
        "z-ai/glm-5.2",
    ])


def test_provider_jurisdiction_filter_keeps_only_us_based_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # GLM 5.2 on a US host and a Singapore host, fixture routes both, whoever
    # lists it today.
    _serve_on_fixture_routes(monkeypatch, "z-ai/glm-5.2", ("deepinfra", "Credits"), ("zai", "Credits"))
    endpoints = chat_route_endpoint_candidates(
        {"model": "z-ai/glm-5.2", "provider": {"jurisdiction": "us"}},
        Settings(environment="test"),
    )

    assert endpoints
    assert all(
        PROVIDERS[endpoint.provider].provider_headquarters_country == PROVIDER_JURISDICTION_US
        for _model, endpoint in endpoints
    )


def test_privacy_meta_models_force_endpoint_privacy_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A confidential Tinfoil route and ZDR prepaid routes on OpenAI and Vertex,
    # whatever those providers list today.
    _serve_on_fixture_routes(monkeypatch, "fixture/confidential", ("tinfoil", "Credits"))
    _serve_on_fixture_routes(monkeypatch, "fixture/zdr-openai", ("openai", "Credits"))
    _serve_on_fixture_routes(monkeypatch, "fixture/zdr-vertex", ("google-vertex", "Credits"))
    zdr_endpoints = chat_route_endpoint_candidates(
        {"model": ZDR_MODEL_ID},
        Settings(environment="test"),
    )
    e2e_endpoints = chat_route_endpoint_candidates(
        {"model": E2E_MODEL_ID},
        Settings(environment="test"),
    )

    assert zdr_endpoints
    assert e2e_endpoints
    assert e2e_endpoints[0][1].provider == "tinfoil"
    assert "anthropic" not in {endpoint.provider for _model, endpoint in zdr_endpoints}
    assert "google-ai-studio" not in {endpoint.provider for _model, endpoint in zdr_endpoints}
    assert "google-vertex" in {endpoint.provider for _model, endpoint in zdr_endpoints}
    assert "openai" in {endpoint.provider for _model, endpoint in zdr_endpoints}
    assert all(
        endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_ZERO_RETENTION
        for _model, endpoint in zdr_endpoints
    )
    assert all(
        endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_CONFIDENTIAL
        for _model, endpoint in e2e_endpoints
    )
    # Exact managed routes, not provider-wide privacy.
    assert provider_privacy_tier(PROVIDERS["confidential-ai"]) == PRIVACY_TIER_ZERO_RETENTION
    assert provider_privacy_tier(PROVIDERS["maple"]) < PRIVACY_TIER_CONFIDENTIAL
    # Confidential.ai's 1017 route retires on 2026-12-25 (its December 23
    # notice); until then it is the other exact managed route.
    confidential_ai_1017 = "deepseek/deepseek-v4.1-flash-1017"
    assert {
        (endpoint.id, endpoint.provider, endpoint.upstream_id, endpoint.usage_type)
        for _model, endpoint in e2e_endpoints
        if provider_privacy_tier(PROVIDERS[endpoint.provider]) < PRIVACY_TIER_CONFIDENTIAL
    } == {
        *(
            {(
                f"{confidential_ai_1017}@confidential-ai/prepaid",
                "confidential-ai",
                "deepseek-ai/DeepSeek-V4.1-Flash-1017",
                "Credits",
            )}
            if catalog_predates(CONFIDENTIAL_AI_FLASH_1017_RETIREMENT_AT)
            else set()
        ),
        (
            "deepseek/deepseek-v4.1-flash-1214@maple/prepaid",
            "maple",
            "deepseek-v4-1-flash-1214",
            "Credits",
        ),
    }
    assert "venice" not in {endpoint.provider for _model, endpoint in e2e_endpoints}
    assert "phala" not in {endpoint.provider for _model, endpoint in e2e_endpoints}


def test_phala_is_not_classified_as_verified_e2ee() -> None:
    provider = PROVIDERS["phala"]

    assert provider.provider_confidential_compute is True
    assert provider.provider_e2ee is False
    assert provider_privacy_tier(provider) == PRIVACY_TIER_ZERO_RETENTION
    assert "does not yet verify" in provider.provider_policy
    assert "excluded from trustedrouter/e2e" in provider.provider_policy


_VENICE_PRIVATE_MODELS = frozenset({
    # Venice's /api/v1/models stopped listing qwen3-5-9b (2026-10-25) and
    # glm-4.7-flash (2026-10-20).
    "qwen/qwen3-235b-a22b-thinking-2507",
    "qwen/qwen3.6-27b",
    "z-ai/glm-4.6",
    "z-ai/glm-4.7",
    "z-ai/glm-5",
    "z-ai/glm-5.1",
    "z-ai/glm-5.2",
})
_VENICE_ANONYMIZED_MODELS = frozenset({
    "qwen/qwen3.5-397b-a17b",
    "z-ai/glm-5-turbo",
    "z-ai/glm-5v-turbo",
})


@pytest.mark.live_catalog
def test_venice_privacy_is_model_specific_and_never_claims_tee(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One private and one anonymized Venice route, whatever Venice lists today.
    _serve_on_fixture_routes(monkeypatch, "z-ai/glm-5.2", ("venice", "Credits"))
    _serve_on_fixture_routes(monkeypatch, "z-ai/glm-5-turbo", ("venice", "Credits"))
    provider = PROVIDERS["venice"]
    assert provider.stores_content is True
    assert provider.provider_zero_data_retention is False
    assert provider.provider_confidential_compute is False
    assert provider.provider_e2ee is False

    video_models = {
        "kling/v3-pro",
        "kling/o3-pro",
        "alibaba/wan-2.7",
        "shengshu/vidu-q3",
        "pixverse/c1",
        "lightricks/ltx-2.3",
        "lightricks/ltx-2.3-fast",
    }
    endpoints = [endpoint for endpoint in MODEL_ENDPOINTS.values() if endpoint.provider == "venice"]
    assert video_models <= {endpoint.model_id for endpoint in endpoints}
    # Closed Google, OpenAI, ByteDance, MiniMax Hailuo and Runway video models
    # route only through their makers.
    assert not {
        "google/veo-3.1", "google/veo-3.1-fast", "google/gemini-omni-flash",
        "bytedance/seedance-2.5", "bytedance/seedance-2.0", "bytedance/seedance-2.0-fast",
        "minimax/hailuo-3", "runway/gen-4.5",
    } & {endpoint.model_id for endpoint in endpoints}
    assert all(
        PROVIDERS[endpoint.provider].provider_confidential_compute is False
        for endpoint in endpoints
    )
    assert all(PROVIDERS[endpoint.provider].provider_e2ee is False for endpoint in endpoints)

    for endpoint in endpoints:
        if endpoint.model_id in _VENICE_PRIVATE_MODELS:
            assert endpoint_privacy_tier(endpoint) == PRIVACY_TIER_ZERO_RETENTION
            assert endpoint_zero_data_retention(endpoint) is True
            assert endpoint_stores_content(endpoint) is False
        else:
            assert endpoint_privacy_tier(endpoint) == PRIVACY_TIER_STANDARD
            assert endpoint_zero_data_retention(endpoint) is False
            assert endpoint_stores_content(endpoint) is True

    for model_id in video_models:
        model = MODELS[model_id]
        assert model.supports_video is True
        assert model.supports_chat is False
        video_endpoints = [
            endpoint for endpoint in endpoints_for_model(model_id) if endpoint.provider == "venice"
        ]
        assert video_endpoints
        assert all(endpoint_zero_data_retention(endpoint) is False for endpoint in video_endpoints)
        assert all(endpoint_stores_content(endpoint) is True for endpoint in video_endpoints)

    private_shape = model_to_openrouter_shape(MODELS["z-ai/glm-5.2"])
    private_venice = [
        endpoint
        for endpoint in private_shape["trustedrouter"]["endpoints"]
        if endpoint["provider"] == "venice"
    ]
    assert private_venice
    assert all(endpoint["stores_content"] is False for endpoint in private_venice)
    assert all(endpoint["provider_zero_data_retention"] is True for endpoint in private_venice)
    assert all(endpoint["provider_confidential_compute"] is False for endpoint in private_venice)
    assert all(endpoint["provider_e2ee"] is False for endpoint in private_venice)

    anonymized_shape = model_to_openrouter_shape(MODELS["z-ai/glm-5-turbo"])
    anonymized_venice = [
        endpoint
        for endpoint in anonymized_shape["trustedrouter"]["endpoints"]
        if endpoint["provider"] == "venice"
    ]
    assert anonymized_venice
    assert all(endpoint["stores_content"] is True for endpoint in anonymized_venice)
    assert all(endpoint["provider_zero_data_retention"] is False for endpoint in anonymized_venice)


@pytest.mark.live_catalog
def test_every_tinfoil_endpoint_is_confidential_and_e2ee(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = PROVIDERS["tinfoil"]
    _serve_on_fixture_routes(monkeypatch, "fixture/tinfoil-chat", ("tinfoil", "Credits"))
    endpoints = [
        endpoint for endpoint in MODEL_ENDPOINTS.values() if endpoint.provider == "tinfoil"
    ]

    assert provider.provider_confidential_compute is True
    assert provider.provider_e2ee is True
    assert all(
        endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_CONFIDENTIAL for endpoint in endpoints
    )


def test_eu_meta_model_restricts_endpoint_pool_to_eu_focused_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_on_fixture_routes(monkeypatch, "fixture/eu-mistral", ("mistral", "Credits"))
    _serve_on_fixture_routes(monkeypatch, "fixture/eu-gemini", ("google-vertex", "Credits"))
    eu_endpoints = chat_route_endpoint_candidates(
        {"model": EU_MODEL_ID},
        Settings(environment="test"),
    )

    assert eu_endpoints
    assert eu_endpoints[0][1].provider == "mistral"
    assert all(endpoint.provider in EU_FOCUSED_PROVIDER_ORDER for _model, endpoint in eu_endpoints)
    assert {"deepseek", "kimi", "zai"}.isdisjoint(
        {endpoint.provider for _model, endpoint in eu_endpoints}
    )

    narrowed = chat_route_endpoint_candidates(
        {"model": EU_MODEL_ID, "provider": {"only": ["gemini"]}},
        Settings(environment="test"),
    )
    assert narrowed
    assert {endpoint.provider for _model, endpoint in narrowed} == {"google-vertex"}


def test_route_candidates_honor_models_provider_order_sort_and_dedupe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for model_id, provider, price in (
        ("fixture/openai-mini", "openai", 2_000_000),
        ("fixture/mistral-small", "mistral", 1_000_000),
        ("fixture/deepseek-flash", "deepseek", 3_000_000),
    ):
        monkeypatch.setitem(MODELS, model_id, Model(
            id=model_id, name=model_id, provider=provider, context_length=128_000,
            prompt_price_microdollars_per_million_tokens=price,
            completion_price_microdollars_per_million_tokens=price,
        ))
    candidates = chat_route_candidates(
        {
            "model": "fixture/openai-mini",
            "models": [
                "fixture/mistral-small",
                "fixture/openai-mini",
                "fixture/deepseek-flash",
            ],
            "provider": {
                "order": ["deepseek"],
                "only": ["openai", "mistral", "deepseek"],
                "sort": "price",
            },
        },
        Settings(environment="test"),
    )

    # provider.order=["deepseek"] pins deepseek first, though it is the most
    # expensive. The remaining two are price-sorted, and the model named twice
    # appears once.
    assert [model.id for model in candidates] == [
        "fixture/deepseek-flash",
        "fixture/mistral-small",
        "fixture/openai-mini",
    ]


@pytest.mark.parametrize(
    "provider",
    ["kimi", "openai", "mistral", "deepseek", "novita", "google-ai-studio", "anthropic"],
)
def test_endpoint_candidates_make_dual_mode_models_explicit(
    provider: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A BYOK-only host, then the provider's twin routes as the registry adds them.
    model_id = _serve_on_fixture_routes(
        monkeypatch,
        "fixture/dual-mode",
        ("cerebras", "BYOK"),
        (provider, "Credits"),
        (provider, "BYOK"),
    ).id
    endpoints = chat_route_endpoint_candidates(
        {"model": model_id},
        Settings(environment="test"),
    )
    prepaid = f"{model_id}@{provider}/prepaid"
    byok = f"{model_id}@{provider}/byok"
    # Dual-mode is explicit: a provider's prepaid endpoint is immediately
    # followed by its BYOK twin. We check adjacency rather than absolute
    # position, since the full candidate list is ordered by provider rank and
    # a BYOK-only provider (e.g. Cerebras for Llama) can sort ahead.
    route_ids = [endpoint.id for _model, endpoint in endpoints]
    assert prepaid in route_ids
    assert route_ids[route_ids.index(prepaid) + 1] == byok

    byok_only = chat_route_endpoint_candidates(
        {"model": model_id, "provider": {"usage": "byok"}},
        Settings(environment="test"),
    )
    assert [endpoint.usage_type for _model, endpoint in byok_only] == ["BYOK"] * len(byok_only)
    catalog_ids = [endpoint.id for endpoint in endpoints_for_model(model_id)]
    assert catalog_ids[catalog_ids.index(prepaid) + 1] == byok


@pytest.mark.parametrize(
    "body,message",
    [
        ({"model": "openai/gpt-5.4-nano", "models": "not-a-list"}, "models must be an array"),
        (
            {"model": "openai/gpt-5.4-nano", "provider": {"allow_fallbacks": "yes"}},
            "allow_fallbacks",
        ),
        (
            {"model": "openai/gpt-5.4-nano", "provider": {"sort": "random"}},
            "provider.sort",
        ),
    ],
)
def test_route_candidate_validation_errors_are_specific(body: dict, message: str) -> None:
    with pytest.raises(Exception) as exc_info:
        chat_route_candidates(body, Settings(environment="test"))
    assert message in str(exc_info.value)


def test_xiaomi_mimo_provider_models_present_and_routable() -> None:
    """Xiaomi MiMo onboarding: the live chat models load from the static manifest,
    map to the right upstream ids, and have a prepaid (Credits) xiaomi endpoint
    the attested gateway can dispatch."""
    from trusted_router.catalog import PROVIDERS, endpoints_for_model

    assert "xiaomi" in PROVIDERS
    assert "xiaomi" in GATEWAY_PREPAID_PROVIDER_SLUGS
    model_ids = ["xiaomi/mimo-v2.5", "xiaomi/mimo-v2.5-pro"]
    if catalog_predates(XIAOMI_MIMO_V25_PRO_ULTRASPEED_RETIREMENT_AT):
        model_ids.append("xiaomi/mimo-v2.5-pro-ultraspeed")
    xiaomi_credits = {}
    for model_id in model_ids:
        row = _listed_row("xiaomi", model_id)
        if row is None:
            continue
        model = MODELS[model_id]
        assert model.supports_chat, f"{model_id} not chat"
        assert model.provider == "xiaomi"
        assert model.prompt_price_microdollars_per_million_tokens > 0
        credits = [
            e
            for e in endpoints_for_model(model_id)
            if str(e.usage_type) == "Credits" and e.provider == "xiaomi"
        ]
        assert credits, f"{model_id} has no xiaomi prepaid endpoint"
        assert {endpoint.upstream_id for endpoint in credits} == {row["upstream_id"]}
        # Xiaomi's own price, marked up by the manifest loader (cost x 1.055,
        # $0.01/M floor). The model headline is the cheapest healthy route
        # across every provider, so a reseller may undercut it.
        xiaomi = credits[0]
        assert xiaomi.prompt_price_microdollars_per_million_tokens == _customer_price(
            row["input_token_price_per_m"]
        )
        assert xiaomi.completion_price_microdollars_per_million_tokens == _customer_price(
            row["output_token_price_per_m"]
        )
        assert (
            model.prompt_price_microdollars_per_million_tokens
            <= xiaomi.prompt_price_microdollars_per_million_tokens
        )
        assert (
            model.completion_price_microdollars_per_million_tokens
            <= xiaomi.completion_price_microdollars_per_million_tokens
        )
        xiaomi_credits[model_id] = xiaomi

    # UltraSpeed is the 1T-param speed-serving tier with its own ¥9/¥18
    # ($1.305/$2.61) cost: a regen must not collapse it onto V2.5 Pro's price.
    if {"xiaomi/mimo-v2.5-pro", "xiaomi/mimo-v2.5-pro-ultraspeed"} <= xiaomi_credits.keys():
        assert (
            xiaomi_credits["xiaomi/mimo-v2.5-pro-ultraspeed"]
            .completion_price_microdollars_per_million_tokens
            != xiaomi_credits["xiaomi/mimo-v2.5-pro"].completion_price_microdollars_per_million_tokens
        )


@pytest.mark.provider_health
def test_xiaomi_mimo_pro_advertises_its_serving_window() -> None:
    if assert_still_served("xiaomi/mimo-v2.6-pro@xiaomi/prepaid"):
        model = MODELS["xiaomi/mimo-v2.6-pro"]
        maker = MODEL_ENDPOINTS[f"{model.id}@xiaomi/prepaid"]
        assert model.context_length == maker.effective_context_length(model) == 1_048_576
    if _listed_row("atlas-cloud", "xiaomi/mimo-v2.5-pro"):
        assert MODELS["xiaomi/mimo-v2.5-pro"].context_length == 1_024_000


def test_crusoe_provider_models_follow_authoritative_manifest() -> None:
    """Crusoe availability follows its generated, credential-aware manifest."""
    from tests import catalog_vehicles
    from trusted_router.catalog_ingest import _authoritative_provider_model_ids
    from trusted_router.provider_contracts import PREPAID_PROVIDER_HOLD_REASONS

    assert "crusoe" in PROVIDERS
    assert "crusoe" in GATEWAY_PREPAID_PROVIDER_SLUGS
    expected = _authoritative_provider_model_ids("crusoe")
    built = catalog_vehicles.registry_endpoints()
    credits = {
        endpoint.model_id
        for endpoint in built.values()
        if endpoint.provider == "crusoe" and endpoint.usage_type == "Credits"
    }
    byok = {
        endpoint.model_id
        for endpoint in built.values()
        if endpoint.provider == "crusoe" and endpoint.usage_type == "BYOK"
    }
    assert credits == (set() if "crusoe" in PREPAID_PROVIDER_HOLD_REASONS else expected)
    assert byok == expected


@pytest.mark.live_catalog
def test_makora_provider_models_follow_live_manifest() -> None:
    """Makora routes track its generated catalog without freezing retirements."""
    from tests import catalog_vehicles
    from trusted_router.catalog_ingest import (
        _PROVIDER_MODELS_DIR,
        _is_provider_deprecated_model,
    )

    assert "makora" in PROVIDERS
    assert "makora" in GATEWAY_PREPAID_PROVIDER_SLUGS
    raw = json.loads((_PROVIDER_MODELS_DIR / "makora.json").read_text(encoding="utf-8"))
    raw_models = raw.get("models")
    assert isinstance(raw_models, list)
    expected: dict[str, str] = {}
    for row in raw_models:
        assert isinstance(row, dict)
        if row.get("routable") is False:
            continue
        if row.get("model_type") not in (None, "chat"):
            continue
        if "chat/completions" not in {str(item) for item in (row.get("endpoints") or [])}:
            continue
        model_id = row.get("id")
        assert isinstance(model_id, str) and model_id
        upstream_id = str(row.get("upstream_id") or model_id)
        if _is_provider_deprecated_model("makora", model_id, upstream_id):
            continue
        expected[model_id] = upstream_id

    built = catalog_vehicles.registry_endpoints()
    credits_model_ids = {
        endpoint.model_id
        for endpoint in built.values()
        if endpoint.provider == "makora" and str(endpoint.usage_type) == "Credits"
    }
    byok_model_ids = {
        endpoint.model_id
        for endpoint in built.values()
        if endpoint.provider == "makora" and str(endpoint.usage_type) == "BYOK"
    }

    assert credits_model_ids == set(expected)
    # Our account's billing hold must not disable a customer's own Makora key.
    # Snapshot-backed BYOK routes may survive a Credits-only manifest hold.
    # The refresh's own unserved-route hold is Credits-only in the same way:
    # the snapshot it wrote before that step ran still lists the route.
    from tests.provider_holds import row_taken_down_by_refresh

    account_held = {
        row["id"] for row in raw_models
        if (
            row.get("routable") is False
            and row.get("routable_reason") == "provider-billing-unavailable"
        ) or row_taken_down_by_refresh(row)
    }
    assert set(expected) <= byok_model_ids
    assert byok_model_ids - set(expected) <= account_held
    assert "qwen/qwen3.6-27b" not in credits_model_ids
    assert "openai/gpt-oss-120b" not in credits_model_ids
    models = catalog_vehicles.registry_models()
    for model_id, upstream in expected.items():
        model = models.get(model_id)
        assert model is not None, f"{model_id} missing from catalog"
        credits = [
            e
            for e in endpoints_for_model(model_id)
            if str(e.usage_type) == "Credits" and e.provider == "makora" and e.id in built
        ]
        byok = [
            e
            for e in endpoints_for_model(model_id)
            if str(e.usage_type) == "BYOK" and e.provider == "makora" and e.id in built
        ]
        assert credits, f"{model_id} has no makora prepaid endpoint"
        assert byok, f"{model_id} has no makora BYOK endpoint"
        assert credits[0].upstream_id == upstream
        assert credits[0].prompt_price_microdollars_per_million_tokens > 0


@pytest.mark.live_catalog
def test_makora_provider_prices_follow_published_lineup() -> None:
    """Runtime prices follow Makora's generated authenticated catalog.

    Provider prices are mutable, so this contract compares the loaded routes
    to the checked-in provider-native manifest rather than freezing a stale
    homepage price table into source code.
    """
    from tests import catalog_vehicles
    from trusted_router.catalog_ingest import (
        _PROVIDER_MODELS_DIR,
        _is_provider_deprecated_model,
    )
    from trusted_router.pricing import _customer_price

    built = catalog_vehicles.registry_endpoints()
    raw = json.loads((_PROVIDER_MODELS_DIR / "makora.json").read_text(encoding="utf-8"))
    expected_prices = {
        row["id"]: (
            _customer_price(int(row["input_token_price_per_m"])),
            _customer_price(int(row["output_token_price_per_m"])),
            _customer_price(int(row["cached_input_token_price_per_m"])),
        )
        for row in raw["models"]
        if row.get("routable") is not False
        and int(row.get("cached_input_token_price_per_m") or 0) > 0
        and not _is_provider_deprecated_model(
            "makora", str(row["id"]), str(row.get("upstream_id") or row["id"])
        )
    }

    for model_id, (prompt, completion, cached_prompt) in expected_prices.items():
        credits = [
            e
            for e in endpoints_for_model(model_id)
            if str(e.usage_type) == "Credits" and e.provider == "makora" and e.id in built
        ]
        assert credits, f"{model_id} has no makora prepaid endpoint"
        endpoint = credits[0]
        assert endpoint.prompt_price_microdollars_per_million_tokens == prompt
        assert endpoint.completion_price_microdollars_per_million_tokens == completion
        assert endpoint.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == (
            cached_prompt
        )


def test_anthropic_claude_fable_5_is_available_but_not_zdr_routable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude Fable 5 is available again, but it is not a ZDR route."""
    model = _serve_on_fixture_routes(
        monkeypatch, "anthropic/claude-fable-5", ("anthropic", "Credits"), ("anthropic", "BYOK"),
    )
    endpoints = endpoints_for_model(model.id)
    assert endpoints
    assert "anthropic" in {endpoint.provider for endpoint in endpoints}
    assert all(endpoint_privacy_tier(endpoint) == PRIVACY_TIER_STANDARD for endpoint in endpoints)

    shape = model_to_openrouter_shape(model)
    meta = shape["trustedrouter"]
    assert meta["provider_zero_data_retention"] is False
    assert meta["privacy_tier"] == PRIVACY_TIER_STANDARD
    assert "not tracked as ZDR" in str(meta["provider_policy"])
    assert all(endpoint["provider_zero_data_retention"] is False for endpoint in meta["endpoints"])
    assert "anthropic/claude-fable-5" not in {
        model.id for model in meta_candidate_models(ZDR_MODEL_ID)
    }
    with pytest.raises(Exception) as exc:
        chat_route_endpoint_candidates(
            {
                "model": "anthropic/claude-fable-5",
                "messages": [{"role": "user", "content": "pong"}],
                "provider": {"min_privacy": "zdr"},
            },
            Settings(environment="test"),
        )
    assert getattr(exc.value, "status_code", None) == 400
    assert "No route candidates match" in str(exc.value)


def test_wafer_kimi_k26_is_available_but_standard_tier_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Wafer withdrew ZDR for Kimi K2.6 on 2026-06-26 and retired the route on
    # 2026-09-18. Until then a Wafer route for it is standard tier only,
    # whatever Wafer's feed lists.
    monkeypatch.setattr(
        provider_lifecycle,
        "_utc_now",
        lambda: WAFER_KIMI_K26_RETIREMENT_AT - timedelta(seconds=1),
    )
    model = _serve_on_fixture_routes(monkeypatch, "moonshotai/kimi-k2.6", ("wafer", "Credits"))
    wafer_endpoints = [
        endpoint for endpoint in endpoints_for_model(model.id) if endpoint.provider == "wafer"
    ]
    assert all(
        endpoint_privacy_tier(endpoint) == PRIVACY_TIER_STANDARD for endpoint in wafer_endpoints
    )

    shape = model_to_openrouter_shape(model)
    wafer_meta = [
        endpoint
        for endpoint in shape["trustedrouter"]["endpoints"]
        if endpoint["provider"] == "wafer"
    ]
    assert wafer_meta
    assert all(endpoint["provider_zero_data_retention"] is False for endpoint in wafer_meta)
    assert "withdrew ZDR support" in str(wafer_meta[0]["provider_policy"])

    zdr_endpoints = chat_route_endpoint_candidates(
        {"model": ZDR_MODEL_ID},
        Settings(environment="test"),
    )
    assert not [
        endpoint
        for _model, endpoint in zdr_endpoints
        if endpoint.provider == "wafer" and endpoint.model_id == "moonshotai/kimi-k2.6"
    ]
    with pytest.raises(Exception) as exc:
        chat_route_endpoint_candidates(
            {
                "model": "moonshotai/kimi-k2.6",
                "messages": [{"role": "user", "content": "pong"}],
                "provider": {"only": ["wafer"], "min_privacy": "zdr"},
            },
            Settings(environment="test"),
        )
    assert getattr(exc.value, "status_code", None) == 400
    assert "No route candidates match" in str(exc.value)


@pytest.mark.parametrize(
    "endpoint_id",
    [
        "moonshotai/kimi-k3@wafer/prepaid",
        # moonshotai/kimi-k3-fast@wafer/prepaid retired 2026-08-17 00:00 UTC
        # (provider_lifecycle WAFER_AUGUST_2026_RETIREMENT_AT); the catalog is
        # built against the real clock, so the endpoint no longer exists.
        "deepseek/deepseek-v4-flash-0731-fast@wafer/prepaid",
    ],
)
def test_wafer_manifest_drives_zdr_routing_and_gateway_enforcement(
    endpoint_id: str,
) -> None:
    # Wafer's manifest reports ZDR support for these rows, and a delisted row
    # keeps its report: a Wafer route for either is ZDR, and the gateway
    # requires Wafer-ZDR on it, whether Wafer lists the model today or not.
    zdr_endpoint = ModelEndpoint(
        id=endpoint_id,
        model_id=endpoint_id.partition("@")[0],
        provider="wafer",
        usage_type="Credits",
    )

    assert endpoint_privacy_tier(zdr_endpoint) == PRIVACY_TIER_ZERO_RETENTION
    assert endpoint_zero_data_retention(zdr_endpoint) is True
    assert _gateway_provider_route_payload(zdr_endpoint) == {
        "wafer_zdr_required": True
    }


def _glm_52_as_built(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> tuple[Model, dict[str, ModelEndpoint]]:
    """GLM 5.2 as the catalog builds it from pinned data, whatever the hosts
    list today: the model from OpenRouter's snapshot entry, and each host's
    routes from its manifest row."""
    snapshot = tmp_path / "openrouter_snapshot.json"
    snapshot.write_text(json.dumps({"models": [OPENROUTER_GLM_5_2]}), encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(catalog_ingest, "_INGEST_PATH", snapshot)
        models, _ = catalog_ingest._ingested_models_and_endpoints()
    endpoints: dict[str, ModelEndpoint] = {}
    for provider, row in GLM_5_2_ROUTES:
        endpoints |= build_manifest_rows(monkeypatch, tmp_path / provider, provider, [row])[1]
    return models["z-ai/glm-5.2"], endpoints


def _assert_glm_52_contract(model: Model, endpoints: dict[str, ModelEndpoint]) -> None:
    assert model.provider == "zai"
    # The context window comes from Z.AI's own endpoint, independent of
    # whichever reseller OpenRouter ranks as top_provider at refresh time.
    assert model.context_length == 1_048_576
    assert model.supports_chat
    # Each host that lists the model serves a priced prepaid route on the exact
    # upstream id its own manifest names; Z.AI's BYOK route uses Z.AI's id.
    for provider, row in GLM_5_2_ROUTES:
        for usage in ("prepaid", "byok") if provider == "zai" else ("prepaid",):
            endpoint_id = f"{model.id}@{provider}/{usage}"
            endpoint = endpoints[endpoint_id]
            assert endpoint.upstream_id == row["upstream_id"], endpoint_id
            assert endpoint.prompt_price_microdollars_per_million_tokens > 0, endpoint_id
            assert endpoint.completion_price_microdollars_per_million_tokens > 0, endpoint_id


def test_glm_52_supplements_publish_current_model_across_providers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _assert_glm_52_contract(*_glm_52_as_built(monkeypatch, tmp_path))


@pytest.mark.parametrize("context_length", [131_072, 262_144, 1_000_000])
def test_glm_52_context_contract_rejects_smaller_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, context_length: int
) -> None:
    model, endpoints = _glm_52_as_built(monkeypatch, tmp_path)
    with pytest.raises(AssertionError):
        _assert_glm_52_contract(replace(model, context_length=context_length), endpoints)


def _model_built_from_snapshot_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entry: dict[str, Any],
) -> Model:
    """The model the catalog builds from one pinned OpenRouter snapshot entry."""
    snapshot = tmp_path / "openrouter_snapshot.json"
    snapshot.write_text(json.dumps({"models": [entry]}), encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(catalog_ingest, "_INGEST_PATH", snapshot)
        models, _ = catalog_ingest._ingested_models_and_endpoints()
    return models[entry["id"]]


@pytest.mark.parametrize(
    ("entry", "host"),
    [(OPENROUTER_TENCENT_HY3, "novita"), (OPENROUTER_QWEN_3_5_397B, "parasail")],
    ids=["tencent/hy3", "qwen/qwen3.5-397b-a17b"],
)
def test_a_model_whose_author_has_no_route_advertises_its_first_hosts_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entry: dict[str, Any], host: str,
) -> None:
    """Neither tencent nor qwen has a route mapping of its own
    (catalog_ingest._AUTHOR_TO_PROVIDER_SLUG), so the model's default route is
    the first host OpenRouter lists, DeepInfra here, and the model advertises
    that host's window (#966), not the window of another host that serves it,
    such as Novita or Parasail, whose routes other tests here check."""

    def built_with(slug: str, window: int) -> Model:
        endpoints = [
            {**endpoint, "context_length": window}
            if endpoint["tr_provider_slug"] == slug
            else endpoint
            for endpoint in entry["endpoints"]
        ]
        return _model_built_from_snapshot_entry(
            monkeypatch, tmp_path, {**entry, "endpoints": endpoints}
        )

    model = _model_built_from_snapshot_entry(monkeypatch, tmp_path, entry)
    assert model.provider == "deepinfra"
    assert model.context_length == 262_144
    assert built_with(host, 131_072).context_length == 262_144
    assert built_with("deepinfra", 131_072).context_length == 131_072


def _assert_parasail_route_follows_its_row(model_id: str) -> None:
    """Parasail serves some models under its own deployment ids: each route it
    lists uses that exact id and its published price, marked up."""
    from tests import catalog_vehicles

    row = _listed_row("parasail", model_id)
    if row is None:
        return
    built = catalog_vehicles.registry_endpoints()
    prepaid = built[f"{model_id}@parasail/prepaid"]
    byok = built[f"{model_id}@parasail/byok"]
    assert prepaid.upstream_id == row["upstream_id"]
    assert byok.upstream_id == row["upstream_id"]
    assert prepaid.prompt_price_microdollars_per_million_tokens == _customer_price(
        row["input_token_price_per_m"]
    )
    assert prepaid.completion_price_microdollars_per_million_tokens == _customer_price(
        row["output_token_price_per_m"]
    )


def test_parasail_qwen_397b_uses_working_native_upstream_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Parasail's routes built from its pinned manifest row, whatever Parasail
    # lists today: its own deployment id, at its published $0.50/$3.60 per
    # million plus the 5.5% markup. The model's window is its first host's (see
    # test_a_model_whose_author_has_no_route_advertises_its_first_hosts_window).
    _models, endpoints = build_manifest_rows(
        monkeypatch, tmp_path, "parasail", [PARASAIL_QWEN_3_5_397B]
    )
    prepaid = endpoints["qwen/qwen3.5-397b-a17b@parasail/prepaid"]
    byok = endpoints["qwen/qwen3.5-397b-a17b@parasail/byok"]
    assert prepaid.upstream_id == "parasail-qwen35-397b-a17b"
    assert byok.upstream_id == "parasail-qwen35-397b-a17b"
    assert prepaid.prompt_price_microdollars_per_million_tokens == 527_500
    assert prepaid.completion_price_microdollars_per_million_tokens == 3_798_000


def test_parasail_glm_53_routes_publish_verified_prices() -> None:
    for model_id in ("z-ai/glm-5.3-flash", "z-ai/glm-5.3"):
        _assert_parasail_route_follows_its_row(model_id)


@pytest.mark.parametrize("model_cached", [None, 60_000])
@pytest.mark.parametrize("route_cached", [None, 0, 30_000])
@pytest.mark.parametrize("headline_first", [False, True])
def test_model_shape_cache_read_comes_from_headline_route(
    monkeypatch, model_cached: int | None, route_cached: int | None, headline_first: bool,
) -> None:
    from trusted_router import catalog
    from trusted_router.pricing import _flat_tier

    # The model aggregate and its cheapest serving route can have different
    # cache rates. Publication must use the same route as the headline prompt.
    model = Model(
        "test/cache-headline", "Cache headline", "deepinfra", 4096,
        price_tiers=_flat_tier(300_000, 600_000, prompt_cached=model_cached),
    )
    headline = ModelEndpoint(
        "test/cache-headline@deepinfra/prepaid", model.id, "deepinfra", "Credits",
        prompt_price_microdollars_per_million_tokens=100_000,
        completion_price_microdollars_per_million_tokens=200_000,
        price_tiers=_flat_tier(100_000, 200_000, prompt_cached=route_cached),
    )
    other = replace(
        headline, id="test/cache-headline@novita/prepaid", provider="novita",
        prompt_price_microdollars_per_million_tokens=300_000,
        completion_price_microdollars_per_million_tokens=600_000,
        price_tiers=_flat_tier(300_000, 600_000, prompt_cached=90_000),
    )
    routes = [headline, other] if headline_first else [other, headline]
    monkeypatch.setattr(catalog, "endpoints_for_model", lambda _id, **_kw: routes)

    pricing = model_to_openrouter_shape(model)["pricing"]

    assert Decimal(pricing["prompt"]) == Decimal(100_000) / Decimal(10**12)
    assert Decimal(pricing["completion"]) == Decimal(200_000) / Decimal(10**12)
    if route_cached is None:
        assert "input_cache_read" not in pricing
    else:
        assert Decimal(pricing["input_cache_read"]) == Decimal(route_cached) / Decimal(10**12)


@pytest.mark.parametrize("model_cached", [None, 0, 60_000])
def test_model_shape_without_routes_uses_its_own_cache_rate(monkeypatch, model_cached: int | None) -> None:
    from trusted_router import catalog
    from trusted_router.pricing import _flat_tier

    model = Model(
        "test/cache-no-routes", "Cache without routes", "deepinfra", 4096,
        prompt_price_microdollars_per_million_tokens=300_000,
        completion_price_microdollars_per_million_tokens=600_000,
        price_tiers=_flat_tier(300_000, 600_000, prompt_cached=model_cached),
    )
    monkeypatch.setattr(catalog, "endpoints_for_model", lambda _id, **_kw: [])

    pricing = model_to_openrouter_shape(model)["pricing"]

    assert Decimal(pricing["prompt"]) == Decimal(300_000) / Decimal(10**12)
    assert Decimal(pricing["completion"]) == Decimal(600_000) / Decimal(10**12)
    if model_cached is None:
        assert "input_cache_read" not in pricing
    else:
        assert Decimal(pricing["input_cache_read"]) == Decimal(model_cached) / Decimal(10**12)


# Live provider state. provider-catalog-health.yml reports these hourly; the
# rules above hold whichever of these routes a provider delists.
@pytest.mark.provider_health
@pytest.mark.parametrize(
    "endpoint_id",
    [
        "anthropic/claude-fable-5@anthropic/prepaid",
        *(
            f"moonshotai/{model}@{host}/{usage}"
            for model, host in (
                ("kimi-k2.6", "kimi"),
                ("kimi-k2.7-code", "kimi"),
                ("kimi-k2.7-code-highspeed", "kimi"),
                ("kimi-k3", "kimi"),
                ("kimi-k3", "novita"),
                ("kimi-k3", "gmi"),
                ("kimi-k3.1-pro", "novita"),
            )
            for usage in ("prepaid", "byok")
        ),
        "moonshotai/kimi-k3@phala/prepaid",
        *(
            f"{model_id}@{provider}/{usage}"
            for model_id, provider in (
                ("anthropic/claude-sonnet-4.6", "anthropic"),
                ("openai/gpt-4.1-mini", "openai"),
                # AI Studio retires 2.5 Flash on 2026-12-01 for 3.5 Flash-Lite.
                ("google/gemini-3.5-flash-lite", "google-ai-studio"),
                ("google/gemini-3.6-flash", "google-ai-studio"),
                ("google/gemini-3.8-flash", "google-ai-studio"),
                ("deepseek/deepseek-v4-flash", "deepseek"),
                ("mistralai/mistral-small-2603", "mistral"),
                ("minimax/minimax-m3.1-flash", "novita"),
                ("tencent/hy3", "novita"),
                ("z-ai/glm-5.2", "zai"),
                ("z-ai/glm-5.2", "deepinfra"),
                ("z-ai/glm-5.2", "novita"),
                ("z-ai/glm-5.2", "phala"),
                ("z-ai/glm-5.2", "siliconflow"),
                ("z-ai/glm-5.2", "together"),
                ("z-ai/glm-5.2", "venice"),
                ("z-ai/glm-5.2", "parasail"),
                ("z-ai/glm-5.3", "friendli"),
                ("cerebras/gpt-oss-120b", "cerebras"),
            )
            for usage in ("prepaid", "byok")
        ),
        "z-ai/glm-5@zai/prepaid",
        "deepseek/deepseek-v4-pro@deepseek/prepaid",
        "moonshotai/kimi-k3@wafer/prepaid",
        "deepseek/deepseek-v4-flash-0731-fast@wafer/prepaid",
        "xiaomi/mimo-v2.6-flash@xiaomi/prepaid",
        "xiaomi/mimo-v2.6-pro@xiaomi/prepaid",
    ],
)
def test_the_routes_these_rules_were_written_against_are_still_served(endpoint_id: str) -> None:
    assert_still_served(endpoint_id)


@pytest.mark.provider_health
@pytest.mark.parametrize(
    "model_id",
    [
        ARCHIMEDES_1_0_MODEL_ID,
        DEEPSEEK_V4_PRO_0423_MODEL_ID,
        DEEPSEEK_V4_PRO_0813_MODEL_ID,
        "nvidia/nemotron-3-ultra-550b-a55b",
        "thinkingmachines/inkling-small",
    ],
)
def test_the_models_these_rules_were_written_against_are_still_offered(model_id: str) -> None:
    assert model_id in MODELS, f"{model_id} is no longer offered"


@pytest.mark.provider_health
@pytest.mark.parametrize(
    "provider",
    [
        "anthropic", "openai", "google-ai-studio", "google-vertex", "deepseek", "mistral",
        "kimi", "zai", "tinfoil",
    ],
)
def test_the_major_providers_still_serve_credits(provider: str) -> None:
    assert any(
        endpoint.provider == provider and endpoint.usage_type == "Credits"
        for endpoint in MODEL_ENDPOINTS.values()
    ), f"{provider} serves no Credits route"


@pytest.mark.provider_health
def test_the_combo_badges_still_follow_their_open_and_closed_components() -> None:
    for model_id in _OPEN_WEIGHT_BADGE_IDS:
        # A host's own name for a model leaves with that host's route. Coral
        # Bricks stopped listing Ergo on 2026-12-30.
        if model_id.startswith("coralbricks/") and not assert_still_served(f"{model_id}@coralbricks/prepaid"):
            continue
        assert model_open_weights(MODELS[model_id]), model_id
    for model_id in _CLOSED_WEIGHT_BADGE_IDS:
        assert not model_open_weights(MODELS[model_id]), model_id


@pytest.mark.provider_health
@pytest.mark.parametrize("model_id", _ORCHESTRATION_BACKUP_IDS)
def test_current_orchestration_backups_have_zdr_routes(model_id: str) -> None:
    candidates = chat_route_endpoint_candidates(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "PONG"}],
            "provider": {"min_privacy": "zdr"},
        },
        Settings(environment="test"),
    )

    assert candidates
    assert all(
        endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_ZERO_RETENTION
        for _model, endpoint in candidates
    )


@pytest.mark.provider_health
def test_inkling_windows_stay_within_their_hosts_verified_range() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it. Inkling's hosts advertise different
    # verified windows (256K, 512K and 1M), and each canonical row follows its
    # largest live routed endpoint: at least Liberty 1.0's 256K, and no more
    # than the largest window a host is verified to serve.
    for model_id in ("thinkingmachines/inkling", "thinkingmachines/inkling-small"):
        if model_id in MODELS:
            assert 262_144 <= MODELS[model_id].context_length <= 1_048_576, model_id


@pytest.mark.provider_health
def test_kimi_k3_is_still_served_across_its_hosts() -> None:
    assert MODELS["moonshotai/kimi-k3"].context_length == 1_048_576
    for host in ("kimi", "siliconflow", "baseten", "atlas-cloud", "novita", "nebius", "fireworks"):
        assert_still_served(f"moonshotai/kimi-k3@{host}/prepaid")
    assert_still_served("moonshotai/kimi-k3@gmi/byok")


@pytest.mark.provider_health
def test_inkling_small_is_served_by_every_host_that_still_lists_it() -> None:
    """Tinker retired the first generation on Dec 14, not Inkling Small."""
    from tests.provider_holds import manifest_rows, row_on_reviewed_hold
    from trusted_router.provider_lifecycle import provider_model_retired

    assert provider_model_retired("thinkingmachines", "thinkingmachines/inkling")
    assert not any(e.provider == "thinkingmachines" for e in endpoints_for_model("thinkingmachines/inkling"))
    model_id = "thinkingmachines/inkling-small"
    endpoints = endpoints_for_model(model_id)
    provider_ids = {endpoint.provider for endpoint in endpoints}
    listing_hosts = {
        path.stem
        for path in _PROVIDER_MODELS_DIR.glob("*.json")
        for row in manifest_rows(path.stem)
        if row["id"] == model_id
        and row.get("routable") is not False
        and not row_on_reviewed_hold(path.stem, row)
        and not provider_model_retired(path.stem, model_id, row.get("upstream_id"))
    }

    for kind in ("prepaid", "byok"):
        assert_still_served(f"{model_id}@thinkingmachines/{kind}")
    assert listing_hosts <= provider_ids, listing_hosts - provider_ids


@pytest.mark.provider_health
def test_venice_still_serves_its_private_and_anonymized_lineup() -> None:
    # Keep the privacy contract for the historical rows above. The separate
    # delisting check covers their absence and any later re-admission.
    delisted = {
        "qwen/qwen3-235b-a22b-thinking-2507",
        "z-ai/glm-5",
        "z-ai/glm-5.1",
        # Gone from Venice's own /models list on December 19, 2026.
        "z-ai/glm-5-turbo",
    }
    for model_id in sorted((_VENICE_PRIVATE_MODELS | _VENICE_ANONYMIZED_MODELS) - delisted):
        assert_provider_still_serves(model_id, "venice")


@pytest.mark.provider_health
def test_the_privacy_pools_still_draw_on_their_named_providers() -> None:
    zdr_endpoints = chat_route_endpoint_candidates(
        {"model": ZDR_MODEL_ID},
        Settings(environment="test"),
    )
    e2e_endpoints = chat_route_endpoint_candidates(
        {"model": E2E_MODEL_ID},
        Settings(environment="test"),
    )

    assert {"google-vertex", "openai"} <= {endpoint.provider for _model, endpoint in zdr_endpoints}
    assert e2e_endpoints[0][1].provider == "tinfoil"
    assert "chutes" in {endpoint.provider for _model, endpoint in e2e_endpoints}
