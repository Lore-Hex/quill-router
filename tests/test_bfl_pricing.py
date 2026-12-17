from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts.pricing import refresh
from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.providers import bfl
from trusted_router import catalog_ingest
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.image_generation import image_pricing_by_resolution
from trusted_router.provider_manifest_policy import (
    PROVIDER_MANIFEST_MAX_AGE_DAYS,
    ROW_ONLY_PRICE_DEADLINES,
    provider_manifest_row_pricing_deadlines,
)

_OTHER_BFL_MODELS = [model_id for model_id, _ in bfl.MODELS.values()]
_VIDEO_PROMO_CARD = (
    '<article><h3><span><a class="pricing-model">FLUX 3.1 Video Quality</a>'
    '<span class="pricing-badge pricing-badge--promo">50% off until 23 Dec</span></span></h3>'
    '<dl><div><dt>HD</dt><dd><s>$0.12</s><span class="pricing-price--promo">$0.06/s</span></dd></div></dl></article>'
)
_FLUX31_DISCOUNT_CARD = (
    '<article><h3><span><a class="pricing-model" href="https://docs.bfl.ai">FLUX 3.1 Image Quality</a>'
    '<span class="pricing-badge pricing-badge--promo">50% off until 17 Dec</span></span></h3>'
    '<dl><div><dt>1K</dt><dd><span><s>$0.03</s><span class="pricing-price pricing-price--promo">'
    '<span>$0.015</span><span>/img</span></span></span></dd></div>'
    '<div><dt>2K</dt><dd><span><s>$0.06</s><span class="pricing-price pricing-price--promo">'
    '<span>$0.03</span><span>/img</span></span></span></dd></div></dl></article>'
)
_FLUX31_REGULAR_CARD = (
    '<article><h3><span><a class="pricing-model" href="https://docs.bfl.ai">FLUX 3.1 Image Quality</a></span></h3>'
    '<dl><div><dt>1K</dt><dd><span class="pricing-price"><span>$0.03</span><span>/img</span></span></dd></div>'
    '<div><dt>2K</dt><dd><span class="pricing-price"><span>$0.06</span><span>/img</span></span></dd></div></dl></article>'
)
# Trimmed from .tmp/bfl_pricing.html (1K and 2K rows retained, real attributes preserved).
_REAL_FLUX31_DISCOUNT_CARD = (
    '<article class="pricing-rule-b flex flex-col gap-4 px-5 py-6" role="listitem" '
    'style="opacity:0;filter:blur(4px);transform:translateY(20px)">'
    '<h3><span><a class="pricing-model" href="https://docs.bfl.ai" rel="noopener noreferrer" target="_blank">'
    "FLUX 3.1 Image Quality</a>"
    '<span class="pricing-badge mt-2 flex w-fit px-2 py-1 pricing-badge--promo">50% off until 17 Dec</span>'
    "</span></h3>"
    '<dl class="flex flex-col gap-2">'
    '<div class="flex items-baseline justify-between gap-3">'
    '<dt class="pricing-muted font-mono text-xs tracking-wider uppercase">1K</dt>'
    '<dd><span class="inline-flex flex-col items-end gap-0.5 md:items-start">'
    '<s class="pricing-muted text-[13px] tabular-nums">$0.03</s>'
    '<span class="pricing-price inline-flex flex-wrap items-baseline pricing-price--promo">'
    '<span class="whitespace-nowrap">$0.015</span><span class="pricing-muted text-[13px]">/img</span>'
    "</span></span></dd></div>"
    '<div class="flex items-baseline justify-between gap-3">'
    '<dt class="pricing-muted font-mono text-xs tracking-wider uppercase">2K</dt>'
    '<dd><span class="inline-flex flex-col items-end gap-0.5 md:items-start">'
    '<s class="pricing-muted text-[13px] tabular-nums">$0.06</s>'
    '<span class="pricing-price inline-flex flex-wrap items-baseline pricing-price--promo">'
    '<span class="whitespace-nowrap">$0.03</span><span class="pricing-muted text-[13px]">/img</span>'
    "</span></span></dd></div></dl>"
    '<ul class="flex flex-col gap-1.5"><li class="flex gap-2 text-sm leading-snug text-black/55">'
    '<span class="mt-[0.5em] size-1 shrink-0 rounded-full bg-black/30"></span>'
    "<span><ul><li>Text to image and image editing, best for typography and fine detail</li></ul></span>"
    "</li></ul></article>"
)
_REAL_FLUX31_REGULAR_CARD = (
    '<article class="pricing-rule-b flex flex-col gap-4 px-5 py-6" role="listitem" '
    'style="opacity:0;filter:blur(4px);transform:translateY(20px)">'
    '<h3><span><a class="pricing-model" href="https://docs.bfl.ai" rel="noopener noreferrer" target="_blank">'
    "FLUX 3.1 Image Quality</a></span></h3>"
    '<dl class="flex flex-col gap-2">'
    '<div class="flex items-baseline justify-between gap-3">'
    '<dt class="pricing-muted font-mono text-xs tracking-wider uppercase">1K</dt>'
    '<dd><span class="pricing-price inline-flex flex-wrap items-baseline">'
    '<span class="whitespace-nowrap">$0.03</span><span class="pricing-muted text-[13px]">/img</span>'
    "</span></dd></div>"
    '<div class="flex items-baseline justify-between gap-3">'
    '<dt class="pricing-muted font-mono text-xs tracking-wider uppercase">2K</dt>'
    '<dd><span class="pricing-price inline-flex flex-wrap items-baseline">'
    '<span class="whitespace-nowrap">$0.06</span><span class="pricing-muted text-[13px]">/img</span>'
    "</span></dd></div></dl>"
    '<ul class="flex flex-col gap-1.5"><li class="flex gap-2 text-sm leading-snug text-black/55">'
    '<span class="mt-[0.5em] size-1 shrink-0 rounded-full bg-black/30"></span>'
    "<span><ul><li>Text to image and image editing, best for typography and fine detail</li></ul></span>"
    "</li></ul></article>"
)


