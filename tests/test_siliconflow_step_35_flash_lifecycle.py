from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.pinned_manifests import serve_manifest_rows
from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# SiliconFlow withdrew Step 3.5 Flash without a notice to TR: from 2026-11-29
# 04:24 UTC api.siliconflow.com refused it with upstream code 30003 "Model
# disabled" while no other SiliconFlow route alerted. Its China-platform release
# notes (entry 2026.11.03) list the model as taken offline on 2026-11-16.
_CUTOFF = datetime(2026, 11, 29, 4, 24, tzinfo=UTC)
_MODEL_ID = "stepfun-ai/step-3.5-flash"
_NATIVE_ID = "stepfun-ai/Step-3.5-Flash"


def _live_providers(model_id: str, at: datetime) -> set[str]:
    return {
        endpoint.provider for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.model_id == model_id
        and not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at,
        )
    }


def test_cutoff_is_the_first_refusal() -> None:
    assert provider_lifecycle.SILICONFLOW_STEP_35_FLASH_RETIREMENT_AT == _CUTOFF


def test_entry_is_exact_without_a_replacement() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "siliconflow" and _MODEL_ID in entry.model_ids
    ]
    assert entry.effective_at == _CUTOFF
    assert entry.model_ids == frozenset({_MODEL_ID})
    assert entry.upstream_ids == frozenset({_NATIVE_ID})
    # SiliconFlow names no replacement, so none is quoted or substituted.
    assert entry.replacement_model_ids == ()
    assert entry.notice_id == f"siliconflow:{_CUTOFF.isoformat()}"


def test_siliconflow_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("siliconflow", _MODEL_ID, _NATIVE_ID, at=_CUTOFF - timedelta(minutes=1))
    assert retired("siliconflow", _MODEL_ID, _NATIVE_ID, at=_CUTOFF)
    assert retired("siliconflow", _MODEL_ID, _NATIVE_ID, at=_CUTOFF + timedelta(days=30))


def test_only_siliconflows_route_retires(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Clock-independent: the catalog drops SiliconFlow's routes itself once the
    # cutoff has passed, so compare the other hosts on either side of it.
    # Featherless served it at the November cutoff. Its December delisting
    # is independent of SiliconFlow's retirement.
    serve_manifest_rows(monkeypatch, tmp_path, "featherless", [{
        "id": _MODEL_ID, "upstream_id": _NATIVE_ID, "model_type": "chat",
        "endpoints": ["chat/completions"], "input_modalities": ["text"], "output_modalities": ["text"],
        "context_length": 262144, "input_token_price_per_m": 100000, "output_token_price_per_m": 300000,
        "routable": True, "status": 1,
    }])
    before = _live_providers(_MODEL_ID, _CUTOFF - timedelta(minutes=1))
    after = _live_providers(_MODEL_ID, _CUTOFF + timedelta(days=1))
    assert "siliconflow" not in after
    assert after == before - {"siliconflow"}
    assert "featherless" in after


def test_stepfuns_own_step_35_flash_routes_are_unaffected() -> None:
    after = _CUTOFF + timedelta(days=1)
    assert "stepfun" in _live_providers("stepfun/step-3.5-flash", after)
    assert "stepfun" in _live_providers("stepfun/step-3.5-flash-2603", after)


def test_other_siliconflow_routes_keep_serving() -> None:
    retired = provider_lifecycle.provider_model_retired
    others = [
        endpoint for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == "siliconflow" and endpoint.model_id != _MODEL_ID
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
