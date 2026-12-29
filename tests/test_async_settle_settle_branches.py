"""Async settlement never takes a request the settle path prices specially.

The synchronous settle (routes/internal/gateway.py,
_settle_gateway_authorization) prices an ordinary Credits request by the plain
endpoint formula, which a frozen billing snapshot reproduces
(tests/test_billing_snapshot_catalog.py). Every other way it prices a request
is a branch of that function, keyed on the authorization, the selected
endpoint or the settle body. Authorize answers an async-v1 request from the
requested facts (services/async_settle.requested_facts), each read from the
same field or predicate the branch reads.

Three things are held here:

* the settle function's pricing statements, and every authorization and
  endpoint attribute it reads, are enumerated from its source and each is
  assigned the requested fact that keeps it out of async settlement. A new
  branch or a new input fails until it is assigned one;
* each of those facts is true exactly where the settle path's own predicate
  is, and makes authorize answer false only;
* over the catalog: every model string a request can name, as its model or
  as a fallback, and every Credits endpoint an authorization can hold, is
  answered false only whenever the settle path's predicates or routing's own
  resolution say it is not an ordinary model on an ordinary endpoint.
"""
from __future__ import annotations

import ast
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from fastapi import HTTPException

from tests.test_async_settle_admission import request
from tests.test_async_settle_handler import _drain_async, call, prepare, row_for
from tests.test_async_settle_handler import env as env
from tests.test_async_settle_ticket import authorization, endpoint, runtime, settings
from trusted_router import billing_snapshot as billing
from trusted_router import catalog_registry, routing
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, ModelEndpoint
from trusted_router.catalog_data import (
    META_MODEL_IDS,
    PARASAIL_LIBERTY_2_0_MODEL_ID,
    PRIVATE_PROXY_MODEL_TARGETS,
    Model,
)
from trusted_router.model_aliases import ROUTER_MODEL_NAMESPACE, names_router_model
from trusted_router.partner_billing import (
    PARASAIL_LIBERTY_2_0_IDEMPOTENCY_PREFIX,
    PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX,
    PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
)
from trusted_router.polyphemus import MODEL_ID as POLYPHEMUS_MODEL_ID
from trusted_router.pricing import PriceTier
from trusted_router.provider_contracts import PRIVATE_PRICE_TIER_BASIS_PROVIDER_MODELS
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest, GatewaySettleRequest
from trusted_router.services.async_settle import (
    PROGRAM_MODEL_PREFIXES,
    authorize_additions,
    names_program_model,
    requested_facts,
)
from trusted_router.speech import SPEECH_MODELS
from trusted_router.stage_d import (
    MESSAGES_SNAPSHOT_REASON,
    billing_pricing_snapshot,
    canonical_pricing_snapshot,
    endpoint_pricing_document,
    tariffs,
)
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.transcription import TRANSCRIPTION_MODELS
from trusted_router.types import UsageType
from trusted_router.web_fetch import FETCH_MODEL_ID

FALSE_ONLY = {"async_eligible": False}
ASYNC_ROUTES = ("chat.completions", "responses", "messages", "decide")

# How a pricing statement or an input is covered, when not by a requested fact.
PLAIN = "the plain endpoint formula, or an input every ordinary request has"
REFUND = "a refund is free in both paths"
# An input no async-v1 settlement body can carry: the async usage contract
# (billing_snapshot.RawUsage) refuses any field it does not name. That is a
# fact about a settle body, not about a request. A gateway that settles a
# request with one-hour cache writes asynchronously, leaving the count out,
# is booked at the five-minute rate: an undercharge, as before this input
# existed, and never an overcharge or a refusal. Nothing in this repository
# enforces that the gateway settles such a request synchronously; the gateway
# does once it sends the count at all (quill-cloud-proxy#904,
# buildAsyncSettlement). With the input absent or zero the statement is the
# plain formula.
SYNC_ONLY = "an input the async usage contract has no field for"
IDENTITY = "identity or bookkeeping, never a price"

# The facts a request's exclusion reads (billing_snapshot.exclusion).
FACTS = frozenset(billing.Eligibility.model_fields)
# exclusion() names a fact as its reason, but for these two.
REASONS = {"usage_type": "non_credits", "authority": "settlement_authority"}


# ------------------------------------- the settle path's branches, from source --

class Statement(NamedTuple):
    names: tuple[str, ...]
    guards: tuple[str, ...]
    value: str


# The names the settle function computes its charge from.
PRICING_NAMES = frozenset({
    "actual_cost", "selected_endpoint", "price_tier_input_tokens", "service_tier", "video_cost",
    "user_model_pair", "partner_mode", "billing_snapshot", "priced_by_snapshot", "additional_cost",
    "uncached_input", "total_input", "cache_read", "cache_creation", "cache_creation_1h",
    "output_tokens", "lowered_endpoint",
})


def _settle_function() -> ast.FunctionDef:
    assert gateway.__file__ is not None
    tree = ast.parse(Path(gateway.__file__).read_text())
    (function,) = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                   and node.name == "_settle_gateway_authorization"]
    return function


def _assigned(node: ast.stmt) -> tuple[str, ...]:
    targets: list[ast.expr] = []
    if isinstance(node, ast.Assign):
        targets = list(node.targets)
    elif isinstance(node, ast.AugAssign | ast.AnnAssign):
        targets = [node.target]
    names: list[str] = []
    for target in targets:
        for element in target.elts if isinstance(target, ast.Tuple) else [target]:
            if isinstance(element, ast.Name):
                names.append(element.id)
    return tuple(names)


def _alternatives(value: ast.expr) -> list[tuple[tuple[str, ...], str]]:
    """A conditional expression as its alternatives, each under its test."""
    out: list[tuple[tuple[str, ...], str]] = []
    while isinstance(value, ast.IfExp):
        out.append(((ast.unparse(value.test),), ast.unparse(value.body)))
        value = value.orelse
    out.append((("otherwise",) if out else (), ast.unparse(value)))
    return out


def settle_pricing_statements() -> list[Statement]:
    """Every assignment to a pricing name in the settle function, in source
    order, under the conditions it runs in."""
    found: list[Statement] = []

    def walk(statements: list[ast.stmt], guards: tuple[str, ...]) -> None:
        for node in statements:
            if isinstance(node, ast.If):
                test = ast.unparse(node.test)
                walk(node.body, (*guards, test))
                walk(node.orelse, (*guards, f"not ({test})"))
            elif isinstance(node, ast.Try):
                walk(node.body, guards)
                for handler in node.handlers:
                    walk(handler.body, (*guards, "except"))
                walk(node.orelse, guards)
                walk(node.finalbody, guards)
            elif isinstance(node, ast.With | ast.For | ast.While):
                walk(node.body, guards)
            else:
                names = tuple(name for name in _assigned(node) if name in PRICING_NAMES)
                if not names:
                    continue
                assert isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign) and node.value is not None
                prefix = "+= " if isinstance(node, ast.AugAssign) else ""
                for tests, value in _alternatives(node.value):
                    found.append(Statement(names, (*guards, *tests), prefix + value))

    walk(_settle_function().body, ())
    return found


