from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.pricing.providers import byteplus
from tests.provider_holds import row_taken_down_by_refresh

# Exact cells from BytePlus's standard and video tables (2026-10-03).
# Deliberately include a cheaper Flex section so it cannot become the tariff.
MD = """
## Online inference (standard)
|**Model ID**|**Pricing tiers**|**Input**|**Audio**|**Storage**|**Cache**|**Cache audio**|**Output**|
|---|---|---|---|---|---|---|---|
|dola-seed-2-1-turbo|Prompt length [0, 256]|0.5|-|0.0083|0.1|-|2.5|
|seed-2-0-pro-260328|Prompt length [0, 128]|0.50|-|0.0083|0.10|-|3.00|
||Prompt length (128, 256]|1.00|-|0.0083|0.20|-|6.00|
|deepseek-v4-1-flash-260910|Off-peak hours|0.15|-|0.0083|0.003|-|0.60|
||Peak hours|0.30|-|0.0083|0.006|-|1.20|
## Online inference (Flex)
|dola-seed-2-1-turbo|Prompt length [0, 256]|0.25|-|0.1|-|1.25|
# Video generation models
## Pricing
|**Model ID**|**Online inference**|**Offline inference**|
|---|---|---|
|dreamina-seedance-2-5-260628<br><br>> Details|* For 480p and 720p outputs:<br><br> * Input without video: 10.70<br><br> * Input with video: 6.40<br><br>* For 1080p outputs:<br><br> * Input without video: (Original) 11.7 `Time limited 28% off`<br><br> * Input with video: (Original) 7.0 `Time limited 28% off`|Not supported yet|
|dreamina-seedance-2-0-260128|* For 480p and 720p outputs:<br><br> * Input without video: 7.0<br><br> * Input with video: 4.3<br><br>* For 1080p outputs:<br><br> * Input without video: 7.7<br><br> * Input with video: 4.7<br><br>* For 4K outputs:<br><br> * Input without video: 4.0<br><br> * Input with video: 2.4|Not supported yet|
|dreamina-seedance-2-0-fast-260128|* For 480p and 720p outputs:<br><br> * Input without video: (Original) 5.6 `Time limited 25% off`<br><br> * Input with video: (Original) 3.3|Not supported yet|
Dreamina Seedance 2.0 Fast and Dreamina Seedance 2.0 Mini do not support 1080p.
The Seedance 2.5 promotion ended 2026-09-17.
## Price examples
"""


# Public table layout and tariff cells checked on 2026-11-01.
MODERN_MD = r"""
Token prices are **USD per million tokens**.
## Large language models
### Pricing
#### Non\-audio input
**Standard**
|Provider |Model ID |Prompt length (K tokens) |Input |Cached input |Cache storage |Output |
|---|---|---|---|---|---|---|
|ByteDance |`dola-seed-2-1-turbo` |[0, 256] |$0.5 |$0.1 |$0.0083 |$2.5 |
||`seed-2-0-pro-260328` |[0, 128] |$0.50 |$0.10 |$0.0083 |$3.00 |
|||(128, 256] |$1.00 |$0.20 |$0.0083 |$6.00 |
|DeepSeek |`deepseek-v4-1-flash-260910` |Off\-peak hours |$0.15 |$0.003 |$0.0083 |$0.60 |
|||Peak hours |$0.30 |$0.006 |$0.0083 |$1.20 |
||`deepseek-v4-flash-ga-260731` |Not applicable |$0.44 |$0.014 |$0.0083 |$1.32 |
**Flex**
|Provider |Model ID |Prompt length (K tokens) |Input |Cached input |Output |
|---|---|---|---|---|---|
|ByteDance |`dola-seed-2-1-turbo` |[0, 256] |$0.25 |$0.10 |$1.25 |
#### Audio input
**Standard**
|Provider |Model ID |Input |
|---|---|---|
|ByteDance |`dola-seed-2-1-turbo` |$9.00 |
## Video generation models
### Pricing
**Input without video**
|Model |Online inference |||Offline inference |
|---|---|---|---|---|
| |480p and 720p |1080p |4K | |
|dreamina\-seedance\-2\-5\-260628 |$10.70 |$11.7 |Not supported |Not supported |
|dreamina\-seedance\-2\-0\-260128 |$7.0 |$7.7 |$4.0 |Not supported |
|dreamina\-seedance\-2\-0\-fast\-260128 |$5.6 |Not supported |Not supported |Not supported |
**Input with video**
|Model |Online inference |||Offline inference |
|---|---|---|---|---|
| |480p and 720p |1080p |4K | |
|dreamina\-seedance\-2\-5\-260628 |$6.40 |$7.0 |Not supported |Not supported |
### Billing rules
### Billing examples
**Input without video**
|Resolution |Price (per video) |
|---|---|
|720p |$0.514 |
## Image generation models
### Pricing
"""


