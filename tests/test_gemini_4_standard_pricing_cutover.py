"""Gemini 4 Argon / Carbon leave Google's introductory pricing on 2026-12-01.

Google's Standard tariff for both models is $4 input / $20 output / $0.20
implicit cached input per million tokens from December 1, 2026 ($2 / $10 /
$0.10 introductory through November 30). The refresh reads the new rate from
the official pricing page, but the spike gate compares each endpoint under two
route spellings (provider manifest and published snapshot). The dated approval
covered only the manifest spelling, so every refresh from the cutover held
google-ai-studio and google-vertex at the introductory price. These tests run
the real gate over the committed provider manifests and the four snapshot
identities present at the cutover. OpenRouter can subsequently delist a route
without removing it from Google's direct catalog.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from scripts.check_price_spike import route_provider, spiking_providers
from trusted_router import pricing_approvals
from trusted_router.pricing_approvals import approved_dated_price_transition

DATA = Path(__file__).resolve().parents[1] / "src/trusted_router/data"
SNAPSHOT_TAGS = {"google-ai-studio": "google-ai-studio", "google-vertex": "google-vertex/global"}
GOOGLE_PROVIDERS = tuple(SNAPSHOT_TAGS)
MODELS = ("google/gemini-4-argon", "google/gemini-4-carbon")
INTRO = (2_000_000, 10_000_000, 100_000)
STANDARD = (4_000_000, 20_000_000, 200_000)


def _usd_per_token(micro_per_m: int) -> str:
    return f"{micro_per_m / 10**12:.12f}".rstrip("0")


def _catalog(tmp_path: Path, rates: tuple[int, int, int], name: str) -> tuple[Path, Path]:
    """Recreate both spellings even when a snapshot route is absent today."""
    snapshot_path = tmp_path / name / "openrouter_snapshot.json"
    manifests = tmp_path / name / "provider_models"
    shutil.copytree(DATA / "provider_models", manifests)
    prompt, completion, cached = rates

    pricing = {
        "prompt": _usd_per_token(prompt),
        "completion": _usd_per_token(completion),
        "input_cache_read": _usd_per_token(cached),
    }
    snapshot = {"models": [
        {"id": model_id, "endpoints": [
            {"tr_provider_slug": provider, "tag": tag, "model_id": model_id, "pricing": pricing}
            for provider, tag in SNAPSHOT_TAGS.items()
        ]}
        for model_id in MODELS
    ]}
    snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")

    for provider in GOOGLE_PROVIDERS:
        path = manifests / f"{provider}.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        rows = [row for row in manifest["models"] if row.get("id") in MODELS]
        assert sorted(row["id"] for row in rows) == sorted(MODELS)
        for row in rows:
            row.update(
                input_token_price_per_m=prompt,
                output_token_price_per_m=completion,
                cached_input_token_price_per_m=cached,
            )
        path.write_text(json.dumps(manifest), encoding="utf-8")
    return snapshot_path, manifests


def _pin_clock(monkeypatch: pytest.MonkeyPatch, day: date) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(day.year, day.month, day.day, tzinfo=UTC)

    monkeypatch.setattr(pricing_approvals, "datetime", Clock)


def _google_spikes(tmp_path: Path, after: tuple[int, int, int]) -> dict[str | None, list[str]]:
    before_snapshot, before_manifests = _catalog(tmp_path, INTRO, "before")
    after_snapshot, after_manifests = _catalog(tmp_path, after, "after")
    spiking = spiking_providers(
        before_snapshot, after_snapshot, before_manifests, after_manifests,
    )
    return {
        provider: [str(route) for route in routes]
        for provider, routes in spiking.items()
        if provider in GOOGLE_PROVIDERS
    }


def test_committed_rows_are_the_route_spellings_the_gate_compares() -> None:
    """Direct coverage is required; any snapshot listings must match the approved spelling."""
    for provider in GOOGLE_PROVIDERS:
        manifest = json.loads((DATA / "provider_models" / f"{provider}.json").read_text(encoding="utf-8"))
        rows = [row for row in manifest["models"] if row.get("id") in MODELS]
        assert sorted(row["id"] for row in rows) == sorted(MODELS)
        for row in rows:
            assert row["upstream_id"] == row["id"].removeprefix("google/")
            assert (row.get("tag") or provider) == provider

    snapshot = json.loads((DATA / "openrouter_snapshot.json").read_text(encoding="utf-8"))
    seen = set()
    for model in snapshot["models"]:
        if model.get("id") not in MODELS:
            continue
        for endpoint in model.get("endpoints") or []:
            provider = endpoint.get("tr_provider_slug")
            if provider in SNAPSHOT_TAGS:
                pair = (model["id"], provider)
                assert pair not in seen
                seen.add(pair)
                assert endpoint["tag"] == SNAPSHOT_TAGS[provider]
                assert endpoint["model_id"] == model["id"]


def test_standard_tariff_publishes_from_the_cutover(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _pin_clock(monkeypatch, date(2026, 12, 1))
    assert _google_spikes(tmp_path, STANDARD) == {}


def test_standard_tariff_is_still_held_before_the_cutover(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _pin_clock(monkeypatch, date(2026, 11, 30))
    spikes = _google_spikes(tmp_path, STANDARD)
    assert set(spikes) == set(GOOGLE_PROVIDERS)
    routes = " ".join(route for held in spikes.values() for route in held)
    # Both spellings of every route fail before the cutover.
    for model_id in MODELS:
        model = model_id.removeprefix("google/")
        assert f"{model_id} [google-ai-studio:google-ai-studio:{model}]" in routes
        assert f"{model_id} [google-ai-studio:google-ai-studio:{model_id}]" in routes
        assert f"{model_id} [google-vertex:google-vertex:{model}]" in routes
        assert f"{model_id} [google-vertex:google-vertex/global:{model_id}]" in routes


def test_a_further_doubling_after_the_cutover_is_still_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _pin_clock(monkeypatch, date(2026, 12, 1))
    spikes = _google_spikes(tmp_path, tuple(rate * 2 for rate in STANDARD))
    assert set(spikes) == set(GOOGLE_PROVIDERS)


@pytest.mark.parametrize("route", [
    "google/gemini-4-argon [google-ai-studio:google-ai-studio:google/gemini-4-argon]",
    "google/gemini-4-carbon [google-ai-studio:google-ai-studio:google/gemini-4-carbon]",
    "google/gemini-4-argon [google-vertex:google-vertex/global:google/gemini-4-argon]",
    "google/gemini-4-carbon [google-vertex:google-vertex/global:google/gemini-4-carbon]",
])
def test_snapshot_route_approval_is_dated_and_exact(route: str) -> None:
    before, after = (2_000_000, 10_000_000), (4_000_000, 20_000_000)
    assert not approved_dated_price_transition(route, before, after, today=date(2026, 11, 30))
    assert approved_dated_price_transition(route, before, after, today=date(2026, 12, 1))
    # Partial or different tariffs, other providers and other models stay held.
    assert not approved_dated_price_transition(
        route, before, (4_000_000, 10_000_000), today=date(2026, 12, 1),
    )
    assert not approved_dated_price_transition(
        route, after, (8_000_000, 40_000_000), today=date(2026, 12, 1),
    )
    assert not approved_dated_price_transition(
        route.replace("google-ai-studio:", "atlas-cloud:").replace("google-vertex:", "atlas-cloud:"),
        before, after, today=date(2026, 12, 1),
    )
    assert not approved_dated_price_transition(
        route.replace("gemini-4-", "gemini-4-neon-"), before, after, today=date(2026, 12, 1),
    )
    assert route_provider(route) in GOOGLE_PROVIDERS
