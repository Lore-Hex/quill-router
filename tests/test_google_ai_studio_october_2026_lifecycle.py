from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from scripts.pricing.providers import gemini
from trusted_router import catalog, provider_lifecycle
from trusted_router.catalog_data import ModelEndpoint

_CUTOFF = datetime(2026, 10, 22, tzinfo=UTC)
_ROUTES = {
    "google/veo-3.1": "veo-3.1-generate-preview",
    "google/veo-3.1-fast": "veo-3.1-fast-generate-preview",
}


def test_veo_preview_cutoff_is_midnight_utc() -> None:
    assert provider_lifecycle.GOOGLE_AI_STUDIO_VEO_PREVIEW_RETIREMENT_AT == _CUTOFF


@pytest.mark.parametrize(("model", "native"), _ROUTES.items())
def test_ai_studio_veo_preview_retirement_spares_vertex_ga(model: str, native: str) -> None:
    # The cutoff itself, scope and the refresh and catalog paths are checked
    # for every retirement in tests/test_provider_retirements_generic.py.
    assert not provider_lifecycle.provider_model_retired(
        "google-vertex", model, native.replace("-preview", "-001"), at=_CUTOFF,
    )


def test_video_models_honor_retirements_like_every_other_model() -> None:
    # Video routes were once exempt from the lifecycle filter, so a scheduled
    # retirement published a date but kept routing to the dead upstream.
    # Every scheduled video retirement is listed here explicitly.
    later = datetime(2030, 1, 1, tzinfo=UTC)
    scheduled = {("google-ai-studio", model) for model in _ROUTES}
    # Alibaba Model Studio decommissions its wan2.7-* video family on
    # 2027-02-28 16:00 UTC (test_alibaba_march_2027_lifecycle.py).
    scheduled.add(("alibaba", "alibaba/wan-2.7"))
    for endpoint in catalog.MODEL_ENDPOINTS.values():
        model = catalog.MODELS.get(endpoint.model_id)
        if model is None or not model.supports_video:
            continue
        retired = provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=later,
        )
        if (endpoint.provider, endpoint.model_id) in scheduled:
            assert retired, endpoint.id
        else:
            assert not retired, endpoint.id


def test_venice_omni_flash_is_not_the_retired_preview() -> None:
    assert not provider_lifecycle.provider_model_retired(
        "venice", "google/gemini-omni-flash", "gemini-omni-flash-text-to-video", at=_CUTOFF,
    )


_FLASH_CUTOFF = datetime(2026, 10, 10, tzinfo=UTC)


def test_ai_studio_gemini_35_flash_retires_while_other_hosts_stay() -> None:
    assert provider_lifecycle.GOOGLE_AI_STUDIO_GEMINI_35_FLASH_RETIREMENT_AT == _FLASH_CUTOFF
    retired = provider_lifecycle.provider_model_retired
    model = "google/gemini-3.5-flash"
    assert not retired("google-ai-studio", model, "gemini-3.5-flash", at=_FLASH_CUTOFF - timedelta(microseconds=1))
    assert retired("google-ai-studio", model, "gemini-3.5-flash", at=_FLASH_CUTOFF)
    for provider, upstream in (
        ("google-vertex", "gemini-3.5-flash"), ("gmi", model), ("atlas-cloud", model),
    ):
        assert not retired(provider, model, upstream, at=_FLASH_CUTOFF)
    assert not retired("google-ai-studio", "google/gemini-3.6-flash", "gemini-3.6-flash", at=_FLASH_CUTOFF)
    [entry] = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.effective_at == _FLASH_CUTOFF and model in entry.model_ids
    ]
    assert entry.replacement_model_ids == ("google/gemini-3.6-flash",)


def test_ai_studio_gemini_37_redirect_does_not_change_vertex_retirement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutoff = datetime(2026, 10, 9, tzinfo=UTC)
    assert provider_lifecycle.GOOGLE_AI_STUDIO_GEMINI_37_FLASH_RETIREMENT_AT == cutoff
    retired = provider_lifecycle.provider_model_retired
    model, native = "google/gemini-3.7-flash", "gemini-3.7-flash"
    assert not retired("google-ai-studio", model, native, at=cutoff - timedelta(microseconds=1))
    assert retired("google-ai-studio", model, native, at=cutoff)
    assert retired("google-ai-studio", "unrecognized-alias", native, at=cutoff)
    assert not retired("google-vertex", model, native, at=cutoff)
    assert not retired("google-ai-studio", "google/gemini-3.8-flash", "gemini-3.8-flash", at=cutoff)
    endpoints = {}
    for provider in ("google-ai-studio", "google-vertex"):
        for usage in ("Credits", "BYOK"):
            endpoint = ModelEndpoint(
                id=f"{model}@{provider}/{usage}", model_id=model, provider=provider,
                usage_type=usage, upstream_id=native,
            )
            endpoints[endpoint.id] = endpoint
    monkeypatch.setattr(catalog, "MODEL_ENDPOINTS", endpoints)
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: cutoff)
    remaining = catalog.endpoints_for_model(model)
    assert len(remaining) == 2
    assert {row.provider for row in remaining} == {"google-vertex"}
    assert {row.upstream_id for row in remaining} == {native}
    [entry] = [
        item for item in provider_lifecycle.provider_retirements()
        if item.provider == "google-ai-studio" and model in item.model_ids
    ]
    assert entry.replacement_model_ids == ("google/gemini-3.8-flash",)
    rows = json.loads(gemini.MANIFEST_PATH.read_text())["models"]
    row = next(row for row in rows if row["id"] == model)
    assert row["retirement_at"] == "2026-10-09T00:00:00Z"
    assert row["replacement_model_id"] == "google/gemini-3.8-flash"
