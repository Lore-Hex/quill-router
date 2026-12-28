"""Synthetic-match request generator for the older settle/refund wire.

Covers `GatewaySettleRequest` as counted by `shape_counts.older_settle_signature`,
plus the inverse from a signature back to a concrete case and a gap checker
against `metric=settle_shapes` count lines.

Scope: a later harness runs every case through today's Python settle handler
and through the new handler on an authorization built for the case, and
compares what each writes. The new handler takes over only token-priced
`chat.completions`, `messages`, and `responses` completions. Video, speech,
transcription, fetch, design, the select route, and anything with a receipt
fee or surcharge stay with Python and are passed over. This module defines
only deterministic request inputs, fixture requirements, signature inversion,
and count-line gap reading.
"""

from __future__ import annotations

import copy
import itertools
import json
import math
import re
import types
import typing
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import ValidationError

from tests.terminal_corpus import count_lines
from trusted_router.catalog_data import PARASAIL_LIBERTY_2_0_MODEL_ID
from trusted_router.design_billing import MODEL as DESIGN_MODEL_ID
from trusted_router.design_billing import ROUTE as DESIGN_ROUTE_TYPE
from trusted_router.image_generation import FIXED_IMAGE_PRICES_MICRODOLLARS
from trusted_router.partner_billing import (
    PARASAIL_LIBERTY_2_0_IDEMPOTENCY_PREFIX,
    PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX,
    PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
)
from trusted_router.polyphemus import MODEL_ID as POLYPHEMUS_MODEL_ID
from trusted_router.pricing import customer_fixed_price_microdollars
from trusted_router.provider_contracts import SAKANA_FUGU_MODEL_ID
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.services import shape_counts
from trusted_router.speech import SPEECH_MODELS
from trusted_router.transcription import TRANSCRIPTION_MODELS
from trusted_router.web_fetch import FETCH_MODEL_ID, FETCH_ROUTE_TYPE

AUTH_ID = "$auth"
EQUAL_REQUEST_AUTH_ID = "gwa-corpus-req-eq-auth"
FIRST_ENDPOINT = "$first"
OTHER_ENDPOINT = "$other"
FIRST_MODEL = "$first_model"
OTHER_MODEL = "$other_model"
UNAUTHORIZED_ENDPOINT = "unauthorized/model@provider/prepaid"
UNAUTHORIZED_MODEL = "unauthorized/model"
EXTRA_FIELD = "_extra"
SETTLEMENT_TICKET_FIELD = "settlement_ticket"
SETTLEMENT_TICKET_VALUE = "ignored-older-wire-ticket"

# Authorization hold placeholders carried on `StandInAuthorization.estimated_microdollars`.
# `older_replay._hold_microdollars` builds concrete holds from fixture metadata
# without inspecting `case.body`:
#   - explicit `authorization_requirement.estimated_microdollars` when set
#     (user-model, selector, and video reservation hold boundaries)
#   - fixed protocol holds for design (`JUICE_V1.hold`) and fetch (`FETCH_PRICE_MICRODOLLARS`)
#   - `DEFAULT_HOLD`: `DEFAULT_HOLD_MICRODOLLARS` (an ordinary covering hold)
#   - `CHARGE_UNDER_HOLD`, `CHARGE_AT_HOLD`, `CHARGE_OVER_HOLD`: `base + 1`,
#     `base`, and `base - 1` around `DEFAULT_HOLD_BOUNDARY_BASE_MICRODOLLARS`
#     (matching the 100k/10k catalog hold boundary cases on the primary endpoint)
# The three hold cases share one shape signature and remain three distinct
# cases in `generate_cases()`.
DEFAULT_HOLD = "$hold"
CHARGE_UNDER_HOLD = "$charge_under_hold"
CHARGE_AT_HOLD = "$charge_at_hold"
CHARGE_OVER_HOLD = "$charge_over_hold"

INT64_MAX = 2**63 - 1
INT64_OVER = 2**63
CACHE_CREATION_CLAMP_CAP = 100
PROMPT_CLAMP_TOTAL = 100
TIER_272K_THRESHOLD = 272_000
ADDITIONAL_COST_RESERVATION = 5_000
VIDEO_OUTPUT_TOKEN_LIMIT = 100_000
VIDEO_RESERVATION_TEST_TOKENS = 1_000
VIDEO_RESERVATION_TEST_COST = 7_385
USER_MODEL_HOLD_TEST_COST = 120_000
SELECTOR_HOLD_TEST_COST = 5_000

Kind = Literal["settle", "refund"]
EndpointRelation = Literal["first", "other", "none"]
HoldRelation = Literal["default", "under", "at", "over"]

HOLD_PLACEHOLDERS: dict[HoldRelation, str] = {
    "default": DEFAULT_HOLD,
    "under": CHARGE_UNDER_HOLD,
    "at": CHARGE_AT_HOLD,
    "over": CHARGE_OVER_HOLD,
}


class _UnsetType:
    """Sentinel marking a field omitted from the JSON body (class '-')."""

    def __repr__(self) -> str:
        return "UNSET"


UNSET: Any = _UnsetType()

# Counted fields of GatewaySettleRequest in schema order (every field except
# shape_counts.OLDER_SKIPPED).
COUNTED_FIELDS: tuple[str, ...] = tuple(
    name
    for name in GatewaySettleRequest.model_fields
    if name not in shape_counts.OLDER_SKIPPED
)
FIELD_INDEX: dict[str, int] = {name: index for index, name in enumerate(COUNTED_FIELDS)}

# Field-specific representatives tried ahead of generic `CANDIDATES` for fields
# validated by the handler beyond `GatewaySettleRequest`. Citations point to the
# handler checks each representative corresponds to.
PREFERRED_REPRESENTATIVES: dict[tuple[str, str], Any] = {
    # routes/internal/gateway.py:4647,6776-6790 (_actual_service_tier_or_error)
    ("service_tier", "p"): "default",
    # routes/internal/gateway.py:6380-6391, client_context.py:156-163, schemas.py:624-645
    ("client", "p"): {"v": 1, "source": "tr", "sdk": "tr-py", "attempt": 1},
    # routes/internal/gateway.py:6393-6398, client_context.py:153,166-170
    ("gateway_request_id", "p"): "rlog_" + "0" * 32,
    # routes/internal/gateway.py:6348-6364, request_attribution.py:67,90-97
    ("http_referer", "p"): "https://example.com/app",
    # routes/internal/gateway.py:6348-6364, request_attribution.py:15,66,82-87
    ("app", "p"): "example-app",
    # routes/internal/gateway.py:6348-6364, request_attribution.py:17-22,68,100-109
    ("app_categories", "p"): ["coding"],
    # routes/internal/gateway.py:6348-6364, request_attribution.py:19-21,69,112-143
    ("trace", "p"): {"trace_id": "trace-1"},
    # routes/internal/gateway.py:4526-4543, request_tags.py:10-62,85-87
    ("tags", "p"): {"env": "prod"},
    # storage_models.py:1339-1342, routes/internal/gateway.py:5540 (elapsed > first_token)
    ("elapsed_seconds", "p"): 1.5,
    ("first_token_seconds", "p"): 0.25,
    # routes/internal/gateway.py:6594-6636 (_select_authorized_endpoint)
    ("endpoint", "p"): FIRST_ENDPOINT,
    ("selected_endpoint", "p"): OTHER_ENDPOINT,
    ("model", "p"): FIRST_MODEL,
    ("selected_model", "p"): OTHER_MODEL,
    # routes/internal/gateway.py:5538, services/shape_counts.py:96-102
    ("route_type", "p"): "chat.completions",
    # Plain happy-path values for free-text metadata fields.
    ("request_id", "p"): "req-1",
    ("finish_reason", "p"): "stop",
    ("status", "p"): "success",
    ("error_type", "p"): "provider_error",
    ("user", "p"): "user-1",
    ("session_id", "p"): "session-1",
    ("video_resolution", "p"): "720p",
    ("video_aspect_ratio", "p"): "16:9",
}

# Candidate JSON values tried per class character through real Pydantic
# validation and shape_counts.field_class.
CANDIDATES: dict[str, tuple[Any, ...]] = {
    "n": (None,),
    "t": (True,),
    "f": (False,),
    "0": (0,),
    "1": (1,),
    "s": (250, 2, 60, 100, 599, 999),
    "m": (25_000, 1_000, 99_999),
    "l": (250_000, 100_000, 100_000_000, 2**63 - 1),
    "p": ("x", "text", 1.5, {"k": "v"}, ["a"]),
}

# Explicit pinned table of (field, class) pairs allowed by shape_counts's
# pattern that GatewaySettleRequest's field bounds reject. Because
# shape_counts.fields_pattern narrows bounded integer fields by their schema
# bounds, every declared pair on GatewaySettleRequest is currently producible.
UNPRODUCIBLE_PAIRS: dict[tuple[str, str], str] = {}


@dataclass(frozen=True)
class AuthorizationRequirement:
    """Executable requirements on the authorization fixture for a case.

    Defaults describe a standard open, token-priced completion authorization on
    a positive-rate Credits endpoint with two authorized candidates.
    """

    route_kind: str = "completion"
    pricing_fixture: str = "positive_rate"
    usage_type: Literal["Credits", "BYOK"] = "Credits"
    model_id: str | None = None
    provider: str | None = None
    requested_model_id: str | None = None
    idempotency_key_prefix: str | None = None
    video_pricing_snapshot: bool = False
    video_mode: Literal["token", "fixed"] | None = None
    video_output_token_limit: int | None = None
    pricing_snapshot: Literal["any", "required", "none"] = "any"
    additional_cost_reservation_microdollars: int | None = None
    design_job_status: Literal["settle_due", "refund_due"] | None = None
    design_prompt_tokens: int = 100
    design_completion_tokens: int = 50
    design_cost_microdollars: int = 483_800
    synthetic: bool = False
    user_provided_model: bool = False
    user_model_prompt_price: int | None = None
    user_model_completion_price: int | None = None
    estimated_microdollars: int | None = None
    created_at: str = "2026-12-10T00:00:00+00:00"
    leased: bool = False
    partner_mode: Literal["top_level", "internal"] | None = None
    finalized_outcome: Literal["settled", "refunded", "reaped_snapshot"] | None = "settled"
    finalized_cost_microdollars: int | None = None
    finalized_model_id: str | None = None
    finalized_provider: str | None = None
    finalized_usage_type: Literal["Credits", "BYOK"] | None = None
    finalized_region: str | None = None
    secondary_usage_type: Literal["Credits", "BYOK"] | None = None
    service_surface: Literal["combined", "internal"] = "combined"
    with_background_tasks: bool = False
    inline_drain: bool = False
    authorization_id: str | None = None


DEFAULT_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement()


@dataclass(frozen=True)
class StandInAuthorization:
    """Minimal stand-in authorization using placeholder endpoint/model ids and holds.

    A later replay harness replaces each placeholder with concrete values from
    the test store before sending the case:
    - `AUTH_ID` (`"$auth"`): authorization id seeded in the store for this case.
    - `FIRST_ENDPOINT` (`"$first"`): the authorization's primary `endpoint_id`
      and first authorized candidate.
    - `OTHER_ENDPOINT` (`"$other"`): a second authorized candidate endpoint id
      distinct from `FIRST_ENDPOINT`.
    - `FIRST_MODEL` (`"$first_model"`): the authorization's primary `model_id`
      served by `FIRST_ENDPOINT`.
    - `OTHER_MODEL` (`"$other_model"`): a second authorized candidate model id
      served by `OTHER_ENDPOINT`, distinct from `FIRST_MODEL`.
    - `DEFAULT_HOLD` (`"$hold"`): an ordinary `estimated_microdollars` hold that
      covers the case's priced charge.
    - `CHARGE_UNDER_HOLD` (`"$charge_under_hold"`): `estimated_microdollars` set
      to `pre_cap_charge + 1` on a positive-rate fixture so the charge finishes
      1 microdollar under its hold.
    - `CHARGE_AT_HOLD` (`"$charge_at_hold"`): `estimated_microdollars` set to
      `pre_cap_charge` on a positive-rate fixture so the charge matches its hold.
    - `CHARGE_OVER_HOLD` (`"$charge_over_hold"`): `estimated_microdollars` set
      to `pre_cap_charge - 1` on a positive-rate fixture so the charge exceeds
      its hold by 1 microdollar.

    The catalog contains zero-rate endpoints, so hold-boundary cases require a
    positive-rate fixture (`authorization_requirement.pricing_fixture ==
    "positive_rate"`). The three hold cases share a single shape signature and
    are kept as three separate cases. The generator itself needs no store.
    """

    endpoint_id: str = FIRST_ENDPOINT
    candidates: tuple[str, ...] = (FIRST_ENDPOINT, OTHER_ENDPOINT)
    model_id: str = FIRST_MODEL
    candidate_models: tuple[str, ...] = (FIRST_MODEL, OTHER_MODEL)
    settled: bool = False
    estimated_microdollars: str = DEFAULT_HOLD
    requirement: AuthorizationRequirement = DEFAULT_AUTHORIZATION_REQUIREMENT


_STAND_IN_AUTH_CACHE: dict[
    tuple[bool, HoldRelation, AuthorizationRequirement, str], StandInAuthorization
] = {}


def _primary_endpoint_id(req: AuthorizationRequirement) -> str:
    from tests.terminal_corpus import older_replay

    return older_replay.primary_endpoint_id(req)


def _selected_endpoint_value(body: dict[str, Any]) -> str | None:
    raw_sel = body.get("selected_endpoint")
    raw_ep = body.get("endpoint")
    if raw_sel is None and raw_ep is None:
        return None
    if type(raw_sel) is str and raw_sel in (FIRST_ENDPOINT, OTHER_ENDPOINT):
        return raw_sel
    if raw_sel is None and type(raw_ep) is str and raw_ep in (FIRST_ENDPOINT, OTHER_ENDPOINT):
        return raw_ep
    probe: dict[str, Any] = {"authorization_id": AUTH_ID}
    if raw_sel is not None:
        probe["selected_endpoint"] = raw_sel
    if raw_ep is not None:
        probe["endpoint"] = raw_ep
    validated = GatewaySettleRequest.model_validate(probe)
    return validated.selected_endpoint or validated.endpoint


