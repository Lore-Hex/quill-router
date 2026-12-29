"""Four verified increases of 2026-12-29, whose holds froze every price of these providers."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from scripts.check_price_spike import APPROVED_ENDPOINT_PRICE_TRANSITIONS, spiking_providers

# USD per million, old and new: input, output, cached input. Then the rates that at least doubled.
INCREASES = {
    ("morph", "deepseek/deepseek-v4.1-flash-1214", "morph-dsv41flash-1214"):
        (("0.029", "0.171", "0.001"), ("0.075", "0.27", "0.004"), (0, 2)),
    ("io-net", "deepseek/deepseek-v3.2", "deepseek-ai/DeepSeek-V3.2"):
        (("0.383", "0.766667", "0.1915"), ("0.64225", "1.75", "0.321125"), (1,)),
    ("primalabs", "xiaomi/mimo-v2.6-pro", "primalabs-ai/MiMo-V2.6-Pro"):
        (("0.792", "1.584", "0.0072"), ("1.584", "3.168", "0.0144"), (0, 1, 2)),
    ("coralbricks", "deepseek/deepseek-v4.1-flash", "deepseek-v4.1-flash-fast"):
        (("0.01", "1.2", "0"), ("0.325", "1.3", "0.0065"), (0,)),
}
CASES = pytest.mark.parametrize("route", INCREASES, ids=[route[0] for route in INCREASES])


def _catalog(root, provider, model, native, rates, tag):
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
        "tr_provider_slug": provider, "tag": tag, "model_id": native,
        "pricing": {"prompt": str(prompt / 1_000_000), "completion": str(completion / 1_000_000),
                    "input_cache_read": str(cached / 1_000_000)},
    }]}]}))
    return snapshot, manifests


def _held(root, route, old, new, *, provider=None, tag=None):
    slug, model, native = route
    slug = provider or slug
    before, before_manifests = _catalog(root / "before", slug, model, native, old, tag or slug)
    after, after_manifests = _catalog(root / "after", slug, model, native, new, tag or slug)
    return spiking_providers(before, after, before_manifests, after_manifests)


def test_exactly_the_held_steps_are_approved():
    """The rates and names the hold listed, and nothing else for these listings."""
    mimo = "xiaomi/mimo-v2.6-pro [primalabs:{}:primalabs-ai/MiMo-V2.6-Pro]"
    steps = {
        "deepseek/deepseek-v4.1-flash-1214 [morph:morph:morph-dsv41flash-1214]":
            {("prompt", "0.029", "0.075")},
        "deepseek/deepseek-v4.1-flash-1214 [morph:morph:morph-dsv41flash-1214] cached-input":
            {("prompt", "0.001", "0.004")},
        "deepseek/deepseek-v3.2 [io-net:io-net:deepseek/deepseek-v3.2]":
            {("completion", "0.766667", "1.75")},
        "deepseek/deepseek-v3.2 [io-net:io-net:deepseek-ai/DeepSeek-V3.2]":
            {("completion", "0.766667", "1.75")},
        mimo.format("primalabs/fp8"): {("prompt", "0.792", "1.584"), ("completion", "1.584", "3.168")},
        mimo.format("primalabs"): {("prompt", "0.792", "1.584"), ("completion", "1.584", "3.168")},
        mimo.format("primalabs") + " cached-input": {("prompt", "0.0072", "0.0144")},
        "deepseek/deepseek-v4.1-flash [coralbricks:coralbricks:deepseek-v4.1-flash-fast]":
            {("prompt", "0.01", "0.325")},
    }
    expected = {(name, rate, Decimal(old) / 1_000_000, Decimal(new) / 1_000_000)
                for name, rates in steps.items() for rate, old, new in rates}
    listings = {name.removesuffix(" cached-input") for name in steps}
    approved = {step for step in APPROVED_ENDPOINT_PRICE_TRANSITIONS
                if step[0].removesuffix(" cached-input") in listings}
    assert approved == expected


@CASES
def test_the_published_increase_is_not_held(tmp_path, route):
    old, new, _ = INCREASES[route]
    assert not _held(tmp_path, route, old, new)


def test_primalabs_quantized_listing_is_not_held_either(tmp_path):
    route = next(route for route in INCREASES if route[0] == "primalabs")
    old, new, _ = INCREASES[route]
    # The hold of December 29 named input and output under this tag, not the cached rate.
    assert not _held(tmp_path, route, (*old[:2], "0"), (*new[:2], "0"), tag="primalabs/fp8")


@pytest.mark.parametrize(
    "route,rate", [(route, rate) for route, (_, _, doubled) in INCREASES.items() for rate in doubled],
    ids=lambda value: value[0] if isinstance(value, tuple) else ("input", "output", "cached")[value],
)
def test_a_different_new_price_is_still_held(tmp_path, route, rate):
    """Each rate on its own: one approved rate must not let another through."""
    old, new, _ = INCREASES[route]
    other = list(new)
    other[rate] = str(Decimal(new[rate]) + Decimal("0.001"))
    assert _held(tmp_path, route, old, other)


@CASES
def test_the_same_increase_at_another_provider_is_still_held(tmp_path, route):
    old, new, _ = INCREASES[route]
    assert _held(tmp_path, route, old, new, provider="novita")
