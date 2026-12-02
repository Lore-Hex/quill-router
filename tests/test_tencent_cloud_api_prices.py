"""Tencent TokenHub prices from the signed Tencent Cloud API (DescribeModelList)."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.base import ModelPrice, PriceTier
from scripts.pricing.providers import _direct_openai, tencent, tencent_cloud_api
from trusted_router.pricing import _provider_manifest_price_tiers, select_price_tier

FIXTURES = Path(__file__).parent / "fixtures/pricing"
MANIFEST = Path(__file__).parents[1] / "src/trusted_router/data/provider_models/tencent.json"
SCHEDULED = frozenset({"deepseek-v4.1-flash", "deepseek-v4-flash-0731", "deepseek-v4-pro-0813"})


def api_body() -> dict[str, Any]:
    return json.loads((FIXTURES / "tencent_describe_model_list.json").read_text())


def models() -> list[dict[str, Any]]:
    return list(api_body()["Response"]["ModelSet"])


def model(native_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    return next(row for row in rows if row["ModelId"] == native_id)


def committed_prices() -> dict[str, ModelPrice]:
    """The last known-good documentation refresh, as committed."""
    result = {}
    for row in json.loads(MANIFEST.read_text())["models"]:
        tiers = row.get("price_tiers") or [{
            "max_prompt_tokens": None, **{key: row.get(key) for key in (
                "input_token_price_per_m", "output_token_price_per_m", "cached_input_token_price_per_m",
            )},
        }]
        result[row["upstream_id"]] = ModelPrice(tiers=[PriceTier(
            tier["max_prompt_tokens"], tier["input_token_price_per_m"],
            tier["output_token_price_per_m"], tier["cached_input_token_price_per_m"],
        ) for tier in tiers])
    return result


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
    committed = committed_prices()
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


def test_api_unscheduled_model_with_peak_price_needs_review() -> None:
    rows = models()
    model("hy3", rows)["ModelChargingInfo"][0]["ChargingItems"][0]["PeakPrice"] = "0.264"
    with pytest.raises(ValueError, match="requires runtime billing support"):
        tencent_cloud_api.parse_model_list(rows, scheduled_ids=SCHEDULED)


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


def test_refresh_uses_the_signed_api_instead_of_challenged_docs(
    monkeypatch: pytest.MonkeyPatch, api_mode: dict[str, Any],
) -> None:
    rows = [{"id": row["ModelId"], "status": "online"} for row in api_mode["Response"]["ModelSet"]]
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": rows})
    result = tencent.fetch()
    committed = committed_prices()
    assert {"tencent/hy3", "z-ai/glm-5.3-flash", "tencent/hy4", "deepseek/deepseek-v4.1-flash"} <= set(result.prices)
    for model_id, price in result.prices.items():
        assert price == committed[tencent.UPSTREAM_ID_MAP[model_id]], model_id
    hy3 = tencent.CATALOG.discovered_rows["tencent/hy3"]
    assert "function-calling" in hy3["supported_features"]  # reviewed features kept
    assert hy3["context_length"] > 0
    tencent.write_provider_manifest(result)
    manifest = (tencent.CATALOG.manifest_path).read_text()
    assert "test-secret" not in manifest and "test-key" not in manifest


def _set_hy4(body: dict[str, Any], prices: tuple[str, str, str]) -> None:
    for item, price in zip(model("hy4", body["Response"]["ModelSet"])["ModelChargingInfo"][0]["ChargingItems"], prices, strict=True):
        item["Price"] = price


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
