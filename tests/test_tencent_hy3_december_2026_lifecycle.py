from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# Tencent Cloud's TokenHub notice (received 2026-11-30) decommissions Hy3
# (model parameter hy3) from 00:00:00 Beijing Time (UTC+8) on December 30,
# 2026, i.e. 2026-12-29 16:00 UTC, and recommends Hy4 flash (hy4-flash).
_CUTOFF = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)
_MODEL = "tencent/hy3"
_NATIVE = "hy3"
_REPLACEMENT = "tencent/hy4-flash"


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


def test_cutoff_is_midnight_beijing_time_on_december_30() -> None:
    beijing = timezone(timedelta(hours=8))
    assert provider_lifecycle.TENCENT_HY3_RETIREMENT_AT == datetime(2026, 12, 30, 0, 0, tzinfo=beijing)
    assert provider_lifecycle.TENCENT_HY3_RETIREMENT_AT == _CUTOFF


def test_entry_is_exact_and_quotes_hy4_flash() -> None:
    entry = _entry()
    assert entry.effective_at == _CUTOFF
    assert entry.model_ids == frozenset({_MODEL})
    assert entry.upstream_ids == frozenset({_NATIVE})
    assert entry.replacement_model_ids == (_REPLACEMENT,)


def test_notice_id_is_its_own_event() -> None:
    # One customer notice per provider cutover; Hy3 must not merge into the
    # earlier hy4-preview notice.
    ids = [entry.notice_id for entry in provider_lifecycle.provider_retirements()]
    assert ids.count(_entry().notice_id) == 1
    assert _entry().notice_id == "tencent:2026-12-29T16:00:00+00:00"


def test_tencent_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("tencent", _MODEL, _NATIVE, at=_CUTOFF - timedelta(minutes=1))
    assert retired("tencent", _MODEL, _NATIVE, at=_CUTOFF)
    assert retired("tencent", _MODEL, _NATIVE, at=_CUTOFF + timedelta(days=30))


def test_hy3_retires_only_tencents_routes() -> None:
    # Clock-independent: the catalog drops Tencent's routes itself once the
    # cutoff has passed, so compare the other hosts on either side of it.
    before = _live_providers(_MODEL, _CUTOFF - timedelta(minutes=1))
    after = _live_providers(_MODEL, _CUTOFF + timedelta(days=1))
    assert "tencent" not in after
    assert after == before - {"tencent"}
    # Other hosts serve the same weights and keep serving them.
    assert after


@pytest.mark.parametrize("provider", ["novita", "siliconflow", "gmi", "atlas-cloud"])
def test_other_hosts_hy3_ids_are_not_matched(provider: str) -> None:
    # Their native ids differ from TokenHub's bare "hy3", and the entry is
    # scoped to provider "tencent" regardless.
    for native in ("hy3", "tencent/hy3", "tencent/Hy3"):
        assert not provider_lifecycle.provider_model_retired(
            provider, _MODEL, native, at=_CUTOFF + timedelta(days=1),
        )


def test_hy4_flash_replacement_stays_routable() -> None:
    assert _live_providers(_REPLACEMENT, _CUTOFF + timedelta(days=1))