def test_modern_layout_matches_standard_and_resolution_tariffs():
    prices = byteplus.parse_prices(MODERN_MD)
    legacy = byteplus.parse_prices(MD)
    assert all(prices[native] == price for native, price in legacy.items())
    assert prices["deepseek-v4-flash-ga-260731"].prompt_micro_per_m == 440_000
    assert prices["deepseek-v4-flash-ga-260731"].completion_micro_per_m == 1_320_000
    assert "deepseek-v4-1-flash-260910" not in prices
    assert byteplus.video_resolution_prices(MODERN_MD) == byteplus.video_resolution_prices(MD)


_SPLIT_VIDEO = MODERN_MD.split("**Input without video**", 1)[0] + """**Input without video**
|Model |<br>Online inference<br> ||||<br>Offline inference<br> |
|---|---|---|---|---|---|
| |<br>480p<br> |<br>720p<br> |<br>1080p<br> |<br>4K<br> | |
|dreamina-seedance-2-5-260628 |<br>$10.70<br> |<br>$10.7<br> |$11.70 |$4.70 |Not supported |
|dreamina-seedance-2-0-260128 |$7 |$7 |$7.70 |$4 |$0.50 |
|dreamina-seedance-2-0-fast-260128 |$5.60 |$5.60 |Not supported |Not supported |Not supported |
**Input with video**""" + MODERN_MD.split("**Input with video**", 1)[1]


def test_split_video_columns_quote_only_the_same_supported_online_tariffs():
    assert byteplus.video_resolution_prices(_SPLIT_VIDEO) == byteplus.video_resolution_prices(MODERN_MD)
    assert byteplus.parse_prices(_SPLIT_VIDEO) == byteplus.parse_prices(MODERN_MD)


@pytest.mark.parametrize(("old", "new"), [
    ("480p", "720p"),
    ("1080p", "4K"),
    ("$10.70", "$10.60"),
    ("$10.7<br>", "$10.7 or $9<br>"),
    ("$7 |$7 |", "$7 |"),
    ("$5.60 |$5.60", "$0 |$0"),
    ("Offline inference", "Batch"),
])
def test_split_video_columns_reject_ambiguous_or_unbillable_prices(old, new):
    with pytest.raises(RuntimeError):
        byteplus.parse_prices(_SPLIT_VIDEO.replace(old, new, 1))


def test_wrapped_tariff_cells_preserve_rates_and_video_resolutions():
    wrapped = MODERN_MD
    for cell in ("Input", "Cached input", "Cache storage", "Output", "$0.50", "$3.00",
                 "Online inference", "480p and 720p", "1080p", "$10.70", "Not supported"):
        wrapped = wrapped.replace(f"|{cell} |", f"|<br>{cell}<br> |")
    assert byteplus.parse_prices(wrapped) == byteplus.parse_prices(MODERN_MD)
    assert byteplus.video_resolution_prices(wrapped) == byteplus.video_resolution_prices(MODERN_MD)


@pytest.mark.parametrize("old,new", [
    ("USD per million tokens", "USD per thousand tokens"),
    ("**Standard**\n|Provider", "**Other**\n|Provider"),
    ("|Input |Cached input |Cache storage |Output |", "|Input |Output |Cache storage |Cached input |"),
    ("|$0.50 |$0.10", "|$0.50 or $0.25 |$0.10"),
    ("|$0.50 |$0.10", "|<br>$0.50<br>$0.25<br> |$0.10"),
    ("|$0.50 |$0.10", "|EUR0.50 |$0.10"),
    ("|(128, 256]", "|Unknown tier"),
    ("**Input without video**\n|Model", "**Other input**\n|Model"),
    ("|480p and 720p |1080p |4K |", "|480p and 720p |4K |1080p |"),
    ("|$10.70 |$11.7", "|$10.70 |$0"),
    ("|$10.70 |$11.7", "|$10.70 |$11.7 or $8.4"),
    ("dreamina\\-seedance\\-2\\-5\\-260628", "unknown-video-model"),
])
def test_modern_layout_rejects_ambiguous_units_sections_and_columns(old, new):
    with pytest.raises((RuntimeError, ValueError)):
        byteplus.parse_prices(MODERN_MD.replace(old, new))


def test_modern_layout_duplicate_video_tariff_fails_closed():
    row = "|dreamina\\-seedance\\-2\\-5\\-260628 |$10.70 |$11.7 |Not supported |Not supported |"
    with pytest.raises(RuntimeError):
        byteplus.parse_prices(MODERN_MD.replace(row, row + "\n" + row))


