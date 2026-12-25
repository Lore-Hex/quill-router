from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from scripts import check_price_coverage
from scripts.pricing.base import ModelPrice
from scripts.pricing.providers import wandb
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider
from scripts.pricing.refresh import PROVIDER_SLUGS
from tests import catalog_vehicles
from tests.provider_holds import why_dark
from trusted_router.catalog import (
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    PROVIDERS,
    endpoints_for_model,
)
from trusted_router.catalog_data import (
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
)
from trusted_router.provider_contracts import PREPAID_PROVIDER_HOLD_REASONS
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.services.inference_errors import default_provider_secret_ref


def test_coreweave_preserves_one_managed_provider():
    from trusted_router.provider_branding import provider_homepage_url
    from trusted_router.routing import _provider_filter_list

    assert PROVIDERS["wandb"].name == "CoreWeave"
    assert "coreweave" not in PROVIDERS
    assert provider_homepage_url("wandb") == "https://www.coreweave.com/"
    for field in ("only", "order", "ignore"):
        assert _provider_filter_list(field, ["CoreWeave", "wandb"]) == ["wandb"]


@pytest.mark.parametrize("suffix", ["", "/performance"])
def test_coreweave_profile_resolves_to_the_existing_provider(client, suffix):
    res = client.get("/providers/wandb" + suffix, follow_redirects=False)
    assert res.status_code == 301
    assert res.headers["location"] == "/providers/coreweave" + suffix
    assert '/providers/coreweave' + suffix + '>; rel="canonical"' in res.headers["link"]
    page = client.get(res.headers["location"], follow_redirects=False)
    assert page.status_code == 200
    assert "CoreWeave" in page.text
    assert 'href="/providers/wandb' not in page.text
    if not suffix:
        assert 'rel="canonical" href="https://trustedrouter.com/providers/coreweave"' in page.text


def test_only_coreweave_in_public_index_and_sitemap(client):
    sitemap = client.get("/sitemap-providers.xml")
    assert sitemap.text.count("<loc>https://trustedrouter.com/providers/coreweave</loc>") == 1
    assert "/providers/wandb" not in sitemap.text
    index = client.get("/providers")
    assert 'href="/providers/coreweave"' in index.text
    assert 'href="/providers/wandb"' not in index.text


_MODELS = (
    ("DeepSeek V4-Pro", "deepseek-ai/DeepSeek-V4-Pro", "Text", "1049k"),
    ("DeepSeek V4-Flash", "deepseek-ai/DeepSeek-V4-Flash", "Text", "1049k"),
    ("Z.AI GLM 5.2", "zai-org/GLM-5.2", "Text", "262k"),
    ("MiniMax M3", "MiniMaxAI/MiniMax-M3", "Text, Vision", "262k"),
    ("Moonshot AI Kimi K2.7 Code", "moonshotai/Kimi-K2.7-Code", "Text, Vision", "262k"),
    ("Qwen3.8 27B", "Qwen/Qwen3.8-27B", "Text, Vision", "262k"),
    ("OpenAI GPT OSS 120B", "openai/gpt-oss-120b", "Text", "131k"),
    ("IBM Granite 4.1 8B", "ibm-granite/granite-4.1-8b", "Text", "131k"),
    ("Meta Llama 3.3 70B", "meta-llama/Llama-3.3-70B-Instruct", "Text", "128k"),
    ("OpenPipe Qwen3 14B Instruct", "OpenPipe/Qwen3-14B-Instruct", "Text", "32.8k"),
)


def _model_docs_html() -> str:
    rows = "".join(
        "<tr>"
        f"<td>{label}</td><td><code>{native_id}</code></td>"
        f"<td>{modalities}</td><td>{context}</td><td>parameters</td><td>description</td>"
        "</tr>"
        for label, native_id, modalities, context in _MODELS
    )
    return (
        "<table><thead><tr>"
        "<th>Model</th><th>Model ID (for API usage)</th><th>Type</th>"
        "<th>Context Window</th><th>Parameters</th><th>Description</th>"
        f"</tr></thead><tbody>{rows}</tbody></table>"
    )


