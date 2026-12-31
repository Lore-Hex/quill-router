"""A request authorized before a route's announced retirement date finishes after it.

The catalog leaves a retired route out when it is built, so a process started
after the date had no endpoint to settle or refund with: the 503 was retried in
vain and the credit reservation stayed open.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.manifest import write_discovered_chat_manifest
from tests.pinned_manifests import serve_manifest_rows
from tests.test_settle_endpoint_missing_here import (
    LYCEUM_ENDPOINT,
    LYCEUM_MODEL,
    LYCEUM_ROW,
    _authorize,
    _terminal,
    _unsettled,
)
from tests.test_settle_held_chat_routes import _freeze_prices
from trusted_router import catalog, catalog_ingest, catalog_registry, provider_lifecycle
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.provider_lifecycle import latest_scheduled_cutover
from trusted_router.stage_d import tariffs
from trusted_router.storage import STORE

ARGS = {"endpoint_id": LYCEUM_ENDPOINT, "model_id": LYCEUM_MODEL}
OTHER_ENDPOINT = f"{LYCEUM_MODEL}@novita/prepaid"

# Prints each route sold, and each kept for settlement, with its price.
_CATALOG = """
import json
from trusted_router import catalog_registry as r
from trusted_router.provider_lifecycle import latest_scheduled_cutover, provider_model_retired
from trusted_router.stage_d import tariffs
end = latest_scheduled_cutover()
kept = {**{key: row[1] for key, row in r.HELD_CHAT_SETTLEMENT_ROUTES.items()}, **r.HELD_PREPAID_SETTLEMENT_ENDPOINTS}
print(json.dumps({
    "sold": {key: [tariffs([each]), provider_model_retired(each.provider, each.model_id, each.upstream_id, at=end)]
             for key, each in r.MODEL_ENDPOINTS.items()},
    "kept": {key: tariffs([each]) for key, each in kept.items()},
}))
"""


def _catalogs(*instants: datetime) -> list[dict[str, Any]]:
    """The catalog that a process started at each instant builds."""
    running = [subprocess.Popen(  # noqa: S603 - this interpreter, a constant script
        [sys.executable, "-c", _CATALOG], stdout=subprocess.PIPE, text=True,
        env={**os.environ, "TR_ENVIRONMENT": "test", "TR_STORAGE_BACKEND": "memory",
             "TR_LIFECYCLE_CLOCK_OVERRIDE": at.strftime("%Y-%m-%dT%H:%M:%SZ")},
    ) for at in instants]
    outputs = [process.communicate()[0] for process in running]
    assert [process.returncode for process in running] == [0] * len(running)
    return [json.loads(output) for output in outputs]


@pytest.mark.live_catalog
def test_every_dated_retirement_keeps_its_price_for_settlement_only() -> None:
    before, after = _catalogs(
        min(each.effective_at for each in provider_lifecycle.provider_retirements()) - timedelta(days=1),
        latest_scheduled_cutover() + timedelta(days=1),
    )
    retiring = {key: price for key, (price, retires) in before["sold"].items() if retires}
    assert len(retiring) > 20
    assert not retiring.keys() & after["sold"].keys()
    assert {key: after["kept"].get(key) for key in retiring} == retiring


def test_only_one_dated_route_is_lost_when_the_refresh_drops_it_from_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No manifest has that one. It needs an archive of its own before its date.

    Not live_catalog: those tests also gate the hourly price refresh, and one
    held row must not stop every price for the sake of a date still to come.
    """
    end = latest_scheduled_cutover()
    snapshot = catalog_registry._ingested_models_and_endpoints(at=datetime.min.replace(tzinfo=UTC))[0]
    retiring = {
        key: each for key, each in catalog.MODEL_ENDPOINTS.items()
        if each.model_id in snapshot
        and provider_lifecycle.provider_model_retired(each.provider, each.model_id, each.upstream_id, at=end)
    }
    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", {})
    monkeypatch.setattr(catalog_registry, "CATALOG_RESOLVED_AT", end)
    monkeypatch.setattr(catalog_registry, "_ingested_models_and_endpoints", lambda **_: ({}, {}))
    catalog_registry._archive_retired_catalog_rows()
    lost = {(each.provider, each.model_id) for key, each in retiring.items()
            if key not in catalog_registry.HELD_CHAT_SETTLEMENT_ROUTES
            or tariffs([catalog_registry.HELD_CHAT_SETTLEMENT_ROUTES[key][1]]) != tariffs([each])}
    known = ("mistral", "mistralai/mistral-large-2512")
    assert lost == ({known} if any((each.provider, each.model_id) == known for each in retiring.values()) else set())


