import json
from html import escape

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


@pytest.mark.parametrize("mid,rate,cost", [
    ("google/gemini-3-pro-image", "120.00", 0.1344),
    ("google/gemini-3.1-flash-lite-image", "30.00", 0.0336),
])
def test_square_only_tariffs_and_limits(mid, rate, cost):
    native = mid.removeprefix("google/")
    source = (f'## Image {{% id="{native}" %}}\n' + RATE.split("## Pricing")[1].replace("30.00", rate)
              + "Images at 1K consume 1120\ntokens.")
    price = gemini._square_image_price(source, mid).tiers[0]
    opts = image_supported_parameters(mid)
    assert opts["resolution"]["values"] == ["1K"]
    assert opts["size"]["values"] == ["1024x1024"]
    assert opts["aspect_ratio"]["values"] == ["1:1"]
    assert opts["input_references"]["max"] == 0
    assert image_input_modalities(mid) == ["text"]
    prices = image_pricing_by_resolution(mid, price.prompt_micro_per_m, price.completion_micro_per_m)
    assert [(p["billable"], p["cost_usd"]) for p in prices] == [("input_text", 0.0000015), ("output_image", cost)]
    for field in ("1120", "Standard", "USD", native, "(images)"):
        with pytest.raises(ValueError):
            gemini._square_image_price(source.replace(field, "bad"), mid)


def test_image_tariffs_in_google_pricing_document():
    def section(native, prompt, image):
        table = RATE.split("## Pricing")[1].replace("1.50", prompt).replace("30.00", image)
        return f'## Image {{% id="{native}" %}}\n{table}Images at 1K consume 1120 tokens.\n'

    pro = section("gemini-3-pro-image", "2.00", "120.00")
    lite = section("gemini-3.1-flash-lite-image", "0.25", "30.00")
    block = f"<noscript><pre>{escape(pro + lite)}</pre></noscript>"
    # The landing page serves the Markdoc as HTML-escaped text, alongside JS.
    shell = f"<!doctype html><html><script>{pro}</script>{block}</html>"
    for mid, prompt, output in [
        ("google/gemini-3-pro-image", 2_000_000, 120_000_000),
        ("google/gemini-3.1-flash-lite-image", 250_000, 30_000_000),
    ]:
        tier, = gemini._square_image_price(shell, mid).tiers
        assert (tier.prompt_micro_per_m, tier.completion_micro_per_m) == (prompt, output)
        for bad in (
            shell.replace(block, ""),
            shell.replace(block, block * 2),
            shell.replace(block, block.replace("1120", "1119")),
            shell.replace(block, block.replace("Standard", "Batch")),
            shell.replace(block, block.replace("{% table %}", escape('{% tab title="Standard" %}{% table %}'))),
            shell.replace(block, block.replace("</pre>", escape(pro + lite) + "</pre>")),
        ):
            with pytest.raises(ValueError):
                gemini._square_image_price(bad, mid)
