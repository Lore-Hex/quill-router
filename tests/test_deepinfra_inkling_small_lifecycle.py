from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS, MODELS

# DeepInfra's 2026-12-17 notice deprecates thinkingmachines/Inkling-Small on
# 2026-12-24 at 14:22 UTC and then redirects it to Inkling-2-Small, which is
# different weights: TR retires the route and only quotes the successor.
_CUTOFF = datetime(2026, 12, 24, 14, 22, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODEL = "thinkingmachines/inkling-small"
_NATIVE = "thinkingmachines/Inkling-Small"
_SUCCESSOR = "thinkingmachines/inkling-2-small"
_FIRST_PARTY_NATIVE = "thinkingmachines/Inkling-Small:peft:262144:sampling-nvfp4"


def _live_routes(at: datetime) -> set[tuple[str, str]]:
    return {
        (endpoint.provider, endpoint.model_id) for endpoint in MODEL_ENDPOINTS.values()
        if not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at,
        )
    }


def test_entry_is_exact_and_quotes_the_successor() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "deepinfra" and entry.effective_at == _CUTOFF
    ]
    assert provider_lifecycle.DEEPINFRA_INKLING_SMALL_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {_MODEL}
    assert entry.upstream_ids == {_NATIVE}
    assert entry.replacement_model_ids == (_SUCCESSOR,)
    assert _SUCCESSOR in MODELS


def test_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("deepinfra", _MODEL, _NATIVE, at=_BEFORE)
    assert retired("deepinfra", _MODEL, _NATIVE, at=_CUTOFF)
    # The provider's own id retires too, whatever TR model id carries it.
    assert retired("deepinfra", "fixture/other-id", _NATIVE, at=_CUTOFF)


def test_successor_and_first_party_routes_stay() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired(
        "deepinfra", _SUCCESSOR, "thinkingmachines/Inkling-2-Small", at=_CUTOFF,
    )
    assert not retired("thinkingmachines", _MODEL, _FIRST_PARTY_NATIVE, at=_CUTOFF)


def test_only_the_named_deepinfra_route_retires() -> None:
    # Clock-independent: the catalog may already have dropped DeepInfra's row.
    named = {("deepinfra", _MODEL)}
    newly_retired = {
        route for route in _live_routes(_BEFORE) - _live_routes(_CUTOFF)
        if route[0] == "deepinfra" or route[1] == _MODEL
    }
    assert newly_retired <= named
    assert not _live_routes(_CUTOFF) & named