# Each pricing statement of the settle function, and what keeps an async-v1
# authorization away from it: the requested fact that reads the same field or
# predicate, or PLAIN where it is the ordinary path itself. Matched by the
# assigned names, the conditions, and the start of the assigned expression.
COVERED: list[tuple[Statement, str]] = [
    (Statement(("user_model_pair",), (), "_authorized_user_model_pair(authorization)"), "user_model"),
    # A row whose settle the lease's auditor records (services/fastpath_marked.py):
    # its endpoint is one the row froze, and so is its price, on either wire. The
    # statement reads no price, as a held route's below.
    (Statement(("selected_endpoint",), ("marked_row", "marked_endpoint_id is not None"),
               "_marked_settlement_endpoint(authorization, marked_endpoint_id)"), PLAIN),
    (Statement(("selected_endpoint",), ("marked_row", "otherwise"), "None"), PLAIN),
    (Statement(("selected_endpoint",), ("not (marked_row)",), "_select_authorized_endpoint(authorization, body)"), PLAIN),
    # A route held after authorize. The statement picks which endpoint is booked,
    # never a new price: a settlement on it is charged from the prices frozen at
    # authorize, or from its row when the authorization's fingerprint of them
    # shows the same ones (stage_d.was_sold_at), and an async one is charged from
    # its signed snapshot of the frozen ones without reading the catalog. No
    # requested fact can name it, since the hold comes after authorize. See
    # test_a_held_route_is_charged_alike.
    (Statement(("selected_endpoint",), ("selected_endpoint is None", "not marked_row"),
               "_held_settlement_endpoint(authorization, body, missing_here, success=success)"), PLAIN),
    (Statement(("selected_endpoint",),
               ("selected_endpoint.model_id == POLYPHEMUS_MODEL_ID and body.input_count == 0 and "
                "(body.output_count == 0)",), "replace(selected_endpoint, "), "polyphemus"),
    (Statement(("output_tokens",), (), "body.output_count"), PLAIN),
    (Statement(("service_tier",), ("user_model_pair is not None",), "None"), "user_model"),
    (Statement(("service_tier",), ("otherwise",), "_actual_service_tier_or_error(body.service_tier)"),
     "service_tier"),
    (Statement(("uncached_input", "total_input", "cache_read", "cache_creation"), (),
               "normalized_prompt_accounting(selected_endpoint.provider, body, model_id=selected_endpoint.model_id)"), PLAIN),
    # One-hour cache writes, a subset of cache_creation priced at twice the
    # input rate. See SYNC_ONLY and test_the_one_hour_count_cannot_ride_an_async_settlement.
    (Statement(("cache_creation_1h",), (), "body.cache_creation_1h_count"), SYNC_ONLY),
    (Statement(("uncached_input",), ("user_model_pair is not None",), "total_input"), "user_model"),
    (Statement(("partner_mode",), (),
               "_partner_billing_mode_or_error(requested_model_id=authorization.requested_model_id, "
               "route_type=body.route_type, idempotency_key=authorization.idempotency_key)"), "partner"),
    (Statement(("price_tier_input_tokens",), (),
               "_provider_price_tier_input_tokens(selected_endpoint, body.price_tier_input_tokens)"),
     "private_tier_basis"),
    (Statement(("video_cost",), (), "None"), PLAIN),
    (Statement(("video_cost",), ("success and authorization.video_pricing_snapshot is not None",),
               "video_cost_microdollars(authorization.video_pricing_snapshot, "), "video_cost"),
    (Statement(("billing_snapshot",), (), "billing_pricing_snapshot(authorization)"), PLAIN),
    (Statement(("lowered_endpoint",), (),
               "openai_lowered_ultrafast_endpoint(selected_endpoint, service_tier)"), "service_tier"),
    (Statement(("priced_by_snapshot",), (),
               "billing_snapshot is not None and "
               "(not (selected_endpoint.id in _authorized_endpoint_ids(authorization) and "
               "openai_priority_applies(selected_endpoint, service_tier, at=authorization.created_at)))"),
     "service_tier"),
    (Statement(("actual_cost",), ("video_cost is not None",), "video_cost"), "video_cost"),
    (Statement(("actual_cost",), ("user_model_pair is not None",), "custom_model_cost_microdollars("),
     "user_model"),
    (Statement(("actual_cost",), ("partner_mode is not None",), "partner_cost_microdollars(partner_mode, "),
     "partner"),
    # An Ultrafast route that OpenAI served at a lower tier owes that tier's price.
    (Statement(("actual_cost",), ("lowered_endpoint is not None",),
               "_endpoint_cost_microdollars(lowered_endpoint, uncached_input, output_tokens, "), "service_tier"),
    # The Stage D document and the live catalog are the same formula over
    # prices of the same instant; its two private inputs are covered above.
    (Statement(("actual_cost",), ("priced_by_snapshot and billing_snapshot is not None",),
               "_endpoint_cost_microdollars_from_document(billing_snapshot, selected_endpoint.id, "
               "uncached_input, output_tokens, cache_read_tokens=cache_read, "
               "cache_creation_tokens=cache_creation, cache_creation_1h_tokens=cache_creation_1h, "
               "price_tier_input_tokens=price_tier_input_tokens)"),
     PLAIN),
    (Statement(("actual_cost",), ("otherwise",),
               "_endpoint_cost_microdollars(selected_endpoint, uncached_input, output_tokens, "
               "cache_read_tokens=cache_read, cache_creation_tokens=cache_creation, "
               "cache_creation_1h_tokens=cache_creation_1h, "
               "price_tier_input_tokens=price_tier_input_tokens, effective_at=authorization.created_at, "
               "service_tier=service_tier)"), PLAIN),
    (Statement(("actual_cost",), ("not success",), "0"), REFUND),
    (Statement(("actual_cost",), ("not (not success)", "user_model_pair is not None",
                                  "actual_cost > authorization.estimated_microdollars"),
               "authorization.estimated_microdollars"), "user_model"),
    # The identity for a route that is not a native Batch one, which no async route is.
    (Statement(("actual_cost",), ("not (not success)", "not (user_model_pair is not None)"),
               "_native_batch_cost_or_error(actual_cost, route_type=body.route_type, "), "native_batch"),
    (Statement(("actual_cost",), ("success and authorization.rampart_fee_basis_points",),
               "rampart_charge_microdollars(actual_cost, "),
     "receipt_fee"),
    (Statement(("actual_cost",),
               ("not (success and authorization.rampart_fee_basis_points)",
                "success and authorization.receipt_fee_basis_points > 0 and "
                "(UsageType.for_endpoint(selected_endpoint) == UsageType.CREDITS) and "
                "(user_model_pair is None) and (partner_mode is None)",),
               "signed_receipt_price_microdollars(actual_cost, authorization.receipt_fee_basis_points)"),
     "receipt_fee"),
    (Statement(("actual_cost",), ("success and authorization.custom_model_markup_basis_points > 0",),
               "+= custom_model_markup_micro"), "custom_markup"),
    (Statement(("additional_cost",), (), "body.additional_cost_microdollars"), "tool_cost"),
    (Statement(("actual_cost",), ("authorization.model_id == design_billing.MODEL",), "job.cost"), "tool_cost"),
    (Statement(("actual_cost",), ("authorization.model_id in TRANSCRIPTION_MODELS",
                                  "not transcription_spec.token_billed"), "0"), "tool_cost"),
    (Statement(("actual_cost",), ("authorization.model_id in SPEECH_MODELS", "not speech_spec.token_billed"),
               "0"), "tool_cost"),
    (Statement(("actual_cost",), ("additional_cost",), "+= additional_cost"), "tool_cost"),
    (Statement(("actual_cost",), ("success and authorization.app_markup_basis_points > 0",),
               "+= proposed_app_markup_micro"), "app_markup"),
    (Statement(("actual_cost",), ("success and selected_endpoint.model_id == POLYPHEMUS_MODEL_ID",),
               "min(actual_cost, authorization.estimated_microdollars)"), "polyphemus"),
    (Statement(("actual_cost",), ("not success",), "0"), REFUND),
]