def test_quality_regular_price_is_exact_and_has_no_required_row_deadline() -> None:
    assert not hasattr(bfl, "QUALITY_PROMO_END")
    assert "bfl" not in ROW_ONLY_PRICE_DEADLINES

    plain = "<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article>"
    for valid in (
        plain,
        plain.replace("$0.03/img", "$0.03 /img"),
        plain.replace("<a>FLUX 3.1 Image Quality</a>", "FLUX 3.1 Image Quality"),
        _FLUX31_REGULAR_CARD,
        _REAL_FLUX31_REGULAR_CARD,
        _VIDEO_PROMO_CARD + _FLUX31_REGULAR_CARD,
        # Inactive SSR tab panel, responsive wrapper, calculator option, scripts, and prose stay allowed.
        '<script>{"name":"FLUX 3.1 Image Quality"}</script>'
        "<style>.x{content:'FLUX 3.1 Image Quality'}</style>"
        f"{_VIDEO_PROMO_CARD}"
        '<div class="pricing-panel overflow-hidden" hidden="">'
        '<div class="flex flex-col xl:hidden"><div role="list">'
        f"{_REAL_FLUX31_REGULAR_CARD}"
        "</div></div></div>"
        "<p>Rates apply per image.</p>"
        '<div class="pricing-panel pricing-calculator"><select><option value="tier:/v1/flux-3.1-image:1">'
        "FLUX 3.1 Image Quality</option></select></div>",
    ):
        assert bfl._quality_regular_price(valid), valid

    for invalid in (
        _FLUX31_DISCOUNT_CARD,
        _REAL_FLUX31_DISCOUNT_CARD,
        "<h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl>",
        plain.replace("</h3>", '<span class="pricing-badge--promo">50% off until 17 Dec</span></h3>'),
        plain.replace("</h3>", '<span class="pricing-badge">New</span></h3>'),
        plain.replace("</h3>", '<span class="pricing-badge--promo"></span></h3>'),
        plain.replace("</h3>", "<span>50% off</span></h3>"),
        plain.replace("</article>", '<span class="pricing-badge--promo">50% off</span></article>'),
        plain.replace("</dl>", '<span class="pricing-badge--promo">50% off</span></dl>'),
        plain.replace("$0.03/img", "<s>$0.06</s>$0.03/img"),
        plain.replace("$0.03/img", "<s>$0.03/img</s>"),
        plain.replace("$0.03/img", "<del>$0.06</del>$0.03/img"),
        plain.replace("$0.03/img", '<span class="line-through">$0.03/img</span>'),
        plain.replace("$0.03/img", '<span class="pricing-price--promo">$0.03/img</span>'),
        plain.replace("$0.03/img", '<span class="pricing-price">$0.03</span><span class="pricing-price">/img</span>'),
        plain.replace("$0.03/img", "<span>$0.03/img</span><span>$0.015/img</span>"),
        plain.replace("</dl>", "<dd>$0.015/img</dd></dl>"),
        plain.replace("$0.03/img", "$0.015/img"),
        plain.replace("$0.03/img", "$0.04/img"),
        plain.replace("$0.03/img", "$0.030/img"),
        plain.replace("$0.03/img", "$0.03/MP"),
        plain.replace("$0.03/img", "from $0.03/img"),
        "<dl><dt>1K</dt><dd>$0.03/img</dd></dl>",
        plain + plain,
        plain + plain.replace("</h3>", '<span class="pricing-badge--promo">50% off</span></h3>'),
        plain.replace("Quality", "Fast"),
        plain.replace("1K", "2K"),
        plain.replace("</dl>", "<dt>1K</dt><dd>$0.03/img</dd></dl>"),
        plain.replace("<dl>", "<p>Note</p><dl>"),
    ):
        assert not bfl._quality_regular_price(invalid), invalid

    assert provider_manifest_row_pricing_deadlines(
        "bfl", {"models": [{"id": bfl.FLUX3}, {"id": bfl.FLUX31}]}
    ) == {}
    past = datetime(2026, 12, 16, tzinfo=UTC)
    assert provider_manifest_row_pricing_deadlines(
        "bfl", {"models": [{"id": bfl.FLUX3}, {"id": bfl.FLUX31, "pricing_valid_until": past.isoformat()}]}
    ) == {bfl.FLUX31: past}