@pytest.mark.parametrize("old,new", [
    ("**Standard**\n|Provider", "**Standard**\n**Standard**\n|Provider"),
    ("`seed-2-0-pro-260328`", "`dola-seed-2-1-turbo`"),
    ("`dola-seed-2-1-turbo`", "unknown identity"),
    ("|ByteDance |`dola-seed-2-1-turbo`", "|ByteDance |"),
    ("|(128, 256]", "|(129, 256]"),
    ("|(128, 256]", "|[128, 256]"),
    ("|(128, 256]", "|(128, 128]"),
    ("|(128, 256]", "|Peak hours"),
    ("|||Peak hours", "|||(0, 128]"),
])
def test_modern_layout_rejects_duplicate_or_misaligned_tiers(old, new):
    with pytest.raises(RuntimeError):
        byteplus.parse_prices(MODERN_MD.replace(old, new))


def catalog():
    return {"data": [
        {"id": "dola-seed-2-1-turbo-260628", "domain": "VLM", "token_limits": {"context_window": 262144, "max_output_token_length": 262144}},
        {"id": "seed-2-0-pro-260328", "domain": "LLM"},
        {"id": "deepseek-v4-1-flash-260910", "domain": "LLM"},
        {"id": "unpriced-new-model", "domain": "LLM"},
        {"id": "seedream-new", "domain": "ImageGeneration"},
        *[{"id": key, "domain": "VideoGeneration"} for key in byteplus.VIDEO_MODELS],
    ]}


def html(md=MD):
    data = {"loaderData": {"(lang)/docs/(libcode)/(doccode$)/page": {"curDoc": {"MDContent": md}}}}
    return '<script>window._ROUTER_DATA=' + json.dumps(data) + ';</script>'


@pytest.mark.parametrize("conflict", [False, True])
def test_seed_turbo_dated_standard_tariff(conflict):
    native = "dola-seed-2-1-turbo-260628"
    model_id = byteplus.canonical_model_id(native)
    original = "|ByteDance |`dola-seed-2-1-turbo` |[0, 256] |$0.5 |$0.1 |$0.0083 |$2.5 |"
    dated = original.replace("turbo`", "turbo-260628`")
    md = MODERN_MD.replace(original, dated + ("\n" + original.replace("$2.5", "$1.25") if conflict else ""))
    prices, rows = byteplus.discover(catalog(), md)
    if conflict:
        assert model_id not in prices
        assert rows[model_id]["routable_reason"] == "conflicting-standard-price"
        assert byteplus.canonical_model_id("seed-2-0-pro-260328") in prices
    else:
        tier = prices[model_id].tiers[0]
        assert (tier.prompt_micro_per_m, tier.prompt_cached_micro_per_m, tier.completion_micro_per_m) == (
            500_000, 100_000, 2_500_000,
        )


def test_exact_standard_context_cache_and_video_tariffs():
    prices = byteplus.parse_prices(byteplus.pricing_markdown(html()))
    assert prices["dola-seed-2-1-turbo"].prompt_micro_per_m == 500_000
    tiers = prices["seed-2-0-pro-260328"].tiers
    assert [(t.max_prompt_tokens, t.prompt_micro_per_m, t.completion_micro_per_m, t.prompt_cached_micro_per_m) for t in tiers] == [
        (128_000, 500_000, 3_000_000, 100_000), (None, 1_000_000, 6_000_000, 200_000),
    ]
    for native, output in zip(byteplus.VIDEO_MODELS, [10_700_000, 7_000_000, 5_600_000], strict=True):
        assert prices[native].prompt_micro_per_m == 0
        assert prices[native].completion_micro_per_m == output
    assert "deepseek-v4-1-flash-260910" not in prices


def test_resolution_tariffs_use_original_prices_and_exclude_video_input_and_4k():
    _, rows = byteplus.discover(catalog(), byteplus.pricing_markdown(html()))
    for model, base, high in [("2.5", 10_700_000, 11_700_000), ("2.0", 7_000_000, 7_700_000), ("2.0-fast", 5_600_000, None)]:
        expected = {"480p": base, "720p": base}
        if high:
            expected["1080p"] = high
        assert rows[f"bytedance/seedance-{model}"]["output_token_price_per_m_by_resolution"] == expected


@pytest.mark.parametrize("value", ["unknown", "0", "-1", "NaN", "11.7.0"])
def test_invalid_1080p_tariff_fails_closed(value):
    with pytest.raises(RuntimeError):
        byteplus.parse_prices(MD.replace("(Original) 11.7", f"(Original) {value}"))