def _pricing_html() -> str:
    rows = "".join(
        "<tr class='compare-data-row'>"
        f"<th><span data-compare='row-label'>{label}</span></th>"
        f"<td>${index / 10:.2f}</td><td>${index / 5:.2f}</td>"
        f"<td>{'$0.05' if index == 3 else '-'}</td></tr>"
        for index, (label, *_rest) in enumerate(_MODELS, start=1)
    )
    return (
        "<p>Prices shown are per 1 million tokens.</p>"
        "<div class='compare-table'><table data-compare='header-table'><thead><tr>"
        "<th>Model</th><th>Input Tokens</th><th>Output Tokens</th><th>Cache Hit</th>"
        "</tr></thead></table><table data-compare='body-table'><tbody>"
        f"{rows}</tbody></table></div>"
        "<table><thead><tr><th>Model</th><th>Input / 1M</th>"
        "<th>Cached Input / 1M</th><th>Output / 1M</th></tr></thead>"
        "<tbody><tr><td>gpt-5.5</td><td>$5.50</td><td>$1.00</td>"
        "<td>$30.50</td></tr></tbody></table>"
    )


def test_wandb_parses_first_party_models_prices_and_capabilities() -> None:
    documented = wandb._parse_model_docs(_model_docs_html())
    prices = wandb._parse_prices(_pricing_html(), documented_models=documented)

    assert documented["MiniMaxAI/MiniMax-M3"]["input_modalities"] == ["text", "image"]
    assert documented["deepseek-ai/DeepSeek-V4-Pro"]["context_length"] == 1_048_576
    assert prices["z-ai/glm-5.2"] == ModelPrice(
        300_000,
        600_000,
        prompt_cached_micro_per_m=50_000,
    )
    assert prices["deepseek/deepseek-v4-pro"] == ModelPrice(100_000, 200_000)
    assert "openai/gpt-5.5" not in prices
    assert "z-ai/glm-5.3-flash" not in prices


def _coreweave_pricing_html() -> str:
    rows = []
    for index, (label, *_rest) in enumerate(_MODELS, start=1):
        # The live October layout uses repeated per-cell labels for mobile.
        # Deliberately reorder them and include its non-price training column.
        cells = (("Cache hit", "-"), ("Model", label),
                 ("Available for Post-Training", "Yes"),
                 ("Output tokens", f"${index / 5:.2f}"),
                 ("Input tokens", f"${index / 10:.2f}"))
        rows.append('<div class="kat26-pricing-table-row">' + "".join(
            '<div class="kat26-pricing-table-cell">'
            f'<div class="text-block-75">{name}</div>'
            f'<div class="text-block-73">{value}</div></div>'
            for name, value in cells
        ) + '</div>')
    return ('<p>Prices shown are per 1 million tokens.</p>'
            '<div class="kat26-pricing-table">' + "".join(rows) + '</div>')


def test_wandb_coreweave_redesign_uses_named_tariffs_not_cell_positions() -> None:
    documented = wandb._parse_model_docs(_model_docs_html())
    prices = wandb._parse_prices(_coreweave_pricing_html(), documented_models=documented)
    assert len(prices) == 10
    assert prices["deepseek/deepseek-v4-pro"] == ModelPrice(100_000, 200_000)
    assert prices["z-ai/glm-5.2"] == ModelPrice(300_000, 600_000)
    # The adjacent ARIA table must not be mistaken for hosted model tariffs.
    aria = _coreweave_pricing_html().replace("Input tokens", "Input / 1M")
    combined = wandb._parse_prices(_coreweave_pricing_html() + aria, documented_models=documented)
    assert combined == prices


@pytest.mark.parametrize("old,new", [
    ('<div class="text-block-75">Cache hit</div>', ''),
    ('<div class="text-block-73">$0.20</div>', ''),
    ('<div class="text-block-73">$0.20</div>', '<div class="text-block-73">unknown</div>'),
    ('<div class="text-block-73">-</div>', '<div class="text-block-73">$999</div>'),
    ('per 1 million tokens', 'per hour'),
])
def test_wandb_redesigned_price_rows_fail_closed(old: str, new: str) -> None:
    with pytest.raises(RuntimeError):
        wandb._parse_prices(_coreweave_pricing_html().replace(old, new, 1),
                            documented_models=wandb._parse_model_docs(_model_docs_html()))


