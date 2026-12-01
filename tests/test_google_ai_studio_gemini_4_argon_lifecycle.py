from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# Google AI Studio's 2026-12-01 notice deprecates gemini-4-argon on 2026-12-15
# (date only, so 00:00 UTC). After that the Gemini API redirects the id to
# gemini-4-carbon and bills Carbon rates. The redirect makes 00:00 UTC the
# cutover. Vertex still lists Argon (retirement October 13, 2027 or later).
_CUTOFF = datetime(2026, 12, 15, tzinfo=UTC)
_PROVIDER = "google-ai-studio"
_MODEL = "google/gemini-4-argon"
_NATIVE = "gemini-4-argon"
_REPLACEMENT = "google/gemini-4-carbon"


def test_cutoff_is_midnight_utc_on_the_notice_date() -> None:
    assert provider_lifecycle.GOOGLE_AI_STUDIO_GEMINI_4_ARGON_RETIREMENT_AT == _CUTOFF


def test_entry_is_exact_and_quotes_the_redirect_target() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == _PROVIDER and _MODEL in entry.model_ids
    ]
    assert entry.effective_at == _CUTOFF
    assert entry.model_ids == frozenset({_MODEL})
    assert entry.upstream_ids == frozenset({_NATIVE})
    assert entry.replacement_model_ids == (_REPLACEMENT,)
    assert entry.notice_id == f"{_PROVIDER}:{_CUTOFF.isoformat()}"


def test_route_serves_before_the_cutover_and_retires_at_it() -> None:
    # One upstream id backs both AI Studio routes (prepaid and BYOK).
    retired = provider_lifecycle.provider_model_retired
    assert not retired(_PROVIDER, _MODEL, _NATIVE, at=_CUTOFF - timedelta(minutes=1))
    assert retired(_PROVIDER, _MODEL, _NATIVE, at=_CUTOFF)
    assert retired(_PROVIDER, _MODEL, _NATIVE, at=_CUTOFF + timedelta(days=30))


def test_replacement_is_a_live_ai_studio_route_after_the_cutover() -> None:
    after = _CUTOFF + timedelta(days=1)
    live = [
        endpoint for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == _PROVIDER and endpoint.model_id == _REPLACEMENT
        and not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=after,
        )
    ]
    assert live


def test_vertex_and_third_party_argon_routes_keep_serving() -> None:
    # The notice covers the Gemini API and AI Studio only. Vertex, Atlas
    # Cloud, GMI and ZRO have announced no change for gemini-4-argon.
    retired = provider_lifecycle.provider_model_retired
    after = _CUTOFF + timedelta(days=1)
    assert not retired("google-vertex", _MODEL, _NATIVE, at=after)
    for provider in ("atlas-cloud", "gmi", "zro"):
        assert not retired(provider, _MODEL, _MODEL, at=after), provider
    for endpoint in MODEL_ENDPOINTS.values():
        if endpoint.model_id == _MODEL and endpoint.provider != _PROVIDER:
            assert not retired(
                endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=after,
            ), endpoint.id


def test_other_ai_studio_routes_do_not_retire_at_this_cutover() -> None:
    retired = provider_lifecycle.provider_model_retired
    others = [
        endpoint for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == _PROVIDER and endpoint.model_id != _MODEL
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
