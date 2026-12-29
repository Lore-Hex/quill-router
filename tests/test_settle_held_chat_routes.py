"""A route held after a request was authorized on it still settles and refunds.

The hourly refresh holds a route (a failed canary, an unserved route) while
requests on it are running. The held row keeps its tariff, but the refresh can
also reprice it: a refund charges nothing, and a settlement bills the prices
frozen at authorization, or the row's own where the request's fingerprint of
them shows that they are the ones it was sold at. Any other stays the retryable
503 it was.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from tests.fakes.spanner import _ParamTypes
from tests.fixture_routes import serve_on_fixture_route
from tests.patience import HANG
from tests.pinned_manifests import (
    USE_PINNED_MANIFESTS,
    build_manifest_rows,
    pinned_manifests,
    serve_committed_route,
    serve_manifest_rows,
)
from tests.test_settle_endpoint_missing_here import (
    LYCEUM_ENDPOINT,
    LYCEUM_MODEL,
    LYCEUM_ROW,
    _authorize,
    _billing_state,
    _body,
    _marked,
    _terminal,
    _unsettled,
)
from tests.test_settle_one_commit import INTERNAL, CommitLog, _money, _settle_body
from tests.test_settle_one_commit import MODEL as ONE_COMMIT_MODEL
from tests.test_settle_one_commit import fixed_catalog as fixed_catalog
from tests.test_settle_one_commit import prod_store as prod_store
from tests.test_snapshot_billing import authorize as authorize_stream
from trusted_router import (
    catalog,
    catalog_deployment,
    catalog_ingest,
    catalog_registry,
    pricing,
    provider_contracts,
)
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.catalog_registry import PROVIDERS
from trusted_router.errors import ExpectedHTTPException
from trusted_router.pricing import _flat_tier
from trusted_router.provider_lifecycle import ProviderPrice
from trusted_router.provider_manifest_policy import (
    UNSERVED_ROUTE_HELD_AT_FIELD,
    UNSERVED_ROUTE_HOLD_REASON,
)
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest
from trusted_router.services import settle_outbox_drain
from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
from trusted_router.stage_d import (
    NOT_STREAMING_SNAPSHOT_REASON,
    TARIFF_DIGITS,
    billing_pricing_snapshot,
    canonical_pricing_snapshot,
    endpoint_pricing_document,
    tariffs,
    was_sold_at,
)
from trusted_router.storage import STORE
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

ARGS = {"endpoint_id": LYCEUM_ENDPOINT, "model_id": LYCEUM_MODEL}
# A model no provider has, so no hold or delisting in the real catalog touches it.
SERVED_MODEL = "fixture/served-chat"
CANARY = {"routable_reason": "provider-canary-failed"}
MULTI = {
    "routable_reason": "delisted-upstream", "missing_since": "2026-12-18",
    "endpoints": ["responses", "chat/completions", "completions"],
}
REPRICED = {"input_token_price_per_m": 9_000_000, "output_token_price_per_m": 30_000_000}
HOLDS = [CANARY, MULTI, {"routable_reason": "upstream-revision-unconfirmed", "missing_since": "2026-12-28"}]
HOLD_IDS = ["canary-failed", "multi-endpoint", "revision-unconfirmed"]


def _parse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, provider: str = "lyceum", **changes: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    """What the parser archives for the held row: (delisted, held)."""
    manifest = tmp_path / "served_provider_models" / f"{provider}.json"
    raw = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**raw, "models": [{**LYCEUM_ROW, "routable": False, **changes}]}))
    delisted: dict[str, Any] = {}
    held: dict[str, Any] = {}
    with monkeypatch.context() as patch:
        patch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", manifest.parent)
        models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints(
            delisted=delisted, held=held,
        )
    # Never listed, selectable or offered as BYOK.
    assert not models and not endpoints
    return delisted, held


def _hold(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **changes: Any) -> None:
    delisted, held = _parse(monkeypatch, tmp_path, **changes)
    monkeypatch.setattr(catalog_registry, "DELISTED_CHAT_SETTLEMENT_ROUTES", delisted)
    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", held)
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, LYCEUM_ENDPOINT)


def _hold_endpoint(monkeypatch: pytest.MonkeyPatch, endpoint_id: str) -> None:
    """Move a served endpoint to the held table, repriced."""
    live = catalog.MODEL_ENDPOINTS[endpoint_id]
    monkeypatch.setattr(catalog_registry, "DELISTED_CHAT_SETTLEMENT_ROUTES", {})
    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", {endpoint_id: (
        catalog.MODELS[live.model_id],
        replace(live, prompt_price_microdollars_per_million_tokens=9_000_000, price_tiers=()),
    )})
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, endpoint_id)


def _freeze_prices(authorization: dict[str, Any], endpoint_id: str = LYCEUM_ENDPOINT) -> None:
    """Store the snapshot an eligible stream's authorize stores."""
    stored = STORE.get_gateway_authorization(authorization["authorization_id"])
    assert stored is not None
    stored.pricing_snapshot = canonical_pricing_snapshot(
        endpoint_pricing_document((catalog.MODEL_ENDPOINTS[endpoint_id],))
    )
    stored.candidate_tariffs, stored.stage_d_reason = None, "ok"
    assert billing_pricing_snapshot(stored) is not None


