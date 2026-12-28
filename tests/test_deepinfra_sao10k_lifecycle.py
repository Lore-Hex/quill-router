from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# DeepInfra's 2026-11-30 notices deprecate Euryale v2.2 and Lunaris v1 Turbo on
# 2026-12-01 (date only, so 00:00 UTC) and then redirect both ids to different
# Llama weights. The redirect makes 00:00 UTC the cutover.
_CUTOFF = datetime(2026, 12, 1, tzinfo=UTC)
_ROUTES = [
    ("sao10k/l3.1-70b-euryale-v2.2", "Sao10K/L3.1-70B-Euryale-v2.2",
     "meta-llama/llama-3.3-70b-instruct-turbo"),
    ("sao10k/l3-8b-lunaris-v1-turbo", "Sao10K/L3-8B-Lunaris-v1-Turbo",
     "meta-llama/meta-llama-3.1-8b-instruct-turbo"),
]
_RETIRED_IDS = {model for model, _, _ in _ROUTES}


def test_cutoff_is_midnight_utc_on_the_notice_date() -> None:
    assert provider_lifecycle.DEEPINFRA_SAO10K_RETIREMENT_AT == _CUTOFF


@pytest.mark.parametrize(("model", "native", "replacement"), _ROUTES)
def test_entry_is_exact_and_quotes_the_redirect_target(
    model: str, native: str, replacement: str,
) -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "deepinfra" and model in entry.model_ids
    ]
    assert entry.effective_at == _CUTOFF
    assert entry.model_ids == frozenset({model})
    assert entry.upstream_ids == frozenset({native})
    assert entry.replacement_model_ids == (replacement,)
    assert entry.notice_id == f"deepinfra:{_CUTOFF.isoformat()}"


@pytest.mark.parametrize(("model", "native", "replacement"), _ROUTES)
def test_route_serves_before_the_cutover_and_retires_at_it(
    model: str, native: str, replacement: str,
) -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("deepinfra", model, native, at=_CUTOFF - timedelta(minutes=1))
    assert retired("deepinfra", model, native, at=_CUTOFF)
    assert retired("deepinfra", model, native, at=_CUTOFF + timedelta(days=30))


@pytest.mark.parametrize(("model", "native", "replacement"), _ROUTES)
def test_replacement_is_a_live_deepinfra_route_after_the_cutover(
    model: str, native: str, replacement: str,
) -> None:
    after = _CUTOFF + timedelta(days=1)
    live = [
        endpoint for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == "deepinfra" and endpoint.model_id == replacement
        and not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=after,
        )
    ]
    assert live


def test_novitas_separate_sao10k_ids_are_untouched() -> None:
    retired = provider_lifecycle.provider_model_retired
    after = _CUTOFF + timedelta(days=1)
    assert not retired("novita", "sao10k/l31-70b-euryale-v2.2", "sao10k/l31-70b-euryale-v2.2", at=after)
    assert not retired("novita", "sao10k/l3-8b-lunaris", "sao10k/l3-8b-lunaris", at=after)


def test_other_deepinfra_routes_do_not_retire_at_this_cutover() -> None:
    retired = provider_lifecycle.provider_model_retired
    others = [
        endpoint for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == "deepinfra" and endpoint.model_id not in _RETIRED_IDS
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
