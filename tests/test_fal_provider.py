from __future__ import annotations

import base64
from io import BytesIO

import httpx
import pytest
from PIL import Image

from scripts.pricing.providers import fal
from trusted_router.catalog import GATEWAY_PREPAID_PROVIDER_SLUGS, PROVIDERS
from trusted_router.image_generation import FIXED_IMAGE_PRICES_MICRODOLLARS, IMAGE_MODEL_ID_SET


def _png() -> str:
    output = BytesIO()
    Image.new("RGB", (1024, 1024), color="white").save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode()


def test_fal_exact_megapixel_price_rounds_up() -> None:
    assert fal._price_for_1024_square(
        {
            "prices": [
                {
                    "endpoint_id": fal.UPSTREAM_ID,
                    "unit_price": "0.003",
                    "unit": "megapixels",
                    "currency": "USD",
                }
            ]
        }
    ) == 3_146


def test_fal_canary_requires_private_exact_png() -> None:
    assert fal._valid_canary_image(
        {
            "images": [
                {
                    "url": f"data:image/png;base64,{_png()}",
                    "width": 1024,
                    "height": 1024,
                    "content_type": "image/png",
                }
            ],
            "has_nsfw_concepts": [False],
        }
    )
    assert not fal._valid_canary_image(
        {
            "images": [
                {
                    "url": "https://provider.example/result.png",
                    "width": 1024,
                    "height": 1024,
                    "content_type": "image/png",
                }
            ],
            "has_nsfw_concepts": [False],
        }
    )


def test_fal_catalog_and_gateway_contract_match() -> None:
    assert PROVIDERS[fal.SLUG].supports_prepaid is True
    assert PROVIDERS[fal.SLUG].supports_byok is False
    assert fal.SLUG in GATEWAY_PREPAID_PROVIDER_SLUGS
    assert fal.MODEL_ID in IMAGE_MODEL_ID_SET
    assert FIXED_IMAGE_PRICES_MICRODOLLARS[fal.MODEL_ID] == {"1k": 3_146}


@pytest.mark.parametrize("bad", [None, "duplicate", "unit", "rate", "retired", "missing"])
def test_metered_square_price_feed_is_exact(bad):
    def handler(req):
        ids = [spec[0] for spec in fal.FAL_SQUARE_IMAGES.values()]
        if req.url.path == "/v1/models":
            assert req.url.params.get_list("endpoint_id") == ids
            models = [{"endpoint_id": i, "metadata": {"status": "active"}} for i in ids]
            if bad == "retired":
                models[0]["metadata"]["status"] = "retired"
            return httpx.Response(200, json={"models": models})
        assert req.url.path == "/v1/models/pricing"
        assert req.url.params["endpoint_id"] == ",".join(ids)
        prices = [
            {"endpoint_id": i, "unit_price": rate, "currency": "USD",
             "unit": "images" if "/kontext/" in i else "units" if i.startswith("ideogram/") else "megapixels"}
            for i, rate in zip(ids, [
                0.025, 0.012, 0.025, 0.025, 0.02, 0.02, 0.005,
                0.005, 0.008, 0.008, 0.009, 0.011, 0.025,
                0.010, 0.007, 0.005, 0.020,
                0.04, 0.04, 0.08,
            ], strict=True)
        ]
        if bad == "duplicate":
            prices.append(prices[0])
        if bad == "missing":
            prices.pop()
        if bad == "unit":
            prices[0]["unit"] = "seconds"
        if bad == "rate":
            prices[0]["unit_price"] = 0.20
        return httpx.Response(200, json={"prices": prices[::-1]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        if bad:
            with pytest.raises(RuntimeError):
                fal._square_prices(client, "test")
        else:
            prices = fal._square_prices(client, "test")
            assert prices["krea/krea-3"] == 30_000
            assert all(FIXED_IMAGE_PRICES_MICRODOLLARS[mid] == {"1k": price} for mid, price in prices.items())


@pytest.mark.parametrize("meter,ok", [([], False), (["1"], False), (["1.2", "1.2"], False),
                                      (["bad"], False), (["1.2"], True)])
def test_krea_measured_private_canary(monkeypatch, meter, ok):
    def post(url, *, headers, json, **kwargs):
        assert url == "https://fal.run/krea/v3/text-to-image"
        assert headers["X-Fal-Store-IO"] == "0" and headers["X-App-Fal-Disable-Fallback"] == "true"
        assert json["sync_mode"] is True and "num_images" not in json
        assert not kwargs["follow_redirects"]
        return httpx.Response(200, headers=[("X-Fal-Billable-Units", n) for n in meter], json={
            "images": [{"url": f"data:image/png;base64,{_png()}", "width": 1024,
                        "height": 1024, "content_type": "image/png"}],
            "has_nsfw_concepts": [False],
        })

    monkeypatch.setattr(fal.httpx, "post", post)
    assert fal._probe_generation("test", "krea/krea-3") is ok