def _retired_routes(directory: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Every route the manifests there can finish after the last retirement, with its price."""
    end = latest_scheduled_cutover()
    with monkeypatch.context() as patch:
        patch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", directory)
        patch.setattr(catalog_ingest, "_REFUSED_UNPRICED_ROWS", set())
        endpoints = catalog_ingest._supplemental_provider_models_and_endpoints(
            at=provider_lifecycle.DEEPSEEK_V4_PRICING_EFFECTIVE_AT - timedelta(days=365), ended_by=end,
        )[1] | catalog_ingest._build_endpoints(catalog_ingest._rerank_models(ended_by=end))
    return {key: tariffs([each]) for key, each in endpoints.items()}


def test_a_delisting_after_the_date_takes_no_route_from_settlement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The refresh marks a retired row delisted within the hour, whatever kind it is."""
    rows = [
        LYCEUM_ROW,
        {**LYCEUM_ROW, "id": "fixture/embed", "upstream_id": "embed", "model_type": "embedding",
         "endpoints": ["embeddings"], "output_token_price_per_m": 0, "cached_input_token_price_per_m": None},
        {**LYCEUM_ROW, "id": "fixture/unreadable", "upstream_id": "unreadable", "context_length": float("inf")},
        {**LYCEUM_ROW, "id": "fixture/malformed", "upstream_id": "malformed", "endpoints": 1},
        {**LYCEUM_ROW, "id": "fixture/unpriced", "upstream_id": "unpriced", "input_token_price_per_m": None},
    ]
    del rows[1]["cached_input_token_price_per_m"]
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", tuple(provider_lifecycle._Retirement(
        provider="deepinfra", model_ids=frozenset({row["id"]}), upstream_ids=frozenset(),
        effective_at=latest_scheduled_cutover(),
    ) for row in rows))
    delisted = {"routable": False, "routable_reason": "delisted-upstream", "missing_since": "2026-12-18"}
    kept = []
    for name, change in {"listed": {}, "delisted": delisted}.items():
        (tmp_path / name).mkdir()
        (tmp_path / name / "deepinfra.json").write_text(json.dumps({"provider": "deepinfra", "models": [
            {**row, **change} for row in (*rows, {**LYCEUM_ROW, "id": "fixture/not-retired"})
        ]}))
        kept.append(_retired_routes(tmp_path / name, monkeypatch))
    assert kept[0] == kept[1]
    assert set(kept[0]) == {
        f"{model}@deepinfra/{usage}" for model in (LYCEUM_MODEL, "fixture/embed") for usage in ("prepaid", "byok")
    }


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("retired", [False, True])
def test_a_refresh_changes_no_price_of_a_retired_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, retired: bool, quoted: bool,
) -> None:
    """Its provider may still list it, at another price or at none that we read."""
    if retired:
        _retire(monkeypatch)
    path = tmp_path / "lyceum.json"
    # Enough others that the guard against mass removals lets one go.
    others = [{**LYCEUM_ROW, "id": f"fixture/{n}", "upstream_id": str(n)} for n in range(20)]
    path.write_text(json.dumps({"provider": "lyceum", "models": [LYCEUM_ROW, *others]}))
    price = ModelPrice(prompt_micro_per_m=5, completion_micro_per_m=6)
    for _ in range(2):  # hourly
        write_discovered_chat_manifest(
            ProviderPricingResult(slug="lyceum", source="api", prices={
                row["id"]: price for row in (others + [LYCEUM_ROW] if quoted else others)}),
            manifest_path=path, source_url="https://example.test",
            # Some providers' rows carry a price of their own.
            discovered_rows={row["id"]: {"id": row["id"], "upstream_id": row["upstream_id"]}
                             | ({"input_token_price_per_m": 7} if quoted else {})
                             for row in (LYCEUM_ROW, *others)},
        )
    row = next(each for each in json.loads(path.read_text())["models"] if each["id"] == LYCEUM_MODEL)
    if not quoted:
        assert (row["routable"], row["routable_reason"]) == (False, "price-unavailable")
    fields = ("input_token_price_per_m", "output_token_price_per_m", "cached_input_token_price_per_m")
    fresh = [5, 6, None] if quoted else [None] * 3
    assert [row.get(key) for key in fields] == ([LYCEUM_ROW.get(key) for key in fields] if retired else fresh)


