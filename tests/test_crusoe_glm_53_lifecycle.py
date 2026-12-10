from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.fixture_routes import drop_routes
from trusted_router import catalog, provider_lifecycle
from trusted_router.catalog_data import ModelEndpoint

# Crusoe's 2026-12-10 notice: serverless GLM 5.3 is deprecated at 9:00 AM PT
# (PST, UTC-8) on 2026-12-24, after which Crusoe serves GLM 5.4 in its place
# at GLM 5.4's price.
_CUTOFF = datetime(2026, 12, 24, 17, 0, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODEL, _NATIVE = "z-ai/glm-5.3", "zai-org/GLM-5.3"


def _pin(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    monkeypatch.setenv(provider_lifecycle.LIFECYCLE_CLOCK_OVERRIDE_ENV, at.strftime("%Y-%m-%dT%H:%M:%SZ"))


def test_entry_is_exact_and_quotes_glm_54() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "crusoe" and entry.effective_at == _CUTOFF
    ]
    assert provider_lifecycle.CRUSOE_GLM_53_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {_MODEL}
    assert entry.upstream_ids == {_NATIVE}
    assert entry.replacement_model_ids == ("z-ai/glm-5.4",)
    assert "z-ai/glm-5.4" in catalog.MODELS


def test_only_crusoes_glm_53_retires_and_only_at_the_cutoff() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("crusoe", _MODEL, _NATIVE, at=_BEFORE)
    assert retired("crusoe", _MODEL, _NATIVE, at=_CUTOFF)
    # Crusoe's GLM 5.3 Flash and GLM 5.4 are not named.
    for model_id, native in (("z-ai/glm-5.3-flash", "zai-org/GLM-5.3-Flash"), ("z-ai/glm-5.4", "zai-org/GLM-5.4")):
        assert retired("crusoe", model_id, native, at=_CUTOFF) == retired("crusoe", model_id, native, at=_BEFORE)
    # This cutoff changes nothing for other providers' GLM 5.3 routes.
    hosts = {e.provider for e in catalog.MODEL_ENDPOINTS.values() if e.model_id == _MODEL} - {"crusoe"}
    for host in hosts | {"fireworks", "together"}:
        assert retired(host, _MODEL, _NATIVE, at=_CUTOFF) == retired(host, _MODEL, _NATIVE, at=_BEFORE)


def test_crusoe_routes_serve_until_the_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fixture routes, so this holds under any pinned clock.
    drop_routes(monkeypatch, _MODEL)
    for usage_type, suffix in (("Credits", "prepaid"), ("BYOK", "byok")):
        endpoint_id = f"{_MODEL}@crusoe/{suffix}"
        monkeypatch.setitem(catalog.MODEL_ENDPOINTS, endpoint_id, ModelEndpoint(
            id=endpoint_id, model_id=_MODEL, provider="crusoe", usage_type=usage_type, upstream_id=_NATIVE,
        ))
    crusoe = lambda: {e.usage_type for e in catalog.endpoints_for_model(_MODEL) if e.provider == "crusoe"}  # noqa: E731
    _pin(monkeypatch, _BEFORE)
    assert crusoe() == {"Credits", "BYOK"}
    _pin(monkeypatch, _CUTOFF)
    assert crusoe() == set()