@pytest.mark.parametrize(
    "case_id,samples",
    [
        (
            "dd-promo-or-marker",
            (
                '<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd class="pricing-price--promo">$0.03/img</dd></dl></article>',
                '<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd class="pricing-price pricing-price--promo">$0.03/img</dd></dl></article>',
                '<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd class="pricing-badge">$0.03/img</dd></dl></article>',
                '<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd class="line-through">$0.03/img</dd></dl></article>',
                "<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd hidden>$0.03/img</dd></dl></article>",
                '<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd aria-hidden="true">$0.03/img</dd></dl></article>',
                '<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd style="display: none">$0.03/img</dd></dl></article>',
                '<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd style="visibility:hidden">$0.03/img</dd></dl></article>',
                _FLUX31_REGULAR_CARD.replace(
                    '<span class="pricing-price"><span>$0.06</span><span>/img</span></span>',
                    '<s>$0.06</s><span class="pricing-price pricing-price--promo">$0.03/img</span>',
                ),
            ),
        ),
        (
            "wrapped-heading-badge",
            (
                "<article><div><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></div>"
                '<span class="pricing-badge--promo">50% off</span></article>',
                "<article><header><h3><a>FLUX 3.1 Image Quality</a></h3></header>"
                '<dl><dt>1K</dt><dd>$0.03/img</dd></dl><span class="pricing-badge--promo">50% off</span></article>',
            ),
        ),
        (
            "hidden-next-to-other-heading",
            (
                "<article hidden><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article>"
                '<div><h2>FLUX 3.1 Image Quality</h2><span class="pricing-badge--promo">50% off</span></div>',
                '<div hidden><article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article></div>'
                '<section><div class="pricing-model">FLUX 3.1 Image Quality</div><dd>$0.015/img</dd></section>',
                '<div hidden><article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article></div>'
                "<div><h2>FLUX <span>3.1</span> Image Quality</h2></div>",
                '<div hidden><article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article></div>'
                '<div class="card">FLUX 3.1 Image Quality <span>50% off</span></div>',
                '<div hidden><article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article></div>'
                "<option>FLUX 3.1 Image Quality</option>",
                "<article hidden><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article>",
                '<article class="hidden"><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article>',
                '<article style="display:none"><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article>',
                '<article aria-hidden="true"><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article>',
            ),
        ),
        (
            "nested-or-extra-grid",
            (
                "<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl>"
                "<h3><a>Other Model</a></h3><dl><dt>1K</dt><dd>$0.01/img</dd></dl></article>",
                "<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl>"
                "<dl><dt>2K</dt><dd>$0.06/img</dd></dl></article>",
                "<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd>"
                "<dd><dl><dt>2K</dt><dd>$0.06/img</dd></dl></dd></dl></article>",
                "<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><div><dt>1K</dt><dd>$0.03/img</dd></div>"
                "<div><dl><dt>2K</dt><dd>$0.06/img</dd></dl></div></dl></article>",
                "<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl>"
                '<ul><li><a class="pricing-model">FLUX 3 Image</a></li></ul></article>',
                "<article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd>"
                "<dt>2K</dt><dd>$0.06/img</dd><dt>2K</dt><dd>$0.04/img</dd></dl></article>",
                "<article><article><h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl></article></article>",
            ),
        ),
    ],
    ids=lambda val: val if isinstance(val, str) else None,
)
def test_quality_regular_price_refuses_ambiguous_cards(case_id: str, samples: tuple[str, ...]) -> None:
    assert case_id
    for html in samples:
        assert not bfl._quality_regular_price(html), html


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
    return ('<article><h3><a href="/models/flux-3-image-klein">FLUX 3 Image Klein</a></h3><dl>'
            '<dt>768 × 768</dt><dd>$0.008/img</dd><dt>1K</dt><dd>'
            + value + '</dd><dt>2K</dt><dd>$0.014/img</dd></dl></article>')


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


