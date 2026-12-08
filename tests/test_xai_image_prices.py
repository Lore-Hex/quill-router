from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.providers import grok
from trusted_router.image_generation import (
    XAI_IMAGE_PRICES,
    XAI_IMAGINE_2,
    image_pricing_by_resolution,
    image_supported_parameters,
)


@pytest.mark.parametrize("bad", ["", "missing", "duplicate", "changed", "alias", "server error"])
def test_xai_image_rechecks_first_party_tariffs(
    bad: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    manifest = tmp_path / "grok.json"
    row = {"id": XAI_IMAGINE_2, "upstream_id": "grok-imagine-image-2.0", "routable": True,
           "model_type": "image", "fixed_output_price_microdollars": XAI_IMAGE_PRICES}
    manifest.write_text(json.dumps({"models": [row]}))
    monkeypatch.setattr(grok, "MANIFEST_PATH", manifest)
    prices = [
        {"quality": variant.split("_")[0], "resolution": variant.split("_")[1], "price_per_image": v * 10_000}
        for variant, v in XAI_IMAGE_PRICES.items()
    ]
    prices.append({"quality": "low", "resolution": "1.5k", "price_per_image": 500_000_000})
    if bad == "missing":
        prices.pop(0)
    if bad == "duplicate":
        prices.append(prices[0])
    if bad == "changed":
        prices[0]["price_per_image"] = 1

    def fetch(url: str, *, extra_headers: dict[str, str]) -> Any:
        assert url == grok.IMAGE_URL and extra_headers == {"Authorization": "Bearer test"}
        if bad == "server error":
            raise RuntimeError("unavailable")
        return {"models": [{"id": "unrelated" if bad == "alias" else row["upstream_id"],
                            "output_modalities": ["image"], "pricing": prices}]}

    monkeypatch.setattr(grok, "fetch_json", fetch)
    image = grok._qualified_image("test")
    assert image is not None and image["routable"] == (not bad)
    assert image.get("routable_reason") == ("image-price-unverified" if bad else None)


def test_xai_advertises_only_billed_gateway_options() -> None:
    params = image_supported_parameters(XAI_IMAGINE_2)
    assert params["quality"] == {"type": "enum", "values": ["low", "medium"], "default": "medium"}
    assert params["resolution"]["values"] == ["1K", "2K"]
    assert params["aspect_ratio"]["default"] == "auto"
    assert params["input_references"]["max"] == 0
    assert {r["variant"]: r["cost_usd"] for r in image_pricing_by_resolution(XAI_IMAGINE_2, 0, 0)} == {
        "low_1k": .0422, "low_2k": .0633, "medium_1k": .0633, "medium_2k": .0844,
    }