# Every attribute of the authorization the settle function reads, anywhere,
# and the requested fact that reads the same one (or why it is not a price).
AUTHORIZATION_READS: dict[str, str] = {
    "video_pricing_snapshot": "video_cost",
    "user_provided_model_id": "user_model",
    "user_model_prompt_price_microdollars_per_m": "user_model",
    "user_model_completion_price_microdollars_per_m": "user_model",
    "user_model_owner_user_id": "user_model",
    "custom_model_id": "custom_model",
    "custom_model_markup_basis_points": "custom_markup",
    "custom_model_owner_user_id": "custom_markup",
    "requested_model_id": "partner",
    # The partner classifier's key marker, and the native Batch route's.
    "idempotency_key": "partner",
    "native_batch_eligible": "native_batch",
    "receipt_fee_basis_points": "receipt_fee",
    "rampart_fee_basis_points": "receipt_fee",
    "additional_cost_reservation_microdollars": "tool_cost",
    # Fetch, transcription and speech are keyed on the authorized model.
    "model_id": "tool_cost",
    "app_markup_basis_points": "app_markup",
    "app_id": "app_markup",
    "app_owner_user_id": "app_markup",
    "usage_type": "usage_type",
    "settlement": "authority",
    # The plain formula's price instant, which the snapshot freezes at.
    "created_at": PLAIN,
    # A ceiling for the user-model, video, speech, transcription and
    # selector branches above, and a log line; no ordinary charge reads it.
    "estimated_microdollars": PLAIN,
    "id": IDENTITY, "workspace_id": IDENTITY, "key_hash": IDENTITY, "region": IDENTITY, "tags": IDENTITY,
    "credit_reservation_id": IDENTITY, "settled": IDENTITY, "fastpath_envelope": IDENTITY,
    "zero_reap_at": IDENTITY, "finalized_generation_id": IDENTITY, "lease_mark": IDENTITY,
}
# Likewise for the selected endpoint: its id and provider price it by the
# plain formula; its model is read for the selector alone.
ENDPOINT_READS: dict[str, str] = {
    "id": PLAIN, "provider": PLAIN, "model_id": "polyphemus", "price_tiers": "polyphemus",
}


def _reads(base: str) -> set[str]:
    return {node.attr for node in ast.walk(_settle_function())
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == base}


def test_every_pricing_statement_of_the_settle_path_is_assigned_a_fact() -> None:
    """A change to how the settle path prices a request changes this list.
    Assign the new statement the requested fact that keeps it out of async
    settlement (and populate that fact in services/async_settle.requested_facts
    from what the statement reads), then record it in COVERED."""
    found = settle_pricing_statements()
    expected = [statement for statement, _fact in COVERED]
    assert len(found) == len(expected), [s for s in found if not any(
        s.names == e.names and s.guards == e.guards and s.value.startswith(e.value) for e in expected)]
    for seen, (want, covered) in zip(found, COVERED, strict=True):
        assert (seen.names, seen.guards) == (want.names, want.guards), (seen, want)
        assert seen.value.startswith(want.value), (seen, want)
        assert covered in FACTS or covered in (PLAIN, REFUND, SYNC_ONLY), covered
    # The two plain-formula calls take exactly these keywords: a new pricing
    # input needs a fact of its own.
    keywords = {
        ast.unparse(node.func): sorted(keyword.arg or "**" for keyword in node.keywords)
        for node in ast.walk(_settle_function()) if isinstance(node, ast.Call)
        and ast.unparse(node.func) in ("_endpoint_cost_microdollars", "_endpoint_cost_microdollars_from_document")
    }
    assert keywords == {
        "_endpoint_cost_microdollars": ["cache_creation_1h_tokens", "cache_creation_tokens",
                                        "cache_read_tokens", "effective_at",
                                        "price_tier_input_tokens", "service_tier"],
        "_endpoint_cost_microdollars_from_document": ["cache_creation_1h_tokens", "cache_creation_tokens",
                                                      "cache_read_tokens", "price_tier_input_tokens"],
    }
    # Exactly one statement is covered by SYNC_ONLY: the category is not a
    # general way to add a pricing input without a fact.
    assert [statement.names for statement, covered in COVERED if covered == SYNC_ONLY] == [
        ("cache_creation_1h",)]


def test_the_one_hour_count_cannot_ride_an_async_settlement() -> None:
    """What SYNC_ONLY rests on: the async usage contract has no field for the
    one-hour count and refuses unknown fields, and with the count absent or
    zero the settle formula is the plain one a billing snapshot reproduces."""
    from pydantic import ValidationError

    from trusted_router.stage_d import endpoint_cost_microdollars_from_candidate

    assert not any("1h" in name for name in billing.RawUsage.model_fields)
    assert not any("1h" in name for name in billing.Eligibility.model_fields)
    for name in ("cache_creation_1h_input_tokens", "cache_creation_1h_tokens"):
        with pytest.raises(ValidationError):
            billing.RawUsage(input_tokens=1, output_tokens=1, cache_creation_tokens=1, **{name: 1})
    cases = {case["name"]: case for case in json.loads(
        (Path(__file__).parent / "fixtures" / "usage_cost_vectors.json").read_text())}
    mixed = cases["cache-1h-mixed"]
    usage = {key: value for key, value in mixed["usage"].items() if key != "cache_creation_1h_input_tokens"}
    plain = endpoint_cost_microdollars_from_candidate(mixed["candidate"], **usage)
    assert endpoint_cost_microdollars_from_candidate(
        mixed["candidate"], cache_creation_1h_tokens=0, **usage) == plain == cases["cache-1h-zero"]["expected_microdollars"]
    assert mixed["usage"]["cache_creation_1h_input_tokens"] > 0
    assert mixed["expected_microdollars"] > plain


