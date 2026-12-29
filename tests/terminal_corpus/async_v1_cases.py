"""Representative discovery, pairwise covering arrays, and counted case generation for async-v1."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError

from tests.terminal_corpus.async_v1_fixtures import (
    CORPUS_FIXTURE,
    DEFAULT_COMPLETION_PRICE,
    DEFAULT_PROMPT_PRICE,
    EPOCH,
    EXCLUDES_CACHE_MODEL_ID,
    EXPIRED_TICKET_NOW,
    INCLUDES_CACHE_ENDPOINT_ID,
    INCLUDES_CACHE_MODEL_ID,
    INCLUDES_CACHE_PROVIDER,
    INT64_MAX,
    JOURNAL_REGION,
    NOW,
    OTHER_JOURNAL_REGION,
    RESELLER_EXCLUDES_CACHE_ENDPOINT_ID,
    RESELLER_INCLUDES_CACHE_ENDPOINT_ID,
    RESELLER_PROVIDER,
    STALE_EPOCH,
    UNSET,
    WORKSPACE_ID,
    AdmissionState,
    AsyncV1Case,
    AuthorizationRequirement,
    CandidatesWord,
    DrainHealthRecord,
    HandlerFixture,
    HandoffFixtureName,
    Kind,
    Mode,
    ModelName,
    PromptConvention,
    _endpoint_id_of_len,
    _model_id_of_len,
    build_case,
    build_counted_case,
    default_endpoints,
    make_endpoint,
    require_default_int_max_str_digits,
)
from trusted_router import billing_snapshot as billing
from trusted_router.pricing import PriceTier
from trusted_router.services import shape_counts

# -- representatives and pricing-unaccepted triples --------------------------

MODEL_NAMES: tuple[ModelName, ...] = ("raw", "usage", "observed")
MODEL_TYPES: dict[ModelName, type[Any]] = {
    "raw": billing.RawUsage,
    "usage": billing.NormalizedUsage,
    "observed": billing.Eligibility,
}

RAW_COUNTED_FIELDS: tuple[str, ...] = tuple(billing.RawUsage.model_fields)
USAGE_COUNTED_FIELDS: tuple[str, ...] = tuple(billing.NormalizedUsage.model_fields)
OBSERVED_COUNTED_FIELDS: tuple[str, ...] = tuple(billing.Eligibility.model_fields)

MODEL_COUNTED_FIELDS: dict[ModelName, tuple[str, ...]] = {
    "raw": RAW_COUNTED_FIELDS,
    "usage": USAGE_COUNTED_FIELDS,
    "observed": OBSERVED_COUNTED_FIELDS,
}
RAW_FIELD_INDEX: dict[str, int] = {name: i for i, name in enumerate(RAW_COUNTED_FIELDS)}
USAGE_FIELD_INDEX: dict[str, int] = {name: i for i, name in enumerate(USAGE_COUNTED_FIELDS)}
OBSERVED_FIELD_INDEX: dict[str, int] = {name: i for i, name in enumerate(OBSERVED_COUNTED_FIELDS)}

# Candidate JSON values tried per class character through real validation and
# `shape_counts.field_class`.
CANDIDATES: dict[str, tuple[Any, ...]] = {
    "n": (None,),
    "t": (True,),
    "f": (False,),
    "0": (0,),
    "1": (1,),
    "s": (250, 2, 999),
    "m": (25_000, 1_000, 99_999),
    "l": (100_000, 250_000, INT64_MAX),
    "p": ("x", "text", 1.5, {"k": "v"}, ["a"]),
}

# Field-specific representatives tried ahead of generic `CANDIDATES` for
# Eligibility string fields that `billing.exclusion` constrains beyond the
# Pydantic string type.
PREFERRED_REPRESENTATIVES: dict[tuple[ModelName, str, str], Any] = {
    ("observed", "usage_type", "p"): "Credits",
    ("observed", "authority", "p"): "local",
    ("observed", "route_type", "p"): "chat.completions",
    ("observed", "service_tier", "p"): "default",
}

_EXCLUDED_INT_OBSERVED_FIELDS: tuple[str, ...] = (
    "app_markup", "custom_markup", "receipt_fee", "request_fee",
)
_EXCLUDED_BOOL_OBSERVED_FIELDS: tuple[str, ...] = (
    "custom_model", "user_model", "tool_cost", "search_cost", "image_cost", "video_cost",
    "partner", "liberty", "native_batch", "fusion", "polyphemus", "private_tier_basis",
)
BILLING_EXCLUSION_LOOP_FIELDS: tuple[str, ...] = (
    *_EXCLUDED_INT_OBSERVED_FIELDS,
    *_EXCLUDED_BOOL_OBSERVED_FIELDS,
)

PRICING_UNACCEPTED_TRIPLES: dict[tuple[ModelName, str, str], str] = {
    ("observed", "typed", "f"): "billing_snapshot.exclusion rejects typed=False as 'untyped' in billing.evaluate/price",
    **{
        ("observed", fn, cls): f"billing_snapshot.exclusion rejects positive {fn} as '{fn}' in billing.evaluate/price"
        for fn in _EXCLUDED_INT_OBSERVED_FIELDS
        for cls in ("1", "s", "m", "l")
    },
    **{
        ("observed", fn, "t"): f"billing_snapshot.exclusion rejects {fn}=True as '{fn}' in billing.evaluate/price"
        for fn in _EXCLUDED_BOOL_OBSERVED_FIELDS
    },
}


@dataclass(frozen=True)
class UsageWitness:
    """One `(snapshot_shape, raw_usage)` witness that evaluates to a target `NormalizedUsage` class."""

    prompt_convention: PromptConvention
    raw_usage: dict[str, Any]
    value: int


def _parse_declared_classes(model_name: ModelName) -> dict[str, tuple[str, ...]]:
    """Parse per-field class characters from `shape_counts.fields_pattern()`."""
    model = MODEL_TYPES[model_name]
    counted = MODEL_COUNTED_FIELDS[model_name]
    pattern = shape_counts.fields_pattern(model)
    groups = re.findall(r"\[([^\[\]]+)\]", pattern)
    if "".join(f"[{group}]" for group in groups) != pattern or len(groups) != len(counted):
        raise ValueError(f"unexpected fields_pattern for {model_name}: {pattern!r}")
    return {
        field_name: tuple(group)
        for field_name, group in zip(counted, groups, strict=True)
    }


DECLARED_CLASSES: dict[ModelName, dict[str, tuple[str, ...]]] = {
    model_name: _parse_declared_classes(model_name) for model_name in MODEL_NAMES
}


def declared_classes(model_name: ModelName, field_name: str) -> tuple[str, ...]:
    """Class characters `shape_counts` allows for one field of `model_name`."""
    return DECLARED_CLASSES[model_name][field_name]


def _snapshot_shapes_for_discovery() -> tuple[tuple[PromptConvention, billing.BillingSnapshot, str], ...]:
    """Standard includes_cache and excludes_cache snapshot shapes for representative search."""
    shapes: list[tuple[PromptConvention, billing.BillingSnapshot, str]] = []
    for conv in ("includes_cache", "excludes_cache"):
        ep = make_endpoint(prompt_convention=conv)
        snap = billing.build_snapshot([ep], billing.Eligibility())
        shapes.append((conv, snap, ep.id))
    return tuple(shapes)


def _validate_raw_candidate(
    field_name: str,
    raw_dict: dict[str, Any],
    shapes: tuple[tuple[PromptConvention, billing.BillingSnapshot, str], ...],
) -> str | None:
    """Validate `raw_dict` through `RawUsage` and `billing.evaluate`; return `field_name`'s class."""
    try:
        validated = billing.RawUsage.model_validate(raw_dict)
    except (TypeError, ValueError, ValidationError):
        return None
    observed = billing.Eligibility()
    for _conv, snap, ep_id in shapes:
        try:
            billing.evaluate(snap, ep_id, validated, observed)
        except (TypeError, ValueError, OverflowError):
            continue
        return shape_counts.field_class(
            field_name in validated.model_fields_set,
            getattr(validated, field_name, None),
        )
    return None


def _validate_observed_candidate(
    field_name: str,
    observed_dict: dict[str, Any],
    snap: billing.BillingSnapshot,
    ep_id: str,
) -> str | None:
    """Validate `observed_dict` through `parse_eligibility` and `billing.evaluate`."""
    try:
        raw_json = json.dumps(observed_dict, separators=(",", ":"))
        validated = billing.parse_eligibility(raw_json)
        billing.evaluate(
            snap,
            ep_id,
            billing.RawUsage(input_tokens=1, output_tokens=1),
            validated,
        )
    except (TypeError, ValueError, ValidationError, OverflowError):
        return None
    return shape_counts.field_class(
        field_name in validated.model_fields_set,
        getattr(validated, field_name, None),
    )


def discover_representatives() -> tuple[
    dict[tuple[ModelName, str, str], Any],
    frozenset[tuple[ModelName, str, str]],
]:
    """Discover a concrete representative for every pricing-accepted `(model, field, class)` triple.

    - For `raw` (`RawUsage`): tries candidates through `RawUsage.model_validate`,
      `billing.evaluate`, and `shape_counts.field_class`.
    - For `observed` (`Eligibility`): tries candidates through `parse_eligibility`,
      `billing.evaluate` (including `require_eligible`), and `shape_counts.field_class`.
    - For `usage` (`NormalizedUsage`): searches over the discovered `raw`
      representatives and both snapshot prompt conventions via real
      `billing.evaluate`, recording a `UsageWitness` for each reached class.

    Returns `(representatives, pricing_unaccepted)`.
    """
    shapes = _snapshot_shapes_for_discovery()
    default_snap = shapes[0][1]
    default_ep_id = shapes[0][2]

    representatives: dict[tuple[ModelName, str, str], Any] = {}
    pricing_unaccepted: set[tuple[ModelName, str, str]] = set()

    def _discover_model_field_reps(
        model_name: ModelName,
        fields: tuple[str, ...],
        validator: Callable[[str, dict[str, Any]], str | None],
        base_dict: dict[str, Any],
    ) -> None:
        for field_name in fields:
            for cls in declared_classes(model_name, field_name):
                if cls == "-":
                    if validator(field_name, dict(base_dict)) == "-":
                        representatives[(model_name, field_name, cls)] = UNSET
                    else:
                        pricing_unaccepted.add((model_name, field_name, cls))
                    continue
                pool: tuple[Any, ...] = CANDIDATES[cls]
                if (model_name, field_name, cls) in PREFERRED_REPRESENTATIVES:
                    pool = (PREFERRED_REPRESENTATIVES[(model_name, field_name, cls)], *pool)
                for candidate in pool:
                    candidate_dict = dict(base_dict)
                    candidate_dict[field_name] = copy.deepcopy(candidate)
                    if validator(field_name, candidate_dict) == cls:
                        representatives[(model_name, field_name, cls)] = copy.deepcopy(candidate)
                        break
                else:
                    pricing_unaccepted.add((model_name, field_name, cls))

    _discover_model_field_reps(
        "raw",
        RAW_COUNTED_FIELDS,
        lambda fn, d: _validate_raw_candidate(fn, d, shapes),
        {"input_tokens": 300_000, "output_tokens": 300_000},
    )
    _discover_model_field_reps(
        "observed",
        OBSERVED_COUNTED_FIELDS,
        lambda fn, d: _validate_observed_candidate(fn, d, default_snap, default_ep_id),
        {},
    )

    def _raw_vals(field_name: str, *, skip_omitted: bool = True) -> list[Any]:
        return [
            representatives[("raw", field_name, cls)]
            for cls in declared_classes("raw", field_name)
            if (not skip_omitted or cls != "-") and ("raw", field_name, cls) in representatives
        ]

    raw_in_vals = _raw_vals("input_tokens", skip_omitted=False)
    raw_out_vals = _raw_vals("output_tokens", skip_omitted=False)
    max_in, max_out = (max(raw_in_vals) if raw_in_vals else 0), (max(raw_out_vals) if raw_out_vals else 0)
    candidate_raws: list[dict[str, Any]] = [
        *({"input_tokens": i, "output_tokens": o} for i in raw_in_vals for o in raw_out_vals),
        *(
            {"input_tokens": i, "output_tokens": 0, "cache_read_tokens": cr}
            for i in raw_in_vals
            for cr in _raw_vals("cache_read_tokens")
        ),
        *(
            {"input_tokens": i, "output_tokens": 0, "cache_creation_tokens": cw}
            for i in raw_in_vals
            for cw in _raw_vals("cache_creation_tokens")
        ),
        *(
            {"input_tokens": max_in, "output_tokens": max_out, "reasoning_tokens": r}
            for r in _raw_vals("reasoning_tokens")
        ),
    ]

    observed_default = billing.Eligibility()
    for conv, snap, ep_id in shapes:
        for raw_dict in candidate_raws:
            try:
                raw_model = billing.RawUsage.model_validate(raw_dict)
                evaluated = billing.evaluate(snap, ep_id, raw_model, observed_default)
            except (TypeError, ValueError, ValidationError, OverflowError):
                continue
            usage = evaluated.usage
            for field_name in USAGE_COUNTED_FIELDS:
                val = getattr(usage, field_name)
                cls = shape_counts.field_class(field_name in usage.model_fields_set, val)
                key: tuple[ModelName, str, str] = ("usage", field_name, cls)
                if key not in representatives:
                    representatives[key] = UsageWitness(
                        prompt_convention=conv,
                        raw_usage=copy.deepcopy(raw_dict),
                        value=val,
                    )

    for field_name in USAGE_COUNTED_FIELDS:
        for cls in declared_classes("usage", field_name):
            if ("usage", field_name, cls) not in representatives:
                pricing_unaccepted.add(("usage", field_name, cls))

    return representatives, frozenset(pricing_unaccepted)


REPRESENTATIVES, DISCOVERED_PRICING_UNACCEPTED = discover_representatives()