def test_a_decision_route_keeps_the_price_its_hold_preserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    model = "decisionmodelsio-eu/s1-pro-3"
    provider = "decisionmodelsio-eu"
    raw = json.loads((catalog_ingest._PROVIDER_MODELS_DIR / f"{provider}.json").read_text())
    row = next(each for each in raw["models"] if each["id"] == model)
    sold = {"input_token_price_per_m": 84_000, "output_token_price_per_m": 0}
    row = {key: value for key, value in row.items() if key not in {
        "settlement_prices", "decision_contract_hold", "decision_image_input_price_per_m", "missing_since",
    }} | {"routable": True, "routable_reason": None, **sold}
    held = {**row, "routable": False, "routable_reason": "decision-fixed-questions-unsupported",
            "decision_contract_hold": "decision-fixed-questions-unsupported",
            "input_token_price_per_m": 900_000, "settlement_prices": sold}
    kept = []
    for name, each in {"sold": row, "held": held}.items():
        (tmp_path / name).mkdir()
        (tmp_path / name / f"{provider}.json").write_text(json.dumps({**raw, "models": [each]}))
        kept.append(_retired_routes(tmp_path / name, monkeypatch))
    assert kept[0] == kept[1] and set(kept[0]) == {f"{model}@{provider}/prepaid"}


@pytest.mark.parametrize(("change", "price"), [
    ({}, 1), ({"routable": False, "routable_reason": "delisted-upstream"}, 1),
    ({"routable": False, "routable_reason": "delisted-upstream", "missing_since": "2100-01-01"}, 1),
    ({"routable": False, "routable_reason": "delisted-upstream", "missing_since": "2020-01-01"}, 2),
    ({"routable": False, "routable_reason": "price-unavailable"}, 1),
    ({"routable": False, "routable_reason": "provider-canary-failed"}, 2),
])
def test_the_price_kept_is_of_the_source_that_sold_the_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: dict[str, Any], price: int,
) -> None:
    """The snapshot, when the manifest's own row had stopped selling before the date."""
    _serve(monkeypatch, tmp_path)
    manifest, snapshot = _priced(1), _priced(2)
    _retire(monkeypatch)

    def manifests(*, ended_held: bool, ended_by: datetime, **_: Any) -> Any:
        row = catalog_ingest._as_before_retirement(
            "lyceum", {**LYCEUM_ROW, **change}, ended_by=ended_by, held=ended_held)
        return manifest if row else ({}, {})

    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", {})
    monkeypatch.setattr(catalog_registry, "_supplemental_provider_models_and_endpoints", manifests)
    monkeypatch.setattr(catalog_registry, "_ingested_models_and_endpoints", lambda **_: snapshot)
    catalog_registry._archive_retired_catalog_rows()
    kept = catalog_registry.HELD_CHAT_SETTLEMENT_ROUTES[LYCEUM_ENDPOINT][1]
    assert kept.prompt_price_microdollars_per_million_tokens == price


def _priced(rate: int) -> tuple[dict[str, Model], dict[str, ModelEndpoint]]:
    model = catalog.MODELS[LYCEUM_MODEL]
    endpoint = catalog.MODEL_ENDPOINTS[LYCEUM_ENDPOINT]
    return {LYCEUM_MODEL: model}, {
        LYCEUM_ENDPOINT: replace(endpoint, prompt_price_microdollars_per_million_tokens=rate)}


@pytest.mark.parametrize("fails", [
    "_supplemental_provider_models_and_endpoints", "_ingested_models_and_endpoints", "_rerank_models",
])
def test_a_row_that_no_reader_can_read_never_stops_a_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fails: str,
) -> None:
    def broken(**_: Any) -> Any:
        raise ValueError("NaN")

    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", {})
    monkeypatch.setattr(catalog_registry, "CATALOG_RESOLVED_AT", latest_scheduled_cutover())
    monkeypatch.setattr(catalog_registry, fails, broken)
    catalog_registry._archive_retired_catalog_rows()
    assert catalog_registry.HELD_CHAT_SETTLEMENT_ROUTES  # what the other readers found
    assert {record.message for record in caplog.records} == {"catalog.retired_routes_not_archived"}


