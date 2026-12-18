"""Five providers' verified increases, whose holds froze their whole manifests."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from scripts.check_price_spike import spiking_providers

# (provider, model, native id, old, new) in USD per million: input, output, cached.
TARIFFS = [
    ("relace", "deepseek/deepseek-v4-flash-0731", "deepseek-ai/DeepSeek-V4-Flash-0731",
     ("0.07", "0.14", "0.014"), ("0.14", "0.28", "0.028")),
    ("lyceum", "deepseek/deepseek-v4-flash-0731", None,
     ("0.125", "0.15", "0.03"), ("0.25", "0.30", "0.06")),
    ("lyceum", "deepseek/deepseek-v4.1-flash-1017", None,
     ("0.165", "0.65", "0.0165"), ("0.33", "1.30", "0.033")),
    ("lyceum", "deepseek/deepseek-v4.1-flash-1214", None,
     ("0.165", "0.65", "0.0165"), ("0.33", "1.30", "0.033")),
    ("lyceum", "moonshotai/kimi-k3.1-pro", None, ("1", "5", "0.10"), ("2", "10", "0.20")),
    ("lyceum", "z-ai/glm-5.3", None, ("0.70", "2.20", "0.13"), ("1.40", "4.40", "0.26")),
    ("lyceum", "z-ai/glm-5.3-flash", None, ("0.10", "0.25", "0.025"), ("0.20", "0.50", "0.05")),
    ("io-net", "openai/gpt-oss-20b", None,
     ("0.055", "0.176", "0.0275"), ("0.11", "0.288", "0.055")),
    ("io-net", "amazon/ergo", "Amazon-FMR/Ergo", ("1", "3", "0.03"), ("0.95", "3.23", "0.475")),
    ("io-net", "moonshotai/kimi-k3.1-pro", "moonshotai/Kimi-K3.1-Pro",
     ("2", "10", "0.20"), ("3.3524", "16.2956", "1.6762")),
    ("io-net", "qwen/qwen4-35b-a3b", "Qwen/Qwen4-35B-A3B",
     ("0.06", "0.36", "0.003"), ("0.066", "0.394", "0.033")),
    ("io-net", "thinkingmachines/inkling-2-mini", None,
     ("0.10", "0.40", "0.02"), ("0.117", "0.428", "0.0585")),
    ("telnyx", "deepseek/deepseek-v4.1-flash-1214", "deepseek-ai/DeepSeek-V4.1-Flash-1214",
     ("0.20", "0.20", "0.20"), ("0.30", "1.20", "0.006")),
    ("venice", "obliteratus/kimi-k3.1-pro-obliterated", "obliteratus-kimi-k3-1-pro",
     ("1", "5", "0.10"), ("2", "10", "0.20")),
]
IDS = [f"{row[0]}-{row[1].split('/')[1]}" for row in TARIFFS]


def _catalog(root, provider, model, native, rates):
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


def _held(tmp_path, provider, model, native, old, new):
    before, before_manifests = _catalog(tmp_path / "before", provider, model, native or model, old)
    after, after_manifests = _catalog(tmp_path / "after", provider, model, native or model, new)
    return spiking_providers(before, after, before_manifests, after_manifests)


@pytest.mark.parametrize("provider, model, native, old, new", TARIFFS, ids=IDS)
def test_the_published_increase_is_not_held(tmp_path, provider, model, native, old, new):
    assert not _held(tmp_path, provider, model, native, old, new)


@pytest.mark.parametrize("provider, model, native, old, new", TARIFFS, ids=IDS)
def test_a_further_doubling_is_still_held(tmp_path, provider, model, native, old, new):
    again = tuple(str(Decimal(rate) * 2) for rate in new)
    assert _held(tmp_path / "from_new", provider, model, native, new, again)
    assert _held(tmp_path / "from_old", provider, model, native, old, again)