def test_conflicting_1080p_tariff_fails_closed():
    with pytest.raises(RuntimeError):
        byteplus.parse_prices(MD.replace(
            "* Input without video: (Original) 11.7",
            "* Input without video: 8.4<br>* For 1080p outputs: * Input without video: (Original) 11.7",
        ))


@pytest.mark.parametrize("bad", [
    MD.replace("10.70", "USD unknown"), MD.replace("## Online inference (standard)", "## changed"),
    MD.replace("480p and 720p", "720p"), MD.replace("0.50|-|", "-1|-|"),
    MD.replace("|1.00|-|", "|NaN|-|"),
])
def test_price_shape_change_is_not_silently_accepted(bad):
    with pytest.raises((RuntimeError, ValueError)):
        byteplus.parse_prices(bad)


@pytest.mark.parametrize("md", [MD, MODERN_MD], ids=["legacy", "modern"])
def test_discovery_live_statuses_unknown_prices_and_rollout_gate(monkeypatch, md):
    monkeypatch.setattr(byteplus, "NATIVE_ROUTES_DEPLOYED", False)
    payload = catalog()
    payload["data"][1]["status"] = "Shutdown"
    prices, rows = byteplus.discover(payload, md)
    assert "bytedance/seed-2-0-pro-260328" not in prices
    assert rows["bytedance/seed-2-0-pro-260328"]["routable_reason"] == "provider-retired"
    assert rows["bytedance/unpriced-new-model"]["routable_reason"] == "awaiting-price"
    assert rows["bytedance/seedream-new"]["routable_reason"] == "unsupported-api"
    assert rows["deepseek/deepseek-v4.1-flash"]["routable_reason"] == "time-dependent-pricing-unsupported"
    for model in byteplus.VIDEO_MODELS.values():
        assert rows[model]["billing_unit"] == "output_tokens"
        assert rows[model]["routable"] is False


@pytest.mark.parametrize("md", [MD, MODERN_MD], ids=["legacy", "modern"])
def test_refresh_canaries_manifest_and_safety_holds(monkeypatch, tmp_path, md):
    monkeypatch.setattr(byteplus, "NATIVE_ROUTES_DEPLOYED", False)
    path = tmp_path / "byteplus.json"
    monkeypatch.setattr(byteplus, "MANIFEST_PATH", path)
    monkeypatch.setenv("BYTEPLUS_API_KEY", "test-key")
    monkeypatch.setattr(byteplus, "fetch_json", lambda *_a, **_kw: catalog())
    monkeypatch.setattr(byteplus, "fetch_html", lambda *_a, **_kw: html(md))
    probed = []
    def probe(**kw):
        probed.append(kw["model"])
        return kw["model"] == "dola-seed-2-1-turbo-260628"
    monkeypatch.setattr(byteplus, "probe_openai_chat", probe)
    result = byteplus.fetch()
    byteplus.write_provider_manifest(result)
    rows = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    assert len(probed) == 2
    assert rows["bytedance/dola-seed-2-1-turbo-260628"]["routable_reason"] == "gateway-upgrade-required"
    assert rows["bytedance/seed-2-0-pro-260328"]["routable_reason"] == "provider-canary-failed"
    for model in byteplus.VIDEO_MODELS.values():
        assert rows[model]["routable_reason"] == "gateway-upgrade-required"
        assert model not in result.price_index_model_ids
    monkeypatch.setattr(byteplus, "NATIVE_ROUTES_DEPLOYED", True)
    result = byteplus.fetch()
    byteplus.write_provider_manifest(result)
    live = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    # Discovery cannot lift an operator hold. Activation is a separate reviewed
    # manifest edit, and must target only the rollout hold, not canary failures.
    assert live["bytedance/dola-seed-2-1-turbo-260628"]["routable"] is False
    from scripts.pricing.manifest import set_manifest_model_canary_states
    approved = {"bytedance/dola-seed-2-1-turbo-260628", *byteplus.VIDEO_MODELS.values()}
    set_manifest_model_canary_states(path, checked_model_ids=approved,
                                    healthy_model_ids=approved,
                                    failure_reason="gateway-upgrade-required")
    byteplus.write_provider_manifest(result)
    live = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    assert live["bytedance/dola-seed-2-1-turbo-260628"]["routable"]
    assert live["bytedance/seed-2-0-pro-260328"]["routable_reason"] == "provider-canary-failed"
    assert all(live[model]["routable"] for model in byteplus.VIDEO_MODELS.values())
    assert live["bytedance/seedance-2.5"]["output_token_price_per_m_by_resolution"]["1080p"] == 11_700_000
    assert "1080p" not in live["bytedance/seedance-2.0-fast"]["output_token_price_per_m_by_resolution"]
    monkeypatch.delenv("BYTEPLUS_API_KEY")
    with pytest.raises(RuntimeError):
        byteplus.fetch()
    with pytest.raises(RuntimeError):
        byteplus.write_provider_manifest(result)


