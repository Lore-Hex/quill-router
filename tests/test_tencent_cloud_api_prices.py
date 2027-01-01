"""Tencent TokenHub prices from the signed Tencent Cloud API (DescribeModelList)."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.base import ModelPrice, PriceTier
from scripts.pricing.providers import _direct_openai, tencent, tencent_cloud_api
from trusted_router import provider_lifecycle, refreshed_data
from trusted_router.pricing import _provider_manifest_price_tiers, select_price_tier

FIXTURES = Path(__file__).parent / "fixtures/pricing"
MANIFEST = refreshed_data.PROVIDER_MODELS / "tencent.json"
SCHEDULED = frozenset({"deepseek-v4.1-flash", "deepseek-v4-flash-0731", "deepseek-v4-pro-0813"})


def api_body() -> dict[str, Any]:
    return json.loads((FIXTURES / "tencent_describe_model_list.json").read_text())


def models() -> list[dict[str, Any]]:
    return list(api_body()["Response"]["ModelSet"])


def model(native_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    return next(row for row in rows if row["ModelId"] == native_id)


def historical_prices() -> dict[str, ModelPrice]:
    """Compare the frozen API sample to an independent, contemporaneous Singapore table."""
    published = tencent.parse_prices((FIXTURES / "tencent_singapore_prices_2026-11-10.html").read_text())
    return {
        m["ModelId"]: published[name] for m in models()
        if (name := ("deepseek-v4-pro 0813 ga" if m["ModelId"] == "deepseek-v4-pro-0813"
                     else m["DisplayName"].lower())) in published
    }


def test_tc3_signature_matches_the_official_sdk() -> None:
    # Vector computed with tencentcloud-sdk-python-common 3.0.1490
    # (AbstractClient.call, DescribeModelList, same credential, time and body).
    headers = tencent_cloud_api.tc3_headers(
        secret_id="AKIDexample", secret_key="examplekey",  # noqa: S106 - test vector
        payload=b'{"Limit": 100, "Offset": 0}', timestamp=1764662400,
    )
    assert headers["Authorization"] == (
        "TC3-HMAC-SHA256 Credential=AKIDexample/2025-12-02/tokenhub/tc3_request, "
        "SignedHeaders=content-type;host, "
        "Signature=2a301a812ebe53a4e5f1854cf3f779b0176142a0f4972bc8fc0d45017e012d7a"
    )
    assert headers["Host"] == "tokenhub.intl.tencentcloudapi.com"
    assert headers["X-TC-Version"] == "2026-03-22"
    assert headers["X-TC-Language"] == "en-US"


def test_api_prices_match_the_last_known_good_documentation_prices() -> None:
    _, prices = tencent_cloud_api.parse_model_list(models(), scheduled_ids=SCHEDULED)
    committed = historical_prices()
    assert prices
    for native_id, price in prices.items():
        assert price == committed[native_id], native_id
    # Scheduled DeepSeek carries the off-peak rate; peak must be exactly 2x.
    assert prices["deepseek-v4.1-flash"].tiers == [PriceTier(None, 150_000, 600_000, 3_000)]
    assert prices["minimax-m3"].tiers[0].max_prompt_tokens == 512_000


def test_billing_tier_units_are_decimal_not_model_context_units() -> None:
    assert tencent_cloud_api._tier_bounds("Input length (512K, 1M]") == [512_000, 1_000_000]
    assert tencent_cloud_api.tokens("512K") == tencent._tokens("512K") == 524_288


def test_manifest_selects_new_tier_only_above_decimal_cutoff() -> None:
    raw = next(row for row in json.loads(MANIFEST.read_text())["models"] if row["upstream_id"] == "minimax-m3")
    tiers = _provider_manifest_price_tiers(raw, 300_000, 1_200_000, 60_000, apply_markup=False)
    for length, expected in [(511_999, 0), (512_000, 0), (512_001, 1), (524_288, 1)]:
        rate = select_price_tier(tiers, length)
        assert rate is tiers[expected]
        assert rate.prompt_price_microdollars_per_million_tokens == [300_000, 600_000][expected]


def test_api_skips_domestic_vendor_direct_offline_and_unbillable_shapes() -> None:
    specs, prices = tencent_cloud_api.parse_model_list(models(), scheduled_ids=SCHEDULED)
    for native_id in ("hy-domestic-only", "glm-5.3-vendor", "kimi-k3"):
        assert native_id not in specs and native_id not in prices
    # A separate Thinking charge cannot be billed by PriceTier: no price.
    assert "hy-thinking-extra" in specs and "hy-thinking-extra" not in prices


@pytest.mark.parametrize("unit", ["元/百万tokens", "CNY/million tokens", "USD/thousand tokens", "", None])  # gitleaks:allow (unit strings, not a key)
def test_api_rejects_any_unit_but_usd_per_million_tokens(unit: str | None) -> None:
    rows = models()
    model("hy3", rows)["ModelChargingInfo"][0]["ChargingItems"][0]["PriceUnit"] = unit
    with pytest.raises(ValueError, match="not USD per million tokens"):
        tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)


@pytest.mark.parametrize("peak", ["", "0.4"])
def test_api_scheduled_model_requires_exactly_double_peak(peak: str) -> None:
    rows = models()
    for item in model("deepseek-v4.1-flash", rows)["ModelChargingInfo"][0]["ChargingItems"]:
        item["PeakPrice"] = peak
    with pytest.raises(ValueError, match="scheduled pricing format changed"):
        tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)


def test_api_unreviewed_model_with_peak_price_is_unpriced_and_holds_back_no_other() -> None:
    # 2026-12-15: DeepSeek-V4.1-Flash-1214 arrived with a peak price, and all of
    # Tencent's prices stood still until its list was about to expire.
    rows = models()
    _, before = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    new = copy.deepcopy(model("deepseek-v4.1-flash", rows))
    rows.append({**new, "ModelId": "deepseek-v4.1-flash-1214", "ExtraModelIds": []})
    specs, prices = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    assert "deepseek-v4.1-flash-1214" in specs
    assert prices == before


def test_api_known_model_that_gains_a_peak_price_leaves_sale() -> None:
    rows = models()
    model("hy3", rows)["ModelChargingInfo"][0]["ChargingItems"][0]["PeakPrice"] = "0.264"
    _, prices = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    assert "hy3" not in prices and "deepseek-v4.1-flash" in prices


UNUSABLE = pytest.mark.parametrize("name,price", [("Input", "0"), ("Output", "0"), ("Cache", "99")])


def _set_price(row: dict[str, Any], name: str, price: str) -> None:
    item, = (i for i in row["ModelChargingInfo"][0]["ChargingItems"] if i["PriceName"] == name)
    item["Price"] = price


@UNUSABLE
def test_api_new_model_with_an_unusable_price_is_unpriced_and_holds_back_no_other(
    name: str, price: str, caplog: pytest.LogCaptureFixture,
) -> None:
    # 2026-12-27: one such model stopped the refresh of all of Tencent's prices.
    rows = models()
    sold = frozenset(row["ModelId"] for row in rows)
    _, before = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    new = {**copy.deepcopy(model("hy3", rows)), "ModelId": "hy-new", "ExtraModelIds": []}
    _set_price(new, name, price)
    caplog.clear()
    with caplog.at_level("INFO", logger="pricing"):
        specs, prices = tencent_cloud_api.parse_model_list([*rows, new], scheduled_ids=SCHEDULED, sold_ids=sold)
    assert "hy-new" in specs
    assert prices == before
    message, = (r.getMessage() for r in caplog.records if "pricing.unpriced" in r.getMessage())
    assert "hy-new" in message.split("models=")[1].split(",")


@UNUSABLE
@pytest.mark.parametrize("native", ["hy3", "hy4"])
def test_an_unusable_price_of_a_model_on_sale_holds_the_list_and_names_it(
    api_mode: dict[str, Any], native: str, name: str, price: str,
) -> None:
    """Unpriced, it would stay on sale at its old price for another refresh."""
    committed = json.loads(MANIFEST.read_text())
    for row in committed["models"]:
        row["routable"] = True
    _set_price(model(native, api_mode["Response"]["ModelSet"]), name, price)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tencent, "_committed_rows", lambda: {row["upstream_id"]: row for row in committed["models"]})
        with pytest.raises(ValueError, match=f"invalid token price for {native}$"):
            tencent._api_models(("id", "key"))


def test_an_unusable_price_of_a_model_off_sale_holds_back_no_other(
    monkeypatch: pytest.MonkeyPatch, api_mode: dict[str, Any],
) -> None:
    monkeypatch.setattr(tencent, "_committed_rows", lambda: {"hy3": {"upstream_id": "hy3", "routable": False}})
    _set_price(model("hy3", api_mode["Response"]["ModelSet"]), "Input", "0")
    _, prices = tencent._api_models(("id", "key"))
    assert "hy3" not in prices and "hy4" in prices


def test_an_unusable_price_holds_the_list_when_an_alias_is_on_sale() -> None:
    rows = models()
    new = {**copy.deepcopy(model("hy3", rows)), "ModelId": "hy-new", "ExtraModelIds": ["hy-sold"]}
    _set_price(new, "Input", "0")
    with pytest.raises(ValueError, match="invalid token price for hy-new$"):
        tencent_cloud_api.parse_model_list([*rows, new], scheduled_ids=SCHEDULED, sold_ids=frozenset({"hy-sold"}))


def test_a_free_embedding_holds_the_list_only_when_it_is_on_sale() -> None:
    rows = models()
    native = "kinfra-text-embedding-4b"
    info = {"ChargeUnit": "TOKEN", "Type": "Uniform", "ChargingItems": [
        {"PriceName": "TextInput", "Price": "0", "PriceUnit": "USD/million tokens"}]}
    rows.append({**copy.deepcopy(model("hy3", rows)), "ModelId": native, "ModelType": "Embedding",
                 "ExtraModelIds": [], "ModelChargingInfo": [info]})
    _, prices = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    assert native not in prices and "hy4" in prices
    with pytest.raises(ValueError, match=f"invalid token price for {native}$"):
        tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED, sold_ids=frozenset({native}))


def test_an_unusable_price_of_a_scheduled_model_always_holds_the_list() -> None:
    rows = models()
    items = model("deepseek-v4.1-flash", rows)["ModelChargingInfo"][0]["ChargingItems"]
    cache, = (i for i in items if i["PriceName"] == "Cache")
    cache.update(Price="9", PeakPrice="18")
    with pytest.raises(ValueError, match="invalid token price for deepseek-v4.1-flash$"):
        tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)


def test_1214_schedule_requires_its_own_signed_tariff(api_mode: dict[str, Any]) -> None:
    response = api_mode["Response"]
    rows = response["ModelSet"]
    flash = copy.deepcopy(model("deepseek-v4.1-flash", rows))
    native = "deepseek-v4.1-flash-1214"
    rows.append({**flash, "ModelId": native, "ExtraModelIds": []})
    response["TotalCount"] = len(rows)
    tencent._normalize_rows([{"id": native, "status": "online"}])
    assert tencent._load_prices()["deepseek/" + native].tiers == [PriceTier(None, 150000, 600000, 3000)]
    flash["ModelChargingInfo"][0]["ChargingItems"][0]["PeakPrice"] = "0.39"
    with pytest.raises(ValueError, match="scheduled pricing"):
        tencent._normalize_rows([{"id": native, "status": "online"}])


@pytest.mark.parametrize("native,price", [("kimi-k3.1-pro", 2), ("kimi-k3.1-pro-highspeed", 4)])
def test_kimi_cache_tariffs_must_match_frozen_costs(native: str, price: int) -> None:
    from trusted_router.catalog_data import ModelEndpoint
    from trusted_router.stage_d import (
        endpoint_cost_microdollars_from_candidate,
        endpoint_pricing_candidate,
    )

    items = [
        {"PriceName": name, "Price": str(rate), "PriceUnit": "USD/million tokens"}
        for name, rate in (("Input", price), ("Output", price * 5), ("Cache", 0.2),
                           ("WriteCache5Min", price), ("WriteCache1Hour", price * 2))
    ]
    source = {"ModelId": native, "ModelChargingInfo": [
        {"ChargeUnit": "TOKEN", "Type": "Uniform", "ChargingItems": items},
    ]}
    tariff = tencent_cloud_api.model_price(source, scheduled=False)
    assert tariff is not None
    assert tariff.tiers == [PriceTier(None, price * 1000000, price * 5000000, 200000)]
    model_id = "moonshotai/" + native
    endpoint = ModelEndpoint(
        id=model_id + "@tencent/prepaid", model_id=model_id, provider="tencent", usage_type="Credits",
        prompt_price_microdollars_per_million_tokens=price * 1000000,
        completion_price_microdollars_per_million_tokens=price * 5000000,
    )
    candidate = endpoint_pricing_candidate(endpoint)
    assert endpoint_cost_microdollars_from_candidate(
        candidate, 0, 0, cache_creation_tokens=2000000, cache_creation_1h_tokens=1000000,
    ) == 3 * price * 1000000
    assert tencent_cloud_api.model_price({**source, "ModelId": "kimi-k3"}, scheduled=False) is None
    items[-1]["Price"] = str(price * 3)
    assert tencent_cloud_api.model_price(source, scheduled=False) is None
    items.pop()
    assert tencent_cloud_api.model_price(source, scheduled=False) is None


def test_hy_image_ga_requires_independent_live_quote(
    monkeypatch: pytest.MonkeyPatch, api_mode: dict[str, Any],
) -> None:
    response = api_mode["Response"]
    rows = response["ModelSet"]
    item = {"PriceName": "Token", "Price": "1.6", "PriceUnit": "USD/million tokens"}
    native = "hy-image-v3.5"
    mid = "tencent/" + native
    ga = {**model("hy4", rows), "ModelId": native, "ModelType": "Vision", "ExtraModelIds": [],
          "ModelChargingInfo": [{"ChargeUnit": "TOKEN", "Type": "Uniform", "ChargingItems": [item]}]}
    rows.append(ga)
    response["TotalCount"] = len(rows)
    catalog = [{"id": row["ModelId"], "status": "online"} for row in rows]
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": catalog})
    assert mid not in tencent.fetch().prices
    image = tencent.CATALOG.discovered_rows[mid]
    assert image["endpoints"] == ["images"] and image["fixed_output_price_microdollars"] == {"1k": 24_000}
    item["Price"] = "1.7"
    tencent.fetch()
    assert mid not in tencent.CATALOG.discovered_rows
    item["Price"] = "1.6"
    catalog[-1]["status"] = "discontinued"
    tencent.fetch()
    assert mid not in tencent.CATALOG.discovered_rows
    ga["ModelChargingInfo"][0]["ChargingItems"].append({**item, "PriceName": "Output"})
    assert not tencent_cloud_api.qualified_image_tariff(ga)


@pytest.mark.parametrize(("native", "price", "schedule"), [
    ("seedream-image-v5.0-flash", 18_000, [{"Usage": "11250 tokens/ image"}]),
    ("seedream-image-v5.5", 20_000, [
        {"Specification": "92.1w\u2264 Output image resolution \u2264 261w",
         "Usage": "Input image\uff1a5000 tokens/image\uff1b Output image\uff1a12500 tokens/image"},
        {"Specification": "261w\uff1cOutput image resolution \u2264 463w",
         "Usage": "Input image\uff1a5000 tokens/image\uff1b Output image\uff1a21875 tokens/image"},
    ]),
])
def test_seedream_requires_exact_image_meter(
    native: str, price: int, schedule: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch, api_mode: dict[str, Any],
) -> None:
    response = api_mode["Response"]
    rows = response["ModelSet"]
    item = {"PriceName": "Token", "Price": "1.6", "PriceUnit": "USD/million tokens"}
    items = [item, *[{**item, "PriceName": "", **row} for row in schedule]]
    candidate = {**model("hy4", rows), "ModelId": native, "ModelType": "Vision", "ExtraModelIds": [],
                 "ModelChargingInfo": [{"ChargeUnit": "TOKEN", "Type": "Uniform", "ChargingItems": items}]}
    rows.append(candidate)
    response["TotalCount"] = len(rows)
    catalog = [{"id": row["ModelId"], "status": "online"} for row in rows]
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": catalog})
    mid = f"tencent/{native}"
    assert mid not in tencent.fetch().prices
    row = tencent.CATALOG.discovered_rows[mid]
    assert row["endpoints"] == ["images"] and row["fixed_output_price_microdollars"] == {"1k": price}
    for field, value in (("Price", "2"), ("PeakPrice", "2"), ("Specification", "2K"), ("Usage", "19900")):
        with monkeypatch.context() as patch:
            patch.setitem(items[1], field, value)
            assert not tencent_cloud_api.qualified_image_tariff(candidate)
    items.pop()
    tencent.fetch()
    assert mid not in tencent.CATALOG.discovered_rows


def test_signed_embedding_catalog_is_separate_and_canary_gated(
    monkeypatch: pytest.MonkeyPatch, api_mode: dict[str, Any],
) -> None:
    response = api_mode["Response"]
    rows = response["ModelSet"]
    template = model("hy4", rows)
    text = "kinfra-text-embedding-4b"
    vl = "kinfra-vl-embedding-8b"
    item = {"PriceName": "TextInput", "Price": "0.084", "PriceUnit": "USD/million tokens"}
    for native in (text, vl):
        rows.append({**template, "ModelId": native, "ModelType": "Embedding", "ExtraModelIds": [],
                     "ModelSpec": {"ContextLength": "32k"}, "ModelChargingInfo": [
                         {"ChargeUnit": "TOKEN", "Type": "Uniform", "ChargingItems": [item]},
                     ]})
    response["TotalCount"] = len(rows)
    catalog = [{"id": row["ModelId"], "status": "online"} for row in rows]
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": catalog})
    monkeypatch.setattr(tencent, "_probe_embedding", lambda native, key: False)
    result = tencent.fetch()
    mid = "tencent/" + text
    assert result.prices[mid].tiers == [PriceTier(None, 84000, 0)]
    assert result.price_index_model_ids and mid not in result.price_index_model_ids
    assert tencent.CATALOG.discovered_rows[mid]["routable"] is False
    assert "tencent/" + vl not in tencent.CATALOG.discovered_rows
    tencent.write_provider_manifest(result)
    rows[-1]["ModelChargingInfo"][0]["ChargingItems"].extend([
        {**item, "PriceName": "VideoInput", "Price": "0.252"},
        {**item, "PriceName": "ImageInput", "Price": "0.126"},
    ])
    monkeypatch.setattr(tencent, "_probe_embedding", lambda native, key: native in (text, vl))
    result = tencent.fetch()
    assert result.prices["tencent/" + vl].tiers == [PriceTier(None, 84000, 0)]
    assert tencent.CATALOG.discovered_rows["tencent/" + vl]["input_modalities"] == ["text"]
    assert tencent.CATALOG.discovered_rows[mid]["routable"] is True
    assert tencent.CATALOG.discovered_rows[mid]["endpoints"] == ["embeddings"]
    rows[-2]["ModelChargingInfo"][0]["ChargingItems"].append({**item, "PriceName": "ImageInput"})
    assert mid not in tencent.fetch().prices


def test_embedding_probe_checks_identity_dimension_finiteness_and_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    native = "kinfra-text-embedding-0.6b"
    vector = [0.5] * 1024
    payload = {"model": native, "data": [{"index": 0, "embedding": vector}],
               "usage": {"prompt_tokens": 2, "total_tokens": 2, "prompt_tokens_details": {"text_tokens": 2}}}

    def post(url: str, **kw: Any) -> httpx.Response:
        assert url == tencent.BASE_URL + "/embeddings"
        assert kw["json"]["model"] == native and kw["follow_redirects"] is False
        return httpx.Response(200, content=json.dumps(payload))

    monkeypatch.setattr(tencent.httpx, "post", post)
    assert tencent._probe_embedding(native, "fixture")
    payload["model"] = "other"
    assert not tencent._probe_embedding(native, "fixture")
    payload["model"] = native
    vector[0] = float("nan")
    assert not tencent._probe_embedding(native, "fixture")
    vector.pop(0)
    assert not tencent._probe_embedding(native, "fixture")
    vector.append(1.0)
    payload["usage"] = {"prompt_tokens": 2, "total_tokens": 3}
    assert not tencent._probe_embedding(native, "fixture")


def test_vl_embedding_probe_requires_one_text_part_and_only_text_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    native = "kinfra-vl-embedding-2b"
    details = {"text_tokens": 21}

    def post(url: str, **kw: Any) -> httpx.Response:
        assert url == tencent.BASE_URL + "/embeddings/multimodal"
        assert kw["json"] == {"model": native, "input": [{"type": "text", "text": "PONG"}],
                              "encoding_format": "float"}
        return httpx.Response(200, json={
            "model": native, "data": [{"index": 0, "embedding": [0.1] * 2048}],
            "usage": {"prompt_tokens": 21, "total_tokens": 21, "prompt_tokens_details": details},
        })

    monkeypatch.setattr(tencent.httpx, "post", post)
    assert tencent._probe_embedding(native, "fixture")
    details["image_tokens"] = 1
    assert not tencent._probe_embedding(native, "fixture")


@pytest.mark.parametrize("price", ["-0.1", "abc", "0.0000001"])
def test_api_rejects_invalid_prices(price: str) -> None:
    rows = models()
    model("hy3", rows)["ModelChargingInfo"][0]["ChargingItems"][0]["Price"] = price
    with pytest.raises(ValueError):
        tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)


def test_api_unknown_tier_labels_leave_the_model_unpriced() -> None:
    rows = models()
    model("minimax-m3", rows)["ModelChargingInfo"][1]["Name"] = "Input length 256k+"
    _, prices = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    assert "minimax-m3" not in prices and "hy3" in prices


def test_api_reads_the_tiers_by_their_labels_in_either_order() -> None:
    rows = models()
    _, expected = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    model("minimax-m3", rows)["ModelChargingInfo"].reverse()
    _, prices = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    assert prices == expected
    assert [(t.max_prompt_tokens, t.prompt_micro_per_m) for t in prices["minimax-m3"].tiers] == [(512_000, 300_000), (None, 600_000)]


@pytest.mark.parametrize("names", [
    ("Input length 512k+", "Input length 512k+"), ("Input length (0, 512k]", "Input length (0, 512k]"), ("512k", "512k+"),
    ("Input length \u2264 512k", "Input length 512k+, output length (0, 64k]"),
    ("Input length (0, 512k]", "Input length 512k+, output length (0, 64k]"),
    ("Input length (0, \uff15\uff11\uff12k]", "Input length \uff15\uff11\uff12k+"),
    ("Input length (0, 512k)", "Input length [512k, \u221e)"),  # Exactly 512k costs the long price there.
])
def test_api_tiers_that_do_not_say_which_prompts_are_short_leave_the_model_unpriced(names: tuple[str, str]) -> None:
    rows = models()
    for info, name in zip(model("minimax-m3", rows)["ModelChargingInfo"], names, strict=True):
        info["Name"] = name
    _, prices = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    assert "minimax-m3" not in prices and "hy3" in prices


def test_api_tiers_may_write_the_bound_as_a_comparison() -> None:
    rows = models()
    infos = model("minimax-m3", rows)["ModelChargingInfo"]
    _, expected = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    infos[0]["Name"], infos[1]["Name"] = "Input length \u2264 512k", "Input length > 512k"
    _, prices = tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)
    assert prices == expected


def test_fetch_paginates_and_reports_only_error_codes() -> None:
    rows = models()
    pages = [rows[:7], rows[7:]]
    seen: list[dict[str, Any]] = []

    def post(headers: dict[str, str], payload: bytes) -> dict[str, Any]:
        request = json.loads(payload)
        seen.append(request)
        assert headers["X-TC-Action"] == "DescribeModelList"
        return {"Response": {"ModelSet": pages[request["Offset"] // 100], "TotalCount": len(rows)}}

    original = tencent_cloud_api.PAGE_LIMIT
    try:
        tencent_cloud_api.PAGE_LIMIT = 100
        fetched = tencent_cloud_api.fetch_model_list("id", "key", post=post)
    finally:
        tencent_cloud_api.PAGE_LIMIT = original
    assert fetched == rows
    assert [request["Offset"] for request in seen] == [0, 100]

    def denied(headers: dict[str, str], payload: bytes) -> dict[str, Any]:
        return {"Response": {"Error": {"Code": "UnauthorizedOperation", "Message": "secret detail"}}}

    with pytest.raises(ValueError, match="UnauthorizedOperation") as caught:
        tencent_cloud_api.fetch_model_list("id", "key", post=denied)
    assert "secret detail" not in str(caught.value)


@pytest.fixture
def api_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    body = api_body()
    monkeypatch.setenv("TENCENT_API_KEY", "test-key")
    monkeypatch.setenv("TENCENTCLOUD_SECRET_ID", "test-secret-id")
    monkeypatch.setenv("TENCENTCLOUD_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(tencent.CATALOG, "manifest_path", tmp_path / "tencent.json")
    monkeypatch.setattr(tencent_cloud_api, "_http_post", lambda headers, payload: body)
    monkeypatch.setattr(tencent_cloud_api.fetch_model_list, "__kwdefaults__", {
        "post": lambda headers, payload: body,
        "clock": lambda: datetime(2026, 12, 2, tzinfo=UTC),
    })

    def challenged(url: str) -> str:
        raise AssertionError(f"documentation fetched in API mode: {url}")

    monkeypatch.setattr(tencent, "fetch_html", challenged)
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: True)
    return body


def test_input_only_decision_tariff_does_not_break_chat_refresh(api_mode: dict[str, Any]) -> None:
    response = api_mode["Response"]
    rows = response["ModelSet"]
    native = "hy-decision-v0.1-flash"
    items = [{"PriceName": name, "Price": price, "PriceUnit": "USD/million tokens"}
             for name, price in (("Input", "0.04219"), ("Cache", "0"), ("Output", "0"))]
    decision = {**model("hy4", rows), "ModelId": native, "ExtraModelIds": [],
                "ModelChargingInfo": [{"Type": "Uniform", "ChargingItems": items, "ChargeUnit": "TOKEN"}]}
    rows.append(decision)
    response["TotalCount"] = len(rows)
    specs, prices = tencent._api_models(("test-id", "test-key"))
    assert native not in specs and native not in prices
    assert "hy4" in specs and "hy4" in prices
    decision["ModelId"] = "hy-other-chat"
    _, others = tencent._api_models(("test-id", "test-key"))
    assert others == prices


def test_refresh_uses_the_signed_api_instead_of_challenged_docs(
    monkeypatch: pytest.MonkeyPatch, api_mode: dict[str, Any],
) -> None:
    rows = [{"id": row["ModelId"], "status": "online"} for row in api_mode["Response"]["ModelSet"]]
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": rows})
    result = tencent.fetch()
    committed = historical_prices()
    assert {"tencent/hy3", "z-ai/glm-5.3-flash", "tencent/hy4", "deepseek/deepseek-v4.1-flash"} <= set(result.prices)
    for model_id, price in result.prices.items():
        assert price == committed[tencent.UPSTREAM_ID_MAP[model_id]], model_id
    hy3 = tencent.CATALOG.discovered_rows["tencent/hy3"]
    assert "function-calling" in hy3["supported_features"]  # reviewed features kept
    assert hy3["context_length"] > 0
    tencent.write_provider_manifest(result)
    manifest = (tencent.CATALOG.manifest_path).read_text()
    assert result.fetched_url == json.loads(manifest)["pricing_source"] == tencent_cloud_api.SOURCE_URL
    assert "test-secret" not in manifest and "test-key" not in manifest


def _set_hy4(body: dict[str, Any], prices: tuple[str, str, str]) -> None:
    for item, price in zip(model("hy4", body["Response"]["ModelSet"])["ModelChargingInfo"][0]["ChargingItems"], prices, strict=True):
        item["Price"] = price


def test_live_scheduled_alias_rows_do_not_block_or_inherit_approved_prices(
    api_mode: dict[str, Any],
) -> None:
    source = api_mode["Response"]["ModelSet"]
    approved = model("deepseek-v4-pro-0813", source)
    held = {
        "deepseek/deepseek-flash": [],
        "deepseek-v4-pro-202606": ["deepseek/deepseek-v4-pro-0813", "deepseek/deepseek-v4-pro"],
    }
    for native, aliases in held.items():
        source.append({**approved, "ModelId": native, "ExtraModelIds": aliases})
    api_mode["Response"]["TotalCount"] = len(source)
    approved["ExtraModelIds"] = ["deepseek-unreviewed-alias"]
    specs, prices = tencent._api_models(("id", "key"))
    assert prices["deepseek-v4-pro-0813"] == historical_prices()["deepseek-v4-pro-0813"]
    for native in [*held, *held["deepseek-v4-pro-202606"], "deepseek-unreviewed-alias"]:
        assert native not in specs and native not in prices


@pytest.mark.parametrize(("now", "expected"), [
    (datetime(2026, 12, 29, 15, 59, 59, tzinfo=UTC), True),
    (datetime(2026, 12, 29, 16, 0, tzinfo=UTC), False),
])
def test_pre_offline_hy3_is_eligible_only_before_announced_cutoff(
    monkeypatch: pytest.MonkeyPatch, api_mode: dict[str, Any], now: datetime, expected: bool,
) -> None:
    rows = api_mode["Response"]["ModelSet"]
    model("hy3", rows).update(Status="pre-offline", ExtraModelIds=["hy3-extra"])
    # No retirement notice covers this one, so pre-offline keeps it out.
    model("glm-5.2", rows)["Status"] = "pre-offline"
    model("glm-5.3", rows)["Status"] = "discontinued"
    monkeypatch.setattr(tencent, "_now", lambda: now)
    feed = [{"id": row["ModelId"], "status": row["Status"]} for row in rows]
    feed.append({"id": "hy3-extra", "status": "pre-offline"})
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": feed})
    result = tencent.fetch()
    assert ("tencent/hy3" in result.prices) is expected
    assert {"tencent/hy3-extra", "z-ai/glm-5.2", "z-ai/glm-5.3"}.isdisjoint(result.prices)
    assert "z-ai/glm-5.3-flash" in result.prices


@pytest.mark.parametrize(("native", "model_id", "cutoff"), [
    ("step-5-preview", "stepfun/step-5-preview", datetime(2027, 1, 2, 16, tzinfo=UTC)),
    ("kimi-k2.7-code", "moonshotai/kimi-k2.7-code", datetime(2027, 1, 6, 16, tzinfo=UTC)),
    ("kimi-k2.7-code-highspeed", "moonshotai/kimi-k2.7-code-highspeed", datetime(2027, 1, 6, 16, tzinfo=UTC)),
    ("deepseek-v4.1-flash", "deepseek/deepseek-v4.1-flash", datetime(2027, 1, 21, 16, tzinfo=UTC)),
])
def test_pre_offline_notice_models_are_served_until_their_own_cutoff(
    monkeypatch: pytest.MonkeyPatch, api_mode: dict[str, Any], native: str, model_id: str, cutoff: datetime,
) -> None:
    rows = api_mode["Response"]["ModelSet"]
    model(native, rows)["Status"] = "pre-offline"
    feed = [{"id": row["ModelId"], "status": row["Status"]} for row in rows]
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": feed})
    for now, expected in ((cutoff - timedelta(seconds=1), True), (cutoff, False)):
        monkeypatch.setattr(tencent, "_now", lambda now=now: now)
        # The shared writer also drops retired routes by the lifecycle clock.
        monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda now=now: now)
        assert (model_id in tencent.fetch().prices) is expected


def test_hy4_promotion_price_stores_the_list_tariff_inside_its_window(
    monkeypatch: pytest.MonkeyPatch, api_mode: dict[str, Any],
) -> None:
    _set_hy4(api_mode, ("0.417", "1.2505", "0.021"))
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": [{"id": "hy4", "status": "online"}]})
    monkeypatch.setattr(tencent, "_now", lambda: datetime(2026, 12, 2, tzinfo=UTC))
    assert tencent.fetch().prices["tencent/hy4"].tiers == [PriceTier(None, 834_000, 2_501_000, 42_000)]


def test_hy4_promotion_price_outside_its_window_needs_review(
    monkeypatch: pytest.MonkeyPatch, api_mode: dict[str, Any],
) -> None:
    _set_hy4(api_mode, ("0.417", "1.2505", "0.021"))
    monkeypatch.setattr(tencent, "_now", lambda: datetime(2027, 1, 2, tzinfo=UTC))
    with pytest.raises(ValueError, match="HY4 list tariff changed"):
        tencent._api_models(("id", "key"))


def test_scheduled_off_peak_price_change_needs_review(api_mode: dict[str, Any]) -> None:
    body = copy.deepcopy(api_mode)
    for item in model("deepseek-v4.1-flash", body["Response"]["ModelSet"])["ModelChargingInfo"][0]["ChargingItems"]:
        item["Price"], item["PeakPrice"] = "0.2", "0.4"
    api_mode["Response"]["ModelSet"] = body["Response"]["ModelSet"]
    tencent._normalize_rows([{"id": "deepseek-v4.1-flash", "status": "online"}])
    with pytest.raises(ValueError, match="scheduled price changed"):
        tencent._load_prices()


def test_without_api_credentials_the_documentation_path_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TENCENTCLOUD_SECRET_ID", raising=False)
    monkeypatch.delenv("TENCENTCLOUD_SECRET_KEY", raising=False)
    fetched: list[str] = []

    def document(url: str) -> str:
        fetched.append(url)
        return (FIXTURES / "tencent_models_2026-09-29.html").read_text()

    monkeypatch.setattr(tencent, "fetch_html", document)
    tencent._normalize_rows([{"id": "hy3", "status": "online"}])
    assert fetched == [tencent.MODELS_DOC_URL]