def discover_counted_representatives() -> dict[tuple[ModelName, str, str], Any]:
    """Discover a schema-valid representative for every counted `(model, field, class)` triple.

    Reuses accepted `REPRESENTATIVES` whenever a class has an eligible witness,
    and validates the remaining 29 excluded `Eligibility` classes through
    `billing.parse_eligibility` and `shape_counts.field_class`.
    """
    reps: dict[tuple[ModelName, str, str], Any] = dict(REPRESENTATIVES)
    for field_name in OBSERVED_COUNTED_FIELDS:
        for cls in declared_classes("observed", field_name):
            key: tuple[ModelName, str, str] = ("observed", field_name, cls)
            if key in reps:
                continue
            if cls == "-":
                validated = billing.parse_eligibility("{}")
                if shape_counts.field_class(field_name in validated.model_fields_set, getattr(validated, field_name)) == "-":
                    reps[key] = UNSET
                continue
            for candidate in CANDIDATES[cls]:
                try:
                    obs_json = json.dumps({field_name: candidate}, separators=(",", ":"))
                    validated = billing.parse_eligibility(obs_json)
                except (TypeError, ValueError, ValidationError, OverflowError):
                    continue
                if shape_counts.field_class(field_name in validated.model_fields_set, getattr(validated, field_name)) == cls:
                    reps[key] = copy.deepcopy(candidate)
                    break
    return reps


COUNTED_REPRESENTATIVES: dict[tuple[ModelName, str, str], Any] = discover_counted_representatives()

ACCEPTED_CLASSES: dict[ModelName, dict[str, tuple[str, ...]]] = {
    model_name: {
        field_name: tuple(
            cls
            for cls in declared_classes(model_name, field_name)
            if (model_name, field_name, cls) in REPRESENTATIVES
        )
        for field_name in MODEL_COUNTED_FIELDS[model_name]
    }
    for model_name in MODEL_NAMES
}

COUNTED_CLASSES: dict[ModelName, dict[str, tuple[str, ...]]] = {
    model_name: {
        field_name: tuple(
            cls
            for cls in declared_classes(model_name, field_name)
            if (model_name, field_name, cls) in COUNTED_REPRESENTATIVES
        )
        for field_name in MODEL_COUNTED_FIELDS[model_name]
    }
    for model_name in MODEL_NAMES
}


# -- signature words, baseline, and charge classes ---------------------------

KINDS: tuple[Kind, ...] = ("settle", "refund")
MODES: tuple[Mode, ...] = ("async", "sync")
CANDIDATE_WORDS: tuple[CandidatesWord, ...] = ("1", "s")
REACHABLE_ROUTES: tuple[str, ...] = shape_counts.ASYNC_ROUTES
UNREACHABLE_ROUTE_WORDS: tuple[str, ...] = tuple(
    sorted(
        (
            set(shape_counts.ROUTES)
            | set(shape_counts.ROUTE_FAMILIES)
            | set(shape_counts.ROUTE_WORDS)
        )
        - set(REACHABLE_ROUTES)
    )
)
STREAM_WORDS: tuple[str, ...] = ("f", "t")
CHARGE_CLASSES: tuple[str, ...] = ("0", "1", "s", "m", "l")

# Plain baseline token counts (300_000 = class 'l'). Chosen above the 'l'
# representative (100_000) so setting cache_read, cache_creation, or reasoning to
# any single pricing-accepted class (including 'l') stays valid under includes_cache
# without changing any other usage field's class.
BASELINE_INPUT_TOKENS: int = 300_000
BASELINE_OUTPUT_TOKENS: int = 300_000


def baseline_case() -> AsyncV1Case:
    """Plain baseline settle case with all optional raw and observed fields omitted."""
    return build_case(
        raw_usage={
            "input_tokens": BASELINE_INPUT_TOKENS,
            "output_tokens": BASELINE_OUTPUT_TOKENS,
        },
        observed={},
        kind="settle",
        mode="async",
        candidates="1",
        tag="baseline",
    )


def max_evaluated_charge_case(*, handoff: HandoffFixtureName = "memory") -> AsyncV1Case:
    """Settle reaching the largest charge `billing.evaluate` can return.

    `TerminalEnvelope.charge_micro` uses `UInt` (`<= 2^63 - 1`), yet
    `billing.evaluate` checks `checked(tokens * rate)` and
    `checked(product + 500_000)` before `// 1_000_000` over 4 token components
    with `request_fee_micro == 0`. That caps the maximum reachable charge at
    `4 * (MAX_INT // 1_000_000) = 36_893_488_147_416`.

    Because that charge exceeds `MemoryHandoff`'s aggregate microdollar cap
    (`AMOUNT_CAP_MICRO`), the default `memory` fixture answers `200
    sync_required` (`handoff_queue_full`) while `handoff="outbox"` answers
    `202 accepted`.
    """
    rate_base = 1_000_000
    rate_write = 1_250_000
    uncached = (INT64_MAX - 500_000) // rate_base
    cache_read = (INT64_MAX - 500_000) // rate_base
    cache_create = (INT64_MAX - 500_000) // rate_write
    output = (INT64_MAX - 500_000) // rate_base
    if handoff == "outbox":
        fx = HandlerFixture.outbox()
        tag = "word:charge:l:max_evaluated:outbox"
    elif handoff == "memory":
        fx = CORPUS_FIXTURE
        tag = "word:charge:l:max_evaluated"
    else:
        raise ValueError(f"unsupported max_evaluated_charge_case handoff: {handoff!r}")
    return build_case(
        raw_usage={
            "input_tokens": uncached + cache_read + cache_create,
            "output_tokens": output,
            "cache_read_tokens": cache_read,
            "cache_creation_tokens": cache_create,
        },
        prompt_convention="includes_cache",
        prompt_price=rate_base,
        completion_price=rate_base,
        kind="settle",
        mode="async",
        candidates="1",
        fixture=fx,
        tag=tag,
    )