def test_deployed_native_video_catalog_uses_exact_token_tariffs():
    from trusted_router import catalog_ingest
    from trusted_router.pricing import _customer_price

    assert byteplus.NATIVE_ROUTES_DEPLOYED
    models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    rows = {row["id"]: row for row in json.loads(byteplus.MANIFEST_PATH.read_text())["models"]}
    for native, model in byteplus.VIDEO_MODELS.items():
        row = rows[model]
        if row_taken_down_by_refresh(row):
            # Dark until the refresh lifts its own hold or the provider lists
            # it again: there is no route to price.
            assert row["upstream_id"] == native
            assert model + "@byteplus/prepaid" not in endpoints
            continue
        assert row.get("routable", True)
        assert row["upstream_id"] == native
        assert row["billing_unit"] == "output_tokens"
        rate = row["output_token_price_per_m"]
        assert type(rate) is int and rate > 0
        endpoint = endpoints[model + "@byteplus/prepaid"]
        assert models[model].supports_video
        assert endpoint.provider == "byteplus"
        assert endpoint.prompt_price_microdollars_per_million_tokens == 0
        assert endpoint.completion_price_microdollars_per_million_tokens == _customer_price(rate)
        assert endpoint.output_token_price_per_m_by_resolution == {
            resolution: _customer_price(price)
            for resolution, price in row["output_token_price_per_m_by_resolution"].items()
        }


def test_registration_and_native_token_video_price(monkeypatch, tmp_path):
    from scripts.check_price_coverage import _DISCOVERABLE_MANIFEST_PROVIDERS
    from trusted_router import catalog_ingest
    from trusted_router.pricing import _customer_price
    from trusted_router.provider_manifest_policy import _provider_manifest_row_price_is_valid
    from trusted_router.providers import OPENAI_COMPATIBLE_PROVIDERS
    assert OPENAI_COMPATIBLE_PROVIDERS["byteplus"] == (("BYTEPLUS_API_KEY",), byteplus.BASE_URL)
    assert any(row[0] == "byteplus" for row in _DISCOVERABLE_MANIFEST_PROVIDERS)
    assert "BYTEPLUS_API_KEY:trustedrouter-byteplus-api-key" in (Path(__file__).resolve().parents[1] / ".github/workflows/refresh-prices.yml").read_text()
    row = {"id": "bytedance/seedance-2.5", "upstream_id": "dreamina-seedance-2-5-260628",
           "model_type": "video", "billing_unit": "output_tokens", "endpoints": ["videos"],
           "input_token_price_per_m": 0, "output_token_price_per_m": 10_700_000}
    assert _provider_manifest_row_price_is_valid(row)
    (tmp_path / "byteplus.json").write_text(json.dumps({"models": [row], "price_scale": "microdollars_per_million"}))
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    assert models[row["id"]].supports_video
    ep = endpoints[row["id"] + "@byteplus/prepaid"]
    assert ep.prompt_price_microdollars_per_million_tokens == 0
    assert ep.completion_price_microdollars_per_million_tokens == _customer_price(10_700_000)
    assert ep.price_tiers[0].prompt_price_microdollars_per_million_tokens == 0


@pytest.mark.parametrize("table,accepted", [
    ({"480p": 10_700_000, "720p": 10_700_000, "1080p": 11_700_000}, True),
    ({"1080p": 11_700_000}, True), ({}, True),
    ({"720p": 10_700_001}, False), ({"480p": 7_000_000}, False),
    ({"4K": 4_000_000}, False), ({"1080p": 0}, False),
    ({"1080p": -1}, False), ({"1080p": True}, False),
    ({"1080p": 1.5}, False), ({"1080p": "unknown"}, False),
    (None, False), ([], False),
])
def test_resolution_table_ingestion_validation(monkeypatch, tmp_path, table, accepted):
    from trusted_router import catalog_ingest
    from trusted_router.pricing import _customer_price

    model = "bytedance/seedance-2.5"
    row = {"id": model, "model_type": "video", "billing_unit": "output_tokens",
           "endpoints": ["videos"], "input_token_price_per_m": 0,
           "output_token_price_per_m": 10_700_000,
           "output_token_price_per_m_by_resolution": table}
    (tmp_path / "byteplus.json").write_text(json.dumps({"models": [row], "price_scale": "microdollars_per_million"}))
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    _, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    endpoint = endpoints.get(model + "@byteplus/prepaid")
    assert (endpoint is not None) == accepted
    if accepted:
        assert endpoint.output_token_price_per_m_by_resolution == {r: _customer_price(p) for r, p in table.items()}


