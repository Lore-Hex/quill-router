from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# DeepInfra's 2026-12-11 notice deprecates inclusionAI/LingSante-3.1-air-VL on
# 2027-01-10 at 21:31 UTC and names no replacement.
_CUTOFF = datetime(2027, 1, 10, 21, 31, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODEL = "inclusionai/lingsante-3.1-air-vl"
_NATIVE = "inclusionAI/LingSante-3.1-air-VL"


def _live_routes(at: datetime) -> set[tuple[str, str]]:
    return {
        (endpoint.provider, endpoint.model_id) for endpoint in MODEL_ENDPOINTS.values()
        if not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at,
        )
    }


def test_entry_is_exact_and_quotes_no_replacement() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "deepinfra" and entry.effective_at == _CUTOFF
    ]
    assert provider_lifecycle.DEEPINFRA_LINGSANTE_31_AIR_VL_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {_MODEL}
    assert entry.upstream_ids == {_NATIVE}
    assert entry.replacement_model_ids == ()


def test_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("deepinfra", _MODEL, _NATIVE, at=_BEFORE)
    assert retired("deepinfra", _MODEL, _NATIVE, at=_CUTOFF)
    # The provider's own id retires too, whatever TR model id carries it.
    assert retired("deepinfra", "fixture/other-id", _NATIVE, at=_CUTOFF)


def test_only_the_named_deepinfra_route_retires() -> None:
    # Clock-independent: the catalog may already have dropped DeepInfra's row.
    named = {("deepinfra", _MODEL)}
    newly_retired = {
        route for route in _live_routes(_BEFORE) - _live_routes(_CUTOFF)
        if route[0] == "deepinfra" or route[1] == _MODEL
    }
    assert newly_retired <= named
    assert not _live_routes(_CUTOFF) & named
