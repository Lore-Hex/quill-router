from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.manifest import (
    set_manifest_canary_state,
    set_manifest_model_canary_states,
)
from scripts.pricing.openai_catalog import discover_openai_chat_catalog
from scripts.pricing.parsers import morph as morph_parser
from scripts.pricing.parsers import streamlake as streamlake_parser
from scripts.pricing.providers import atlas_cloud, inceptron, morph, streamlake
from scripts.pricing.refresh import _PRICING_RESULT_PROVIDER_ALIASES, PROVIDER_SLUGS
from tests import catalog_vehicles
from trusted_router.catalog import (
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    MODEL_ENDPOINTS,
    PROVIDERS,
)
from trusted_router.provider_lifecycle import provider_model_retired

ROOT = Path(__file__).resolve().parents[1]


def test_provider_owned_pricing_parsers_use_integer_microdollars() -> None:
    morph_prices = morph_parser.parse(
        (ROOT / "tests/fixtures/pricing/morph.html").read_text(encoding="utf-8")
    )
    streamlake_prices = streamlake_parser.parse(
        (ROOT / "tests/fixtures/pricing/streamlake.html").read_text(
            encoding="utf-8"
        )
    )

    assert morph_prices["z-ai/glm-5.2"] == {
        "prompt_micro_per_m": 1_100_000,
        "completion_micro_per_m": 4_100_000,
    }
    assert morph_prices["qwen/qwen3.5-397b-a17b"] == {
        "prompt_micro_per_m": 500_000,
        "prompt_cached_micro_per_m": 300_000,
        "completion_micro_per_m": 3_500_000,
    }
    assert streamlake_prices["kwaipilot/kat-coder-pro-v2.5"] == {
        "prompt_micro_per_m": 740_000,
        "completion_micro_per_m": 2_960_000,
        "prompt_cached_micro_per_m": 150_000,
    }


def test_streamlake_parser_isolates_model_rows_on_live_one_line_page() -> None:
    from scripts.pricing.base import normalize_parser_input

    table = (
        '<table><tr><th>Model</th><th>Input Price</th><th>Output Price</th><th>Cache Read</th></tr>'
        '<tr><td>KAT-Coder-Pro-V2.5</td><td>$0.74</td><td>$2.96</td><td>$0.15</td></tr>'
        '<tr><td>Package 7</td><td>$999.9</td></tr></table>'
    )
    live_page_shape = normalize_parser_input(
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps({"props": {"pageProps": {"content": table}}}) + '</script>'
    )

    assert streamlake_parser.parse(live_page_shape) == {
        "kwaipilot/kat-coder-pro-v2.5": {
            "prompt_micro_per_m": 740_000,
            "completion_micro_per_m": 2_960_000,
            "prompt_cached_micro_per_m": 150_000,
        }
    }


def test_morph_checkpoint_fallback_covers_published_live_chat_catalog() -> None:
    prices = morph_parser.parse("Vercel Security Checkpoint")

    assert set(prices) == set(morph_parser.MODEL_IDS.values())
    assert prices["morph/morph-v3-fast"] == {
        "prompt_micro_per_m": 800_000,
        "completion_micro_per_m": 1_200_000,
    }
    assert prices["qwen/qwen3.5-397b-a17b"]["prompt_cached_micro_per_m"] == 300_000


def _morph_rate(native="morph-dsv41flash-1214", **overrides):
    return {
        "id": native, "is_ready": True, "hugging_face_id": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
        "input_modalities": [{"type": "text", "pricing": [
            {"type": "prompt", "unit": "token", "cost_usd": "0.0000001"},
            {"type": "cached_prompt", "unit": "token", "cost_usd": "0.000000003"},
            {"type": "cache_write", "unit": "token", "cost_usd": "0"},
        ]}],
        "output_modalities": [{"type": "text", "pricing": [
            {"type": "completion", "unit": "token", "cost_usd": "0.0000004"},
        ]}],
        **overrides,
    }


