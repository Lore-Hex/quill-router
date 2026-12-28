from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts.pricing.providers import tinfoil
from tests.pinned_manifests import (
    TINFOIL_DEEPSEEK_V4_1_FLASH,
    TINFOIL_GLM_5_3,
    TINFOIL_GLM_5_3_FLASH,
    TINFOIL_KIMI_K3,
    serve_manifest_rows,
)
from tests.provider_holds import assert_still_served
from trusted_router import provider_lifecycle
from trusted_router.catalog import MODEL_ENDPOINTS, PROVIDERS


def test_tinfoil_fetch_ingests_glm_52_cached_input_price(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(
        provider_lifecycle,
        "_utc_now",
        lambda: datetime(2026, 9, 9, 23, 59, 59, tzinfo=UTC),
    )
    payload = {
        "data": [
            {
                "id": "glm-5-2",
                "pricing": {
                    "inputTokenPricePer1M": 1.5,
                    "cachedInputTokenPricePer1M": 0.375,
                    "outputTokenPricePer1M": 5.25,
                },
            },
            {
                "id": "gemma4-31b",
                "pricing": {
                    "inputTokenPricePer1M": 0.4,
                    "outputTokenPricePer1M": 1.0,
                },
            },
        ]
    }
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _url: payload)

    result = tinfoil.fetch()
    glm = result.prices["z-ai/glm-5.2"]
    gemma = result.prices["google/gemma-4-31b-it"]

    assert glm.prompt_micro_per_m == 1_500_000
    assert glm.completion_micro_per_m == 5_250_000
    assert glm.tiers[0].prompt_cached_micro_per_m == 375_000
    assert gemma.tiers[0].prompt_cached_micro_per_m is None


def test_tinfoil_fetch_discovers_glm_53_variants(monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    # Tinfoil stopped listing glm-5-3-flash; its route retires on 2026-11-06
    # 19:00 UTC, so the feed is read just before the cutover.
    monkeypatch.setattr(
        provider_lifecycle, "_utc_now",
        lambda: provider_lifecycle.NOVEMBER_6_DELISTED_RETIREMENT_AT - timedelta(seconds=1),
    )
    manifest_path = tmp_path / "tinfoil.json"
    manifest_path.write_text(
        json.dumps({"provider": "tinfoil", "models": []}),
        encoding="utf-8",
    )
    payload = {
        "data": [
            {
                "id": "glm-5-3",
                "name": "GLM-5.3",
                "type": "chat",
                "context_window": 1_048_576,
                "endpoints": ["/v1/chat/completions", "/v1/responses"],
                "reasoning": True,
                "tool_calling": True,
                "multimodal": False,
                "pricing": {
                    "inputTokenPricePer1M": 1.8,
                    "cachedInputTokenPricePer1M": 0.45,
                    "outputTokenPricePer1M": 5.75,
                },
            },
            {
                "id": "glm-5-3-flash",
                "name": "GLM-5.3 Flash",
                "type": "chat",
                "context_window": 1_048_576,
                "endpoints": ["/v1/chat/completions", "/v1/responses"],
                "reasoning": True,
                "tool_calling": True,
                "multimodal": True,
                "pricing": {
                    "inputTokenPricePer1M": 0.4,
                    "cachedInputTokenPricePer1M": 0.1,
                    "outputTokenPricePer1M": 1.25,
                },
            },
        ]
    }
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _url: payload)
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", manifest_path)

    result = tinfoil.fetch()

    glm = result.prices["z-ai/glm-5.3"]
    flash = result.prices["z-ai/glm-5.3-flash"]
    assert (glm.prompt_micro_per_m, glm.completion_micro_per_m) == (1_800_000, 5_750_000)
    assert glm.tiers[0].prompt_cached_micro_per_m == 450_000
    assert (flash.prompt_micro_per_m, flash.completion_micro_per_m) == (400_000, 1_250_000)
    assert flash.tiers[0].prompt_cached_micro_per_m == 100_000
    assert tinfoil.UPSTREAM_ID_MAP["z-ai/glm-5.3"] == "glm-5-3"
    assert tinfoil.UPSTREAM_ID_MAP["z-ai/glm-5.3-flash"] == "glm-5-3-flash"
    glm_row = tinfoil._DISCOVERED_MANIFEST_ROWS["z-ai/glm-5.3"]
    flash_row = tinfoil._DISCOVERED_MANIFEST_ROWS["z-ai/glm-5.3-flash"]
    assert glm_row["context_length"] == 1_048_576
    assert glm_row["features"] == ["reasoning", "function-calling"]
    assert glm_row["endpoints"] == ["chat/completions", "responses"]
    assert glm_row["input_modalities"] == ["text"]
    assert flash_row["input_modalities"] == ["text", "image"]