@dataclass(frozen=True)
class OlderCase:
    """One older-wire settle or refund case.

    `body` is a JSON-serializable dict as sent on the wire before Pydantic
    validation. `kind`, `again`, and `endpoint_relation` carry what
    `older_settle_signature` reads beside the body, `hold_relation` records how
    the priced charge relates to the authorization hold,
    `authorization_requirement` states the fixture requirements a harness must
    seed for the authorization, and `authorization` holds the matching stand-in
    authorization.
    """

    body: dict[str, Any]
    kind: Kind = "settle"
    again: bool = False
    endpoint_relation: EndpointRelation = "none"
    tag: str = ""
    hold_relation: HoldRelation = "default"
    authorization_requirement: AuthorizationRequirement = DEFAULT_AUTHORIZATION_REQUIREMENT
    authorization: StandInAuthorization = field(init=False)

    def __post_init__(self) -> None:
        selected = _selected_endpoint_value(self.body)
        endpoint_id = (
            FIRST_ENDPOINT
            if selected == FIRST_ENDPOINT
            else _primary_endpoint_id(self.authorization_requirement)
        )
        key = (self.again, self.hold_relation, self.authorization_requirement, endpoint_id)
        auth = _STAND_IN_AUTH_CACHE.get(key)
        if auth is None:
            auth = StandInAuthorization(
                endpoint_id=endpoint_id,
                candidates=(endpoint_id, OTHER_ENDPOINT),
                settled=self.again,
                estimated_microdollars=HOLD_PLACEHOLDERS[self.hold_relation],
                requirement=self.authorization_requirement,
            )
            _STAND_IN_AUTH_CACHE[key] = auth
        object.__setattr__(self, "authorization", auth)

    @property
    def success(self) -> bool:
        return self.kind == "settle"


@dataclass(frozen=True)
class RefusedCase:
    """One older-wire body expected to fail `GatewaySettleRequest` validation.

    Refused bodies have no production shape signature and live in
    `generate_refused_cases()` apart from `generate_cases()`.
    """

    body: dict[str, Any]
    reason: str
    tag: str
    kind: Kind = "settle"
    again: bool = False


def _parse_declared_classes() -> dict[str, tuple[str, ...]]:
    """Parse per-field class characters from `shape_counts.fields_pattern()`."""
    pattern = shape_counts.fields_pattern(
        GatewaySettleRequest, skip=shape_counts.OLDER_SKIPPED
    )
    groups = re.findall(r"\[([^\[\]]+)\]", pattern)
    if "".join(f"[{group}]" for group in groups) != pattern or len(groups) != len(COUNTED_FIELDS):
        raise ValueError(f"unexpected fields_pattern output: {pattern!r}")
    return {
        field_name: tuple(group)
        for field_name, group in zip(COUNTED_FIELDS, groups, strict=True)
    }


_DECLARED_CLASSES: dict[str, tuple[str, ...]] = _parse_declared_classes()


def declared_classes(field_name: str) -> tuple[str, ...]:
    """Class characters `shape_counts` allows for one field of `GatewaySettleRequest`."""
    return _DECLARED_CLASSES[field_name]


def _validate_field_class(field_name: str, body: dict[str, Any]) -> str | None:
    """Validate `body` as JSON and return `field_name`'s class, or None on error."""
    try:
        raw = json.dumps(body, separators=(",", ":"))
        validated = GatewaySettleRequest.model_validate_json(raw)
    except (TypeError, ValueError, ValidationError):
        return None
    return shape_counts.field_class(
        field_name in validated.model_fields_set,
        getattr(validated, field_name, None),
    )


def discover_representatives() -> tuple[dict[tuple[str, str], Any], frozenset[tuple[str, str]]]:
    """Find a concrete JSON representative for every producible (field, class) pair.

    Returns `(representatives, unproducible)` by trying each candidate through
    real JSON validation of `GatewaySettleRequest` and reading the class from
    the validated model via `shape_counts.field_class`.
    """
    representatives: dict[tuple[str, str], Any] = {}
    unproducible: set[tuple[str, str]] = set()
    for field_name in COUNTED_FIELDS:
        for cls in declared_classes(field_name):
            if cls == "-":
                if _validate_field_class(field_name, {"authorization_id": AUTH_ID}) == "-":
                    representatives[(field_name, cls)] = UNSET
                else:
                    unproducible.add((field_name, cls))
                continue
            found = False
            pool: tuple[Any, ...] = CANDIDATES[cls]
            if (field_name, cls) in PREFERRED_REPRESENTATIVES:
                pool = (PREFERRED_REPRESENTATIVES[(field_name, cls)], *pool)
            for candidate in pool:
                body = {"authorization_id": AUTH_ID, field_name: copy.deepcopy(candidate)}
                if _validate_field_class(field_name, body) == cls:
                    representatives[(field_name, cls)] = copy.deepcopy(candidate)
                    found = True
                    break
            if not found:
                unproducible.add((field_name, cls))
    return representatives, frozenset(unproducible)


REPRESENTATIVES, DISCOVERED_UNPRODUCIBLE = discover_representatives()

PRODUCIBLE_CLASSES: dict[str, tuple[str, ...]] = {
    field_name: tuple(
        cls for cls in declared_classes(field_name) if (field_name, cls) in REPRESENTATIVES
    )
    for field_name in COUNTED_FIELDS
}


_OLDER_SIGNATURE_RE: re.Pattern[str] = re.compile(
    r"wire=older kind=(?P<kind>settle|refund) again=(?P<again>[01]) "
    r"endpoint=(?P<endpoint>first|other|none) route=(?P<route>\S+) "
    r"fields=(?P<fields>[-ntf01smlp]+) extra=(?P<extra>[01])"
)


def _route_word(value: Any) -> str:
    """Read the route word for `route_type` via `shape_counts.older_settle_signature`."""
    body: dict[str, Any] = {"authorization_id": AUTH_ID}
    if value is not UNSET:
        body["route_type"] = value
    validated = GatewaySettleRequest.model_validate_json(json.dumps(body, separators=(",", ":")))
    sig = shape_counts.older_settle_signature(validated, StandInAuthorization(), success=True)
    match = _OLDER_SIGNATURE_RE.fullmatch(sig)
    if match is None:
        raise ValueError(f"unexpected signature from older_settle_signature: {sig!r}")
    return match.group("route")


def _build_route_representatives() -> dict[str, Any]:
    """Map every route word `shape_counts.older_settle_signature` can emit to a `route_type`."""
    fixed: dict[str, Any] = {
        "none": UNSET,
        shape_counts.OTHER: "unlisted.route",
        "select": shape_counts.SELECT_ROUTE,
        "partner.top_level": PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
        "partner.internal": f"{PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX}worker",
        "partner": f"{shape_counts.PARTNER_PREFIX}example",
    }
    mapping: dict[str, Any] = {}
    for word in sorted(shape_counts.ROUTES):
        mapping[word] = word
    for family in shape_counts.ROUTE_FAMILIES:
        mapping[family] = f"{family}.role"
    for word in shape_counts.ROUTE_WORDS:
        if word not in fixed:
            raise ValueError(f"no representative configured for route word {word!r}")
        mapping[word] = fixed[word]
    for word, value in mapping.items():
        actual = _route_word(value)
        if actual != word:
            raise ValueError(
                f"route representative {value!r} mapped to {actual!r}, expected {word!r}"
            )
    return mapping


ROUTE_REPRESENTATIVES: dict[str, Any] = _build_route_representatives()
ALL_ROUTE_WORDS: tuple[str, ...] = tuple(ROUTE_REPRESENTATIVES)


def _field_value(field_name: str, cls: str) -> Any:
    """Concrete JSON value for non-omitted `(field_name, cls)`."""
    return copy.deepcopy(REPRESENTATIVES[(field_name, cls)])


def _infer_endpoint_relation(
    body: dict[str, Any],
    authorization_requirement: AuthorizationRequirement = DEFAULT_AUTHORIZATION_REQUIREMENT,
) -> EndpointRelation:
    """Match `older_settle_signature`'s endpoint word on the validated model."""
    validated = GatewaySettleRequest.model_validate_json(
        json.dumps(body, separators=(",", ":"))
    )
    selected = validated.selected_endpoint or validated.endpoint
    if selected is None:
        return "none"
    primary_id = _primary_endpoint_id(authorization_requirement)
    return "first" if selected in {FIRST_ENDPOINT, primary_id} else "other"


def _case_from_body(
    body: dict[str, Any],
    *,
    kind: Kind = "settle",
    again: bool = False,
    tag: str = "",
    hold_relation: HoldRelation = "default",
    authorization_requirement: AuthorizationRequirement = DEFAULT_AUTHORIZATION_REQUIREMENT,
) -> OlderCase:
    return OlderCase(
        body=body,
        kind=kind,
        again=again,
        endpoint_relation=_infer_endpoint_relation(body, authorization_requirement),
        tag=tag,
        hold_relation=hold_relation,
        authorization_requirement=authorization_requirement,
    )


def baseline_case() -> OlderCase:
    """Plain baseline settle case with every counted field omitted."""
    return _case_from_body({"authorization_id": AUTH_ID}, tag="baseline")


def singles_cases() -> list[OlderCase]:
    """Plain baseline plus one case per producible non-omitted `(field, class)`.

    The baseline covers `(field, '-')` for all counted fields; each remaining
    case differs from the baseline in that single field only.
    """
    cases: list[OlderCase] = [baseline_case()]
    for field_name in COUNTED_FIELDS:
        for cls in PRODUCIBLE_CLASSES[field_name]:
            if cls == "-":
                continue
            body: dict[str, Any] = {
                "authorization_id": AUTH_ID,
                field_name: _field_value(field_name, cls),
            }
            cases.append(_case_from_body(body, tag=f"single:{field_name}:{cls}"))
    return cases


def pairwise_vectors() -> list[tuple[str, ...]]:
    """Deterministic greedy pairwise covering array over producible field classes.

    Uses In-Parameter-Order-General (IPOG) with fields ordered by descending
    domain size (ties broken by schema order). Every pair
    `((field_a, class_x), (field_b, class_y))` with `field_a != field_b`
    appears in at least one returned class vector.
    """
    n_fields = len(COUNTED_FIELDS)
    domains: list[tuple[str, ...]] = [PRODUCIBLE_CLASSES[name] for name in COUNTED_FIELDS]
    order = sorted(range(n_fields), key=lambda idx: (-len(domains[idx]), idx))

    rows: list[list[str | None]] = [
        [v0, v1] for v0 in domains[order[0]] for v1 in domains[order[1]]
    ]

    for k in range(2, n_fields):
        dom_k = domains[order[k]]
        uncovered: set[tuple[int, str, str]] = {
            (p, pv, cv)
            for p in range(k)
            for pv in domains[order[p]]
            for cv in dom_k
        }
        # Horizontal growth: extend each existing row with the value that covers
        # the most uncovered pairs, leaving a don't-care (None) if none gains.
        for row in rows:
            best_v: str | None = None
            best_gain = 0
            for cv in dom_k:
                gain = sum(
                    1 for p in range(k) if row[p] is not None and (p, row[p], cv) in uncovered
                )
                if gain > best_gain:
                    best_gain = gain
                    best_v = cv
            row.append(best_v)
            if best_v is not None:
                for p in range(k):
                    pv = row[p]
                    if pv is not None:
                        uncovered.discard((p, pv, best_v))

        # Vertical growth: pack remaining uncovered pairs into existing
        # don't-care slots or append new rows.
        while uncovered:
            p0, pv0, cv0 = min(uncovered)
            placed = False
            for row in rows:
                if (row[k] is None or row[k] == cv0) and (row[p0] is None or row[p0] == pv0):
                    row[p0] = pv0
                    row[k] = cv0
                    for p in range(k):
                        pv = row[p]
                        if pv is not None:
                            uncovered.discard((p, pv, cv0))
                    placed = True
                    break
            if placed:
                continue
            new_row: list[str | None] = [None] * (k + 1)
            new_row[p0] = pv0
            new_row[k] = cv0
            uncovered.discard((p0, pv0, cv0))
            for p in range(k):
                if new_row[p] is not None:
                    continue
                for pv in domains[order[p]]:
                    if (p, pv, cv0) in uncovered:
                        new_row[p] = pv
                        uncovered.discard((p, pv, cv0))
                        break
            rows.append(new_row)

    inv_order = [0] * n_fields
    for pos, idx in enumerate(order):
        inv_order[idx] = pos
    result: list[tuple[str, ...]] = []
    for row in rows:
        filled: list[str] = []
        for idx in range(n_fields):
            value = row[inv_order[idx]]
            filled.append(value if value is not None else domains[idx][0])
        result.append(tuple(filled))
    return result


PAIRWISE_HOSTED_SURCHARGE_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="hosted_surcharge",
    pricing_fixture="hosted_surcharge_reservation",
    usage_type="Credits",
    additional_cost_reservation_microdollars=100_000_000,
)

_POSITIVE_COST_CLASSES: frozenset[str] = frozenset({"1", "s", "m", "l"})


def _case_from_vector(
    vector: tuple[str, ...],
    *,
    tag: str,
    overrides: dict[str, Any] | None = None,
    authorization_requirement: AuthorizationRequirement = DEFAULT_AUTHORIZATION_REQUIREMENT,
) -> OlderCase:
    body: dict[str, Any] = {"authorization_id": AUTH_ID}
    for field_name, cls in zip(COUNTED_FIELDS, vector, strict=True):
        if cls == "-":
            continue
        body[field_name] = _field_value(field_name, cls)
    if overrides:
        for key, value in overrides.items():
            if value is UNSET:
                body.pop(key, None)
            else:
                body[key] = copy.deepcopy(value)
    return _case_from_body(
        body,
        tag=tag,
        authorization_requirement=authorization_requirement,
    )


def pairwise_cases() -> list[OlderCase]:
    """Cases realizing the deterministic pairwise covering array.

    Rows carrying positive `additional_cost_microdollars` are paired with a
    hosted-surcharge Credits companion (supported route, reservation, and both
    authorized candidates) and, when `route_type` is absent or null, a
    zero-surcharge companion.
    """
    cost_idx = FIELD_INDEX["additional_cost_microdollars"]
    route_idx = FIELD_INDEX["route_type"]
    cases: list[OlderCase] = []
    for index, vector in enumerate(pairwise_vectors()):
        cases.append(_case_from_vector(vector, tag=f"pair:{index}"))
        if vector[cost_idx] in _POSITIVE_COST_CLASSES:
            cases.append(
                _case_from_vector(
                    vector,
                    tag=f"pair:{index}:hosted_ok",
                    overrides={"route_type": "responses.web_search.planner"},
                    authorization_requirement=PAIRWISE_HOSTED_SURCHARGE_AUTHORIZATION_REQUIREMENT,
                )
            )
            if vector[route_idx] in ("-", "n"):
                cases.append(
                    _case_from_vector(
                        vector,
                        tag=f"pair:{index}:zero_surcharge_ok",
                        overrides={"additional_cost_microdollars": 0},
                    )
                )
    return cases