def test_morph_api_is_primary_and_batch_never_overrides_it(monkeypatch):
    rows = [_morph_rate(variant="batch", output_modalities=[]), _morph_rate()]
    monkeypatch.setattr(morph, "fetch_json", lambda url: {"data": rows})
    monkeypatch.setattr(morph, "fetch_provider", lambda **kwargs: pytest.fail("unexpected HTML fetch"))
    active = {"morph-dsv41flash-1214"}
    prices, fallback, held = morph._live_prices(active)
    assert not fallback and not held
    assert prices == {"deepseek/deepseek-v4.1-flash-1214": ModelPrice(100000, 400000, prompt_cached_micro_per_m=3000)}
    rows.append(_morph_rate())
    with pytest.raises(ValueError, match="duplicate"):
        morph._live_prices(active)
    rows.pop()
    rows[-1]["input_modalities"][0]["pricing"][0]["unit"] = "million"
    with pytest.raises(ValueError, match="token pricing"):
        morph._live_prices(active)


def test_morph_page_only_supplies_missing_ids(monkeypatch):
    monkeypatch.setattr(morph, "fetch_json", lambda url: {"data": [_morph_rate(is_ready=False)]})
    legacy = "morph/morph-v3-fast"
    flash = "deepseek/deepseek-v4.1-flash-1214"
    monkeypatch.setattr(morph, "fetch_provider", lambda **kw: ProviderPricingResult(
        "morph", {legacy: ModelPrice(800000, 1200000), flash: ModelPrice(800000, 1200000)}, "parser",
    ))
    prices, fallback, held = morph._live_prices({"morph-v3-fast", "morph-dsv41flash-1214"})
    assert fallback == {legacy}
    assert prices[flash].prompt_micro_per_m == 100000
    assert held == {flash}


def test_morph_ergo_native_id_and_pricing() -> None:
    assert morph.UPSTREAM_ID_MAP["amazon/ergo"] == "morph-ergo"
    html = "<table><tr><td>morph-ergo</td><td>$1.00/1M</td><td>$0.03/1M</td><td>$3.00/1M</td></tr></table>"
    for source in (html, "Vercel Security Checkpoint"):
        assert morph_parser.parse(source)["amazon/ergo"] == {
            "prompt_micro_per_m": 1_000_000,
            "prompt_cached_micro_per_m": 30_000,
            "completion_micro_per_m": 3_000_000,
        }


