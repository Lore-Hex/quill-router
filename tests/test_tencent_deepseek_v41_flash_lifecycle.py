from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS, MODELS

# Tencent Cloud's TokenHub notice (received 2026-12-21) decommissions
# DeepSeek-V4.1-Flash-1017 and DeepSeek-V4.1-Flash from 00:00:00 Beijing Time
# (UTC+8) on January 22, 2027, i.e. 2027-01-21 16:00 UTC, and names
# DeepSeek-V4.1-Flash-1214 as the latest DeepSeek model.
_CUTOFF = datetime(2027, 1, 21, 16, 0, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODEL = "deepseek/deepseek-v4.1-flash"
_NATIVE = "deepseek-v4.1-flash"
_REPLACEMENT = "deepseek/deepseek-v4.1-flash-1214"


def _entry() -> provider_lifecycle._Retirement:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "tencent" and _MODEL in entry.model_ids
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


def test_cutoff_is_midnight_beijing_time_on_january_22() -> None:
    beijing = timezone(timedelta(hours=8))
    assert provider_lifecycle.TENCENT_DEEPSEEK_V41_FLASH_RETIREMENT_AT == datetime(
        2027, 1, 22, 0, 0, tzinfo=beijing,
    )
    assert provider_lifecycle.TENCENT_DEEPSEEK_V41_FLASH_RETIREMENT_AT == _CUTOFF


def test_entry_is_exact_and_quotes_flash_1214() -> None:
    entry = _entry()
    assert entry.effective_at == _CUTOFF
    assert entry.model_ids == frozenset({_MODEL})
    assert entry.upstream_ids == frozenset({_NATIVE})
    assert entry.replacement_model_ids == (_REPLACEMENT,)
    assert _REPLACEMENT in MODELS


def test_notice_id_is_its_own_event() -> None:
    ids = [entry.notice_id for entry in provider_lifecycle.provider_retirements()]
    assert ids.count(_entry().notice_id) == 1
    assert _entry().notice_id == "tencent:2027-01-21T16:00:00+00:00"


def test_tencent_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("tencent", _MODEL, _NATIVE, at=_BEFORE)
    assert retired("tencent", _MODEL, _NATIVE, at=_CUTOFF)
    assert retired("tencent", _MODEL, _NATIVE, at=_CUTOFF + timedelta(days=30))
    # Upstream id alone retires too, whatever TR model id carries it.
    assert retired("tencent", "fixture/other-id", _NATIVE, at=_CUTOFF)


def test_only_tencents_routes_retire() -> None:
    # Clock-independent: compare the other hosts on either side of the cutoff.
    before = _live_providers(_MODEL, _BEFORE)
    after = _live_providers(_MODEL, _CUTOFF)
    assert "tencent" not in after
    assert after == before - {"tencent"}
    assert after


@pytest.mark.parametrize("provider", ["deepinfra", "together", "novita", "wafer", "tinfoil"])
def test_other_hosts_deepseek_flash_routes_are_not_matched(provider: str) -> None:
    for model_id, native in (
        (_MODEL, _NATIVE),
        (_MODEL, "deepseek-ai/DeepSeek-V4.1-Flash"),
        ("deepseek/deepseek-v4.1-flash-1017", "deepseek-v4.1-flash-1017"),
    ):
        assert provider_lifecycle.provider_model_retired(
            provider, model_id, native, at=_CUTOFF,
        ) == provider_lifecycle.provider_model_retired(
            provider, model_id, native, at=_BEFORE,
        )


def test_replacement_and_other_tencent_models_stay() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("tencent", _REPLACEMENT, "deepseek-v4.1-flash-1214", at=_CUTOFF)
    assert not retired("tencent", "tencent/hy4", "hy4", at=_CUTOFF)
    assert _live_providers(_REPLACEMENT, _CUTOFF + timedelta(days=1))