def test_wandb_redesigned_duplicate_prices_fail_closed() -> None:
    with pytest.raises(RuntimeError, match="duplicate"):
        wandb._parse_prices(_coreweave_pricing_html() * 2,
                            documented_models=wandb._parse_model_docs(_model_docs_html()))


def test_wandb_october_public_pages_replay_exact_hosted_prices() -> None:
    fixtures = Path(__file__).parent / "fixtures/pricing"
    documented = wandb._parse_model_docs(
        (fixtures / "wandb_coreweave_models_2026-10-12.html").read_text(),
    )
    prices = wandb._parse_prices(
        (fixtures / "wandb_coreweave_prices_2026-10-12.html").read_text(),
        documented_models=documented,
    )
    assert prices["z-ai/glm-5.3-flash"] == ModelPrice(150_000, 500_000, prompt_cached_micro_per_m=50_000)
    assert prices["deepseek/deepseek-v4.1-flash"] == ModelPrice(200_000, 650_000, prompt_cached_micro_per_m=30_000)
    assert "openai/gpt-5.5" not in prices


def test_wandb_reviewed_price_label_can_precede_model_docs() -> None:
    documented = wandb._parse_model_docs(_model_docs_html())
    # Synthetic future price: tests parsing, not a published W&B rate.
    future_row = (
        "<tr class='compare-data-row'>"
        "<th><span data-compare='row-label'>Z.AI GLM 5.3 Flash</span></th>"
        "<td>$0.11</td><td>$0.22</td><td>$0.01</td></tr>"
    )
    html = _pricing_html().replace("</tbody>", future_row + "</tbody>", 1)
    prices = wandb._parse_prices(html, documented_models=documented)
    assert prices["z-ai/glm-5.3-flash"] == ModelPrice(
        110_000, 220_000, prompt_cached_micro_per_m=10_000,
    )


def test_wandb_flash_hold_survives_refresh_until_operator_lifts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.pricing.providers import _direct_openai

    model_id = "z-ai/glm-5.3-flash"
    # Fixture native ID; production must retain whichever exact ID the API returns.
    native_id = "zai-org/GLM-5.3-Flash"
    documented = wandb._parse_model_docs(_model_docs_html())
    prices = wandb._parse_prices(_pricing_html(), documented_models=documented)
    monkeypatch.setattr(wandb, "_load_model_docs", lambda: documented)
    rows = [{"id": native} for _label, native, *_rest in _MODELS]
    rows += [{"id": native_id}, {"id": "zai-org/GLM-9.9-unreviewed"}]
    monkeypatch.setenv("WANDB_API_KEY", "test-key")
    checked: list[str] = []
    flash_healthy = False
    hold_reason = "operator-hold: fixture awaiting reviewed pricing"

    def probe(**kwargs: object) -> bool:
        checked.append(str(kwargs["model"]))
        return kwargs["model"] != native_id or flash_healthy

    monkeypatch.setattr(_direct_openai, "probe_openai_chat", probe)
    catalog = DirectOpenAIProvider(
        replace(
            wandb.CATALOG.spec,
            catalog_loader=lambda _key: rows,
            price_loader=lambda: prices,
            operator_hold_reasons={model_id: hold_reason},
        ),
        manifest_path=tmp_path / "wandb.json",
    )
    for _ in range(2):
        result = catalog.fetch()
        catalog.write_provider_manifest(result)
        manifest = json.loads(catalog.manifest_path.read_text())
        by_id = {row["id"]: row for row in manifest["models"]}
        row = by_id[model_id]
        assert row["upstream_id"] == native_id
        assert row["routable"] is False
        assert row["routable_reason"] == hold_reason
        assert row["routable_reason"].startswith("operator-hold")
        assert "unresolved_since" not in row
        assert "input_token_price_per_m" not in row
        assert "output_token_price_per_m" not in row
        assert model_id not in result.prices
        assert native_id not in checked
        assert "z-ai/glm-9.9-unreviewed" not in by_id

    # A synthetic future price alone cannot lift the operator hold.
    prices[model_id] = ModelPrice(110_000, 220_000)
    result = catalog.fetch()
    catalog.write_provider_manifest(result)
    manifest = json.loads(catalog.manifest_path.read_text())
    row = next(row for row in manifest["models"] if row["id"] == model_id)
    assert row["routable"] is False
    assert row["routable_reason"].startswith("operator-hold")
    assert native_id not in checked

    # Lifting a hold requires clearing it in both spec and manifest. Reclassify
    # as awaiting-price so the preserved model must pass its first paid canary.
    catalog.spec = replace(catalog.spec, operator_hold_reasons={})
    row["routable_reason"] = "awaiting-price"
    catalog.manifest_path.write_text(json.dumps(manifest))
    result = catalog.fetch()
    catalog.write_provider_manifest(result)
    assert native_id in checked
    by_id = {row["id"]: row for row in json.loads(catalog.manifest_path.read_text())["models"]}
    assert by_id[model_id]["routable"] is False
    assert by_id[model_id]["routable_reason"] == "provider-canary-failed"

    flash_healthy = True
    result = catalog.fetch()
    catalog.write_provider_manifest(result)
    assert checked.count(native_id) == 2
    by_id = {row["id"]: row for row in json.loads(catalog.manifest_path.read_text())["models"]}
    assert by_id[model_id]["routable"] is True
    assert "routable_reason" not in by_id[model_id]
    assert "unresolved_since" not in by_id[model_id]


