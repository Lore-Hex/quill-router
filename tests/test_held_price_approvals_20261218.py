"""Chutes' verified Inkling 2 Mini increase, whose hold froze its whole manifest."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from scripts.check_price_spike import spiking_providers

MODEL = "thinkingmachines/inkling-2-mini"
NATIVE = "thinkingmachines/Inkling-2-Mini-TEE"
# USD per million: input, output, cached input.
OLD = ("0.0241", "0.0965", "0.011399")
NEW = ("0.06", "0.24", "0.02838")


def _catalog(root, rates, provider="chutes"):
    """The same tariff in both files the refresh compares."""
    manifests = root / "provider_models"
    manifests.mkdir(parents=True)
    prompt, completion, cached = (Decimal(rate) for rate in rates)
    (manifests / f"{provider}.json").write_text(json.dumps({
        "provider": provider, "price_unit": "microdollars_per_million_tokens", "models": [{
            "id": MODEL, "upstream_id": NATIVE, "routable": True,
            "input_token_price_per_m": int(prompt * 1_000_000),
            "output_token_price_per_m": int(completion * 1_000_000),
            "cached_input_token_price_per_m": int(cached * 1_000_000),
        }]}))
    snapshot = root / "openrouter_snapshot.json"
    snapshot.write_text(json.dumps({"models": [{"id": MODEL, "endpoints": [{
        "tr_provider_slug": provider, "tag": provider, "model_id": NATIVE,
        "pricing": {"prompt": str(prompt / 1_000_000), "completion": str(completion / 1_000_000),
                    "input_cache_read": str(cached / 1_000_000)},
    }]}]}))
    return snapshot, manifests


def _held(root, old, new, provider="chutes"):
    before, before_manifests = _catalog(root / "before", old, provider)
    after, after_manifests = _catalog(root / "after", new, provider)
    return spiking_providers(before, after, before_manifests, after_manifests)


def test_the_published_increase_is_not_held(tmp_path):
    assert not _held(tmp_path, OLD, NEW)


@pytest.mark.parametrize("rate", range(3), ids=["input", "output", "cached"])
def test_a_different_new_price_is_still_held(tmp_path, rate):
    """Each rate on its own: one approved rate must not let another through."""
    other = list(NEW)
    other[rate] = str(Decimal(NEW[rate]) + Decimal("0.001"))
    assert _held(tmp_path, OLD, other)


def test_the_same_increase_at_another_provider_is_still_held(tmp_path):
    assert _held(tmp_path, OLD, NEW, provider="io-net")