def test_tinfoil_safely_auto_discovers_future_glm_versions(
    monkeypatch,  # noqa: ANN001
    tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "tinfoil.json"
    manifest_path.write_text(
        json.dumps({"provider": "tinfoil", "models": []}),
        encoding="utf-8",
    )
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(
        tinfoil,
        "fetch_json",
        lambda _url: {
            "data": [
                {
                    "id": "glm-5-4-flash",
                    "name": "GLM-5.4 Flash",
                    "type": "chat",
                    "context_window": 1_048_576,
                    "endpoints": ["/v1/chat/completions"],
                    "pricing": {
                        "inputTokenPricePer1M": 0.5,
                        "outputTokenPricePer1M": 1.5,
                    },
                }
            ]
        },
    )

    result = tinfoil.fetch()

    assert "z-ai/glm-5.4-flash" in result.prices
    assert tinfoil.UPSTREAM_ID_MAP["z-ai/glm-5.4-flash"] == "glm-5-4-flash"
    assert "z-ai/glm-5.4-flash" in tinfoil._DISCOVERED_MANIFEST_ROWS


def test_tinfoil_review_gates_unknown_ids_and_deployment_suffixes(
    monkeypatch,  # noqa: ANN001
    tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "tinfoil.json"
    manifest_path.write_text(
        json.dumps({"provider": "tinfoil", "models": []}),
        encoding="utf-8",
    )
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(
        tinfoil,
        "fetch_json",
        lambda _url: {
            "data": [
                {
                    "id": native_id,
                    "type": "chat",
                    "endpoints": ["/v1/chat/completions"],
                    "pricing": {
                        "inputTokenPricePer1M": 0.5,
                        "outputTokenPricePer1M": 1.5,
                    },
                }
                for native_id in ("glm-5-4-fp8", "glm-5-4-0930", "unknown-model")
            ]
        },
    )

    result = tinfoil.fetch()

    assert not result.prices
    assert not tinfoil._DISCOVERED_MANIFEST_ROWS
    assert {note for note in result.notes if note.startswith("unmapped native id:")} == {
        "unmapped native id: glm-5-4-fp8",
        "unmapped native id: glm-5-4-0930",
        "unmapped native id: unknown-model",
    }


def test_tinfoil_fetch_discovers_deepseek_v41_flash(monkeypatch) -> None:  # noqa: ANN001
    payload = {
        "data": [
            {
                "id": "deepseek-v4-1-flash",
                "pricing": {
                    "inputTokenPricePer1M": 0.2,
                    "cachedInputTokenPricePer1M": 0.02,
                    "outputTokenPricePer1M": 0.4,
                },
            },
            {
                "id": "glm-5-2",
                "pricing": {
                    "inputTokenPricePer1M": 1.5,
                    "outputTokenPricePer1M": 5.25,
                },
            },
            {
                "id": "gemma4-31b",
                "pricing": {
                    "inputTokenPricePer1M": 0.4,
                    "outputTokenPricePer1M": 1.0,
                },
            },
        ]
    }
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _url: payload)

    result = tinfoil.fetch()
    deepseek = result.prices["deepseek/deepseek-v4.1-flash"]

    assert tinfoil.UPSTREAM_ID_MAP["deepseek/deepseek-v4.1-flash"] == "deepseek-v4-1-flash"
    assert deepseek.prompt_micro_per_m == 200_000
    assert deepseek.completion_micro_per_m == 400_000
    assert deepseek.tiers[0].prompt_cached_micro_per_m == 20_000
    assert not any("deepseek/deepseek-v4.1-flash" in note for note in result.notes)


def test_tinfoil_manifest_writer_publishes_discovered_chat_metadata(
    monkeypatch,  # noqa: ANN001
    tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "tinfoil.json"
    manifest_path.write_text(
        json.dumps({"provider": "tinfoil", "models": []}),
        encoding="utf-8",
    )
    payload = {
        "data": [
            {
                "id": "deepseek-v4-1-flash",
                "name": "DeepSeek V4.1 Flash",
                "type": "chat",
                "context_window": 1_048_576,
                "endpoints": ["/v1/chat/completions", "/v1/responses"],
                "reasoning": True,
                "tool_calling": True,
                "multimodal": False,
                "pricing": {
                    "inputTokenPricePer1M": "0.20",
                    "cachedInputTokenPricePer1M": "0.02",
                    "outputTokenPricePer1M": "0.40",
                },
            }
        ]
    }
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _url: payload)
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", manifest_path)

    result = tinfoil.fetch()
    notes = tinfoil.write_provider_manifest(result)
    written = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert notes == ["tinfoil: refreshed provider_models/tinfoil.json (1 priced rows, appended 1)"]
    assert written["model_count"] == 1
    assert written["price_scale"] == "microdollars_per_million"
    assert written["models"] == [
        {
            "display_name": "DeepSeek V4.1 Flash",
            "title": "deepseek/deepseek-v4.1-flash",
            "model_type": "chat",
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "endpoints": ["chat/completions", "responses"],
            "status": 1,
            "id": "deepseek/deepseek-v4.1-flash",
            "upstream_id": "deepseek-v4-1-flash",
            "features": ["reasoning", "function-calling"],
            "context_length": 1_048_576,
            "input_token_price_per_m": 200_000,
            "output_token_price_per_m": 400_000,
            "cached_input_token_price_per_m": 20_000,
        }
    ]


def test_tinfoil_maps_only_stock_inkling_small(monkeypatch) -> None:  # noqa: ANN001
    row = {
        "id": "inkling-2-small", "type": "chat", "context_window": 524288,
        "endpoints": ["/v1/chat/completions"], "multimodal": True,
        "tool_calling": True, "reasoning": True,
        "pricing": {"inputTokenPricePer1M": "0.30", "cachedInputTokenPricePer1M": "0.03",
                    "outputTokenPricePer1M": "1.00", "requestPrice": 0},
    }
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [
        row, {**row, "id": "inkling-2-mini"}, {**row, "id": "inkling-2-small-uncensored"},
    ]})
    key = "thinkingmachines/inkling-2-small"
    result = tinfoil.fetch()
    price = result.prices[key].tiers[0]
    assert (price.prompt_micro_per_m, price.prompt_cached_micro_per_m,
            price.completion_micro_per_m) == (300_000, 30_000, 1_000_000)
    assert [k for k in result.prices if "inkling" in k] == [key]
    assert tinfoil._DISCOVERED_MANIFEST_ROWS[key]["upstream_id"] == "inkling-2-small"