def _route(model_id: str, provider: str, **changes: Any) -> ModelEndpoint:
    return endpoint(id=f"{model_id}@{provider}/prepaid", model_id=model_id, provider=provider, **changes)


# Two authorized routes of different prices; the first has a priority tariff.
SERVED = _route("openai/gpt-5.6-terra", "openai", prompt_price_microdollars_per_million_tokens=2_000_000,
                completion_price_microdollars_per_million_tokens=12_000_000)
FALLBACK = _route("deepseek/billing-v1", "venice", prompt_price_microdollars_per_million_tokens=700_000,
                  completion_price_microdollars_per_million_tokens=900_000)


def _hold_after_authorize(
    env: Any, monkeypatch: pytest.MonkeyPatch, kind: str, *, heartbeat: ModelEndpoint = SERVED, frozen: bool = True,
) -> tuple[dict[str, Any], str]:
    """An async-v1 request served by SERVED, whose two routes are then held and
    repriced a thousandfold. Both wires have the same prices, frozen at authorize.
    One that is not ``frozen`` has only its row's fingerprint of them, takes no
    heartbeat, and finds its routes held at the same prices."""
    routes = (SERVED, FALLBACK)
    streamed = billing.Eligibility(streamed=True)
    snapshot = billing.build_snapshot(routes, streamed)
    raw = billing.RawUsage(input_tokens=1000, output_tokens=100)
    charges = {route.id: billing.evaluate(snapshot, route.id, raw, streamed) for route in routes}
    assert charges[SERVED.id].charge_micro != charges[FALLBACK.id].charge_micro
    body, auth, _key = prepare(env, kind=kind, case={
        "snapshot": snapshot.model_dump(mode="json"), "context": {"streamed": True},
        "raw_usage": raw.model_dump(),
        "selected_endpoint": SERVED.id, "expected_charge_micro": charges[SERVED.id].charge_micro,
        "expected_normalized_usage": charges[SERVED.id].usage.model_dump(), "reservation_estimate_micro": 100_000,
    }, authorize={
        "pricing_snapshot": canonical_pricing_snapshot(endpoint_pricing_document(routes)), "stage_d_reason": "ok",
        "stage_d_prompt_tokens": 1000, "stage_d_max_output_tokens": 200,
    } if frozen else {
        # In the order of the row's candidates, which prepare takes from the snapshot.
        "candidate_tariffs": tariffs(next(route for route in routes if route.id == each.endpoint_id)
                                     for each in snapshot.candidates),
        "stage_d_reason": "boot_not_accepted",
    })
    if frozen:
        now = datetime.now(UTC)
        accepted = env[0].heartbeat_gateway_typed(
            authorization_id=auth.id, seq=1, started_at=now, selected_endpoint_id=heartbeat.id,
            usage={"input_tokens": 1000, "output_tokens": 50, "cache_read_input_tokens": 0,
                   "cache_creation_input_tokens": 0, "price_tier_input_tokens": 0, "reasoning_tokens": 0},
            heartbeat_hash="held-route", stream=True, grace_seconds=60, now=now,
        )
        assert accepted.accepted, accepted
    stored = env[0].get_gateway_authorization(auth.id)
    assert stored.selected_endpoint_id == (heartbeat.id if frozen else None)
    assert (billing_pricing_snapshot(stored) is not None) is frozen
    held = {}
    for route in routes:
        monkeypatch.delitem(MODEL_ENDPOINTS, route.id, raising=False)
        monkeypatch.delitem(MODELS, route.model_id, raising=False)
        held[route.id] = (
            Model(id=route.model_id, name="held", provider=route.provider, context_length=1_000_000),
            route if not frozen else replace(
                route, price_tiers=(),
                prompt_price_microdollars_per_million_tokens=route.prompt_price_microdollars_per_million_tokens * 1000,
                completion_price_microdollars_per_million_tokens=(
                    route.completion_price_microdollars_per_million_tokens * 1000),
            ),
        )
    # A real delisting of either model must not answer for the held table.
    monkeypatch.setattr(catalog_registry, "DELISTED_CHAT_SETTLEMENT_ROUTES", {})
    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", held)
    return body, auth.id


def _settle_older_wire(env: Any, body: dict[str, Any], kind: str, **changes: Any) -> dict[str, Any]:
    copy = GatewaySettleRequest(**{**json.loads(row_for(env, body).settle_body), **changes})
    result: dict[str, Any] = gateway._settle_gateway_authorization(copy, success=kind == "settle", settings=env[3])
    return result["data"]


@pytest.mark.parametrize("kind", ["settle", "refund"])
@pytest.mark.parametrize("wire", ["async", "older"])
@pytest.mark.parametrize("frozen", [True, False], ids=["frozen", "fingerprint"])
def test_a_held_route_is_charged_alike(
    env: Any, monkeypatch: pytest.MonkeyPatch, wire: str, kind: str, frozen: bool,
) -> None:
    """What PLAIN rests on for _held_settlement_endpoint: whichever wire the
    terminal takes, the charge is the one the request was sold at."""
    body, aid = _hold_after_authorize(env, monkeypatch, kind, frozen=frozen)
    expected = body["terminal"]["charge_micro"]
    assert (expected > 0) is (kind == "settle")
    told = env[0].get_gateway_authorization(aid).candidate_tariffs
    assert (told is None) is frozen
    if wire == "async":
        assert call(env, body).status_code == 202
        _drain_async()
    else:
        assert _settle_older_wire(env, body, kind)["cost_microdollars"] == expected
    booked = env[0].get_gateway_authorization(aid)
    assert booked.settled and booked.finalized_cost_microdollars == expected
    assert booked.candidate_tariffs == told