@pytest.mark.parametrize("listed", [False, True])
def test_an_alias_of_a_retired_route_lets_no_replacement_in(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, listed: bool,
) -> None:
    from trusted_router.routes.internal import gateway

    _serve(monkeypatch, tmp_path)
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    stored = STORE.get_gateway_authorization(prior["authorization_id"])
    assert stored is not None
    # Its retirement names moonshotai/Kimi-K2.6, the ID that this one lists.
    gone = "moonshotai/kimi-k2.6@nebius/prepaid"
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (provider_lifecycle._Retirement(
        provider="nebius", model_ids=frozenset({"moonshotai/Kimi-K2.6"}), upstream_ids=frozenset(),
        effective_at=catalog_registry.CATALOG_RESOLVED_AT - timedelta(seconds=1),
    ),))
    monkeypatch.setattr(stored, "candidate_endpoint_ids", [gone])
    if listed:  # by a process that started before the date
        monkeypatch.setitem(catalog.MODEL_ENDPOINTS, gone, replace(
            catalog.MODEL_ENDPOINTS[LYCEUM_ENDPOINT], id=gone, model_id="moonshotai/kimi-k2.6",
            provider="nebius", upstream_id="unnamed"))
    else:
        monkeypatch.delitem(catalog.MODEL_ENDPOINTS, gone, raising=False)
    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", {})
    offered = [(catalog.MODELS[LYCEUM_MODEL], catalog.MODEL_ENDPOINTS[LYCEUM_ENDPOINT])]
    with pytest.raises(HTTPException) as refused:
        gateway._authorization_endpoint_candidates(stored, offered)
    assert refused.value.status_code == 409


def _serve(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    serve_manifest_rows(monkeypatch, directory, "lyceum", [LYCEUM_ROW])


def _retire(monkeypatch: pytest.MonkeyPatch, provider: str = "lyceum") -> None:
    retirement = provider_lifecycle._Retirement(
        provider=provider, model_ids=frozenset({LYCEUM_MODEL}), upstream_ids=frozenset({LYCEUM_MODEL}),
        effective_at=catalog_registry.CATALOG_RESOLVED_AT - timedelta(seconds=1),
    )
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (*provider_lifecycle._RETIREMENTS, retirement))


def _restart(monkeypatch: pytest.MonkeyPatch, directory: Path, **changes: Any) -> None:
    """What a process started after the retirement has, by the registry's own code."""
    manifest = directory / "served_provider_models" / "lyceum.json"
    raw = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**raw, "models": [{**LYCEUM_ROW, **changes}]}))
    # Today's real catalog may keep this route as delisted, which would settle it too.
    monkeypatch.setattr(catalog_registry, "DELISTED_CHAT_SETTLEMENT_ROUTES", {})
    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", {})
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, LYCEUM_ENDPOINT)
    monkeypatch.delitem(catalog.MODELS, LYCEUM_MODEL)
    with monkeypatch.context() as patch:
        patch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", manifest.parent)
        _, sold = catalog_ingest._supplemental_provider_models_and_endpoints(at=catalog_registry.CATALOG_RESOLVED_AT)
        assert LYCEUM_ENDPOINT not in sold
        catalog_registry._archive_retired_catalog_rows()
    assert LYCEUM_ENDPOINT in catalog_registry.HELD_CHAT_SETTLEMENT_ROUTES


def _reserved(raw_key: str) -> int:
    key = STORE.get_key_by_raw(raw_key)
    assert key is not None
    money = STORE.credit_money.get(key.workspace_id)
    return money.reserved_microdollars if money else 0


