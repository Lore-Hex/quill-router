from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# DeepInfra's 2026-12-08 notices deprecate Ling-3.0-flash and Ling-3.0-flash-VL
# on 2026-12-15 (date only, so 00:00 UTC) and then redirect both ids to the
# different Ling-3.2-flash, so the routes retire at the cutover.
_CUTOFF = datetime(2026, 12, 15, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_ROUTES = [
    ("inclusionai/ling-3.0-flash", "inclusionAI/Ling-3.0-flash"),
    ("inclusionai/ling-3.0-flash-vl", "inclusionAI/Ling-3.0-flash-VL"),
]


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
    assert provider_lifecycle.DEEPINFRA_LING_30_FLASH_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {model_id for model_id, _ in _ROUTES}
    assert entry.upstream_ids == {native for _, native in _ROUTES}
    assert entry.replacement_model_ids == ()


@pytest.mark.parametrize(("model_id", "native"), _ROUTES)
def test_route_serves_before_the_cutoff_and_retires_at_it(model_id: str, native: str) -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("deepinfra", model_id, native, at=_BEFORE)
    assert retired("deepinfra", model_id, native, at=_CUTOFF)
    # The provider's own id retires too, whatever TR model id carries it.
    assert retired("deepinfra", "fixture/other-id", native, at=_CUTOFF)


def test_only_the_two_named_deepinfra_routes_retire() -> None:
    # Clock-independent: the catalog may already have dropped DeepInfra's rows.
    named = {("deepinfra", model_id) for model_id, _ in _ROUTES}
    newly_retired = {
        route for route in _live_routes(_BEFORE) - _live_routes(_CUTOFF)
        if route[0] == "deepinfra" or route[1] in dict(_ROUTES)
    }
    assert newly_retired <= named
    assert not _live_routes(_CUTOFF) & named
    retired = provider_lifecycle.provider_model_retired
    assert not retired("novita", "inclusionai/ling-3.0-flash", "inclusionai/ling-3.0-flash", at=_CUTOFF)
    assert not retired("deepinfra", "inclusionai/ling-3.2-flash", "inclusionAI/Ling-3.2-flash", at=_CUTOFF)
