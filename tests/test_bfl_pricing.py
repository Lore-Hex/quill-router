from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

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


def test_quality_regular_price_is_exact_and_has_no_required_row_deadline() -> None:
    assert not hasattr(bfl, "QUALITY_PROMO_END")
    assert "bfl" not in ROW_ONLY_PRICE_DEADLINES

    plain = "<h3><a>FLUX 3.1 Image Quality</a></h3><dl><dt>1K</dt><dd>$0.03/img</dd></dl>"
    for valid in (
        plain,
        plain.replace("$0.03/img", "$0.03 /img"),
        plain.replace("<a>FLUX 3.1 Image Quality</a>", "FLUX 3.1 Image Quality"),
        _FLUX31_REGULAR_CARD,
        _VIDEO_PROMO_CARD + _FLUX31_REGULAR_CARD,
    ):
        assert bfl._quality_regular_price(valid), valid

    for invalid in (
        _FLUX31_DISCOUNT_CARD,
        plain.replace("</h3>", '<span class="pricing-badge--promo">50% off until 17 Dec</span></h3>'),
        plain.replace("</h3>", '<span class="pricing-badge">New</span></h3>'),
        plain.replace("</h3>", '<span class="pricing-badge--promo"></span></h3>'),
        plain.replace("</h3>", "<span>50% off</span></h3>"),
        f'<article>{plain}<span class="pricing-badge--promo">50% off</span></article>',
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


def test_flux31_refresh_lifecycle_updates_manifest_and_catalog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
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
    active_card = [_FLUX31_DISCOUNT_CARD]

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

    committed = json.loads(bfl.MANIFEST_PATH.read_text(encoding="utf-8"))
    committed_flux31 = next(row for row in committed["models"] if row["id"] == bfl.FLUX31)
    assert committed_flux31["fixed_output_price_microdollars"] == {"1k": 30_000}
    assert committed_flux31["routable"] is False
    assert committed_flux31["routable_reason"] == "unqualified-tariff"
    assert "pricing_valid_until" not in committed_flux31

    past = datetime(2026, 12, 16, tzinfo=UTC)
    committed_flux31["pricing_valid_until"] = past.isoformat()
    manifest_path = tmp_path / "bfl.json"
    manifest_path.write_text(json.dumps(committed, indent=2) + "\n", encoding="utf-8")

    monkeypatch.setenv("BFL_API_KEY", "test-only")
    monkeypatch.setattr(bfl, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(bfl, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(bfl, "fetch_html", fetch_html)
    monkeypatch.setattr(httpx.Client, "get", get)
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