PRIVATE_TIER_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="private_price_tier_basis",
    usage_type="Credits",
    model_id=SAKANA_FUGU_MODEL_ID,
    provider="sakana",
)

SELECT_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="select",
    pricing_fixture="polyphemus_selector",
    usage_type="Credits",
    model_id=POLYPHEMUS_MODEL_ID,
    provider="telluvian",
    pricing_snapshot="none",
)

PRIORITY_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="openai_priority",
    usage_type="Credits",
    provider="openai",
    model_id="openai/gpt-5.6-luna",
    pricing_snapshot="none",
    created_at="2026-12-10T00:00:00+00:00",
)

DESIGN_USAGE_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="design",
    pricing_fixture="design_receipt",
    usage_type="Credits",
    model_id=DESIGN_MODEL_ID,
    provider="juice",
    design_job_status="settle_due",
    design_prompt_tokens=250,
    design_completion_tokens=250,
    design_cost_microdollars=491_750,
)

PARTNER_TOP_LEVEL_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="partner_top_level",
    pricing_fixture="partner_fixed_price",
    usage_type="Credits",
    requested_model_id=PARASAIL_LIBERTY_2_0_MODEL_ID,
    partner_mode="top_level",
    user_provided_model=False,
)

PARTNER_INTERNAL_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="partner_internal",
    pricing_fixture="partner_fixed_price",
    usage_type="Credits",
    idempotency_key_prefix=PARASAIL_LIBERTY_2_0_IDEMPOTENCY_PREFIX,
    partner_mode="internal",
    user_provided_model=False,
)

USER_MODEL_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="user_model",
    usage_type="Credits",
    model_id="trustedrouter/corpus-user-model",
    user_provided_model=True,
    user_model_prompt_price=100_000,
    user_model_completion_price=2_000_000,
    estimated_microdollars=500_000,
)

VIDEO_SURCHARGE_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="video",
    pricing_fixture="video_fixed_price",
    usage_type="Credits",
    video_pricing_snapshot=True,
    video_mode="fixed",
    additional_cost_reservation_microdollars=100_000_000,
)

VIDEO_TOKEN_SURCHARGE_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="video",
    pricing_fixture="video_token_billed",
    usage_type="Credits",
    video_pricing_snapshot=True,
    video_mode="token",
    video_output_token_limit=VIDEO_OUTPUT_TOKEN_LIMIT,
    additional_cost_reservation_microdollars=100_000_000,
)

VIDEO_GUARD_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="video",
    pricing_fixture="video_token_guard",
    usage_type="Credits",
    video_pricing_snapshot=True,
    video_mode="token",
    video_output_token_limit=VIDEO_OUTPUT_TOKEN_LIMIT,
)

VIDEO_WORD_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="video",
    pricing_fixture="video_fixed_price",
    usage_type="Credits",
    video_pricing_snapshot=True,
    video_mode="fixed",
)


@dataclass(frozen=True)
class CrossingGroup:
    """One 3- or 4-field Cartesian product specification for the older wire."""

    name: str
    fields: tuple[str, ...]
    location: str
    companions: tuple[tuple[str, Any], ...] = ()
    field_overrides: tuple[tuple[str, str, Any], ...] = ()
    authorization_requirement: AuthorizationRequirement = DEFAULT_AUTHORIZATION_REQUIREMENT