def test_tinfoil_maps_kimi_k31_pro_replacement(monkeypatch) -> None:  # noqa: ANN001
    # Refresh run 42864346256 logged "unmapped native id: kimi-k3-1-pro", so the
    # announced replacement for Tinfoil's retiring kimi-k3 was never published.
    payload = {
        "data": [
            {
                "id": "kimi-k3-1-pro",
                "name": "Kimi K3.1 Pro",
                "type": "chat",
                "context_window": 262_144,
                "endpoints": ["/v1/chat/completions", "/v1/responses"],
                "experimental": True,
                "reasoning": True,
                "tool_calling": True,
                "multimodal": True,
                "pricing": {
                    "inputTokenPricePer1M": 4,
                    "cachedInputTokenPricePer1M": 0.4,
                    "outputTokenPricePer1M": 20,
                    "requestPrice": 0,
                },
            }
        ]
    }
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _url: payload)

    result = tinfoil.fetch()
    kimi = result.prices["moonshotai/kimi-k3.1-pro"]

    assert not any("kimi-k3-1-pro" in note for note in result.notes)
    assert tinfoil.UPSTREAM_ID_MAP["moonshotai/kimi-k3.1-pro"] == "kimi-k3-1-pro"
    assert (kimi.prompt_micro_per_m, kimi.completion_micro_per_m) == (4_000_000, 20_000_000)
    assert kimi.tiers[0].prompt_cached_micro_per_m == 400_000
    row = tinfoil._DISCOVERED_MANIFEST_ROWS["moonshotai/kimi-k3.1-pro"]
    assert row["upstream_id"] == "kimi-k3-1-pro"
    assert row["endpoints"] == ["chat/completions", "responses"]
    assert row["input_modalities"] == ["text", "image"]
    # The retirement entry names this model as kimi-k3's replacement.
    [retirement] = [
        entry for entry in provider_lifecycle._RETIREMENTS
        if entry.provider == "tinfoil" and "moonshotai/kimi-k3" in entry.model_ids
    ]
    assert retirement.replacement_model_ids == ("moonshotai/kimi-k3.1-pro",)


# The route tests below build Tinfoil's routes from its manifest rows pinned in
# tests/pinned_manifests.py: how a row is priced holds whatever Tinfoil lists
# today. That it still lists them is a provider_health check.
@pytest.mark.provider_health
# kimi-k3 retired on 2026-11-12; Tinfoil serves its replacement, kimi-k3.1-pro
# (test_tinfoil_maps_kimi_k31_pro_replacement).
@pytest.mark.parametrize("model_id", ["deepseek/deepseek-v4.1-flash", "moonshotai/kimi-k3.1-pro"])
def test_tinfoil_still_serves_its_confidential_route(model_id: str) -> None:
    assert_still_served(f"{model_id}@tinfoil/prepaid")


