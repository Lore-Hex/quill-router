from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# Atlas Cloud's notice (received 2026-12-03) retires Hunyuan 4 Preview
# (tencent/hy4-preview) on Atlas Cloud on December 6 at 16:00 UTC, after which
# the id no longer accepts requests, and names tencent/hy4 as the replacement.
_CUTOFF = datetime(2026, 12, 6, 16, 0, tzinfo=UTC)
_PROVIDER = "atlas-cloud"
_MODEL = "tencent/hy4-preview"
_NATIVE = "tencent/hy4-preview"
_REPLACEMENT = "tencent/hy4"


def _entry() -> provider_lifecycle._Retirement:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == _PROVIDER and _MODEL in entry.model_ids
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


def test_cutoff_is_16_utc_on_december_6() -> None:
    assert provider_lifecycle.ATLAS_HY4_PREVIEW_RETIREMENT_AT == _CUTOFF


def test_entry_is_exact_and_quotes_hy4() -> None:
    entry = _entry()
    assert entry.effective_at == _CUTOFF
    assert entry.model_ids == frozenset({_MODEL})
    assert entry.upstream_ids == frozenset({_NATIVE})
    assert entry.replacement_model_ids == (_REPLACEMENT,)


def test_notice_id_is_its_own_event() -> None:
    # Tencent's own hy4-preview cutover is the same instant; customers routed
    # through Atlas still get Atlas's notice, keyed by provider.
    ids = [entry.notice_id for entry in provider_lifecycle.provider_retirements()]
    assert ids.count(_entry().notice_id) == 1
    assert _entry().notice_id == "atlas-cloud:2026-12-06T16:00:00+00:00"


def test_atlas_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired(_PROVIDER, _MODEL, _NATIVE, at=_CUTOFF - timedelta(minutes=1))
    assert retired(_PROVIDER, _MODEL, _NATIVE, at=_CUTOFF)
    assert retired(_PROVIDER, _MODEL, _NATIVE, at=_CUTOFF + timedelta(days=30))


def test_hy4_preview_retires_only_atlas_and_tencent_routes() -> None:
    # Clock-independent: the catalog drops retired routes itself once the
    # cutoff has passed, so compare the other hosts on either side of it.
    # Tencent's TokenHub route retires at the same instant on its own notice.
    before = _live_providers(_MODEL, _CUTOFF - timedelta(minutes=1))
    after = _live_providers(_MODEL, _CUTOFF + timedelta(days=1))
    assert _PROVIDER not in after
    assert after == before - {_PROVIDER, "tencent"}
    # SiliconFlow, GMI and io.net announced no change and keep serving.
    assert after


@pytest.mark.parametrize("provider", ["siliconflow", "gmi", "io-net"])
def test_other_hosts_hy4_preview_routes_are_not_matched(provider: str) -> None:
    for native in ("tencent/hy4-preview", "tencent/Hy4-preview"):
        assert not provider_lifecycle.provider_model_retired(
            provider, _MODEL, native, at=_CUTOFF + timedelta(days=1),
        )


def test_atlas_hy4_route_is_untouched() -> None:
    assert not provider_lifecycle.provider_model_retired(
        _PROVIDER, _REPLACEMENT, _REPLACEMENT, at=_CUTOFF + timedelta(days=1),
    )
    assert _PROVIDER in _live_providers(_REPLACEMENT, _CUTOFF + timedelta(days=1))
