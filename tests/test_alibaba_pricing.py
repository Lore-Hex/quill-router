from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts.pricing import refresh
from scripts.pricing.providers import alibaba
from trusted_router import provider_lifecycle
from trusted_router.catalog import MODEL_ENDPOINTS, effective_endpoint
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214


class FakeResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, object]:
        return self._payload


def _expected_model_rows() -> list[dict[str, object]]:
    return [
        {"id": "glm-5.2", "created": 1},
        {"id": "kimi-k2.7-code", "created": 2},
        {"id": "deepseek-v4-flash", "created": 3},
        {"id": "deepseek-v4-flash-0731", "created": 4},
        {"id": "deepseek-v4-pro", "created": 5},
        {"id": "qwen3.7-flash", "created": 6},
        {"id": "qwen3.7-flash-2026-07-15", "created": 7},
        {"id": "qwen3.7-max", "created": 8},
        {"id": "qwen3.7-plus", "created": 9},
        {"id": "qwen4-max", "created": 10},
    ]


def test_qwen_37_flash_uses_published_context_price_tiers() -> None:
    price = alibaba._price("qwen3.7-flash")  # noqa: SLF001

    assert price is not None
    assert [
        (
            tier.max_prompt_tokens,
            tier.prompt_micro_per_m,
            tier.completion_micro_per_m,
            tier.prompt_cached_micro_per_m,
        )
        for tier in price.tiers
    ] == [
        (32_000, 30_000, 130_000, 6_000),
        (256_000, 100_000, 400_000, 20_000),
        (None, 200_000, 800_000, 40_000),
    ]


def test_deepseek_v4_flash_family_uses_published_ga_price() -> None:
    for upstream_id in (
        "deepseek-v4-flash",
        "deepseek-v4-flash-us",
        "deepseek-v4-flash-0731",
        "deepseek-v4-flash-0731-us",
    ):
        price = alibaba._price(upstream_id)  # noqa: SLF001

        assert price is not None
        assert price.prompt_micro_per_m == 138_000
        assert price.completion_micro_per_m == 275_000
        assert price.tiers[0].prompt_cached_micro_per_m == 28_000


def test_qwen4_35b_exact_frankfurt_sku_and_prepaid_markup(monkeypatch, tmp_path) -> None:
    from tests.pinned_manifests import serve_committed_route

    price = alibaba._price("qwen4-35b-a3b")
    assert price is not None
    assert (price.prompt_micro_per_m, price.completion_micro_per_m,
            price.tiers[0].prompt_cached_micro_per_m) == (57_000, 339_000, 3_000)
    assert alibaba._price("qwen4-35b-a3b-preview") is None
    key = "qwen/qwen4-35b-a3b@alibaba/prepaid"
    serve_committed_route(monkeypatch, tmp_path, key)
    route = MODEL_ENDPOINTS[key]
    assert route.upstream_id == "qwen4-35b-a3b"
    tier, = route.price_tiers
    assert (tier.prompt_price_microdollars_per_million_tokens, tier.completion_price_microdollars_per_million_tokens,
            tier.prompt_cached_price_microdollars_per_million_tokens) == (60_135, 357_645, 10_000)


def test_qwen4_max_price_is_for_the_exact_frankfurt_sku() -> None:
    price = alibaba._price("qwen4-max")
    assert price is not None
    assert [
        (t.max_prompt_tokens, t.prompt_micro_per_m, t.completion_micro_per_m, t.prompt_cached_micro_per_m)
        for t in price.tiers
    ] == [
        (None, 1_413_000, 4_240_000, 71_000),
    ]
    for unreviewed in ("qwen4-max-preview", "qwen4-max-latest", "qwen4-max-us"):
        assert alibaba._price(unreviewed) is None


def test_committed_qwen4_max_prepaid_route_applies_standard_markup_once(monkeypatch, tmp_path) -> None:
    from tests.pinned_manifests import serve_committed_route

    # The committed row's tariff, whether or not the hourly refresh has the
    # route down this hour.
    serve_committed_route(monkeypatch, tmp_path, "qwen/qwen4-max@alibaba/prepaid")
    route = MODEL_ENDPOINTS["qwen/qwen4-max@alibaba/prepaid"]
    assert route.upstream_id == "qwen4-max"
    tier, = route.price_tiers
    assert tier.max_prompt_tokens is None
    assert tier.prompt_price_microdollars_per_million_tokens == 1_490_715
    assert tier.completion_price_microdollars_per_million_tokens == 4_473_200
    assert tier.prompt_cached_price_microdollars_per_million_tokens == 74_905