@pytest.mark.parametrize("listed", [True, False])
def test_morph_ergo_discovery_requires_live_listing(monkeypatch: pytest.MonkeyPatch, listed: bool) -> None:
    monkeypatch.setenv("MORPH_API_KEY", "test-only")
    monkeypatch.setattr(morph, "fetch_json", lambda url: {"data": [_morph_rate("other")]})
    monkeypatch.setattr(morph, "_DISCOVERED_MANIFEST_ROWS", {})
    prices = {
        model_id: ModelPrice(**fields)
        for model_id, fields in morph_parser.parse("Vercel Security Checkpoint").items()
    }
    monkeypatch.setattr(morph, "fetch_provider", lambda **kw: ProviderPricingResult(
        slug="morph", prices=prices, source="parser", fetched_url=morph.URL,
    ))
    def catalog(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == morph.MODELS_URL
        rows = [{"id": "morph-v3-fast"}]
        if listed:
            rows.append({"id": "morph-ergo", "supported_parameters": ["tools", "reasoning"]})
        return httpx.Response(200, json={"data": rows})

    monkeypatch.setattr(morph.httpx, "HTTPTransport", lambda **kw: httpx.MockTransport(catalog))
    result = morph.fetch()
    assert ("amazon/ergo" in result.prices) is listed
    assert ("amazon/ergo" in morph._DISCOVERED_MANIFEST_ROWS) is listed
    if listed:
        row = morph._DISCOVERED_MANIFEST_ROWS["amazon/ergo"]
        assert (row["upstream_id"], row["context_length"], row["max_output_tokens"]) == (
            "morph-ergo", 1_048_576, 131_072,
        )
        assert row["supported_parameters"] == ["tools", "reasoning"]


@pytest.mark.parametrize(("listed", "passes"), [(False, False), (True, False), (True, True)])
def test_morph_qwen4_needs_listing_price_and_inference(monkeypatch, tmp_path, listed, passes) -> None:
    monkeypatch.setattr(morph, "fetch_json", lambda url: {"data": [_morph_rate("other")]})
    model = "qwen/qwen4-35b-a3b"
    native = "morph-qwen4-35b-a3b"
    path = tmp_path / "morph.json"
    path.write_text(json.dumps({"models": [{"id": "morph/morph-v3-fast"}, {"id": model, "routable": False,
                                            "routable_reason": "provider-canary-failed"}]}))
    monkeypatch.setenv("MORPH_API_KEY", "test-only")
    monkeypatch.setattr(morph, "MANIFEST_PATH", path)
    monkeypatch.setattr(morph, "_DISCOVERED_MANIFEST_ROWS", {})
    prices = {k: ModelPrice(**v) for k, v in morph_parser.parse("Vercel Security Checkpoint").items()}
    monkeypatch.setattr(morph, "fetch_provider", lambda **kw: ProviderPricingResult("morph", prices, "api"))
    ids = ["morph-v3-fast", native] if listed else ["morph-v3-fast"]
    monkeypatch.setattr(morph.httpx, "HTTPTransport", lambda **kw: httpx.MockTransport(
        lambda request: httpx.Response(200, json={"data": [{"id": i} for i in ids]})))
    calls = []

    def probe(**kwargs):
        calls.append(kwargs["model"])
        assert kwargs["require_usage"] and kwargs["require_model_match"] and kwargs["require_message"]
        return passes

    monkeypatch.setattr(morph, "probe_openai_chat", probe)
    result = morph.fetch()
    assert calls == ([native] if listed else [])
    assert (model in result.prices) == listed
    if listed:
        morph.write_provider_manifest(result)
        row = next(r for r in json.loads(path.read_text())["models"] if r["id"] == model)
        assert row["upstream_id"] == native
        assert row.get("routable", True) is passes
        assert row.get("routable_reason") == (None if passes else "provider-canary-failed")


def test_openai_catalog_preserves_exact_ids_and_filters_non_text_output() -> None:
    upstream_ids: dict[str, str] = {}
    prices, rows = discover_openai_chat_catalog(
        [
            {
                "id": "Vendor/Exact-Model",
                "name": "Exact model",
                "context_length": 262_144,
                "max_output_tokens": 8_192,
                "output_modalities": ["text"],
                "pricing": {
                    "prompt": "0.0000005",
                    "completion": "0.0000035",
                    "input_cache_reads": "0.0000003",
                },
            },
            {
                "id": "Vendor/Image-Only",
                "output_modalities": ["image"],
                "pricing": {"prompt": "0.000001", "completion": "0.000001"},
            },
        ],
        explicit_map={"Vendor/Exact-Model": "vendor/exact-model"},
        upstream_id_map=upstream_ids,
    )

    assert prices == {
        "vendor/exact-model": ModelPrice(
            prompt_micro_per_m=500_000,
            completion_micro_per_m=3_500_000,
            prompt_cached_micro_per_m=300_000,
        )
    }
    assert rows["vendor/exact-model"]["upstream_id"] == "Vendor/Exact-Model"
    assert rows["vendor/exact-model"]["context_length"] == 262_144
    assert upstream_ids == {"vendor/exact-model": "Vendor/Exact-Model"}


def test_wave2_provider_privacy_and_gateway_registration() -> None:
    slugs = {"inceptron", "morph", "atlas-cloud", "streamlake"}
    assert slugs.issubset(GATEWAY_PREPAID_PROVIDER_SLUGS)
    assert PROVIDERS["inceptron"].provider_zero_data_retention is True
    assert PROVIDERS["inceptron"].stores_content is False
    for slug in slugs:
        assert PROVIDERS[slug].supports_prepaid is True
        assert PROVIDERS[slug].supports_byok is False
    for slug in {"morph", "atlas-cloud", "streamlake"}:
        assert PROVIDERS[slug].provider_zero_data_retention is not True


def test_wave2_manifests_publish_only_live_eligible_routes() -> None:
    manifests = {
        provider.SLUG: json.loads(provider.MANIFEST_PATH.read_text(encoding="utf-8"))
        for provider in (inceptron, morph, atlas_cloud, streamlake)
    }
    assert all(raw["models"] for raw in manifests.values())
    atlas_image_rows = [
        row
        for row in manifests["atlas-cloud"]["models"]
        if "image" in row["upstream_id"].casefold()
    ]
    native_images = [row for row in atlas_image_rows if row["id"] in atlas_cloud.ATLAS_IMAGES]
    assert {row["id"]: row["upstream_id"] for row in native_images} == atlas_cloud.ATLAS_IMAGES
    assert all(row["endpoints"] == ["images"] and row["model_type"] == "image"
               and row["fixed_output_price_microdollars"] == {"1k": 85_714} for row in native_images)
    legacy = [row for row in atlas_image_rows if row["id"] not in atlas_cloud.ATLAS_IMAGES]
    assert legacy
    assert all(
        row.get("routable") is False
        and row.get("routable_reason") == "delisted-upstream"
        for row in legacy
    )
    assert all(row["upstream_id"] for raw in manifests.values() for row in raw["models"])
    built = catalog_vehicles.registry_endpoints()
    route_providers = {endpoint.provider for endpoint in built.values()}
    # A provider publishes routes while its manifest has a routable row; one
    # the refresh tombstoned entirely is simply not expected.
    for slug in ("inceptron", "morph", "atlas-cloud"):
        live_rows = [row for row in manifests[slug]["models"] if row.get("routable") is not False]
        assert slug in route_providers or not live_rows, slug
    streamlake_route_models = {
        endpoint.model_id
        for endpoint in built.values()
        if endpoint.provider == "streamlake"
    }
    streamlake_manifest_models = {
        row["id"]
        for row in manifests["streamlake"]["models"]
        if row.get("routable") is not False
        and not provider_model_retired("streamlake", row["id"], row["upstream_id"])
        # Release-specific leaves deliberately retain their reviewed route set.
        and row["id"] != "deepseek/deepseek-v4-pro-0813"
    }
    assert streamlake_route_models == streamlake_manifest_models
    assert all(
        row.get("routable") is not False or row.get("routable_reason")
        for row in manifests["streamlake"]["models"]
    )


@pytest.mark.provider_health
def test_wave2_providers_serve_routes() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    route_providers = {endpoint.provider for endpoint in MODEL_ENDPOINTS.values()}
    assert {"inceptron", "morph", "atlas-cloud"} <= route_providers


def test_wave2_exact_upstream_ids_are_committed() -> None:
    inceptron_rows = {
        row["id"]: row
        for row in json.loads(inceptron.MANIFEST_PATH.read_text())["models"]
    }
    atlas_rows = {
        row["id"]: row
        for row in json.loads(atlas_cloud.MANIFEST_PATH.read_text())["models"]
    }
    assert (
        inceptron_rows["moonshotai/kimi-k2.7-code"]["upstream_id"]
        == "moonshotai/Kimi-K2.7-Code"
    )
    assert atlas_rows["z-ai/glm-5.2"]["upstream_id"] == "zai-org/glm-5.2"


def test_streamlake_canary_state_is_machine_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_path = tmp_path / "streamlake.json"
    manifest_path.write_text(
        json.dumps({"provider": "streamlake", "models": []}) + "\n",
        encoding="utf-8",
    )
    model_id = "kwaipilot/kat-coder-pro-v2"
    monkeypatch.setattr(streamlake.CATALOG, "manifest_path", manifest_path)
    monkeypatch.setattr(streamlake.CATALOG, "_fetched", True)
    monkeypatch.setattr(
        streamlake.CATALOG,
        "discovered_rows",
        {
            model_id: {
                "id": model_id,
                "upstream_id": "kat-coder-pro-v2",
                "display_name": "KAT Coder Pro V2",
                "routable": False,
                "routable_reason": "provider-canary-failed",
            }
        },
    )
    result = ProviderPricingResult(
        slug="streamlake",
        prices={model_id: ModelPrice(300_000, 1_200_000)},
        source="html",
        fetched_url=streamlake.URL,
    )

    streamlake.write_provider_manifest(result)
    dark = json.loads(manifest_path.read_text())["models"][0]
    assert dark["routable"] is False
    assert dark["routable_reason"] == "provider-canary-failed"

    streamlake.CATALOG.discovered_rows[model_id]["routable"] = True
    streamlake.CATALOG.discovered_rows[model_id].pop("routable_reason")
    streamlake.write_provider_manifest(result)
    healthy = json.loads(manifest_path.read_text())["models"][0]
    assert healthy["routable"] is True
    assert "routable_reason" not in healthy


def test_canary_state_preserves_unrelated_operator_holds(tmp_path: Path) -> None:
    manifest_path = tmp_path / "provider.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "example",
                "models": [
                    {
                        "id": "example/held",
                        "routable": False,
                        "routable_reason": "operator-hold",
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    set_manifest_canary_state(manifest_path, healthy=False)
    set_manifest_canary_state(manifest_path, healthy=True)

    row = json.loads(manifest_path.read_text())["models"][0]
    assert row["routable"] is False
    assert row["routable_reason"] == "operator-hold"


def test_model_canary_state_is_scoped_and_preserves_operator_holds(
    tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "provider.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "example",
                "models": [
                    {
                        "id": "example/healthy",
                        "routable": False,
                        "routable_reason": "provider-canary-failed",
                    },
                    {"id": "example/failed"},
                    {"id": "example/held", "routable": False, "routable_reason": "operator-hold"},
                    {"id": "example/unchecked"},
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    set_manifest_model_canary_states(
        manifest_path,
        checked_model_ids={"example/healthy", "example/failed", "example/held"},
        healthy_model_ids={"example/healthy"},
    )

    by_id = {
        row["id"]: row for row in json.loads(manifest_path.read_text(encoding="utf-8"))["models"]
    }
    assert "routable" not in by_id["example/healthy"]
    assert by_id["example/failed"]["routable_reason"] == "provider-canary-failed"
    assert by_id["example/held"]["routable_reason"] == "operator-hold"
    assert "routable" not in by_id["example/unchecked"]


def test_model_canary_state_rejects_unchecked_healthy_models(tmp_path: Path) -> None:
    manifest_path = tmp_path / "provider.json"
    manifest_path.write_text('{"models": []}\n', encoding="utf-8")

    with pytest.raises(ValueError, match="subset"):
        set_manifest_model_canary_states(
            manifest_path,
            checked_model_ids={"example/checked"},
            healthy_model_ids={"example/unchecked"},
        )


def test_wave2_hourly_refresh_and_secret_wiring_are_complete() -> None:
    assert {"inceptron", "morph", "atlas_cloud"}.issubset(
        PROVIDER_SLUGS
    )
    assert _PRICING_RESULT_PROVIDER_ALIASES["atlas_cloud"] == ("atlas-cloud",)

    secrets = (ROOT / "scripts/deploy/secrets.sh").read_text(encoding="utf-8")
    workflow = (ROOT / ".github/workflows/refresh-prices.yml").read_text(
        encoding="utf-8"
    )
    for env_name, secret_name in {
        "INCEPTRON_API_KEY": "trustedrouter-inceptron-api-key",
        "MORPH_API_KEY": "trustedrouter-morph-api-key",
        "ATLAS_CLOUD_API_KEY": "trustedrouter-atlas-cloud-api-key",
    }.items():
        assert f'ensure_secret_from_env_file "{env_name}" "{secret_name}"' in secrets
        assert f'grant_tr_deploy_secret_access "{secret_name}"' in secrets
        assert f"{env_name}:{secret_name}" in workflow


def test_retired_streamlake_models_do_not_disable_provider_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.pricing import refresh

    attempted: list[str] = []

    def fetch_one(slug: str) -> tuple[str, ProviderPricingResult, None]:
        attempted.append(slug)
        return slug, ProviderPricingResult(slug=slug, source="api", prices={}), None

    monkeypatch.setattr(refresh, "_fetch_one", fetch_one)
    results, failures = refresh._fetch_all_providers()

    assert failures == []
    assert len(results) == len(refresh.PROVIDER_SLUGS)
    assert set(attempted) == set(refresh.PROVIDER_SLUGS)
    assert "streamlake" in attempted
    assert "streamlake" in refresh._SELF_HEALING_PARSER_SLUGS
    for native in ("kat-coder-pro-v2", "kat-coder-air-v2.5", "kat-coder-pro-v2.5"):
        assert provider_model_retired("streamlake", f"kwaipilot/{native}", native)
    assert not provider_model_retired("streamlake", "z-ai/glm-5.3-flash", "GLM-5.3-Flash")
