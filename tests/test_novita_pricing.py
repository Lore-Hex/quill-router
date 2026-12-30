from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.providers import novita


def test_api_only_launch_keeps_refreshing_after_first_publication(tmp_path, monkeypatch):
    model_id = "z-ai/glm-5.3-p"
    manifest_path = tmp_path / "novita.json"
    manifest_path.write_text(json.dumps({
        "models": [], "price_scale_to_microdollars_per_million_tokens": 100,
    }))
    monkeypatch.setattr(novita, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(novita, "EXPECTED_MODELS", [])
    price = ModelPrice(1_400_000, 4_400_000, prompt_cached_micro_per_m=260_000)
    monkeypatch.setattr(novita, "_live_catalog", lambda: (
        {model_id: {"id": model_id, "upstream_id": "zai-org/glm-5.3-p", "status": 1}},
        {model_id: price},
    ))
    monkeypatch.setattr(novita, "fetch_provider", lambda **_: pytest.fail("unnecessary HTML price lookup"))
    first = novita.fetch()
    novita.write_provider_manifest(first)
    price = ModelPrice(1_500_000, 4_500_000, prompt_cached_micro_per_m=270_000)
    second = novita.fetch()
    assert second.prices[model_id] == price
    novita.write_provider_manifest(second)
    row = json.loads(manifest_path.read_text())["models"][0]
    assert row["input_token_price_per_m"] == 15_000
    assert row["cached_input_token_price_per_m"] == 2_700


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "-1"])
def test_api_prices_reject_nonfinite_or_negative_values(value):
    assert novita._api_price_per_m(value) is None