def _flux31_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "display_name": "FLUX 3.1 Image (Quality, 1K)",
        "title": "flux-3.1-image",
        "model_type": "image",
        "input_modalities": ["text"],
        "output_modalities": ["image"],
        "endpoints": ["images"],
        "status": 1,
        "id": bfl.FLUX31,
        "upstream_id": "flux-3.1-image",
        "supported_features": ["image-generation"],
        "fixed_output_price_microdollars": {"1k": 30_000},
        "routable": False,
        "routable_reason": bfl.UNQUALIFIED_TARIFF,
        "input_token_price_per_m": 0,
        "output_token_price_per_m": 0,
        "missing_since": "2026-12-16",
    }
    row.update(overrides)
    return row


def _install_bfl_refresh_mocks(
    monkeypatch: pytest.MonkeyPatch, manifest_path: Path, initial_card: str = _FLUX31_DISCOUNT_CARD,
) -> list[str]:
    prices = [1.4, 1.5, 3, 7, 5]
    cards = [
        {"apiEndpoint": f"/v1/{upstream}", "firstMpPrice": price}
        for (_, upstream), price in zip(
            (v for v in bfl.MODELS.values() if v[0] not in bfl.GRID_MODELS.values()),
            prices,
            strict=True,
        )
    ]
    base_calculator = (
        calculator_html(cards)
        + _VIDEO_PROMO_CARD
        + klein_price("$0.009/img")
        + klein_price("$0.048/img").replace("flux-3-image-klein", "flux-3-image")
    )
    active_card = [initial_card]

    def fetch_html(url: str) -> str:
        if url == bfl.PRICING_URL:
            return "<table><tr><td>FLUX.2 [pro]</td><td>from </td></tr></table>"
        assert url == bfl.CALCULATOR_URL
        return base_calculator + active_card[0]

    def get(_self: httpx.Client, url: str, **_kwargs: Any) -> httpx.Response:
        if url == bfl.OPENAPI_URL:
            body: dict[str, Any] = {
                "paths": {
                    "/v1/flux-3.1-image": {},
                    "/v1/flux-3-image-klein": {},
                    "/v1/flux-3-image": {},
                    **{card["apiEndpoint"]: {} for card in cards},
                }
            }
            return httpx.Response(200, json=body, request=httpx.Request("GET", url))
        return httpx.Response(200, json={"credits": 100}, request=httpx.Request("GET", url))

    monkeypatch.setenv("BFL_API_KEY", "test-only")
    monkeypatch.setattr(bfl, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(bfl, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(bfl, "fetch_html", fetch_html)
    monkeypatch.setattr(httpx.Client, "get", get)
    return active_card


@pytest.mark.parametrize("card", [_FLUX31_REGULAR_CARD, _REAL_FLUX31_REGULAR_CARD])
def test_quality_regular_price_refuses_a_competing_price_anywhere(card: str) -> None:
    assert bfl._quality_regular_price(card)
    name = "FLUX 3.1 Image Quality"
    rival = '<article><h3>{}</h3><dl><div><dt>1K</dt><dd>$0.015/img</dd></div></dl></article>'
    grid_end = card.index("</dl>")
    notes = ("1K now $0.015/img until Dec 17", "Half price, limited time", "50% off", "On sale")
    for page in (
        *(card[:grid_end] + f"<div><dt>{label}</dt><dd>$0.015/img</dd></div>" + card[grid_end:]
          for label in ("1<span>K</span>", "1 K", "1k", "1K (50% off until 17 Dec)", "Launch price",
                        "1024 × 1024", "1024x1024", "1.0K", "01K")),
        *(card[:grid_end] + f"<div><dt>{label}</dt><dd>{value}</dd></div>" + card[grid_end:]
          for label, value in (("Launch discount", "50% off until 17 Dec"), ("8K", "50% off until 17 Dec"),
                               ("8K", "$0.50/img until 17 Dec"), ("8K", ""))),
        *(f"<article>{card[card.index('<h3'):card.index('</dl>')]}</dl><ul><li>{note}</li></ul></article>"
          for note in notes),
        *(card + rival.format(title)
          for title in (f"{name} (50% off)", f"New: {name}", "FLUX 3.1 Image <b>Quality</b> 50% off",
                        "FLUX 3.1 Image Qual<b>ity</b>", name.upper())),
        f"<p>{name}: $0.015 this week</p>" + card,
        f"<p>Rates for {name} apply per image.</p>" + card,
    ):
        assert not bfl._quality_regular_price(page), page


def test_quality_regular_price_refuses_a_sale_shown_outside_the_card() -> None:
    sizes = (("1K", "0.03"), ("1.5K", "0.042"), ("2K", "0.06"), ("2.5K", "0.13"), ("3.5K", "0.203"), ("4K", "0.28"))
    rows = "".join(f"<div><dt>{size}</dt><dd>${price}/img</dd></div>" for size, price in sizes)
    card = f"<article><h3>FLUX 3.1 Image Quality</h3><dl>{rows}</dl></article>"
    fast = card.replace("Quality", "Fast")
    other = card.replace("FLUX 3.1 Image Quality", "FLUX 3 Image")

    def page(panel_note: str = "", sibling: str = fast, elsewhere: str = "", tab: str = "", top: str = "") -> str:
        return (
            f"{top}<nav><a>FLUX 3.1 Image</a><a>FLUX 3 Image</a></nav><div><button>FLUX 3.1 Video <i>50% off</i></button>"
            f"<button>FLUX 3.1 Image {tab}</button><button>FLUX 3 Image</button></div>"
            f"<section><div><h2>FLUX 3.1 Image</h2><div class='pricing-panel'><p>Price per Image {panel_note}</p>"
            f"<div>{sibling}{card}</div><a>Try now</a></div>"
            f"</div><div><h2>FLUX 3 Image</h2><div class='pricing-panel'><p>{elsewhere}</p>{other}</div></div>"
            "<div class='pricing-calculator'><p>FLUX 3.1 Image Fast</p><p>50% off until 17 Dec</p></div>"
            "<div class='pricing-panel'><p>Custom pricing, volume discounts</p></div></section>"
        )

    assert bfl._quality_regular_price(page())
    # Another family's sale, or one on the Fast card alone, says nothing about Quality.
    for other in ("FLUX 3.1 Video", "FLUX 3.1 Image Fast", "FLUX 3 Image", "FLUX Video Tools"):
        assert bfl._quality_regular_price(page(elsewhere=f"{other} <b>50% off until 17 Dec</b>")), other
    assert bfl._quality_regular_price(page(sibling=fast.replace("</h3>", " <b>50% off until 17 Dec</b></h3>")))
    for note in ("50% off until 17 Dec", "Quality 1K now $0.015/img", "Half price this week", "Launch discount"):
        assert not bfl._quality_regular_price(page(panel_note=note)), note
        assert not bfl._quality_regular_price(page(tab=f"<b>{note}</b>")), note
    for banner in ("50% off all image models", "50% off all FLUX image models", "50% off all FLUX 3.1 models",
                   "50% off FLUX 3.1 Video and Image", "Save 50% on all image models", "Half price this week",
                   "<strong>50%</strong> off all image models", "Holiday sale", "FLUX 50% off", "FLUX 3.1 50% off",
                   "Save $0.015 on every image", "All image models 50 percent off", "All images free this week",
                   "FLUX 3.1 Image and FLUX 3 Image both $0.015/img", "Launch offer", "All images $0.015 per image",
                   "<select><option>FLUX 3.1 Image Quality 50% off</option></select>",
                   "FLUX 3.1 Video 50% off until 17 Days", "<img alt='50% off all image models'>",
                   "<b class='pricing-badge--promo'>New</b>",
                   "<h3>50% off all images</h3><dl><dt>Ends</dt><dd>17 Dec</dd></dl>",
                   "<h3>FLUX 3.1 Image (Quality)</h3><dl><dt>1K</dt><dd>$0.015/img</dd></dl>"):
        for tag in ("p", "article"):
            assert not bfl._quality_regular_price(page(top=f"<div><{tag}>{banner}</{tag}></div>")), banner


@pytest.mark.parametrize(
    "attr", ['title="50% off"', 'aria-label="Now $0.015/img"', 'data-sale="true"', 'class="line-through!"']
)
def test_quality_regular_price_refuses_a_marked_price_cell(attr: str) -> None:
    card = '<article><h3>FLUX 3.1 Image Quality</h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl><ul><li>Fine</li></ul></article>'
    assert bfl._quality_regular_price(card)
    assert not bfl._quality_regular_price(card.replace("<dd>", f"<dd {attr}>"))
    assert not bfl._quality_regular_price(card.replace("Fine", "Half the usual rate"))


def test_flux31_refresh_lifecycle_updates_manifest_and_catalog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    committed = json.loads(bfl.MANIFEST_PATH.read_text(encoding="utf-8"))
    committed_flux31 = next(row for row in committed["models"] if row["id"] == bfl.FLUX31)
    # A refresh may commit it held, for any reason, or on sale.
    if committed_flux31.get("routable") is not False:
        assert committed_flux31["fixed_output_price_microdollars"] == {"1k": 30_000}
        assert "routable_reason" not in committed_flux31
        assert "missing_since" not in committed_flux31
        assert "pricing_valid_until" not in committed_flux31

    past = datetime(2026, 12, 16, tzinfo=UTC)
    starting_flux31 = _flux31_row(pricing_valid_until=past.isoformat())
    committed["models"] = [
        starting_flux31 if row["id"] == bfl.FLUX31 else row for row in committed["models"]
    ]
    manifest_path = tmp_path / "bfl.json"
    manifest_path.write_text(json.dumps(committed, indent=2) + "\n", encoding="utf-8")

    active_card = _install_bfl_refresh_mocks(monkeypatch, manifest_path)
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)

    def read_manifest() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        return raw, {row["id"]: row for row in raw["models"]}

    def load_catalog() -> tuple[dict[str, Any], dict[str, ModelEndpoint], datetime]:
        raw, _ = read_manifest()
        generated = datetime.fromisoformat(raw["generated_at"].replace("Z", "+00:00"))
        provider_deadline = generated + timedelta(days=PROVIDER_MANIFEST_MAX_AGE_DAYS)
        models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints(at=generated)
        return models, catalog_ingest._apply_provider_manifest_expiry(endpoints), provider_deadline

    def assert_other_bfl_models_work(
        models: dict[str, Any], endpoints: dict[str, ModelEndpoint], provider_deadline: datetime
    ) -> None:
        check_at = provider_deadline - timedelta(days=1)
        for model_id in _OTHER_BFL_MODELS:
            assert model_id in models
            endpoint = endpoints[f"{model_id}@bfl/prepaid"]
            assert endpoint.catalog_valid_until == provider_deadline
            assert endpoint.catalog_is_current(at=check_at)

    # An old manifest row that still carries a past pricing_valid_until stays expired fail-closed.
    assert catalog_ingest.provider_manifest_model_deadlines()[("bfl", bfl.FLUX31)] == past
    stale_probe = catalog_ingest._apply_provider_manifest_expiry(
        {f"{bfl.FLUX31}@bfl/prepaid": ModelEndpoint(f"{bfl.FLUX31}@bfl/prepaid", bfl.FLUX31, "bfl", "Credits")}
    )[f"{bfl.FLUX31}@bfl/prepaid"]
    assert stale_probe.catalog_valid_until == past
    assert not stale_probe.catalog_is_current(at=past + timedelta(hours=1))

    # 1. Discount page keeps FLUX 3.1 held.
    bfl.write_provider_manifest(bfl.fetch())
    _, rows = read_manifest()
    assert rows[bfl.FLUX31]["routable"] is False
    assert rows[bfl.FLUX31]["routable_reason"] == "unqualified-tariff"
    assert rows[bfl.FLUX31]["fixed_output_price_microdollars"] == {"1k": 30_000}
    assert "pricing_valid_until" not in rows[bfl.FLUX31]
    models, endpoints, provider_deadline = load_catalog()
    assert bfl.FLUX31 not in models
    assert f"{bfl.FLUX31}@bfl/prepaid" not in endpoints
    assert_other_bfl_models_work(models, endpoints, provider_deadline)

    # 2. Plain $0.03/img page publishes FLUX 3.1 cleanly, clearing any leftover hold and deadline.
    raw, _ = read_manifest()
    next(row for row in raw["models"] if row["id"] == bfl.FLUX31)["pricing_valid_until"] = past.isoformat()
    manifest_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    active_card[0] = _FLUX31_REGULAR_CARD
    bfl.write_provider_manifest(bfl.fetch())
    _, rows = read_manifest()
    assert rows[bfl.FLUX31]["routable"] is True
    assert rows[bfl.FLUX31]["fixed_output_price_microdollars"] == {"1k": 30_000}
    assert "routable_reason" not in rows[bfl.FLUX31]
    assert "pricing_valid_until" not in rows[bfl.FLUX31]
    assert "missing_since" not in rows[bfl.FLUX31]
    assert ("bfl", bfl.FLUX31) not in catalog_ingest.provider_manifest_model_deadlines()
    models, endpoints, provider_deadline = load_catalog()
    assert bfl.FLUX31 in models
    flux31_ep = endpoints[f"{bfl.FLUX31}@bfl/prepaid"]
    assert flux31_ep.upstream_id == "flux-3.1-image"
    assert flux31_ep.catalog_valid_until == endpoints[f"{bfl.FLUX3}@bfl/prepaid"].catalog_valid_until
    assert flux31_ep.catalog_valid_until == provider_deadline
    assert flux31_ep.catalog_is_current(at=provider_deadline - timedelta(days=1))
    assert image_pricing_by_resolution(bfl.FLUX31, 0, 0) == [
        {"billable": "output_image", "unit": "image", "variant": "1k", "cost_usd": 0.03165}
    ]
    assert_other_bfl_models_work(models, endpoints, provider_deadline)

    # 3. A returning discount holds FLUX 3.1 again; plain $0.03/img recovers it; a different amount holds it again.
    for blocked_card in (_FLUX31_DISCOUNT_CARD, _FLUX31_REGULAR_CARD.replace("$0.03", "$0.04")):
        active_card[0] = _FLUX31_REGULAR_CARD
        bfl.write_provider_manifest(bfl.fetch())
        assert read_manifest()[1][bfl.FLUX31]["routable"] is True

        active_card[0] = blocked_card
        bfl.write_provider_manifest(bfl.fetch())
        _, rows = read_manifest()
        assert rows[bfl.FLUX31]["routable"] is False
        assert rows[bfl.FLUX31]["routable_reason"] == "unqualified-tariff"
        assert "pricing_valid_until" not in rows[bfl.FLUX31]
        models, endpoints, provider_deadline = load_catalog()
        assert bfl.FLUX31 not in models
        assert f"{bfl.FLUX31}@bfl/prepaid" not in endpoints
        assert_other_bfl_models_work(models, endpoints, provider_deadline)

    # 4. A different operator hold is never cleared by the regular-price refresh.
    raw, _ = read_manifest()
    next(row for row in raw["models"] if row["id"] == bfl.FLUX31)["routable_reason"] = "operator-safety-hold"
    manifest_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    active_card[0] = _FLUX31_REGULAR_CARD
    bfl.write_provider_manifest(bfl.fetch())
    _, rows = read_manifest()
    assert rows[bfl.FLUX31]["routable"] is False
    assert rows[bfl.FLUX31]["routable_reason"] == "operator-safety-hold"
    models, endpoints, provider_deadline = load_catalog()
    assert bfl.FLUX31 not in models
    assert f"{bfl.FLUX31}@bfl/prepaid" not in endpoints
    assert_other_bfl_models_work(models, endpoints, provider_deadline)


@pytest.mark.parametrize(
    "hold_fields",
    [
        {
            "routable": False,
            "routable_reason": "operator-safety-hold",
            "pricing_valid_until": "2026-12-20T00:00:00+00:00",
        },
        {"routable": False, "routable_reason": "provider-canary-failed"},
        {"routable": False},
        {"routable": False, "routable_reason": None},
    ],
)
def test_flux31_unrelated_holds_survive_discount_regular_discount_cycle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    hold_fields: dict[str, Any],
) -> None:
    raw = json.loads(bfl.MANIFEST_PATH.read_text(encoding="utf-8"))
    initial_flux31 = _flux31_row()
    initial_flux31.pop("routable_reason", None)
    initial_flux31.pop("missing_since", None)
    initial_flux31.update(hold_fields)
    raw["models"] = [initial_flux31 if row["id"] == bfl.FLUX31 else row for row in raw["models"]]
    manifest_path = tmp_path / "bfl.json"
    manifest_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")

    active_card = _install_bfl_refresh_mocks(monkeypatch, manifest_path)
    for card in (_FLUX31_DISCOUNT_CARD, _FLUX31_REGULAR_CARD, _FLUX31_DISCOUNT_CARD):
        active_card[0] = card
        bfl.write_provider_manifest(bfl.fetch())
        rows = {row["id"]: row for row in json.loads(manifest_path.read_text(encoding="utf-8"))["models"]}
        assert rows[bfl.FLUX31] == initial_flux31