def test_neither_wire_settles_a_held_route_at_the_priority_tier(
    env: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Priority is priced from the catalog. The async wire hands it back to the
    older one, which leaves it to a revision that still lists the route."""
    body, aid = _hold_after_authorize(env, monkeypatch, "settle")
    assert gateway.openai_priority_applies(
        SERVED, "priority", at=env[0].get_gateway_authorization(aid).created_at)
    with pytest.raises(HTTPException) as refused:
        _settle_older_wire(env, body, "settle", service_tier="priority")
    assert refused.value.status_code == 503
    body["observed"]["service_tier"] = "priority"
    answer = json.loads(call(env, body).body)["data"]
    assert answer["acceptance"]["status"] == "sync_required"
    assert not env[1].settle_outbox and not env[0].get_gateway_authorization(aid).settled
    # The tier is the only obstacle.
    body["observed"]["service_tier"] = None
    assert _settle_older_wire(env, body, "settle")["cost_microdollars"] == body["terminal"]["charge_micro"]


def test_a_held_route_the_heartbeat_disagrees_with_is_charged_only_its_own_frozen_price(
    env: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one difference: the older wire waits (503) when a heartbeat recorded
    the other authorized route. The async one has never compared them, on a
    listed route either; it charges the frozen price of the route its terminal
    names."""
    body, aid = _hold_after_authorize(env, monkeypatch, "settle", heartbeat=FALLBACK)
    with pytest.raises(HTTPException) as refused:
        _settle_older_wire(env, body, "settle")
    assert refused.value.status_code == 503 and not env[0].get_gateway_authorization(aid).settled
    assert call(env, body).status_code == 202
    _drain_async()
    assert env[0].get_gateway_authorization(aid).finalized_cost_microdollars == body["terminal"]["charge_micro"]


def test_every_input_of_the_settle_path_is_assigned_a_fact() -> None:
    """A new authorization or endpoint attribute read by the settle function
    is a possible new price input: classify it here."""
    assert _reads("authorization") == set(AUTHORIZATION_READS)
    assert _reads("selected_endpoint") == set(ENDPOINT_READS)
    for covered in (*AUTHORIZATION_READS.values(), *ENDPOINT_READS.values()):
        assert covered in FACTS or covered in (PLAIN, IDENTITY), covered


def _covering_facts() -> set[str]:
    return {covered for covered in (
        *(fact for _statement, fact in COVERED), *AUTHORIZATION_READS.values(), *ENDPOINT_READS.values(),
    ) if covered in FACTS}


# ------------------------------------------- each fact, where the settle path's is --

SETTINGS = settings(async_settle_decide_route=True)
RUNTIME = runtime()


ORDINARY = _route("deepseek/billing-v1", "venice")


def _body(model: str, **changes: Any) -> GatewayAuthorizeRequest:
    return GatewayAuthorizeRequest(**{"api_key_hash": "key-v1", "model": model,
                                      "route_type": "chat.completions", **changes})


def _authorization(model: str, **changes: Any) -> GatewayAuthorization:
    """An authorization as authorize writes it for this requested model."""
    return replace(authorization(), requested_model_id=model, **changes)


def _answer(body: GatewayAuthorizeRequest, auth: GatewayAuthorization, routes: list[ModelEndpoint],
            *, typed: bool = True, federated: bool = False, leased: bool = True) -> dict[str, Any]:
    if leased and body.route_type == "messages":
        # Only one that a lease admitted has its prices frozen, and gets a ticket (step 15).
        auth = replace(auth, stage_d_reason=MESSAGES_SNAPSHOT_REASON)
    return authorize_additions(request=request(RUNTIME), body=body, authorization=auth, endpoints=routes,
                               settings=SETTINGS, typed=typed, federated=federated, replay=False,
                               effective_at=None)


def _facts(body: GatewayAuthorizeRequest, auth: GatewayAuthorization,
           routes: list[ModelEndpoint]) -> billing.Eligibility:
    return requested_facts(body=body, authorization=auth, endpoints=routes, typed=True, federated=False)


def _fugu() -> ModelEndpoint:
    (provider, model_id), = PRIVATE_PRICE_TIER_BASIS_PROVIDER_MODELS
    return _route(model_id, provider, price_tiers=(
        PriceTier(272_000, 5_000_000, 30_000_000, 500_000), PriceTier(None, 10_000_000, 45_000_000, 1_000_000)))


class Witness(NamedTuple):
    """An otherwise ordinary authorization for which the settle path's own
    predicate holds: the body, the authorization, its candidates, and that
    predicate evaluated by the settle path's names."""
    body: GatewayAuthorizeRequest
    authorization: GatewayAuthorization
    routes: list[ModelEndpoint]
    settle_predicate: bool


def _witnesses() -> dict[str, list[Witness]]:
    model = ORDINARY.model_id
    plain_body, plain = _body(model), _authorization(model)
    selector = _route(POLYPHEMUS_MODEL_ID, "telluvian")
    fugu = _fugu()
    user = _authorization(model, user_provided_model_id="um-1", user_provided_model_revision=1,
                          user_model_prompt_price_microdollars_per_m=1, user_model_owner_user_id="owner",
                          user_model_completion_price_microdollars_per_m=1)
    top_level = _body(PARASAIL_LIBERTY_2_0_MODEL_ID, route_type=PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE)
    internal_route = PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX + "panel"
    internal = _authorization(model, idempotency_key=PARASAIL_LIBERTY_2_0_IDEMPOTENCY_PREFIX + "1")
    speech, transcription = next(iter(SPEECH_MODELS)), next(iter(TRANSCRIPTION_MODELS))

    def partner(body: GatewayAuthorizeRequest, auth: GatewayAuthorization) -> bool:
        return gateway._partner_billing_mode_or_error(
            requested_model_id=auth.requested_model_id, route_type=body.route_type,
            idempotency_key=auth.idempotency_key) is not None

    return {
        "video_cost": [Witness(plain_body, replace(plain, video_pricing_snapshot="{}"), [ORDINARY], True)],
        "user_model": [Witness(plain_body, user, [ORDINARY], gateway._authorized_user_model_pair(user) is not None)],
        "custom_model": [Witness(plain_body, replace(plain, custom_model_id="cm-1"), [ORDINARY], True)],
        "custom_markup": [Witness(plain_body, replace(plain, custom_model_markup_basis_points=1), [ORDINARY], True)],
        "partner": [
            Witness(top_level, _authorization(PARASAIL_LIBERTY_2_0_MODEL_ID), [ORDINARY],
                    partner(top_level, _authorization(PARASAIL_LIBERTY_2_0_MODEL_ID))),
            Witness(_body(model, route_type=internal_route), internal, [ORDINARY],
                    partner(_body(model, route_type=internal_route), internal)),
        ],
        "native_batch": [Witness(plain_body, replace(plain, native_batch_eligible=True), [ORDINARY], True)],
        "receipt_fee": [
            Witness(plain_body, replace(plain, receipt_fee_basis_points=1), [ORDINARY], True),
            Witness(plain_body, replace(plain, rampart_fee_basis_points=550), [ORDINARY], True),
        ],
        "tool_cost": [
            Witness(plain_body, replace(plain, additional_cost_reservation_microdollars=1), [ORDINARY], True),
            Witness(plain_body, replace(plain, model_id=FETCH_MODEL_ID), [ORDINARY], True),
            Witness(plain_body, replace(plain, model_id=gateway.design_billing.MODEL), [ORDINARY], True),
            Witness(plain_body, replace(plain, model_id=speech), [ORDINARY], speech in gateway.SPEECH_MODELS),
            Witness(plain_body, replace(plain, model_id=transcription), [ORDINARY],
                    transcription in gateway.TRANSCRIPTION_MODELS),
        ],
        "app_markup": [Witness(plain_body, replace(plain, app_markup_basis_points=1), [ORDINARY], True)],
        "usage_type": [Witness(plain_body, replace(plain, usage_type=UsageType.BYOK), [ORDINARY], True)],
        "authority": [Witness(plain_body, replace(plain, settlement="deferred_home"), [ORDINARY], True)],
        "service_tier": [Witness(_body(model, service_tier="priority"), plain, [ORDINARY],
                                 gateway._actual_service_tier_or_error("priority") == "priority")],
        "polyphemus": [Witness(plain_body, plain, [ORDINARY, selector],
                               selector.model_id == gateway.POLYPHEMUS_MODEL_ID)],
        "private_tier_basis": [Witness(plain_body, plain, [ORDINARY, fugu],
                                       gateway._provider_price_tier_input_tokens(fugu, 7) == 7)],
    }


@pytest.mark.parametrize("route", ASYNC_ROUTES)
def test_the_witnesses_start_from_an_eligible_authorization(route: str) -> None:
    model = ORDINARY.model_id
    answer = _answer(_body(model, route_type=route), _authorization(model), [ORDINARY])
    assert answer["async_eligible"] is True and "settlement_ticket" in answer
    assert billing.exclusion(_facts(_body(model), _authorization(model), [ORDINARY])) is None
    assert gateway._provider_price_tier_input_tokens(ORDINARY, 7) is None


def test_every_covering_fact_has_a_witness() -> None:
    assert _covering_facts() == set(_witnesses())


@pytest.mark.parametrize("route", ASYNC_ROUTES)
@pytest.mark.parametrize("fact", sorted(_witnesses()))
def test_a_fact_is_true_where_the_settle_paths_predicate_is_and_answers_false_only(fact: str, route: str) -> None:
    assert _answer(_body(ORDINARY.model_id, route_type=route),
                   _authorization(ORDINARY.model_id), [ORDINARY])["async_eligible"] is True
    for witness in _witnesses()[fact]:
        if witness.body.route_type == "chat.completions":
            witness = witness._replace(body=witness.body.model_copy(update={"route_type": route}))
        assert witness.settle_predicate is True, fact
        facts = _facts(witness.body, witness.authorization, witness.routes)
        value = getattr(facts, fact)
        ordinary = getattr(billing.Eligibility(), fact)
        assert value != ordinary, (fact, value)
        # The fact alone excludes: every other is at its ordinary value, bar
        # the route of a partner request, which is not an async route either.
        others = {name for name in FACTS - {fact, "streamed"} if getattr(facts, name) != getattr(
            billing.Eligibility(route_type=route), name)}
        assert others <= ({"route_type"} if fact == "partner" else set()), (fact, others)
        assert billing.exclusion(facts.model_copy(update={"route_type": "chat.completions"})) == REASONS.get(
            fact, fact)
        assert _answer(witness.body, witness.authorization, witness.routes) == FALSE_ONLY, fact


@pytest.mark.parametrize("requested_tier", [None, "default"])
def test_observed_priority_tier_forces_synchronous_settlement(
    requested_tier: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An omitted or default requested tier stays async eligible at authorize;
    an observed priority tier at settle is excluded by observed facts and
    forces synchronous settlement (async_settle_handler._handle)."""
    from tests.test_async_settle_handler import WIRE, _env_context, call, prepare

    model = ORDINARY.model_id
    for route in ASYNC_ROUTES:
        body = _body(model, route_type=route, service_tier=requested_tier)
        auth = _authorization(model)
        facts = _facts(body, auth, [ORDINARY])
        assert facts.service_tier == requested_tier
        assert billing.exclusion(facts) is None
        answer = _answer(body, auth, [ORDINARY])
        assert answer["async_eligible"] is True and "settlement_ticket" in answer

    observed = _facts(
        _body(model, service_tier=requested_tier), _authorization(model), [ORDINARY],
    ).model_copy(update={"service_tier": "priority"})
    assert gateway._actual_service_tier_or_error("priority") == "priority"
    assert billing.exclusion(observed) == "service_tier"

    case = {
        "snapshot": WIRE["billing_snapshot"],
        "context": {"service_tier": requested_tier},
        "raw_usage": WIRE["raw_usage"],
        "selected_endpoint": WIRE["billing_snapshot"]["candidates"][0]["endpoint_id"],
        "expected_normalized_usage": WIRE["terminal"]["usage"],
        "expected_charge_micro": 2,
    }
    with _env_context(monkeypatch) as env:
        settle_body, _auth, _key = prepare(env, case=case)
        settle_body["observed"]["service_tier"] = "priority"
        forced_sync = call(env, settle_body, monkeypatch=monkeypatch)
        assert forced_sync.status_code == 200
        payload = json.loads(forced_sync.body)["data"]
        assert payload["acceptance"]["status"] == "sync_required"
        assert payload["reason"] == "unsupported_cohort"
        assert not env[1].settle_outbox

        settle_body["observed"]["service_tier"] = requested_tier
        accepted = call(env, settle_body, monkeypatch=monkeypatch)
        assert accepted.status_code == 202
        assert env[1].settle_outbox


@pytest.mark.live_catalog
def test_the_private_tier_basis_fact_is_the_settle_paths_own_condition() -> None:
    """For every Credits endpoint: the fact is true exactly when
    _provider_price_tier_input_tokens would read the provider's basis."""
    private = 0
    for route in MODEL_ENDPOINTS.values():
        if str(route.usage_type) != "Credits":
            continue
        reads_basis = gateway._provider_price_tier_input_tokens(route, 123) is not None
        facts = _facts(_body(ORDINARY.model_id), _authorization(ORDINARY.model_id), [ORDINARY, route])
        assert facts.private_tier_basis is reads_basis, route.id
        private += reads_basis
    fugu = _fugu()
    assert gateway._provider_price_tier_input_tokens(fugu, 123) == 123
    assert _facts(_body(fugu.model_id), _authorization(fugu.model_id), [fugu]).private_tier_basis is True
    assert private <= 5  # a pinned contract, not a class of providers


# ------------------------------------------------------------ over the catalog --

def _programs() -> set[str]:
    """The catalog's programs, meta-routers, private aliases and internal models."""
    return (set(META_MODEL_IDS) | set(PRIVATE_PROXY_MODEL_TARGETS)
            | {model.id for model in MODELS.values() if model.internal_only})


def _spellings() -> set[str]:
    """Every model string a request can name: catalog ids, alias keys and
    targets, the nyte/ spelling of a router id, a bare OpenAI name, and each
    with a variant or dated suffix that routing strips."""
    names = {*MODELS, *routing.ROUTING_MODEL_ALIAS_TARGETS, *routing.ROUTING_MODEL_ALIAS_TARGETS.values()}
    names |= {"nyte/" + name.removeprefix(ROUTER_MODEL_NAMESPACE) for name in names
              if name.startswith(ROUTER_MODEL_NAMESPACE)}
    names |= {name.removeprefix("openai/") for name in MODELS if name.startswith("openai/")}
    names |= {"trustedrouter/auto-routing", "nyte/auto-routing"}
    return names | {name + suffix for name in names for suffix in (*routing._VARIANT_SUFFIXES, "-2026-01-01")}


def _routing_reads_as_a_pool(name: str) -> bool | None:
    """Routing's own answer for one requested string: True when it resolves to
    anything but the one catalog model it names (a meta-router, program, tier
    or private alias), None when routing refuses the string outright."""
    canonical = routing.canonical_model_id(name)
    try:
        ids, overrides = routing._requested_model_ids({"model": name}, SETTINGS)
    except HTTPException:
        return None
    return ids != [canonical] or bool(overrides.get("pool_model_ids")) or overrides.get("usage") == "Credits"


def test_every_program_routing_knows_is_a_program_name() -> None:
    """Whatever routing resolves a requested string to: when that is a
    program, meta-router or private alias (by the catalog's own sets, or by
    routing expanding it to other models), the name rule says so. Over every
    spelling of every catalog id and alias."""
    programs = _programs()
    assert len(programs) >= 60
    # The namespace holds them all, save the partner model the rule names.
    assert {name for name in programs if not names_router_model(name)} == {PARASAIL_LIBERTY_2_0_MODEL_ID}
    assert PROGRAM_MODEL_PREFIXES == (ROUTER_MODEL_NAMESPACE, PARASAIL_LIBERTY_2_0_MODEL_ID)
    seen = {"program": 0, "ordinary": 0, "refused": 0}
    for name in sorted(_spellings()):
        canonical = routing.canonical_model_id(name)
        pool = _routing_reads_as_a_pool(name)
        is_program = canonical in programs or names_router_model(canonical) or bool(pool)
        if is_program:
            assert names_program_model(name), (name, canonical)
            seen["program"] += 1
        elif pool is None:
            seen["refused"] += 1
        else:
            # An ordinary model, by every spelling: never taken for a program.
            assert not names_program_model(name), (name, canonical)
            seen["ordinary"] += 1
        # The rule is exactly its two prefixes over the folded, router-canonical name.
        folded = name.strip().lower()
        assert names_program_model(name) is routing.canonical_router_model_id(folded).startswith(
            PROGRAM_MODEL_PREFIXES), name
    assert seen["program"] >= 200 and seen["ordinary"] >= 1_000, seen


def test_no_requestable_name_the_settle_path_prices_specially_is_async_eligible() -> None:
    """For every spelling, as the model and as a fallback of an ordinary one,
    on all async routes: when the settle path's partner classifier answers
    for it (or refuses its markers), or it is a program, the answer is false
    only. An ordinary name stays eligible, so this cannot pass by excluding
    everything."""
    programs = _programs()
    eligible = excluded = answered = 0
    for index, name in enumerate(sorted(_spellings())):
        canonical = routing.canonical_model_id(name)
        special = canonical in programs or names_router_model(canonical) or bool(_routing_reads_as_a_pool(name))
        for route in ASYNC_ROUTES:
            auth, plain = _authorization(name), _authorization(ORDINARY.model_id)
            try:
                partner = gateway._partner_billing_mode_or_error(
                    requested_model_id=auth.requested_model_id, route_type=route,
                    idempotency_key=auth.idempotency_key) is not None
            except HTTPException:
                partner = True  # authorize refuses the request itself
            as_model = _body(name, route_type=route)
            as_fallback = _body(ORDINARY.model_id, route_type=route, models=[name])
            if special or partner:
                assert _answer(as_model, auth, [ORDINARY]) == FALSE_ONLY, (name, route)
                excluded += 1
            else:
                assert billing.exclusion(_facts(as_model, auth, [ORDINARY])) is None, (name, route)
                eligible += 1
            if special:
                assert _answer(as_fallback, plain, [ORDINARY]) == FALSE_ONLY, (name, route)
            else:
                assert billing.exclusion(_facts(as_fallback, plain, [ORDINARY])) is None, (name, route)
            if not (special or partner) and index % 11 == 0:
                # The whole answer for a sample of the ordinary names (the
                # facts above decide it; signing each one costs seconds).
                assert _answer(as_model, auth, [ORDINARY])["async_eligible"] is True, (name, route)
                assert _answer(as_fallback, plain, [ORDINARY])["async_eligible"] is True, (name, route)
                answered += 1
    assert eligible >= 2_000 and excluded >= 400 and answered >= 150, (eligible, excluded, answered)


@pytest.mark.parametrize("key", [PARASAIL_LIBERTY_2_0_IDEMPOTENCY_PREFIX + "1", "partner:other", None])
def test_a_partner_marker_never_reaches_an_async_answer(key: str | None) -> None:
    """The partner classifier reads the requested model, the route and the
    idempotency key. On an async route it answers none, or refuses the
    markers (authorize then refuses the request); the fact reads the same
    function, so a marker it would honour is never eligible."""
    for name in (ORDINARY.model_id, PARASAIL_LIBERTY_2_0_MODEL_ID, "Parasail/Liberty-2.0"):
        for route in (*ASYNC_ROUTES, PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
                      PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX + "panel"):
            auth = _authorization(name, idempotency_key=key)
            try:
                mode = gateway._partner_billing_mode_or_error(
                    requested_model_id=name, route_type=route, idempotency_key=key)
            except HTTPException:
                mode = "refused"
            answer = _answer(_body(name, route_type=route), auth, [ORDINARY])
            if mode is not None or route not in ASYNC_ROUTES or names_program_model(name):
                assert answer == FALSE_ONLY, (name, route, key)
            else:
                assert answer["async_eligible"] is True, (name, route, key)


@pytest.mark.live_catalog
@pytest.mark.parametrize("route_type", ASYNC_ROUTES)
def test_no_endpoint_the_settle_path_prices_specially_is_async_eligible(route_type: str) -> None:
    """For every Credits endpoint in the catalog, authorized as its own
    model's request: when the settle path would read a private tier basis for
    it, treat it as the selector, meter its model as a tool or media request,
    or it carries a request fee, the answer is false only; every other
    endpoint of an ordinary model is eligible."""
    programs = _programs()
    eligible = excluded = 0
    special_models = {FETCH_MODEL_ID, *TRANSCRIPTION_MODELS, *SPEECH_MODELS}
    for route in MODEL_ENDPOINTS.values():
        if str(route.usage_type) != "Credits":
            continue
        special = (
            gateway._provider_price_tier_input_tokens(route, 1) is not None
            or route.model_id == gateway.POLYPHEMUS_MODEL_ID
            or route.model_id == gateway.FETCH_MODEL_ID
            or route.model_id == gateway.design_billing.MODEL
            or route.model_id in gateway.TRANSCRIPTION_MODELS or route.model_id in gateway.SPEECH_MODELS
            or route.request_price_microdollars != 0
            or route.model_id in programs or names_router_model(route.model_id)
        )
        answer = _answer(_body(route.model_id, route_type=route_type), _authorization(route.model_id, model_id=route.model_id), [route])
        # Among an ordinary request's candidates too.
        beside = _answer(_body(ORDINARY.model_id, route_type=route_type),
                         _authorization(ORDINARY.model_id, model_id=ORDINARY.model_id), [ORDINARY, route])
        if special:
            assert answer == FALSE_ONLY, route.id
            if route.model_id not in special_models and route.model_id not in programs:
                assert beside == FALSE_ONLY, route.id
            excluded += 1
        else:
            assert answer["async_eligible"] is True, route.id
            assert beside["async_eligible"] is True, route.id
            eligible += 1
    # It cannot pass empty, and what is left out stays a class of its own, however
    # many routes the catalog has today.
    assert eligible >= 500 and 1 <= excluded <= 0.1 * eligible, (eligible, excluded)


def test_a_tool_or_media_model_is_not_a_chat_model() -> None:
    """Why the edge composes no such request: the models the settle path
    meters as tool or media requests are served on their own routes, and
    the chat resolver refuses each."""
    for model_id in (FETCH_MODEL_ID, gateway.design_billing.MODEL, *TRANSCRIPTION_MODELS, *SPEECH_MODELS):
        model = MODELS.get(model_id)
        assert model is None or not model.supports_chat, model_id


@pytest.mark.live_catalog
@pytest.mark.parametrize("tokens", [0, 1, 11, 12, 1234, 32000])
def test_decide_catalog_input_only_price_matches_settle(tokens: int) -> None:
    hosted = [e for e in MODEL_ENDPOINTS.values() if MODELS[e.model_id].supports_decide
              and not MODELS[e.model_id].supports_chat]
    assert hosted
    for candidate in hosted:
        if UsageType.for_endpoint(candidate) != UsageType.CREDITS:
            auth = _authorization(candidate.model_id, usage_type=UsageType.BYOK)
            assert _answer(_body(candidate.model_id, route_type="decide"), auth, [candidate]) == FALSE_ONLY
            continue
        assert candidate.completion_price_microdollars_per_million_tokens == 0
        auth = _authorization(candidate.model_id, model_id=candidate.model_id)
        reply = _answer(_body(candidate.model_id, route_type="decide", max_output_tokens=1), auth, [candidate])
        assert reply["async_eligible"] is True
        snapshot = billing.parse_snapshot(json.dumps(reply["billing_snapshot"]))
        raw = billing.RawUsage(input_tokens=tokens, output_tokens=0)
        frozen = billing.evaluate(snapshot, candidate.id, raw, billing.Eligibility(route_type="decide"))
        assert frozen.charge_micro == gateway._endpoint_cost_microdollars(candidate, tokens, 0)
        # The vendor does not meter output; its zero rate remains zero.
        assert frozen.charge_micro == gateway._endpoint_cost_microdollars(candidate, tokens, 1)


@pytest.mark.parametrize("streamed", [False, True], ids=["non-stream", "stream"])
def test_messages_authorize_additions_and_image_modalities(
    monkeypatch: pytest.MonkeyPatch, streamed: bool,
) -> None:
    """authorize_additions issues a ticket for messages only when the row's own
    stage_d_reason is MESSAGES_SNAPSHOT_REASON, sets streamed from the request,
    and treats messages like chat for image input modalities."""
    from trusted_router.async_settle_ticket import verify_ticket
    from trusted_router.detached_jws import b64decode
    from trusted_router.services import async_settle as async_settle_mod
    from trusted_router.services.async_settle import modalities_keep_a_ticket

    pinned_now = 1_792_368_000
    monkeypatch.setattr(async_settle_mod.time, "time", lambda: pinned_now)
    model = ORDINARY.model_id
    body = _body(model, route_type="messages", stream=streamed)

    # Without MESSAGES_SNAPSHOT_REASON, messages gets async_eligible=False only.
    for reason in (None, "route", "not_streaming", "ok", "leased_not_streaming"):
        auth_off = _authorization(model, stage_d_reason=reason)
        assert _answer(body, auth_off, [ORDINARY], leased=False) == FALSE_ONLY, reason

    # With MESSAGES_SNAPSHOT_REASON, a ticket is issued with streamed matching the request.
    auth_on = _authorization(model, stage_d_reason=MESSAGES_SNAPSHOT_REASON)
    ans = _answer(body, auth_on, [ORDINARY], leased=False)
    assert ans["async_eligible"] is True and "settlement_ticket" in ans
    raw_claims = json.loads(b64decode(ans["settlement_ticket"].split(".")[1]))
    claims = verify_ticket(
        ans["settlement_ticket"],
        [RUNTIME.signer.trusted],
        {
            **raw_claims,
            "authorization_id": auth_on.id,
            "workspace_id": auth_on.workspace_id,
            "key_id": auth_on.key_hash,
            "reservation_id": auth_on.credit_reservation_id,
            "invocation_nonce": auth_on.invocation_nonce,
            "route_type": "messages",
            "streamed": streamed,
            "snapshot_hash": billing.canonical_hash(billing.parse_snapshot(json.dumps(ans["billing_snapshot"]))),
            "journal_region": RUNTIME.effective_journal_region,
            "epoch": RUNTIME.epoch,
            "iss": RUNTIME.signer.trusted.iss,
            "aud": "router-settlement",
            "async_eligible": True,
        },
        now=pinned_now,
    )
    assert claims.route_type == "messages" and claims.streamed is streamed

    # modalities_keep_a_ticket treats messages as chat (False = keeps a ticket allowed).
    img_off = SETTINGS.model_copy(update={"async_settle_image_input": False})
    img_on = SETTINGS.model_copy(update={"async_settle_image_input": True})
    assert modalities_keep_a_ticket(_body(model, route_type="messages"), img_off) is False
    assert modalities_keep_a_ticket(_body(model, route_type="messages", input_modalities=["text", "image"]), img_off) is True
    assert modalities_keep_a_ticket(_body(model, route_type="messages", input_modalities=["text", "image"]), img_on) is False
    assert modalities_keep_a_ticket(_body(model, route_type="messages", input_modalities=["text", "audio"]), img_on) is True
