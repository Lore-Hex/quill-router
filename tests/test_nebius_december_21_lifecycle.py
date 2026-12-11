from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.fixture_routes import drop_routes
from trusted_router import catalog, provider_lifecycle
from trusted_router.catalog_data import ModelEndpoint

# Nebius's 2026-12-10 notice retires these Token Factory Serverless models on
# 2026-12-21 (date only, so 00:00 UTC). Dedicated endpoints are unaffected.
_CUTOFF = datetime(2026, 12, 21, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_ROUTED = {
    "google/gemma-3-27b-it": "google/gemma-3-27b-it",
    "NousResearch/Hermes-4-405B": "NousResearch/Hermes-4-405B",
    "zai-org/GLM-5.2": "zai-org/GLM-5.2",
    "z-ai/glm-5.2": "zai-org/GLM-5.2",
    "MiniMaxAI/MiniMax-M3": "MiniMaxAI/MiniMax-M3",
    "minimax/minimax-m3": "MiniMaxAI/MiniMax-M3",
}


def _pin(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    monkeypatch.setenv(provider_lifecycle.LIFECYCLE_CLOCK_OVERRIDE_ENV, at.strftime("%Y-%m-%dT%H:%M:%SZ"))


def _nebius_routes(model_id: str) -> set[str]:
    return {e.usage_type for e in catalog.endpoints_for_model(model_id) if e.provider == "nebius"}


def test_entry_is_exact_and_quotes_no_replacement() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "nebius" and entry.effective_at == _CUTOFF
    ]
    assert provider_lifecycle.NEBIUS_DECEMBER_21_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == set(_ROUTED)
    assert entry.upstream_ids == set(_ROUTED.values())
    assert entry.replacement_model_ids == ()


def test_only_nebius_routes_retire_and_only_at_the_cutoff() -> None:
    retired = provider_lifecycle.provider_model_retired
    for model_id, native in _ROUTED.items():
        assert not retired("nebius", model_id, native, at=_BEFORE)
        assert retired("nebius", model_id, native, at=_CUTOFF)
        # This cutoff changes nothing for other providers serving the same
        # weights (some have their own, separate retirements).
        for other in ("deepinfra", "together", "fireworks", "friendli"):
            assert retired(other, model_id, native, at=_CUTOFF) == retired(other, model_id, native, at=_BEFORE)
    # Nebius routes the notice does not name are unchanged by this cutoff.
    others = {
        (e.model_id, e.upstream_id) for e in catalog.MODEL_ENDPOINTS.values()
        if e.provider == "nebius" and e.upstream_id not in set(_ROUTED.values())
    }
    assert others
    for model_id, native in others:
        assert retired("nebius", model_id, native, at=_CUTOFF) == retired("nebius", model_id, native, at=_BEFORE)


@pytest.mark.parametrize("model_id", sorted(_ROUTED))
def test_nebius_routes_serve_until_the_cutoff(model_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Fixture routes: the committed ones go once the cutoff passes or the refresh
    # delists them, so this holds under any pinned clock.
    drop_routes(monkeypatch, model_id)
    for usage_type, suffix in (("Credits", "prepaid"), ("BYOK", "byok")):
        endpoint_id = f"{model_id}@nebius/{suffix}"
        monkeypatch.setitem(catalog.MODEL_ENDPOINTS, endpoint_id, ModelEndpoint(
            id=endpoint_id, model_id=model_id, provider="nebius", usage_type=usage_type,
            upstream_id=_ROUTED[model_id],
        ))
    _pin(monkeypatch, _BEFORE)
    assert _nebius_routes(model_id) == {"Credits", "BYOK"}
    _pin(monkeypatch, _CUTOFF)
    assert _nebius_routes(model_id) == set()
