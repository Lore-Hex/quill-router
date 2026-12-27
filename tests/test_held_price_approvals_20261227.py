"""Chutes' verified increases of 2026-12-27, whose hold froze all of its prices."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from scripts.check_price_spike import spiking_providers

# USD per million, old and new: input, output, cached input.
INCREASES = {
    ("deepseek/deepseek-v4.1-flash-1214", "deepseek-ai/DeepSeek-V4.1-Flash-1214-TEE"):
        (("0.2", "1.05", "0.002"), ("0.65", "3.35", "0.0065")),
    ("tencent/hy4.1-flash", "tencent/Hy4.1-Flash-TEE"):
        (("0.15", "0.6", "0.015"), ("0.6", "2.4", "0.06")),
    ("dealignai/glm-5.3-flash-uncensored", "dealignai/GLM-5.3-Flash-UNCENSORED-TEE"):
        (("0.165", "0.55", "0.076065"), ("0.7", "2.4", "0.161")),
    ("deepseek/deepseek-v3.2", "deepseek-ai/DeepSeek-V3.2-TEE"):
        (("0.26", "0.42", "0.13"), ("1.42", "4.7", "0.2982")),
}


def _catalog(root, model, native, rates, provider="chutes"):
    """The same tariff in both files the refresh compares."""
    manifests = root / "provider_models"
    manifests.mkdir(parents=True)
    prompt, completion, cached = (Decimal(rate) for rate in rates)
    (manifests / f"{provider}.json").write_text(json.dumps({
        "provider": provider, "price_unit": "microdollars_per_million_tokens", "models": [{
            "id": model, "upstream_id": native, "routable": True,
            "input_token_price_per_m": int(prompt * 1_000_000),
            "output_token_price_per_m": int(completion * 1_000_000),
            "cached_input_token_price_per_m": int(cached * 1_000_000),
        }]}))
    snapshot = root / "openrouter_snapshot.json"
    snapshot.write_text(json.dumps({"models": [{"id": model, "endpoints": [{
        "tr_provider_slug": provider, "tag": provider, "model_id": native,
        "pricing": {"prompt": str(prompt / 1_000_000), "completion": str(completion / 1_000_000),
                    "input_cache_read": str(cached / 1_000_000)},
    }]}]}))
    return snapshot, manifests


def _held(root, model, native, old, new, provider="chutes"):
    before, before_manifests = _catalog(root / "before", model, native, old, provider)
    after, after_manifests = _catalog(root / "after", model, native, new, provider)
    return spiking_providers(before, after, before_manifests, after_manifests)


CASES = pytest.mark.parametrize("model,native", INCREASES, ids=[model for model, _ in INCREASES])


@CASES
def test_the_published_increase_is_not_held(tmp_path, model, native):
    assert not _held(tmp_path, model, native, *INCREASES[model, native])


@CASES
@pytest.mark.parametrize("rate", range(3), ids=["input", "output", "cached"])
def test_a_different_new_price_is_still_held(tmp_path, model, native, rate):
    """Each rate on its own: one approved rate must not let another through."""
    old, new = INCREASES[model, native]
    other = list(new)
    other[rate] = str(Decimal(new[rate]) + Decimal("0.001"))
    assert _held(tmp_path, model, native, old, other)


@CASES
def test_the_same_increase_at_another_provider_is_still_held(tmp_path, model, native):
    assert _held(tmp_path, model, native, *INCREASES[model, native], provider="io-net")
