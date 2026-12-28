from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS, MODELS

# DeepInfra's 2026-12-28 notice deprecates inclusionAI/Ling-3.2-flash on
# 2027-01-04 at 09:32 UTC and then redirects it to Ling-3.3-flash, which is
# different weights: TR retires the route and only quotes the successor.
_CUTOFF = datetime(2027, 1, 4, 9, 32, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODEL = "inclusionai/ling-3.2-flash"
_NATIVE = "inclusionAI/Ling-3.2-flash"
_SUCCESSOR = "inclusionai/ling-3.3-flash"


def _live_routes(at: datetime) -> set[tuple[str, str]]:
    return {
        (endpoint.provider, endpoint.model_id) for endpoint in MODEL_ENDPOINTS.values()
        if not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at,
        )
    }


def test_entry_is_exact_and_quotes_the_successor() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "deepinfra" and entry.effective_at == _CUTOFF
    ]
    assert provider_lifecycle.DEEPINFRA_LING_32_FLASH_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {_MODEL}
    assert entry.upstream_ids == {_NATIVE}
    assert entry.replacement_model_ids == (_SUCCESSOR,)


def test_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("deepinfra", _MODEL, _NATIVE, at=_BEFORE)
    assert retired("deepinfra", _MODEL, _NATIVE, at=_CUTOFF)
    # The provider's own id retires too, whatever TR model id carries it.
    assert retired("deepinfra", "fixture/other-id", _NATIVE, at=_CUTOFF)


def test_the_successor_route_stays() -> None:
    assert not provider_lifecycle.provider_model_retired(
        "deepinfra", _SUCCESSOR, "inclusionAI/Ling-3.3-flash", at=_CUTOFF,
    )


def test_only_the_named_deepinfra_route_retires() -> None:
    # Clock-independent: the catalog may already have dropped DeepInfra's row.
    named = {("deepinfra", _MODEL)}
    newly_retired = {
        route for route in _live_routes(_BEFORE) - _live_routes(_CUTOFF)
        if route[0] == "deepinfra" or route[1] == _MODEL
    }
    assert newly_retired <= named
    assert not _live_routes(_CUTOFF) & named


@pytest.mark.parametrize("peer", ["moonshotai/kimi-k3", "moonshotai/kimi-k3.1-pro"])
def test_the_comparisons_become_archive_pages(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, peer: str,
) -> None:
    monkeypatch.setenv(provider_lifecycle.LIFECYCLE_CLOCK_OVERRIDE_ENV, _CUTOFF.isoformat())
    monkeypatch.delitem(MODELS, _MODEL, raising=False)
    page = client.get(f"/compare/models/{_MODEL}/vs/{peer}")
    assert page.status_code == 200
    assert "2027-01-04" in page.text and "deepinfra" in page.text
    # Readers who came for Moonshot's Flash model still find it.
    assert "/models/moonshotai/kimi-k3-2-flash" in page.text