def test_reviewed_unpriced_models_are_discovered_but_never_canary_or_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from scripts.pricing.providers import _direct_openai

    documented = wandb._parse_model_docs(_model_docs_html())
    monkeypatch.setattr(wandb, "_load_model_docs", lambda: documented)
    monkeypatch.setenv("WANDB_API_KEY", "test-key")
    checked: list[str] = []
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: checked.append(kw["model"]) or True)
    unpriced = {
        "z-ai/glm-5.3": "zai-org/GLM-5.3",
        "deepseek/deepseek-v4.1-flash-1214": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
    }
    rows = [{"id": native} for _label, native, *_rest in _MODELS]
    rows.extend({"id": native} for native in unpriced.values())
    provider = DirectOpenAIProvider(replace(
        wandb.CATALOG.spec,
        catalog_loader=lambda _key: rows,
        price_loader=lambda: wandb._parse_prices(_pricing_html(), documented_models=documented),
    ), manifest_path=tmp_path / "wandb.json")
    result = provider.fetch()
    provider.write_provider_manifest(result)
    models = {row["id"]: row for row in json.loads(provider.manifest_path.read_text())["models"]}
    for canonical, native in unpriced.items():
        assert models[canonical]["routable"] is False
        assert models[canonical]["routable_reason"] == "price-unavailable"
        assert canonical not in result.prices
        assert native not in checked
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)
    routable, unresolved, classified, new_unresolved = check_price_coverage._manifest_provider_model_state("wandb")
    for model_id in (*unpriced.keys(), *unpriced.values()):
        assert model_id in classified
        assert model_id not in routable | unresolved | new_unresolved


def test_wandb_rejects_layout_or_catalog_collapse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(RuntimeError, match="fewer than 10"):
        wandb._parse_model_docs("<table></table>")
    documented = wandb._parse_model_docs(_model_docs_html())
    with pytest.raises(RuntimeError, match="fewer than 10"):
        wandb._parse_prices(
            "<p>Prices shown are per 1 million tokens.</p><table></table>",
            documented_models=documented,
        )
    bad_context = _model_docs_html().replace("1049k", "2m", 1)
    with pytest.raises(RuntimeError, match="unsupported context window"):
        wandb._parse_model_docs(bad_context)
    with pytest.raises(RuntimeError, match="per-million-token units"):
        wandb._parse_prices(
            _pricing_html().replace("Prices shown are per 1 million tokens.", ""),
            documented_models=documented,
        )
    monkeypatch.setattr(wandb, "_load_model_docs", lambda: documented)
    with pytest.raises(RuntimeError, match="fewer than 10"):
        wandb._normalize_rows([{"id": "deepseek-ai/DeepSeek-V4-Pro"}])