@pytest.mark.parametrize("path", ["settle", "refund"])
@pytest.mark.parametrize("row", [
    {}, {"routable": False, "routable_reason": "delisted-upstream", "missing_since": "2026-12-18"},
], ids=["still-listed", "delisted-since"])
def test_a_request_finishes_on_a_process_started_after_the_retirement(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    path: str, row: dict[str, Any],
) -> None:
    _serve(monkeypatch, tmp_path)
    reserved = _reserved(inference_key)
    control = _authorize(client, inference_key, "control", model=LYCEUM_MODEL, provider="lyceum")
    expected = _terminal(client, control, **ARGS, path=path).json()["data"]["cost_microdollars"]
    assert (expected > 0) is (path == "settle")
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    _retire(monkeypatch)
    _restart(monkeypatch, tmp_path, **row)

    result = _terminal(client, prior, **ARGS, path=path)
    assert result.status_code == 200, result.text
    assert result.json()["data"]["cost_microdollars"] == expected
    assert _reserved(inference_key) == reserved
    assert not _unsettled(prior)


def test_a_price_changed_since_is_never_charged(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The price frozen at authorization is charged. Without one, a changed price is not."""
    _serve(monkeypatch, tmp_path)
    control = _authorize(client, inference_key, "control", model=LYCEUM_MODEL, provider="lyceum")
    expected = _terminal(client, control, **ARGS).json()["data"]["cost_microdollars"]
    frozen = _authorize(client, inference_key, "frozen", model=LYCEUM_MODEL, provider="lyceum")
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    _freeze_prices(frozen)
    _retire(monkeypatch)
    _restart(monkeypatch, tmp_path, input_token_price_per_m=9_000_000)
    assert _terminal(client, frozen, **ARGS).json()["data"]["cost_microdollars"] == expected
    assert _terminal(client, prior, **ARGS).status_code == 503
    assert _unsettled(prior)
    assert _terminal(client, prior, **ARGS, path="refund").status_code == 200


@pytest.mark.parametrize("restarted", [False, True])
def test_a_replay_never_hands_out_a_retired_route(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, restarted: bool,
) -> None:
    """A process that was already running still lists the route after the date."""
    _serve(monkeypatch, tmp_path)
    key = STORE.get_key_by_raw(inference_key)
    assert key is not None
    payload = {
        "api_key_lookup_hash": key.lookup_hash, "idempotency_key": "replayed", "model": LYCEUM_MODEL,
        "provider": {"only": ["lyceum"], "allow_fallbacks": False},
        "estimated_input_tokens": 1_000, "max_output_tokens": 200,
    }
    first = client.post("/internal/gateway/authorize", json=payload)
    assert first.status_code == 200, first.text
    prior = first.json()["data"]
    _retire(monkeypatch)
    if restarted:
        _restart(monkeypatch, tmp_path)
    replay = client.post("/internal/gateway/authorize", json=payload)
    # With no seller left, a request is refused before its stored authorization is read.
    assert 400 <= replay.status_code < 500, replay.text
    assert LYCEUM_ENDPOINT not in replay.text
    assert _unsettled(prior)
    assert _terminal(client, prior, **ARGS, path="refund").status_code == 200


def test_a_replay_keeps_the_routes_that_have_not_retired(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from trusted_router.routes.internal import gateway

    """Its only route retired, it asks for a new request: settlement takes no other."""
    _serve(monkeypatch, tmp_path / "lyceum")
    serve_manifest_rows(monkeypatch, tmp_path / "novita", "novita", [LYCEUM_ROW])
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    stored = STORE.get_gateway_authorization(prior["authorization_id"])
    assert stored is not None
    monkeypatch.setattr(stored, "candidate_endpoint_ids", [LYCEUM_ENDPOINT, OTHER_ENDPOINT])
    _retire(monkeypatch)
    offered = gateway._authorization_endpoint_candidates(stored, [])
    assert [endpoint.id for _, endpoint in offered] == [OTHER_ENDPOINT]
    monkeypatch.setattr(stored, "candidate_endpoint_ids", [LYCEUM_ENDPOINT])
    # From another region too, where the region is not what took the route away.
    for available in (None, lambda _endpoint: True):
        with pytest.raises(HTTPException) as refused:
            gateway._authorization_endpoint_candidates(stored, offered, available=available)
        assert refused.value.status_code == 409
    # Nor does a retired route that no archive has let a replacement in.
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, LYCEUM_ENDPOINT)
    for table in ("DELISTED_CHAT_SETTLEMENT_ROUTES", "HELD_CHAT_SETTLEMENT_ROUTES"):
        monkeypatch.setattr(catalog_registry, table, {})
    with pytest.raises(HTTPException) as refused:
        gateway._authorization_endpoint_candidates(stored, offered)
    assert refused.value.status_code == 409
