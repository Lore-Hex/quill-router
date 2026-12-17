"""The header's model count renders on every public page, so it must fail soft."""

from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest

from trusted_router import homepage
from trusted_router.routes import catalog


def test_live_model_count_falls_back_to_zero_and_logs_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken() -> object:
        raise RuntimeError("catalog cannot be built")

    monkeypatch.setattr(catalog, "_current_catalog_payload", broken)
    monkeypatch.setattr(homepage, "_model_count_failure_logged", False)
    with caplog.at_level(logging.ERROR, logger="trusted_router.homepage"):
        assert homepage.live_model_count() == 0
        assert homepage.live_model_count() == 0
        assert homepage.public_catalog_claim() == "the model catalog"
    tracebacks = [r for r in caplog.records if "header model count unavailable" in r.getMessage()]
    assert len(tracebacks) == 1, "one traceback per outage, not one per page view"


def test_live_model_count_recovers_and_logs_again_on_the_next_outage(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Payload:
        shapes = [object(), object(), object()]

    monkeypatch.setattr(homepage, "_model_count_failure_logged", True)
    monkeypatch.setattr(catalog, "_current_catalog_payload", lambda: Payload())
    assert homepage.live_model_count() == 3
    assert homepage._model_count_failure_logged is False


@pytest.mark.parametrize(("counts", "claim"), [
    ((699, 699), "600+ models"),
    ((916, 1006), "1,000+ models"),
    ((620, 700), "700+ models"),
    ((700, 799), "700+ models"),
    ((710, 800), "800+ models"),
    ((700, 810), "800+ models"),
    ((799, 880), "800+ models"),
    ((800, 885), "800+ models"),
    ((0, 0), "the model catalog"),
])
def test_catalog_milestone_counts_callable_api_ids_and_preserves_breakdown(monkeypatch, counts, claim):
    monkeypatch.setattr(catalog, "_current_catalog_payload",
                        lambda: SimpleNamespace(callable_counts=counts))
    assert homepage.callable_catalog_counts() == counts
    assert homepage.public_catalog_claim() == claim


def test_catalog_counts_only_callable_rows_once_across_payment_modes():
    rows = (
        {"route_kind": "model", "prepaid_available": True, "byok_available": True},
        {"route_kind": "model", "byok_available": True},
        {"route_kind": "model", "prepaid_available": False},
        {"route_kind": "router", "prepaid_available": True},
    )
    payload = replace(catalog._current_catalog_payload(),
                      shapes=tuple({"trustedrouter": row} for row in rows))
    assert payload.callable_counts == (2, 3)
