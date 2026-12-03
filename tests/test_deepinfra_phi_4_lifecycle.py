from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# DeepInfra's 2026-12-01 notice deprecates microsoft/phi-4 on 2026-12-31 (date
# only, so 00:00 UTC) and then redirects the id to google/gemma-4-26B-A4B-it.
# The redirect makes 00:00 UTC the cutover.
_CUTOFF = datetime(2026, 12, 31, tzinfo=UTC)
_MODEL = "microsoft/phi-4"
_NATIVE = "microsoft/phi-4"
_REPLACEMENT = "google/gemma-4-26b-a4b-it"


def test_cutoff_is_midnight_utc_on_the_notice_date() -> None:
    assert provider_lifecycle.DEEPINFRA_PHI_4_RETIREMENT_AT == _CUTOFF


def test_entry_is_exact_and_quotes_the_redirect_target() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "deepinfra" and _MODEL in entry.model_ids
    ]
    assert entry.effective_at == _CUTOFF
    assert entry.model_ids == frozenset({_MODEL})
    assert entry.upstream_ids == frozenset({_NATIVE})
    assert entry.replacement_model_ids == (_REPLACEMENT,)
    assert entry.notice_id == f"deepinfra:{_CUTOFF.isoformat()}"


def test_route_serves_before_the_cutover_and_retires_at_it() -> None:
    # One upstream id backs both DeepInfra routes (prepaid and BYOK).
    retired = provider_lifecycle.provider_model_retired
    assert not retired("deepinfra", _MODEL, _NATIVE, at=_CUTOFF - timedelta(minutes=1))
    assert retired("deepinfra", _MODEL, _NATIVE, at=_CUTOFF)
    assert retired("deepinfra", _MODEL, _NATIVE, at=_CUTOFF + timedelta(days=30))


def test_replacement_is_a_live_deepinfra_route_after_the_cutover() -> None:
    after = _CUTOFF + timedelta(days=1)
    live = [
        endpoint for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == "deepinfra" and endpoint.model_id == _REPLACEMENT
        and not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=after,
        )
    ]
    assert live


def test_other_providers_serving_phi_4_keep_serving() -> None:
    # Today only DeepInfra lists microsoft/phi-4; this guards any provider
    # that adds it later from being caught by DeepInfra's retirement.
    retired = provider_lifecycle.provider_model_retired
    after = _CUTOFF + timedelta(days=1)
    assert not retired("together", _MODEL, _NATIVE, at=after)
    assert not retired("azure", _MODEL, "phi-4", at=after)
    for endpoint in MODEL_ENDPOINTS.values():
        if endpoint.model_id == _MODEL and endpoint.provider != "deepinfra":
            assert not retired(
                endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=after,
            ), endpoint.id


def test_other_deepinfra_routes_do_not_retire_at_this_cutover() -> None:
    retired = provider_lifecycle.provider_model_retired
    others = [
        endpoint for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == "deepinfra" and endpoint.model_id != _MODEL
    ]
    assert others
    newly_retired = [
        endpoint.id for endpoint in others
        if retired(endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=_CUTOFF)
        and not retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id,
            at=_CUTOFF - timedelta(minutes=1),
        )
    ]
    assert newly_retired == []
