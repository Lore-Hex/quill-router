from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from scripts.pricing.providers import tinfoil
from tests.fixture_routes import drop_routes
from trusted_router import catalog, provider_lifecycle
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.model_aliases import canonical_router_model_id

# Tinfoil's 2026-12-08 notice deprecates nomic-embed-text on 2026-12-15 (date
# only, so 00:00 UTC). Its suggested successor is a different embedding model,
# whose vectors cannot be compared with stored ones.
_CUTOFF = datetime(2026, 12, 15, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODEL, _NATIVE = "nomic-ai/nomic-embed-text", "nomic-embed-text"


def _pin(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    monkeypatch.setenv(provider_lifecycle.LIFECYCLE_CLOCK_OVERRIDE_ENV, at.strftime("%Y-%m-%dT%H:%M:%SZ"))


def test_entry_is_exact_and_quotes_no_replacement() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "tinfoil" and entry.effective_at == _CUTOFF
    ]
    assert provider_lifecycle.TINFOIL_NOMIC_EMBED_TEXT_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {_MODEL}
    assert entry.upstream_ids == {_NATIVE}
    assert entry.replacement_model_ids == ()


def test_only_tinfoils_route_retires_at_the_cutoff() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("tinfoil", _MODEL, _NATIVE, at=_BEFORE)
    assert retired("tinfoil", _MODEL, _NATIVE, at=_CUTOFF)
    # The provider's own id retires too, whatever TR model id carries it.
    assert retired("tinfoil", "fixture/other-id", _NATIVE, at=_CUTOFF)
    # The notice does not cover Maple's row, which uses the same native id.
    assert not retired("maple", "maple/nomic-embed-text", _NATIVE, at=_CUTOFF)


@pytest.mark.parametrize(("at", "served"), [(_BEFORE, {"Credits", "BYOK"}), (_CUTOFF, set())])
def test_both_routes_stop_at_the_cutoff_and_nothing_stands_in(
    at: datetime, served: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pinned: the committed routes go once the cutoff passes or the refresh delists them.
    drop_routes(monkeypatch, _MODEL)
    for usage_type, suffix in (("Credits", "prepaid"), ("BYOK", "byok")):
        endpoint_id = f"{_MODEL}@tinfoil/{suffix}"
        monkeypatch.setitem(catalog.MODEL_ENDPOINTS, endpoint_id, ModelEndpoint(
            id=endpoint_id, model_id=_MODEL, provider="tinfoil", usage_type=usage_type, upstream_id=_NATIVE,
        ))
    _pin(monkeypatch, at)
    assert {endpoint.usage_type for endpoint in catalog.endpoints_for_model(_MODEL)} == served
    assert canonical_router_model_id(_MODEL) == _MODEL


@pytest.mark.parametrize(("at", "published"), [(_BEFORE, True), (_CUTOFF, False)])
def test_discovery_drops_it_at_the_cutoff_even_while_listed(
    at: datetime, published: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin(monkeypatch, at)
    # fetch() replaces this module global; monkeypatch puts it back afterwards.
    monkeypatch.setattr(tinfoil, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [
        {"id": _NATIVE, "type": "embedding", "endpoints": ["/v1/embeddings"], "context_window": 8192,
         "pricing": {"inputTokenPricePer1M": 0.016, "outputTokenPricePer1M": 0, "requestPrice": 0}},
    ]})
    assert (_MODEL in tinfoil.fetch().prices) is published
    assert (_MODEL in tinfoil._DISCOVERED_MANIFEST_ROWS) is published
