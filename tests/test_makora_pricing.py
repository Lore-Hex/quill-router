from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.pricing import refresh
from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.parsers import makora as makora_parser
from scripts.pricing.providers import makora
from trusted_router import refreshed_data


@pytest.mark.parametrize("existing_chat_row", [False, True])
@pytest.mark.parametrize("model_id,native_id", [
    ("cloudflare/clef-flash", "Cloudflare/clef-flash"),
    ("perplexity-ai/pplx-decider-v1.2", "perplexity-ai/pplx-decider-v1.2"),
])
def test_makora_non_chat_models_remain_discovery_only_through_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_chat_row: bool,
    model_id: str, native_id: str,
) -> None:
    from trusted_router import catalog_ingest

    manifest = tmp_path / "makora.json"
    old_row = {
        "id": model_id, "upstream_id": native_id,
        "model_type": "chat", "endpoints": ["chat/completions"],
        "routable": True,
        "input_token_price_per_m": 18_000, "output_token_price_per_m": 0,
    }
    chat_ids = {"moonshotai/kimi-k3", "qwen/qwen4-next"}
    old_rows = [{**old_row, "id": model, "upstream_id": model} for model in sorted(chat_ids)]
    if existing_chat_row:
        old_rows.append(old_row)
    manifest.write_text(json.dumps({"models": old_rows}))
    monkeypatch.setattr(makora, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(makora, "EXPECTED_MODELS", ["moonshotai/kimi-k3"])
    monkeypatch.setattr(makora, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setenv("MAKORA_API_KEY", "test-key")
    monkeypatch.setattr(makora, "fetch_json", lambda *_args, **_kwargs: {
        "data": [
            {"id": native_id, "input_modalities": ["text", "image"],
             "pricing": {"prompt": "0.000000018", "completion": "0"}},
            {"id": "moonshotai/Kimi-K3",
             "pricing": {"prompt": "0.00000255", "completion": "0.00001275"}},
            {"id": "qwen/qwen4-next",
             "pricing": {"prompt": "0.0000005", "completion": "0.0000015"}},
        ],
    })

    result = makora.fetch()
    makora.write_provider_manifest(result)
    rows = {row["id"]: row for row in json.loads(manifest.read_text())["models"]}
    assert rows[model_id]["routable"] is False
    assert rows[model_id]["routable_reason"] == "unsupported-chat-endpoint"
    assert rows[model_id]["model_type"] == "discovery"
    assert rows[model_id]["endpoints"] == []
    assert rows[model_id]["input_token_price_per_m"] == 18_000
    assert rows["moonshotai/kimi-k3"].get("routable", True) is True

    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    assert model_id not in models
    assert {endpoint.model_id for endpoint in endpoints.values()} == chat_ids


@pytest.mark.parametrize("model_id", [
    "cloudflare/clef-flash", "perplexity-ai/pplx-decider-v1.2",
])
def test_makora_non_chat_contract_blocks_stale_catalog_and_native_alias(model_id: str) -> None:
    from trusted_router.provider_contracts import provider_model_operator_held

    assert provider_model_operator_held("makora", model_id)
    assert provider_model_operator_held("makora", "another/canonical-name", model_id)
    assert not provider_model_operator_held("another-provider", model_id)
    assert not provider_model_operator_held("makora", "moonshotai/kimi-k3")


@pytest.mark.live_catalog
@pytest.mark.catalog_as_built
def test_makora_decider_is_not_published_as_chat() -> None:
    from trusted_router.catalog import MODEL_ENDPOINTS

    model_id = "perplexity-ai/pplx-decider-v1.2"
    rows = {row["id"]: row for row in json.loads(makora.MANIFEST_PATH.read_text())["models"]}
    assert rows[model_id]["routable"] is False
    assert rows[model_id]["model_type"] == "discovery"
    assert rows[model_id]["endpoints"] == []
    assert not [endpoint for endpoint in MODEL_ENDPOINTS.values()
                if endpoint.provider == "makora" and endpoint.upstream_id == model_id]

MAKORA_LINEUP_HTML = """
The lineup
## The Latest Models. Competitive Pricing

GLM-5.2
z.AI
Input $1.35/M tokens
Output $3.99/M tokens
Cache Read $0.24/M tokens
[Try Now](https://app.makora.com/)

Kimi-K2.7-Code
moonshot ai
Input $0.76/M tokens
Output $3.7749/M tokens
Cache $0.5757/M tokens
[Try Now](https://app.makora.com/)

DeepSeek-V4-Pro
Input $1.3180/M tokens
Output $2.6361/M tokens
Cache $0.9885/M tokens
[Try Now](https://app.makora.com/)

Qwen3.6-27B-NVFP4
Input $0.4671/M tokens
Output $3.4592/M tokens
Cache $0.3503/M tokens
[Try Now](https://app.makora.com/)

Llama-3.3-70B-Instruct
Input $0.18/M tokens
Output $0.40/M tokens
Cache $0.15/M tokens
[Try Now](https://app.makora.com/)

DeepSeek V4 Flash
deepseek
Input $0.1134/M tokens
Output $0.2791/M tokens
Cache $0.0851/M tokens
[Try Now](https://app.makora.com/)

Qwen3.6-35B-A3B
alibaba
Input $0.1720/M tokens
Output $1.2002/M tokens
Cache $0.1290/M tokens
[Try Now](https://app.makora.com/)
"""


def test_makora_fetches_authenticated_model_pricing_api() -> None:
    assert makora.MODELS_URL == "https://inference.makora.com/v1/models"


def test_makora_required_models_follow_august_2026_lineup() -> None:
    assert "deepseek/deepseek-v4-pro" in makora.RETIRED_MODELS
    assert "deepseek/deepseek-v4-pro" not in makora.EXPECTED_MODELS
    assert "moonshotai/kimi-k3" in makora.EXPECTED_MODELS


def test_makora_live_api_discovers_and_prices_new_models_without_parser_changes(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest = tmp_path / "makora.json"
    manifest.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": "z-ai/glm-5.2",
                        "upstream_id": "zai-org/GLM-5.2-FP8",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(makora, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(makora, "EXPECTED_MODELS", ["z-ai/glm-5.2"])
    monkeypatch.setenv("MAKORA_API_KEY", "test-key")
    monkeypatch.setattr(
        makora,
        "fetch_json",
        lambda *_args, **_kwargs: {
            "data": [
                {
                    "id": "zai-org/GLM-5.2-FP8",
                    "context_length": 1_000_000,
                    "pricing": {
                        "prompt": "0.000001",
                        "completion": "0.000002",
                    },
                },
                {
                    "id": "qwen/Qwen4-Next",
                    "context_length": 1_000_000,
                    "input_modalities": ["text", "image"],
                    "pricing": {
                        "prompt": "0.0000005",
                        "completion": "0.0000015",
                        "input_cache_read": "0.0000001",
                    },
                },
            ]
        },
    )

    result = makora.fetch()

    assert set(result.prices) == {"z-ai/glm-5.2", "qwen/qwen4-next"}
    assert result.prices["qwen/qwen4-next"] == ModelPrice(
        500_000,
        1_500_000,
        prompt_cached_micro_per_m=100_000,
    )
    assert makora._DISCOVERED_MANIFEST_ROWS["qwen/qwen4-next"][  # noqa: SLF001
        "input_modalities"
    ] == ["text", "image"]


def test_makora_live_api_keeps_retired_v4_pro_disabled_and_accepts_launch_updates(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest = tmp_path / "makora.json"
    manifest.write_text('{"models": []}', encoding="utf-8")
    monkeypatch.setattr(makora, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(
        makora,
        "EXPECTED_MODELS",
        [
            "deepseek/deepseek-v4-flash-0731",
            "moonshotai/kimi-k3",
        ],
    )
    monkeypatch.setenv("MAKORA_API_KEY", "test-key")
    monkeypatch.setattr(
        makora,
        "fetch_json",
        lambda *_args, **_kwargs: {
            "data": [
                {
                    "id": "deepseek-ai/DeepSeek-V4-Pro",
                    "pricing": {
                        "prompt": "0.00000139",
                        "completion": "0.00000279",
                    },
                },
                {
                    "id": "deepseek-ai/DeepSeek-V4-Flash-0731",
                    "pricing": {
                        "prompt": "0.00000009",
                        "completion": "0.000000195",
                    },
                },
                {
                    "id": "moonshotai/Kimi-K3",
                    "pricing": {
                        "prompt": "0.00000255",
                        "completion": "0.00001275",
                        "input_cache_read": "0.000000255",
                    },
                },
            ]
        },
    )

    result = makora.fetch()

    assert "deepseek/deepseek-v4-pro" not in result.prices
    assert "deepseek/deepseek-v4-pro" not in makora._DISCOVERED_MANIFEST_ROWS  # noqa: SLF001
    assert result.prices["deepseek/deepseek-v4-flash-0731"] == ModelPrice(
        90_000,
        195_000,
    )
    assert result.prices["moonshotai/kimi-k3"] == ModelPrice(
        2_550_000,
        12_750_000,
        prompt_cached_micro_per_m=255_000,
    )


def test_makora_parser_extracts_public_lineup_prices() -> None:
    prices = makora_parser.parse(MAKORA_LINEUP_HTML)

    assert prices["deepseek/deepseek-v4-flash"] == {
        "prompt_micro_per_m": 113_400,
        "completion_micro_per_m": 279_100,
        "prompt_cached_micro_per_m": 85_100,
    }
    assert prices["deepseek/deepseek-v4-pro"] == {
        "prompt_micro_per_m": 1_318_000,
        "completion_micro_per_m": 2_636_100,
        "prompt_cached_micro_per_m": 988_500,
    }
    assert prices["z-ai/glm-5.2"] == {
        "prompt_micro_per_m": 1_350_000,
        "completion_micro_per_m": 3_990_000,
        "prompt_cached_micro_per_m": 240_000,
    }
    assert prices["z-ai/glm-5.2-nvfp4"] == prices["z-ai/glm-5.2"]
    assert prices["moonshotai/kimi-k2.7-code"] == {
        "prompt_micro_per_m": 760_000,
        "completion_micro_per_m": 3_774_900,
        "prompt_cached_micro_per_m": 575_700,
    }
    assert prices["meta-llama/llama-3.3-70b-instruct"] == {
        "prompt_micro_per_m": 180_000,
        "completion_micro_per_m": 400_000,
        "prompt_cached_micro_per_m": 150_000,
    }
    assert (
        prices["amd/llama-3.3-70b-instruct-fp8-kv"] == prices["meta-llama/llama-3.3-70b-instruct"]
    )
    assert prices["qwen/qwen3.6-35b-a3b"] == {
        "prompt_micro_per_m": 172_000,
        "completion_micro_per_m": 1_200_200,
        "prompt_cached_micro_per_m": 129_000,
    }


def test_makora_provider_updates_supplemental_manifest(tmp_path: Path, monkeypatch) -> None:
    manifest_path = tmp_path / "makora.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "makora",
                "source": "https://inference.makora.com/v1/models",
                "generated_at": "2026-01-01T00:00:00Z",
                "model_count": 3,
                "models": [
                    {
                        "id": "deepseek/deepseek-v4-flash",
                        "upstream_id": "deepseek-ai/DeepSeek-V4-Flash",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "endpoints": ["chat/completions"],
                    },
                    {
                        "id": "google/gemma-4-26b-a4b-it",
                        "upstream_id": "google/gemma-4-26B-A4B",
                        "input_token_price_per_m": 60_000,
                        "output_token_price_per_m": 330_000,
                        "endpoints": ["chat/completions"],
                    },
                    {
                        "id": "z-ai/glm-5.2",
                        "upstream_id": "zai-org/GLM-5.2-FP8",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "endpoints": ["chat/completions"],
                    },
                    {
                        "id": "z-ai/glm-5.2-nvfp4",
                        "upstream_id": "zai-org/GLM-5.2-NVFP4",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "endpoints": ["chat/completions"],
                    },
                    {
                        "id": "moonshotai/kimi-k2.7-code",
                        "upstream_id": "moonshotai/Kimi-K2.7-Code",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "endpoints": ["chat/completions"],
                    },
                    {
                        "id": "deepseek/deepseek-v4-pro",
                        "upstream_id": "deepseek-ai/DeepSeek-V4-Pro",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "endpoints": ["chat/completions"],
                    },
                    {
                        "id": "meta-llama/llama-3.3-70b-instruct",
                        "upstream_id": "meta-llama/Llama-3.3-70B-Instruct",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "endpoints": ["chat/completions"],
                    },
                    {
                        "id": "qwen/qwen3.6-27b",
                        "upstream_id": "unsloth/Qwen3.6-27B-NVFP4",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "endpoints": ["chat/completions"],
                    },
                    {
                        "id": "qwen/qwen3.6-35b-a3b",
                        "upstream_id": "unsloth/Qwen3.6-35B-A3B-NVFP4",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "endpoints": ["chat/completions"],
                    },
                    {
                        "id": "amd/llama-3.3-70b-instruct-fp8-kv",
                        "upstream_id": "amd/Llama-3.3-70B-Instruct-FP8-KV",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "endpoints": ["chat/completions"],
                    },
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(makora, "MANIFEST_PATH", manifest_path)
    manifest_rows = json.loads(manifest_path.read_text(encoding="utf-8"))["models"]
    monkeypatch.setattr(
        makora,
        "_DISCOVERED_MANIFEST_ROWS",
        {row["id"]: dict(row) for row in manifest_rows},
    )

    parsed = makora_parser.parse(MAKORA_LINEUP_HTML)
    notes = makora.write_provider_manifest(
        ProviderPricingResult(
            slug="makora",
            prices={
                model_id: ModelPrice(
                    row["prompt_micro_per_m"],
                    row["completion_micro_per_m"],
                    prompt_cached_micro_per_m=row.get("prompt_cached_micro_per_m"),
                )
                for model_id, row in parsed.items()
            },
            source="deterministic",
            fetched_url=makora.URL,
        )
    )

    assert notes == [
        "makora: refreshed provider_models/makora.json (9 priced rows, tombstoned 2 unavailable)"
    ]
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_id = {row["id"]: row for row in raw["models"]}
    assert by_id["deepseek/deepseek-v4-flash"]["input_token_price_per_m"] == 113_400
    assert by_id["deepseek/deepseek-v4-flash"]["output_token_price_per_m"] == 279_100
    assert by_id["deepseek/deepseek-v4-flash"]["cached_input_token_price_per_m"] == 85_100
    assert by_id["z-ai/glm-5.2"]["input_token_price_per_m"] == 1_350_000
    # Missing current prices must not reuse stale prices, even on held routes.
    assert "input_token_price_per_m" not in by_id["google/gemma-4-26b-a4b-it"]
    for model_id in ("deepseek/deepseek-v4-flash", "google/gemma-4-26b-a4b-it"):
        assert by_id[model_id]["routable"] is False
        assert by_id[model_id]["routable_reason"] == "provider-billing-unavailable"
    assert by_id["z-ai/glm-5.2"].get("routable") is not False
    assert raw["generated_at"] != "2026-01-01T00:00:00Z"


def test_makora_manifest_writer_allows_normal_upstream_retirement(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    current = "z-ai/glm-5.2"
    retired = "qwen/qwen3.6-27b"
    manifest_path = tmp_path / "makora.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "makora",
                "models": [
                    {
                        "id": current,
                        "upstream_id": "zai-org/GLM-5.2-FP8",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                    },
                    {
                        "id": retired,
                        "upstream_id": "unsloth/Qwen3.6-27B-NVFP4",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(makora, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(makora, "EXPECTED_MODELS", [current, retired])
    monkeypatch.setattr(
        makora,
        "_DISCOVERED_MANIFEST_ROWS",
        {
            current: {
                "id": current,
                "upstream_id": "zai-org/GLM-5.2-FP8",
                "status": 1,
            }
        },
    )

    notes = makora.write_provider_manifest(
        ProviderPricingResult(
            slug="makora",
            prices={
                current: ModelPrice(
                    prompt_micro_per_m=1_000_000,
                    completion_micro_per_m=2_000_000,
                )
            },
            source="api",
            fetched_url=makora.MODELS_URL,
        )
    )

    assert notes == ["makora: refreshed provider_models/makora.json (1 priced rows)"]
    rows = json.loads(manifest_path.read_text(encoding="utf-8"))["models"]
    by_id = {row["id"]: row for row in rows}
    assert by_id[current]["input_token_price_per_m"] == 1_000_000
    assert retired in by_id


def test_provider_model_manifests_have_hourly_refresh_path() -> None:
    legacy_manual: set[str] = set()
    manifest_slugs = {
        path.stem for path in refreshed_data.PROVIDER_MODELS.glob("*.json")
    }
    provider_modules = {path.stem for path in Path("scripts/pricing/providers").glob("*.py")} - {
        "__init__"
    }
    aliased_manifest_slugs = {
        alias for aliases in refresh._PRICING_RESULT_PROVIDER_ALIASES.values() for alias in aliases
    }
    hourly = set(refresh.PROVIDER_SLUGS)

    # A retired provider keeps no refresh module.
    missing_modules = sorted(
        manifest_slugs - provider_modules - aliased_manifest_slugs - legacy_manual
        - refresh.RETIRED_PROVIDER_SLUGS
    )
    missing_hourly = sorted(
        (manifest_slugs & provider_modules) - hourly - refresh.RETIRED_PROVIDER_SLUGS
    )

    assert not missing_modules
    assert not missing_hourly