def test_deepseek_preview_manifest_rows_name_the_dated_replacements() -> None:
    global_row = alibaba._manifest_row(  # noqa: SLF001
        model_id="deepseek/deepseek-v4-flash",
        native_id="deepseek-v4-flash",
        source_row={},
    )
    us_row = alibaba._manifest_row(  # noqa: SLF001
        model_id="deepseek/deepseek-v4-flash-us",
        native_id="deepseek-v4-flash-us",
        source_row={},
    )

    assert global_row["retirement_at"] == "2026-10-09T16:00:00Z"
    assert global_row["replacement_model_id"] == (
        "deepseek/deepseek-v4-flash-0731"
    )
    assert us_row["retirement_at"] == "2026-10-09T16:00:00Z"
    assert us_row["replacement_model_id"] == (
        "deepseek/deepseek-v4-flash-0731-us"
    )


def test_fetch_discovers_qwen_37_flash_alias_and_snapshot(monkeypatch) -> None:  # noqa: ANN001
    class FakeClient:
        def __init__(self, **_kwargs) -> None:  # noqa: ANN003
            return None

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, *_args, **_kwargs) -> FakeResponse:  # noqa: ANN002, ANN003
            return FakeResponse({"data": _expected_model_rows()})

    monkeypatch.setattr(alibaba.httpx, "Client", FakeClient)

    result = alibaba.fetch()

    assert "qwen/qwen3.7-flash" in result.prices
    assert alibaba.UPSTREAM_ID_MAP["qwen/qwen3.7-flash"] == "qwen3.7-flash"
    assert (
        alibaba.UPSTREAM_ID_MAP["qwen/qwen3.7-flash-2026-07-15"]
        == "qwen3.7-flash-2026-07-15"
    )
    assert alibaba._DISCOVERED_MANIFEST_ROWS["qwen/qwen3.7-flash"][  # noqa: SLF001
        "context_length"
    ] == 1_048_576
    assert alibaba._DISCOVERED_MANIFEST_ROWS[  # noqa: SLF001
        "deepseek/deepseek-v4-flash-0731"
    ]["context_length"] == 1_000_000


def test_parser_filters_retired_deepseek_preview_from_stale_feed(
    monkeypatch,
) -> None:  # noqa: ANN001
    class FakeClient:
        def __init__(self, **_kwargs) -> None:  # noqa: ANN003
            return None

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, *_args, **_kwargs) -> FakeResponse:  # noqa: ANN002, ANN003
            return FakeResponse({"data": _expected_model_rows()})

    monkeypatch.setattr(alibaba.httpx, "Client", FakeClient)
    cutoff = provider_lifecycle.ALIBABA_OCTOBER_2026_RETIREMENT_AT
    monkeypatch.setattr(
        provider_lifecycle,
        "_utc_now",
        lambda: cutoff - timedelta(microseconds=1),
    )

    before = alibaba.fetch()
    assert "deepseek/deepseek-v4-flash" in before.prices
    assert "deepseek/deepseek-v4-flash-0731" in before.prices

    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: cutoff)
    after = alibaba.fetch()

    assert "deepseek/deepseek-v4-flash" not in after.prices
    assert "deepseek/deepseek-v4-flash" not in alibaba._DISCOVERED_MANIFEST_ROWS
    assert "deepseek/deepseek-v4-flash-0731" in after.prices