def test_novita_manifest_writer_updates_scaled_prices(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / "novita.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "novita",
                "price_scale_to_microdollars_per_million_tokens": 100,
                "models": [
                    {
                        "id": "moonshotai/kimi-k3",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "cached_input_token_price_per_m": 1,
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(novita, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(
        novita,
        "_DISCOVERED_MANIFEST_ROWS",
        {
            "moonshotai/kimi-k3": {
                "id": "moonshotai/kimi-k3",
                "upstream_id": "moonshotai/kimi-k3",
            }
        },
    )
    result = ProviderPricingResult(
        slug="novita",
        prices={
            "moonshotai/kimi-k3": ModelPrice(
                prompt_micro_per_m=3_000_000,
                completion_micro_per_m=15_000_000,
                prompt_cached_micro_per_m=300_000,
            )
        },
        source="deterministic",
    )

    notes = novita.write_provider_manifest(result)

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    row = raw["models"][0]
    assert row["input_token_price_per_m"] == 30_000
    assert row["output_token_price_per_m"] == 150_000
    assert row["cached_input_token_price_per_m"] == 3_000
    assert raw["model_count"] == 1
    assert notes == ["novita: refreshed provider_models/novita.json (1 priced rows)"]


def test_novita_manifest_writer_rejects_unrepresentable_price(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / "novita.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "novita",
                "price_scale_to_microdollars_per_million_tokens": 100,
                "models": [{"id": "test/model"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(novita, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(
        novita,
        "_DISCOVERED_MANIFEST_ROWS",
        {"test/model": {"id": "test/model", "upstream_id": "test/model"}},
    )
    result = ProviderPricingResult(
        slug="novita",
        prices={
            "test/model": ModelPrice(
                prompt_micro_per_m=101,
                completion_micro_per_m=200,
            )
        },
        source="deterministic",
    )

    try:
        novita.write_provider_manifest(result)
    except RuntimeError as exc:
        assert "not representable" in str(exc)
    else:
        raise AssertionError("expected non-representable Novita price to fail closed")


def test_novita_live_discovery_preserves_existing_ids_and_normalizes_new_ids(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / "novita.json"
    manifest_path.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": "Sao10K/L3-8B-Stheno-v3.2",
                        "title": "Sao10K/L3-8B-Stheno-v3.2",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(novita, "MANIFEST_PATH", manifest_path)
    monkeypatch.setenv("NOVITA_API_KEY", "secret")
    monkeypatch.setattr(
        novita,
        "fetch_json",
        lambda *_args, **_kwargs: {
            "data": [
                {
                    "id": "Sao10K/L3-8B-Stheno-v3.2",
                    "display_name": "Stheno",
                    "context_size": 8192,
                    "endpoints": ["chat/completions"],
                },
                {
                    "id": "MoonshotAI/Kimi-K3",
                    "display_name": "Kimi K3",
                    "context_size": 1_048_576,
                    "features": ["reasoning", "serverless"],
                    "input_modalities": ["text", "image", "video"],
                    "output_modalities": ["text"],
                    "endpoints": ["chat/completions", "anthropic"],
                },
                {
                    "id": "example/disabled-chat",
                    "status": 0,
                    "endpoints": ["chat/completions"],
                },
                {
                    "id": "example/embedding-only",
                    "status": 1,
                    "endpoints": ["embeddings"],
                },
                {
                    "id": "ai_infer_test_1",
                    "status": 1,
                    "endpoints": ["chat/completions"],
                    "output_modalities": ["text"],
                },
                {
                    "id": "Kimi-K4",
                    "status": 1,
                    "endpoints": ["chat/completions"],
                    "output_modalities": ["text"],
                },
            ]
        },
    )

    discovered = novita._live_model_rows()

    assert "Sao10K/L3-8B-Stheno-v3.2" in discovered
    assert "example/disabled-chat" not in discovered
    assert "example/embedding-only" not in discovered
    assert "ai_infer_test_1" not in discovered
    assert "moonshotai/kimi-k4" in discovered
    kimi = discovered["moonshotai/kimi-k3"]
    assert kimi["upstream_id"] == "MoonshotAI/Kimi-K3"
    assert kimi["context_length"] == 1_048_576
    assert kimi["input_modalities"] == ["text", "image", "video"]


def test_novita_fetch_uses_authenticated_api_price_when_html_lags(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / "novita.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "novita",
                "price_scale_to_microdollars_per_million_tokens": 100,
                "models": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(novita, "MANIFEST_PATH", manifest_path)
    monkeypatch.setenv("NOVITA_API_KEY", "secret")
    monkeypatch.setattr(
        novita,
        "fetch_json",
        lambda *_args, **_kwargs: {
            "data": [
                {
                    "id": "moonshotai/kimi-k3",
                    "display_name": "Kimi K3",
                    "context_size": 1_048_576,
                    "endpoints": ["chat/completions"],
                    "input_token_price_per_m": 30_000,
                    "output_token_price_per_m": 150_000,
                    "pricing": {
                        "input_cache_read": {"price_per_m": 3_000},
                    },
                }
            ]
        },
    )
    monkeypatch.setattr(
        novita,
        "fetch_provider",
        lambda **_kwargs: ProviderPricingResult(
            slug="novita",
            prices={},
            source="html",
            fetched_url=novita.URL,
        ),
    )
    monkeypatch.setattr(novita, "EXPECTED_MODELS", ["moonshotai/kimi-k3"])

    result = novita.fetch()

    price = result.prices["moonshotai/kimi-k3"]
    assert price.prompt_micro_per_m == 3_000_000
    assert price.completion_micro_per_m == 15_000_000
    assert price.tiers[0].prompt_cached_micro_per_m == 300_000
    assert any("authenticated API pricing" in note for note in result.notes)
    assert result.page_priced == frozenset()

    novita.write_provider_manifest(result)
    row = json.loads(manifest_path.read_text(encoding="utf-8"))["models"][0]
    assert row["input_token_price_per_m"] == 30_000
    assert row["output_token_price_per_m"] == 150_000
    assert row["cached_input_token_price_per_m"] == 3_000


def test_novita_fetch_keeps_account_price_and_does_not_promote_old_dark_rows(
    monkeypatch,
) -> None:  # noqa: ANN001
    kimi = "moonshotai/kimi-k3"
    missing = "example/missing-rate"
    old_dark = "example/old-dark-model"
    discovered = {
        missing: {"id": missing, "upstream_id": missing, "status": 1},
        kimi: {"id": kimi, "upstream_id": kimi, "status": 1},
        old_dark: {"id": old_dark, "upstream_id": old_dark, "status": 1},
    }
    monkeypatch.setattr(
        novita,
        "_live_catalog",
        lambda: (
            discovered,
            {
                kimi: ModelPrice(
                    prompt_micro_per_m=9_000_000,
                    completion_micro_per_m=9_000_000,
                ),
                old_dark: ModelPrice(
                    prompt_micro_per_m=100,
                    completion_micro_per_m=100,
                ),
            },
        ),
    )
    monkeypatch.setattr(
        novita,
        "fetch_provider",
        lambda **_kwargs: ProviderPricingResult(
            slug="novita",
            prices={
                missing: ModelPrice(500_000, 1_000_000),
                kimi: ModelPrice(
                    prompt_micro_per_m=3_000_000,
                    completion_micro_per_m=15_000_000,
                )
            },
            source="html",
            fetched_url=novita.URL,
        ),
    )
    monkeypatch.setattr(novita, "_new_required_price_ids", lambda _rows: frozenset({missing}))
    monkeypatch.setattr(novita, "EXPECTED_MODELS", [kimi])

    result = novita.fetch()

    assert result.prices[kimi] == ModelPrice(9_000_000, 9_000_000)
    assert discovered[kimi]["pricing_source"] == novita.MODELS_URL
    assert result.prices[missing] == ModelPrice(500_000, 1_000_000)
    assert discovered[missing]["pricing_source"] == novita.URL
    # Only a price from the account's API may confirm its own rise (price_rises.py).
    assert result.page_priced == {missing}
    assert old_dark not in result.prices


@pytest.mark.parametrize("rates", [
    {"prompt": 100}, {"prompt": -1, "completion": 3},
    {"prompt": {"price_per_m": 100, "price_per_m_decimal": "1.0"}, "completion": 200},
    {"prompt": 100, "completion": 200, "input_cache_read": 101},
    {"prompt": 100, "completion": 200, "input_cache_read": "NaN"},
])
def test_partial_or_invalid_account_tariff_is_not_absence(rates):
    with pytest.raises(ValueError):
        novita._source_price({"pricing": rates})


def test_preserve_zero_cache_and_reject_disagreement_between_account_fields():
    source = {"input_token_price_per_m": 3000, "output_token_price_per_m": 12000,
              "pricing": {"prompt": {"price_per_m": 3000, "price_per_m_decimal": "0.3"},
                          "input_cache_read": {"price_per_m": 0}}}
    assert novita._source_price(source) == ModelPrice(300000, 1200000, prompt_cached_micro_per_m=0)
    source["input_token_price_per_m"] = 1000
    with pytest.raises(ValueError, match="conflicting"):
        novita._source_price(source)


def test_novita_api_price_rejects_all_zero_internal_rows() -> None:
    assert (
        novita._source_price(
            {
                "input_token_price_per_m": 0,
                "output_token_price_per_m": 0,
            }
        )
        is None
    )


@pytest.mark.parametrize(("reason", "quoted", "recover"), [
    ("delisted-upstream", True, True),
    ("delisted-upstream", False, False),
    ("operator-held", True, False),
    ("provider-canary-failed", True, False),
])
def test_relisted_quote_does_not_reuse_stale_prices_or_clear_other_holds(
    tmp_path, monkeypatch, reason, quoted, recover,
):
    mid = "minimax/minimax-m3"
    path = tmp_path / "novita.json"
    path.write_text(json.dumps({"models": [{
        "id": mid, "upstream_id": mid, "routable": False, "routable_reason": reason,
        "missing_since": "2026-12-16", "input_token_price_per_m": 999,
        "output_token_price_per_m": 1234, "cached_input_token_price_per_m": 5,
    }]}))
    monkeypatch.setattr(novita, "MANIFEST_PATH", path)
    monkeypatch.setattr(novita, "EXPECTED_MODELS", [])
    monkeypatch.setattr(novita, "_DISCOVERED_MANIFEST_ROWS", {})
    live = {"id": mid, "endpoints": ["chat/completions"], "status": 1}
    if quoted:
        live.update(input_token_price_per_m=3000, output_token_price_per_m=12000)
    monkeypatch.setenv("NOVITA_API_KEY", "test")
    control = {
        "id": "z-ai/glm-5.3", "endpoints": ["chat/completions"], "status": 1,
        "input_token_price_per_m": 10000, "output_token_price_per_m": 20000,
    }
    monkeypatch.setattr(novita, "fetch_json", lambda *a, **kw: {"data": [live, control]})
    monkeypatch.setattr(novita, "fetch_provider", lambda **kw: pytest.fail("unexpected public tariff"))
    result = novita.fetch()
    novita.write_provider_manifest(result)
    row, = [r for r in json.loads(path.read_text())["models"] if r["id"] == mid]
    assert (mid in result.prices) is recover
    if recover:
        assert row["routable"] and "missing_since" not in row and "routable_reason" not in row
        assert (row["input_token_price_per_m"], row["output_token_price_per_m"]) == (300_000, 1_200_000)
        assert "cached_input_token_price_per_m" not in row
        assert row["pricing_source"] == novita.MODELS_URL
    else:
        assert row["routable"] is False
        assert row["routable_reason"] == ("price-unavailable" if not quoted else reason)


@pytest.mark.parametrize(("reason", "eligible"), [
    ("awaiting-price", True), ("price-unavailable", True),
    ("provider-canary-failed", False), ("operator-held", False), (None, False),
])
def test_novita_late_account_price_releases_only_price_held_rows(tmp_path, monkeypatch, reason, eligible):
    model = "example/new-chat"
    path = tmp_path / "novita.json"
    row = {"id": model, "routable": False}
    if reason is not None:
        row["routable_reason"] = reason
    path.write_text(json.dumps({"models": [row]}))
    monkeypatch.setattr(novita, "MANIFEST_PATH", path)
    monkeypatch.setattr(novita, "EXPECTED_MODELS", [])
    price = ModelPrice(prompt_micro_per_m=150_000, completion_micro_per_m=500_000)
    monkeypatch.setattr(novita, "_live_catalog", lambda: (
        {model: {"id": model, "upstream_id": model, "status": 1}}, {model: price},
    ))
    monkeypatch.setattr(novita, "fetch_provider", lambda **_: ProviderPricingResult(
        slug="novita", prices={"example/unlisted": price}, fetched_url=novita.URL, source="html",
    ))
    if not eligible:
        assert model not in novita._known_manifest_model_ids(api_price_eligible_only=True)
        return
    result = novita.fetch()
    novita.write_provider_manifest(result)
    saved, = json.loads(path.read_text())["models"]
    assert saved.get("routable", True) and saved["input_token_price_per_m"] == 150_000


def test_novita_zero_price_trial_is_classified_without_blocking_refresh(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / "novita.json"
    manifest_path.write_text('{"models": []}\n', encoding="utf-8")
    monkeypatch.setattr(novita, "MANIFEST_PATH", manifest_path)
    monkeypatch.setenv("NOVITA_API_KEY", "secret")
    monkeypatch.setattr(
        novita,
        "fetch_json",
        lambda *_args, **_kwargs: {
            "data": [
                {
                    "id": "inclusionai/ling-3.0-flash-fin",
                    "status": 1,
                    "endpoints": ["chat/completions"],
                    "input_token_price_per_m": 0,
                    "output_token_price_per_m": 0,
                }
            ]
        },
    )

    rows, prices = novita._live_catalog()

    model_id = "inclusionai/ling-3.0-flash-fin"
    assert prices == {}
    assert rows[model_id]["routable"] is False
    assert rows[model_id]["routable_reason"] == "zero-price-unbillable"
    assert novita._new_required_price_ids(rows) == frozenset()


def test_novita_fetch_and_writer_exclude_zero_price_trial(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    model_id = "inclusionai/ling-3.0-flash-fin"
    paid_model_id = "moonshotai/kimi-k3"
    manifest_path = tmp_path / "novita.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "novita",
                "price_scale_to_microdollars_per_million_tokens": 100,
                "models": [
                    {"id": paid_model_id},
                    {
                        "id": model_id,
                        "input_token_price_per_m": 0,
                        "output_token_price_per_m": 0,
                        "routable": False,
                        "routable_reason": "zero-price-unbillable",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    discovered = {
        paid_model_id: {
            "id": paid_model_id,
            "upstream_id": paid_model_id,
            "status": 1,
        },
        model_id: {
            "id": model_id,
            "upstream_id": model_id,
            "status": 1,
            "routable": False,
            "routable_reason": "zero-price-unbillable",
        },
    }
    monkeypatch.setattr(novita, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(novita, "_live_catalog", lambda: (discovered, {}))
    monkeypatch.setattr(
        novita,
        "fetch_provider",
        lambda **_kwargs: ProviderPricingResult(
            slug="novita",
            prices={
                paid_model_id: ModelPrice(
                    prompt_micro_per_m=3_000_000,
                    completion_micro_per_m=15_000_000,
                ),
                model_id: ModelPrice(
                    prompt_micro_per_m=0,
                    completion_micro_per_m=0,
                ),
            },
            source="html",
            fetched_url=novita.URL,
        ),
    )
    monkeypatch.setattr(novita, "EXPECTED_MODELS", [paid_model_id])

    result = novita.fetch()

    assert model_id not in result.prices
    novita.write_provider_manifest(result)
    rows = json.loads(manifest_path.read_text(encoding="utf-8"))["models"]
    row = next(row for row in rows if row["id"] == model_id)
    assert row["routable"] is False
    assert "input_token_price_per_m" not in row
    assert "output_token_price_per_m" not in row


def test_novita_manifest_writer_appends_live_priced_model(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / "novita.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "novita",
                "price_scale_to_microdollars_per_million_tokens": 100,
                "models": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(novita, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(
        novita,
        "_DISCOVERED_MANIFEST_ROWS",
        {
            "moonshotai/kimi-k3": {
                "id": "moonshotai/kimi-k3",
                "upstream_id": "moonshotai/kimi-k3",
                "display_name": "Kimi K3",
                "context_length": 1_048_576,
                "endpoints": ["chat/completions"],
            }
        },
    )
    result = ProviderPricingResult(
        slug="novita",
        prices={
            "moonshotai/kimi-k3": ModelPrice(
                prompt_micro_per_m=3_000_000,
                completion_micro_per_m=15_000_000,
            )
        },
        source="api",
    )

    notes = novita.write_provider_manifest(result)

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert raw["models"] == [
        {
            "id": "moonshotai/kimi-k3",
            "upstream_id": "moonshotai/kimi-k3",
            "display_name": "Kimi K3",
            "context_length": 1_048_576,
            "endpoints": ["chat/completions"],
            "input_token_price_per_m": 30_000,
            "output_token_price_per_m": 150_000,
        }
    ]
    assert notes == ["novita: refreshed provider_models/novita.json (1 priced rows, appended 1)"]
