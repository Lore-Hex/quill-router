"""Tinfoil's undated DeepSeek name moved from the 1017 weights to 1214."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from tests.test_provider_precision import _reviewed_endpoint
from trusted_router import provider_lifecycle
from trusted_router.provider_precision import endpoint_precision_metadata

_CUTOFF = datetime(2026, 12, 29, tzinfo=UTC)
_BASE = "deepseek/deepseek-v4.1-flash"
_OLD, _NEW = _BASE + "-1017", _BASE + "-1214"
_NATIVE = "deepseek-v4-1-flash"


def _retired(provider: str, model_id: str, upstream_id: str, at: datetime = _CUTOFF) -> bool:
    return provider_lifecycle.provider_model_retired(provider, model_id, upstream_id, at=at)


def test_1017_retires_at_the_cutoff_and_quotes_1214() -> None:
    assert not _retired("tinfoil", _OLD, _NATIVE, _CUTOFF - timedelta(seconds=1))
    assert _retired("tinfoil", _OLD, _NATIVE)
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "tinfoil" and entry.effective_at == _CUTOFF
    ]
    assert entry.model_ids == {_OLD}
    assert entry.replacement_model_ids == (_NEW,)


@pytest.mark.parametrize(("provider", "model_id", "upstream_id"), [
    # The undated model keeps the native id that 1017 used to share with it.
    ("tinfoil", _BASE, _NATIVE),
    ("tinfoil", _NEW, _NATIVE + "-1214"),
    ("deepinfra", _OLD, "deepseek-ai/DeepSeek-V4.1-Flash-1017"),
])
def test_every_other_route_stays(provider: str, model_id: str, upstream_id: str) -> None:
    assert not _retired(provider, model_id, upstream_id)


def test_both_live_names_report_the_1214_weights() -> None:
    undated = _reviewed_endpoint("tinfoil", _BASE)
    dated = replace(undated, id=f"{_NEW}@tinfoil/prepaid", model_id=_NEW, upstream_id=_NATIVE + "-1214")
    for endpoint in (undated, dated):
        record = endpoint_precision_metadata(endpoint)
        assert record["model_repository"] == "deepseek-ai/DeepSeek-V4.1-Flash-1214"
        assert record["model_revision"] == "1589ebaad349c28fa53ee02584ff0b48c1728522"