def test_tinfoil_deepseek_route_is_confidential_and_uses_live_prices(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "tinfoil", [TINFOIL_DEEPSEEK_V4_1_FLASH])
    endpoint = MODEL_ENDPOINTS["deepseek/deepseek-v4.1-flash@tinfoil/prepaid"]
    provider = PROVIDERS["tinfoil"]

    assert endpoint.upstream_id == "deepseek-v4-1-flash"
    # Accepted against Tinfoil's authoritative /v1/models feed on
    # 2026-09-15: $0.65 input, $0.13 cached input, and $1.45 output.
    # Customer prices below include TrustedRouter's 5.5% markup.
    assert endpoint.prompt_price_microdollars_per_million_tokens == 685_750
    assert endpoint.completion_price_microdollars_per_million_tokens == 1_529_750
    assert endpoint.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == 137_150
    assert provider.provider_zero_data_retention is True
    assert provider.provider_confidential_compute is True
    assert provider.provider_e2ee is True


def test_tinfoil_kimi_k3_route_is_confidential_and_uses_live_capabilities(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Tinfoil retires kimi-k3 on 2026-11-12; the route is checked before it.
    monkeypatch.setattr(
        provider_lifecycle, "_utc_now",
        lambda: provider_lifecycle.TINFOIL_KIMI_K3_RETIREMENT_AT - timedelta(seconds=1),
    )
    serve_manifest_rows(monkeypatch, tmp_path, "tinfoil", [TINFOIL_KIMI_K3])
    endpoint = MODEL_ENDPOINTS[f"{TINFOIL_KIMI_K3['id']}@tinfoil/prepaid"]
    provider = PROVIDERS["tinfoil"]

    assert endpoint.upstream_id == "kimi-k3"
    assert endpoint.prompt_price_microdollars_per_million_tokens == 4_220_000
    assert endpoint.completion_price_microdollars_per_million_tokens == 21_100_000
    assert endpoint.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == 844_000
    assert provider.provider_zero_data_retention is True
    assert provider.provider_confidential_compute is True
    assert provider.provider_e2ee is True


def test_tinfoil_glm53_routes_use_live_prices_and_capabilities(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Tinfoil stopped listing glm-5-3-flash; its route retires on 2026-11-06
    # 19:00 UTC, so the reviewed route is checked just before the cutover.
    monkeypatch.setattr(
        provider_lifecycle, "_utc_now",
        lambda: provider_lifecycle.NOVEMBER_6_DELISTED_RETIREMENT_AT - timedelta(seconds=1),
    )
    serve_manifest_rows(
        monkeypatch, tmp_path, "tinfoil", [TINFOIL_GLM_5_3, TINFOIL_GLM_5_3_FLASH]
    )
    glm = MODEL_ENDPOINTS["z-ai/glm-5.3@tinfoil/prepaid"]
    flash = MODEL_ENDPOINTS[f"{TINFOIL_GLM_5_3_FLASH['id']}@tinfoil/prepaid"]
    provider = PROVIDERS["tinfoil"]

    assert glm.upstream_id == "glm-5-3"
    assert glm.prompt_price_microdollars_per_million_tokens == 1_899_000
    assert glm.completion_price_microdollars_per_million_tokens == 6_066_250
    assert glm.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == 474_750
    assert flash.upstream_id == "glm-5-3-flash"
    assert flash.prompt_price_microdollars_per_million_tokens == 422_000
    assert flash.completion_price_microdollars_per_million_tokens == 1_318_750
    assert flash.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == 105_500
    assert provider.provider_zero_data_retention is True
    assert provider.provider_confidential_compute is True
    assert provider.provider_e2ee is True


@pytest.mark.provider_health
def test_tinfoil_lists_glm53_with_its_window_and_modalities() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it. Global model limits and modalities
    # are a union across providers, not Tinfoil's contract: Baseten's GLM 5.3
    # also accepts images (live-verified 2026-09-14). Tinfoil's contract is its
    # manifest rows; discovery writes them from its feed as
    # test_tinfoil_fetch_discovers_glm_53_variants checks on a fixture feed.
    rows = {
        row["id"]: row
        for row in json.loads(tinfoil.MANIFEST_PATH.read_text(encoding="utf-8"))["models"]
    }
    assert rows["z-ai/glm-5.3"]["context_length"] == 1_048_576
    assert rows["z-ai/glm-5.3"]["input_modalities"] == ["text"]
    assert rows["z-ai/glm-5.3-flash"]["context_length"] == 1_048_576
    assert rows["z-ai/glm-5.3-flash"]["input_modalities"] == ["text", "image"]