@pytest.mark.parametrize("last_host", [False, True])
@pytest.mark.parametrize("price", [{}, REPRICED], ids=["same-price", "repriced"])
@pytest.mark.parametrize("held", HOLDS, ids=HOLD_IDS)
@pytest.mark.parametrize("path", ["refund", "settle"])
def test_a_held_route_finishes_prior_requests_at_the_frozen_price(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    path: str, held: dict[str, Any], price: dict[str, Any], last_host: bool,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    control = _authorize(client, inference_key, "control", model=LYCEUM_MODEL, provider="lyceum")
    _freeze_prices(control)
    expected = _terminal(client, control, **ARGS, path=path).json()["data"]
    assert (expected["cost_microdollars"] > 0) is (path == "settle")

    key = STORE.get_key_by_raw(inference_key)
    assert key is not None
    money = STORE.credit_money[key.workspace_id]
    reserved, used = money.reserved_microdollars, money.total_usage_microdollars
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    if path == "settle":
        _freeze_prices(prior)
    _hold(monkeypatch, tmp_path, **held, **price)
    if last_host:
        monkeypatch.delitem(catalog.MODELS, LYCEUM_MODEL)

    result = _terminal(client, prior, **ARGS, path=path)
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    for field in ("finalization_outcome", "endpoint_id", "cost_microdollars"):
        assert data[field] == expected[field]
    assert money.reserved_microdollars == reserved
    assert money.total_usage_microdollars == used + expected["cost_microdollars"]
    after = _billing_state(inference_key, prior)
    assert _terminal(client, prior, **ARGS, path=path).json()["data"]["already_settled"]
    assert _billing_state(inference_key, prior) == after


@pytest.mark.parametrize("held", HOLDS, ids=HOLD_IDS)
@pytest.mark.parametrize(("price", "told"), [({}, False), (REPRICED, True)], ids=["untold", "repriced"])
def test_a_settle_whose_price_nobody_can_tell_is_retried_and_changes_nothing(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    caplog: pytest.LogCaptureFixture, held: dict[str, Any], price: dict[str, Any], told: bool,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    stored = STORE.get_gateway_authorization(prior["authorization_id"])
    assert stored is not None and stored.pricing_snapshot is None and stored.candidate_tariffs
    if not told:
        # As a release before the fingerprints wrote it.
        stored.candidate_tariffs = None
    before = _billing_state(inference_key, prior)
    with monkeypatch.context() as newer:
        _hold(newer, tmp_path, **held, **price)
        refused = _terminal(client, prior, **ARGS)
        assert refused.status_code == 503 and refused.headers["Retry-After"] == "1"
        assert len(_marked(caplog)) == 1
        assert _billing_state(inference_key, prior) == before and _unsettled(prior)
    # The revision that still serves the route settles the same authorization.
    assert _terminal(client, prior, **ARGS).status_code == 200


# Tinfoil's row of the revision that its list names no longer, as it is held.
TINFOIL_MODEL = "deepseek/deepseek-v4.1-flash-1017"
TINFOIL_ENDPOINT = f"{TINFOIL_MODEL}@tinfoil/prepaid"
TINFOIL_ROW = {
    "id": TINFOIL_MODEL, "upstream_id": "deepseek-v4-1-flash", "model_type": "chat",
    "endpoints": ["chat/completions", "responses"], "context_length": 1048576,
    "input_token_price_per_m": 600000, "output_token_price_per_m": 1450000,
    "cached_input_token_price_per_m": 10000,
}
UNCONFIRMED = {
    "routable": False, "routable_reason": "upstream-revision-unconfirmed", "missing_since": "2026-12-28",
}


def _hold_tinfoil(patch: pytest.MonkeyPatch, directory: Path, **changes: Any) -> None:
    """The newer release: its manifest holds the row, and its catalog has no such route."""
    manifest = directory / "tinfoil.json"
    raw = json.loads((directory / "served_provider_models" / "tinfoil.json").read_text())
    manifest.write_text(json.dumps({**raw, "models": [{**TINFOIL_ROW, **UNCONFIRMED, **changes}]}))
    held: dict[str, Any] = {}
    with patch.context() as reads:
        reads.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", directory)
        models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints(delisted={}, held=held)
    assert not models and not endpoints and set(held) == {TINFOIL_ENDPOINT}
    patch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", held)
    patch.delitem(catalog.MODEL_ENDPOINTS, TINFOIL_ENDPOINT)


def _sold(client: TestClient, key: str, name: str, **changes: Any) -> dict[str, Any]:
    """A request that froze no prices, as one of a gateway whose boot is not an
    accepted one. Tinfoil's route is one of those that may have served it."""
    prior = _authorize(client, key, name, model=SERVED_MODEL, models=[SERVED_MODEL, TINFOIL_MODEL])
    stored = STORE.get_gateway_authorization(prior["authorization_id"])
    assert stored is not None and stored.pricing_snapshot is None and stored.selected_endpoint_id is None
    assert TINFOIL_ENDPOINT in stored.candidate_endpoint_ids[1:]
    assert len(stored.candidate_tariffs or "") == TARIFF_DIGITS * len(stored.candidate_endpoint_ids)
    stored.stage_d_reason = "boot_not_accepted"
    for field, value in changes.items():
        setattr(stored, field, value)
    return prior


def _freeze_both(prior: dict[str, Any], **changes: Any) -> None:
    """Freeze its prices as a stream's authorize does. Then make ``changes``,
    with which they are not the whole of what it pays."""
    stored = STORE.get_gateway_authorization(prior["authorization_id"])
    assert stored is not None
    stored.pricing_snapshot = canonical_pricing_snapshot(
        endpoint_pricing_document(tuple(catalog.MODEL_ENDPOINTS[each] for each in stored.candidate_endpoint_ids))
    )
    stored.candidate_tariffs, stored.stage_d_reason = None, "ok"
    assert billing_pricing_snapshot(stored) is not None
    for field, value in changes.items():
        setattr(stored, field, value)
    assert billing_pricing_snapshot(stored) is None


def _settle_tinfoil(client: TestClient, prior: dict[str, Any], *, cached: int = 0, **named: Any) -> Any:
    body = _body(prior["authorization_id"], endpoint_id=TINFOIL_ENDPOINT, model_id=TINFOIL_MODEL)
    return client.post(
        "/internal/gateway/settle", json={**body, "cache_read_input_tokens": cached, **named},
    )


@pytest.mark.parametrize("cached", [0, 20_000])
def test_a_request_without_frozen_prices_settles_on_a_held_route_at_the_price_it_was_sold(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cached: int,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "tinfoil", [TINFOIL_ROW])
    serve_on_fixture_route(monkeypatch, SERVED_MODEL, "mistral", author="mistral")
    key = STORE.get_key_by_raw(inference_key)
    assert key is not None
    # A key with a limit holds, too.
    key.limit_microdollars = 100_000_000
    before = _settle_tinfoil(client, _sold(client, inference_key, "before"), cached=cached)
    assert before.status_code == 200, before.text
    prior = _sold(client, inference_key, "prior")
    refunded = _sold(client, inference_key, "refunded")
    _hold_tinfoil(monkeypatch, tmp_path)
    fresh, read = 26_904 - cached, cached
    price = round(fresh * 0.633) + round(read * 0.01055) + round(64 * 1.52975)
    stored = STORE.get_gateway_authorization(prior["authorization_id"])
    assert stored is not None
    money = STORE.credit_money[key.workspace_id]
    held = stored.estimated_microdollars
    assert held > 0
    reserved, used = money.reserved_microdollars, money.total_usage_microdollars
    key_reserved, key_used = key.reserved_microdollars, key.usage_microdollars
    after = _settle_tinfoil(client, prior, cached=cached)
    assert after.status_code == 200, after.text
    for data in (before.json()["data"], after.json()["data"]):
        assert (data["endpoint_id"], data["cost_microdollars"]) == (TINFOIL_ENDPOINT, price)
    assert (money.reserved_microdollars, money.total_usage_microdollars) == (reserved - held, used + price)
    assert (key.reserved_microdollars, key.usage_microdollars) == (key_reserved - held, key_used + price)
    # Once, whatever is sent again.
    booked = _billing_state(inference_key, prior)
    assert _settle_tinfoil(client, prior, cached=cached).json()["data"]["already_settled"]
    assert _billing_state(inference_key, prior) == booked
    assert _terminal(
        client, refunded, endpoint_id=TINFOIL_ENDPOINT, model_id=TINFOIL_MODEL, path="refund",
    ).json()["data"]["cost_microdollars"] == 0


_FEE: dict[str, Any] = {"receipt_fee_basis_points": 1000}


@pytest.mark.parametrize("changes", [
    _FEE, {"additional_cost_reservation_microdollars": 5}, {"stage_d_reason": "boot_not_accepted"},
], ids=["a receipt's fee", "a tool's cost", "no stream's"])
def test_frozen_prices_that_are_not_all_it_pays_still_show_what_the_route_was_sold_at(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, changes: dict[str, Any],
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "tinfoil", [TINFOIL_ROW])
    serve_on_fixture_route(monkeypatch, SERVED_MODEL, "mistral", author="mistral")
    before, prior, repriced = (_sold(client, inference_key, name) for name in ("before", "prior", "repriced"))
    for each in (before, prior, repriced):
        _freeze_both(each, **changes)
    charged = _settle_tinfoil(client, before)
    assert charged.status_code == 200 and charged.json()["data"]["cost_microdollars"] > 0, charged.text
    with monkeypatch.context() as newer:
        _hold_tinfoil(newer, tmp_path)
        after = _settle_tinfoil(client, prior)
    assert after.status_code == 200, after.text
    assert after.json()["data"]["cost_microdollars"] == charged.json()["data"]["cost_microdollars"]
    _hold_tinfoil(monkeypatch, tmp_path, cached_input_token_price_per_m=20000)
    assert _settle_tinfoil(client, repriced).status_code == 503 and _unsettled(repriced)


@pytest.mark.parametrize(("row", "request_", "settle"), [
    # Another price: that of a route listed again since, and held again.
    ({"input_token_price_per_m": 650000}, {}, {}),
    ({"output_token_price_per_m": 1460000}, {}, {}),
    ({"cached_input_token_price_per_m": 20000}, {}, {}),
    # A heartbeat recorded that the other route served.
    ({}, {"selected_endpoint_id": f"{SERVED_MODEL}@mistral/prepaid"}, {}),
    # The route that served is not told: it need not be the request's first.
    ({}, {"endpoint_id": TINFOIL_ENDPOINT, "model_id": TINFOIL_MODEL}, {"selected_endpoint": None}),
], ids=["input", "output", "cached input", "another route's", "unnamed"])
def test_a_price_that_may_not_be_what_the_request_was_sold_at_is_not_charged(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    row: dict[str, Any], request_: dict[str, Any], settle: dict[str, Any],
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "tinfoil", [TINFOIL_ROW])
    serve_on_fixture_route(monkeypatch, SERVED_MODEL, "mistral", author="mistral")
    prior = _sold(client, inference_key, "prior", **request_)
    before = _billing_state(inference_key, prior)
    with monkeypatch.context() as newer:
        _hold_tinfoil(newer, tmp_path, **row)
        refused = _settle_tinfoil(client, prior, **settle)
        assert refused.status_code == 503 and refused.headers["Retry-After"] == "1", refused.text
        assert _billing_state(inference_key, prior) == before and _unsettled(prior)
    # The release that still sells the route settles it.
    assert _settle_tinfoil(client, prior, **settle).status_code == 200


def test_a_price_announced_for_a_day_is_the_one_of_the_requests_own_time(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The new price begins while the request is being authorized: it is held,
    told and settled at the old one, as on a route that is still sold."""
    serve_manifest_rows(monkeypatch, tmp_path, "tinfoil", [TINFOIL_ROW])
    serve_on_fixture_route(monkeypatch, SERVED_MODEL, "mistral", author="mistral")
    announced, begins = catalog.provider_price_microdollars, datetime(2026, 12, 1, tzinfo=UTC)
    gateways = {"now": begins}

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return gateways["now"].astimezone(tz)

    monkeypatch.setattr(gateway, "dt", SimpleNamespace(**{**vars(gateway.dt), "datetime": Clock}))

    def priced(provider: str, model_id: str, *, at: Any = None) -> Any:
        if model_id != TINFOIL_MODEL:
            return announced(provider, model_id, at=at)
        # The day has come by the next look at any clock.
        gateways["now"] = begins
        old = at is not None and (at if isinstance(at, datetime) else datetime.fromisoformat(at)) < begins
        return ProviderPrice(1_000_000, 2_000_000, 500_000) if old else ProviderPrice(3_000_000, 4_000_000, 1_000_000)

    monkeypatch.setattr(catalog, "provider_price_microdollars", priced)
    sold = []
    for name in ("before", "prior"):
        gateways["now"] = begins - timedelta(microseconds=1)
        sold.append(_sold(client, inference_key, name))
        assert gateways["now"] == begins
    before, prior = sold
    charged = _settle_tinfoil(client, before)
    _hold_tinfoil(monkeypatch, tmp_path)
    after = _settle_tinfoil(client, prior)
    for each in (charged, after):
        assert each.status_code == 200, each.text
        assert each.json()["data"]["cost_microdollars"] == round(26_904 * 1.055) + round(64 * 2.11)


def test_a_release_starts_with_the_held_route_and_reads_the_same_fingerprint(tmp_path: Path) -> None:
    """What the other tests put into the held table is there by itself, read
    from the manifest as the process starts, and another process's fingerprint
    of a price is this one's."""
    program = USE_PINNED_MANIFESTS + (
        "import json\n"
        "from trusted_router import catalog_registry as r\n"
        "from trusted_router.stage_d import tariffs\n"
        f"ID = {TINFOIL_ENDPOINT!r}\n"
        "print(json.dumps([tariffs([r.HELD_CHAT_SETTLEMENT_ROUTES[ID][1]]),\n"
        "                  ID in r.MODEL_ENDPOINTS, ID in r.DELISTED_CHAT_SETTLEMENT_ROUTES]))\n"
    )
    ran = subprocess.run(  # noqa: S603
        [sys.executable, "-c", program],
        env=pinned_manifests(tmp_path, [("tinfoil", {**TINFOIL_ROW, **UNCONFIRMED})]),
        capture_output=True, text=True, timeout=HANG, check=False,
    )
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout.splitlines()[-1]) == [tariffs([_TINFOIL]), False, False]


def test_a_fingerprint_is_the_same_in_every_release() -> None:
    """A row is read by a later release than the one that wrote it. One that makes
    another fingerprint of the same price settles no earlier request on a held
    route: it must go on reading this one too."""
    text = (
        '{"endpoint_id":"deepseek/deepseek-v4.1-flash-1017@tinfoil/prepaid","price_history_version":1,"rates":'
        '{"cache_creation_micro_per_million":791250,"cached_input_micro_per_million":633000,'
        '"input_micro_per_million":633000,"output_micro_per_million":1529750},"request_fee_micro":0,'
        '"rounding":"half_up_per_million","tiers":[{"max_prompt_tokens":null,"rates":'
        '{"cache_creation_micro_per_million":791250,"cached_input_micro_per_million":10550,'
        '"input_micro_per_million":633000,"output_micro_per_million":1529750}}]}'
    )
    assert tariffs([_TINFOIL]) == hashlib.sha256(text.encode()).hexdigest()[:12] == "d0827d351e9a"


_TINFOIL = ModelEndpoint(
    id=TINFOIL_ENDPOINT, model_id=TINFOIL_MODEL, provider="tinfoil", usage_type="Credits",
    prompt_price_microdollars_per_million_tokens=633_000,
    completion_price_microdollars_per_million_tokens=1_529_750,
    price_tiers=_flat_tier(633_000, 1_529_750, 10_550),
)


def _row(**fields: Any) -> Any:
    return SimpleNamespace(**{"pricing_snapshot": None, "candidate_tariffs": None, "candidate_endpoint_ids": [], **fields})


def test_every_part_of_the_price_is_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    other = replace(_TINFOIL, id="fixture/other@tinfoil/prepaid", model_id="fixture/other")
    ids, prices = [other.id, TINFOIL_ENDPOINT], (other, _TINFOIL)
    told = _row(candidate_endpoint_ids=ids, candidate_tariffs=tariffs(prices))
    frozen = _row(candidate_endpoint_ids=ids, pricing_snapshot=canonical_pricing_snapshot(endpoint_pricing_document(prices)))
    tier = _TINFOIL.price_tiers[0]
    changed = [
        replace(_TINFOIL, **change) for change in (
            {"request_price_microdollars": 1},
            {"prompt_price_microdollars_per_million_tokens": 633_001},
            {"completion_price_microdollars_per_million_tokens": 1_529_749},
            {"price_tiers": ()}, {"price_tiers": _flat_tier(633_001, 1_529_750, 10_550)},
            {"price_tiers": _flat_tier(633_000, 1_529_751, 10_550)},
            {"price_tiers": _flat_tier(633_000, 1_529_750, 10_551)},
            {"price_tiers": (replace(tier, max_prompt_tokens=200_000),)},
            {"price_tiers": (replace(tier, max_prompt_tokens=200_000), tier)},
            # Whose cache reads cost less without a tier that says so.
            {"provider": "anthropic"},
        )
    ]
    for sold in (told, frozen):
        assert was_sold_at(sold, _TINFOIL) and was_sold_at(sold, other)
        for route in changed:
            assert not was_sold_at(sold, route), route
        assert not was_sold_at(sold, replace(_TINFOIL, id=LYCEUM_ENDPOINT))
    monkeypatch.setitem(pricing._CACHE_WRITE_PRICE_MULTIPLIER, "tinfoil", Decimal("1.5"))
    assert not was_sold_at(told, _TINFOIL) and not was_sold_at(frozen, _TINFOIL)


@pytest.mark.parametrize("fields", [
    {}, {"candidate_tariffs": ""}, {"candidate_tariffs": tariffs([_TINFOIL])[1:]},
    # Of the right length, and no text.
    {"candidate_tariffs": [tariffs([_TINFOIL])] * TARIFF_DIGITS}, {"candidate_tariffs": 123456789012},
    {"candidate_tariffs": tariffs([_TINFOIL, _TINFOIL])},
    {"candidate_endpoint_ids": [], "candidate_tariffs": ""},
    # The route twice, at two prices.
    {"candidate_endpoint_ids": [TINFOIL_ENDPOINT, TINFOIL_ENDPOINT],
     "candidate_tariffs": tariffs([_TINFOIL, replace(_TINFOIL, request_price_microdollars=1)])},
    {"pricing_snapshot": "{}"}, {"pricing_snapshot": "not JSON"}, {"pricing_snapshot": "[]"},
    {"pricing_snapshot": canonical_pricing_snapshot({**endpoint_pricing_document([]), "candidates": [{}]})},
    {"pricing_snapshot": canonical_pricing_snapshot({**endpoint_pricing_document([]), "candidates": [1]})},
    # Frozen prices are what counts of a row that has both.
    {"pricing_snapshot": canonical_pricing_snapshot(endpoint_pricing_document([replace(_TINFOIL, request_price_microdollars=1)])),
     "candidate_tariffs": tariffs([_TINFOIL])},
])
def test_a_row_that_does_not_tell_its_prices_is_no_evidence(fields: dict[str, Any]) -> None:
    assert not was_sold_at(_row(**{"candidate_endpoint_ids": [TINFOIL_ENDPOINT], **fields}), _TINFOIL)


def test_a_held_route_is_not_offered_to_new_requests_replays_or_other_authorizations(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    serve_on_fixture_route(monkeypatch, SERVED_MODEL, "mistral", author="mistral")
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    unrelated = _authorize(client, inference_key, "other", model=SERVED_MODEL)
    _hold(monkeypatch, tmp_path, **CANARY)
    assert catalog.endpoint_for_id(LYCEUM_ENDPOINT) is None
    assert not any(e.id == LYCEUM_ENDPOINT for e in catalog.endpoints_for_model(LYCEUM_MODEL))
    key = STORE.get_key_by_raw(inference_key)
    assert key is not None
    refused = client.post("/internal/gateway/authorize", json={
        "api_key_lookup_hash": key.lookup_hash, "idempotency_key": "new", "model": LYCEUM_MODEL,
        "estimated_input_tokens": 1000, "max_output_tokens": 200,
        "provider": {"only": ["lyceum"], "allow_fallbacks": False},
    })
    assert refused.status_code in {400, 404, 503}, refused.text
    # An idempotent replay refuses when its stored route is on hold.
    stored = STORE.get_gateway_authorization(prior["authorization_id"])
    with pytest.raises(HTTPException) as replayed:
        gateway._authorization_endpoint_candidates(stored, [])
    assert replayed.value.status_code == 409
    before = _billing_state(inference_key, unrelated)
    for path in ("settle", "refund"):
        assert _terminal(client, unrelated, **ARGS, path=path).status_code == 400
    assert _billing_state(inference_key, unrelated) == before


def test_a_live_route_wins_over_its_held_copy(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    charges = []
    for name in ("without", "with"):
        prior = _authorize(client, inference_key, name, model=LYCEUM_MODEL, provider="lyceum")
        if name == "with":
            _, held = _parse(monkeypatch, tmp_path, **CANARY, **REPRICED)
            monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", held)
        settled = _terminal(client, prior, **ARGS)
        assert settled.status_code == 200, settled.text
        charges.append(settled.json()["data"]["cost_microdollars"])
    assert charges[0] == charges[1] > 0


def test_a_terminal_naming_only_the_model_takes_a_held_route_last(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    served = serve_on_fixture_route(monkeypatch, SERVED_MODEL, "mistral", author="mistral")
    for default in (served, None):
        prior = _authorize(
            client, inference_key, f"fallback-{default is None}", model=SERVED_MODEL, models=[SERVED_MODEL, LYCEUM_MODEL],
        )
        stored = STORE.get_gateway_authorization(prior["authorization_id"])
        assert stored is not None and LYCEUM_ENDPOINT in stored.candidate_endpoint_ids
        stored.candidate_endpoint_ids = [LYCEUM_ENDPOINT]
        stored.candidate_model_ids = [LYCEUM_MODEL]
        with monkeypatch.context() as patch:
            _hold(patch, tmp_path, **CANARY)
            patch.setattr(gateway, "default_endpoint_for_model", lambda _model, found=default: found)
            result = _terminal(client, prior, endpoint_id=None, model_id=LYCEUM_MODEL, path="refund")
        assert result.status_code == 200, result.text
        assert result.json()["data"]["endpoint_id"] == (default.id if default else LYCEUM_ENDPOINT)


@pytest.mark.parametrize("changes", [
    {**CANARY, "input_token_price_per_m": None}, {**CANARY, "output_token_price_per_m": 0},
    {**CANARY, "cached_input_token_price_per_m": -1}, {**CANARY, "price_tiers": []},
    {**CANARY, "endpoints": ["images"]}, {**CANARY, "endpoints": "chat/completions"},
    {**CANARY, "endpoints": ["chat/completions", {}]}, {**CANARY, "endpoints": ["chat/completions", " "]},
    {**CANARY, "model_type": None}, {**CANARY, "upstream_id": " "},
    {**CANARY, "missing_since": "not-a-date"}, {**MULTI, "missing_since": None},
    {"routable_reason": "awaiting-price"}, {"routable_reason": "operator-hold"}, {},
    {"routable_reason": "provider-model-not-found"},  # accepted only on a listed row
    {"routable_reason": []}, {"routable_reason": {}},
])
def test_unpriced_malformed_or_unrelated_holds_stay_retryable(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    changes: dict[str, Any],
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    _hold(monkeypatch, tmp_path, **changes)
    assert not catalog_registry.HELD_CHAT_SETTLEMENT_ROUTES
    for path in ("settle", "refund"):
        assert _terminal(client, prior, **ARGS, path=path).status_code == 503
    assert _unsettled(prior)


@pytest.mark.parametrize("reason", [
    "provider-canary-failed", "provider-route-unserved", "provider-route-unavailable",
    "provider-access-unavailable", "awaiting-canary",
])
@pytest.mark.parametrize("since", [None, "2026-12-18"])
def test_each_hold_with_a_full_tariff_is_kept_apart_from_delistings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reason: str, since: str | None,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    dated = {} if since is None else {"missing_since": since}
    delisted, held = _parse(monkeypatch, tmp_path, routable_reason=reason, **dated)
    assert not delisted and set(held) == {LYCEUM_ENDPOINT}


def test_held_inkling_2_rows_are_archived_for_settlement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    raw = json.loads(
        (catalog_ingest._PROVIDER_MODELS_DIR / "thinkingmachines.json").read_text(encoding="utf-8")
    )
    target_ids = ("thinkingmachines/inkling-2-mini", "thinkingmachines/inkling-2-small")
    held_rows = [
        {
            **row,
            "routable": False,
            "routable_reason": UNSERVED_ROUTE_HOLD_REASON,
            UNSERVED_ROUTE_HELD_AT_FIELD: "2026-12-24T00:00:00Z",
        }
        for row in raw["models"]
        if row["id"] in target_ids
    ]
    assert {row["id"] for row in held_rows} == set(target_ids)
    manifest = tmp_path / "thinkingmachines.json"
    manifest.write_text(json.dumps({**raw, "models": held_rows}), encoding="utf-8")

    delisted: dict[str, Any] = {}
    held: dict[str, Any] = {}
    with monkeypatch.context() as patch:
        patch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
        models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints(
            delisted=delisted, held=held,
        )
    assert not models and not endpoints
    assert not delisted
    assert set(held) == {f"{model_id}@thinkingmachines/prepaid" for model_id in target_ids}


def test_a_stream_authorized_before_the_hold_settles_at_its_stored_price(
    prod_store: tuple[Any, Any, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end on the typed store, whose authorize writes the snapshot."""
    _store, db, key = prod_store
    authorized = authorize_stream(key, monkeypatch)
    endpoint_id, aid = authorized["endpoint_id"], authorized["authorization_id"]
    assert db.gateway_authorizations[aid]["pricing_snapshot"]
    live, other = catalog.MODEL_ENDPOINTS[endpoint_id], f"{SERVED_MODEL}@mistral/prepaid"
    _hold_endpoint(monkeypatch, endpoint_id)
    body = _settle_body(authorized).model_copy(update={"route_type": "chat.completions"})
    # The primary is not necessarily the route that served: one must be named.
    unnamed = body.model_copy(update={"selected_endpoint": None, "endpoint": None, "selected_model": None})
    with pytest.raises(ExpectedHTTPException) as refused:
        gateway._settle_gateway_authorization(unnamed, success=True, settings=INTERNAL)
    assert refused.value.status_code == 503
    assert db.reservations[authorized["credit_reservation_id"]]["settled"] is False
    named = body.model_copy(update={"selected_endpoint": endpoint_id})
    # A stream that ends before its first heartbeat has none recorded, and its
    # settle's name is enough, as on a route that is still sold.
    stored = STORE.get_gateway_authorization(aid)
    assert stored is not None
    streams, whole = "ok", NOT_STREAMING_SNAPSHOT_REASON
    for reason, recorded, candidates, settles in (
        (streams, other, [endpoint_id, other], False), (streams, endpoint_id, [endpoint_id, other], True),
        (streams, None, [endpoint_id, other], True), (streams, None, [endpoint_id], True),
        (streams, other, [endpoint_id], False),
        (whole, None, [endpoint_id, other], True), (whole, None, [endpoint_id], True),
    ):
        seen = replace(
            stored, stage_d_reason=reason, selected_endpoint_id=recorded, candidate_endpoint_ids=candidates,
            pricing_snapshot=canonical_pricing_snapshot(endpoint_pricing_document(
                replace(live, id=candidate) for candidate in candidates
            )),
        )
        assert billing_pricing_snapshot(seen) is not None
        held = gateway._held_settlement_endpoint(seen, named, endpoint_id, success=True)
        assert (held is not None) is settles
        # The primary is not necessarily the one, whatever the request.
        assert gateway._held_settlement_endpoint(seen, unnamed, endpoint_id, success=True) is None
        # A refund charges nothing, whichever route served.
        assert gateway._held_settlement_endpoint(seen, named, endpoint_id, success=False) is not None
    data = gateway._settle_gateway_authorization(named, success=True, settings=INTERNAL)["data"]
    assert data["cost_microdollars"] == 49  # the price at authorize, as test_snapshot_billing has it
    assert _money(db, "ws-one-commit", key.hash) == (49, 0, 49, 0)


@pytest.mark.parametrize("path", ["one commit", "inline", "repair", "drain"])
@pytest.mark.parametrize("frozen", [True, False])
def test_the_typed_row_tells_its_prices_and_every_settle_path_charges_them_once(
    prod_store: tuple[Any, Any, Any], monkeypatch: pytest.MonkeyPatch, frozen: bool, path: str,
) -> None:
    """Frozen or by their fingerprint, never both: the fast path's readers of a
    frozen row know no other member."""
    store, db, key = prod_store
    if frozen:
        authorized = authorize_stream(key, monkeypatch)
    else:
        authorized = gateway._authorize_gateway_sync(
            Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
            GatewayAuthorizeRequest(
                api_key_hash=key.hash, model=ONE_COMMIT_MODEL, estimated_input_tokens=100, max_output_tokens=100,
                route_type="chat.completions",
            ),
            INTERNAL,
        )["data"]
    endpoint_id, row = authorized["endpoint_id"], db.gateway_authorizations[authorized["authorization_id"]]
    live = catalog.MODEL_ENDPOINTS[endpoint_id]
    assert (row["pricing_snapshot"] is not None) is frozen
    told = json.loads(row["payload"]).get("candidate_tariffs")
    assert told == (None if frozen else tariffs([live]))
    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", {endpoint_id: (catalog.MODELS[live.model_id], live)})
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, endpoint_id)
    body = _settle_body(authorized).model_copy(update={"route_type": "chat.completions", "selected_endpoint": endpoint_id})
    if path != "one commit":
        monkeypatch.setattr(type(store), "typed_settle_one_commit_result", lambda *_a, **_kw: None)
    log = CommitLog(monkeypatch)
    with monkeypatch.context() as failing:
        if path in {"repair", "drain"}:
            failing.setattr(type(store), "typed_finalize_gateway_authorization_result", _fails)
        data = gateway._settle_gateway_authorization(body, success=True, settings=INTERNAL)["data"]
    assert (log.take() == ["tr_settle_one_commit"]) is (path == "one commit")
    assert data["cost_microdollars"] == 49  # the price at authorize, as test_snapshot_billing has it
    aid = authorized["authorization_id"]
    if path in {"repair", "drain"}:
        assert data["disposition"] == "intent_durable" and _money(db, "ws-one-commit", key.hash)[0] == 0
        # The route is gone from this release by the time the queue is worked off.
        monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", {})
        if path == "repair":
            row = SpannerSettleOutbox(db, _ParamTypes).get(aid, "settle")
            assert row is not None and apply_frozen_settle(row) == ApplyOutcome.SETTLED_NOW
        else:
            db.settle_outbox[(aid, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"
            assert settle_outbox_drain.drain_settle_outbox(1)["outcomes"] == {"settled_now": 1}
    assert _money(db, "ws-one-commit", key.hash) == (49, 0, 49, 0)
    # The end of a request leaves what tells its prices as it was.
    booked = store.get_gateway_authorization(aid)
    assert booked is not None and booked.settled
    assert booked.candidate_tariffs == json.loads(db.gateway_authorizations[aid]["payload"]).get("candidate_tariffs") == told
    again = gateway._settle_gateway_authorization(body, success=True, settings=INTERNAL)["data"]
    assert again["already_settled"] is True and again["cost_microdollars"] == 49
    assert _money(db, "ws-one-commit", key.hash) == (49, 0, 49, 0)


def _fails(*_args: Any, **_kwargs: Any) -> None:
    raise RuntimeError("a finalize that does not go through")


@pytest.mark.parametrize("reason", [NOT_STREAMING_SNAPSHOT_REASON, "ok"])
def test_a_held_fallback_settles_a_request_without_a_heartbeat_at_its_own_price(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    reason: str,
) -> None:
    """A request that does not stream, or a stream that ends before its first:
    the settle's name of the route is enough. (The leased settle of a whole
    request is in test_fastpath_pilot_route.py.)"""
    streamed = reason != NOT_STREAMING_SNAPSHOT_REASON
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    primary = serve_on_fixture_route(monkeypatch, SERVED_MODEL, "mistral", author="mistral")
    authorized, charges = [], {}
    for name in ("primary", "fallback", "held"):
        prior = _authorize(client, inference_key, name, model=SERVED_MODEL, models=[SERVED_MODEL, LYCEUM_MODEL])
        stored = STORE.get_gateway_authorization(prior["authorization_id"])
        assert stored is not None and stored.endpoint_id == primary.id and stored.selected_endpoint_id is None
        stored.candidate_endpoint_ids = [primary.id, LYCEUM_ENDPOINT]
        stored.candidate_tariffs, stored.stage_d_reason = None, reason
        stored.pricing_snapshot = canonical_pricing_snapshot(
            endpoint_pricing_document((primary, catalog.MODEL_ENDPOINTS[LYCEUM_ENDPOINT]))
        )
        assert billing_pricing_snapshot(stored) is not None
        authorized.append(prior)
    # What each route charges while the catalog has it.
    for prior, endpoint_id, model_id in (
        (authorized[0], primary.id, SERVED_MODEL), (authorized[1], LYCEUM_ENDPOINT, LYCEUM_MODEL),
    ):
        settled = _terminal(client, prior, endpoint_id=endpoint_id, model_id=model_id, streamed=streamed)
        assert settled.status_code == 200, settled.text
        charges[endpoint_id] = settled.json()["data"]["cost_microdollars"]
    assert 0 < charges[primary.id] != charges[LYCEUM_ENDPOINT] > 0

    _hold(monkeypatch, tmp_path, **CANARY, **REPRICED)
    held = _terminal(client, authorized[2], **ARGS, streamed=streamed)
    assert held.status_code == 200, held.text
    data = held.json()["data"]
    assert (data["endpoint_id"], data["cost_microdollars"]) == (LYCEUM_ENDPOINT, charges[LYCEUM_ENDPOINT])


@pytest.mark.parametrize(("tier", "status"), [("priority", 503), ("default", 200), (None, 200)])
def test_an_openai_priority_settle_on_a_held_route_is_retried(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tier: str | None, status: int,
) -> None:
    """Priority is priced from the catalog even with a snapshot, so only a
    revision that serves the route may settle it."""
    model = "openai/gpt-5.6-terra"
    serve_on_fixture_route(
        monkeypatch, model, "openai", author="openai", upstream_id="gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=12_660_000,
        price_tiers=_flat_tier(2_110_000, 12_660_000, 211_000),
    )
    endpoint_id = f"{model}@openai/prepaid"
    prior = _authorize(client, inference_key, "tier", model=model, provider="openai")
    _freeze_prices(prior, endpoint_id)
    _hold_endpoint(monkeypatch, endpoint_id)
    body = _body(prior["authorization_id"], endpoint_id=endpoint_id, model_id=model)
    result = client.post("/internal/gateway/settle", json={**body, **({"service_tier": tier} if tier else {})})
    assert result.status_code == status, result.text
    assert _unsettled(prior) is (status == 503)


def _nested(depth: int) -> list[Any]:
    value: list[Any] = []
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize("changes", [
    {"context_length": float("inf")}, {"max_output_tokens": float("inf")}, {"context_length": float("nan")},
    {"reliability": {"completion_timeout_seconds": 10**400}},
    {"price_tiers": _nested(520)},
    # One price, however it is written.
    {"input_token_price_per_m": 10**20}, {"input_token_price_per_m": 1e20},
    {"input_token_price_per_m": str(10**20)}, {"output_token_price_per_m": "1" + "0" * 400},
])
def test_a_held_row_with_an_unreadable_number_is_refused_not_fatal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, changes: dict[str, Any],
) -> None:
    """JSON 1e309 reads as infinity, and no float holds a 400-digit integer."""
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    assert _parse(monkeypatch, tmp_path, **CANARY, **changes) == ({}, {})


@pytest.mark.parametrize("bound", [2**63 - 1, str(2**63 - 1)])
def test_the_largest_64_bit_number_is_readable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bound: int | str,
) -> None:
    """The largest integer the store holds, and a valid last tier's bound."""
    assert catalog_ingest._numbers_are_readable({"price_tiers": [{"max_prompt_tokens": bound}]})
    for over in (2**63, str(2**63), -(2**63), float(2**63)):
        assert not catalog_ingest._numbers_are_readable({"price_tiers": [{"max_prompt_tokens": over}]})
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    _, held = _parse(monkeypatch, tmp_path, **CANARY, context_length=bound)
    assert set(held) == {LYCEUM_ENDPOINT}


@pytest.mark.parametrize("held", [False, True])
def test_a_refund_on_a_held_route_leaves_provider_funding_alone(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, held: bool,
) -> None:
    monkeypatch.setattr(gateway, "ROUTING_STATE", type(gateway.ROUTING_STATE)())
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    if held:
        _hold(monkeypatch, tmp_path, **CANARY)
    body = _body(prior["authorization_id"], endpoint_id=LYCEUM_ENDPOINT, model_id=LYCEUM_MODEL, path="refund")
    result = client.post("/internal/gateway/refund", json={**body, "error_status": 402})
    assert result.status_code == 200, result.text
    assert gateway.ROUTING_STATE.provider_funding_held("lyceum") is not held


@pytest.mark.parametrize("held", [False, True])
def test_a_settle_on_a_held_route_leaves_session_affinity_and_speed_alone(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, held: bool,
) -> None:
    """Its late settlement must not move a session off the route now serving it."""
    learned: list[str] = []
    monkeypatch.setattr(gateway.ROUTING_STATE, "remember", lambda _key, endpoint_id: learned.append(endpoint_id))
    monkeypatch.setattr(gateway.ROUTING_STATE, "observe", lambda endpoint_id, *_a, **_kw: learned.append(endpoint_id))
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    _freeze_prices(prior)
    if held:
        _hold(monkeypatch, tmp_path, **CANARY)
    body = _body(prior["authorization_id"], endpoint_id=LYCEUM_ENDPOINT, model_id=LYCEUM_MODEL)
    result = client.post("/internal/gateway/settle", json={
        **body, "first_token_seconds": 0.4, "cache_affinity_key": "a" * 64, "cache_affinity_explicit": True,
    })
    assert result.status_code == 200, result.text
    assert learned == ([] if held else [LYCEUM_ENDPOINT] * 2)


def test_a_held_route_of_a_provider_with_byok_offers_no_byok(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    assert PROVIDERS["deepinfra"].supports_byok
    _, live = build_manifest_rows(monkeypatch, tmp_path, "deepinfra", [LYCEUM_ROW])
    assert set(live) == {f"{LYCEUM_MODEL}@deepinfra/{usage}" for usage in ("prepaid", "byok")}
    _, held = _parse(monkeypatch, tmp_path, provider="deepinfra", **CANARY)  # asserts no live endpoint
    assert set(held) == {f"{LYCEUM_MODEL}@deepinfra/prepaid"}


def _list_operator_hold(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    monkeypatch.setattr(
        provider_contracts, "OPERATOR_HELD_PROVIDER_MODELS",
        provider_contracts.OPERATOR_HELD_PROVIDER_MODELS | {(provider, LYCEUM_MODEL)},
    )


@pytest.mark.parametrize("path", ["refund", "settle", "settle-untold", "settle-unnamed"])
def test_an_operator_hold_on_a_live_row_lets_prior_requests_finish(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str,
) -> None:
    """The hold ships in a deploy while the provider's row is still routable,
    and takes the model's only host."""
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    key = STORE.get_key_by_raw(inference_key)
    assert key is not None
    money = STORE.credit_money.get(key.workspace_id)
    reserved = money.reserved_microdollars if money else 0
    prior = _authorize(client, inference_key, "prior", model=LYCEUM_MODEL, provider="lyceum")
    if path == "settle-untold":
        stored = STORE.get_gateway_authorization(prior["authorization_id"])
        assert stored is not None
        stored.candidate_tariffs = None
    _list_operator_hold(monkeypatch, "lyceum")
    _hold(monkeypatch, tmp_path, routable=True)  # asserts the parser serves nothing
    monkeypatch.delitem(catalog.MODELS, LYCEUM_MODEL)
    assert not catalog_registry.DELISTED_CHAT_SETTLEMENT_ROUTES
    assert set(catalog_registry.HELD_CHAT_SETTLEMENT_ROUTES) == {LYCEUM_ENDPOINT}
    refused = client.post("/internal/gateway/authorize", json={
        "api_key_lookup_hash": key.lookup_hash, "idempotency_key": "new", "model": LYCEUM_MODEL,
        "estimated_input_tokens": 1000, "max_output_tokens": 200,
    })
    assert refused.status_code in {400, 404, 503}, refused.text
    named = {"endpoint_id": None, "model_id": None} if path == "settle-unnamed" else ARGS
    result = _terminal(client, prior, **named, path=path.split("-")[0])
    if "-" in path:
        assert result.status_code == 503, result.text
        assert _unsettled(prior)
        return
    assert result.status_code == 200, result.text
    assert (result.json()["data"]["cost_microdollars"] > 0) is (path == "settle")
    assert STORE.credit_money[key.workspace_id].reserved_microdollars == reserved


@pytest.mark.parametrize(("row", "kept"), [
    ({"routable": True}, True),
    (CANARY, True),
    # Listed, so never the delisted table, which an authorize replay reads.
    ({"routable_reason": "delisted-upstream", "missing_since": "2026-12-18"}, True),
    # What a refresh later writes on a listed row.
    ({"routable_reason": "provider-model-not-found"}, True),
    ({"routable_reason": "provider-alias-unavailable"}, True),
    ({"routable_reason": "provider-geographic-restriction"}, True),
    ({"routable_reason": "awaiting-price"}, False),
    ({"routable": True, "routable_reason": "awaiting-price"}, False),
    ({"routable": True, **CANARY}, False),
    ({"routable": None}, False),
    ({"routable": "false"}, False),
    ({}, False),
    ({"routable": True, "context_length": float("inf")}, False),
    ({"routable": True, "input_token_price_per_m": None}, False),
    ({"routable": True, "endpoints": ["images"]}, False),
])
def test_a_listed_operator_hold_keeps_only_complete_chat_tariffs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, row: dict[str, Any], kept: bool,
) -> None:
    build_manifest_rows(monkeypatch, tmp_path, "deepinfra", [LYCEUM_ROW])
    _list_operator_hold(monkeypatch, "deepinfra")
    delisted, held = _parse(monkeypatch, tmp_path, provider="deepinfra", **row)
    assert not delisted and set(held) == ({f"{LYCEUM_MODEL}@deepinfra/prepaid"} if kept else set())


def test_a_hold_the_listing_does_not_name_archives_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    monkeypatch.setattr(catalog_ingest, "provider_model_operator_held", lambda *_a, **_kw: True)
    assert _parse(monkeypatch, tmp_path, routable=True) == ({}, {})


def _apply_region_holds(monkeypatch: pytest.MonkeyPatch, region: str) -> None:
    """Apply gateway admission holds for `region` to the live dicts via monkeypatch."""
    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    monkeypatch.delenv("TR_PRIMARY_REGION", raising=False)
    monkeypatch.setenv("TR_SERVING_REGION", region)
    models = dict(catalog.MODELS)
    endpoints = dict(catalog.MODEL_ENDPOINTS)
    held: dict[str, tuple[Model, ModelEndpoint]] = {}
    monkeypatch.setattr(catalog_registry, "DELISTED_CHAT_SETTLEMENT_ROUTES", {})
    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", held)
    catalog_deployment.apply_gateway_admission_holds(models, endpoints, held=held)
    for endpoint_id in set(catalog.MODEL_ENDPOINTS) - set(endpoints):
        monkeypatch.delitem(catalog.MODEL_ENDPOINTS, endpoint_id)
    for model_id in set(catalog.MODELS) - set(models):
        monkeypatch.delitem(catalog.MODELS, model_id)
    for model_id, model in models.items():
        if catalog.MODELS.get(model_id) != model:
            monkeypatch.setitem(catalog.MODELS, model_id, model)


@pytest.mark.parametrize("model_id", ["thinkingmachines/inkling-small", "z-ai/glm-5.3"])
@pytest.mark.parametrize("region", ["eu-west-1", "uaenorth"])
def test_a_credential_region_hold_lets_prior_requests_finish(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    model_id: str, region: str,
) -> None:
    endpoint_id = f"{model_id}@thinkingmachines/prepaid"
    serve_committed_route(monkeypatch, tmp_path / model_id.replace("/", "_"), endpoint_id)
    model_before = catalog.MODELS[model_id]
    endpoint_before = catalog.MODEL_ENDPOINTS[endpoint_id]

    key = STORE.get_key_by_raw(inference_key)
    assert key is not None
    money = STORE.credit_money.get(key.workspace_id)
    reserved_before = money.reserved_microdollars if money else 0
    used_before = money.total_usage_microdollars if money else 0

    # Pre-deploy: authorize while the route is listed and not yet GCP-only.
    with monkeypatch.context() as before_hold:
        before_hold.delitem(
            provider_contracts.CREDENTIAL_GATEWAY_REGIONS,
            ("thinkingmachines", "Credits"),
        )
        prior_refund = _authorize(
            client, inference_key, "prior-refund", model=model_id, provider="thinkingmachines",
        )
        reserved_after_refund_auth = STORE.credit_money[key.workspace_id].reserved_microdollars
        prior_settle = _authorize(
            client, inference_key, "prior-settle", model=model_id, provider="thinkingmachines",
        )
    assert prior_refund["endpoint_id"] == endpoint_id
    assert prior_settle["endpoint_id"] == endpoint_id
    _freeze_prices(prior_settle, endpoint_id)
    refund_hold = reserved_after_refund_auth - reserved_before
    reserved_after_both = STORE.credit_money[key.workspace_id].reserved_microdollars
    assert refund_hold > 0 and reserved_after_both > reserved_after_refund_auth

    _apply_region_holds(monkeypatch, region)

    assert endpoint_id not in catalog.MODEL_ENDPOINTS
    assert catalog_registry.HELD_CHAT_SETTLEMENT_ROUTES.get(endpoint_id) == (
        model_before, endpoint_before,
    )

    # New admissions for this provider are refused, even naming a GCP gateway.
    for extra in ({}, {"region": "us-central1"}):
        refused = client.post("/internal/gateway/authorize", json={
            "api_key_lookup_hash": key.lookup_hash,
            "idempotency_key": f"new-{extra.get('region', 'none')}",
            "model": model_id,
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 200,
            "provider": {"only": ["thinkingmachines"], "allow_fallbacks": False},
            **extra,
        })
        assert refused.status_code in {400, 404, 503}, refused.text

    refund = _terminal(client, prior_refund, endpoint_id=endpoint_id, model_id=model_id, path="refund")
    assert refund.status_code == 200, refund.text
    assert refund.json()["data"]["cost_microdollars"] == 0
    assert not _unsettled(prior_refund)
    assert STORE.credit_money[key.workspace_id].reserved_microdollars == reserved_after_both - refund_hold

    settle = _terminal(client, prior_settle, endpoint_id=endpoint_id, model_id=model_id, path="settle")
    assert settle.status_code == 200, settle.text
    cost = settle.json()["data"]["cost_microdollars"]
    assert cost > 0
    assert not _unsettled(prior_settle)
    assert STORE.credit_money[key.workspace_id].reserved_microdollars == reserved_before
    assert STORE.credit_money[key.workspace_id].total_usage_microdollars == used_before + cost


@pytest.mark.parametrize("region", ["eu-west-1", "uaenorth"])
def test_a_replay_refuses_with_409_when_its_authorized_route_is_on_hold(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    region: str,
) -> None:
    model_id = "z-ai/glm-5.3"
    endpoint_id = f"{model_id}@thinkingmachines/prepaid"
    deepinfra_endpoint_id = f"{model_id}@deepinfra/prepaid"
    serve_committed_route(monkeypatch, tmp_path / "thinkingmachines", endpoint_id)
    serve_committed_route(monkeypatch, tmp_path / "deepinfra", deepinfra_endpoint_id)

    key = STORE.get_key_by_raw(inference_key)
    assert key is not None
    money = STORE.credit_money.get(key.workspace_id)
    reserved_before = money.reserved_microdollars if money else 0

    payload = {
        "api_key_lookup_hash": key.lookup_hash,
        "idempotency_key": f"replay-held-{region}",
        "model": model_id,
        "estimated_input_tokens": 1_000,
        "max_output_tokens": 200,
        "provider": {"order": ["thinkingmachines", "deepinfra"], "allow_fallbacks": False},
    }
    with monkeypatch.context() as before_hold:
        before_hold.delitem(
            provider_contracts.CREDENTIAL_GATEWAY_REGIONS,
            ("thinkingmachines", "Credits"),
        )
        first = client.post("/internal/gateway/authorize", json=payload)
    assert first.status_code == 200, first.text
    prior = first.json()["data"]
    assert prior["endpoint_id"] == endpoint_id
    stored = STORE.get_gateway_authorization(prior["authorization_id"])
    assert stored is not None
    assert stored.candidate_endpoint_ids == [endpoint_id]
    assert STORE.credit_money[key.workspace_id].reserved_microdollars > reserved_before

    _apply_region_holds(monkeypatch, region)
    assert endpoint_id not in catalog.MODEL_ENDPOINTS
    assert deepinfra_endpoint_id in catalog.MODEL_ENDPOINTS

    # Same request and idempotency key must refuse rather than fall back to DeepInfra.
    replay = client.post("/internal/gateway/authorize", json=payload)
    assert replay.status_code == 409, replay.text
    assert "deepinfra" not in replay.text
    assert "on hold" in replay.text
    assert _unsettled(prior)

    refund = _terminal(client, prior, endpoint_id=endpoint_id, model_id=model_id, path="refund")
    assert refund.status_code == 200, refund.text
    assert refund.json()["data"]["cost_microdollars"] == 0
    assert not _unsettled(prior)
    assert STORE.credit_money[key.workspace_id].reserved_microdollars == reserved_before


def test_gateway_admission_holds_record_only_credential_held_chat_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    monkeypatch.delenv("TR_PRIMARY_REGION", raising=False)

    chat_model = Model(
        id="thinkingmachines/inkling-small", name="Inkling Small",
        provider="thinkingmachines", context_length=262_144, prepaid_available=True,
    )
    chat_ep = ModelEndpoint(
        id="thinkingmachines/inkling-small@thinkingmachines/prepaid",
        model_id=chat_model.id, provider="thinkingmachines", usage_type="Credits",
        upstream_id="thinkingmachines/Inkling-Small",
    )
    non_chat_model = Model(
        id="thinkingmachines/fixture-embed", name="Fixture Embed",
        provider="thinkingmachines", context_length=8_192,
        supports_chat=False, supports_embeddings=True, prepaid_available=True,
    )
    non_chat_ep = ModelEndpoint(
        id="thinkingmachines/fixture-embed@thinkingmachines/prepaid",
        model_id=non_chat_model.id, provider="thinkingmachines", usage_type="Credits",
        upstream_id="thinkingmachines/fixture-embed",
    )
    other_reason_model = Model(
        id="deepseek/deepseek-ocr-2", name="DeepSeek OCR 2",
        provider="deepseek", context_length=8_192, prepaid_available=True,
    )
    other_reason_ep = ModelEndpoint(
        id="deepseek/deepseek-ocr-2@privatemode/prepaid",
        model_id=other_reason_model.id, provider="privatemode", usage_type="Credits",
        upstream_id="deepseek-ocr-2",
    )
    bedrock_model = Model(
        id="anthropic/fixture-bedrock", name="Fixture Bedrock",
        provider="anthropic", context_length=200_000, prepaid_available=True,
    )
    bedrock_ep = ModelEndpoint(
        id="anthropic/fixture-bedrock@amazon-bedrock/prepaid",
        model_id=bedrock_model.id, provider="amazon-bedrock", usage_type="Credits",
        upstream_id="fixture-bedrock",
    )
    peanut_model = Model(
        id=provider_contracts.PEANUT_ID, name="Peanut",
        provider="trustedrouter", context_length=2_048, prepaid_available=True,
    )
    peanut_on_tm_ep = ModelEndpoint(
        id=f"{provider_contracts.PEANUT_ID}@thinkingmachines/prepaid",
        model_id=peanut_model.id, provider="thinkingmachines", usage_type="Credits",
        upstream_id="peanut",
    )

    # AWS region: record only the credential-gated chat route, with its pre-pop model.
    monkeypatch.setenv("TR_SERVING_REGION", "eu-west-1")
    models = {
        chat_model.id: chat_model,
        non_chat_model.id: non_chat_model,
        other_reason_model.id: other_reason_model,
        bedrock_model.id: bedrock_model,
    }
    endpoints = {
        chat_ep.id: chat_ep,
        non_chat_ep.id: non_chat_ep,
        other_reason_ep.id: other_reason_ep,
        bedrock_ep.id: bedrock_ep,
    }
    held: dict[str, tuple[Model, ModelEndpoint]] = {}
    catalog_deployment.apply_gateway_admission_holds(models, endpoints, held=held)
    assert not endpoints
    assert not models
    assert held == {chat_ep.id: (chat_model, chat_ep)}

    # GCP region: keep the credential-gated route and record nothing, even when
    # another rule deletes a route of that same provider.
    monkeypatch.setenv("TR_SERVING_REGION", "us-central1")
    gcp_models = {
        chat_model.id: chat_model,
        non_chat_model.id: non_chat_model,
        other_reason_model.id: other_reason_model,
        peanut_model.id: peanut_model,
    }
    gcp_endpoints = {
        chat_ep.id: chat_ep,
        non_chat_ep.id: non_chat_ep,
        other_reason_ep.id: other_reason_ep,
        peanut_on_tm_ep.id: peanut_on_tm_ep,
    }
    gcp_held: dict[str, tuple[Model, ModelEndpoint]] = {}
    catalog_deployment.apply_gateway_admission_holds(gcp_models, gcp_endpoints, held=gcp_held)
    assert chat_ep.id in gcp_endpoints
    assert peanut_on_tm_ep.id not in gcp_endpoints
    assert gcp_held == {}