def test_manifest_refresh_appends_new_models_with_tiered_prices(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / "alibaba.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "alibaba",
                "models": [
                    {
                        "id": "qwen/qwen3.7-plus",
                        "upstream_id": "qwen3.7-plus",
                        "display_name": "Qwen3.7 Plus",
                        "endpoints": ["chat/completions"],
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "price_tiers": [
                            {
                                "max_prompt_tokens": 256_000,
                                "input_token_price_per_m": 400_000,
                                "output_token_price_per_m": 1_600_000,
                            },
                            {
                                "max_prompt_tokens": None,
                                "input_token_price_per_m": 1_200_000,
                                "output_token_price_per_m": 4_800_000,
                            },
                        ],
                    },
                    {
                        "id": "qwen/qwen4-max",
                        "upstream_id": "qwen4-max",
                        "routable": False,
                        "routable_reason": "price-unavailable",
                        "unresolved_since": "2026-11-11",
                    },
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    class FakeClient:
        def __init__(self, **_kwargs) -> None:  # noqa: ANN003
            return None

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, *_args, **_kwargs) -> FakeResponse:  # noqa: ANN002, ANN003
            return FakeResponse({"data": _expected_model_rows()})

    monkeypatch.setattr(alibaba, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(alibaba.httpx, "Client", FakeClient)

    result = alibaba.fetch()
    notes = alibaba.write_provider_manifest(result)

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_id = {row["id"]: row for row in raw["models"]}
    flash = by_id["qwen/qwen3.7-flash"]
    existing_priced_ids = {"qwen/qwen3.7-plus", "qwen/qwen4-max"}
    appended_count = len(set(result.prices) - existing_priced_ids)
    assert notes == [
        "alibaba: refreshed provider_models/alibaba.json "
        f"({len(result.prices)} priced rows, appended {appended_count})"
    ]
    assert flash["upstream_id"] == "qwen3.7-flash"
    assert flash["input_token_price_per_m"] == 30_000
    assert flash["output_token_price_per_m"] == 130_000
    assert flash["price_tiers"][-1] == {
        "max_prompt_tokens": None,
        "input_token_price_per_m": 200_000,
        "output_token_price_per_m": 800_000,
        "cached_input_token_price_per_m": 40_000,
    }
    assert by_id["qwen/qwen3.7-plus"]["display_name"] == "Qwen3.7 Plus"
    assert len(by_id["qwen/qwen3.7-plus"]["price_tiers"]) == 2
    recovered = by_id["qwen/qwen4-max"]
    assert recovered.get("routable", True) is True
    assert "routable_reason" not in recovered and "unresolved_since" not in recovered
    assert recovered["input_token_price_per_m"] == 1_413_000
    assert recovered["output_token_price_per_m"] == 4_240_000
    assert recovered["cached_input_token_price_per_m"] == 71_000


TURBO_PRICE = """# qwen-image-2.1-turbo
## Pricing
<Tab title="Germany (Frankfurt)">
Scope: Global
<table><tr><th>Billing Item</th><th>Price (USD)</th><th>Unit</th></tr>
<tr><td>Image Generation</td><td>0.014133</td><td>Per image</td></tr></table>
</Tab>
"""
OMNI_PRICE = """<Tab title="Germany (Frankfurt)">
| **Model ID** | **Service Deployment Scope** | **Input unit price (per million tokens)** | **Cache hit input unit price (per million tokens)** | **Output unit price (per million tokens)** |
| `qwen3.8-omni-flash` | Global | $0.113 | $0.014 | $0.382 |
</Tab>"""


FLASH_HOURS = (
    "Peak hours are 9:00\u201312:00 and 14:00\u201318:00, Monday to Friday (UTC+8); all other times are off-peak hours. "
    "Weekends (including makeup workdays) and Chinese public holidays are off-peak all day.\n")


def _flash_section(native: str, *tabs: str) -> str:
    return f"""### `{native}` <span id="x" />
#### Context limits
<Tab title="Germany (Frankfurt)">
| Maximum input | 1M |
</Tab>
#### Model Price

This topic shows only the original model invocation prices, excluding limited-time offers and other promotional information. \
Go to [Model Studio console](https://modelstudio.console.alibabacloud.com/model/market) to view promotional offers.

{FLASH_HOURS}<Tabs>
{"".join(tabs)}</Tabs>
#### Rate limits
<Tab title="Germany (Frankfurt)">
| RPM | 600 |
</Tab>
"""


def _flash_tab(title: str, scope: str, *rates: str) -> str:
    items = ("Input (off-peak)", "Input (peak)", "Output (off-peak)", "Output (peak)",
             "Input (cache hit, off-peak)", "Input (cache hit, peak)")
    rows = "".join(f"| {item:27} | {rate:11} | per million tokens |\n" for item, rate in zip(items, rates, strict=True))
    return (f'  <Tab title="{title}">\n    Deployment scope: {scope}\n\n'
            f"| Billing item | Price (USD) | Unit |\n| --- | --- | --- |\n{rows}  </Tab>\n")


# deepseek-v4-1-flash.md on 2027-01-01: one section for each snapshot.
FLASH_SINGAPORE = _flash_tab("Singapore", "International", "0.15", "0.3", "0.6", "1.2", "0.003", "0.006")
FLASH_FRANKFURT = _flash_tab("Germany (Frankfurt)", "Global", "0.141", "0.283", "0.565", "1.131", "0.003", "0.006")
FLASH_1214 = _flash_section("deepseek-v4.1-flash-1214", FLASH_SINGAPORE, FLASH_FRANKFURT)
FLASH_PAGE = "# deepseek-v4.1-flash\n" + _flash_section(
    "deepseek-v4.1-flash-1017", FLASH_SINGAPORE, FLASH_FRANKFURT.replace("0.141", "0.1")) + FLASH_1214


@pytest.mark.parametrize(("at", "period", "retail"), [
    # Friday 2026-12-18 in Beijing: each edge of both windows.
    ("2026-12-18T00:59:59Z", "off_peak", (148755, 596075, 10000)),
    ("2026-12-18T01:00:00Z", "peak", (298565, 1193205, 10000)),
    ("2026-12-18T03:59:59Z", "peak", (298565, 1193205, 10000)),
    ("2026-12-18T04:00:00Z", "off_peak", (148755, 596075, 10000)),
    ("2026-12-18T05:59:59Z", "off_peak", (148755, 596075, 10000)),
    ("2026-12-18T06:00:00Z", "peak", (298565, 1193205, 10000)),
    ("2026-12-18T09:59:59Z", "peak", (298565, 1193205, 10000)),
    ("2026-12-18T10:00:00Z", "off_peak", (148755, 596075, 10000)),
    # Saturday and Sunday, and Monday from its first window on.
    ("2026-12-19T01:00:00Z", "off_peak", (148755, 596075, 10000)),
    ("2026-12-20T06:00:00Z", "off_peak", (148755, 596075, 10000)),
    ("2026-12-21T01:00:00Z", "peak", (298565, 1193205, 10000)),
])
def test_frankfurt_weekday_tariff_and_weekends_off_peak(at, period, retail):
    route = ModelEndpoint(id=DEEPSEEK_FLASH_1214 + "@alibaba/prepaid", model_id=DEEPSEEK_FLASH_1214,
                          provider="alibaba", usage_type="prepaid")
    schedule = provider_lifecycle.provider_pricing_schedule("alibaba", route.model_id, at=at)
    assert schedule == {
        "kind": "time_of_day", "timezone": "Asia/Shanghai", "current_period": period,
        "peak_windows": [{"start": "09:00", "end": "12:00"}, {"start": "14:00", "end": "18:00"}],
        "weekend_off_peak": {"timezone": "Asia/Shanghai", "days": ["Saturday", "Sunday"]},
        "rate_locked_at": "authorization",
    }
    priced = effective_endpoint(route, at=at)
    tier, = priced.price_tiers
    assert priced.price_tiers == priced.published_price_tiers
    assert (tier.prompt_price_microdollars_per_million_tokens, tier.completion_price_microdollars_per_million_tokens,
            tier.prompt_cached_price_microdollars_per_million_tokens) == retail
    assert provider_lifecycle.provider_price_microdollars("alibaba", "deepseek/deepseek-v4.1-flash", at=at) is None


@pytest.mark.parametrize("provider", ["alibaba", "tencent"])
def test_the_pricing_page_gives_the_beijing_hours(provider, client, monkeypatch):
    from bs4 import BeautifulSoup

    from tests import catalog_vehicles
    from trusted_router import catalog

    model_id = DEEPSEEK_FLASH_1214 if provider == "alibaba" else "deepseek/deepseek-v4.1-flash"
    # Before Tencent retires this model (2027-01-21).
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: datetime(2026, 12, 26, tzinfo=UTC))
    template = next(e for e in catalog_vehicles.registry_endpoints().values()
                    if e.provider == provider and e.usage_type == "Credits")
    route = replace(template, id=f"{model_id}@{provider}/prepaid", model_id=model_id, catalog_valid_until=None)
    base = next(iter(catalog.MODELS.values()))
    monkeypatch.setitem(catalog.MODELS, model_id, replace(base, id=model_id, name="DeepSeek Flash"))
    monkeypatch.setitem(catalog.MODEL_ENDPOINTS, route.id, route)
    page = client.get(f"/models/{model_id}/pricing")
    assert page.status_code == 200
    (row,) = [" ".join(tr.get_text(" ", strip=True).split())
              for tr in BeautifulSoup(page.text, "html.parser").select("table[data-reference-table] tbody tr")
              if tr.select_one(f'a[href="/providers/{provider}"]')]
    assert row.endswith(
        "authorization-time pricing. Weekday peak windows are 09:00\u201312:00 Beijing time and "
        "14:00\u201318:00 Beijing time. Weekends are off-peak all day in Beijing time."
    ), row


@pytest.mark.parametrize("change", ["9:00", "14:00", "Friday", "Weekends", "holidays", "Germany", "Global", "million", "USD", "1214", "0.141", "0.283", "0.565", "1.131", "0.006", "0.003", "cache hit, peak"])
def test_frankfurt_rejects_tariff_drift(change):
    with pytest.raises(ValueError):
        alibaba._flash_tariff(FLASH_PAGE.replace(change, "?"))


def test_frankfurt_price_is_read_from_the_section_and_the_region_of_our_route():
    tier, = alibaba._flash_tariff(FLASH_PAGE).tiers
    assert (tier.prompt_micro_per_m, tier.completion_micro_per_m, tier.prompt_cached_micro_per_m) == (141000, 565000, 3000)


@pytest.mark.parametrize("page", [
    _flash_section("deepseek-v4.1-flash-1214", FLASH_SINGAPORE, FLASH_FRANKFURT, FLASH_FRANKFURT),
    _flash_section("deepseek-v4.1-flash-1214", FLASH_SINGAPORE),
    _flash_section("deepseek-v4.1-flash-1017", FLASH_FRANKFURT),
    FLASH_PAGE.replace("  </Tab>", "| Input (long) | 1 | per million tokens |\n  </Tab>"),
    FLASH_PAGE + FLASH_1214.replace("0.141", "0.2"),  # Two sections for our model.
    # Ours has no prices, and the next one starts with an indented heading.
    "### `deepseek-v4.1-flash-1214`\n" + FLASH_1214.replace("###", " ###", 1).replace("1214", "1017"),
    # Frankfurt states other hours than the ones above the tabs, or the hours stand in Singapore's tab only.
    FLASH_1214.replace("    Deployment scope: Global", "    Deployment scope: Global\n\n    Peak hours: 10:00 to 12:00 only."),
    FLASH_1214.replace("#### Model Price", "#### Model Price (Batch)"),
    FLASH_1214.replace("</Tabs>", "</Tabs>\nIn Germany (Frankfurt), only 10:00 to 12:00 is peak."),
    FLASH_1214.replace("promotional offers.", "promotional offers. In Germany (Frankfurt), only 10:00 to 12:00 is peak."),
    FLASH_1214.replace("<Tabs>", "Exception: in Germany (Frankfurt), only 10:00 to 12:00 is peak.\n<Tabs>"),
    FLASH_1214.replace(FLASH_HOURS, "").replace("    Deployment scope: International", FLASH_HOURS),
    # A second price of the same item, with the separator in another Markdown form.
    FLASH_1214.replace("| --- | --- | --- |\n", "--- | --- | ---\n| Input (off-peak) | 0.001 | per thousand tokens |\n"),
])
def test_frankfurt_rejects_a_missing_second_or_longer_price_table(page):
    with pytest.raises(ValueError):
        alibaba._flash_tariff(page)


def test_frankfurt_exact_sku_canary_recovery_and_no_operator_override(tmp_path, monkeypatch):
    path = tmp_path / "alibaba.json"
    row = {"id": DEEPSEEK_FLASH_1214, "upstream_id": alibaba.FLASH_NATIVE,
           "routable": False, "routable_reason": "awaiting-price"}
    path.write_text(json.dumps({"models": [row]}))
    live = {"id": alibaba.FLASH_NATIVE}
    monkeypatch.setattr(alibaba, "MANIFEST_PATH", path)
    monkeypatch.setattr(alibaba, "URL", alibaba.FRANKFURT + "/models")
    monkeypatch.setattr(alibaba, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(alibaba, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(alibaba, "catalog_get", lambda *a, **kw: FakeResponse({"data": [*_expected_model_rows(), live]}))
    calls = []

    def canary(**kw):
        calls.append(kw["model"])
        assert kw["base_url"] == alibaba.FRANKFURT
        assert kw["require_model_match"] and kw["require_visible_content"] and kw["require_usage"]
        return len(calls) == 2

    monkeypatch.setattr(alibaba, "probe_openai_chat", canary)

    def publish():
        result = alibaba.fetch()
        tier, = result.prices[DEEPSEEK_FLASH_1214].tiers
        assert (tier.prompt_micro_per_m, tier.completion_micro_per_m, tier.prompt_cached_micro_per_m) == (141000, 565000, 3000)
        alibaba.write_provider_manifest(result)
        return next(r for r in json.loads(path.read_text())["models"] if r["id"] == DEEPSEEK_FLASH_1214)

    assert publish()["routable_reason"] == "provider-canary-failed"
    assert publish()["routable"] is True
    assert "routable_reason" not in publish()
    row["routable_reason"] = "operator-disabled"
    path.write_text(json.dumps({"models": [row]}))
    assert publish()["routable_reason"] == "operator-disabled"
    assert calls == [alibaba.FLASH_NATIVE] * 2
    live["pricing"] = "new-price-schema"
    with pytest.raises(ValueError, match="API rates"):
        alibaba.fetch()


@pytest.fixture(autouse=True)
def offline_rates(monkeypatch):
    rates = {alibaba.TURBO_URL: TURBO_PRICE, alibaba.OMNI_URL: OMNI_PRICE, alibaba.FLASH_URL: FLASH_PAGE}
    monkeypatch.setattr(alibaba, "fetch_html", rates.__getitem__)


@pytest.mark.parametrize(("url", "changed"), [
    (alibaba.FLASH_URL, DEEPSEEK_FLASH_1214), (alibaba.OMNI_URL, alibaba.OMNI_ID),
])
def test_a_price_page_we_cannot_read_holds_only_its_model_on_sale(tmp_path, monkeypatch, url, changed):
    last = {DEEPSEEK_FLASH_1214: (140_000, 560_000), alibaba.OMNI_ID: (110_000, 380_000)}
    path = tmp_path / "alibaba.json"
    models = [{"id": mid, "upstream_id": mid.split("/")[1], "input_token_price_per_m": prompt,
               "output_token_price_per_m": completion, "pricing_source": "before"} for mid, (prompt, completion) in last.items()]
    path.write_text(json.dumps({"models": models}))
    pages = {alibaba.TURBO_URL: TURBO_PRICE, alibaba.OMNI_URL: OMNI_PRICE, alibaba.FLASH_URL: FLASH_PAGE, url: "# Moved"}
    monkeypatch.setattr(alibaba, "MANIFEST_PATH", path)
    monkeypatch.setattr(alibaba, "URL", alibaba.FRANKFURT + "/models")
    monkeypatch.setattr(alibaba, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(alibaba, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(alibaba, "fetch_html", pages.__getitem__)
    monkeypatch.setattr(alibaba, "catalog_get", lambda *a, **kw: FakeResponse(
        {"data": [*_expected_model_rows(), {"id": alibaba.FLASH_NATIVE}]}))

    result = alibaba.fetch()
    alibaba.write_provider_manifest(result)
    rows = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    stated = {DEEPSEEK_FLASH_1214: (141_000, 565_000), alibaba.OMNI_ID: (113_000, 382_000)}
    for mid, price in stated.items():
        assert (rows[mid]["input_token_price_per_m"], rows[mid]["output_token_price_per_m"]) == (
            last[mid] if mid == changed else price)
        assert rows[mid].get("routable", True)
    assert rows[DEEPSEEK_FLASH_1214]["pricing_source"] == ("before" if url == alibaba.FLASH_URL else alibaba.FLASH_URL)
    assert list(result.price_holds) == [changed]
    assert alibaba.EXPECTED_MODELS[0] in result.prices
    # One that is off sale has no price to keep, and none may be made up for it.
    for model in models:
        model.update({"routable": False, "routable_reason": "provider-canary-failed"} if model["id"] == changed else {})
    path.write_text(json.dumps({"models": models}))
    with pytest.raises(ValueError, match="missing"):
        alibaba.fetch()


def test_omni_rates_require_exact_scope_and_units():
    price = alibaba._omni_price(OMNI_PRICE).tiers[0]
    assert (price.prompt_micro_per_m, price.prompt_cached_micro_per_m, price.completion_micro_per_m) == (113000, 14000, 382000)
    for invalid in [OMNI_PRICE * 2, OMNI_PRICE.replace("Germany", "other"), OMNI_PRICE.replace("million", "thousand")]:
        with pytest.raises(ValueError):
            alibaba._omni_price(invalid)


@pytest.mark.parametrize("changed", ["0.014133", "Per image", "Germany (Frankfurt)", "Price (USD)"])
def test_turbo_requires_exact_regional_billing(changed):
    with pytest.raises(ValueError):
        alibaba._verify_turbo_tariff(TURBO_PRICE.replace(changed, "different"))


def test_unknown_live_model_is_discovered_but_held_until_priced(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / "alibaba.json"
    manifest_path.write_text(
        json.dumps({"provider": "alibaba", "models": []}) + "\n",
        encoding="utf-8",
    )

    class FakeClient:
        def __init__(self, **_kwargs) -> None:  # noqa: ANN003
            return None

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, *_args, **_kwargs) -> FakeResponse:  # noqa: ANN002, ANN003
            return FakeResponse(
                {
                    "data": [
                        *_expected_model_rows(),
                        {"id": "new-frontier-model", "created": 9},
                        {"id": "qwen-image-3.0", "created": 9},
                        {"id": "qwen-image-3.0-pro", "created": 9},
                        {"id": "qwen-image-2.1-pro", "created": 9},
                        {"id": "qwen-image-2.1-turbo", "created": 9},
                    ]
                }
            )

    monkeypatch.setattr(alibaba, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(alibaba.httpx, "Client", FakeClient)

    monkeypatch.setattr(alibaba, "fetch_html", lambda url: TURBO_PRICE if url == alibaba.TURBO_URL else pytest.fail(url))
    result = alibaba.fetch()
    alibaba.write_provider_manifest(result)

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_id = {row["id"]: row for row in raw["models"]}
    unresolved = by_id["alibaba/new-frontier-model"]
    assert unresolved["upstream_id"] == "new-frontier-model"
    assert unresolved["routable"] is False
    assert unresolved["routable_reason"] == "awaiting-price"
    assert unresolved["unresolved_since"]
    assert "input_token_price_per_m" not in unresolved
    assert "output_token_price_per_m" not in unresolved
    for mid, price in {"qwen/qwen-image-3": 24754, "qwen/qwen-image-3-pro": 34380,
                       "qwen/qwen-image-2.1-pro": 35333, "qwen/qwen-image-2.1-turbo": 14133}.items():
        image = by_id[mid]
        assert image.get("routable", True)
        assert image["model_type"] == "image" and image["endpoints"] == ["images"]
        assert image["fixed_output_price_microdollars"] == {"1k": price}
        assert mid not in result.prices  # Never publish as token-priced chat.


def test_alibaba_is_wired_to_hourly_refresh() -> None:
    workflow = (
        Path(__file__).parents[1] / ".github" / "workflows" / "refresh-prices.yml"
    ).read_text(encoding="utf-8")

    assert "alibaba" in refresh.PROVIDER_SLUGS
    assert 'cron: "37 * * * *"' in workflow
    assert "ALIBABA_API_KEY:trustedrouter-alibaba-api-key" in workflow
