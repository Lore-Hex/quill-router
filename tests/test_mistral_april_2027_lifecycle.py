from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from scripts.pricing import transcription as transcription_pricing
from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS
from trusted_router.transcription import TRANSCRIPTION_MODELS

# Mistral's deprecated-models table (https://docs.mistral.ai/models) deprecates
# Mistral Large 3 (mistral-large-2512) and Voxtral Mini Transcribe 2
# (voxtral-mini-2602) on Oct 31, 2026 and retires both on Apr 30, 2027. The
# page gives a date only, so the cutover is 00:00 UTC.
_CUTOFF = datetime(2027, 4, 30, 0, 0, tzinfo=UTC)
_LARGE_3 = ("mistralai/mistral-large-2512", "mistral-large-2512")
_TRANSCRIBE_2 = ("mistralai/voxtral-mini-2602", "voxtral-mini-2602")
_LARGE_3_REPLACEMENT = "mistralai/mistral-large-4"


def _entry_for(model_id: str) -> provider_lifecycle._Retirement:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "mistral" and model_id in entry.model_ids
    ]
    return entry


def _live_providers(model_id: str, at: datetime) -> set[str]:
    return {
        endpoint.provider for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.model_id == model_id
        and not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at,
        )
    }


def test_cutoffs_are_midnight_utc_on_april_30_2027() -> None:
    assert provider_lifecycle.MISTRAL_LARGE_2512_RETIREMENT_AT == _CUTOFF
    assert provider_lifecycle.MISTRAL_VOXTRAL_MINI_2602_RETIREMENT_AT == _CUTOFF


def test_transcription_pricing_guard_agrees_with_the_lifecycle_entry() -> None:
    # The pricing refresh keeps Voxtral Mini Transcribe 2's committed tariff
    # only until this date; the two must not drift apart.
    assert transcription_pricing.MISTRAL_VOXTRAL_MINI_2602_RETIRES_ON == _CUTOFF.date()


def test_large_3_entry_is_exact_and_quotes_mistral_large_4() -> None:
    entry = _entry_for(_LARGE_3[0])
    assert entry.effective_at == _CUTOFF
    assert entry.model_ids == frozenset({_LARGE_3[0]})
    assert entry.upstream_ids == frozenset({_LARGE_3[1]})
    assert entry.replacement_model_ids == (_LARGE_3_REPLACEMENT,)


def test_transcribe_2_entry_is_exact_without_a_replacement() -> None:
    entry = _entry_for(_TRANSCRIBE_2[0])
    assert entry.effective_at == _CUTOFF
    assert entry.model_ids == frozenset({_TRANSCRIBE_2[0]})
    assert entry.upstream_ids == frozenset({_TRANSCRIBE_2[1]})
    # Mistral names Voxtral Mini Transcribe 3, which TrustedRouter does not list.
    assert entry.replacement_model_ids == ()


@pytest.mark.parametrize("model", [_LARGE_3, _TRANSCRIBE_2], ids=lambda model: model[0])
def test_mistral_route_serves_before_the_cutoff_and_retires_at_it(model: tuple[str, str]) -> None:
    model_id, native_id = model
    retired = provider_lifecycle.provider_model_retired
    assert not retired("mistral", model_id, native_id, at=_CUTOFF - timedelta(minutes=1))
    assert retired("mistral", model_id, native_id, at=_CUTOFF)
    assert retired("mistral", model_id, native_id, at=_CUTOFF + timedelta(days=30))


def test_large_3_retires_only_mistrals_routes() -> None:
    # Clock-independent: the catalog drops Mistral's routes itself once the
    # cutoff has passed, so compare the other hosts on either side of it.
    before = _live_providers(_LARGE_3[0], _CUTOFF - timedelta(minutes=1))
    after = _live_providers(_LARGE_3[0], _CUTOFF + timedelta(days=1))
    assert "mistral" not in after
    assert after == before - {"mistral"}
    # Amazon Bedrock hosts the same weights and keeps serving them.
    assert "amazon-bedrock" in after


def test_transcribe_2_has_no_other_host() -> None:
    # TRANSCRIPTION_MODELS is not lifecycle-filtered, so this holds on any clock.
    (spec,) = [spec for spec in TRANSCRIPTION_MODELS.values() if spec.id == _TRANSCRIBE_2[0]]
    assert (spec.provider, spec.upstream_id) == ("mistral", _TRANSCRIBE_2[1])
    assert provider_lifecycle.provider_model_retired(
        spec.provider, spec.id, spec.upstream_id, at=_CUTOFF,
    )


def test_large_4_replacement_stays_routable_on_mistral() -> None:
    assert "mistral" in _live_providers(_LARGE_3_REPLACEMENT, _CUTOFF + timedelta(days=1))
