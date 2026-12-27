from __future__ import annotations

import importlib
import json

import pytest

from scripts.pricing.base import ModelPrice, PriceTier, ProviderPricingResult
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.parsers import openai as openai_parser
from scripts.pricing.providers import gemini, grok, openai
from scripts.pricing.refresh import PROVIDER_SLUGS
from trusted_router.catalog_ingest import _AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS


def test_every_hourly_provider_owns_a_manifest_writer() -> None:
    missing: list[str] = []
    for slug in PROVIDER_SLUGS:
        module = importlib.import_module(
            f"scripts.pricing.providers.{slug.replace('-', '_')}"
        )
        if not callable(getattr(module, "write_provider_manifest", None)):
            missing.append(slug)
        if getattr(module, "MANIFEST_PATH", None) is None:
            missing.append(f"{slug}:manifest")
    assert missing == []


def test_canary_backed_catalogs_are_fail_closed_authorities() -> None:
    assert "grok" in _AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS


@pytest.mark.parametrize(("native", "family", "context", "output", "reasoning"), [
    ("gpt-5.5-2026-04-23", "gpt-5.5", 1_050_000, 128_000, True),
    ("gpt-5.4-nano-2026-03-17", "gpt-5.4-nano", 400_000, 128_000, True),
    ("gpt-5.1-2025-11-13", "gpt-5.1", 400_000, 128_000, True),
    ("gpt-4.1-2025-04-14", "gpt-4.1", 1_047_576, 32_768, False),
    ("gpt-4.1-mini-2025-04-14", "gpt-4.1-mini", 1_047_576, 32_768, False),
    ("gpt-4o-2024-08-06", "gpt-4o", 128_000, 16_384, False),
    ("gpt-4o-2024-11-20", "gpt-4o", 128_000, 16_384, False),
    ("gpt-4o-mini-2024-07-18", "gpt-4o-mini", 128_000, 16_384, False),
])
def test_openai_snapshots_need_liveness_and_pricing_and_keep_exact_id(
    tmp_path, monkeypatch, native, family, context, output, reasoning,
) -> None:
    monkeypatch.setenv("TR_LIFECYCLE_CLOCK_OVERRIDE", "2026-12-16T00:00:00Z")
    public = f"openai/{native}"
    rate = ModelPrice(tiers=[
        PriceTier(272_000, 5_000_000, 30_000_000, 500_000),
        PriceTier(None, 10_000_000, 45_000_000, 1_000_000),
    ])
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(openai, "MANIFEST_PATH", tmp_path / "openai.json")
    monkeypatch.setattr(openai, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(openai, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(openai, "fetch_provider", lambda **kwargs: ProviderPricingResult(
        slug="openai", source="deterministic", fetched_url=openai.URL,
        prices={f"openai/{family}": rate, "openai/gpt-5.4": rate},
    ))
    monkeypatch.setattr(openai, "fetch_json", lambda *args, **kwargs: {"data": [
        {"id": native}, {"id": "gpt-5.5-2026-04-24"}, {"id": "gpt-5.2-2025-12-11"},
    ]})
    probes = []
    monkeypatch.setattr(openai, "probe_openai_chat", lambda **kwargs: probes.append(kwargs) is None)
    result = openai.fetch()
    assert set(openai._DISCOVERED_MANIFEST_ROWS) == {public}
    assert openai.UPSTREAM_ID_MAP[public] == native
    assert result.prices[public].tiers == rate.tiers
    assert "openai/gpt-5.4-2026-03-05" not in result.prices
    assert [p["model"] for p in probes] == [native]
    assert probes[0]["require_model_match"] and probes[0]["require_usage"]
    assert probes[0]["extra_body"]["store"] is False
    assert ("reasoning_effort" in probes[0]["extra_body"]) is reasoning
    row = openai._DISCOVERED_MANIFEST_ROWS[public]
    assert (row["context_length"], row["max_output_tokens"]) == (context, output)
    assert ("reasoning-effort" in row["supported_features"]) is reasoning
    if family != "gpt-5.5":
        cutoff = "2027-01-14" if family.startswith("gpt-4") else "2027-04-01"
        monkeypatch.setenv("TR_LIFECYCLE_CLOCK_OVERRIDE", f"{cutoff}T00:00:00Z")
        assert not openai._is_stable_chat_model({"id": native})


def test_openai_discovers_only_live_priced_stable_chat_models(
    tmp_path,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "openai.json"
    monkeypatch.setattr(openai, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(openai, "UPSTREAM_ID_MAP", {})
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(
        openai,
        "fetch_provider",
        lambda **_kwargs: ProviderPricingResult(
            slug="openai",
            prices={
                "openai/gpt-6-astra": ModelPrice(
                    tiers=[
                        PriceTier(272_000, 10_000_000, 50_000_000, 1_000_000),
                        PriceTier(None, 20_000_000, 75_000_000, 2_000_000),
                    ]
                ),
                "openai/gpt-5.6-sol": ModelPrice(800_000, 4_000_000),
                "openai/gpt-image-2": ModelPrice(1_000_000, 2_000_000),
            },
            source="deterministic",
            fetched_url=openai.URL,
        ),
    )
    monkeypatch.setattr(
        openai,
        "fetch_json",
        lambda *_args, **_kwargs: {
            "data": [
                {"id": "gpt-6-astra", "created": 456},
                {"id": "gpt-5.6-sol", "created": 123},
                {"id": "gpt-5.6-sol-2026-07-09"},
                {"id": "gpt-image-2"},
            ]
        },
    )
    probes: list[dict[str, object]] = []

    def probe(**kwargs: object) -> bool:
        probes.append(kwargs)
        return True

    monkeypatch.setattr(openai, "probe_openai_chat", probe)

    result = openai.fetch()
    notes = openai.write_provider_manifest(result)

    raw = json.loads(manifest.read_text(encoding="utf-8"))
    assert [row["id"] for row in raw["models"]] == [
        "openai/gpt-5.6-sol",
        "openai/gpt-6-astra",
    ]
    astra = raw["models"][1]
    assert astra["upstream_id"] == "gpt-6-astra"
    assert astra["context_length"] == 1_050_000
    assert astra["max_output_tokens"] == 128_000
    assert astra["input_modalities"] == ["text", "image"]
    assert astra["supported_features"] == [
        "function-calling",
        "reasoning-effort",
        "structured-output",
    ]
    assert astra["price_tiers"] == [
        {
            "max_prompt_tokens": 272_000,
            "input_token_price_per_m": 10_000_000,
            "output_token_price_per_m": 50_000_000,
            "cached_input_token_price_per_m": 1_000_000,
        },
        {
            "max_prompt_tokens": None,
            "input_token_price_per_m": 20_000_000,
            "output_token_price_per_m": 75_000_000,
            "cached_input_token_price_per_m": 2_000_000,
        },
    ]
    assert probes == [
        {
            "base_url": openai.BASE_URL,
            "api_key": "test-key",
            "model": "gpt-5.6-sol",
            "max_tokens_field": "max_completion_tokens",
        },
        {
            "base_url": openai.BASE_URL,
            "api_key": "test-key",
            "model": "gpt-6-astra",
            "max_tokens_field": "max_completion_tokens",
        },
    ]
    assert notes == [
        "openai: refreshed provider_models/openai.json "
        "(2 priced rows, appended 2)"
    ]


def test_openai_parser_reads_models_hidden_behind_all_models_control() -> None:
    props = json.dumps(
        {
            "tier": [0, "standard"],
            "rows": [
                1,
                [
                    [
                        1,
                        [
                            [0, "gpt-5.5 (<272K context length)"],
                            [0, 5],
                            [0, 0.5],
                            [0, "-"],
                            [0, 30],
                        ],
                    ],
                    [
                        1,
                        [
                            [0, "gpt-5.4-mini"],
                            [0, 0.75],
                            [0, 0.075],
                            [0, "-"],
                            [0, 4.5],
                        ],
                    ],
                    [
                        1,
                        [
                            [0, "gpt-5.2"],
                            [0, 1.75],
                            [0, 0.175],
                            [0, 14],
                        ],
                    ],
                ],
            ],
        }
    )
    parsed = openai_parser.parse(
        f"<html><body><astro-island props='{props}' /></body></html>"
    )

    assert parsed["openai/gpt-5.5"] == {
        "tiers": [
            {
                "max_prompt_tokens": 272_000,
                "prompt_micro_per_m": 5_000_000,
                "completion_micro_per_m": 30_000_000,
                "prompt_cached_micro_per_m": 500_000,
            },
            {
                "max_prompt_tokens": None,
                "prompt_micro_per_m": 10_000_000,
                "completion_micro_per_m": 45_000_000,
                "prompt_cached_micro_per_m": 1_000_000,
            },
        ]
    }
    assert parsed["openai/gpt-5.4-mini"] == {
        "prompt_micro_per_m": 750_000,
        "completion_micro_per_m": 4_500_000,
        "prompt_cached_micro_per_m": 75_000,
    }
    assert parsed["openai/gpt-5.2"] == {
        "prompt_micro_per_m": 1_750_000,
        "completion_micro_per_m": 14_000_000,
        "prompt_cached_micro_per_m": 175_000,
    }


def test_openai_parser_discovers_astra_without_a_handwritten_price_mapping() -> None:
    parsed = openai_parser.parse(
        "| gpt-6-astra | $10.00 | $1.00 | $12.50 | $50.00 | "
        "$20.00 | $2.00 | $25.00 | $75.00 |"
    )

    assert parsed["openai/gpt-6-astra"] == {
        "tiers": [
            {
                "max_prompt_tokens": 272_000,
                "prompt_micro_per_m": 10_000_000,
                "completion_micro_per_m": 50_000_000,
                "prompt_cached_micro_per_m": 1_000_000,
            },
            {
                "max_prompt_tokens": None,
                "prompt_micro_per_m": 20_000_000,
                "completion_micro_per_m": 75_000_000,
                "prompt_cached_micro_per_m": 2_000_000,
            },
        ]
    }


def test_grok_api_discovers_new_model_with_exact_tiered_prices(
    tmp_path,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "grok.json"
    manifest.write_text(
        json.dumps(
            {
                "provider": "grok",
                "models": [
                    {
                        "id": "x-ai/grok-4.6",
                        "upstream_id": "grok-4.6",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(grok, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(grok, "UPSTREAM_ID_MAP", {})
    monkeypatch.setenv("GROK_API_KEY", "test-key")
    monkeypatch.setattr(
        grok,
        "fetch_json",
        lambda *_args, **_kwargs: {
            "models": [
                {
                    "id": "grok-4.6",
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                    "prompt_text_token_price": 20_000,
                    "cached_prompt_text_token_price": 5_000,
                    "completion_text_token_price": 60_000,
                },
                {
                    "id": "grok-6",
                    "context_length": 1_000_000,
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["text"],
                    "prompt_text_token_price": 10_000,
                    "cached_prompt_text_token_price": 1_000,
                    "completion_text_token_price": 30_000,
                    "long_context_threshold": 200_000,
                    "prompt_text_token_price_long_context": 20_000,
                    "cached_prompt_text_token_price_long_context": 2_000,
                    "completion_text_token_price_long_context": 60_000,
                },
                {
                    "id": "grok-imagine-image",
                    "input_modalities": ["text"],
                    "output_modalities": ["image"],
                    "prompt_text_token_price": 10_000,
                    "completion_text_token_price": 30_000,
                },
            ]
        },
    )
    probed: list[str] = []
    monkeypatch.setattr(
        grok,
        "probe_openai_chat",
        lambda **kwargs: probed.append(str(kwargs["model"])) or True,
    )

    # Half of the long-context tariff is no tariff: the published one stays.
    half = grok.fetch_json()
    for missing in ("long_context_threshold", "completion_text_token_price_long_context"):
        rows = [{k: v for k, v in row.items() if k != missing} for row in half["models"]]
        with monkeypatch.context() as patch:
            patch.setattr(grok, "fetch_json", lambda *_args, rows=rows, **_kwargs: {"models": rows})
            with pytest.raises(RuntimeError, match="only part of the long-context tariff of grok-6"):
                grok.fetch()

    result = grok.fetch()
    grok.write_provider_manifest(result)

    raw = json.loads(manifest.read_text(encoding="utf-8"))
    by_id = {row["id"]: row for row in raw["models"]}
    assert set(by_id) == {"x-ai/grok-4.6", "x-ai/grok-6"}
    assert probed == ["grok-6"]
    assert by_id["x-ai/grok-6"]["price_tiers"] == [
        {
            "max_prompt_tokens": 199_999,
            "input_token_price_per_m": 1_000_000,
            "output_token_price_per_m": 3_000_000,
            "cached_input_token_price_per_m": 100_000,
        },
        {
            "max_prompt_tokens": None,
            "input_token_price_per_m": 2_000_000,
            "output_token_price_per_m": 6_000_000,
            "cached_input_token_price_per_m": 200_000,
        },
    ]


def test_gemini_canaries_new_priced_models_before_publication(
    tmp_path,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "google-ai-studio.json"
    manifest.write_text(
        json.dumps(
            {
                "provider": "google-ai-studio",
                "models": [
                    {
                        "id": "google/gemini-3.6-flash",
                        "upstream_id": "gemini-3.6-flash",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gemini, "MANIFEST_PATH", manifest)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(
        gemini,
        "fetch_provider",
        lambda **_kwargs: ProviderPricingResult(
            slug="gemini",
            prices={
                "google/gemini-3.6-flash": ModelPrice(1_500_000, 7_500_000),
                "google/gemini-3.7-flash": ModelPrice(750_000, 3_750_000),
            },
            source="deterministic",
            fetched_url=gemini.URL,
        ),
    )
    monkeypatch.setattr(
        gemini,
        "fetch_json",
        lambda *_args, **_kwargs: {
            "models": [
                {
                    "name": "models/gemini-3.6-flash",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.7-flash",
                    "supportedGenerationMethods": ["generateContent"],
                },
            ]
        },
    )
    probed: list[tuple[str | None, str]] = []
    monkeypatch.setattr(
        gemini,
        "_probe_generate_content",
        lambda **kwargs: probed.append(
            (kwargs.get("api_key"), str(kwargs["native_id"]))
        )
        or True,
    )

    result = gemini.fetch()
    gemini.write_provider_manifest(result)

    raw = json.loads(manifest.read_text(encoding="utf-8"))
    by_id = {row["id"]: row for row in raw["models"]}
    assert probed == [("test-key", "gemini-3.7-flash")]
    assert by_id["google/gemini-3.7-flash"]["routable"] is True
    assert by_id["google/gemini-3.7-flash"]["input_token_price_per_m"] == 750_000


def test_gemini_canary_requires_exact_visible_pong(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Response:
        status_code = 200

        @staticmethod
        def json() -> dict[str, object]:
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "internal"},
                                {"text": "PONG"},
                            ]
                        }
                    }
                ]
            }

    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        gemini.httpx,
        "post",
        lambda *_args, **kwargs: calls.append(kwargs) or Response(),
    )

    assert gemini._probe_generate_content(  # noqa: SLF001
        api_key="test-key",
        native_id="gemini-3.7-flash",
    )
    assert calls[0]["json"] == {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": "Reply exactly PONG"}],
            }
        ],
        "generationConfig": {"maxOutputTokens": 64},
    }


def test_grok_failed_new_model_canary_is_published_dark(
    tmp_path,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "grok.json"
    monkeypatch.setattr(grok, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(grok, "UPSTREAM_ID_MAP", {})
    monkeypatch.setenv("GROK_API_KEY", "test-key")
    monkeypatch.setattr(
        grok,
        "fetch_json",
        lambda *_args, **_kwargs: {
            "models": [
                {
                    "id": "grok-4.6",
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                    "prompt_text_token_price": 20_000,
                    "completion_text_token_price": 60_000,
                },
                {
                    "id": "grok-4.5",
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                    "prompt_text_token_price": 20_000,
                    "completion_text_token_price": 60_000,
                },
            ]
        },
    )
    monkeypatch.setattr(grok, "probe_openai_chat", lambda **_kwargs: False)

    grok.write_provider_manifest(grok.fetch())

    rows = json.loads(manifest.read_text(encoding="utf-8"))["models"]
    assert all(row["routable"] is False for row in rows)
    assert all(row["routable_reason"] == "provider-canary-failed" for row in rows)


@pytest.mark.parametrize("field", ["input_modalities", "output_modalities"])
@pytest.mark.parametrize(
    "modalities",
    [
        ["image", "text"],
        ["text", "image"],
        ["image", "text", "image", "text"],
    ],
)
def test_shared_writer_serializes_canonical_modalities(
    tmp_path,  # noqa: ANN001
    field: str,
    modalities: list[str],
) -> None:
    manifest = tmp_path / "future-provider.json"
    result = ProviderPricingResult(
        slug="future-provider",
        prices={"vendor/future-model": ModelPrice(1, 2)},
        source="api",
        fetched_url="https://provider.example/v1/models",
    )

    write_discovered_chat_manifest(
        result,
        manifest_path=manifest,
        discovered_rows={
            "vendor/future-model": {
                "id": "vendor/future-model",
                field: modalities,
            }
        },
        source_url=result.fetched_url,
    )

    written = json.loads(manifest.read_text(encoding="utf-8"))
    assert written["models"][0][field] == ["text", "image"]


@pytest.mark.parametrize("modalities", [["text", "image"], ["image", "text", "image"]])
def test_shared_writer_bootstraps_manifest_and_preserves_multi_tier_prices(
    tmp_path,  # noqa: ANN001
    modalities: list[str],
) -> None:
    manifest = tmp_path / "future-provider.json"
    price = ModelPrice(
        tiers=[
            PriceTier(100, 1, 2, 1),
            PriceTier(None, 3, 4, 2),
        ]
    )
    result = ProviderPricingResult(
        slug="future-provider",
        prices={"vendor/future-model": price},
        source="api",
        fetched_url="https://provider.example/v1/models",
    )

    write_discovered_chat_manifest(
        result,
        manifest_path=manifest,
        discovered_rows={
            "vendor/future-model": {
                "id": "vendor/future-model",
                "upstream_id": "future-model",
                "endpoints": ["chat/completions"],
                "input_modalities": modalities,
            }
        },
        source_url="https://provider.example/v1/models",
    )

    raw = json.loads(manifest.read_text(encoding="utf-8"))
    assert raw["provider"] == "future-provider"
    assert raw["models"][0]["input_modalities"] == ["text", "image"]
    assert raw["models"][0]["price_tiers"] == [
        {
            "max_prompt_tokens": 100,
            "input_token_price_per_m": 1,
            "output_token_price_per_m": 2,
            "cached_input_token_price_per_m": 1,
        },
        {
            "max_prompt_tokens": None,
            "input_token_price_per_m": 3,
            "output_token_price_per_m": 4,
            "cached_input_token_price_per_m": 2,
        },
    ]