CROSSING_GROUPS: tuple[CrossingGroup, ...] = (
    CrossingGroup(
        name="prompt_accounting",
        fields=(
            "actual_input_tokens",
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ),
        location="src/trusted_router/services/settle_outbox_apply.py:116-138",
        companions=(("route_type", "chat.completions"),),
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="price_tier_prompt",
        fields=(
            "actual_input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "price_tier_input_tokens",
        ),
        location="src/trusted_router/stage_d.py:219-226",
        companions=(("route_type", "chat.completions"),),
        authorization_requirement=PRIVATE_TIER_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="price_tier_input_fallback",
        fields=(
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "price_tier_input_tokens",
        ),
        location="src/trusted_router/stage_d.py:219-226",
        companions=(("route_type", "chat.completions"),),
        authorization_requirement=PRIVATE_TIER_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="price_tier_precedence",
        fields=(
            "actual_input_tokens",
            "input_tokens",
            "price_tier_input_tokens",
        ),
        location="src/trusted_router/stage_d.py:219-226",
        companions=(("route_type", "chat.completions"),),
        authorization_requirement=PRIVATE_TIER_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="endpoint_model_selection",
        fields=(
            "selected_endpoint",
            "endpoint",
            "selected_model",
            "model",
        ),
        location="src/trusted_router/routes/internal/gateway.py:6594-6636",
        companions=(("route_type", "chat.completions"),),
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="polyphemus_zero_usage",
        fields=(
            "actual_input_tokens",
            "input_tokens",
            "actual_output_tokens",
            "output_tokens",
        ),
        location="src/trusted_router/routes/internal/gateway.py:4620-4635",
        companions=(("route_type", shape_counts.SELECT_ROUTE),),
        authorization_requirement=SELECT_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="priority_usage",
        fields=(
            "actual_input_tokens",
            "actual_output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ),
        location="src/trusted_router/openai_service_tiers.py:110-155",
        companions=(("route_type", "chat.completions"), ("service_tier", "priority")),
        authorization_requirement=PRIORITY_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="design_usage",
        fields=(
            "actual_input_tokens",
            "input_tokens",
            "actual_output_tokens",
            "output_tokens",
        ),
        location="src/trusted_router/routes/internal/gateway.py:4810-4817",
        companions=(("route_type", DESIGN_ROUTE_TYPE),),
        authorization_requirement=DESIGN_USAGE_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="partner_top_level_usage",
        fields=(
            "actual_input_tokens",
            "input_tokens",
            "actual_output_tokens",
            "output_tokens",
        ),
        location="src/trusted_router/partner_billing.py:65-80",
        companions=(("route_type", PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE),),
        authorization_requirement=PARTNER_TOP_LEVEL_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="partner_internal_usage",
        fields=(
            "actual_input_tokens",
            "input_tokens",
            "actual_output_tokens",
            "output_tokens",
        ),
        location="src/trusted_router/partner_billing.py:65-80",
        companions=(("route_type", f"{PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX}worker"),),
        authorization_requirement=PARTNER_INTERNAL_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="user_model_usage",
        fields=(
            "actual_input_tokens",
            "input_tokens",
            "actual_output_tokens",
            "output_tokens",
        ),
        location="src/trusted_router/custom_model_billing.py:49-69",
        companions=(("route_type", "chat.completions"),),
        authorization_requirement=USER_MODEL_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="video_output_surcharge_fixed",
        fields=(
            "actual_output_tokens",
            "output_tokens",
            "additional_cost_microdollars",
        ),
        location="src/trusted_router/video_billing.py:68-73",
        companions=(("route_type", "videos"),),
        authorization_requirement=VIDEO_SURCHARGE_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="video_output_surcharge_token",
        fields=(
            "actual_output_tokens",
            "output_tokens",
            "additional_cost_microdollars",
        ),
        location="src/trusted_router/video_billing.py:68-73",
        companions=(("route_type", "videos"),),
        authorization_requirement=VIDEO_TOKEN_SURCHARGE_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="video_input_guard",
        fields=(
            "route_type",
            "actual_input_tokens",
            "input_tokens",
        ),
        location="src/trusted_router/routes/internal/gateway.py:4688-4690",
        companions=(("actual_output_tokens", 250),),
        field_overrides=(("route_type", "p", "videos"),),
        authorization_requirement=VIDEO_GUARD_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="stream_throughput_ratio",
        fields=(
            "actual_output_tokens",
            "output_tokens",
            "elapsed_seconds",
            "first_token_seconds",
        ),
        location="src/trusted_router/routes/internal/gateway.py:5538-5546",
        companions=(
            ("route_type", "chat.completions"),
            ("streamed", True),
            ("usage_estimated", False),
        ),
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    CrossingGroup(
        name="stream_throughput_guard",
        fields=(
            "streamed",
            "usage_estimated",
            "elapsed_seconds",
            "first_token_seconds",
        ),
        location="src/trusted_router/routes/internal/gateway.py:5538-5546",
        companions=(
            ("route_type", "chat.completions"),
            ("actual_output_tokens", 250),
        ),
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
)


def _crossing_field_value(
    group: CrossingGroup,
    field_name: str,
    cls: str,
    overrides: dict[tuple[str, str], Any],
) -> Any:
    if (field_name, cls) in overrides:
        return copy.deepcopy(overrides[(field_name, cls)])
    return _field_value(field_name, cls)


def crossing_cases() -> list[OlderCase]:
    """Full deterministic Cartesian products for every group in `CROSSING_GROUPS`.

    Each case carries its group's companion fields, field overrides, and
    `authorization_requirement`. Deduplication includes the full rendered body
    and `authorization_requirement`, so overlapping products are emitted once
    only when their companions and fixture requirements also match.
    """
    cases: list[OlderCase] = []
    seen: set[tuple[str, AuthorizationRequirement]] = set()
    for group in CROSSING_GROUPS:
        group_field_set = set(group.fields)
        for comp_name, _ in group.companions:
            if comp_name in group_field_set:
                raise ValueError(
                    f"crossing group {group.name!r} lists companion {comp_name!r} inside fields"
                )
        overrides = {(fname, cls): val for fname, cls, val in group.field_overrides}
        domains = [PRODUCIBLE_CLASSES[name] for name in group.fields]
        for combo in itertools.product(*domains):
            body: dict[str, Any] = {"authorization_id": AUTH_ID}
            for comp_name, comp_val in group.companions:
                body[comp_name] = copy.deepcopy(comp_val)
            for field_name, cls in zip(group.fields, combo, strict=True):
                if cls == "-":
                    continue
                body[field_name] = _crossing_field_value(group, field_name, cls, overrides)
            dedup_key = (
                json.dumps(body, sort_keys=True, separators=(",", ":")),
                group.authorization_requirement,
            )
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            code = "".join(combo)
            cases.append(
                _case_from_body(
                    body,
                    tag=f"cross:{group.name}:{code}",
                    authorization_requirement=group.authorization_requirement,
                )
            )
    return cases


ROUTE_AUTHORIZATION_REQUIREMENTS: dict[str, AuthorizationRequirement] = {
    "partner.top_level": PARTNER_TOP_LEVEL_AUTHORIZATION_REQUIREMENT,
    "partner.internal": PARTNER_INTERNAL_AUTHORIZATION_REQUIREMENT,
    "select": SELECT_AUTHORIZATION_REQUIREMENT,
    "videos": VIDEO_WORD_AUTHORIZATION_REQUIREMENT,
}


def word_cases() -> list[OlderCase]:
    """Cases covering every value of the signature's own fixed words.

    Baseline covers kind=settle, again=0, endpoint=none, route=none, extra=0;
    this adds the remaining values of kind, again, endpoint (including both
    endpoint fields and precedence), every non-none route word (paired with
    matching authorization facts where partner/select/video billing requires
    them), and extra=1.
    """
    cases: list[OlderCase] = [
        _case_from_body({"authorization_id": AUTH_ID}, kind="refund", tag="word:kind:refund"),
        _case_from_body({"authorization_id": AUTH_ID}, again=True, tag="word:again:1"),
        _case_from_body(
            {"authorization_id": AUTH_ID, "selected_endpoint": FIRST_ENDPOINT},
            tag="word:endpoint:first:selected",
        ),
        _case_from_body(
            {"authorization_id": AUTH_ID, "endpoint": FIRST_ENDPOINT},
            tag="word:endpoint:first:endpoint",
        ),
        _case_from_body(
            {"authorization_id": AUTH_ID, "selected_endpoint": OTHER_ENDPOINT},
            tag="word:endpoint:other:selected",
        ),
        _case_from_body(
            {"authorization_id": AUTH_ID, "endpoint": OTHER_ENDPOINT},
            tag="word:endpoint:other:endpoint",
        ),
        _case_from_body(
            {
                "authorization_id": AUTH_ID,
                "selected_endpoint": OTHER_ENDPOINT,
                "endpoint": FIRST_ENDPOINT,
            },
            tag="word:endpoint:other:precedence",
        ),
    ]
    for word, value in ROUTE_REPRESENTATIVES.items():
        if word == "none":
            continue
        cases.append(
            _case_from_body(
                {"authorization_id": AUTH_ID, "route_type": value},
                tag=f"word:route:{word}",
                authorization_requirement=ROUTE_AUTHORIZATION_REQUIREMENTS.get(
                    word, DEFAULT_AUTHORIZATION_REQUIREMENT
                ),
            )
        )
    cases.append(
        _case_from_body(
            {"authorization_id": AUTH_ID, EXTRA_FIELD: "x"},
            tag="word:extra:1",
        )
    )
    cases.append(
        _case_from_body(
            {"authorization_id": AUTH_ID, SETTLEMENT_TICKET_FIELD: SETTLEMENT_TICKET_VALUE},
            tag="word:extra:settlement_ticket",
        )
    )
    return cases


EncodingKind = Literal["int", "bool", "float"]


@dataclass(frozen=True)
class EncodingEntry:
    """One alternate JSON wire encoding accepted by `GatewaySettleRequest`."""

    name: str
    field_kind: EncodingKind
    wire_value: Any
    expected_value: Any


def _iter_field_meta(meta: Iterable[Any]) -> Iterable[Any]:
    for item in meta:
        yield item
        nested = getattr(item, "metadata", None)
        if isinstance(nested, Iterable) and not isinstance(nested, (str, bytes)):
            yield from _iter_field_meta(nested)


def _annotated_leaves(
    annotation: Any, meta: tuple[Any, ...] = ()
) -> list[tuple[Any, tuple[Any, ...]]]:
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        args = typing.get_args(annotation)
        return _annotated_leaves(args[0], (*meta, *args[1:]))
    if origin in (typing.Union, types.UnionType):
        out: list[tuple[Any, tuple[Any, ...]]] = []
        for arg in typing.get_args(annotation):
            out.extend(_annotated_leaves(arg, meta))
        return out
    return [(annotation, meta)]


def _integer_field_bounds(field_name: str) -> tuple[int | None, int | None] | None:
    """Return `(min_val, max_val)` inclusive bounds for an int counted field, or None."""
    field_info = GatewaySettleRequest.model_fields[field_name]
    int_metas = [
        leaf_meta
        for leaf, leaf_meta in _annotated_leaves(
            field_info.annotation, tuple(field_info.metadata)
        )
        if leaf is int
    ]
    if not int_metas:
        return None
    lower: int | None = None
    upper: int | None = None
    for leaf_meta in int_metas:
        for item in _iter_field_meta(leaf_meta):
            ge = getattr(item, "ge", None)
            if isinstance(ge, (int, float)) and not isinstance(ge, bool) and math.isfinite(ge):
                bound = math.ceil(ge)
                lower = bound if lower is None else max(lower, bound)
            gt = getattr(item, "gt", None)
            if isinstance(gt, (int, float)) and not isinstance(gt, bool) and math.isfinite(gt):
                bound = math.floor(gt) + 1
                lower = bound if lower is None else max(lower, bound)
            le = getattr(item, "le", None)
            if isinstance(le, (int, float)) and not isinstance(le, bool) and math.isfinite(le):
                bound = math.floor(le)
                upper = bound if upper is None else min(upper, bound)
            lt = getattr(item, "lt", None)
            if isinstance(lt, (int, float)) and not isinstance(lt, bool) and math.isfinite(lt):
                bound = math.ceil(lt) - 1
                upper = bound if upper is None else min(upper, bound)
    return lower, upper


INTEGER_FIELD_BOUNDS: dict[str, tuple[int | None, int | None]] = {
    field_name: bounds
    for field_name in COUNTED_FIELDS
    if (bounds := _integer_field_bounds(field_name)) is not None
}
UNBOUNDED_INT_FIELDS: tuple[str, ...] = tuple(
    field_name for field_name, (_lower, upper) in INTEGER_FIELD_BOUNDS.items() if upper is None
)
BOUNDED_INT_FIELDS: dict[str, tuple[int | None, int]] = {
    field_name: (lower, upper)
    for field_name, (lower, upper) in INTEGER_FIELD_BOUNDS.items()
    if upper is not None
}


# Target fields of each coercible schema type, derived directly from
# `GatewaySettleRequest`'s field annotations so every boolean, integer, and
# float counted field receives every accepted encoding for its type.
def _encoding_target_fields() -> dict[EncodingKind, tuple[str, ...]]:
    int_fields: list[str] = []
    bool_fields: list[str] = []
    float_fields: list[str] = []
    for field_name in COUNTED_FIELDS:
        leaves = {
            leaf
            for leaf, _meta in _annotated_leaves(
                GatewaySettleRequest.model_fields[field_name].annotation
            )
        }
        if int in leaves:
            int_fields.append(field_name)
        if bool in leaves:
            bool_fields.append(field_name)
        if float in leaves:
            float_fields.append(field_name)
    return {
        "int": tuple(int_fields),
        "bool": tuple(bool_fields),
        "float": tuple(float_fields),
    }


ENCODING_TARGET_FIELDS: dict[EncodingKind, tuple[str, ...]] = _encoding_target_fields()

# Explicit matrix of alternate JSON encodings accepted by `GatewaySettleRequest`
# (numbers as strings and whole floats, booleans as 0/1/0.0/1.0 and every string
# form Pydantic's bool parser accepts, integers given true/false, and float
# latencies given whole integers, numeric strings, scientific notation, or true).
# For integer entries carrying `"s"` magnitudes (`int_str_small`,
# `int_str_whole_float`, `int_float_small`), `encoding_matrix_cases()` adapts
# the magnitude to each field's in-bounds `"s"` representative so bounded fields
# such as `video_duration_seconds` (`le=60`) receive those encodings too.
ENCODING_MATRIX: tuple[EncodingEntry, ...] = (
    # Integer fields
    EncodingEntry("int_str_zero", "int", "0", 0),
    EncodingEntry("int_str_one", "int", "1", 1),
    EncodingEntry("int_str_small", "int", "250", 250),
    EncodingEntry("int_str_whole_float", "int", "250.0", 250),
    EncodingEntry("int_float_zero", "int", 0.0, 0),
    EncodingEntry("int_float_one", "int", 1.0, 1),
    EncodingEntry("int_float_small", "int", 250.0, 250),
    EncodingEntry("int_bool_true", "int", True, 1),
    EncodingEntry("int_bool_false", "int", False, 0),
    # Boolean fields
    EncodingEntry("bool_int_0", "bool", 0, False),
    EncodingEntry("bool_int_1", "bool", 1, True),
    EncodingEntry("bool_float_0", "bool", 0.0, False),
    EncodingEntry("bool_float_1", "bool", 1.0, True),
    EncodingEntry("bool_str_true", "bool", "true", True),
    EncodingEntry("bool_str_false", "bool", "false", False),
    EncodingEntry("bool_str_upper_true", "bool", "TRUE", True),
    EncodingEntry("bool_str_upper_false", "bool", "FALSE", False),
    EncodingEntry("bool_str_1", "bool", "1", True),
    EncodingEntry("bool_str_0", "bool", "0", False),
    EncodingEntry("bool_str_yes", "bool", "yes", True),
    EncodingEntry("bool_str_no", "bool", "no", False),
    EncodingEntry("bool_str_y", "bool", "y", True),
    EncodingEntry("bool_str_n", "bool", "n", False),
    EncodingEntry("bool_str_on", "bool", "on", True),
    EncodingEntry("bool_str_off", "bool", "off", False),
    EncodingEntry("bool_str_t", "bool", "t", True),
    EncodingEntry("bool_str_f", "bool", "f", False),
    # Float latency fields
    EncodingEntry("float_str_decimal", "float", "1.5", 1.5),
    EncodingEntry("float_str_int", "float", "2", 2.0),
    EncodingEntry("float_str_sci", "float", "1e0", 1.0),
    EncodingEntry("float_int", "float", 2, 2.0),
    EncodingEntry("float_bool_true", "float", True, 1.0),
)


def _encoding_values_for_field(entry: EncodingEntry, field_name: str) -> tuple[Any, Any]:
    """Return `(wire_value, expected_value)` adapted for `field_name`'s bounds."""
    if entry.field_kind == "int" and entry.name in (
        "int_str_small",
        "int_str_whole_float",
        "int_float_small",
    ):
        small_val = int(REPRESENTATIVES[(field_name, "s")])
        if entry.name == "int_str_small":
            return str(small_val), small_val
        if entry.name == "int_str_whole_float":
            return f"{small_val}.0", small_val
        return float(small_val), small_val
    return copy.deepcopy(entry.wire_value), entry.expected_value


def _encoding_in_field_bounds(entry: EncodingEntry, field_name: str, expected_value: Any) -> bool:
    """True when `expected_value` satisfies schema bounds for `field_name`."""
    if entry.field_kind != "int":
        return True
    lower, upper = INTEGER_FIELD_BOUNDS[field_name]
    if lower is not None and expected_value < lower:
        return False
    if upper is not None and expected_value > upper:
        return False
    return True


def encoding_matrix_cases() -> list[OlderCase]:
    """Cases realizing every accepted entry in `ENCODING_MATRIX` on every field of its type."""
    cases: list[OlderCase] = []
    for entry in ENCODING_MATRIX:
        for field_name in ENCODING_TARGET_FIELDS[entry.field_kind]:
            wire_value, expected_value = _encoding_values_for_field(entry, field_name)
            body: dict[str, Any] = {
                "authorization_id": AUTH_ID,
                field_name: wire_value,
            }
            raw = json.dumps(body, separators=(",", ":"))
            if not _encoding_in_field_bounds(entry, field_name, expected_value):
                try:
                    GatewaySettleRequest.model_validate_json(raw)
                except ValidationError:
                    continue
                raise ValueError(
                    f"out-of-bounds encoding {entry.name} unexpectedly validated on {field_name}"
                )
            validated = GatewaySettleRequest.model_validate_json(raw)
            actual = getattr(validated, field_name)
            if type(actual) is not type(expected_value) or actual != expected_value:
                raise ValueError(
                    f"encoding {entry.name} on {field_name}: expected "
                    f"{expected_value!r}, got {actual!r}"
                )
            cases.append(
                _case_from_body(body, tag=f"enc:matrix:{entry.name}:{field_name}")
            )
    return cases


def _same_validated_field(field_name: str, original: Any, encoded: Any) -> bool:
    """True when `encoded` validates to the exact same model value and class."""
    try:
        orig_model = GatewaySettleRequest.model_validate_json(
            json.dumps({"authorization_id": AUTH_ID, field_name: original}, separators=(",", ":"))
        )
        enc_model = GatewaySettleRequest.model_validate_json(
            json.dumps({"authorization_id": AUTH_ID, field_name: encoded}, separators=(",", ":"))
        )
    except (TypeError, ValueError, ValidationError):
        return False
    orig_val = getattr(orig_model, field_name)
    enc_val = getattr(enc_model, field_name)
    if type(orig_val) is not type(enc_val) or orig_val != enc_val:
        return False
    return shape_counts.field_class(True, orig_val) == shape_counts.field_class(True, enc_val)


def encoding_variants(case: OlderCase) -> list[OlderCase]:
    """Extra variants of `case` encoding numbers as strings or x.0 floats.

    Derives numeric fields and values from the validated `GatewaySettleRequest`
    model rather than the raw JSON dict. Only transforms fields where
    `GatewaySettleRequest` accepts the alternate JSON encoding and produces the
    exact same validated value and signature.
    """
    orig_json = json.dumps(case.body, sort_keys=True, separators=(",", ":"))
    orig_model = GatewaySettleRequest.model_validate_json(orig_json)
    orig_sig = shape_counts.older_settle_signature(
        orig_model, case.authorization, success=case.success
    )
    variants: list[OlderCase] = []

    str_body = copy.deepcopy(case.body)
    for key in orig_model.model_fields_set:
        if key not in FIELD_INDEX:
            continue
        value = getattr(orig_model, key)
        if type(value) in (int, float):
            candidate = str(value)
            if _same_validated_field(key, value, candidate):
                str_body[key] = candidate
    if json.dumps(str_body, sort_keys=True, separators=(",", ":")) != orig_json:
        variant = _case_from_body(
            str_body,
            kind=case.kind,
            again=case.again,
            tag=f"{case.tag}:enc:str",
            hold_relation=case.hold_relation,
            authorization_requirement=case.authorization_requirement,
        )
        if signature_of(variant) == orig_sig:
            variants.append(variant)

    float_body = copy.deepcopy(case.body)
    for key in orig_model.model_fields_set:
        if key not in FIELD_INDEX:
            continue
        value = getattr(orig_model, key)
        if type(value) is int:
            candidate_float = float(value)
            if _same_validated_field(key, value, candidate_float):
                float_body[key] = candidate_float
    if json.dumps(float_body, sort_keys=True, separators=(",", ":")) != orig_json:
        variant = _case_from_body(
            float_body,
            kind=case.kind,
            again=case.again,
            tag=f"{case.tag}:enc:float",
            hold_relation=case.hold_relation,
            authorization_requirement=case.authorization_requirement,
        )
        if signature_of(variant) == orig_sig:
            variants.append(variant)

    return variants


def encoding_cases(base_cases: Iterable[OlderCase]) -> list[OlderCase]:
    """Numeric string and x.0 float encoding variants over a compact base subset.

    Greedily picks cases from `base_cases` until every producible numeric
    `(field, class)` pair (classified on the validated model) is covered, then
    emits their string and x.0 float variants plus `encoding_matrix_cases()`.
    """
    pool = list(base_cases)
    uncovered: set[tuple[str, str]] = {
        (field_name, cls)
        for (field_name, cls), value in REPRESENTATIVES.items()
        if type(value) in (int, float)
    }

    def numeric_pairs_of(case: OlderCase) -> set[tuple[str, str]]:
        validated = GatewaySettleRequest.model_validate_json(
            json.dumps(case.body, separators=(",", ":"))
        )
        found: set[tuple[str, str]] = set()
        for key in validated.model_fields_set:
            if key not in FIELD_INDEX:
                continue
            value = getattr(validated, key)
            if type(value) in (int, float):
                found.add((key, shape_counts.field_class(True, value)))
        return found

    case_pairs = [(case, numeric_pairs_of(case)) for case in pool]
    picked: list[OlderCase] = []
    while uncovered:
        best_case: OlderCase | None = None
        best_cover: set[tuple[str, str]] = set()
        for case, pairs in case_pairs:
            cover = pairs & uncovered
            if len(cover) > len(best_cover):
                best_case = case
                best_cover = cover
        if best_case is None:
            break
        picked.append(best_case)
        uncovered -= best_cover

    variants: list[OlderCase] = []
    for case in picked:
        variants.extend(encoding_variants(case))
    variants.extend(encoding_matrix_cases())
    return variants


def _deep_nested_trace(depth: int) -> dict[str, Any]:
    node: Any = "x"
    for _ in range(depth):
        node = {"a": node}
    return cast(dict[str, Any], node)


@dataclass(frozen=True)
class InvalidRepresentative:
    """One schema-valid body value for handler-level validation paths."""

    field_name: str
    value: Any
    location: str
    companion_fields: tuple[tuple[str, Any], ...] = ()


INVALID_REPRESENTATIVES: tuple[InvalidRepresentative, ...] = (
    InvalidRepresentative(
        field_name="service_tier",
        value="invalid_tier",
        location="src/trusted_router/routes/internal/gateway.py:4647,6776-6790",
    ),
    InvalidRepresentative(
        field_name="client",
        value={"k": "v"},
        location="src/trusted_router/routes/internal/gateway.py:6380-6391",
    ),
    InvalidRepresentative(
        field_name="gateway_request_id",
        value="x",
        location="src/trusted_router/routes/internal/gateway.py:6393-6398",
    ),
    InvalidRepresentative(
        field_name="http_referer",
        value="x",
        location="src/trusted_router/routes/internal/gateway.py:6348-6364",
        companion_fields=(("user", "user-1"),),
    ),
    InvalidRepresentative(
        field_name="app",
        value="a" * 121,
        location="src/trusted_router/routes/internal/gateway.py:6348-6364",
        companion_fields=(("user", "user-1"),),
    ),
    InvalidRepresentative(
        field_name="app_categories",
        value=["Invalid Category!"],
        location="src/trusted_router/routes/internal/gateway.py:6348-6364",
        companion_fields=(("user", "user-1"),),
    ),
    InvalidRepresentative(
        field_name="trace",
        value=_deep_nested_trace(9),
        location="src/trusted_router/routes/internal/gateway.py:6348-6364",
        companion_fields=(("user", "user-1"),),
    ),
    InvalidRepresentative(
        field_name="tags",
        value={"aws:reserved": "v"},
        location="src/trusted_router/routes/internal/gateway.py:4526-4543",
    ),
    InvalidRepresentative(
        field_name="model",
        value=UNAUTHORIZED_MODEL,
        location="src/trusted_router/routes/internal/gateway.py:4585-4618,6622-6635",
    ),
    InvalidRepresentative(
        field_name="selected_model",
        value=UNAUTHORIZED_MODEL,
        location="src/trusted_router/routes/internal/gateway.py:4585-4618,6622-6635",
    ),
    InvalidRepresentative(
        field_name="endpoint",
        value=UNAUTHORIZED_ENDPOINT,
        location="src/trusted_router/routes/internal/gateway.py:4585-4618,6616-6620",
    ),
    InvalidRepresentative(
        field_name="selected_endpoint",
        value=UNAUTHORIZED_ENDPOINT,
        location="src/trusted_router/routes/internal/gateway.py:4585-4618,6616-6620",
    ),
)


def invalid_representative_cases() -> list[OlderCase]:
    """Tagged cases for each entry in `INVALID_REPRESENTATIVES`."""
    cases: list[OlderCase] = []
    for spec in INVALID_REPRESENTATIVES:
        body: dict[str, Any] = {"authorization_id": AUTH_ID}
        for key, comp_val in spec.companion_fields:
            body[key] = copy.deepcopy(comp_val)
        body[spec.field_name] = copy.deepcopy(spec.value)
        cases.append(_case_from_body(body, tag=f"invalid:{spec.field_name}"))
    return cases


TERRA_AUTHORIZATION_REQUIREMENT = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="standard_tiered_272k",
    usage_type="Credits",
    provider="openai",
    model_id="openai/gpt-5.6-terra",
)


def _partition_boundary_cases() -> tuple[list[OlderCase], list[RefusedCase]]:
    """Build concrete numeric, clamp, and hold boundary cases plus schema-refused bodies.

    Unbounded integer fields are tested at `INT64_MAX` (`2**63 - 1`) and
    `INT64_OVER` (`2**63`) through real `GatewaySettleRequest` JSON validation:
    any value accepted by the schema enters `boundary_cases()` (and therefore
    `generate_cases()`), and any value rejected by the schema enters
    `generate_refused_cases()` with the validation error as its reason.

    Also emits clamp, tier-basis, hold, and video boundary inputs.
    """
    accepted: list[OlderCase] = []
    refused: list[RefusedCase] = []

    def _classify_or_refuse(body: dict[str, Any], *, tag: str) -> None:
        raw = json.dumps(body, separators=(",", ":"))
        try:
            GatewaySettleRequest.model_validate_json(raw)
        except ValidationError as exc:
            first_err = exc.errors()[0]
            reason = f"{first_err['type']}: {first_err['msg']}"
            refused.append(RefusedCase(body=body, reason=reason, tag=f"refused:{tag}"))
            return
        accepted.append(_case_from_body(body, tag=tag))

    # Every unbounded integer field: 2**63 - 1 and 2**63.
    for field_name in UNBOUNDED_INT_FIELDS:
        _classify_or_refuse(
            {"authorization_id": AUTH_ID, field_name: INT64_MAX},
            tag=f"boundary:int64_max:{field_name}",
        )
        _classify_or_refuse(
            {"authorization_id": AUTH_ID, field_name: INT64_OVER},
            tag=f"boundary:int64_over:{field_name}",
        )

    # Bounded integer fields: explicit lower and upper bounds accepted by schema.
    for field_name, (lower, upper) in BOUNDED_INT_FIELDS.items():
        if lower is not None:
            accepted.append(
                _case_from_body(
                    {"authorization_id": AUTH_ID, field_name: lower},
                    tag=f"boundary:min:{field_name}",
                )
            )
        accepted.append(
            _case_from_body(
                {"authorization_id": AUTH_ID, field_name: upper},
                tag=f"boundary:max:{field_name}",
            )
        )

    # Cache creation 1h boundary inputs around CACHE_CREATION_CLAMP_CAP
    # (schemas.py:720-721, gateway.py:4658-4660, stage_d.py:249-250,
    # openai_service_tiers.py:123).
    cap = CACHE_CREATION_CLAMP_CAP
    for relation, value in (("under", cap - 1), ("at", cap), ("over", cap + 1)):
        accepted.append(
            _case_from_body(
                {
                    "authorization_id": AUTH_ID,
                    "actual_input_tokens": 1_000,
                    "cache_creation_input_tokens": cap,
                    "cache_creation_1h_input_tokens": value,
                },
                tag=f"boundary:cache_creation_1h:{relation}",
                authorization_requirement=TERRA_AUTHORIZATION_REQUIREMENT,
            )
        )

    # Prompt uncached-input boundary inputs around PROMPT_CLAMP_TOTAL
    # (settle_outbox_apply.py:134).
    total = PROMPT_CLAMP_TOTAL
    read_part = 60
    rem = total - read_part
    for relation, creation_part in (("under", rem - 1), ("at", rem), ("over", rem + 1)):
        accepted.append(
            _case_from_body(
                {
                    "authorization_id": AUTH_ID,
                    "actual_input_tokens": total,
                    "cache_read_input_tokens": read_part,
                    "cache_creation_input_tokens": creation_part,
                },
                tag=f"boundary:prompt_uncached_clamp:{relation}",
                authorization_requirement=TERRA_AUTHORIZATION_REQUIREMENT,
            )
        )

    # Price-tier prompt basis inputs around TIER_272K_THRESHOLD + 1
    # (stage_d.py:219-226).
    fugu_over_input = TIER_272K_THRESHOLD + 1
    for relation, tier_tokens in (
        ("under", fugu_over_input - 1),
        ("at", fugu_over_input),
        ("over", fugu_over_input + 1),
    ):
        accepted.append(
            _case_from_body(
                {
                    "authorization_id": AUTH_ID,
                    "actual_input_tokens": fugu_over_input,
                    "price_tier_input_tokens": tier_tokens,
                },
                tag=f"boundary:price_tier_prompt:{relation}",
                authorization_requirement=PRIVATE_TIER_AUTHORIZATION_REQUIREMENT,
            )
        )

    # Charge vs authorization hold inputs (gateway.py:4761,4932,4975).
    hold_relations: tuple[HoldRelation, ...] = ("under", "at", "over")
    for hold_rel in hold_relations:
        accepted.append(
            _case_from_body(
                {
                    "authorization_id": AUTH_ID,
                    "route_type": "chat.completions",
                    "actual_input_tokens": 100_000,
                    "actual_output_tokens": 10_000,
                },
                tag=f"boundary:hold:{hold_rel}",
                hold_relation=hold_rel,
                authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
            )
        )

    # User-model hold boundary inputs (gateway.py:4761-4773).
    for hold_rel, hold_micro in (
        ("under", USER_MODEL_HOLD_TEST_COST + 1),
        ("at", USER_MODEL_HOLD_TEST_COST),
        ("over", USER_MODEL_HOLD_TEST_COST - 1),
    ):
        accepted.append(
            _case_from_body(
                {
                    "authorization_id": AUTH_ID,
                    "route_type": "chat.completions",
                    "actual_input_tokens": 100_000,
                    "actual_output_tokens": 10_000,
                },
                tag=f"boundary:hold_user_model:{hold_rel}",
                hold_relation=hold_rel,
                authorization_requirement=AuthorizationRequirement(
                    route_kind="completion",
                    pricing_fixture="user_model",
                    usage_type="Credits",
                    model_id="trustedrouter/corpus-user-model",
                    user_provided_model=True,
                    user_model_prompt_price=1_000_000,
                    user_model_completion_price=2_000_000,
                    estimated_microdollars=hold_micro,
                ),
            )
        )

    # Selector hold boundary inputs (gateway.py:4929-4932).
    for hold_rel, hold_micro in (
        ("under", SELECTOR_HOLD_TEST_COST + 1),
        ("at", SELECTOR_HOLD_TEST_COST),
        ("over", SELECTOR_HOLD_TEST_COST - 1),
    ):
        accepted.append(
            _case_from_body(
                {
                    "authorization_id": AUTH_ID,
                    "route_type": shape_counts.SELECT_ROUTE,
                    "actual_input_tokens": 100_000,
                    "actual_output_tokens": 0,
                },
                tag=f"boundary:hold_selector:{hold_rel}",
                hold_relation=hold_rel,
                authorization_requirement=AuthorizationRequirement(
                    route_kind="select",
                    pricing_fixture="polyphemus_selector",
                    usage_type="Credits",
                    model_id=POLYPHEMUS_MODEL_ID,
                    provider="telluvian",
                    pricing_snapshot="none",
                    estimated_microdollars=hold_micro,
                ),
            )
        )

    # Token-billed video output limit boundary: under, at, and over 100,000 tokens
    # (video_billing.py:69-70, gateway.py:4698).
    for relation, out_tokens in (
        ("under", VIDEO_OUTPUT_TOKEN_LIMIT - 1),
        ("at", VIDEO_OUTPUT_TOKEN_LIMIT),
        ("over", VIDEO_OUTPUT_TOKEN_LIMIT + 1),
    ):
        accepted.append(
            _case_from_body(
                {
                    "authorization_id": AUTH_ID,
                    "route_type": "videos",
                    "actual_output_tokens": out_tokens,
                },
                tag=f"boundary:video_output_limit:{relation}",
                authorization_requirement=VIDEO_GUARD_AUTHORIZATION_REQUIREMENT,
            )
        )

    # Token-billed video reservation boundary: charge under, at, and over the
    # authorized reservation hold (gateway.py:4887-4892).
    for hold_rel, hold_micro in (
        ("under", VIDEO_RESERVATION_TEST_COST + 1),
        ("at", VIDEO_RESERVATION_TEST_COST),
        ("over", VIDEO_RESERVATION_TEST_COST - 1),
    ):
        accepted.append(
            _case_from_body(
                {
                    "authorization_id": AUTH_ID,
                    "route_type": "videos",
                    "actual_output_tokens": VIDEO_RESERVATION_TEST_TOKENS,
                },
                tag=f"boundary:video_reservation:{hold_rel}",
                hold_relation=hold_rel,
                authorization_requirement=AuthorizationRequirement(
                    route_kind="video",
                    pricing_fixture="video_token_billed",
                    usage_type="Credits",
                    video_pricing_snapshot=True,
                    video_mode="token",
                    video_output_token_limit=VIDEO_OUTPUT_TOKEN_LIMIT,
                    estimated_microdollars=hold_micro,
                ),
            )
        )

    # Schema-refused boundary bodies: expected to fail GatewaySettleRequest
    # validation and therefore have no shape signature.
    refused_specs: list[tuple[str, dict[str, Any]]] = [
        ("missing_authorization_id", {}),
        ("empty_authorization_id", {"authorization_id": ""}),
        ("zero_elapsed_seconds", {"authorization_id": AUTH_ID, "elapsed_seconds": 0}),
        ("zero_first_token_seconds", {"authorization_id": AUTH_ID, "first_token_seconds": 0}),
        ("empty_service_tier", {"authorization_id": AUTH_ID, "service_tier": ""}),
        ("long_service_tier", {"authorization_id": AUTH_ID, "service_tier": "a" * 21}),
        ("invalid_video_input_mode", {"authorization_id": AUTH_ID, "video_input_mode": "audio"}),
        ("null_streamed", {"authorization_id": AUTH_ID, "streamed": None}),
        ("null_usage_estimated", {"authorization_id": AUTH_ID, "usage_estimated": None}),
        (
            "null_additional_cost_microdollars",
            {"authorization_id": AUTH_ID, "additional_cost_microdollars": None},
        ),
    ]
    for field_name, (min_val, max_val) in INTEGER_FIELD_BOUNDS.items():
        if min_val is not None:
            refused_specs.append(
                (f"below_min:{field_name}", {"authorization_id": AUTH_ID, field_name: min_val - 1})
            )
        if max_val is not None:
            refused_specs.append(
                (f"above_max:{field_name}", {"authorization_id": AUTH_ID, field_name: max_val + 1})
            )

    for tag_suffix, body in refused_specs:
        raw = json.dumps(body, separators=(",", ":"))
        try:
            GatewaySettleRequest.model_validate_json(raw)
        except ValidationError as exc:
            first_err = exc.errors()[0]
            reason = f"{first_err['type']}: {first_err['msg']}"
            refused.append(RefusedCase(body=body, reason=reason, tag=f"refused:{tag_suffix}"))
        else:
            raise ValueError(f"expected refused case {tag_suffix!r} to fail validation")

    return accepted, refused


def boundary_cases() -> list[OlderCase]:
    """Explicit concrete numeric, clamp, and hold boundary cases accepted by the schema."""
    accepted, _refused = _partition_boundary_cases()
    return accepted


def generate_refused_cases() -> list[RefusedCase]:
    """Explicit older-wire bodies expected to fail `GatewaySettleRequest` validation."""
    _accepted, refused = _partition_boundary_cases()
    return refused


@dataclass(frozen=True)
class NamedExample:
    """One targeted named case specification with its authorization fixture."""

    tag: str
    fields: tuple[tuple[str, Any], ...]
    location: str
    kind: Kind = "settle"
    again: bool = False
    hold_relation: HoldRelation = "default"
    authorization_requirement: AuthorizationRequirement = DEFAULT_AUTHORIZATION_REQUIREMENT


_DESIGN_AUTH = AuthorizationRequirement(
    route_kind="design",
    pricing_fixture="design_receipt",
    usage_type="Credits",
    model_id=DESIGN_MODEL_ID,
    design_job_status="settle_due",
)
_FETCH_AUTH = AuthorizationRequirement(
    route_kind="fetch",
    pricing_fixture="fetch_request_fee",
    usage_type="Credits",
    model_id=FETCH_MODEL_ID,
    provider="deepseek",
    pricing_snapshot="required",
)
_TRANSCRIPTION_QUOTE_AUTH = AuthorizationRequirement(
    route_kind="transcription",
    pricing_fixture="transcription_audio_quote",
    usage_type="Credits",
    model_id="fish-audio/transcribe-1-pro",
    additional_cost_reservation_microdollars=ADDITIONAL_COST_RESERVATION,
)
_SPEECH_QUOTE_AUTH = AuthorizationRequirement(
    route_kind="speech",
    pricing_fixture="speech_character_quote",
    usage_type="Credits",
    model_id="x-ai/grok-voice-tts-1.0",
    additional_cost_reservation_microdollars=ADDITIONAL_COST_RESERVATION,
)
# Billed by the tokens that they report, at the prices of their admission, with
# nothing quoted beside them.
_TRANSCRIPTION_METERED_AUTH = AuthorizationRequirement(
    route_kind="transcription",
    pricing_fixture="transcription_tokens",
    pricing_snapshot="required",
    usage_type="Credits",
    model_id="google/gemini-3.5-transcribe",
)
_SPEECH_METERED_AUTH = AuthorizationRequirement(
    route_kind="speech",
    pricing_fixture="speech_tokens",
    pricing_snapshot="required",
    usage_type="Credits",
    model_id="google/gemini-3.8-flash-tts",
)
_VIDEO_FIXED_AUTH = AuthorizationRequirement(
    route_kind="video",
    pricing_fixture="video_fixed_price",
    usage_type="Credits",
    video_pricing_snapshot=True,
    video_mode="fixed",
    additional_cost_reservation_microdollars=ADDITIONAL_COST_RESERVATION,
)
_HOSTED_SURCHARGE_CREDITS_AUTH = AuthorizationRequirement(
    route_kind="hosted_surcharge",
    pricing_fixture="hosted_surcharge_reservation",
    usage_type="Credits",
    additional_cost_reservation_microdollars=ADDITIONAL_COST_RESERVATION,
)
_HOSTED_SURCHARGE_BYOK_AUTH = AuthorizationRequirement(
    route_kind="hosted_surcharge",
    pricing_fixture="hosted_surcharge_reservation",
    usage_type="BYOK",
    additional_cost_reservation_microdollars=ADDITIONAL_COST_RESERVATION,
)
_PRIORITY_AUTH = PRIORITY_AUTHORIZATION_REQUIREMENT
_PRIORITY_UNAVAILABLE_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="openai_no_priority",
    usage_type="Credits",
    provider="openai",
    model_id="openai/gpt-5.5",
    pricing_snapshot="none",
)
_CACHE_LIFETIME_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="cache_lifetimes",
    usage_type="Credits",
    provider="anthropic",
    model_id="anthropic/claude-haiku-5.5",
)
_NON_PRIVATE_272K_AUTH = TERRA_AUTHORIZATION_REQUIREMENT
_LEASED_TIMING_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    leased=True,
)
_ASYMMETRIC_REPLAY_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    finalized_outcome="settled",
    finalized_model_id="anthropic/claude-haiku-5.5",
    finalized_provider="anthropic",
    finalized_usage_type="BYOK",
    finalized_region="europe-west4",
)
_REFUNDED_REPLAY_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    finalized_outcome="refunded",
)
_REAPED_REPLAY_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    finalized_outcome="reaped_snapshot",
    finalized_cost_microdollars=4_321,
)
_ZERO_COST_SETTLED_REPLAY_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    finalized_outcome="settled",
    finalized_cost_microdollars=0,
)
_MISSING_OUTCOME_REPLAY_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    finalized_outcome=None,
)
_BYOK_SETTLE_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="BYOK",
)
_MIXED_FUNDING_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    secondary_usage_type="BYOK",
)
_MIXED_FUNDING_BG_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    secondary_usage_type="BYOK",
    with_background_tasks=True,
)
_MODEL_ONLY_BYOK_TO_CREDITS_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="BYOK",
    model_id="openai/gpt-5.6-luna",
    secondary_usage_type="Credits",
)
_MODEL_ONLY_CREDITS_TO_BYOK_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    model_id="openai/gpt-5.6-luna",
    secondary_usage_type="BYOK",
)
_INTERNAL_REFILL_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    service_surface="internal",
)
_BG_QUEUE_SCHEDULED_DRAIN_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    with_background_tasks=True,
    inline_drain=True,
)
_INLINE_DRAIN_DIRECT_AUTH = AuthorizationRequirement(
    route_kind="completion",
    pricing_fixture="positive_rate",
    usage_type="Credits",
    inline_drain=True,
)
_USER_MODEL_REFUNDED_REPLAY_AUTH = replace(
    USER_MODEL_AUTHORIZATION_REQUIREMENT,
    finalized_outcome="refunded",
)
_EQUAL_REQUEST_ID_AUTH = AuthorizationRequirement(
    authorization_id=EQUAL_REQUEST_AUTH_ID,
)

