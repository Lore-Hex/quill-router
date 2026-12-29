from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# DeepInfra's 2026-12-29 notice deprecates tencent/Hy4-flash on
# 2027-01-05 at 02:20 UTC and then redirects it to Hy4.1-flash, which is
# different weights: TR retires the route and only quotes the successor.
_CUTOFF = datetime(2027, 1, 5, 2, 20, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODEL = "tencent/hy4-flash"
_NATIVE = "tencent/Hy4-flash"
_SUCCESSOR = "tencent/hy4.1-flash"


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
    assert provider_lifecycle.DEEPINFRA_HY4_FLASH_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {_MODEL}
    assert entry.upstream_ids == {_NATIVE}
    assert entry.replacement_model_ids == (_SUCCESSOR,)


def test_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("deepinfra", _MODEL, _NATIVE, at=_BEFORE)
    assert retired("deepinfra", _MODEL, _NATIVE, at=_CUTOFF)
    # The provider's own id retires too, whatever TR model id carries it.
    assert retired("deepinfra", "fixture/other-id", _NATIVE, at=_CUTOFF)


def test_the_successor_route_stays() -> None:
    assert not provider_lifecycle.provider_model_retired(
        "deepinfra", _SUCCESSOR, "tencent/Hy4.1-flash", at=_CUTOFF,
    )


def test_only_the_named_deepinfra_route_retires() -> None:
    # Clock-independent: the catalog may already have dropped DeepInfra's row.
    named = {("deepinfra", _MODEL)}
    newly_retired = {
        route for route in _live_routes(_BEFORE) - _live_routes(_CUTOFF)
        if route[0] == "deepinfra" or route[1] == _MODEL
    }
    assert newly_retired <= named
    assert not _live_routes(_CUTOFF) & named
