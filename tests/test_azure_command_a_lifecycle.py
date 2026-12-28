from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.providers import azure
from tests.fixture_routes import drop_routes
from trusted_router import catalog, provider_lifecycle
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.config import Settings
from trusted_router.model_aliases import canonical_router_model_id
from trusted_router.routing import chat_route_endpoint_candidates

# Microsoft's 2026-12-08 notice retires Foundry's Cohere-command-a on 2027-02-15
# (date only, so 00:00 UTC). From 2026-12-15 it is deprecated but still served.
_CUTOFF = datetime(2027, 2, 15, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_DEPRECATED = datetime(2026, 12, 15, 1, tzinfo=UTC)
_MODEL, _NATIVE = "cohere/command-a", "cohere-command-a"


def _pin(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    monkeypatch.setenv(provider_lifecycle.LIFECYCLE_CLOCK_OVERRIDE_ENV, at.strftime("%Y-%m-%dT%H:%M:%SZ"))


def test_entry_is_exact_and_quotes_no_replacement() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "azure" and entry.effective_at == _CUTOFF
    ]
    assert provider_lifecycle.AZURE_COMMAND_A_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {_MODEL}
    assert entry.upstream_ids == {"Cohere-command-a", _NATIVE}
    assert entry.replacement_model_ids == ()


def test_only_azures_command_a_retires_at_the_cutoff() -> None:
    retired = provider_lifecycle.provider_model_retired
    for native in ("Cohere-command-a", _NATIVE):
        for at in (_DEPRECATED, _BEFORE):
            assert not retired("azure", _MODEL, native, at=at)
        assert retired("azure", _MODEL, native, at=_CUTOFF)
        # The provider's own id retires too, whatever TR model id carries it.
        assert retired("azure", "fixture/other-id", native, at=_CUTOFF)
        assert not retired("cohere", _MODEL, native, at=_CUTOFF)
    # Command A's siblings are separate models; none of them is named. Command A
    # Plus has its own, earlier date.
    for variant in ("command-a-03-2025", "command-a-vision", "command-a-reasoning", "command-a-translate"):
        assert not retired("azure", f"cohere/{variant}", f"cohere-{variant}", at=_CUTOFF)
    assert not retired(
        "azure", "cohere/command-a-plus-05-2026", "Cohere-command-a-plus-05-2026",
        at=provider_lifecycle.AZURE_COMMAND_A_PLUS_RETIREMENT_AT - timedelta(seconds=1),
    )


@pytest.mark.parametrize(("at", "served"), [
    (_DEPRECATED, {"Credits", "BYOK"}), (_BEFORE, {"Credits", "BYOK"}), (_CUTOFF, set()),
])
def test_both_routes_stop_at_the_cutoff_and_nothing_stands_in(
    at: datetime, served: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pinned: the committed routes go once the cutoff passes or the refresh delists them.
    drop_routes(monkeypatch, _MODEL)
    monkeypatch.setitem(catalog.MODELS, _MODEL, Model(
        id=_MODEL, name="Command A", provider="azure", context_length=0, upstream_id=_NATIVE,
        supports_chat=True, supports_messages=False,
    ))
    for usage_type, suffix in (("Credits", "prepaid"), ("BYOK", "byok")):
        endpoint_id = f"{_MODEL}@azure/{suffix}"
        monkeypatch.setitem(catalog.MODEL_ENDPOINTS, endpoint_id, ModelEndpoint(
            id=endpoint_id, model_id=_MODEL, provider="azure", usage_type=usage_type, upstream_id=_NATIVE,
        ))
    _pin(monkeypatch, at)
    assert {endpoint.usage_type for endpoint in catalog.endpoints_for_model(_MODEL)} == served
    assert canonical_router_model_id(_MODEL) == _MODEL
    if not served:
        with pytest.raises(HTTPException) as refused:
            chat_route_endpoint_candidates({"model": _MODEL}, Settings(environment="test"))
        assert refused.value.status_code == 400
        assert refused.value.detail["error"]["type"] == "model_not_supported"


@pytest.mark.parametrize(("at", "routable"), [(_DEPRECATED, True), (_BEFORE, True), (_CUTOFF, False)])
def test_hourly_refresh_keeps_it_until_the_cutoff_then_turns_it_off(
    at: datetime, routable: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # The refresh reads Microsoft's price meters, not Foundry's lifecycle
    # status, so "deprecated" alone changes nothing; nor do meters that outlive
    # the model keep it on.
    _pin(monkeypatch, at)
    others = [f"fixture/model-{n}" for n in range(9)]
    path = tmp_path / "azure.json"
    path.write_text(json.dumps({"models": [
        {"id": model_id, "upstream_id": model_id, "azure_model_version": "1", "routable": True}
        for model_id in (_MODEL, *others)
    ]}), encoding="utf-8")
    monkeypatch.setattr(azure, "MANIFEST_PATH", path)
    prices = azure.parse_retail_prices([
        {"productName": "Cohere Models", "skuName": f"Command A {kind} Glbl",
         "meterName": f"Command A {kind} Glbl Tokens", "retailPrice": rate, "unitOfMeasure": "1K"}
        for kind, rate in (("Inp", 0.0025), ("Outp", 0.01))
    ], model_versions={_MODEL: "1"})
    assert (_MODEL in prices) is routable
    azure.write_provider_manifest(ProviderPricingResult(
        slug="azure", prices={**prices, **{model_id: ModelPrice(1, 2) for model_id in others}},
        source="api", fetched_url=azure.URL,
    ))
    rows = {row["id"]: row for row in json.loads(path.read_text(encoding="utf-8"))["models"]}
    # The row stays in the manifest either way; after the cutoff it is unpriced and off.
    assert rows.keys() == {_MODEL, *others}
    assert (rows[_MODEL].get("routable") is not False) is routable
    assert all(rows[model_id]["routable"] is True for model_id in others)