def word_cases() -> list[AsyncV1Case]:
    """Cases covering every value of the signature's own words, charge classes, and authority modes."""
    base_raw: dict[str, Any] = {"input_tokens": BASELINE_INPUT_TOKENS, "output_tokens": BASELINE_OUTPUT_TOKENS}
    return [
        build_case(raw_usage=base_raw, kind="refund", tag="word:kind:refund"),
        build_case(raw_usage=base_raw, mode="sync", tag="word:mode:sync"),
        build_case(raw_usage=base_raw, candidates="s", tag="word:candidates:s"),
        build_case(raw_usage={"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 20},
                   candidates="s", prompt_convention="excludes_cache", tag="word:candidates:s:excludes_cache"),
        build_case(raw_usage={"input_tokens": 100, "output_tokens": 50, "cache_creation_tokens": 20},
                   mode="sync", candidates="s", prompt_convention="excludes_cache",
                   tag="word:candidates:s:excludes_cache:cache_creation_only"),
        # Resold cache-exclusive model and non-exclusive control on the same reseller, in async and sync modes.
        *(
            build_case(
                raw_usage={"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 20},
                endpoints=(
                    make_endpoint(
                        prompt_convention="excludes_cache",
                        provider=RESELLER_PROVIDER,
                        model_id=EXCLUDES_CACHE_MODEL_ID,
                        endpoint_id=RESELLER_EXCLUDES_CACHE_ENDPOINT_ID,
                    ),
                    make_endpoint(prompt_convention="includes_cache"),
                ),
                selected_endpoint=RESELLER_EXCLUDES_CACHE_ENDPOINT_ID,
                candidates="s",
                prompt_convention="excludes_cache",
                mode=mode,
                tag=f"word:reseller:excludes_cache:{mode}",
            )
            for mode in cast(tuple[Mode, ...], ("async", "sync"))
        ),
        *(
            build_case(
                raw_usage={"input_tokens": 120, "output_tokens": 50, "cache_read_tokens": 20},
                endpoints=(
                    make_endpoint(
                        prompt_convention="includes_cache",
                        provider=RESELLER_PROVIDER,
                        model_id=INCLUDES_CACHE_MODEL_ID,
                        endpoint_id=RESELLER_INCLUDES_CACHE_ENDPOINT_ID,
                    ),
                    make_endpoint(prompt_convention="includes_cache"),
                ),
                selected_endpoint=RESELLER_INCLUDES_CACHE_ENDPOINT_ID,
                candidates="s",
                prompt_convention="includes_cache",
                mode=mode,
                tag=f"word:reseller:includes_cache_control:{mode}",
            )
            for mode in cast(tuple[Mode, ...], ("async", "sync"))
        ),
        *(
            build_case(raw_usage=base_raw, observed=obs, tag=tag)
            for tag, obs in (
                ("word:route:chat.completions", {"route_type": "chat.completions"}),
                ("word:route:responses", {"route_type": "responses"}),
                ("word:route:messages", {"route_type": "messages"}),
                ("word:route:decide", {"route_type": "decide"}),
                ("word:stream:t:chat", {"streamed": True}),
                ("word:stream:t:responses", {"route_type": "responses", "streamed": True}),
                ("word:stream:t:messages", {"route_type": "messages", "streamed": True}),
            )
        ),
        # All five charge size classes reached through real prices on settle.
        *(
            build_case(raw_usage={"input_tokens": inp, "output_tokens": out},
                       prompt_price=price, completion_price=price, tag=tag)
            for tag, inp, out, price in (
                ("word:charge:0:zero_tokens", 0, 0, 1_000_000),
                ("word:charge:0:zero_rate", 100, 50, 0),
                ("word:charge:1:min_charge", 1, 0, 1),
                ("word:charge:1:exact", 1, 0, 1_000_000),
                ("word:charge:s", 250, 0, 1_000_000),
                ("word:charge:m", 25_000, 0, 1_000_000),
                ("word:charge:l", 250_000, 0, 1_000_000),
            )
        ),
        max_evaluated_charge_case(),
        max_evaluated_charge_case(handoff="outbox"),
        build_case(raw_usage={"input_tokens": INT64_MAX, "output_tokens": INT64_MAX},
                   prompt_price=0, completion_price=0, tag="word:boundary:int64_max_tokens"),
        build_case(
            raw_usage={"input_tokens": 250_000, "output_tokens": 10_000},
            prompt_price=1_000_000,
            completion_price=2_000_000,
            price_tiers=(
                PriceTier(200_000, 1_000_000, 2_000_000, 500_000),
                PriceTier(None, 2_000_000, 4_000_000, 1_000_000),
            ),
            tag="word:boundary:tier_upper",
        ),
        build_case(raw_usage=base_raw, mode="sync", ticket_now=EXPIRED_TICKET_NOW, tag="word:ticket:expired_sync"),
        build_case(
            raw_usage={"input_tokens": 0, "output_tokens": 0},
            prompt_price=1_000_000, completion_price=1_000_000,
            mode="sync", kind="settle",
            tag="word:charge:0:sync",
        ),
        build_case(
            raw_usage=base_raw, mode="sync", kind="settle",
            authorization_requirement=AuthorizationRequirement(
                app_id="app-corpus",
                tags=(("env", "corpus"),),
                created_at_offset_seconds=45,
            ),
            tag="word:provenance:sync",
        ),
        build_case(
            raw_usage=base_raw, mode="async", kind="settle",
            fixture=HandlerFixture.memory(service_surface="internal"),
            tag="word:surface:internal:memory",
        ),
        build_case(
            raw_usage=base_raw, mode="async", kind="refund",
            fixture=HandlerFixture.memory(service_surface="internal"),
            tag="word:surface:internal:refund:memory",
        ),
        build_case(
            raw_usage=base_raw, mode="async", kind="settle",
            fixture=HandlerFixture.outbox(service_surface="internal"),
            tag="word:surface:internal:outbox",
        ),
        build_case(
            raw_usage=base_raw, observed={"route_type": "decide"}, mode="sync",
            fixture=HandlerFixture(async_settle_decide_route=False),
            tag="word:route:decide:sync:decide_route_off",
        ),
        build_case(
            raw_usage=base_raw, observed={"route_type": "chat.completions"}, mode="async",
            fixture=HandlerFixture(async_settle_decide_route=False),
            tag="word:route:chat:async:decide_route_off",
        ),
        build_case(
            raw_usage=base_raw, mode="async",
            fixture=HandlerFixture(async_settle_pilot_workspaces=WORKSPACE_ID),
            tag="word:pilot:explicit_allow",
        ),
        build_case(
            raw_usage=base_raw, mode="sync", ticket_epoch=STALE_EPOCH,
            mutation=f"ticket/terminal epoch={STALE_EPOCH} (stale vs runtime epoch={EPOCH}) in sync mode",
            tag="word:authority:stale_epoch_sync",
        ),
        build_case(
            raw_usage=base_raw, mode="sync", ticket_journal_region=OTHER_JOURNAL_REGION,
            mutation=f"ticket/terminal journal_region={OTHER_JOURNAL_REGION!r} (vs runtime {JOURNAL_REGION!r}) in sync mode",
            tag="word:authority:other_journal_region_sync",
        ),
    ]


# -- exact class-vector solver, singles, pairwise, and encoding variants -----

UINT_RANGES: dict[str, tuple[int, int]] = {
    "0": (0, 0),
    "1": (1, 1),
    "s": (2, 999),
    "m": (1_000, 99_999),
    "l": (100_000, INT64_MAX),
}
SIZE_RANK: dict[str, int] = {"0": 0, "1": 1, "s": 2, "m": 3, "l": 4}
_CHARGE_TARGETS: dict[str, int] = {"1": 1, "s": 250, "m": 25_000, "l": 250_000}


def _norm_raw_cls(cls: str) -> str:
    return "0" if cls == "-" else cls


def _solve_prompt_tokens(
    u_cls: str,
    t_cls: str,
    cr_cls: str,
    cw_cls: str,
) -> tuple[int, int, int, int] | None:
    """Solve exact `(uncached, cache_read, cache_creation, total)` in their class intervals."""
    u_lo, u_hi = UINT_RANGES[u_cls]
    t_lo, t_hi = UINT_RANGES[t_cls]
    cr_lo, cr_hi = UINT_RANGES[cr_cls]
    cw_lo, cw_hi = UINT_RANGES[cw_cls]
    sum_lo = u_lo + cr_lo + cw_lo
    sum_hi = u_hi + cr_hi + cw_hi
    if sum_lo > t_hi or t_lo > sum_hi:
        return None
    total = max(sum_lo, t_lo)
    excess = total - sum_lo
    du = min(excess, u_hi - u_lo)
    uncached = u_lo + du
    excess -= du
    dcr = min(excess, cr_hi - cr_lo)
    cache_read = cr_lo + dcr
    excess -= dcr
    dcw = min(excess, cw_hi - cw_lo)
    cache_creation = cw_lo + dcw
    excess -= dcw
    if excess != 0 or uncached + cache_read + cache_creation != total:
        return None
    return uncached, cache_read, cache_creation, total


def _solve_prices_for_charge(
    *,
    kind: Kind,
    charge_cls: str,
    uncached: int,
    cache_read: int,
    cache_creation: int,
    output: int,
) -> tuple[int, int, tuple[PriceTier, ...]]:
    """Solve `(prompt_price, completion_price, price_tiers)` for `build_snapshot`."""
    if kind == "refund":
        if charge_cls != "0":
            raise ValueError(f"refund requires charge='0', got {charge_cls!r}")
        return DEFAULT_PROMPT_PRICE, DEFAULT_COMPLETION_PRICE, ()
    if charge_cls == "0":
        return 0, 0, ()
    if charge_cls not in _CHARGE_TARGETS:
        raise ValueError(f"unknown charge class {charge_cls!r}")
    target = _CHARGE_TARGETS[charge_cls]
    if output > 0:
        comp_rate = 1 if charge_cls == "1" else (target * 1_000_000) // output
        return 0, comp_rate, ()
    if uncached > 0 or cache_creation > 0:
        if charge_cls == "1":
            prompt_rate = 1
        else:
            # cache_creation rate is 1.25 * prompt_rate via cache_token_prices_microdollars.
            prompt_rate = (target * 4_000_000) // (4 * uncached + 5 * cache_creation)
        return prompt_rate, 0, (PriceTier(None, prompt_rate, 0, 0),)
    if cache_read > 0:
        cached_rate = 1 if charge_cls == "1" else (target * 1_000_000) // cache_read
        return 0, 0, (PriceTier(None, 0, 0, cached_rate),)
    raise ValueError("cannot produce positive charge when all billed token counts are zero")


def _validate_and_solve_parts(
    *,
    kind: Kind,
    route: str,
    stream: str,
    raw_classes: tuple[str, ...],
    usage_classes: tuple[str, ...],
    charge_cls: str,
    observed_classes: tuple[str, ...],
) -> tuple[int, int, int, int, int, int]:
    """Validate part vectors and solve exact usage tokens `(uncached, cache_read, cache_creation, total, output, reasoning)`."""
    for label, actual, expected in (
        ("raw", len(raw_classes), len(RAW_COUNTED_FIELDS)),
        ("usage", len(usage_classes), len(USAGE_COUNTED_FIELDS)),
        ("observed", len(observed_classes), len(OBSERVED_COUNTED_FIELDS)),
    ):
        if actual != expected:
            raise ValueError(f"expected {expected} {label} classes, got {actual}")
    if route not in REACHABLE_ROUTES:
        raise ValueError(f"unsupported route word {route!r}")
    if stream not in STREAM_WORDS:
        raise ValueError(f"unsupported stream word {stream!r}")
    if route == "decide" and stream != "f":
        raise ValueError("route='decide' requires stream='f'")
    if kind == "refund" and charge_cls != "0":
        raise ValueError("kind='refund' requires charge='0'")
    if charge_cls not in CHARGE_CLASSES:
        raise ValueError(f"unsupported charge class {charge_cls!r}")

    obs_route_cls = observed_classes[OBSERVED_FIELD_INDEX["route_type"]]
    obs_stream_cls = observed_classes[OBSERVED_FIELD_INDEX["streamed"]]
    if obs_route_cls == "-" and route != "chat.completions":
        raise ValueError(f"route={route!r} requires observed.route_type='p', got '-'")
    if ("f" if obs_stream_cls == "-" else obs_stream_cls) != stream:
        raise ValueError(f"stream={stream!r} conflicts with observed.streamed={obs_stream_cls!r}")

    u_unc_cls, u_tot_cls, u_out_cls, u_cr_cls, u_cw_cls, u_reas_cls = usage_classes
    if SIZE_RANK[u_reas_cls] > SIZE_RANK[u_out_cls]:
        raise ValueError(
            f"usage.reasoning_tokens={u_reas_cls!r} exceeds usage.output_tokens={u_out_cls!r}"
        )
    prompt_solution = _solve_prompt_tokens(u_unc_cls, u_tot_cls, u_cr_cls, u_cw_cls)
    if prompt_solution is None:
        raise ValueError(
            f"inconsistent NormalizedUsage prompt classes: uncached={u_unc_cls!r}, "
            f"total={u_tot_cls!r}, cache_read={u_cr_cls!r}, cache_creation={u_cw_cls!r}"
        )
    uncached, cache_read, cache_creation, total_prompt = prompt_solution
    reasoning = UINT_RANGES[u_reas_cls][0]
    output = max(UINT_RANGES[u_out_cls][0], reasoning)
    return uncached, cache_read, cache_creation, total_prompt, output, reasoning


def _raw_matches_usage(raw_classes: tuple[str, ...], usage_classes: tuple[str, ...]) -> bool:
    raw_in_cls, raw_out_cls, raw_cr_cls, raw_cw_cls, raw_reas_cls = raw_classes
    u_unc_cls, u_tot_cls, u_out_cls, u_cr_cls, u_cw_cls, u_reas_cls = usage_classes
    return (
        raw_out_cls == u_out_cls
        and _norm_raw_cls(raw_cr_cls) == u_cr_cls
        and _norm_raw_cls(raw_cw_cls) == u_cw_cls
        and _norm_raw_cls(raw_reas_cls) == u_reas_cls
        and (raw_in_cls == u_tot_cls or raw_in_cls == u_unc_cls)
    )


def _build_raw_dict(
    raw_classes: tuple[str, ...],
    raw_in: int,
    raw_out: int,
    raw_cr: int,
    raw_cw: int,
    raw_reas: int,
) -> dict[str, Any]:
    raw_dict: dict[str, Any] = {"input_tokens": raw_in, "output_tokens": raw_out}
    for key, cls, val in (
        ("cache_read_tokens", raw_classes[2], raw_cr),
        ("cache_creation_tokens", raw_classes[3], raw_cw),
        ("reasoning_tokens", raw_classes[4], raw_reas),
    ):
        if cls != "-":
            raw_dict[key] = val
    return raw_dict


def _build_observed_dict(
    observed_classes: tuple[str, ...],
    route: str,
    reps: dict[tuple[ModelName, str, str], Any],
) -> dict[str, Any]:
    observed_dict: dict[str, Any] = {}
    for field_name, cls in zip(OBSERVED_COUNTED_FIELDS, observed_classes, strict=True):
        if cls == "-":
            continue
        if field_name == "route_type":
            observed_dict["route_type"] = route
        elif field_name == "streamed":
            observed_dict["streamed"] = cls == "t"
        else:
            observed_dict[field_name] = copy.deepcopy(reps[("observed", field_name, cls)])
    return observed_dict


def _check_part_representatives(
    raw_classes: tuple[str, ...],
    usage_classes: tuple[str, ...],
    observed_classes: tuple[str, ...],
    *,
    accepted_only: bool,
) -> None:
    reps = REPRESENTATIVES if accepted_only else COUNTED_REPRESENTATIVES
    for model_name, classes in cast(
        tuple[tuple[ModelName, tuple[str, ...]], ...],
        (("raw", raw_classes), ("usage", usage_classes), ("observed", observed_classes)),
    ):
        for field_name, cls in zip(MODEL_COUNTED_FIELDS[model_name], classes, strict=True):
            if (model_name, field_name, cls) not in reps:
                if accepted_only:
                    reason = PRICING_UNACCEPTED_TRIPLES.get(
                        (model_name, field_name, cls),
                        "no candidate passes pricing acceptance for this class",
                    )
                    raise ValueError(f"pricing-unaccepted ({model_name}, {field_name}, {cls!r}): {reason}")
                raise ValueError(f"unsupported ({model_name}, {field_name}, {cls!r})")


def _build_case_from_parts(
    *,
    kind: Kind,
    mode: Mode,
    candidates: CandidatesWord,
    route: str,
    stream: str,
    raw_classes: tuple[str, ...],
    usage_classes: tuple[str, ...],
    charge_cls: str,
    observed_classes: tuple[str, ...],
    tag: str,
) -> AsyncV1Case:
    """Construct an accepted `AsyncV1Case` realizing the exact requested classes and words."""
    uncached, cache_read, cache_creation, total_prompt, output, reasoning = _validate_and_solve_parts(
        kind=kind,
        route=route,
        stream=stream,
        raw_classes=raw_classes,
        usage_classes=usage_classes,
        charge_cls=charge_cls,
        observed_classes=observed_classes,
    )
    _check_part_representatives(raw_classes, usage_classes, observed_classes, accepted_only=True)
    if not _raw_matches_usage(raw_classes, usage_classes):
        raise ValueError(f"raw classes {raw_classes!r} conflict with usage classes {usage_classes!r}")

    prompt_convention: PromptConvention = "includes_cache" if raw_classes[0] == usage_classes[1] else "excludes_cache"
    raw_input = total_prompt if prompt_convention == "includes_cache" else uncached
    prompt_price, completion_price, price_tiers = _solve_prices_for_charge(
        kind=kind,
        charge_cls=charge_cls,
        uncached=uncached,
        cache_read=cache_read,
        cache_creation=cache_creation,
        output=output,
    )
    return build_case(
        raw_usage=_build_raw_dict(raw_classes, raw_input, output, cache_read, cache_creation, reasoning),
        observed=_build_observed_dict(observed_classes, route, REPRESENTATIVES),
        kind=kind,
        mode=mode,
        candidates=candidates,
        prompt_convention=prompt_convention,
        prompt_price=prompt_price,
        completion_price=completion_price,
        price_tiers=price_tiers,
        tag=tag,
    )


def _can_build_accepted_from_parts(
    *,
    kind: Kind,
    raw_classes: tuple[str, ...],
    usage_classes: tuple[str, ...],
    charge_cls: str,
    observed_classes: tuple[str, ...],
) -> bool:
    """True when an accepted witness passing `billing.evaluate` and `price` exists."""
    for model_name, classes in cast(
        tuple[tuple[ModelName, tuple[str, ...]], ...],
        (("raw", raw_classes), ("usage", usage_classes), ("observed", observed_classes)),
    ):
        for field_name, cls in zip(MODEL_COUNTED_FIELDS[model_name], classes, strict=True):
            if (model_name, field_name, cls) not in REPRESENTATIVES:
                return False
    if not _raw_matches_usage(raw_classes, usage_classes):
        return False
    return not (kind == "settle" and charge_cls != "0" and usage_classes[1] == "0" and usage_classes[2] == "0")


def _build_counted_case_from_parts(
    *,
    kind: Kind,
    mode: Mode,
    candidates: CandidatesWord,
    route: str,
    stream: str,
    raw_classes: tuple[str, ...],
    usage_classes: tuple[str, ...],
    charge_cls: str,
    observed_classes: tuple[str, ...],
    tag: str,
) -> AsyncV1Case:
    """Construct a counted `AsyncV1Case` realizing the exact requested classes and words."""
    uncached, cache_read, cache_creation, total_prompt, u_output, u_reasoning = _validate_and_solve_parts(
        kind=kind,
        route=route,
        stream=stream,
        raw_classes=raw_classes,
        usage_classes=usage_classes,
        charge_cls=charge_cls,
        observed_classes=observed_classes,
    )
    if _can_build_accepted_from_parts(
        kind=kind,
        raw_classes=raw_classes,
        usage_classes=usage_classes,
        charge_cls=charge_cls,
        observed_classes=observed_classes,
    ):
        return _build_case_from_parts(
            kind=kind,
            mode=mode,
            candidates=candidates,
            route=route,
            stream=stream,
            raw_classes=raw_classes,
            usage_classes=usage_classes,
            charge_cls=charge_cls,
            observed_classes=observed_classes,
            tag=tag,
        )

    _check_part_representatives(raw_classes, usage_classes, observed_classes, accepted_only=False)
    usage_model = _norm_usage(uncached, total_prompt, u_output, cr=cache_read, cw=cache_creation, r=u_reasoning)

    raw_in_cls, raw_out_cls, raw_cr_cls, raw_cw_cls, raw_reas_cls = raw_classes
    if _raw_matches_usage(raw_classes, usage_classes):
        prompt_convention: PromptConvention = "includes_cache" if raw_in_cls == usage_classes[1] else "excludes_cache"
        raw_in_val = total_prompt if prompt_convention == "includes_cache" else uncached
        raw_out_val, raw_cr_val, raw_cw_val, raw_reas_val = u_output, cache_read, cache_creation, u_reasoning
    else:
        raw_in_val = UINT_RANGES[raw_in_cls][0]
        raw_out_val = UINT_RANGES[raw_out_cls][0]
        raw_cr_val = 0 if raw_cr_cls == "-" else UINT_RANGES[raw_cr_cls][0]
        raw_cw_val = 0 if raw_cw_cls == "-" else UINT_RANGES[raw_cw_cls][0]
        raw_reas_val = 0 if raw_reas_cls == "-" else UINT_RANGES[raw_reas_cls][0]
        prompt_convention = "includes_cache" if raw_in_val >= raw_cr_val + raw_cw_val else "excludes_cache"

    raw_dict = _build_raw_dict(raw_classes, raw_in_val, raw_out_val, raw_cr_val, raw_cw_val, raw_reas_val)
    observed_dict = _build_observed_dict(observed_classes, route, COUNTED_REPRESENTATIVES)

    # Solve prices from raw usage when raw evaluates cleanly so a pure usage
    # disagreement reaches the 400 usage check instead of a 409 amount mismatch.
    prompt_price, completion_price = DEFAULT_PROMPT_PRICE, DEFAULT_COMPLETION_PRICE
    price_tiers: tuple[PriceTier, ...] = ()
    charge_micro = 0 if kind == "refund" or charge_cls == "0" else _CHARGE_TARGETS[charge_cls]
    if kind == "settle":
        raw_cached = raw_cr_val + raw_cw_val
        raw_evaluable = raw_reas_val <= raw_out_val and (
            (prompt_convention == "includes_cache" and raw_cached <= raw_in_val)
            or (prompt_convention == "excludes_cache" and raw_in_val + raw_cached <= INT64_MAX)
        )
        if raw_evaluable:
            eval_unc = raw_in_val - raw_cached if prompt_convention == "includes_cache" else raw_in_val
            if charge_cls == "0" or (eval_unc + raw_cached + raw_out_val) > 0:
                prompt_price, completion_price, price_tiers = _solve_prices_for_charge(
                    kind=kind,
                    charge_cls=charge_cls,
                    uncached=eval_unc,
                    cache_read=raw_cr_val,
                    cache_creation=raw_cw_val,
                    output=raw_out_val,
                )
                ep_tuple, chosen = default_endpoints(
                    candidates=candidates,
                    prompt_convention=prompt_convention,
                    prompt_price=prompt_price,
                    completion_price=completion_price,
                    price_tiers=price_tiers,
                )
                elig = billing.Eligibility(route_type=route, streamed=(stream == "t"))
                eval_res = billing.evaluate(
                    billing.build_snapshot(ep_tuple, elig),
                    chosen,
                    billing.RawUsage.model_validate(raw_dict),
                    elig,
                )
                if shape_counts.size(eval_res.charge_micro) == charge_cls:
                    charge_micro = eval_res.charge_micro

    return build_counted_case(
        raw_usage=raw_dict,
        usage=usage_model,
        charge_micro=charge_micro,
        observed=observed_dict,
        kind=kind,
        mode=mode,
        candidates=candidates,
        prompt_convention=prompt_convention,
        prompt_price=prompt_price,
        completion_price=completion_price,
        price_tiers=price_tiers,
        tag=tag,
    )



def singles_cases() -> list[AsyncV1Case]:
    """Plain baseline plus one case per non-baseline pricing-accepted field class."""
    cases: list[AsyncV1Case] = [baseline_case()]
    base_raw: dict[str, Any] = {"input_tokens": BASELINE_INPUT_TOKENS, "output_tokens": BASELINE_OUTPUT_TOKENS}
    raw_base_cls = {
        "input_tokens": "l", "output_tokens": "l",
        "cache_read_tokens": "-", "cache_creation_tokens": "-", "reasoning_tokens": "-",
    }
    for fn in RAW_COUNTED_FIELDS:
        for cls in ACCEPTED_CLASSES["raw"][fn]:
            if cls != raw_base_cls[fn]:
                raw_dict = {**base_raw, fn: copy.deepcopy(REPRESENTATIVES[("raw", fn, cls)])}
                cases.append(build_case(raw_usage=raw_dict, observed={}, tag=f"single:raw:{fn}:{cls}"))
    # Isolate usage.uncached_input_tokens while holding total_prompt_tokens at 'l'.
    for cls in ACCEPTED_CLASSES["usage"]["uncached_input_tokens"]:
        if cls != "l":
            uncached_val = int(REPRESENTATIVES[("raw", "input_tokens", cls)])
            cases.append(build_case(
                raw_usage={**base_raw, "cache_read_tokens": BASELINE_INPUT_TOKENS - uncached_val},
                observed={}, tag=f"single:usage:uncached_input_tokens:{cls}",
            ))
    for fn in OBSERVED_COUNTED_FIELDS:
        for cls in ACCEPTED_CLASSES["observed"][fn]:
            if cls != "-":
                cases.append(build_case(
                    raw_usage=base_raw,
                    observed={fn: copy.deepcopy(REPRESENTATIVES[("observed", fn, cls)])},
                    tag=f"single:observed:{fn}:{cls}",
                ))
    return cases


# -- constrained deterministic greedy pairwise covering array ----------------

_PAIRWISE_WORD_PARAMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("word:kind", KINDS), ("word:mode", MODES), ("word:candidates", CANDIDATE_WORDS),
    ("word:route", REACHABLE_ROUTES), ("word:stream", STREAM_WORDS), ("word:charge", CHARGE_CLASSES),
)


def _pairwise_params_for(classes_map: dict[ModelName, dict[str, tuple[str, ...]]]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return (
        *_PAIRWISE_WORD_PARAMS,
        *((f"raw:{n}", classes_map["raw"][n]) for n in RAW_COUNTED_FIELDS),
        *((f"usage:{n}", classes_map["usage"][n]) for n in USAGE_COUNTED_FIELDS),
        *((f"observed:{n}", classes_map["observed"][n]) for n in OBSERVED_COUNTED_FIELDS),
    )


PAIRWISE_PARAMS = _pairwise_params_for(ACCEPTED_CLASSES)
PAIRWISE_PARAM_INDEX: dict[str, int] = {name: idx for idx, (name, _dom) in enumerate(PAIRWISE_PARAMS)}
_PAIRWISE_DOMAINS: tuple[tuple[str, ...], ...] = tuple(dom for _name, dom in PAIRWISE_PARAMS)

_PW_KIND = PAIRWISE_PARAM_INDEX["word:kind"]
_PW_CHARGE = PAIRWISE_PARAM_INDEX["word:charge"]
_PW_ROUTE_GROUP: tuple[int, int, int, int] = (
    PAIRWISE_PARAM_INDEX["word:route"], PAIRWISE_PARAM_INDEX["word:stream"],
    PAIRWISE_PARAM_INDEX["observed:route_type"], PAIRWISE_PARAM_INDEX["observed:streamed"],
)
_PW_OUT_GROUP: tuple[int, int, int, int] = (
    PAIRWISE_PARAM_INDEX["raw:output_tokens"], PAIRWISE_PARAM_INDEX["raw:reasoning_tokens"],
    PAIRWISE_PARAM_INDEX["usage:output_tokens"], PAIRWISE_PARAM_INDEX["usage:reasoning_tokens"],
)
_PW_PROMPT_GROUP: tuple[int, int, int, int, int, int, int] = (
    PAIRWISE_PARAM_INDEX["raw:input_tokens"], PAIRWISE_PARAM_INDEX["raw:cache_read_tokens"],
    PAIRWISE_PARAM_INDEX["raw:cache_creation_tokens"], PAIRWISE_PARAM_INDEX["usage:uncached_input_tokens"],
    PAIRWISE_PARAM_INDEX["usage:total_prompt_tokens"], PAIRWISE_PARAM_INDEX["usage:cache_read_tokens"],
    PAIRWISE_PARAM_INDEX["usage:cache_creation_tokens"],
)

_VALID_ROUTE_TUPLES: tuple[tuple[str, str, str, str], ...] = tuple(
    (route, stream, obs_r, obs_s)
    for route in REACHABLE_ROUTES
    for stream in STREAM_WORDS
    if not (route == "decide" and stream == "t")
    for obs_r in ACCEPTED_CLASSES["observed"]["route_type"]
    if not (obs_r == "-" and route != "chat.completions")
    for obs_s in ACCEPTED_CLASSES["observed"]["streamed"]
    if ("f" if obs_s == "-" else obs_s) == stream
)
_VALID_OUT_TUPLES: tuple[tuple[str, str, str, str], ...] = tuple(
    (out, r_reas, out, _norm_raw_cls(r_reas))
    for out in ACCEPTED_CLASSES["raw"]["output_tokens"]
    for r_reas in ACCEPTED_CLASSES["raw"]["reasoning_tokens"]
    if SIZE_RANK[_norm_raw_cls(r_reas)] <= SIZE_RANK[out]
)
_VALID_PROMPT_TUPLES: tuple[tuple[str, str, str, str, str, str, str], ...] = tuple(
    (r_in, r_cr, r_cw, u_unc, u_tot, _norm_raw_cls(r_cr), _norm_raw_cls(r_cw))
    for r_cr in ACCEPTED_CLASSES["raw"]["cache_read_tokens"]
    for r_cw in ACCEPTED_CLASSES["raw"]["cache_creation_tokens"]
    for u_unc in ACCEPTED_CLASSES["usage"]["uncached_input_tokens"]
    for u_tot in ACCEPTED_CLASSES["usage"]["total_prompt_tokens"]
    if _solve_prompt_tokens(u_unc, u_tot, _norm_raw_cls(r_cr), _norm_raw_cls(r_cw)) is not None
    for r_in in ACCEPTED_CLASSES["raw"]["input_tokens"]
    if r_in == u_tot or r_in == u_unc
)


def _group_checks(assign: dict[int, str], group: tuple[int, ...]) -> tuple[tuple[int, str], ...]:
    return tuple((pos, assign[idx]) for pos, idx in enumerate(group) if idx in assign)


def _group_matches(
    checks: tuple[tuple[int, str], ...],
    tuples: tuple[tuple[str, ...], ...],
    nonzero_pos: int | None = None,
) -> tuple[bool, bool]:
    if not checks:
        return True, True
    matched_any = False
    for tup in tuples:
        if all(tup[pos] == val for pos, val in checks):
            matched_any = True
            if nonzero_pos is None or tup[nonzero_pos] != "0":
                return True, True
    return matched_any, False


def is_consistent_partial(assign: dict[int, str]) -> bool:
    """True iff partial assignment over `PAIRWISE_PARAMS` extends to an accepted case."""
    kind, charge = assign.get(_PW_KIND), assign.get(_PW_CHARGE)
    if kind == "refund" and charge is not None and charge != "0":
        return False
    if not _group_matches(_group_checks(assign, _PW_ROUTE_GROUP), _VALID_ROUTE_TUPLES)[0]:
        return False
    need_nonzero = charge is not None and charge != "0"
    out_any, out_pos = _group_matches(
        _group_checks(assign, _PW_OUT_GROUP), _VALID_OUT_TUPLES, 0 if need_nonzero else None
    )
    if not out_any:
        return False
    prompt_any, prompt_pos = _group_matches(
        _group_checks(assign, _PW_PROMPT_GROUP), _VALID_PROMPT_TUPLES, 4 if need_nonzero else None
    )
    if not prompt_any:
        return False
    return (not need_nonzero) or out_pos or prompt_pos


_VALID_USAGE_PROMPT_QUADS: tuple[tuple[str, str, str, str], ...] = tuple(
    (u_unc, u_tot, u_cr, u_cw)
    for u_unc in ACCEPTED_CLASSES["usage"]["uncached_input_tokens"]
    for u_tot in ACCEPTED_CLASSES["usage"]["total_prompt_tokens"]
    for u_cr in ACCEPTED_CLASSES["usage"]["cache_read_tokens"]
    for u_cw in ACCEPTED_CLASSES["usage"]["cache_creation_tokens"]
    if _solve_prompt_tokens(u_unc, u_tot, u_cr, u_cw) is not None
)

COUNTED_PAIRWISE_PARAMS = _pairwise_params_for(COUNTED_CLASSES)
_COUNTED_PAIRWISE_DOMAINS: tuple[tuple[str, ...], ...] = tuple(dom for _name, dom in COUNTED_PAIRWISE_PARAMS)
_PW_USAGE_PROMPT_GROUP: tuple[int, int, int, int] = (
    PAIRWISE_PARAM_INDEX["usage:uncached_input_tokens"], PAIRWISE_PARAM_INDEX["usage:total_prompt_tokens"],
    PAIRWISE_PARAM_INDEX["usage:cache_read_tokens"], PAIRWISE_PARAM_INDEX["usage:cache_creation_tokens"],
)
_PW_USAGE_OUT = PAIRWISE_PARAM_INDEX["usage:output_tokens"]
_PW_USAGE_REAS = PAIRWISE_PARAM_INDEX["usage:reasoning_tokens"]


def is_counted_consistent_partial(assign: dict[int, str]) -> bool:
    """True iff partial assignment over `COUNTED_PAIRWISE_PARAMS` extends to a counted case."""
    kind, charge = assign.get(_PW_KIND), assign.get(_PW_CHARGE)
    if kind == "refund" and charge is not None and charge != "0":
        return False
    if not _group_matches(_group_checks(assign, _PW_ROUTE_GROUP), _VALID_ROUTE_TUPLES)[0]:
        return False
    u_out, u_reas = assign.get(_PW_USAGE_OUT), assign.get(_PW_USAGE_REAS)
    if u_out is not None and u_reas is not None and SIZE_RANK[u_reas] > SIZE_RANK[u_out]:
        return False
    return _group_matches(_group_checks(assign, _PW_USAGE_PROMPT_GROUP), _VALID_USAGE_PROMPT_QUADS)[0]


def _feasible_pairs_for(
    domains: tuple[tuple[str, ...], ...],
    is_consistent: Callable[[dict[int, str]], bool],
) -> frozenset[tuple[int, str, int, str]]:
    n = len(domains)
    pairs: set[tuple[int, str, int, str]] = set()
    for i in range(n):
        for j in range(i + 1, n):
            for vi in domains[i]:
                for vj in domains[j]:
                    if is_consistent({i: vi, j: vj}):
                        pairs.add((i, vi, j, vj))
    return frozenset(pairs)


def _ipog_covering_array(
    domains: tuple[tuple[str, ...], ...],
    is_consistent: Callable[[dict[int, str]], bool],
) -> list[tuple[str, ...]]:
    """Deterministic constrained greedy pairwise covering array (IPOG)."""
    n = len(domains)
    order = sorted(range(n), key=lambda idx: (-len(domains[idx]), idx))
    allowed_pairs = _feasible_pairs_for(domains, is_consistent)
    rows: list[list[str | None]] = [
        [v0, v1] for v0 in domains[order[0]] for v1 in domains[order[1]]
        if is_consistent({order[0]: v0, order[1]: v1})
    ]

    def _row_assign(row: list[str | None], limit: int) -> dict[int, str]:
        return {order[p]: rv for p in range(limit) if (rv := row[p]) is not None}

    for k in range(2, n):
        col_k, dom_k = order[k], domains[order[k]]
        uncovered: set[tuple[int, str, str]] = {
            (p, pv, cv)
            for p in range(k)
            for pv in domains[order[p]]
            for cv in dom_k
            if ((order[p], pv, col_k, cv) if order[p] < col_k else (col_k, cv, order[p], pv)) in allowed_pairs
        }

        for row in rows:
            assign = _row_assign(row, k)
            best_v, best_gain = None, 0
            for cv in dom_k:
                assign[col_k] = cv
                if not is_consistent(assign):
                    continue
                gain = sum(1 for p in range(k) if (rv := row[p]) is not None and (p, rv, cv) in uncovered)
                if gain > best_gain:
                    best_gain, best_v = gain, cv
            assign.pop(col_k, None)
            row.append(best_v)
            if best_v is not None:
                for p in range(k):
                    if (pv_ex := row[p]) is not None:
                        uncovered.discard((p, pv_ex, best_v))

        while uncovered:
            p0, pv0, cv0 = min(uncovered)
            for row in rows:
                if (row[k] is None or row[k] == cv0) and (row[p0] is None or row[p0] == pv0):
                    assign = _row_assign(row, k + 1)
                    assign[order[p0]] = pv0
                    assign[col_k] = cv0
                    if is_consistent(assign):
                        row[p0], row[k] = pv0, cv0
                        for p in range(k):
                            if (pv_ex := row[p]) is not None:
                                uncovered.discard((p, pv_ex, cv0))
                        break
            else:
                new_row: list[str | None] = [None] * (k + 1)
                new_row[p0], new_row[k] = pv0, cv0
                assign = {order[p0]: pv0, col_k: cv0}
                uncovered.discard((p0, pv0, cv0))
                for p in range(k):
                    if new_row[p] is not None:
                        continue
                    col_p = order[p]
                    for pv in domains[col_p]:
                        if (p, pv, cv0) in uncovered:
                            assign[col_p] = pv
                            if is_consistent(assign):
                                new_row[p] = pv
                                uncovered.discard((p, pv, cv0))
                                break
                            del assign[col_p]
                rows.append(new_row)

    inv_order = [0] * n
    for pos, idx in enumerate(order):
        inv_order[idx] = pos
    result: list[tuple[str, ...]] = []
    for row in rows:
        assign = {idx: rv for idx in range(n) if (rv := row[inv_order[idx]]) is not None}
        for idx in range(n):
            if idx in assign:
                continue
            for val in domains[idx]:
                assign[idx] = val
                if is_consistent(assign):
                    break
            else:
                raise RuntimeError(f"failed to complete pairwise row at parameter {idx}")
        result.append(tuple(assign[idx] for idx in range(n)))
    return result


def pairwise_vectors() -> list[tuple[str, ...]]:
    """Deterministic constrained greedy pairwise covering array over accepted `PAIRWISE_PARAMS`."""
    return _ipog_covering_array(_PAIRWISE_DOMAINS, is_consistent_partial)


def counted_pairwise_vectors() -> list[tuple[str, ...]]:
    """Deterministic constrained greedy pairwise covering array over `COUNTED_PAIRWISE_PARAMS`."""
    return _ipog_covering_array(_COUNTED_PAIRWISE_DOMAINS, is_counted_consistent_partial)


def _case_from_pairwise_vector(
    vector: tuple[str, ...],
    *,
    tag: str,
    counted_domain: bool = False,
) -> AsyncV1Case:
    n_raw = len(RAW_COUNTED_FIELDS)
    n_usage = len(USAGE_COUNTED_FIELDS)
    raw_start = 6
    usage_start = raw_start + n_raw
    obs_start = usage_start + n_usage
    builder = _build_counted_case_from_parts if counted_domain else _build_case_from_parts
    return builder(
        kind=cast(Kind, vector[0]),
        mode=cast(Mode, vector[1]),
        candidates=cast(CandidatesWord, vector[2]),
        route=vector[3],
        stream=vector[4],
        charge_cls=vector[5],
        raw_classes=vector[raw_start:usage_start],
        usage_classes=vector[usage_start:obs_start],
        observed_classes=vector[obs_start:],
        tag=tag,
    )


def pairwise_cases() -> list[AsyncV1Case]:
    """Accepted cases realizing the deterministic accepted-domain pairwise covering array."""
    return [
        _case_from_pairwise_vector(vector, tag=f"pair:{index}", counted_domain=False)
        for index, vector in enumerate(pairwise_vectors())
    ]


def counted_pairwise_cases() -> list[AsyncV1Case]:
    """Counted cases realizing the deterministic counted-domain pairwise covering array."""
    return [
        _case_from_pairwise_vector(vector, tag=f"counted_pair:{index}", counted_domain=True)
        for index, vector in enumerate(counted_pairwise_vectors())
    ]


def prompt_crossing_cases() -> list[AsyncV1Case]:
    """Full feasible crossing (175 quads) of the four normalized prompt fields."""
    all_omitted = tuple("-" for _ in OBSERVED_COUNTED_FIELDS)
    return [
        _build_case_from_parts(
            kind="settle", mode="async", candidates="1", route="chat.completions", stream="f",
            raw_classes=(u_tot, "0", u_cr, u_cw, "-"),
            usage_classes=(u_unc, u_tot, "0", u_cr, u_cw, "0"),
            charge_cls="0", observed_classes=all_omitted,
            tag=f"prompt_cross:{u_unc}{u_tot}{u_cr}{u_cw}",
        )
        for u_unc, u_tot, u_cr, u_cw in _VALID_USAGE_PROMPT_QUADS
    ]


def exclusion_cases() -> list[AsyncV1Case]:
    """Counted exclusion cases for every billing exclusion alone and in pairs."""
    base_raw: dict[str, Any] = {"input_tokens": 100, "output_tokens": 50}
    base_usage = _norm_usage(100, 100, 50)
    base_charge = 75

    def _active_value(field_name: str) -> Any:
        return 1 if field_name in _EXCLUDED_INT_OBSERVED_FIELDS else True

    specs: list[tuple[str, dict[str, Any], str]] = [
        ("exclusion:single:untyped", {"typed": False}, "observed.typed=False"),
        ("exclusion:single:non_credits", {"usage_type": "BYOK"}, "observed.usage_type='BYOK'"),
        ("exclusion:single:settlement_authority", {"authority": "federated"}, "observed.authority='federated'"),
        ("exclusion:single:service_tier", {"service_tier": "priority"}, "observed.service_tier='priority'"),
        *(
            (f"exclusion:single:{fn}", {fn: _active_value(fn)}, f"observed.{fn}={_active_value(fn)!r}")
            for fn in BILLING_EXCLUSION_LOOP_FIELDS
        ),
        *(
            (
                f"exclusion:pair:{fa}+{fb}",
                {fa: _active_value(fa), fb: _active_value(fb)},
                f"observed.{fa}={_active_value(fa)!r}, observed.{fb}={_active_value(fb)!r}",
            )
            for i, fa in enumerate(BILLING_EXCLUSION_LOOP_FIELDS)
            for fb in BILLING_EXCLUSION_LOOP_FIELDS[i + 1 :]
        ),
    ]
    return [
        build_counted_case(
            raw_usage=base_raw, usage=base_usage, charge_micro=base_charge,
            observed=obs, mutation=mut, tag=tag,
        )
        for tag, obs, mut in specs
    ]


# -- encoding variants -------------------------------------------------------

# `async_settle_handler.parse` runs `billing.strict_json_loads` followed by
# strict Pydantic models (`UInt = Annotated[int, Field(strict=True, ...)]` and
# `Annotated[bool, Field(strict=True)]`). No alternate JSON value type
# coercions (stringified numbers, whole floats, scientific notation, bools for
# ints, ints/strings for bools, or whitespace-padded strings) are accepted; all
# value-type coercion probes live in `generate_refused_cases()`.

# Raw JSON lexical spellings of the same JSON value that `strict_json_loads`
# (`json.loads`) + `parse` do accept: negative zero `-0` for zero `UInt` fields,
# `\uXXXX` Unicode escapes in strings and object keys, `\/` escaped solidus in
# strings, and insignificant JSON whitespace / reordered object keys.
LEXICAL_ENCODING_VARIANT_NAMES: tuple[str, ...] = (
    "enc:lexical:neg_zero_raw",
    "enc:lexical:neg_zero_usage",
    "enc:lexical:neg_zero_charge",
    "enc:lexical:neg_zero_observed",
    "enc:lexical:unicode_escape_value",
    "enc:lexical:unicode_escape_key",
    "enc:lexical:escaped_solidus",
    "enc:lexical:pretty_whitespace",
)


def encoding_cases() -> list[AsyncV1Case]:
    """Raw JSON lexical spelling variants accepted by `async_settle_handler.parse`."""
    base_zero = build_case(
        raw_usage={
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_tokens": 0,
            "reasoning_tokens": 0,
        },
        observed={"route_type": "chat.completions", "app_markup": 0},
        tag="enc_base_settle",
    )
    base_refund = build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={},
        kind="refund",
        tag="enc_base_refund",
    )
    compact = json.dumps(base_zero.body, separators=(",", ":"))
    refund_compact = json.dumps(base_refund.body, separators=(",", ":"))

    neg_zero_raw = compact.replace('"cache_read_tokens":0', '"cache_read_tokens":-0', 1)
    # Replace the terminal.usage occurrence (second "reasoning_tokens":0 in body).
    first_reas = compact.index('"reasoning_tokens":0')
    second_reas = compact.index('"reasoning_tokens":0', first_reas + 1)
    neg_zero_usage = (
        compact[:second_reas]
        + '"reasoning_tokens":-0'
        + compact[second_reas + len('"reasoning_tokens":0') :]
    )
    neg_zero_charge = refund_compact.replace('"charge_micro":0', '"charge_micro":-0', 1)
    neg_zero_observed = compact.replace('"app_markup":0', '"app_markup":-0', 1)
    unicode_escape_value = compact.replace('"chat.completions"', '"\\u0063hat.completions"')
    unicode_escape_key = compact.replace('"raw_usage":', '"\\u0072aw_usage":', 1)
    escaped_solidus = compact.replace(
        INCLUDES_CACHE_ENDPOINT_ID,
        INCLUDES_CACHE_ENDPOINT_ID.replace("/", "\\/"),
    )
    pretty_whitespace = json.dumps(base_zero.body, indent=2, sort_keys=True)

    variants: tuple[tuple[AsyncV1Case, str, str], ...] = (
        (base_zero, "enc:lexical:neg_zero_raw", neg_zero_raw),
        (base_zero, "enc:lexical:neg_zero_usage", neg_zero_usage),
        (base_refund, "enc:lexical:neg_zero_charge", neg_zero_charge),
        (base_zero, "enc:lexical:neg_zero_observed", neg_zero_observed),
        (base_zero, "enc:lexical:unicode_escape_value", unicode_escape_value),
        (base_zero, "enc:lexical:unicode_escape_key", unicode_escape_key),
        (base_zero, "enc:lexical:escaped_solidus", escaped_solidus),
        (base_zero, "enc:lexical:pretty_whitespace", pretty_whitespace),
    )
    return [replace(base, tag=tag, raw_body=raw_text.encode("utf-8")) for base, tag, raw_text in variants]


TIER_THRESHOLD: int = 200_000
TIER_BOUNDARY_TIERS: tuple[PriceTier, ...] = (
    PriceTier(TIER_THRESHOLD, 1_000_000, 2_000_000, 500_000),
    PriceTier(None, 2_000_000, 4_000_000, 1_000_000),
)
TIER_FINITE_LAST_TIERS: tuple[PriceTier, ...] = (
    PriceTier(TIER_THRESHOLD, 1_000_000, 2_000_000, 500_000),
    PriceTier(240_000, 2_000_000, 4_000_000, 1_000_000),
)
TIER_THREE_TIERS: tuple[PriceTier, ...] = (
    *TIER_FINITE_LAST_TIERS,
    PriceTier(None, 3_000_000, 6_000_000, 1_500_000),
)


def _normalized_usage_max_specs() -> tuple[tuple[str, tuple[dict[str, Any], PromptConvention]], ...]:
    """Raw inputs reaching INT64_MAX for each `billing.NormalizedUsage` field separately."""
    specs: dict[str, tuple[dict[str, Any], PromptConvention]] = {
        "uncached_input_tokens": ({"input_tokens": INT64_MAX, "output_tokens": 0}, "includes_cache"),
        "total_prompt_tokens": ({"input_tokens": INT64_MAX, "output_tokens": 0, "cache_read_tokens": 1}, "includes_cache"),
        "output_tokens": ({"input_tokens": 0, "output_tokens": INT64_MAX}, "includes_cache"),
        "cache_read_tokens": ({"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": INT64_MAX}, "excludes_cache"),
        "cache_creation_tokens": ({"input_tokens": 0, "output_tokens": 0, "cache_creation_tokens": INT64_MAX}, "excludes_cache"),
        "reasoning_tokens": ({"input_tokens": 0, "output_tokens": INT64_MAX, "reasoning_tokens": INT64_MAX}, "includes_cache"),
    }
    ordered_fields = tuple(billing.NormalizedUsage.model_fields)
    if tuple(specs) != ordered_fields:
        raise ValueError(f"NormalizedUsage fields changed: expected {tuple(specs)!r}, got {ordered_fields!r}")
    return tuple((field_name, specs[field_name]) for field_name in ordered_fields)


def _norm_usage(u: int, t: int, o: int, cr: int = 0, cw: int = 0, r: int = 0) -> billing.NormalizedUsage:
    return billing.NormalizedUsage(
        uncached_input_tokens=u, total_prompt_tokens=t, output_tokens=o,
        cache_read_tokens=cr, cache_creation_tokens=cw, reasoning_tokens=r,
    )


def boundary_cases() -> list[AsyncV1Case]:
    """Boundary and fixture-requirement cases in the counted domain.

    Covers `INT64_MAX` individually for every raw count, `NormalizedUsage`, and
    Eligibility amount field; tier threshold boundaries; rounding overflow and
    its exact fitting neighbor; memory handoff aggregate cap boundaries; hold
    relation and endpoint lifecycle fixture requirements; and 128-character
    `intent()` endpoint/model ID boundaries in both modes.
    """
    base_raw: dict[str, Any] = {"input_tokens": 100, "output_tokens": 50}
    base_usage = _norm_usage(100, 100, 50)
    zero_usage = _norm_usage(0, 0, 0)
    raw_max_specs: tuple[tuple[dict[str, Any], PromptConvention, str], ...] = (
        ({"input_tokens": INT64_MAX, "output_tokens": 0}, "includes_cache", "input_tokens"),
        ({"input_tokens": 0, "output_tokens": INT64_MAX}, "includes_cache", "output_tokens"),
        ({"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": INT64_MAX}, "excludes_cache", "cache_read_tokens"),
        ({"input_tokens": 0, "output_tokens": 0, "cache_creation_tokens": INT64_MAX}, "excludes_cache", "cache_creation_tokens"),
        ({"input_tokens": 0, "output_tokens": INT64_MAX, "reasoning_tokens": INT64_MAX}, "includes_cache", "reasoning_tokens"),
    )
    return [
        # Individual INT64_MAX witnesses for all 5 raw count fields.
        *(
            build_case(raw_usage=raw, prompt_convention=conv, prompt_price=0, completion_price=0, tag=f"boundary:int64_max:{lbl}")
            for raw, conv, lbl in raw_max_specs
        ),
        build_counted_case(
            raw_usage={"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": INT64_MAX},
            usage=zero_usage, charge_micro=0, prompt_price=0, completion_price=0,
            mutation="raw_usage.reasoning_tokens=INT64_MAX with output_tokens=0",
            tag="boundary:int64_max:reasoning_tokens_alone",
        ),
        # Individual INT64_MAX witnesses for all 6 NormalizedUsage fields.
        *(
            build_case(raw_usage=spec_raw, prompt_convention=spec_conv, prompt_price=0, completion_price=0,
                       tag=f"boundary:int64_max:usage:{usage_field}")
            for usage_field, (spec_raw, spec_conv) in _normalized_usage_max_specs()
        ),
        # Individual INT64_MAX witnesses for the 4 Eligibility amount fields.
        *(
            build_counted_case(raw_usage=base_raw, usage=base_usage, charge_micro=75,
                               observed={field_name: INT64_MAX}, mutation=f"observed.{field_name}=INT64_MAX",
                               tag=f"boundary:int64_max:{field_name}")
            for field_name in _EXCLUDED_INT_OBSERVED_FIELDS
        ),
        # Tier threshold boundaries: one below, exact (inclusive), and one above.
        *(
            build_case(raw_usage={"input_tokens": tok, "output_tokens": 10_000},
                       prompt_price=1_000_000, completion_price=2_000_000,
                       price_tiers=TIER_BOUNDARY_TIERS, tag=f"boundary:tier:{lbl}")
            for lbl, tok in (("below", TIER_THRESHOLD - 1), ("exact", TIER_THRESHOLD), ("above", TIER_THRESHOLD + 1))
        ),
        # Tier selection uses total prompt tokens (200,001 total vs 200,000 uncached -> upper tier, charge 800,001).
        build_counted_case(
            raw_usage={"input_tokens": 200_001, "output_tokens": 100_000, "cache_read_tokens": 1},
            usage=_norm_usage(200_000, 200_001, 100_000, cr=1),
            charge_micro=800_001,
            prompt_price=1_000_000, completion_price=2_000_000,
            price_tiers=TIER_BOUNDARY_TIERS,
            tag="boundary:tier:total_prompt_includes_cache",
        ),
        # Prompt above finite last tier (250,000 > 240,000) stays on last tier (charge 540,000, not base 130,000).
        build_counted_case(
            raw_usage={"input_tokens": 250_000, "output_tokens": 10_000},
            usage=_norm_usage(250_000, 250_000, 10_000),
            charge_micro=540_000,
            price_tiers=TIER_FINITE_LAST_TIERS,
            tag="boundary:tier:finite_last_tier_fallback",
        ),
        # Three-tier witness under excludes_cache (200,000 raw input + 1 cache read = 200,001 total -> middle tier, charge 800,001).
        build_counted_case(
            raw_usage={"input_tokens": 200_000, "output_tokens": 100_000, "cache_read_tokens": 1},
            usage=_norm_usage(200_000, 200_001, 100_000, cr=1),
            charge_micro=800_001,
            prompt_convention="excludes_cache",
            prompt_price=1_000_000, completion_price=2_000_000,
            price_tiers=TIER_THREE_TIERS,
            tag="boundary:tier:middle_tier_excludes_cache",
        ),
        # Three-tier cache-creation witness under excludes_cache (200,000 raw input + 1 cache creation = 200,001 total -> middle tier, charge 800,003).
        build_counted_case(
            raw_usage={"input_tokens": 200_000, "output_tokens": 100_000, "cache_creation_tokens": 1},
            usage=_norm_usage(200_000, 200_001, 100_000, cw=1),
            charge_micro=800_003,
            prompt_convention="excludes_cache",
            prompt_price=1_000_000, completion_price=2_000_000,
            price_tiers=TIER_THREE_TIERS,
            tag="boundary:tier:middle_tier_excludes_cache_creation",
        ),
        # Rounding overflow fitting neighbors (memory and outbox).
        build_case(raw_usage={"input_tokens": INT64_MAX - 500_000, "output_tokens": 0},
                   prompt_price=1, completion_price=0, tag="boundary:overflow:rounding_add_500k_fits"),
        build_case(raw_usage={"input_tokens": INT64_MAX - 500_000, "output_tokens": 0},
                   prompt_price=1, completion_price=0, fixture=HandlerFixture.outbox(),
                   tag="boundary:overflow:rounding_add_500k_fits:outbox"),
        # Memory handoff aggregate cap boundaries (literal 1,000,000 microdollars).
        build_case(raw_usage={"input_tokens": 999_999, "output_tokens": 0},
                   prompt_price=1_000_000, completion_price=0, tag="boundary:memory_cap:below"),
        build_case(raw_usage={"input_tokens": 1_000_000, "output_tokens": 0},
                   prompt_price=1_000_000, completion_price=0, tag="boundary:memory_cap:at"),
        build_case(raw_usage={"input_tokens": 1_000_001, "output_tokens": 0},
                   prompt_price=1_000_000, completion_price=0,
                   mutation="charge_micro=1000001 > memory aggregate cap (1000000)",
                   tag="boundary:memory_cap:over:memory"),
        build_case(raw_usage={"input_tokens": 1_000_001, "output_tokens": 0},
                   prompt_price=1_000_000, completion_price=0, fixture=HandlerFixture.outbox(),
                   tag="boundary:memory_cap:over:outbox"),
        # Ticket lifetime witness at literal 299s (< 300s max TTL).
        build_case(raw_usage=base_raw, observed={}, mode="async", fixture=HandlerFixture(async_settle_ticket_ttl_seconds=299),
                   mutation="ticket lifetime 299s (< 300s max TTL)", tag="boundary:ticket_ttl:299"),
        # Ticket expiry boundaries (exp - 1, exp, exp + 1 via literal issue offsets).
        *(
            build_case(raw_usage=base_raw, observed={}, mode="async", ticket_now=NOW - offset,
                       mutation=mut, tag=f"boundary:ticket_expiry:{lbl}")
            for lbl, offset, mut in (
                ("before", 239, "ticket issued at NOW - 239 (exp = NOW + 1, one second before expiry)"),
                ("at", 240, "ticket issued at NOW - 240 (exp = NOW, exact expiry)"),
                ("after", 241, "ticket issued at NOW - 241 (exp = NOW - 1, one second past expiry)"),
            )
        ),
        # Issue-relative clock skew boundaries (-60 and -59; -61 is pre-count refused).
        *(
            build_case(raw_usage=base_raw, observed={}, mode="async", ticket_now=NOW + offset,
                       mutation=mut, tag=f"boundary:ticket_clock_offset:{lbl}")
            for lbl, offset, mut in (
                ("minus_60", 60, "issue-relative clock offset -60s (issued at NOW + 60, iat = NOW)"),
                ("minus_59", 59, "issue-relative clock offset -59s (issued at NOW + 59, iat = NOW - 1)"),
            )
        ),
        # Cached workspace and cached health age boundaries (4, 5, 6 seconds and future timestamp at clock=20.0).
        *(
            build_case(
                raw_usage=base_raw, observed={}, mode="async",
                settlement_admission=AdmissionState(
                    clock=20.0,
                    health_observed_at=ts if kind == "health" else 20.0, health_p95_age_seconds=0.0,
                    entry_cached_at=ts if kind == "workspace" else 20.0,
                    pending_micro=0, tier=2, read_pending_micro=0, read_tier=2,
                ),
                mutation=f"cached {kind} {desc}", tag=f"boundary:admission:cached_{kind}_{lbl}",
            )
            for kind in ("workspace", "health")
            for lbl, ts, desc in (
                ("age_4", 16.0, "age 4s (< 5s limit)"),
                ("age_5", 15.0, "age 5s (at 5s limit -> admission_stale)"),
                ("age_6", 14.0, "age 6s (> 5s limit -> admission_stale)"),
                ("future", 21.0, "timestamp 1s in future (-> admission_stale)"),
            )
        ),
        # Cached workspace entry with fresh timestamp and None value (-> admission_stale).
        build_case(
            raw_usage=base_raw, observed={}, mode="async",
            settlement_admission=AdmissionState(
                clock=20.0, health_observed_at=20.0, health_p95_age_seconds=0.0,
                entry_cached_at=20.0, pending_micro=None, tier=None,
                read_pending_micro=0, read_tier=2,
            ),
            mutation="cached workspace entry fresh with value=None (-> admission_stale)",
            tag="boundary:admission:cached_workspace_value_none",
        ),
        # Durable health observation age boundaries (4, 5, 6 seconds and future evidence).
        *(
            build_case(
                raw_usage=base_raw, observed={}, mode="async", fixture=HandlerFixture.outbox(),
                settlement_admission=AdmissionState(
                    health_observed_at=None, health_p95_age_seconds=None,
                    health_record=DrainHealthRecord(
                        observed_at=obs_at, worker_heartbeat=hb_at,
                        p50_age_seconds=1.0, p95_age_seconds=4.0, oldest_unresolved_age_seconds=4.5,
                    ),
                    wall_clock=NOW,
                ),
                mutation=mut, tag=f"boundary:outbox:durable_health_{lbl}",
            )
            for lbl, obs_at, hb_at, mut in (
                ("age_4", NOW - 4, NOW, "durable health observation age 4s (< 5s limit)"),
                ("age_5", NOW - 5, NOW, "durable health observation age 5s (at 5s limit -> drain_unhealthy)"),
                ("age_6", NOW - 6, NOW, "durable health observation age 6s (> 5s limit -> drain_unhealthy)"),
                ("future", NOW + 1, NOW + 1, "durable health observation timestamp 1s in future (-> drain_unhealthy)"),
            )
        ),
        # Outbox admission health refresh with fresh healthy records (p95=4.0s and exact p95=5.0s).
        *(
            build_case(
                raw_usage=base_raw, observed={}, mode="async", fixture=HandlerFixture.outbox(),
                settlement_admission=AdmissionState(
                    health_observed_at=None, health_p95_age_seconds=None,
                    health_record=DrainHealthRecord(p50_age_seconds=p50, p95_age_seconds=p95, oldest_unresolved_age_seconds=oldest),
                    wall_clock=NOW,
                ),
                mutation=mut, tag=tag,
            )
            for tag, p50, p95, oldest, mut in (
                ("boundary:outbox:health_refresh_healthy", 1.0, 4.0, 4.5,
                 "outbox admission refreshes fresh healthy drain health record (p95=4.0s)"),
                ("boundary:outbox:health_refresh_p95_5", 2.0, 5.0, 6.0,
                 "outbox admission refreshes fresh drain health record at exact p95=5.0s limit"),
            )
        ),
        # Admission pending cost boundaries for tiers 1, 2, and 3 (literal thresholds and neighbors).
        *(
            build_case(
                raw_usage=base_raw, observed={}, mode="async",
                settlement_admission=AdmissionState(pending_micro=amount, tier=tier, read_pending_micro=amount, read_tier=tier),
                mutation=f"tier {tier} pending_micro={amount} ({lbl} threshold {cap})",
                tag=f"boundary:admission_cap:tier{tier}:{lbl}",
            )
            for tier, cap in ((1, 100_000), (2, 25_000_000), (3, 100_000_000))
            for lbl, amount in (("below", cap - 1), ("exact", cap), ("above", cap + 1))
        ),
        # Pilot cap override boundaries: lowered tier-2 cap (5,000,000), below-amount pilot cap (50 vs charge 75), and tier-1 override that must not raise 100,000.
        *(
            build_case(
                raw_usage=base_raw, observed={}, mode="async",
                fixture=HandlerFixture(async_settle_pilot_cap_micro=5_000_000),
                settlement_admission=AdmissionState(pending_micro=amount, tier=tier, read_pending_micro=amount, read_tier=tier),
                mutation=f"pilot cap 5000000 tier {tier} pending_micro={amount} ({lbl} effective cap {eff_cap})",
                tag=f"boundary:admission_cap:pilot_override:tier{tier}:{lbl}",
            )
            for tier, eff_cap in ((2, 5_000_000), (1, 100_000))
            for lbl, amount in (("exact", eff_cap), ("above", eff_cap + 1))
        ),
        build_case(
            raw_usage=base_raw, observed={}, mode="async",
            fixture=HandlerFixture(async_settle_pilot_cap_micro=50),
            settlement_admission=AdmissionState(pending_micro=51, tier=2, read_pending_micro=51, read_tier=2),
            mutation="pilot cap 50 < charge 75 with tier 2 pending_micro=51 (-> cap_exceeded, distinguishes pilot_cap from amount)",
            tag="boundary:admission_cap:pilot_override:tier2:below_amount",
        ),
        build_case(
            raw_usage=base_raw, observed={}, mode="async",
            fixture=HandlerFixture(async_settle_pilot_cap_micro=50_000),
            settlement_admission=AdmissionState(pending_micro=50_001, tier=1, read_pending_micro=50_001, read_tier=1),
            mutation="pilot cap 50000 lowers tier 1 cap below 100000; pending_micro=50001 -> cap_exceeded",
            tag="boundary:admission_cap:pilot_override:tier1:lowered_above",
        ),
        build_case(
            raw_usage=base_raw, observed={}, mode="async",
            fixture=HandlerFixture(async_settle_pilot_cap_micro=30_000_000),
            settlement_admission=AdmissionState(pending_micro=25_000_001, tier=2, read_pending_micro=25_000_001, read_tier=2),
            mutation="pilot cap 30000000 raises tier 2 cap above 25000000; pending_micro=25000001 -> 202 accepted",
            tag="boundary:admission_cap:pilot_override:tier2:raised_above_default",
        ),
        build_case(
            raw_usage=base_raw, observed={}, mode="async",
            fixture=HandlerFixture(async_settle_accept_regions="us-central1", serving_region="us-central1", primary_region="us-central1"),
            mutation="explicit serving_region='us-central1' allowed by async_settle_accept_regions='us-central1' (-> 202 accepted)",
            tag="boundary:admission:region_explicit_serving_region",
        ),
        build_case(
            raw_usage=base_raw, observed={}, mode="async",
            fixture=HandlerFixture(
                region="us-west1", journal_region="us-central1",
                serving_region="us-west1", primary_region="us-central1",
                async_settle_accept_regions="us-west1",
            ),
            mutation="secondary serving_region='us-west1' with primary journal_region='us-central1' allowed by async_settle_accept_regions='us-west1' (-> 202 accepted)",
            tag="boundary:admission:region_secondary_serving_allowed",
        ),
        build_case(
            raw_usage=base_raw, observed={}, mode="async",
            fixture=HandlerFixture(
                fastpath_pilot_workspaces=WORKSPACE_ID,
                async_settle_fastpath_overlap_workspaces=WORKSPACE_ID,
            ),
            mutation="fastpath_pilot_workspaces names workspace with overlap allowlist (-> 202 accepted control)",
            tag="boundary:admission:fastpath_overlap_allowed",
        ),
        build_case(
            raw_usage=base_raw, observed={}, mode="async",
            fixture=HandlerFixture(
                name="outbox",
                async_settle_handoff_mode="outbox",
                storage_backend="spanner-clickhouse",
                fastpath_pilot_all=True,
                async_settle_pilot_workspaces="",
                async_settle_fastpath_reserved_workspaces="",
            ),
            mutation="fastpath_pilot_all=True with empty pilot and reserved sets on spanner-clickhouse (-> 202 accepted control)",
            tag="boundary:admission:fastpath_all_unreserved_allowed",
        ),
        build_case(
            raw_usage=base_raw, observed={}, mode="async",
            fixture=HandlerFixture(
                name="outbox",
                async_settle_handoff_mode="outbox",
                storage_backend="spanner-clickhouse",
                fastpath_pilot_all=True,
                async_settle_pilot_workspaces=WORKSPACE_ID,
                fastpath_pilot_exclude=WORKSPACE_ID,
            ),
            mutation="fastpath_pilot_all=True with non-empty pilot workspace placed on fastpath_pilot_exclude (-> 202 accepted)",
            tag="boundary:admission:fastpath_all_pilot_with_exclude_allowed",
        ),
        # Equal-cost reasoning_tokens=1 settle (async/sync) and small-scale sync refund shape witnesses.
        build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50, "reasoning_tokens": 1},
            observed={}, mode="async", kind="settle",
            mutation="equal-cost 75-microdollar settle with reasoning_tokens=1 (async)",
            tag="boundary:equal_cost_reasoning:async",
        ),
        build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50, "reasoning_tokens": 1},
            observed={}, mode="sync", kind="settle",
            mutation="equal-cost 75-microdollar settle with reasoning_tokens=1 (sync)",
            tag="boundary:equal_cost_reasoning:sync",
        ),
        build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={}, mode="sync", kind="refund",
            mutation="small-scale 0-microdollar sync refund",
            tag="boundary:refund:small_scale:sync",
        ),
        build_case(
            raw_usage={"input_tokens": 0, "output_tokens": 0},
            observed={}, mode="sync", kind="refund",
            mutation="zero-usage 0-microdollar sync refund",
            tag="boundary:refund:zero_usage:sync",
        ),
        build_case(
            raw_usage=base_raw,
            observed={"streamed": True}, mode="sync", kind="settle",
            mutation="small-scale 75-microdollar streamed settle (sync)",
            tag="boundary:streamed:small_scale:sync",
        ),
        build_case(
            raw_usage=base_raw,
            observed={"streamed": True}, mode="sync", kind="settle", candidates="s",
            mutation="small-scale two-candidate 75-microdollar streamed settle (sync)",
            tag="boundary:streamed:small_scale_multi_candidate:sync",
        ),
        build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 0},
            observed={"route_type": "decide"}, mode="sync", kind="settle",
            mutation="small-scale decide settle with zero output tokens (sync)",
            tag="boundary:decide:small_scale_zero_output:sync",
        ),
        build_case(
            raw_usage={"input_tokens": 0, "output_tokens": 1},
            prompt_price=20_045, completion_price=0,
            observed={"route_type": "decide"}, mode="sync", kind="settle",
            mutation="zero-charge decide settle with one output token (sync)",
            tag="boundary:decide:zero_charge_output_one:sync",
        ),
        # Rounding overflow: product fits, +500_000 overflows signed int64.
        build_counted_case(
            raw_usage={"input_tokens": INT64_MAX - 499_999, "output_tokens": 0},
            usage=_norm_usage(INT64_MAX - 499_999, INT64_MAX - 499_999, 0),
            charge_micro=0, prompt_price=1, completion_price=0,
            mutation="raw_usage.input_tokens=INT64_MAX-499_999 at rate=1 (product fits, +500_000 overflows)",
            tag="boundary:overflow:rounding_add_500k",
        ),
        # Store-side hold relation and endpoint lifecycle witnesses in both async and sync modes.
        *(
            build_case(raw_usage=base_raw, mode=mode, authorization_requirement=AuthorizationRequirement(hold_relation=rel),
                       tag=f"boundary:hold:{rel}" if mode == "async" else f"boundary:hold:{rel}:sync")
            for rel in cast(tuple[Any, ...], ("under", "at", "over")) for mode in cast(tuple[Mode, ...], ("async", "sync"))
        ),
        *(
            build_case(raw_usage=base_raw, mode=mode, authorization_requirement=AuthorizationRequirement(endpoint_lifecycle="retired"),
                       tag="boundary:endpoint:retired" if mode == "async" else "boundary:endpoint:retired:sync")
            for mode in cast(tuple[Mode, ...], ("async", "sync"))
        ),
        *(
            build_case(
                raw_usage=base_raw, mode=mode,
                authorization_requirement=AuthorizationRequirement(
                    endpoint_lifecycle="repriced",
                    repriced_prompt_price=DEFAULT_PROMPT_PRICE * 2,
                    repriced_completion_price=DEFAULT_COMPLETION_PRICE * 2,
                ),
                tag="boundary:endpoint:repriced" if mode == "async" else "boundary:endpoint:repriced:sync",
            )
            for mode in cast(tuple[Mode, ...], ("async", "sync"))
        ),
        # Selected candidate endpoint_id and model_id at literal 127 and 128 chars in both modes.
        *(
            build_case(raw_usage=base_raw, endpoints=(ep,), mode=mode, tag=f"boundary:intent_id:{lbl}:{mode}")
            for lbl, ep in (
                ("endpoint_127", make_endpoint(endpoint_id=_endpoint_id_of_len(127))),
                ("model_127", make_endpoint(model_id=_model_id_of_len(127))),
                ("endpoint_128", make_endpoint(endpoint_id=_endpoint_id_of_len(128))),
                ("model_128", make_endpoint(model_id=_model_id_of_len(128))),
            )
            for mode in cast(tuple[Mode, ...], ("async", "sync"))
        ),
        # Literal schema maxima that do not move with production: candidates 63/64, tiers 63/64, nonce 63/64.
        *(
            build_case(
                raw_usage=base_raw, candidates="s", mode="async", tag=f"boundary:schema:candidates_{n}",
                endpoints=tuple(make_endpoint(endpoint_id=f"{INCLUDES_CACHE_ENDPOINT_ID}-c{i:02d}") for i in range(n)),
            )
            for n in (63, 64)
        ),
        *(
            build_case(
                raw_usage=base_raw, mode="async", tag=f"boundary:schema:tiers_{n}",
                price_tiers=(
                    *(PriceTier((i + 1) * 1_000, DEFAULT_PROMPT_PRICE, DEFAULT_COMPLETION_PRICE, DEFAULT_PROMPT_PRICE // 2) for i in range(n - 1)),
                    PriceTier(None, DEFAULT_PROMPT_PRICE, DEFAULT_COMPLETION_PRICE, DEFAULT_PROMPT_PRICE // 2),
                ),
            )
            for n in (63, 64)
        ),
        *(
            build_case(raw_usage=base_raw, invocation_nonce="nonce-" + "a" * (n - 6), mode="async", tag=f"boundary:schema:nonce_{n}")
            for n in (63, 64)
        ),
        *(
            build_case(raw_usage=base_raw, key_id="key-" + "a" * (n - 4), mode="async", tag=f"boundary:schema:ticket_key_id_{n}")
            for n in (63, 64)
        ),
        build_case(
            raw_usage=base_raw, key_id="a", invocation_nonce="a", mode="async",
            tag="boundary:schema:min_identity_and_nonce",
        ),
        build_case(
            raw_usage=base_raw, authorization_id="a/b+c:d@e", mode="async",
            tag="boundary:status_url:reserved_chars",
        ),
    ]


def counted_refusal_cases() -> list[AsyncV1Case]:
    """Named counted cases that pass `parse` and `verify` and are refused or routed to sync after the count."""
    base_raw: dict[str, Any] = {"input_tokens": 100, "output_tokens": 50}
    baseline_raw: dict[str, Any] = {"input_tokens": BASELINE_INPUT_TOKENS, "output_tokens": BASELINE_OUTPUT_TOKENS}
    base_usage = _norm_usage(100, 100, 50)
    bad_usage = _norm_usage(100, 100, 50, r=1)
    prompt_output_bad_usage = _norm_usage(10, 10, 10)
    zero_usage = _norm_usage(0, 0, 0)
    ep_129 = make_endpoint(endpoint_id=_endpoint_id_of_len(129))
    model_129 = make_endpoint(model_id=_model_id_of_len(129))
    both_129 = make_endpoint(
        endpoint_id=_endpoint_id_of_len(129),
        model_id=_model_id_of_len(129),
    )
    settlement_adm_specs: tuple[tuple[AdmissionState | None, str, str], ...] = (
        (None, "eligible ticket settled with no admission cache (admission_stale)",
         "counted_refused:admission:admission_stale"),
        (AdmissionState(health_p95_age_seconds=10.0),
         "eligible ticket settled with drain p95 age 10 seconds (drain_unhealthy)",
         "counted_refused:admission:drain_unhealthy"),
        (AdmissionState(pending_micro=0, tier=0, read_pending_micro=0, read_tier=0),
         "eligible ticket settled with unsupported trust tier 0 (not_eligible)",
         "counted_refused:admission:unsupported_tier_not_eligible"),
        (AdmissionState(pending_micro=25_000_001, tier=2, read_pending_micro=25_000_001, read_tier=2),
         "eligible ticket settled with tier-2 pending 25,000,001 (cap_exceeded)",
         "counted_refused:admission:cap_exceeded"),
        (AdmissionState(
            clock=10.0, health_observed_at=None, health_p95_age_seconds=None,
            entry_cached_at=float("-inf"), pending_micro=None, tier=None,
        ),
         "cached-only placeholder entry without drain health (admission_stale precedes drain_unhealthy)",
         "counted_refused:admission:placeholder_without_health"),
        (AdmissionState(
            clock=10.0, health_observed_at=10.0, health_p95_age_seconds=5.0,
            entry_cached_at=10.0, pending_micro=100_001, tier=1, read_pending_micro=100_001, read_tier=1,
        ),
         "healthy p95=5.0s with tier-1 pending 100,001 (cap_exceeded, not drain_unhealthy)",
         "counted_refused:admission:p95_exact_5_cap_exceeded"),
        (AdmissionState(
            clock=20.0, health_observed_at=15.0, health_p95_age_seconds=0.0,
            entry_cached_at=20.0, pending_micro=100_001, tier=1, read_pending_micro=100_001, read_tier=1,
        ),
         "stale health age 5s with tier-1 pending 100,001 (admission_stale precedes cap_exceeded)",
         "counted_refused:admission:stale_health_age_5_over_cap"),
        (AdmissionState(
            clock=20.0, health_observed_at=20.0, health_p95_age_seconds=0.0,
            entry_cached_at=15.0, pending_micro=100_001, tier=1, read_pending_micro=100_001, read_tier=1,
        ),
         "stale workspace age 5s with tier-1 pending 100,001 (admission_stale precedes cap_exceeded)",
         "counted_refused:admission:stale_workspace_age_5_over_cap"),
        (AdmissionState(
            clock=10.0, health_observed_at=10.0, health_p95_age_seconds=-1.0,
            entry_cached_at=10.0, pending_micro=100_000, tier=1, read_pending_micro=100_000, read_tier=1,
        ),
         "negative drain p95 (-1.0s) at exact tier-1 cap 100,000 (admission_stale, not cap_exceeded)",
         "counted_refused:admission:negative_p95_at_exact_cap"),
    )
    usage_disagree_specs: tuple[tuple[dict[str, Any], billing.NormalizedUsage, PromptConvention, int, int, str, str], ...] = (
        ({"input_tokens": 1, "output_tokens": 1}, _norm_usage(1, 1, 2), "includes_cache", 0, 1,
         "raw.output_tokens=1 vs terminal.usage.output_tokens=2 with matching charge=1", "output"),
        ({"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 2}, _norm_usage(1, 1, 1), "excludes_cache", 0, 1,
         "raw.cache_read_tokens=2 vs terminal.usage.cache_read_tokens=0 with matching charge=1", "cache_read"),
        ({"input_tokens": 1, "output_tokens": 1, "cache_creation_tokens": 2}, _norm_usage(1, 1, 1), "excludes_cache", 0, 1,
         "raw.cache_creation_tokens=2 vs terminal.usage.cache_creation_tokens=0 with matching charge=1", "cache_creation"),
        ({"input_tokens": 1, "output_tokens": 1, "reasoning_tokens": 1}, _norm_usage(1, 1, 1), "includes_cache", 0, 1,
         "raw.reasoning_tokens=1 vs terminal.usage.reasoning_tokens=0 with matching charge=1", "reasoning"),
        ({"input_tokens": 1, "output_tokens": 1}, _norm_usage(2, 2, 1), "includes_cache", 0, 1,
         "raw.input_tokens=1 vs terminal.usage prompt tokens=2 with matching charge=1", "prompt"),
        ({"input_tokens": 1, "output_tokens": 1, "reasoning_tokens": 2}, _norm_usage(1, 1, 1), "includes_cache",
         DEFAULT_PROMPT_PRICE, DEFAULT_COMPLETION_PRICE,
         "raw.reasoning_tokens=2 > raw.output_tokens=1 (malformed_usage)", "raw_reasoning_exceeds_output"),
    )
    return [
        # Expired ticket and fresh authority mismatches in async mode.
        build_case(raw_usage=base_raw, mode="async", ticket_now=EXPIRED_TICKET_NOW,
                   mutation=f"ticket_now={EXPIRED_TICKET_NOW} (exp < NOW) in async mode",
                   tag="counted_refused:expired_ticket_async"),
        build_case(raw_usage=base_raw, mode="async", ticket_epoch=STALE_EPOCH,
                   mutation=f"ticket/terminal epoch={STALE_EPOCH} (stale vs runtime epoch={EPOCH}) in async mode",
                   tag="counted_refused:stale_authority_epoch_async"),
        build_case(raw_usage=base_raw, mode="async", ticket_journal_region=OTHER_JOURNAL_REGION,
                   mutation=f"ticket/terminal journal_region={OTHER_JOURNAL_REGION!r} (vs runtime {JOURNAL_REGION!r}) in async mode",
                   tag="counted_refused:other_journal_region_async"),
        # Price/usage/endpoint/raw-accounting/overflow refusals.
        build_counted_case(raw_usage=base_raw, usage=base_usage, charge_micro=76,
                           mutation="terminal.charge_micro=76 (expected 75)", tag="counted_refused:charge_mismatch"),
        build_counted_case(raw_usage=base_raw, usage=base_usage, charge_micro=INT64_MAX,
                           mutation="terminal.charge_micro=INT64_MAX (expected 75)", tag="counted_refused:charge_at_int64_max"),
        build_counted_case(raw_usage=base_raw, usage=bad_usage, charge_micro=75,
                           mutation="terminal.usage.reasoning_tokens=1 while raw_usage has 0 and charge matches",
                           tag="counted_refused:usage_mismatch"),
        build_counted_case(raw_usage=base_raw, usage=base_usage, charge_micro=75,
                           selected_endpoint=f"{INCLUDES_CACHE_MODEL_ID}@{INCLUDES_CACHE_PROVIDER}/missing",
                           mutation="terminal.selected_endpoint absent from billing_snapshot.candidates",
                           tag="counted_refused:unsupported_selected_endpoint"),
        build_counted_case(raw_usage={"input_tokens": 50, "output_tokens": 10, "cache_read_tokens": 30, "cache_creation_tokens": 25},
                           usage=_norm_usage(0, 55, 10, cr=30, cw=25), charge_micro=0, prompt_convention="includes_cache",
                           mutation="includes_cache raw_usage cache_read+cache_creation (55) > input_tokens (50)",
                           tag="counted_refused:invalid_raw_accounting:cached_exceeds_input"),
        build_counted_case(raw_usage={"input_tokens": 100, "output_tokens": 10, "reasoning_tokens": 11},
                           usage=_norm_usage(100, 100, 10, r=10), charge_micro=0,
                           mutation="raw_usage.reasoning_tokens (11) > raw_usage.output_tokens (10)",
                           tag="counted_refused:invalid_raw_accounting:reasoning_exceeds_output"),
        build_counted_case(raw_usage={"input_tokens": INT64_MAX, "output_tokens": 0, "cache_read_tokens": INT64_MAX, "cache_creation_tokens": 1},
                           usage=zero_usage, charge_micro=0, prompt_convention="includes_cache",
                           mutation="raw_usage.cache_read_tokens + cache_creation_tokens > INT64_MAX",
                           tag="counted_refused:invalid_raw_accounting:cache_sum_overflow"),
        build_counted_case(raw_usage={"input_tokens": INT64_MAX, "output_tokens": 0, "cache_read_tokens": 1},
                           usage=zero_usage, charge_micro=0, prompt_convention="excludes_cache",
                           mutation="excludes_cache raw_usage.input_tokens + cache_read_tokens > INT64_MAX",
                           tag="counted_refused:invalid_raw_accounting:excludes_cache_total_overflow"),
        build_counted_case(raw_usage={"input_tokens": INT64_MAX, "output_tokens": 50},
                           usage=_norm_usage(INT64_MAX, INT64_MAX, 50), charge_micro=75,
                           mutation="raw_usage.input_tokens=INT64_MAX at positive prompt_price (tokens * rate overflows)",
                           tag="counted_refused:pricing_overflow:product"),
        # Precedence: exclusion > amount > usage.
        build_counted_case(raw_usage=base_raw, usage=bad_usage, charge_micro=999_999, observed={"tool_cost": True},
                           mutation="observed.tool_cost=True with wrong charge and wrong usage (reasoning_tokens=1)",
                           tag="counted_refused:precedence:exclusion_over_amount_and_usage"),
        build_counted_case(raw_usage=base_raw, usage=prompt_output_bad_usage, charge_micro=999_999, observed={"tool_cost": True},
                           mutation="observed.tool_cost=True with wrong charge (999_999 vs 75) and wrong prompt/output usage (10 vs 100/50)",
                           tag="counted_refused:precedence:exclusion_over_amount_and_usage:prompt_output"),
        build_counted_case(raw_usage=base_raw, usage=bad_usage, charge_micro=999_999, observed={},
                           mutation="terminal.charge_micro=999_999 (expected 75) with wrong usage",
                           tag="counted_refused:precedence:amount_over_usage"),
        # intent() 129-char ID refusals and precedence over expired async ticket.
        *(
            build_case(raw_usage=base_raw, endpoints=(ep,), mode=mode,
                       mutation=f"selected candidate {desc} (> 128 intent limit) in {mode} mode",
                       tag=f"counted_refused:intent_id:{lbl}:{mode}")
            for lbl, ep, desc in (("endpoint_129", ep_129, "endpoint_id has 129 chars"),
                                  ("model_129", model_129, "model_id has 129 chars"))
            for mode in cast(tuple[Mode, ...], ("async", "sync"))
        ),
        build_case(raw_usage=base_raw, endpoints=(both_129,), mode="async",
                   mutation="selected candidate endpoint_id and model_id both have 129 chars (> 128 intent limit)",
                   tag="counted_refused:intent_id:both_129:async"),
        build_case(raw_usage=base_raw, endpoints=(make_endpoint(endpoint_id=_endpoint_id_of_len(512)),),
                   mode="async",
                   mutation="selected candidate endpoint_id has literal 512 chars (Identity max; counted then refused by intent())",
                   tag="counted_refused:intent_id:endpoint_512:async"),
        build_case(raw_usage=base_raw, endpoints=(ep_129,), mode="async", ticket_now=EXPIRED_TICKET_NOW,
                   mutation="selected candidate endpoint_id has 129 chars with expired async ticket (intent 400 precedes ticket_expired 200)",
                   tag="counted_refused:precedence:intent_over_expired_async"),
        # Handler-level decide-route exclusion, baseline-scale exclusion witness,
        # sync refill_unattached, and admission/handoff refusals.
        build_counted_case(
            raw_usage=baseline_raw,
            usage=_norm_usage(BASELINE_INPUT_TOKENS, BASELINE_INPUT_TOKENS, BASELINE_OUTPUT_TOKENS),
            charge_micro=300_000,
            observed={"tool_cost": True},
            mutation="baseline-scale (raw=ll---, usage=lll000, charge=l) excluded by observed.tool_cost=True",
            tag="counted_refused:exclusion:baseline_scale_tool_cost",
        ),
        build_case(raw_usage=base_raw, observed={"route_type": "decide"}, mode="async",
                   fixture=HandlerFixture(async_settle_decide_route=False),
                   mutation="async decide route with settings.async_settle_decide_route=False (unsupported_route)",
                   tag="counted_refused:exclusion:decide_route_disabled"),
        build_case(raw_usage=base_raw, mode="sync", kind="settle", fixture=HandlerFixture(service_surface="internal"),
                   mutation="synchronous settle on internal surface requires durable refill (refill_unattached)",
                   tag="counted_refused:sync:refill_unattached"),
        build_case(raw_usage=base_raw, mode="async", fixture=HandlerFixture(async_settle_accept_regions="us-west1"),
                   mutation="settings.async_settle_accept_regions='us-west1' does not allow serving region",
                   tag="counted_refused:admission:region_not_accepting"),
        build_case(
            raw_usage=base_raw, mode="async",
            fixture=HandlerFixture(async_settle_accept_regions="us-central1", serving_region="", primary_region="us-central1"),
            mutation="unpinned empty serving_region denied even when primary_region matches async_settle_accept_regions='us-central1'",
            tag="counted_refused:admission:region_unpinned_serving_region",
        ),
        build_case(
            raw_usage=base_raw, mode="async",
            fixture=HandlerFixture(
                region="us-west1", journal_region="us-central1",
                serving_region="us-west1", primary_region="us-central1",
                async_settle_accept_regions="us-central1",
            ),
            mutation="secondary serving_region='us-west1' with primary journal_region='us-central1' denied when async_settle_accept_regions='us-central1' only lists primary",
            tag="counted_refused:admission:region_secondary_serving_denied",
        ),
        build_case(raw_usage=base_raw, mode="async", fixture=HandlerFixture(async_settle_pilot_workspaces="ws-other"),
                   mutation="settings.async_settle_pilot_workspaces='ws-other' excludes workspace",
                   tag="counted_refused:admission:pilot_not_allowed"),
        build_case(
            raw_usage=base_raw, mode="async",
            fixture=HandlerFixture(fastpath_pilot_workspaces=WORKSPACE_ID),
            mutation="settings.fastpath_pilot_workspaces names workspace without overlap (not_eligible)",
            tag="counted_refused:admission:fastpath_workspace_excluded",
        ),
        build_case(
            raw_usage=base_raw, mode="async",
            fixture=HandlerFixture(
                name="outbox",
                async_settle_handoff_mode="outbox",
                storage_backend="spanner-clickhouse",
                fastpath_pilot_all=True,
                async_settle_pilot_workspaces="",
                async_settle_fastpath_reserved_workspaces=WORKSPACE_ID,
            ),
            mutation="fastpath_pilot_all=True with empty pilot set and workspace in async_settle_fastpath_reserved_workspaces (not_eligible)",
            tag="counted_refused:admission:fastpath_all_reserved_excluded",
        ),
        build_case(
            raw_usage=base_raw, mode="async",
            fixture=HandlerFixture(async_settle_accept_regions="us-west1", async_settle_pilot_workspaces="ws-other"),
            mutation="both accept region and pilot allowlist deny (region gate precedes pilot gate -> unsupported_cohort)",
            tag="counted_refused:admission:region_and_pilot_both_denied",
        ),
        build_case(raw_usage=base_raw, mode="async", fixture=HandlerFixture(admission=None),
                   mutation="runtime.admission=None (ticket signed with async_eligible=False)",
                   tag="counted_refused:admission:runtime_without_admission"),
        *(
            build_case(raw_usage=baseline_raw, observed={}, kind="settle", mode="async", candidates="1",
                       settlement_admission=settle_adm, mutation=mut, tag=tag)
            for settle_adm, mut, tag in settlement_adm_specs
        ),
        build_case(
            raw_usage=baseline_raw,
            observed={},
            kind="settle",
            mode="async",
            candidates="1",
            fixture=HandlerFixture.outbox(),
            settlement_admission=AdmissionState(
                health_observed_at=None,
                health_p95_age_seconds=None,
                health_record=DrainHealthRecord(
                    p50_age_seconds=2.0,
                    p95_age_seconds=6.0,
                    oldest_unresolved_age_seconds=7.0,
                ),
                wall_clock=NOW,
            ),
            mutation="outbox admission refreshes fresh unhealthy drain health record (p95=6.0s -> drain_unhealthy)",
            tag="counted_refused:admission:outbox_health_refresh_unhealthy",
        ),
        build_case(raw_usage=base_raw, mode="async", fixture=HandlerFixture(async_settle_enabled=False),
                   mutation="settings.async_settle_enabled=False (async admission disabled)",
                   tag="counted_refused:admission:disabled"),
        build_case(raw_usage=base_raw, mode="async", fixture="memory_no_queue",
                   mutation="memory handoff mode with runtime.memory=None (handoff_unhealthy)",
                   tag="counted_refused:admission:memory_no_queue"),
        build_counted_case(
            raw_usage=base_raw, usage=base_usage, charge_micro=75, observed={"tool_cost": True},
            mode="async", fixture="memory_no_queue",
            mutation="memory handoff mode with runtime.memory=None and excluded cohort exercises lookup() null guard",
            tag="counted_refused:admission:memory_no_queue_excluded",
        ),
        build_case(raw_usage=base_raw, mode="async", fixture="memory_writer_stopped",
                   mutation="memory handoff queue constructed with writer thread not running",
                   tag="counted_refused:admission:memory_writer_stopped"),
        build_case(raw_usage=base_raw, mode="async", fixture=HandlerFixture(async_settle_enabled=False),
                   ticket_epoch=STALE_EPOCH,
                   mutation=f"settings.async_settle_enabled=False with stale ticket epoch={STALE_EPOCH} (disabled 200 precedes fresh verify_ticket 401)",
                   tag="counted_refused:precedence:disabled_over_stale_epoch"),
        build_case(
            raw_usage=base_raw, mode="async",
            fixture=HandlerFixture(
                async_settle_accept_regions="us-west1",
                async_settle_pilot_workspaces="ws-other",
                admission=None,
            ),
            ticket_epoch=STALE_EPOCH,
            mutation=f"stale ticket epoch={STALE_EPOCH} with denied region, denied pilot, and missing admission (fresh verify_ticket 401 precedes region/pilot/ticket_not_eligible 200)",
            tag="counted_refused:precedence:stale_epoch_over_region_pilot_and_ineligible",
        ),
        # Six distinct raw-versus-normalized usage disagreement witnesses (400).
        *(
            build_counted_case(raw_usage=raw, usage=u, charge_micro=1, prompt_convention=conv,
                               prompt_price=pp, completion_price=cp, mutation=mut,
                               tag=f"counted_refused:usage_disagreement:{lbl}")
            for raw, u, conv, pp, cp, mut, lbl in usage_disagree_specs
        ),
        # Zero billed tokens with positive claimed charge across all four positive charge classes (409, expected=0).
        *(
            build_counted_case(
                raw_usage={"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
                           "cache_creation_tokens": 0, "reasoning_tokens": 0},
                usage=zero_usage, charge_micro=claimed_amount,
                mutation=f"all raw and normalized tokens zero (expected_cost_microdollars=0) with terminal.charge_micro={claimed_amount}",
                tag=f"counted_refused:zero_tokens_positive_charge:{charge_cls}",
            )
            for charge_cls, claimed_amount in (("1", 1), ("s", 250), ("m", 25_000), ("l", 250_000))
        ),
    ]


def _base_cases() -> list[AsyncV1Case]:
    """Generate the non-observed corpus of counted async-v1 cases."""
    require_default_int_max_str_digits()
    return [
        *singles_cases(),
        *word_cases(),
        *boundary_cases(),
        *counted_refusal_cases(),
        *pairwise_cases(),
        *counted_pairwise_cases(),
        *prompt_crossing_cases(),
        *exclusion_cases(),
        *encoding_cases(),
    ]


def generate_cases(
    *,
    base_cases: Iterable[AsyncV1Case] | None = None,
    kinds_path: Path | None = None,
) -> list[AsyncV1Case]:
    """Generate the full deterministic corpus of counted async-v1 cases."""
    from tests.terminal_corpus import async_v1_inverse, observed

    require_default_int_max_str_digits()
    base = _base_cases() if base_cases is None else list(base_cases)
    existing = {async_v1_inverse.signature_of(case) for case in base}
    path = observed.KINDS_PATH if kinds_path is None else kinds_path
    return [*base, *observed.async_v1_cases(existing, path=path)]