def test_refresh_allows_flux31_hold_with_two_active_routes_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    flux3_row = {
        "display_name": "FLUX 3 Image",
        "title": "flux-3-image",
        "model_type": "image",
        "input_modalities": ["text"],
        "output_modalities": ["image"],
        "endpoints": ["images"],
        "status": 1,
        "id": bfl.FLUX3,
        "upstream_id": "flux-3-image",
        "supported_features": ["image-generation"],
        "fixed_output_price_microdollars": {"1k": 48_000},
        "routable": True,
        "input_token_price_per_m": 0,
        "output_token_price_per_m": 0,
    }
    flux31_active = _flux31_row(routable=True)
    flux31_active.pop("routable_reason", None)
    flux31_active.pop("missing_since", None)
    manifest_payload = {
        "provider": bfl.SLUG,
        "models": [flux3_row, flux31_active],
        "source": bfl.OPENAPI_URL,
        "pricing_source": bfl.CALCULATOR_URL,
        "generated_at": "2026-12-16T15:08:31Z",
        "price_scale": "microdollars_per_million",
        "model_count": 2,
    }
    manifest_path = tmp_path / "bfl.json"
    manifest_path.write_text(json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8")

    _install_bfl_refresh_mocks(monkeypatch, manifest_path, initial_card=_FLUX31_DISCOUNT_CARD)
    result = bfl.fetch()
    notes, failures = refresh._write_provider_manifests({bfl.SLUG: result})
    assert failures == []
    assert not any("mass-prune" in note for note in notes)
    rows = {row["id"]: row for row in json.loads(manifest_path.read_text(encoding="utf-8"))["models"]}
    assert rows[bfl.FLUX31]["routable"] is False
    assert rows[bfl.FLUX31]["routable_reason"] == bfl.UNQUALIFIED_TARIFF
    assert rows[bfl.FLUX3]["routable"] is True

    # The hook never excuses another route being disabled or a non-unqualified-tariff reason.
    before_rows = [flux3_row, flux31_active]
    after_held = [flux3_row, {**flux31_active, "routable": False, "routable_reason": bfl.UNQUALIFIED_TARIFF}]
    both_disabled = [
        {**flux3_row, "routable": False, "routable_reason": "delisted-upstream"},
        after_held[1],
    ]
    assert bfl.confirmed_manifest_quarantines(result, before_rows, both_disabled) == frozenset({bfl.FLUX31})
    for bad_after in (
        both_disabled,
        [flux3_row, {**flux31_active, "routable": False, "routable_reason": "delisted-upstream"}],
    ):
        manifest_path.write_text(json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8")
        before_bytes = manifest_path.read_bytes()

        def _fake_write(_res: ProviderPricingResult, rows_out: list[dict[str, Any]] = bad_after) -> list[str]:
            manifest_path.write_text(
                json.dumps({**manifest_payload, "models": rows_out, "model_count": len(rows_out)}),
                encoding="utf-8",
            )
            return []

        warnings: list[str] = []
        monkeypatch.setattr("scripts.pricing.base.emit_workflow_warning", warnings.append)
        monkeypatch.setattr(bfl, "write_provider_manifest", _fake_write)
        _, bad_failures = refresh._write_provider_manifests({bfl.SLUG: result})
        assert bad_failures == [(bfl.SLUG, "stage=manifest ValueError category=manifest_invalid")]
        assert any("mass-prune guard" in warning for warning in warnings)
        assert manifest_path.read_bytes() == before_bytes

    # Negative evidence checks on confirmed_manifest_quarantines directly.
    assert bfl.confirmed_manifest_quarantines(
        ProviderPricingResult(slug=bfl.SLUG, prices=result.prices, source="manifest", fetched_url=bfl.CALCULATOR_URL),
        before_rows,
        after_held,
    ) == frozenset()
    assert bfl.confirmed_manifest_quarantines(
        ProviderPricingResult(slug="fal", prices=result.prices, source="api", fetched_url=bfl.CALCULATOR_URL),
        before_rows,
        after_held,
    ) == frozenset()
    assert bfl.confirmed_manifest_quarantines(
        ProviderPricingResult(slug=bfl.SLUG, prices=result.prices, source="api", fetched_url="https://example.com"),
        before_rows,
        after_held,
    ) == frozenset()
    assert bfl.confirmed_manifest_quarantines(result, after_held, after_held) == frozenset()
    assert bfl.confirmed_manifest_quarantines(result, [flux3_row], after_held) == frozenset()
    assert bfl.confirmed_manifest_quarantines(result, before_rows, [flux3_row]) == frozenset()
    assert bfl.confirmed_manifest_quarantines(result, before_rows, before_rows) == frozenset()
    assert bfl.confirmed_manifest_quarantines(
        result,
        before_rows,
        [flux3_row, {**after_held[1], "upstream_id": "other"}],
    ) == frozenset()
    assert bfl.confirmed_manifest_quarantines(
        result,
        before_rows,
        [flux3_row, {**flux31_active, "routable": False, "routable_reason": "operator-safety-hold"}],
    ) == frozenset()
    with_flux31 = {**result.prices, bfl.FLUX31: ModelPrice(0, 0)}
    monkeypatch.setattr(bfl, "_DISCOVERED_ROWS", {**bfl._DISCOVERED_ROWS, bfl.FLUX31: flux31_active})
    assert bfl.confirmed_manifest_quarantines(
        ProviderPricingResult(slug=bfl.SLUG, prices=with_flux31, source="api", fetched_url=bfl.CALCULATOR_URL),
        before_rows,
        after_held,
    ) == frozenset()
    assert bfl.confirmed_manifest_quarantines(result, before_rows, after_held) == frozenset()
    monkeypatch.setattr(bfl, "_DISCOVERED_ROWS", {})
    assert bfl.confirmed_manifest_quarantines(
        ProviderPricingResult(slug=bfl.SLUG, prices={}, source="api", fetched_url=bfl.CALCULATOR_URL),
        before_rows,
        after_held,
    ) == frozenset()
