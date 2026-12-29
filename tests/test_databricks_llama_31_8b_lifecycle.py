from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# Databricks' 2026-12-29 notice retires "Llama-3-8b" on 2027-01-31 (date only).
# It went to workspaces that use the model; the only Llama 8B we call there is
# Llama 3.1 8B. gpt-oss-20b is a different model: TR only quotes it.
_CUTOFF = datetime(2027, 1, 31, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODEL = "meta-llama/llama-3.1-8b-instruct"
_NATIVE = "databricks-meta-llama-3-1-8b-instruct"
_SUCCESSOR = "openai/gpt-oss-20b"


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
        if entry.provider == "databricks" and entry.effective_at == _CUTOFF
    ]
    assert provider_lifecycle.DATABRICKS_LLAMA_31_8B_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {_MODEL}
    assert entry.upstream_ids == {_NATIVE}
    assert entry.replacement_model_ids == (_SUCCESSOR,)


def test_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("databricks", _MODEL, _NATIVE, at=_BEFORE)
    assert retired("databricks", _MODEL, _NATIVE, at=_CUTOFF)
    # The provider's own id retires too, whatever TR model id carries it.
    assert retired("databricks", "fixture/other-id", _NATIVE, at=_CUTOFF)


def test_the_successor_and_the_larger_llama_stay() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("databricks", _SUCCESSOR, "databricks-gpt-oss-20b", at=_CUTOFF)
    assert not retired(
        "databricks", "meta-llama/llama-3.3-70b-instruct",
        "databricks-meta-llama-3-3-70b-instruct", at=_CUTOFF,
    )


def test_only_the_named_databricks_route_retires() -> None:
    # Clock-independent: the catalog may already have dropped the row.
    named = {("databricks", _MODEL)}
    newly_retired = {
        route for route in _live_routes(_BEFORE) - _live_routes(_CUTOFF)
        if route[0] == "databricks" or route[1] == _MODEL
    }
    assert newly_retired <= named
    assert not _live_routes(_CUTOFF) & named
