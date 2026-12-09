from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.pricing import refresh
from scripts.pricing.base import ModelPrice, ProviderPricingResult, ast_whitelist_check
from scripts.pricing.parsers import cohere as cohere_parser
from scripts.pricing.parsers import voyage as voyage_parser
from scripts.pricing.providers import cohere, voyage
from tests.rerank_manifest_fixtures import MANIFEST_STATES, provider_manifest
from trusted_router import catalog_ingest

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "pricing"


def test_cohere_parser_reads_embed4_token_cost_not_image_or_instance_cost() -> None:
    prices = cohere_parser.parse(
        (FIXTURE_DIR / "cohere.html").read_text(encoding="utf-8")
    )

    assert prices == {
        "cohere/embed-v4.0": {
            "prompt_micro_per_m": 120_000,
            "completion_micro_per_m": 0,
        }
    }


COHERE_2026_11_07 = (FIXTURE_DIR / "cohere_pricing_2026-11-07.html").read_text(encoding="utf-8")


def _no_self_heal(**_kwargs):  # noqa: ANN003, ANN202
    raise AssertionError("self-heal must not run for an unpublished rate")


def test_cohere_parser_reads_rerank_without_an_embed4_rate() -> None:
    assert "web3Model.embed-4" in COHERE_2026_11_07
    with pytest.raises(ValueError, match="no longer publishes an Embed 4 rate"):
        cohere_parser.parse(COHERE_2026_11_07)
    assert cohere_parser.parse_rerank(COHERE_2026_11_07) == {
        "cohere/rerank-5-fast": {"prompt_micro_per_m": 20_000, "completion_micro_per_m": 0},
        "cohere/rerank-5-pro": {"prompt_micro_per_m": 50_000, "completion_micro_per_m": 0},
    }


@pytest.mark.parametrize("fixture", ["cohere_pricing_2026-11-07.html", "cohere_pricing_2026-11-24.html"])
@pytest.mark.parametrize("manifest_state", MANIFEST_STATES)
def test_cohere_refresh_renews_embed4_at_its_pinned_rate(
    monkeypatch, tmp_path, fixture, manifest_state,
) -> None:  # noqa: ANN001
    # Like the Embed v3 rows, embed-v4.0 stays at its last published rate
    # while Cohere serves it without publishing one, and the refresh renews
    # the manifest instead of failing or spending a self-heal call.
    import scripts.pricing.base as base

    page = (FIXTURE_DIR / fixture).read_text(encoding="utf-8")
    monkeypatch.setattr(cohere, "fetch_html", lambda *_a, **_kw: page)
    monkeypatch.setattr(base, "self_heal_parser", _no_self_heal)
    result = cohere.fetch()
    assert result.source == "legacy_pinned"
    assert result.prices == {
        **({"cohere/embed-5-fast": ModelPrice(80_000, 0)} if fixture.endswith("11-07.html") else {}),
        "cohere/embed-5-pro": ModelPrice(120_000, 0),
        "cohere/embed-v4.0": ModelPrice(120_000, 0),
        "cohere/rerank-5-fast": ModelPrice(20_000, 0),
        "cohere/rerank-5-pro": ModelPrice(50_000, 0),
    }

    initial = provider_manifest("cohere", manifest_state)
    legacy_row = {
        "id": "cohere/embed-english-v3.0",
        "model_type": "embedding",
        "endpoints": ["embeddings"],
        "input_token_price_per_m": 100_000,
        "output_token_price_per_m": 0,
        "pricing_source": "legacy-pinned",
    }
    initial["models"].append(legacy_row)
    manifest_path = tmp_path / "cohere.json"
    manifest_path.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setattr(cohere, "MANIFEST_PATH", manifest_path)
    cohere.write_provider_manifest(result)
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    rows = {row["id"]: row for row in raw["models"]}
    assert rows["cohere/embed-v4.0"]["input_token_price_per_m"] == 120_000
    assert rows["cohere/embed-v4.0"]["pricing_source"] == "legacy-pinned"
    assert rows["cohere/embed-english-v3.0"] == legacy_row
    assert rows["cohere/embed-5-pro"]["upstream_id"] == "embed-v5.0-pro"
    assert rows["cohere/embed-5-pro"]["input_modalities"] == ["text"]
    assert rows["cohere/embed-5-pro"]["input_token_price_per_m"] == 120_000
    assert raw["model_count"] == len(rows)
    assert raw["generated_at"] != initial["generated_at"]


