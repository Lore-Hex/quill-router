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
from scripts.pricing.parsers import streamlake as streamlake_parser
from scripts.pricing.providers import atlas_cloud, inceptron, morph, streamlake
from scripts.pricing.refresh import _PRICING_RESULT_PROVIDER_ALIASES, PROVIDER_SLUGS
from tests import catalog_vehicles
from trusted_router.catalog import (
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    MODEL_ENDPOINTS,
    PROVIDERS,
)
from trusted_router.provider_contracts import PREPAID_PROVIDER_HOLD_REASONS
from trusted_router.provider_lifecycle import provider_model_retired

ROOT = Path(__file__).resolve().parents[1]


def test_provider_owned_pricing_parsers_use_integer_microdollars() -> None:
    streamlake_prices = streamlake_parser.parse(
        (ROOT / "tests/fixtures/pricing/streamlake.html").read_text(
            encoding="utf-8"
        )
    )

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


def _morph_upstreams(monkeypatch, listed, rates):
    """Morph's authenticated model list and its public JSON price feed."""
    def catalog(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == morph.MODELS_URL
        return httpx.Response(200, json={"data": listed})

    monkeypatch.setenv("MORPH_API_KEY", "test-only")
    monkeypatch.setattr(morph.httpx, "HTTPTransport", lambda **kw: httpx.MockTransport(catalog))
    monkeypatch.setattr(morph, "fetch_json", lambda url, **kw: {"data": rates})
    monkeypatch.setattr(morph, "_DISCOVERED_MANIFEST_ROWS", {})


def test_morph_batch_rows_never_price_the_interactive_model(monkeypatch):
    rows = [_morph_rate(variant="batch", output_modalities=[]), _morph_rate()]
    monkeypatch.setattr(morph, "fetch_json", lambda url, **kw: {"data": rows})
    active = {"morph-dsv41flash-1214"}
    prices, held = morph._live_prices(active)
    assert not held
    assert prices == {"deepseek/deepseek-v4.1-flash-1214": ModelPrice(100000, 400000, prompt_cached_micro_per_m=3000)}
    rows[-1]["is_ready"] = False
    assert morph._live_prices(active)[1] == set(prices)
    rows[-1]["is_ready"] = True
    rows.append(_morph_rate())
    with pytest.raises(ValueError, match="duplicate"):
        morph._live_prices(active)
    rows.pop()
    rows[-1]["input_modalities"][0]["pricing"][0]["unit"] = "million"
    with pytest.raises(ValueError, match="token pricing"):
        morph._live_prices(active)


_MORPH_OFFERS = ("morph-dsv41flash-1017", "morph-ergo", "morph-qwen4-35b-a3b", "morph-v3-fast")


def _refresh_morph(monkeypatch, path, rates, listed=_MORPH_OFFERS):
    _morph_upstreams(monkeypatch, [{"id": native} for native in listed], rates)
    monkeypatch.setattr(morph, "MANIFEST_PATH", path)
    monkeypatch.setattr(morph, "probe_openai_chat", lambda **kw: True)
    result = morph.fetch()
    morph.write_provider_manifest(result)
    return result, {row["id"]: row for row in json.loads(path.read_text())["models"]}


def test_morph_model_without_a_rate_is_delisted_not_repriced(monkeypatch, tmp_path) -> None:
    """Morph kept listing Flash 1017 after its JSON feed dropped the price. A
    checked-in price then published instead, and the spike gate held every Morph row."""
    path = tmp_path / "morph.json"
    path.write_text(json.dumps({"models": []}))
    gone = "deepseek/deepseek-v4.1-flash-1017"
    _, before = _refresh_morph(monkeypatch, path, [_morph_rate(native) for native in _MORPH_OFFERS])
    assert before[gone].get("routable", True)

    rates = [_morph_rate(native) for native in _MORPH_OFFERS[1:]]
    rates[0]["input_modalities"][0]["pricing"][0]["cost_usd"] = "0.00000015"
    result, first = _refresh_morph(monkeypatch, path, rates)
    assert gone not in result.prices
    assert first[gone]["missing_since"] and first[gone].get("routable", True)
    assert first[gone]["input_token_price_per_m"] == before[gone]["input_token_price_per_m"]
    assert first["amazon/ergo"]["input_token_price_per_m"] == 150_000

    _, second = _refresh_morph(monkeypatch, path, rates)
    assert (second[gone]["routable"], second[gone]["routable_reason"]) == (False, "delisted-upstream")
    assert all(row.get("routable", True) for mid, row in second.items() if mid != gone)

    _, back = _refresh_morph(monkeypatch, path, [_morph_rate(native) for native in _MORPH_OFFERS])
    assert back[gone]["routable"] is True and "missing_since" not in back[gone]


@pytest.mark.parametrize("rates", [
    [], [_morph_rate("other")], [_morph_rate("morph-ergo")],
    [_morph_rate("morph-ergo"), _morph_rate("morph-v3-fast")],
], ids=["empty", "none-of-ours", "one-of-four", "half"])
def test_morph_broken_price_feed_fails_instead_of_delisting(monkeypatch, tmp_path, rates) -> None:
    path = tmp_path / "morph.json"
    path.write_text(json.dumps({"models": []}))
    _refresh_morph(monkeypatch, path, [_morph_rate(native) for native in _MORPH_OFFERS])
    published = path.read_text()
    for _ in range(2):
        with pytest.raises((ValueError, RuntimeError), match="price feed|empty pricing"):
            _refresh_morph(monkeypatch, path, rates)
    assert path.read_text() == published


def test_morph_models_off_sale_do_not_hide_a_broken_feed(monkeypatch, tmp_path) -> None:
    """Three of five live routes lost their rate; three priced but not-ready
    models must not make that look like a minority."""
    live = ("morph-ergo", "morph-qwen4-35b-a3b", "morph-v3-fast", "morph-v3-large", "morph-dsv41flash-1214")
    dark = ("morph-dsv4flash", "morph-glm52-744b", "morph-dsv41flash-1017")
    path = tmp_path / "morph.json"
    path.write_text(json.dumps({"models": [
        {"id": morph._NATIVE_TO_MODEL_ID[native], "routable": native in live} for native in live + dark
    ]}))
    monkeypatch.setattr(morph, "MANIFEST_PATH", path)
    rates = [_morph_rate(native) for native in live[3:]] + [_morph_rate(native, is_ready=False) for native in dark]
    monkeypatch.setattr(morph, "fetch_json", lambda url, **kw: {"data": rates})
    with pytest.raises(ValueError, match="lacks 3 of 5"):
        morph._live_prices({*live, *dark})


def test_morph_feed_shrinking_each_refresh_cannot_delist_half_the_offers(monkeypatch, tmp_path) -> None:
    offers = (*_MORPH_OFFERS, "morph-v3-large")
    path = tmp_path / "morph.json"
    path.write_text(json.dumps({"models": []}))
    _refresh_morph(monkeypatch, path, [_morph_rate(native) for native in offers], offers)
    for _ in range(2):
        _, rows = _refresh_morph(monkeypatch, path, [_morph_rate(native) for native in offers[2:]], offers)
    assert [row.get("routable", True) for row in rows.values()].count(False) == 2
    published = path.read_text()
    for _ in range(2):
        with pytest.raises(ValueError, match="lacks 3 of 5"):
            _refresh_morph(monkeypatch, path, [_morph_rate(native) for native in offers[3:]], offers)
    assert path.read_text() == published


@pytest.mark.parametrize(("extra", "status", "link"), [
    ({"has_more": True}, 200, None), ({"page": 1, "total_pages": 1, "next_page": 2}, 200, None),
    ({"total_count": "5"}, 200, None), ({"total_count": "5", "next_cursor": "two"}, 200, None),
    ({}, 206, None), ({}, 200, '<?page=2>; rel="next"'), ({}, 200, '<?page=2>; rel="Next last"'),
])
def test_morph_price_feed_that_may_be_partial_is_refused(monkeypatch, extra, status, link) -> None:
    from scripts.pricing import base

    seen = []

    def serve(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={**extra, "data": [_morph_rate("morph-ergo")]},
                              headers={"Link": link} if link else {})

    monkeypatch.setattr(base, "_provider_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(serve)))
    with pytest.raises(ValueError, match="only part of the list|not one plain list"):
        morph._live_prices({"morph-ergo"})
    assert len(seen) == 1


def test_morph_unrelated_link_header_is_not_a_next_page(monkeypatch) -> None:
    from scripts.pricing import base

    transport = httpx.MockTransport(lambda _: httpx.Response(
        200, json={"data": [_morph_rate("morph-ergo")]}, headers={"Link": '</_next/font.woff2>; rel="preload"; as="font"'}))
    monkeypatch.setattr(base, "_provider_client", lambda **kw: httpx.Client(transport=transport))
    assert set(morph._live_prices({"morph-ergo"})[0]) == {"amazon/ergo"}


@pytest.mark.parametrize("bad", [None, "", 7])
def test_morph_model_list_row_without_an_id_is_refused(monkeypatch, bad) -> None:
    _morph_upstreams(monkeypatch, [{"id": "morph-ergo"}, {"id": bad}], [_morph_rate("morph-ergo")])
    with pytest.raises(ValueError, match="model list has a row without"):
        morph.fetch()


@pytest.mark.parametrize("bad", [None, "", " ", 7])
def test_morph_price_row_without_an_id_is_refused(monkeypatch, bad) -> None:
    rows = [_morph_rate("morph-ergo"), {**_morph_rate("morph-v3-fast"), "id": bad}]
    monkeypatch.setattr(morph, "fetch_json", lambda url, **kw: {"data": rows})
    with pytest.raises(ValueError, match="without a model ID"):
        morph._live_prices({"morph-ergo", "morph-v3-fast"})


@pytest.mark.parametrize("listed", [True, False])
def test_morph_ergo_discovery_requires_live_listing(monkeypatch: pytest.MonkeyPatch, listed: bool) -> None:
    rows = [{"id": "morph-v3-fast"}]
    if listed:
        rows.append({"id": "morph-ergo", "supported_parameters": ["tools", "reasoning"]})
    _morph_upstreams(monkeypatch, rows, [_morph_rate("morph-v3-fast"), _morph_rate("morph-ergo")])
    monkeypatch.setattr(morph, "probe_openai_chat", lambda **kw: True)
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
    model = "qwen/qwen4-35b-a3b"
    native = "morph-qwen4-35b-a3b"
    path = tmp_path / "morph.json"
    path.write_text(json.dumps({"models": [{"id": "morph/morph-v3-fast"}, {"id": model, "routable": False,
                                            "routable_reason": "provider-canary-failed"}]}))
    ids = ["morph-v3-fast", native] if listed else ["morph-v3-fast"]
    _morph_upstreams(monkeypatch, [{"id": i} for i in ids], [_morph_rate("morph-v3-fast"), _morph_rate(native)])
    monkeypatch.setattr(morph, "MANIFEST_PATH", path)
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


@pytest.mark.live_catalog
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
        if slug in PREPAID_PROVIDER_HOLD_REASONS:
            assert slug not in route_providers, slug  # none of these takes a customer key
        else:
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
    assert {"inceptron", "morph", "atlas-cloud"} - set(PREPAID_PROVIDER_HOLD_REASONS) <= route_providers


@pytest.mark.live_catalog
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