@pytest.mark.parametrize("provider,overrides", [
    ("byteplus", {"model_type": "chat", "endpoints": ["chat/completions"]}),
    ("venice", {}),
    ("byteplus", {"billing_unit": "seconds"}),
    ("byteplus", {"input_token_price_per_m": 1}),
    ("byteplus", {"output_token_price_per_m": 0}),
    ("byteplus", {"price_tiers": []}),
])
def test_resolution_table_only_allowed_on_byteplus_token_video(monkeypatch, tmp_path, provider, overrides):
    from trusted_router import catalog_ingest

    row = {"id": "bytedance/seedance-2.5", "model_type": "video", "billing_unit": "output_tokens",
           "endpoints": ["videos"], "input_token_price_per_m": 0, "output_token_price_per_m": 10_700_000,
           "output_token_price_per_m_by_resolution": {"1080p": 11_700_000}, **overrides}
    (tmp_path / f"{provider}.json").write_text(json.dumps({"models": [row], "price_scale": "microdollars_per_million"}))
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    _, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    assert not endpoints


BYTEPLUS_PRICING_2026_11_07 = (
    Path(__file__).parent / "fixtures/pricing/byteplus_model_pricing_2026-11-07.md"
).read_text(encoding="utf-8")


def test_live_2026_11_07_pricing_document_still_parses():
    # Refresh run 42359425520 held BytePlus on "no live priced models". The
    # public tariff document was not the cause: it parses, at the committed
    # manifest's rates. The authenticated catalog rejected every row.
    prices = byteplus.parse_prices(BYTEPLUS_PRICING_2026_11_07)
    glm = prices["glm-5-2-260617"].tiers[0]
    assert (glm.prompt_micro_per_m, glm.completion_micro_per_m, glm.prompt_cached_micro_per_m) == (
        1_400_000, 4_400_000, 260_000,
    )
    assert prices["dreamina-seedance-2-5-260628"].completion_micro_per_m == 10_700_000
    assert prices["seed-2-0-lite-260428"].tiers[0].max_prompt_tokens == 128_000


BYTEPLUS_PRICING_2026_11_19 = (
    Path(__file__).parent / "fixtures/pricing/byteplus_model_pricing_2026-11-19.md"
).read_text(encoding="utf-8")


def test_live_2026_11_19_fast_tier_does_not_break_or_leak_into_standard():
    # Refresh run 44601888558 held BytePlus on "pricing table shape changed":
    # a 5-column "Fast" table now sits between Standard and Flex. Standard
    # rates are unchanged and must still match the committed manifest; the
    # pricier Fast rows must never become the tariff.
    prices = byteplus.parse_prices(BYTEPLUS_PRICING_2026_11_19)
    assert prices == byteplus.parse_prices(BYTEPLUS_PRICING_2026_11_07)
    lite = [(t.max_prompt_tokens, t.prompt_micro_per_m, t.completion_micro_per_m, t.prompt_cached_micro_per_m)
            for t in prices["seed-2-0-lite-260428"].tiers]
    assert lite == [(128_000, 250_000, 2_000_000, 50_000), (None, 500_000, 4_000_000, 100_000)]
    assert "dreamina-seedance-2-5-flash-261115" not in prices
    assert byteplus.video_resolution_prices(BYTEPLUS_PRICING_2026_11_19)["dreamina-seedance-2-5-260628"] == {
        "480p": 10_700_000, "720p": 10_700_000, "1080p": 11_700_000,
    }


FAST_TIER = (
    "**Fast**\n"
    "|Model ID |Prompt length (K tokens) |Input |Cached input |Output |\n"
    "|---|---|---|---|---|\n"
    "|`seed-2-0-pro-260328` |[0, 128] |$9.00 |$9.00 |$9.00 |\n"
)


def test_modern_layout_fast_tier_between_standard_and_flex_is_ignored():
    with_fast = MODERN_MD.replace("**Flex**\n|Provider", FAST_TIER + "**Flex**\n|Provider")
    assert with_fast.count("**Fast**") == 1
    assert byteplus.parse_prices(with_fast) == byteplus.parse_prices(MODERN_MD)


@pytest.mark.parametrize("heading", ["**Priority**", "**Standard (promotion)**"])
def test_modern_layout_unknown_tier_after_standard_fails_closed(heading):
    unknown = MODERN_MD.replace("**Flex**\n|Provider", FAST_TIER.replace("**Fast**", heading) + "**Flex**\n|Provider")
    with pytest.raises(RuntimeError, match="unknown, repeated or reordered inference tier"):
        byteplus.parse_prices(unknown)