def test_cohere_pin_matches_the_committed_rate() -> None:
    committed = json.loads(cohere.MANIFEST_PATH.read_text(encoding="utf-8"))
    row = next(row for row in committed["models"] if row["id"] == "cohere/embed-v4.0")
    assert row["input_token_price_per_m"] == cohere.EMBED_V4_PINNED_MICRO_PER_M


def test_cohere_embed5_conflicting_or_non_token_quotes_cannot_be_enabled():
    record = {"modelName": "Embed 5 Fast", "per": "1M tokens", "pricings": [{"inputLabel": "Cost", "inputPrice": 0.08}]}
    def encode(row):
        return json.dumps(row, separators=(",", ":"))
    assert not cohere_parser.parse_embed5(encode({**record, "per": "1K searches"}))
    assert not cohere_parser.parse_embed5(encode({**record, "pricings": [*record["pricings"], {"overridePer": "1K images"}]}))
    second = encode({**record, "pricings": [{"inputLabel": "Cost", "inputPrice": 0.80}]})
    with pytest.raises(ValueError, match="conflicting token prices"):
        cohere_parser.parse_embed5(encode(record) + second)


def test_cohere_published_embed4_rate_wins_over_the_pin(monkeypatch) -> None:  # noqa: ANN001
    page = (FIXTURE_DIR / "cohere.html").read_text(encoding="utf-8")
    import scripts.pricing.base as base

    monkeypatch.setattr(cohere, "fetch_html", lambda *_a, **_kw: page)
    monkeypatch.setattr(base, "fetch_html", lambda *_a, **_kw: page)
    monkeypatch.setattr(base, "self_heal_parser", _no_self_heal)
    result = cohere.fetch()
    assert result.source == "deterministic"
    assert result.prices["cohere/embed-v4.0"].prompt_micro_per_m == 120_000


def test_cohere_unrecognized_page_is_not_pinned() -> None:
    # No pricing payload at all is a layout change for the parser and its
    # self-heal path, never a reason to keep billing a pinned rate.
    assert cohere.embed4_rate_unpublished("<html><body>Pricing</body></html>") is False
    assert cohere.embed4_rate_unpublished(
        COHERE_2026_11_07.replace("Embed 5 Fast", "Rerank X").replace("Embed 5 Pro", "Rerank Y")
    ) is False


def test_voyage_parser_reads_current_and_older_text_embedding_tables() -> None:
    prices = voyage_parser.parse(
        (FIXTURE_DIR / "voyage.html").read_text(encoding="utf-8")
    )

    assert prices["voyage/voyage-4-large"]["prompt_micro_per_m"] == 120_000
    assert prices["voyage/voyage-finance-2"]["prompt_micro_per_m"] == 120_000
    assert prices["voyage/voyage-law-2"]["prompt_micro_per_m"] == 120_000
    assert prices["voyage/voyage-code-2"]["prompt_micro_per_m"] == 120_000
    assert prices["voyage/voyage-3-large"] == {
        "prompt_micro_per_m": 180_000,
        "completion_micro_per_m": 0,
    }
    assert "voyage/voyage-multimodal-3.5" not in prices
    assert prices["voyage/rerank-2"] == {
        "prompt_micro_per_m": 50_000, "completion_micro_per_m": 0,
    }


@pytest.mark.parametrize("slug", ["cohere", "voyage"])
def test_embedding_parser_passes_self_heal_ast_policy(slug: str) -> None:
    source = (Path("scripts/pricing/parsers") / f"{slug}.py").read_text(
        encoding="utf-8"
    )
    assert ast_whitelist_check(source) == []


