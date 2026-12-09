import json

import pytest

from scripts.pricing.base import ProviderPricingResult
from scripts.pricing.providers import gemini
from trusted_router.image_generation import (
    NANO_BANANA_3,
    image_input_modalities,
    image_pricing_by_resolution,
    image_supported_parameters,
)

RATE = """# Gemini Nano Banana 3
## Pricing
{% tab title="Standard" %}
{% table %}
* Paid Tier, per 1M tokens in USD
---
* Input price
* Not available
* $1.50 (text/image/video)
---
* Output price
* Not available
* $7.50 (text and thinking)
$30.00 (images)
Equivalent to $0.0336 per 1K image{% sup /%},
$0.0504 per 2K image{% sup /%}
{% /table %}
"""


@pytest.mark.parametrize("changed", ["Standard", "USD", "1K", "0.0504", "30.00", "Banana 3"])
def test_nano_tariff_rejects_wrong_source_or_meter(changed):
    with pytest.raises(ValueError):
        gemini._nano_price(RATE.replace(changed, "0"))


@pytest.mark.parametrize("reviewed", [False, True])
def test_nano_image_refresh_stays_image_only(monkeypatch, tmp_path, reviewed):
    mid = NANO_BANANA_3
    manifest = tmp_path / "models.json"
    old = {"id": mid, "endpoints": ["images"], "routable": True}
    manifest.write_text(json.dumps({"models": [old] if reviewed else []}))
    monkeypatch.setattr(gemini, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(gemini, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(gemini, "fetch_json", lambda *a, **k: {"models": [
        {"name": "models/gemini-nano-banana-3", "supportedGenerationMethods": ["generateContent"]}]})
    monkeypatch.setattr(gemini, "fetch_html", lambda url: RATE if url == gemini.NANO_PRICE_URL else pytest.fail(url))
    monkeypatch.setattr(gemini, "fetch_provider", lambda **k: ProviderPricingResult(
        slug="gemini", prices={}, source="api", fetched_url=gemini.URL))
    monkeypatch.setattr(gemini, "_probe_generate_content", lambda **k: pytest.fail("chat canary"))
    gemini.write_provider_manifest(gemini.fetch())
    row, = json.loads(manifest.read_text())["models"]
    assert row["routable"] is reviewed
    assert row["endpoints"] == ["images"] and row["output_modalities"] == ["image"]
    assert (row["input_token_price_per_m"], row["output_token_price_per_m"]) == (1_500_000, 30_000_000)
    assert image_input_modalities(mid) == ["text"]
    opts = image_supported_parameters(mid)
    assert opts["resolution"]["values"] == ["1K", "2K"] and opts["aspect_ratio"]["values"] == ["1:1"]
    assert opts["input_references"]["max"] == 0
    prices = image_pricing_by_resolution(mid, 1_500_000, 30_000_000)
    assert [(p.get("variant"), p["cost_usd"]) for p in prices] == [(None, 0.0000015), ("1k", 0.0336), ("2k", 0.0504)]