def _moved(md: str, line: str, before: str) -> str:
    """Move the first exact ``line`` of md to just before the first exact ``before``."""
    lines = md.splitlines()
    del lines[lines.index(line)]
    lines.insert(lines.index(before), line)
    return "\n".join(lines)


def _moved_section(md: str, start: str, end: str, before: str) -> str:
    """Move the lines from the first ``start`` up to ``end`` to before ``before``."""
    lines = md.splitlines()
    first, last = lines.index(start), lines.index(end)
    block = lines[first:last]
    del lines[first:last]
    at = lines.index(before)
    return "\n".join(lines[:at] + block + lines[at:])


LITE_CONTINUATION = "|||(128, 256] |$0.50 |$0.10 |$0.0083 |$4.00 |"
PRO_ROW = "||`seed-2-0-pro-260328` |[0, 128] |$0.50 |$0.10 |$0.0083 |$3.00 |"


@pytest.mark.parametrize("mutate", [
    lambda md: _moved(md, "**Fast**", LITE_CONTINUATION),
    lambda md: _moved(md, "**Fast**", PRO_ROW),
    lambda md: _moved_section(md, "**Fast**", "**Flex**", LITE_CONTINUATION),
    lambda md: _moved_section(md, "**Fast**", "**Flex**", PRO_ROW),
], ids=["heading-before-continuation", "heading-before-identity", "fast-table-before-continuation",
        "fast-table-before-identity"])
def test_fast_inside_the_standard_table_fails_closed(mutate):
    # Review of 2026-11-19: moving the Fast heading to just before the lite
    # model's (128, 256] row made seed-2-0-lite one unlimited $0.25/$2 tier
    # and dropped 9 Standard models into the unparsed Fast section.
    md = mutate(BYTEPLUS_PRICING_2026_11_19)
    assert md != BYTEPLUS_PRICING_2026_11_19
    with pytest.raises(RuntimeError, match="Fast"):
        byteplus.parse_prices(md)


@pytest.mark.parametrize("mutate", [
    lambda md: md.replace("**Flex**", "**Flex**\n\n**Flex**", 1),
    lambda md: md.replace("**Fast**", "**Fast**\n\n**Fast**", 1),
    lambda md: md.replace("**Flex**\n", "", 1),
    lambda md: md.replace("**Flex**", "**Priority**", 1),
    lambda md: md.replace("**Batch**", "**Priority**", 1),
    lambda md: md.replace("**Batch**", "**Batch**\n\n**Note**", 1),
    lambda md: _moved_section(md, "**Flex**", "**Batch**", "**Standard**"),
    lambda md: _moved_section(md, "**Batch**", "#### Audio input", "**Flex**"),
    lambda md: _moved_section(md, "**Fast**", "**Flex**", "**Standard**"),
], ids=["duplicate-flex", "duplicate-fast", "no-flex-heading", "flex-renamed", "batch-renamed",
        "unknown-heading-after-batch", "flex-before-standard", "batch-before-flex", "fast-before-standard"])
def test_tier_heading_sequence_is_validated_after_standard(mutate):
    md = mutate(BYTEPLUS_PRICING_2026_11_19)
    assert md != BYTEPLUS_PRICING_2026_11_19
    with pytest.raises(RuntimeError):
        byteplus.parse_prices(md)


def _fast_before_displaced_rows(md: str, before: str, prefix: str, rest: str | None = None) -> str:
    """Fast inserted before the Standard row ``before``; every displaced
    Standard row gets ``prefix`` (the first) or ``rest`` (the others)."""
    lines = _moved(md, "**Fast**", before).splitlines()
    at = first = lines.index(before)
    while lines[at].startswith("|"):
        lines[at] = (prefix if at == first or rest is None else rest) + lines[at]
        at += 1
    return "\n".join(lines)


def _fast_before_lite_continuation_indented(md: str, spaces: int) -> str:
    """Round-2 review reproducer: Fast inserted before lite's (128, 256] row,
    and every displaced Standard row indented by ``spaces``."""
    return _fast_before_displaced_rows(md, LITE_CONTINUATION, " " * spaces)


@pytest.mark.parametrize("spaces", [1, 2, 3])
def test_indented_rows_displaced_by_fast_fail_closed(spaces):
    md = _fast_before_lite_continuation_indented(BYTEPLUS_PRICING_2026_11_19, spaces)
    assert "\n" + " " * spaces + LITE_CONTINUATION in md
    with pytest.raises(RuntimeError, match="pricing table row not at column 0"):
        byteplus.parse_prices(md)


