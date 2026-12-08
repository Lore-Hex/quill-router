from __future__ import annotations

import pytest

from scripts.pricing.deepinfra_native import RERANK_NATIVE, tariff
from scripts.pricing.providers import deepinfra


def test_deepinfra_llama_31_70b_deprecation_aliases_to_canonical_model() -> None:
    canonical = "meta-llama/llama-3.1-70b-instruct"

    assert (
        deepinfra._NATIVE_TO_OR_ID["meta-llama/Meta-Llama-3.1-70B-Instruct"]
        == canonical
    )
    assert (
        deepinfra._NATIVE_TO_OR_ID["meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo"]
        == canonical
    )


@pytest.mark.parametrize("native,cents,expected", [
    ("Qwen/Qwen3-Reranker-0.6B", 0.000001, 10_000),
    ("Qwen/Qwen3-Reranker-8B", 0.000005, 50_000),
])
def test_native_rerank_price_is_input_only(native, cents, expected):
    assert native in RERANK_NATIVE
    row = {"model_name": native, "type": "reranker",
           "pricing": {"type": "input_tokens", "cents_per_input_token": cents}}
    assert tariff(row, audio=False) == expected
    for change in ({"deprecated": True}, {"private": True}, {"type": "text-generation"},
                   {"pricing": {"type": "per_request", "cents_per_input_token": cents}}):
        with pytest.raises(ValueError):
            tariff(row | change, audio=False)


def test_deepinfra_fetch_discovers_current_glm_models(monkeypatch) -> None:  # noqa: ANN001
    payload = {
        "data": [
            {
                "id": "deepseek-ai/DeepSeek-V4.1-Flash-1017",
                "metadata": {
                    "context_length": 1_048_576,
                    "max_tokens": 1_048_576,
                    "tags": ["chat", "vlm", "vision", "reasoning"],
                    "pricing": {"input_tokens": 0.2, "output_tokens": 0.6, "cache_read_tokens": 0.006},
                },
            },
            {
                "id": "zai-org/GLM-5.2",
                "metadata": {
                    "pricing": {
                        "input_tokens": 1.2,
                        "output_tokens": 4.2,
                        "cache_read_tokens": 0.2,
                    }
                },
            },
            {
                "id": "example/Cache-Price-Unknown",
                "metadata": {
                    "pricing": {
                        "input_tokens": "0.1234567",
                        "output_tokens": "0.7654321",
                        "cache_read_tokens": "not-published",
                    }
                },
            },
            {
                "id": "zai-org/GLM-5.3",
                "metadata": {
                    "context_length": 1_048_576,
                    "max_tokens": 1_048_576,
                    "pricing": {
                        "input_tokens": 1.4,
                        "output_tokens": 4.4,
                        "cache_read_tokens": 0.26,
                    },
                },
            },
            {
                "id": "zai-org/GLM-5.3-Flash",
                "metadata": {
                    "context_length": 1_048_576,
                    "max_tokens": 1_048_576,
                    "pricing": {
                        "input_tokens": 0.15,
                        "output_tokens": 0.50,
                        "cache_read_tokens": 0.03,
                    },
                },
            },
        ]
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return payload

    class FakeClient:
        def __init__(self, **_kwargs) -> None:  # noqa: ANN003
            return None

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, *_args, **_kwargs) -> FakeResponse:  # noqa: ANN002, ANN003
            return FakeResponse()

    monkeypatch.setattr(deepinfra.httpx, "Client", FakeClient)

    result = deepinfra.fetch()
    new_flash = deepinfra._DISCOVERED_MANIFEST_ROWS["deepseek/deepseek-v4.1-flash-1017"]
    assert new_flash["input_modalities"] == ["text", "image"]
    assert new_flash["context_length"] == 1_048_576
    assert "max_output_tokens" not in new_flash
    price = result.prices["z-ai/glm-5.2"]

    assert price.prompt_micro_per_m == 1_200_000
    assert price.completion_micro_per_m == 4_200_000
    assert deepinfra.UPSTREAM_ID_MAP["z-ai/glm-5.2"] == "zai-org/GLM-5.2"
    unknown_cache = result.prices["example/cache-price-unknown"]
    assert unknown_cache.prompt_micro_per_m == 123_457
    assert unknown_cache.completion_micro_per_m == 765_432
    assert unknown_cache.tiers[0].prompt_cached_micro_per_m is None
    full = result.prices["z-ai/glm-5.3"]
    assert full.prompt_micro_per_m == 1_400_000
    assert full.completion_micro_per_m == 4_400_000
    assert full.tiers[0].prompt_cached_micro_per_m == 260_000
    assert (
        deepinfra._DISCOVERED_MANIFEST_ROWS["z-ai/glm-5.3"]["max_output_tokens"]
        == 131_072
    )
    assert deepinfra.UPSTREAM_ID_MAP["z-ai/glm-5.3"] == "zai-org/GLM-5.3"
    flash = result.prices["z-ai/glm-5.3-flash"]
    assert flash.prompt_micro_per_m == 150_000
    assert flash.completion_micro_per_m == 500_000
    assert flash.tiers[0].prompt_cached_micro_per_m == 30_000
    assert (
        deepinfra._DISCOVERED_MANIFEST_ROWS["z-ai/glm-5.3-flash"][
            "max_output_tokens"
        ]
        == 131_072
    )
    assert deepinfra.UPSTREAM_ID_MAP["z-ai/glm-5.3-flash"] == (
        "zai-org/GLM-5.3-Flash"
    )
