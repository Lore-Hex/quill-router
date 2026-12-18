from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS
from trusted_router.provider_contracts import DREX_DECISIONS

# DeepInfra deprecates nace-ai/drex-max and nace-ai/drex-max-finance at
# 2026-12-19 06:27 UTC and then redirects both to nace-ai/drex-max-v2, a
# different model, so no replacement is quoted.
_CUTOFF = datetime(2026, 12, 19, 6, 27, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODELS = {"nace-ai/drex-max", "nace-ai/drex-max-finance"}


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
    assert provider_lifecycle.DEEPINFRA_DREX_MAX_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == _MODELS
    assert DREX_DECISIONS == _MODELS | {"nace-ai/drex-max-v2"}
    # DeepInfra's ids are already lowercase, so TR and upstream ids match.
    assert entry.upstream_ids == _MODELS
    assert entry.replacement_model_ids == ()


def test_routes_serve_before_the_cutoff_and_retire_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    for model in _MODELS:
        assert not retired("deepinfra", model, model, at=_BEFORE)
        assert retired("deepinfra", model, model, at=_CUTOFF)
        # The provider's own id retires too, whatever TR model id carries it.
        assert retired("deepinfra", "fixture/other-id", model, at=_CUTOFF)
    # The successor DeepInfra redirects to is a different model and is untouched.
    assert not retired("deepinfra", "nace-ai/drex-max-v2", "nace-ai/drex-max-v2", at=_CUTOFF)


def test_only_the_named_deepinfra_routes_retire() -> None:
    # Clock-independent: the catalog may already have dropped DeepInfra's rows.
    named = {("deepinfra", model) for model in _MODELS}
    newly_retired = {
        route for route in _live_routes(_BEFORE) - _live_routes(_CUTOFF)
        if route[0] == "deepinfra" or route[1] in _MODELS
    }
    assert newly_retired <= named
    assert not _live_routes(_CUTOFF) & named