STANDARD_HEADER = "|Provider |Model ID |Prompt length (K tokens) |Input |Cached input |Cache storage |Output |"


def _blockquoted_table_after_moved_fast(md: str) -> str:
    """Round-3 review reproducer: Fast moved before the pro row, and the
    displaced Standard rows become a complete, valid "> " table."""
    moved = _fast_before_displaced_rows(md, PRO_ROW, "> ")
    return moved.replace("**Fast**\n> " + PRO_ROW, "**Fast**\n> " + STANDARD_HEADER
                         + "\n> |---|---|---|---|---|---|---|\n> " + PRO_ROW, 1)


@pytest.mark.parametrize("mutate", [
    _blockquoted_table_after_moved_fast,
    lambda md: _fast_before_displaced_rows(md, LITE_CONTINUATION, "> "),
    lambda md: _fast_before_displaced_rows(md, LITE_CONTINUATION, "- "),
    lambda md: _fast_before_displaced_rows(md, LITE_CONTINUATION, "1. ", "   "),
    lambda md: _fast_before_displaced_rows(md, LITE_CONTINUATION, "> - ", ">   "),
    lambda md: _fast_before_displaced_rows(md, LITE_CONTINUATION, ">> "),
], ids=["blockquoted-table-after-moved-fast", "blockquote-round-2-variant", "list-nested-rows",
        "ordered-list-nested-table", "list-in-blockquote-table", "nested-blockquote"])
def test_tables_inside_markdown_containers_fail_closed(mutate):
    md = mutate(BYTEPLUS_PRICING_2026_11_19)
    assert md != BYTEPLUS_PRICING_2026_11_19
    with pytest.raises(RuntimeError, match="pricing table row not at column 0"):
        byteplus.parse_prices(md)


@pytest.mark.parametrize("old,new", [
    ("**Standard**", " **Standard**"),
    ("**Standard**", "**Standard** "),
    ("**Flex**", "  **Flex**"),
    ("**Flex**", "**Flex**\t"),
    ("**Fast**", "   **Fast**"),
    ("**Batch**", "**Batch** "),
])
def test_padded_tier_headings_fail_closed(old, new):
    md = BYTEPLUS_PRICING_2026_11_19.replace(old, new, 1)
    with pytest.raises(RuntimeError, match="padded inference tier heading"):
        byteplus.parse_prices(md)


def test_real_documents_still_parse_to_the_same_prices():
    assert len(byteplus.parse_prices(BYTEPLUS_PRICING_2026_11_19)) == 14
    assert byteplus.parse_prices(BYTEPLUS_PRICING_2026_11_19) == byteplus.parse_prices(BYTEPLUS_PRICING_2026_11_07)


def test_table_rows_before_the_first_tier_heading_fail_closed():
    heading = "#### Non\\-audio input\n"
    stray = heading + "\n|Model ID |Input |\n|---|---|\n|`seed-2-0-lite-260428` |$0.01 |\n"
    assert BYTEPLUS_PRICING_2026_11_19.count(heading) == 1
    with pytest.raises(RuntimeError, match="outside an inference tier"):
        byteplus.parse_prices(BYTEPLUS_PRICING_2026_11_19.replace(heading, stray, 1))


def test_catalog_with_no_priced_row_fails_closed_and_says_why():
    payload = catalog()
    for source in payload["data"]:
        source["status"] = "Active"
    with pytest.raises(RuntimeError, match=r"^byteplus: no live priced models \(rows=8 ") as raised:
        byteplus.discover(payload, MD)
    message = str(raised.value)
    assert "'unknown-provider-status': 8" in message
    assert "statuses=['Active']" in message
    assert "domains=['ImageGeneration', 'LLM', 'VLM', 'VideoGeneration']" in message


def test_published_status_is_live_and_other_statuses_stay_held():
    # Refresh run 42372150892: "byteplus: no live priced models (rows=47
    # reasons={'provider-retired': 17, 'unknown-provider-status': 30}
    # statuses=['Published', 'Retiring'] ...)". BytePlus now marks live rows
    # "Published".
    payload = catalog()
    for source in payload["data"]:
        source["status"] = "Published"
    payload["data"][1]["status"] = "Retiring"
    payload["data"][2]["status"] = "Paused"
    prices, rows = byteplus.discover(payload, MODERN_MD)
    assert "bytedance/dola-seed-2-1-turbo-260628" in prices
    assert set(byteplus.VIDEO_MODELS.values()) <= set(prices)
    assert rows["bytedance/seed-2-0-pro-260328"]["routable_reason"] == "provider-retired"
    assert rows["deepseek/deepseek-v4.1-flash"]["routable_reason"] == "unknown-provider-status"