def test_wandb_is_prepaid_standard_privacy_and_hourly_discovered() -> None:
    assert wandb.SLUG in PROVIDER_SLUGS
    assert wandb.SLUG in GATEWAY_PREPAID_PROVIDER_SLUGS
    provider = PROVIDERS[wandb.SLUG]
    assert provider.supports_prepaid is True
    assert provider.supports_byok is False
    assert provider.provider_zero_data_retention is False
    assert provider.provider_confidential_compute is False
    assert provider.provider_e2ee is False
    assert default_provider_secret_ref(wandb.SLUG) == "env://WANDB_API_KEY"


def test_wandb_manifest_is_priced_and_preserves_exact_upstream_ids() -> None:
    raw = json.loads(wandb.MANIFEST_PATH.read_text(encoding="utf-8"))
    assert raw["provider"] == wandb.SLUG
    assert raw["model_count"] >= 20
    rows = {row["id"]: row for row in raw["models"]}
    # GLM 5.3 Flash's operator hold is lifted in code. What W&B lists for it
    # today is test_wandb_lists_glm_5_3_flash_at_its_native_id_with_its_window_and_prices.
    assert "z-ai/glm-5.3-flash" not in wandb.CATALOG.spec.operator_hold_reasons
    assert all(row["upstream_id"] for row in rows.values())
    for row in rows.values():
        if row.get("routable_reason") == "price-unavailable":
            assert row["routable"] is False
            assert "input_token_price_per_m" not in row
            assert "output_token_price_per_m" not in row
        else:
            assert row["input_token_price_per_m"] > 0
            assert row["output_token_price_per_m"] > 0
    assert any(row["upstream_id"] != model_id for model_id, row in rows.items())
    # A routable row is routed once, at its exact upstream ID; a row the refresh
    # tombstoned, or one a scheduled retirement has taken off at the catalog's
    # clock, is not. The immutable DeepSeek releases are offered only through
    # the registry's release leaves, never by a manifest row alone.
    release_leaves = {DEEPSEEK_V4_PRO_0423_MODEL_ID, DEEPSEEK_V4_PRO_0813_MODEL_ID}
    built = catalog_vehicles.registry_endpoints()
    for model_id, row in rows.items():
        if model_id in release_leaves:
            continue
        endpoints = [
            endpoint
            for endpoint in endpoints_for_model(model_id)
            if endpoint.provider == wandb.SLUG and endpoint.id in built
        ]
        if (
            wandb.SLUG in PREPAID_PROVIDER_HOLD_REASONS  # prepaid-only provider
            or row.get("routable") is False
            or provider_model_retired(wandb.SLUG, model_id, row["upstream_id"])
        ):
            assert endpoints == [], model_id
        else:
            assert len(endpoints) == 1, model_id
            assert endpoints[0].upstream_id == row["upstream_id"]


@pytest.mark.provider_health
def test_wandb_lists_glm_5_3_flash_at_its_native_id_with_its_window_and_prices() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    rows = {row["id"]: row for row in json.loads(wandb.MANIFEST_PATH.read_text())["models"]}
    flash = rows["z-ai/glm-5.3-flash"]
    assert flash["upstream_id"] == "zai-org/GLM-5.3-Flash"
    assert flash["input_modalities"] == ["text", "image"]
    assert flash["context_length"] == 1_048_576
    assert flash["cached_input_token_price_per_m"] > 0


@pytest.mark.provider_health
def test_wandb_serves_glm_5_3_flash() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    rows = {row["id"]: row for row in json.loads(wandb.MANIFEST_PATH.read_text())["models"]}
    flash = rows["z-ai/glm-5.3-flash"]
    assert why_dark(flash) or (flash.get("routable") is not False and "routable_reason" not in flash)