@pytest.mark.parametrize(
    ("provider", "model_id", "cost"),
    [
        (cohere, "cohere/embed-v4.0", 120_000),
        (voyage, "voyage/voyage-3-large", 180_000),
    ],
)
def test_embedding_provider_writer_updates_runtime_manifest(
    provider, model_id: str, cost: int, tmp_path, monkeypatch
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / f"{provider.SLUG}.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": provider.SLUG,
                "source": "model-docs",
                "generated_at": "2026-01-01T00:00:00Z",
                "price_scale": "microdollars_per_million",
                "models": [
                    {
                        "id": model_id,
                        "model_type": "embedding",
                        "endpoints": ["embeddings"],
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(provider, "MANIFEST_PATH", manifest_path)
    result = ProviderPricingResult(
        slug=provider.SLUG,
        prices={model_id: ModelPrice(cost, 0)},
        source="deterministic",
        fetched_url=provider.URL,
    )

    notes = provider.write_provider_manifest(result)

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert raw["models"][0]["input_token_price_per_m"] == cost
    assert raw["models"][0]["output_token_price_per_m"] == 0
    assert raw["models"][0]["pricing_source"] == provider.URL
    assert notes == [
        f"{provider.SLUG}: refreshed provider_models/{provider.SLUG}.json "
        "(1 priced rows)"
    ]


def test_embedding_catalog_uses_manifest_cost_with_customer_markup(
    tmp_path, monkeypatch
) -> None:  # noqa: ANN001
    (tmp_path / "voyage.json").write_text(
        json.dumps(
            {
                "provider": "voyage",
                "price_scale": "microdollars_per_million",
                "models": [
                    {
                        "id": "voyage/voyage-3-large",
                        "model_type": "embedding",
                        "endpoints": ["embeddings"],
                        "input_token_price_per_m": 200_000,
                        "output_token_price_per_m": 0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)

    model = catalog_ingest._embedding_models()["voyage/voyage-3-large"]

    assert model.prompt_price_microdollars_per_million_tokens == 211_000
    assert model.completion_price_microdollars_per_million_tokens == 0


def test_embedding_providers_run_in_hourly_refresh() -> None:
    assert {"cohere", "voyage"} <= set(refresh.PROVIDER_SLUGS)


@pytest.mark.parametrize(("model_id", "provider", "native", "source_cost"), [
    ("baai/bge-m3", "deepinfra", "BAAI/bge-m3", 10_000),
    ("voyage/voyage-4-lite", "voyage", "voyage-4-lite", 20_000),
    ("voyage/voyage-code-4", "voyage", "voyage-code-4", 120_000),
    ("voyage/voyage-law-2", "voyage", "voyage-law-2", 120_000),
    ("voyage/voyage-code-3", "voyage", "voyage-code-3", 180_000),
    ("voyage/voyage-3.5-lite", "voyage", "voyage-3.5-lite", 20_000),
])
def test_discovered_embeddings_keep_native_id_and_input_only_price(
    model_id, provider, native, source_cost,
) -> None:
    from trusted_router.pricing import STANDARD_PRICE_MARKUP_BASIS_POINTS

    model = catalog_ingest._embedding_models()[model_id]
    endpoint = next(iter(catalog_ingest._build_endpoints({model.id: model}).values()))
    assert endpoint.provider == provider
    assert endpoint.upstream_id == native
    assert endpoint.prompt_price_microdollars_per_million_tokens == (
        source_cost * (10_000 + STANDARD_PRICE_MARKUP_BASIS_POINTS) // 10_000
    )
    assert endpoint.completion_price_microdollars_per_million_tokens == 0


def test_checked_in_voyage_fallback_matches_first_party_rate(
    tmp_path, monkeypatch
) -> None:  # noqa: ANN001
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    model = catalog_ingest._embedding_models()["voyage/voyage-3-large"]
    assert model.prompt_price_microdollars_per_million_tokens == 189_900


@pytest.mark.parametrize("source_cost", [1, 200_000])
def test_complete_embedding_manifest_applies_customer_fee(tmp_path, monkeypatch, source_cost):
    from trusted_router.pricing import (
        _PRICE_FLOOR_MICRODOLLARS_PER_M,
        STANDARD_PRICE_MARKUP_BASIS_POINTS,
    )

    model_id = "voyage/fee-fixture"
    (tmp_path / "voyage.json").write_text(json.dumps({
        "provider": "voyage", "price_scale": "microdollars_per_million", "models": [{
            "id": model_id, "upstream_id": "fee-fixture", "model_type": "embedding",
            "endpoints": ["embeddings"], "input_token_price_per_m": source_cost,
            "output_token_price_per_m": 0,
        }],
    }))
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    model = catalog_ingest._embedding_models()[model_id]
    expected = max(_PRICE_FLOOR_MICRODOLLARS_PER_M,
                   (source_cost * (10_000 + STANDARD_PRICE_MARKUP_BASIS_POINTS) + 5_000) // 10_000)
    assert expected != source_cost
    assert model.prompt_price_microdollars_per_million_tokens == expected
    assert model.published_prompt_price_microdollars_per_million_tokens == expected
    assert model.price_tiers[0].prompt_price_microdollars_per_million_tokens == expected
    endpoint = next(iter(catalog_ingest._build_endpoints({model.id: model}).values()))
    assert endpoint.prompt_price_microdollars_per_million_tokens == expected
    assert endpoint.completion_price_microdollars_per_million_tokens == 0
