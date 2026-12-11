from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from scripts.pricing.providers import bfl
from trusted_router.provider_manifest_policy import provider_manifest_row_pricing_deadlines


def test_quality_promo_is_exact_time_bounded_and_isolated() -> None:
    before = datetime(2026, 12, 11, tzinfo=UTC)
    html = ('<h3><a>FLUX 3.1 Image Quality</a><span class="pricing-badge--promo">50% off until 17 Dec</span></h3>'
            '<dl><dt>1K</dt><dd><s>$0.03</s><span class="pricing-price--promo">$0.015/img</span></dd></dl>')
    assert bfl._quality_promo(html, before)
    assert not bfl._quality_promo(html, bfl.QUALITY_PROMO_END)
    for invalid in (html + html, html.replace("17 Dec", "7 Jan"), html.replace("Quality", "Fast"),
                    html.replace("$0.015", "$0.03"), html.replace("1K", "2K"), html.replace("$0.03", "$0.30")):
        assert not bfl._quality_promo(invalid, before)
    deadlines = provider_manifest_row_pricing_deadlines('bfl', {'models': [
        {'id': bfl.FLUX3}, {'id': bfl.FLUX31, 'pricing_valid_until': bfl.QUALITY_PROMO_END.isoformat()}]})
    assert deadlines == {bfl.FLUX31: bfl.QUALITY_PROMO_END}
    assert provider_manifest_row_pricing_deadlines('bfl', {'models':[{'id':bfl.FLUX31}]})[bfl.FLUX31] < before


def calculator_html(cards: list[dict[str, Any]]) -> str:
    payload = '53:' + json.dumps(["$", "div", None, {"data": {"pricingCards": cards}}])
    return '<script>self.__next_f.push(' + json.dumps([1, payload + '\n']) + ')</script>'


def test_calculator_prices_are_first_megapixel_credits_not_dollars() -> None:
    html = calculator_html([
        {"apiEndpoint": "/v1/flux-2-klein-4b", "firstMpPrice": 1.4, "mpPrice": 0.1},
        {"apiEndpoint": "/v1/flux-2-flex", "firstMpPrice": 5, "mpPrice": 5},
        {"apiEndpoint": "/v1/flux-3-image", "firstMpPrice": 999},
    ])
    assert bfl._parse_calculator_pricing(html) == {
        "black-forest-labs/flux-2-klein-4b": 14_000,
        "black-forest-labs/flux-2-flex": 50_000,
    }


@pytest.mark.parametrize("value", [None, True, 0, -1, "NaN", "Infinity", "bad", 0.000001])
def test_calculator_rejects_invalid_prices(value: Any) -> None:
    with pytest.raises(ValueError, match="BFL calculator"):
        bfl._parse_calculator_pricing(calculator_html([
            {"apiEndpoint": "/v1/flux-2-pro", "firstMpPrice": value},
        ]))


def test_calculator_rejects_conflicting_prices() -> None:
    with pytest.raises(ValueError, match="conflicting"):
        bfl._parse_calculator_pricing(calculator_html([
            {"apiEndpoint": "/v1/flux-2-pro", "firstMpPrice": 3},
            {"apiEndpoint": "/v1/flux-2-pro", "firstMpPrice": 4},
        ]))


def klein_price(value: str) -> str:
    return ('<h3><a href="/models/flux-3-image-klein">Klein</a></h3><dl>'
            '<dt>768 × 768</dt><dd>$0.008/img</dd><dt>1K</dt><dd>'
            + value + '</dd><dt>2K</dt><dd>$0.014/img</dd></dl>')


def test_klein_uses_only_its_exact_1k_per_image_quote() -> None:
    html = klein_price("$0.009 /img")
    assert bfl._parse_calculator_pricing(html) == {bfl.KLEIN3: 9_000}
    sibling = klein_price("$0.048/img").replace("flux-3-image-klein", "flux-3-image")
    assert bfl._parse_calculator_pricing(sibling + html) == {bfl.FLUX3: 48_000, bfl.KLEIN3: 9_000}
    assert bfl._parse_calculator_pricing(html.replace("flux-3-image-klein", "flux-3.1-image")) == {}
    with pytest.raises(ValueError, match="ambiguous"):
        bfl._parse_calculator_pricing(klein_price("$0.009/MP"))
    with pytest.raises(ValueError, match="conflicting"):
        bfl._parse_calculator_pricing(html + klein_price("$0.019/img"))


def test_fetch_uses_calculator_when_documentation_price_cells_are_empty(monkeypatch) -> None:
    prices = [1.4, 1.5, 3, 7, 5]
    cards = [
        {"apiEndpoint": f"/v1/{upstream}", "firstMpPrice": price}
        for (_, upstream), price in zip((v for v in bfl.MODELS.values() if v[0] not in bfl.GRID_MODELS.values()),
                                        prices, strict=True)
    ]
    seen: list[str] = []

    def fetch_html(url: str) -> str:
        seen.append(url)
        if url == bfl.PRICING_URL:
            return "<table><tr><td>FLUX.2 [pro]</td><td>from </td></tr></table>"
        return calculator_html(cards) + klein_price("$0.009/img") + klein_price("$0.048/img").replace("flux-3-image-klein", "flux-3-image")

    def get(_self: httpx.Client, url: str, **_kwargs: Any) -> httpx.Response:
        body = {"paths": {"/v1/flux-3-image-klein": {}, "/v1/flux-3-image": {}, **{card["apiEndpoint"]: {} for card in cards}}}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    monkeypatch.setenv("BFL_API_KEY", "test-only")
    monkeypatch.setattr(bfl, "fetch_html", fetch_html)
    monkeypatch.setattr(httpx.Client, "get", get)
    monkeypatch.setattr(bfl, "_DISCOVERED_ROWS", {})
    result = bfl.fetch()
    assert seen == [bfl.PRICING_URL, "https://bfl.ai/pricing"]
    assert result.fetched_url == "https://bfl.ai/pricing"
    assert len(result.prices) == 7
    assert bfl._DISCOVERED_ROWS["black-forest-labs/flux-2-pro"][
        "fixed_output_price_microdollars"
    ] == {"1k": 30_000}
