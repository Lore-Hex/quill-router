"""Engy doubles DeepSeek V4 Flash 0731 on 2026-12-25; the spike gate would hold the old price."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from scripts.check_price_spike import spiking_providers
from trusted_router import pricing_approvals

MODEL = "deepseek/deepseek-v4-flash-0731"
NATIVE = "deepseek-v4-flash-0731"
OLD = (45_000, 90_000, 9_000)
NEW = (90_000, 180_000, 18_000)
CUTOVER = date(2026, 12, 25)


def _catalog(root: Path, rates: tuple[int, int, int]) -> tuple[Path, Path]:
    manifests = root / "provider_models"
    manifests.mkdir(parents=True)
    prompt, completion, cached = rates
    (manifests / "engy.json").write_text(json.dumps({"provider": "engy", "price_unit": "microdollars_per_million_tokens", "models": [{
        "id": MODEL, "upstream_id": NATIVE, "routable": True,
        "input_token_price_per_m": prompt, "output_token_price_per_m": completion,
        "cached_input_token_price_per_m": cached,
    }]}))
    snapshot = root / "openrouter_snapshot.json"
    snapshot.write_text(json.dumps({"models": [{"id": MODEL, "endpoints": [{
        "tr_provider_slug": "engy", "tag": "engy", "model_id": NATIVE,
        "pricing": {
            "prompt": f"{prompt / 10**12:.12f}", "completion": f"{completion / 10**12:.12f}",
            "input_cache_read": f"{cached / 10**12:.12f}",
        },
    }]}]}))
    return snapshot, manifests


def _spikes(tmp_path, monkeypatch, day, after):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(day.year, day.month, day.day, tzinfo=UTC)

    monkeypatch.setattr(pricing_approvals, "datetime", Clock)
    before_snapshot, before_manifests = _catalog(tmp_path / "before", OLD)
    after_snapshot, after_manifests = _catalog(tmp_path / "after", after)
    return spiking_providers(before_snapshot, after_snapshot, before_manifests, after_manifests)


@pytest.mark.parametrize("day, after, held", [
    (CUTOVER, NEW, False),
    (date(2026, 12, 28), NEW, False),
    (date(2026, 12, 24), NEW, True),
    (CUTOVER, (90_000, 270_000, 18_000), True),
    (CUTOVER, (90_000, 180_000, 27_000), True),
])
def test_only_the_announced_tariff_passes_and_only_from_its_date(tmp_path, monkeypatch, day, after, held):
    assert bool(_spikes(tmp_path, monkeypatch, day, after)) is held
