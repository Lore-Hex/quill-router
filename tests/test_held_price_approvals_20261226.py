"""The increases of five providers that kept their whole price lists from being renewed."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from scripts.check_price_spike import spiking_providers

# provider, model, its name at the provider, tags; USD per million before and after: input, output, cached input.
RISES = {
    "chutes": ("tencent/hy4.1-flash", "tencent/Hy4.1-Flash-TEE", ["chutes"],
               ("0.056", "0.225", "0.0028"), ("0.15", "0.6", "0.015")),
    "inceptron": ("deepseek/deepseek-v4.1-flash-1017", "deepseek-ai/DeepSeek-V4.1-Flash-1017", ["inceptron"],
                  ("0.15", "0.45", "0.003"), ("0.3", "0.45", "0.003")),
    "io-net": ("meta-models/muse-glimmer-1.5-30b", "meta-models/Muse-Glimmer-1.5-30B", ["io-net"],
               ("0.3", "1.2", "0.04"), ("0.3", "1.2", "0.15")),
    "lyceum": ("z-ai/glm-5.4", "z-ai/glm-5.4", ["lyceum"], ("0.7", "2.2", "0.15"), ("1.4", "4.4", "0.3")),
    "primalabs": ("moonshotai/kimi-k3.1-pro", "primalabs-ai/Kimi-K3.1-Pro",
                  ["primalabs", "primalabs/fast", "primalabs/mxfp4"], ("0.189", "15", "0.1"), ("1.4", "15", "0.1")),
}
CHANGED = [(provider, rate) for provider, (_, _, _, old, new) in RISES.items() for rate in range(3) if old[rate] != new[rate]]


def _catalog(root, provider, slug, rates):
    """The same tariff in both files the refresh compares."""
    model, native, tags, _, _ = RISES[provider]
    manifests = root / "provider_models"
    manifests.mkdir(parents=True)
    per_million = [int(Decimal(rate) * 1_000_000) for rate in rates]
    (manifests / f"{slug}.json").write_text(json.dumps({
        "provider": slug, "price_unit": "microdollars_per_million_tokens", "models": [{
            "id": model, "upstream_id": native, "routable": True, "input_token_price_per_m": per_million[0],
            "output_token_price_per_m": per_million[1], "cached_input_token_price_per_m": per_million[2]}]}))
    pricing = {name: str(Decimal(rate) / 1_000_000) for name, rate in zip(
        ("prompt", "completion", "input_cache_read"), rates, strict=True)}
    snapshot = root / "openrouter_snapshot.json"
    snapshot.write_text(json.dumps({"models": [{"id": model, "endpoints": [
        {"tr_provider_slug": slug, "tag": tag, "model_id": native, "pricing": pricing} for tag in tags]}]}))
    return snapshot, manifests


def _held(root, provider, old, new, slug=None):
    before, before_manifests = _catalog(root / "before", provider, slug or provider, old)
    after, after_manifests = _catalog(root / "after", provider, slug or provider, new)
    return spiking_providers(before, after, before_manifests, after_manifests)


@pytest.mark.parametrize("provider", RISES)
def test_the_providers_own_increase_is_not_held(tmp_path, provider):
    old, new = RISES[provider][3:]
    assert not _held(tmp_path / "own", provider, old, new)
    assert _held(tmp_path / "other", provider, old, new, slug="crusoe")


@pytest.mark.parametrize("provider,rate", CHANGED)
def test_a_higher_price_than_the_verified_one_is_still_held(tmp_path, provider, rate):
    """Each rate on its own: one approved rate must not let another through."""
    old, new = RISES[provider][3:]
    higher = list(new)
    higher[rate] = str(Decimal(new[rate]) + Decimal("0.001"))
    assert _held(tmp_path, provider, old, higher)