NAMED_EXAMPLES: tuple[NamedExample, ...] = (
    NamedExample(
        tag="named:design:ok",
        fields=(
            ("route_type", DESIGN_ROUTE_TYPE),
            ("actual_input_tokens", 100),
            ("actual_output_tokens", 50),
            ("additional_cost_microdollars", 0),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4810-4817",
        authorization_requirement=_DESIGN_AUTH,
    ),
    NamedExample(
        tag="named:design:fail_additional_cost",
        fields=(
            ("route_type", DESIGN_ROUTE_TYPE),
            ("actual_input_tokens", 100),
            ("actual_output_tokens", 50),
            ("additional_cost_microdollars", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4812-4816",
        authorization_requirement=_DESIGN_AUTH,
    ),
    NamedExample(
        tag="named:fetch:ok",
        fields=(
            ("route_type", FETCH_ROUTE_TYPE),
            ("additional_cost_microdollars", 0),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4820-4835",
        authorization_requirement=_FETCH_AUTH,
    ),
    NamedExample(
        tag="named:fetch:fail_additional_cost",
        fields=(
            ("route_type", FETCH_ROUTE_TYPE),
            ("additional_cost_microdollars", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4824-4835",
        authorization_requirement=_FETCH_AUTH,
    ),
    NamedExample(
        tag="named:transcription:additional_cost:ok",
        fields=(
            ("route_type", "audio.transcriptions"),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4838-4860,4899-4918",
        authorization_requirement=_TRANSCRIPTION_QUOTE_AUTH,
    ),
    NamedExample(
        tag="named:transcription:additional_cost:fail",
        fields=(
            ("route_type", "audio.transcriptions"),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION + 1),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4849-4856",
        authorization_requirement=_TRANSCRIPTION_QUOTE_AUTH,
    ),
    NamedExample(
        tag="named:speech:additional_cost:ok",
        fields=(
            ("route_type", "audio.speech"),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4863-4883,4899-4918",
        authorization_requirement=_SPEECH_QUOTE_AUTH,
    ),
    NamedExample(
        tag="named:speech:additional_cost:fail",
        fields=(
            ("route_type", "audio.speech"),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION + 1),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4873-4879",
        authorization_requirement=_SPEECH_QUOTE_AUTH,
    ),
    NamedExample(
        tag="named:video:additional_cost:ok",
        fields=(
            ("route_type", "videos"),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION),
        ),
        location="src/trusted_router/video_billing.py:68-73",
        authorization_requirement=_VIDEO_FIXED_AUTH,
    ),
    NamedExample(
        tag="named:video:additional_cost:fail",
        fields=(
            ("route_type", "videos"),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION + 1),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4906-4911",
        authorization_requirement=_VIDEO_FIXED_AUTH,
    ),
    NamedExample(
        tag="named:hosted_surcharge:responses_web_search_planner:ok",
        fields=(
            ("route_type", "responses.web_search.planner"),
            ("actual_input_tokens", 100),
            ("actual_output_tokens", 50),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4899-4918",
        authorization_requirement=_HOSTED_SURCHARGE_CREDITS_AUTH,
    ),
    NamedExample(
        tag="named:hosted_surcharge:responses_web_search_planner:fail_over_reservation",
        fields=(
            ("route_type", "responses.web_search.planner"),
            ("actual_input_tokens", 100),
            ("actual_output_tokens", 50),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION + 1),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4906-4911",
        authorization_requirement=_HOSTED_SURCHARGE_CREDITS_AUTH,
    ),
    NamedExample(
        tag="named:hosted_surcharge:chat_web_search_planner:ok",
        fields=(
            ("route_type", "chat.completions.web_search.planner"),
            ("actual_input_tokens", 100),
            ("actual_output_tokens", 50),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4899-4918",
        authorization_requirement=_HOSTED_SURCHARGE_CREDITS_AUTH,
    ),
    NamedExample(
        tag="named:hosted_surcharge:chat_web_search_planner:fail_byok",
        fields=(
            ("route_type", "chat.completions.web_search.planner"),
            ("actual_input_tokens", 100),
            ("actual_output_tokens", 50),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4912-4917",
        authorization_requirement=_HOSTED_SURCHARGE_BYOK_AUTH,
    ),
    NamedExample(
        tag="named:hosted_surcharge:messages:ok",
        fields=(
            ("route_type", "messages"),
            ("actual_input_tokens", 100),
            ("actual_output_tokens", 50),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4899-4918",
        authorization_requirement=_HOSTED_SURCHARGE_CREDITS_AUTH,
    ),
    NamedExample(
        tag="named:hosted_surcharge:images:ok",
        fields=(
            ("route_type", "images"),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4899-4918",
        authorization_requirement=_HOSTED_SURCHARGE_CREDITS_AUTH,
    ),
    NamedExample(
        tag="named:hosted_surcharge:images:fail_over_reservation",
        fields=(
            ("route_type", "images"),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION + 1),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4906-4911",
        authorization_requirement=_HOSTED_SURCHARGE_CREDITS_AUTH,
    ),
    NamedExample(
        tag="named:hosted_surcharge:unsupported_route:fail",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 100),
            ("actual_output_tokens", 50),
            ("additional_cost_microdollars", ADDITIONAL_COST_RESERVATION),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4900-4905",
        authorization_requirement=_HOSTED_SURCHARGE_CREDITS_AUTH,
    ),
    NamedExample(
        tag="named:priority:ok",
        fields=(
            ("route_type", "chat.completions"),
            ("service_tier", "priority"),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/openai_service_tiers.py:110-155",
        authorization_requirement=_PRIORITY_AUTH,
    ),
    NamedExample(
        tag="named:priority:cache_write_1h",
        fields=(
            ("route_type", "chat.completions"),
            ("service_tier", "priority"),
            ("actual_input_tokens", 250),
            ("cache_creation_input_tokens", 250),
            ("cache_creation_1h_input_tokens", 250),
        ),
        location="src/trusted_router/openai_service_tiers.py:137-140",
        authorization_requirement=_PRIORITY_AUTH,
    ),
    NamedExample(
        tag="named:priority:min_charge",
        fields=(
            ("route_type", "chat.completions"),
            ("service_tier", "priority"),
            ("actual_input_tokens", 1),
            ("cache_read_input_tokens", 1),
        ),
        location="src/trusted_router/openai_service_tiers.py:146-155",
        authorization_requirement=_PRIORITY_AUTH,
    ),
    NamedExample(
        tag="named:priority:zero_charge",
        fields=(
            ("route_type", "chat.completions"),
            ("service_tier", "priority"),
            ("actual_input_tokens", 0),
            ("actual_output_tokens", 0),
        ),
        location="src/trusted_router/openai_service_tiers.py:146-155",
        authorization_requirement=_PRIORITY_AUTH,
    ),
    NamedExample(
        tag="named:priority:fail_unavailable",
        fields=(
            ("route_type", "chat.completions"),
            ("service_tier", "priority"),
            ("actual_input_tokens", 100),
            ("actual_output_tokens", 50),
        ),
        location="src/trusted_router/authorize_candidates.py:741",
        authorization_requirement=_PRIORITY_UNAVAILABLE_AUTH,
    ),
    NamedExample(
        tag="named:cache_lifetime:zero",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 0),
            ("actual_output_tokens", 0),
            ("cache_read_input_tokens", 0),
            ("cache_creation_input_tokens", 0),
            ("cache_creation_1h_input_tokens", 0),
        ),
        location="src/trusted_router/stage_d.py:252-268",
        authorization_requirement=_CACHE_LIFETIME_AUTH,
    ),
    NamedExample(
        tag="named:cache_lifetime:rounds_to_zero",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 0),
            ("actual_output_tokens", 0),
            ("cache_creation_input_tokens", 2),
            ("cache_creation_1h_input_tokens", 1),
        ),
        location="src/trusted_router/stage_d.py:252-268",
        authorization_requirement=_CACHE_LIFETIME_AUTH,
    ),
    NamedExample(
        tag="named:cache_lifetime:mixed",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_000),
            ("cache_read_input_tokens", 5_000),
            ("cache_creation_input_tokens", 10_000),
            ("cache_creation_1h_input_tokens", 4_000),
        ),
        location="src/trusted_router/stage_d.py:249-268",
        authorization_requirement=_CACHE_LIFETIME_AUTH,
    ),
    NamedExample(
        tag="named:refund:benchmark",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_200),
            ("actual_output_tokens", 40),
            ("elapsed_seconds", 1.25),
            ("streamed", True),
            ("error_status", 503),
            ("error_type", "upstream_unavailable"),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4274-4286",
        kind="refund",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:refund:benchmark_repeat",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_200),
            ("actual_output_tokens", 40),
            ("elapsed_seconds", 1.25),
            ("streamed", True),
            ("error_status", 503),
            ("error_type", "upstream_unavailable"),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4274-4286",
        kind="refund",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:refund:synthetic_skips_benchmark",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_200),
            ("actual_output_tokens", 40),
            ("elapsed_seconds", 1.25),
            ("streamed", True),
            ("error_status", 503),
            ("error_type", "upstream_unavailable"),
            ("app", "TrustedRouter Synthetic"),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5086-5097",
        kind="refund",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:refund:funding_402_benchmark",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_200),
            ("actual_output_tokens", 0),
            ("elapsed_seconds", 0.5),
            ("streamed", False),
            ("error_status", 402),
            ("error_type", "provider_funding"),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4274-4286,5208",
        kind="refund",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:tier_272k:under",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", TIER_272K_THRESHOLD - 1),  # gitleaks:allow (token counts, not a key)
        ),
        location="src/trusted_router/stage_d.py:229-240",
        authorization_requirement=PRIVATE_TIER_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:tier_272k:at",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", TIER_272K_THRESHOLD),
        ),
        location="src/trusted_router/stage_d.py:229-240",
        authorization_requirement=PRIVATE_TIER_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:tier_272k:over",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", TIER_272K_THRESHOLD + 1),  # gitleaks:allow (token counts, not a key)
        ),
        location="src/trusted_router/stage_d.py:229-240",
        authorization_requirement=PRIVATE_TIER_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:tier_272k:basis_admitted_under",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 300_000),
            ("price_tier_input_tokens", TIER_272K_THRESHOLD),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4683-4686,6936-6948",
        authorization_requirement=PRIVATE_TIER_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:tier_272k:basis_admitted_over",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 300_000),
            ("price_tier_input_tokens", TIER_272K_THRESHOLD + 1),  # gitleaks:allow (token counts, not a key)
        ),
        location="src/trusted_router/routes/internal/gateway.py:4683-4686,6936-6948",
        authorization_requirement=PRIVATE_TIER_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:tier_272k:basis_ignored_non_private",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 300_000),
            ("price_tier_input_tokens", TIER_272K_THRESHOLD),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4683-4686,6936-6948",
        authorization_requirement=_NON_PRIVATE_272K_AUTH,
    ),
    NamedExample(
        tag="named:timing:floor_below",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_output_tokens", 10),
            ("elapsed_seconds", 0.0005),
            ("first_token_seconds", 0.0002),
            ("streamed", True),
            ("usage_estimated", False),
        ),
        location="src/trusted_router/storage_models.py:1339-1342",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:timing:floor_at",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_output_tokens", 10),
            ("elapsed_seconds", 0.001),
            ("first_token_seconds", 0.001),
            ("streamed", True),
            ("usage_estimated", False),
        ),
        location="src/trusted_router/storage_models.py:1339-1342",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:timing:floor_above",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_output_tokens", 10),
            ("elapsed_seconds", 0.003),
            ("first_token_seconds", 0.002),
            ("streamed", True),
            ("usage_estimated", False),
        ),
        location="src/trusted_router/storage_models.py:1339-1342",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:timing:elapsed_equal_first_token",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_output_tokens", 10),
            ("elapsed_seconds", 0.5),
            ("first_token_seconds", 0.5),
            ("streamed", True),
            ("usage_estimated", False),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5539-5541",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:timing:elapsed_before_first_token",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_output_tokens", 10),
            ("elapsed_seconds", 0.25),
            ("first_token_seconds", 0.5),
            ("streamed", True),
            ("usage_estimated", False),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5539-5541",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:timing:non_leased_control",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_output_tokens", 250),
            ("elapsed_seconds", 1.5),
            ("first_token_seconds", 0.25),
            ("streamed", True),
            ("usage_estimated", False),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5538-5546",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:timing:leased_control",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_output_tokens", 250),
            ("elapsed_seconds", 1.5),
            ("first_token_seconds", 0.25),
            ("streamed", True),
            ("usage_estimated", False),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5161-5180,5538-5546",
        authorization_requirement=_LEASED_TIMING_AUTH,
    ),
    NamedExample(
        tag="named:leased:refund",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_200),
            ("actual_output_tokens", 40),
            ("elapsed_seconds", 1.25),
            ("streamed", True),
            ("error_status", 503),
            ("error_type", "upstream_unavailable"),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5161-5180",
        kind="refund",
        authorization_requirement=_LEASED_TIMING_AUTH,
    ),
    NamedExample(
        tag="named:replay:asymmetric_settled",
        fields=(("route_type", "chat.completions"),),
        location="src/trusted_router/routes/internal/gateway.py:6251-6281",
        again=True,
        authorization_requirement=_ASYMMETRIC_REPLAY_AUTH,
    ),
    NamedExample(
        tag="named:replay:refunded",
        fields=(("route_type", "chat.completions"),),
        location="src/trusted_router/routes/internal/gateway.py:6251-6261",
        kind="refund",
        again=True,
        authorization_requirement=_REFUNDED_REPLAY_AUTH,
    ),
    NamedExample(
        tag="named:replay:reaped_snapshot",
        fields=(("route_type", "chat.completions"),),
        location="src/trusted_router/routes/internal/gateway.py:6251-6290",
        again=True,
        authorization_requirement=_REAPED_REPLAY_AUTH,
    ),
    NamedExample(
        tag="named:replay:zero_cost_settled",
        fields=(("route_type", "chat.completions"),),
        location="src/trusted_router/routes/internal/gateway.py:6251-6281",
        again=True,
        authorization_requirement=_ZERO_COST_SETTLED_REPLAY_AUTH,
    ),
    NamedExample(
        tag="named:replay:missing_outcome",
        fields=(("route_type", "chat.completions"),),
        location="src/trusted_router/routes/internal/gateway.py:6251-6265",
        again=True,
        authorization_requirement=_MISSING_OUTCOME_REPLAY_AUTH,
    ),
    NamedExample(
        tag="named:replay:user_model_refunded",
        fields=(("route_type", "chat.completions"),),
        location="src/trusted_router/routes/internal/gateway.py:4503,6251-6261",
        kind="refund",
        again=True,
        authorization_requirement=_USER_MODEL_REFUNDED_REPLAY_AUTH,
    ),
    NamedExample(
        tag="named:byok:settle_ok",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5707-5708",
        authorization_requirement=_BYOK_SETTLE_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:byok_fallback",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_endpoint", OTHER_ENDPOINT),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5707-5708",
        authorization_requirement=_MIXED_FUNDING_BG_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:byok_fallback_model",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_model", OTHER_MODEL),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5707-5708,6622-6629",
        authorization_requirement=_MIXED_FUNDING_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:byok_fallback_endpoint_alias",
        fields=(
            ("route_type", "chat.completions"),
            ("endpoint", OTHER_ENDPOINT),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5707-5708,6616-6620",
        authorization_requirement=_MIXED_FUNDING_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:byok_fallback_refund",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_endpoint", OTHER_ENDPOINT),
            ("error_status", 402),
            ("error_type", "provider_error"),
        ),
        location="src/trusted_router/routes/internal/gateway.py:4229-4238,5202,5707-5708",
        kind="refund",
        authorization_requirement=_MIXED_FUNDING_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:primary_endpoint_overrides_model",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_endpoint", FIRST_ENDPOINT),
            ("selected_model", OTHER_MODEL),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5707-5708,6616-6620",
        authorization_requirement=_MIXED_FUNDING_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:whitespace_selected_endpoint_alias",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_endpoint", "   "),
            ("endpoint", OTHER_ENDPOINT),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/schemas.py:60,727-729",
        authorization_requirement=_MIXED_FUNDING_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:whitespace_selected_model_alias",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_model", "   "),
            ("model", OTHER_MODEL),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/schemas.py:60,723-725",
        authorization_requirement=_MIXED_FUNDING_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:literal_secondary_endpoint",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_endpoint", "openai/gpt-5.6-terra@openai/byok"),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5707-5708,6616-6620",
        authorization_requirement=_MIXED_FUNDING_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:literal_secondary_model",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_model", "openai/gpt-5.6-terra"),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5707-5708,6622-6629",
        authorization_requirement=_MIXED_FUNDING_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:primary_endpoint_overrides_literal_model",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_endpoint", FIRST_ENDPOINT),
            ("selected_model", "openai/gpt-5.6-terra"),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5707-5708,6616-6620",
        authorization_requirement=_MIXED_FUNDING_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:model_only_byok_to_credits",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_endpoint", OTHER_ENDPOINT),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5707-5708,6616-6620",
        authorization_requirement=_MODEL_ONLY_BYOK_TO_CREDITS_AUTH,
    ),
    NamedExample(
        tag="named:mixed_funding:model_only_credits_to_byok",
        fields=(
            ("route_type", "chat.completions"),
            ("selected_endpoint", OTHER_ENDPOINT),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5707-5708,6616-6620",
        authorization_requirement=_MODEL_ONLY_CREDITS_TO_BYOK_AUTH,
    ),
    NamedExample(
        tag="named:request_id:padded_whitespace",
        fields=(
            ("route_type", "chat.completions"),
            ("request_id", "  req-valid  "),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/schemas.py:60,668",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:request_id:equals_authorization_id",
        fields=(
            ("route_type", "chat.completions"),
            ("request_id", EQUAL_REQUEST_AUTH_ID),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/storage_models.py:1353-1355",
        authorization_requirement=_EQUAL_REQUEST_ID_AUTH,
    ),
    NamedExample(
        tag="named:request_id:literal_auth_placeholder",
        fields=(
            ("route_type", "chat.completions"),
            ("request_id", AUTH_ID),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/storage_models.py:1353-1355",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:request_id:literal_first_model_placeholder",
        fields=(
            ("route_type", "chat.completions"),
            ("request_id", FIRST_MODEL),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/storage_models.py:1353-1355",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:internal_surface:refill",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5077-5082,5145-5147",
        authorization_requirement=_INTERNAL_REFILL_AUTH,
    ),
    NamedExample(
        tag="named:helpers:background_queue_scheduled_drain",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5602-5648",
        authorization_requirement=_BG_QUEUE_SCHEDULED_DRAIN_AUTH,
    ),
    NamedExample(
        tag="named:helpers:inline_drain_direct",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5649-5650",
        authorization_requirement=_INLINE_DRAIN_DIRECT_AUTH,
    ),
    NamedExample(
        tag="named:user_model:refund_503",
        fields=(
            ("route_type", "chat.completions"),
            ("error_status", 503),
            ("error_type", "upstream_unavailable"),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5796-5830",
        kind="refund",
        authorization_requirement=USER_MODEL_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:user_model:refund_caller_disconnect",
        fields=(
            ("route_type", "chat.completions"),
            ("error_status", 502),
            ("error_type", "client_closed"),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5796-5830",
        kind="refund",
        authorization_requirement=USER_MODEL_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:user_model:refund_timeout_no_status",
        fields=(
            ("route_type", "chat.completions"),
            ("error_type", "timeout"),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5796-5830",
        kind="refund",
        authorization_requirement=USER_MODEL_AUTHORIZATION_REQUIREMENT,
    ),
    NamedExample(
        tag="named:broadcast:strip_root_app_id",
        fields=(
            ("route_type", "chat.completions"),
            ("actual_input_tokens", 1_000),
            ("actual_output_tokens", 500),
            ("app_id", "forged-caller-app"),
        ),
        location="src/trusted_router/routes/internal/gateway.py:5623-5631",
        authorization_requirement=DEFAULT_AUTHORIZATION_REQUIREMENT,
    ),
)


def named_example_cases() -> list[OlderCase]:
    """Targeted named examples for money-sensitive branches and effective boundaries."""
    cases: list[OlderCase] = []
    for example in NAMED_EXAMPLES:
        body: dict[str, Any] = {"authorization_id": AUTH_ID}
        for key, value in example.fields:
            body[key] = copy.deepcopy(value)
        cases.append(
            _case_from_body(
                body,
                kind=example.kind,
                again=example.again,
                tag=example.tag,
                hold_relation=example.hold_relation,
                authorization_requirement=example.authorization_requirement,
            )
        )
    return cases


def signature_of(case: OlderCase) -> str:
    """Signature production would count for `case`, via `shape_counts.older_settle_signature`."""
    raw_json = json.dumps(case.body, separators=(",", ":"))
    validated = GatewaySettleRequest.model_validate_json(raw_json)
    return shape_counts.older_settle_signature(
        validated,
        case.authorization,
        success=case.success,
    )


_SETTLE_NAMES: Callable[[str], bool] = count_lines.SETTLE_NAMES


@dataclass(frozen=True)
class _Video:
    """A video that its provider makes: its length and its form."""

    model_id: str
    provider: str
    seconds: int
    resolution: str
    aspect_ratio: str = "16:9"

    def quote(self, sound: bool) -> int:
        """What a customer is charged for it where its price is fixed."""
        models = json.loads((Path(shape_counts.__file__).parents[1] / "data/video_discovery.json").read_text())["models"]
        for example in models[self.model_id]["examples"][self.provider]:
            if (example["resolution"], example["generate_audio"]) != (self.resolution, sound):
                continue
            if self.seconds == example["duration"]:
                return int(Decimal(example["cost_usd"]) * 1_000_000)
            if self.seconds in example.get("priced_durations", ()):
                return int(Decimal(example["usd_per_second"]) * self.seconds * 1_000_000)
        raise ValueError(f"no price for {self}")


# By whether its tokens are billed, the size of its length in seconds, and
# whether it has sound.
_VIDEOS: dict[tuple[bool, str, bool], _Video] = {
    (True, "1", False): _Video("tencent/vidu-video-q3-pro", "tencent", 1, "540p"),
    (True, "s", False): _Video("bytedance/seedance-2.0", "byteplus", 4, "720p"),
    (True, "s", True): _Video("bytedance/seedance-2.0", "byteplus", 4, "720p"),
    (False, "1", False): _Video("decart/lucy-restyle-2", "decart", 1, "720p", "source"),
    (False, "s", False): _Video("runway/gen-4.5", "runway", 5, "720p"),
    (False, "s", True): _Video("sand-ai/magi-2", "fal", 5, "1080p"),
}

# An image at a fixed price, by the size of its price and whether its provider
# reports tokens beside it.
_FIXED_PRICE_IMAGES: dict[tuple[str, bool], tuple[str, str]] = {
    ("m", False): ("recraft/recraftv4", "recraft"),
    ("l", False): ("recraft/recraftv4_pro", "recraft"),
    ("m", True): ("bytedance-seed/seedream-4.5", "byteplus"),
}
_METERED_IMAGE = AuthorizationRequirement(
    route_kind="image",
    pricing_fixture="image_tokens",
    usage_type="Credits",
    model_id="openai/gpt-image-2.5-flare",
    provider="openai",
)
# Its provider reports no input.
_OUTPUT_ONLY_IMAGE = replace(
    _METERED_IMAGE, model_id="tencent/minimax-image-h3", provider="tencent",
)


@lru_cache
def _least_audio_quote(route_word: str, size: str) -> int | None:
    """The least amount of a size that a text, or a recording, is quoted at."""
    if route_word == "audio.speech":
        speech = SPEECH_MODELS[cast(str, _SPEECH_QUOTE_AUTH.model_id)]
        quotes = (speech.quote(characters) for characters in range(1, speech.max_characters + 1))
    else:
        recording = TRANSCRIPTION_MODELS[cast(str, _TRANSCRIPTION_QUOTE_AUTH.model_id)]
        quotes = (recording.quote(seconds * 1_000) for seconds in range(1, recording.max_duration_seconds + 1))
    return next((quote for quote in quotes if shape_counts.size(quote) == size), None)


def _tokens(body: Mapping[str, Any]) -> tuple[int, int]:
    reported = GatewaySettleRequest.model_validate({"authorization_id": "gwa_fits", **body})
    return reported.input_count, reported.output_count


def _video_of(body: Mapping[str, Any]) -> _Video | None:
    """The video whose settle reports what `body` does, but for its form."""
    return _VIDEOS.get((
        _tokens(body)[1] > 0,
        shape_counts.size(body.get("video_duration_seconds") or 0),
        body.get("video_generate_audio") is True,
    ))


def _fixed_price_image(body: Mapping[str, Any]) -> tuple[str, str] | None:
    cost = body.get("additional_cost_microdollars") or 0
    return _FIXED_PRICE_IMAGES.get((shape_counts.size(cost), sum(_tokens(body)) > 0))


def _as_its_route_has_it(route_word: str, body: dict[str, Any]) -> dict[str, Any]:
    """The body with a price, a length and a form that the route can have: they
    are of the same sizes, so its signature stays what it is."""
    real: dict[str, Any] = {}
    cost = body.get("additional_cost_microdollars") or 0
    if route_word == "videos" and (video := _video_of(body)) is not None:
        real = {"video_duration_seconds": video.seconds, "video_resolution": video.resolution,
                "video_aspect_ratio": video.aspect_ratio}
        if cost:
            real["additional_cost_microdollars"] = video.quote(body.get("video_generate_audio") is True)
    elif route_word == "images" and cost and (image := _fixed_price_image(body)) is not None:
        (price,) = FIXED_IMAGE_PRICES_MICRODOLLARS[image[0]].values()
        real = {"additional_cost_microdollars": customer_fixed_price_microdollars(price)}
    elif route_word in ("audio.speech", "audio.transcriptions") and cost:
        quote = _least_audio_quote(route_word, shape_counts.size(cost))
        real = {} if quote is None else {"additional_cost_microdollars": quote}
    return {name: real.get(name, value) if value is not None else None for name, value in body.items()}


def _authorization_that_fits(route_word: str, body: dict[str, Any]) -> AuthorizationRequirement:
    """The kind of authorization that a request of this shape was made with: one
    that its route settles, of audio, an image and a video by their tokens if it
    reports any, and with the additional cost reserved that it reports. With
    another, the settle is refused before anything is charged."""
    fits = ROUTE_AUTHORIZATION_REQUIREMENTS.get(route_word, DEFAULT_AUTHORIZATION_REQUIREMENT)
    cost = body.get("additional_cost_microdollars") or 0
    given, output = _tokens(body)
    tokens = output + given
    if route_word == "audio.speech":
        fits = _SPEECH_METERED_AUTH if tokens else _SPEECH_QUOTE_AUTH
    elif route_word == "audio.transcriptions":
        fits = _TRANSCRIPTION_METERED_AUTH if tokens else _TRANSCRIPTION_QUOTE_AUTH
    elif route_word == "videos":
        if output:
            fits = replace(VIDEO_GUARD_AUTHORIZATION_REQUIREMENT, video_output_token_limit=max(output, VIDEO_OUTPUT_TOKEN_LIMIT))
        if (video := _video_of(body)) is not None:
            fits = replace(fits, model_id=video.model_id, provider=video.provider)
    elif route_word == "images":
        if not cost:
            fits = _METERED_IMAGE if given or not output else _OUTPUT_ONLY_IMAGE
        elif (image := _fixed_price_image(body)) is not None:
            fits = replace(_METERED_IMAGE, pricing_fixture="image_fixed_price", model_id=image[0], provider=image[1])
    if not cost:
        return fits
    if fits is DEFAULT_AUTHORIZATION_REQUIREMENT:
        fits = _HOSTED_SURCHARGE_CREDITS_AUTH
    return replace(fits, additional_cost_reservation_microdollars=cost)


def case_for(signature: str) -> OlderCase:
    """Invert an older-wire settle signature back to a concrete `OlderCase`.

    Accepts any older-wire signature allowed by `shape_counts.settle_names()`
    whose `(field, class)` pairs are producible and whose `route` and
    `endpoint` words are consistent with the `route_type`, `endpoint`, and
    `selected_endpoint` field classes. Raises `ValueError` otherwise.
    """
    if not _SETTLE_NAMES(signature):
        raise ValueError(f"signature not allowed by settle_names(): {signature!r}")
    match = _OLDER_SIGNATURE_RE.fullmatch(signature)
    if match is None:
        raise ValueError(f"not an older-wire shape signature: {signature!r}")

    kind = cast(Kind, match.group("kind"))
    again = match.group("again") == "1"
    endpoint_word = cast(EndpointRelation, match.group("endpoint"))
    route_word = match.group("route")
    field_chars = match.group("fields")
    has_extra = match.group("extra") == "1"

    if len(field_chars) != len(COUNTED_FIELDS):
        raise ValueError(
            f"expected {len(COUNTED_FIELDS)} field classes, got {len(field_chars)}: {signature!r}"
        )
    if route_word not in ROUTE_REPRESENTATIVES:
        raise ValueError(f"unknown route word {route_word!r}: {signature!r}")

    for field_name, cls in zip(COUNTED_FIELDS, field_chars, strict=True):
        if (field_name, cls) not in REPRESENTATIVES:
            reason = UNPRODUCIBLE_PAIRS.get((field_name, cls), "no candidate validates")
            raise ValueError(f"unproducible ({field_name}, {cls!r}): {reason}")

    route_cls = field_chars[FIELD_INDEX["route_type"]]
    if route_cls in ("-", "n") and route_word != "none":
        raise ValueError(
            f"route={route_word} requires route_type class 'p', got {route_cls!r}"
        )
    if route_cls == "p" and route_word == "none":
        raise ValueError("route=none requires route_type class '-' or 'n', got 'p'")

    ep_cls = field_chars[FIELD_INDEX["endpoint"]]
    sel_cls = field_chars[FIELD_INDEX["selected_endpoint"]]
    if ep_cls in ("-", "n") and sel_cls in ("-", "n") and endpoint_word != "none":
        raise ValueError(
            f"endpoint={endpoint_word} requires endpoint or selected_endpoint class 'p', "
            f"got endpoint={ep_cls!r} and selected_endpoint={sel_cls!r}"
        )
    if ep_cls == "p" and endpoint_word == "none":
        raise ValueError(
            f"endpoint=none is impossible when endpoint has class 'p' "
            f"(selected_endpoint={sel_cls!r})"
        )

    body: dict[str, Any] = {"authorization_id": AUTH_ID}
    special = {"route_type", "endpoint", "selected_endpoint"}
    for field_name, cls in zip(COUNTED_FIELDS, field_chars, strict=True):
        if field_name in special or cls == "-":
            continue
        body[field_name] = copy.deepcopy(REPRESENTATIVES[(field_name, cls)])

    if route_cls == "n":
        body["route_type"] = None
    elif route_cls == "p":
        body["route_type"] = ROUTE_REPRESENTATIVES[route_word]

    if sel_cls == "p":
        if endpoint_word == "first":
            body["selected_endpoint"] = FIRST_ENDPOINT
        elif endpoint_word == "other":
            body["selected_endpoint"] = OTHER_ENDPOINT
        else:
            # older_settle_signature evaluates (selected_endpoint or endpoint) is None,
            # so selected_endpoint="" with endpoint omitted or null yields endpoint=none.
            body["selected_endpoint"] = ""
        if ep_cls == "n":
            body["endpoint"] = None
        elif ep_cls == "p":
            body["endpoint"] = OTHER_ENDPOINT
    else:
        if sel_cls == "n":
            body["selected_endpoint"] = None
        if ep_cls == "n":
            body["endpoint"] = None
        elif ep_cls == "p":
            body["endpoint"] = FIRST_ENDPOINT if endpoint_word == "first" else OTHER_ENDPOINT

    if has_extra:
        body[EXTRA_FIELD] = "x"
    body = _as_its_route_has_it(route_word, body)

    return OlderCase(
        body=body,
        kind=kind,
        again=again,
        endpoint_relation=endpoint_word,
        tag="case_for",
        authorization_requirement=_authorization_that_fits(route_word, body),
    )


def _base_cases() -> list[OlderCase]:
    """Generate the non-observed corpus of older-wire settle/refund cases."""
    singles = singles_cases()
    pairs = pairwise_cases()
    crossings = crossing_cases()
    words = word_cases()
    encodings = encoding_cases(pairs)
    boundaries = boundary_cases()
    named = named_example_cases()
    invalid_reps = invalid_representative_cases()
    return [*singles, *pairs, *crossings, *words, *encodings, *boundaries, *named, *invalid_reps]


def generate_cases(
    *,
    base_cases: Iterable[OlderCase] | None = None,
    kinds_path: Path | None = None,
) -> list[OlderCase]:
    """Generate the full deterministic corpus of older-wire settle/refund cases."""
    from tests.terminal_corpus import observed

    base = _base_cases() if base_cases is None else list(base_cases)
    existing = {signature_of(case) for case in base}
    path = observed.KINDS_PATH if kinds_path is None else kinds_path
    return [*base, *observed.older_cases(existing, path=path)]


CountLineError = count_lines.CountLineError


@dataclass(frozen=True)
class GapReport:
    """Uncovered older-wire signatures from count lines and ignored totals.

    `invalid_older` holds `settle_shapes` names beginning `"wire=older "`
    (other than `shape_counts.OLDER_NOT_ADMITTED`) that `settle_names()`
    allows yet `case_for()` cannot turn into a case, sorted largest count
    first (ties broken alphabetically). `more_lines` counts `settle_shapes`
    lines with `more=1`, where the process had names left unwritten.
    """

    missing: tuple[tuple[str, int], ...]
    covered_total: int
    missing_total: int
    other_metrics: int
    async_v1: int
    other: int
    invalid: int
    not_admitted: int
    invalid_older: tuple[tuple[str, int], ...] = ()
    invalid_older_total: int = 0
    more_lines: int = 0


_TALLY_VALIDATORS: dict[str, Callable[[str], bool]] = dict(count_lines.TALLY_VALIDATORS)


def _parse_count_line(line: str, line_number: int) -> tuple[str, bool, dict[str, int]] | None:
    """Parse one `shape_counts` count line into `(metric, more, counts)`."""
    return count_lines.parse_count_line(
        line, line_number, tally_validators=_TALLY_VALIDATORS
    )


def _is_reconstructible_older_signature(name: str, cache: dict[str, bool]) -> bool:
    """True when `name` matches the grammar and `case_for(name)` can build a case."""
    cached = cache.get(name)
    if cached is not None:
        return cached
    try:
        case_for(name)
    except ValueError:
        cache[name] = False
        return False
    cache[name] = True
    return True


def gaps(lines: Iterable[str], cases: Iterable[OlderCase]) -> GapReport:
    """Report older-wire signatures counted in `lines` that no case in `cases` covers.

    Lines that do not start with `shape_counts.PREFIX` are ignored. Any line
    starting with `shape_counts.PREFIX` must match the exact count record
    format (`metric=<metric> more=<0|1> counts=<JSON object>`), name a known
    tally, carry positive whole-number counts in a non-empty JSON object with
    no duplicate keys or trailing content, and contain only names allowed by
    that tally's validator (or `"other"` / `"invalid"`), or `CountLineError` is
    raised with the 1-based line number.

    Sums counts across lines for `metric=settle_shapes`, returns uncovered
    valid older-wire signatures sorted largest count first (ties broken
    alphabetically), reports names beginning `"wire=older "` that `case_for()`
    cannot turn into a case separately in `invalid_older`, counts
    `settle_shapes` lines with `more=1` in `more_lines`, and reports totals
    separately for other metrics, `async-v1` signatures, `"other"`, `"invalid"`,
    and `shape_counts.OLDER_NOT_ADMITTED`.
    """
    covered: set[str] = {signature_of(case) for case in cases}
    older_counts: dict[str, int] = {}
    invalid_older_counts: dict[str, int] = {}
    validation_cache: dict[str, bool] = {}
    other_metrics = 0
    async_v1 = 0
    other = 0
    invalid = 0
    not_admitted = 0
    more_lines = 0

    for line_number, line in enumerate(lines, 1):
        parsed = _parse_count_line(line, line_number)
        if parsed is None:
            continue
        metric, more, counts = parsed
        if metric != shape_counts.SETTLES.metric:
            other_metrics += sum(counts.values())
            continue
        if more:
            more_lines += 1
        for name, count in counts.items():
            if name == shape_counts.OTHER:
                other += count
            elif name == shape_counts.INVALID:
                invalid += count
            elif name == shape_counts.OLDER_NOT_ADMITTED:
                not_admitted += count
            elif name.startswith("wire=async-v1 "):
                async_v1 += count
            elif name.startswith("wire=older "):
                if name in covered or _is_reconstructible_older_signature(name, validation_cache):
                    older_counts[name] = older_counts.get(name, 0) + count
                else:
                    invalid_older_counts[name] = invalid_older_counts.get(name, 0) + count
            else:
                invalid += count

    missing = tuple(
        sorted(
            ((sig, count) for sig, count in older_counts.items() if sig not in covered),
            key=lambda item: (-item[1], item[0]),
        )
    )
    invalid_older = tuple(
        sorted(
            invalid_older_counts.items(),
            key=lambda item: (-item[1], item[0]),
        )
    )
    covered_total = sum(count for sig, count in older_counts.items() if sig in covered)
    missing_total = sum(count for _, count in missing)
    invalid_older_total = sum(count for _, count in invalid_older)
    return GapReport(
        missing=missing,
        covered_total=covered_total,
        missing_total=missing_total,
        other_metrics=other_metrics,
        async_v1=async_v1,
        other=other,
        invalid=invalid,
        not_admitted=not_admitted,
        invalid_older=invalid_older,
        invalid_older_total=invalid_older_total,
        more_lines=more_lines,
    )
