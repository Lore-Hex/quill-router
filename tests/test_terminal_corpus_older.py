"""Tests for the older-wire terminal corpus generator, inverse, and gap checker."""

from __future__ import annotations

import ast
import bisect
import copy
import dataclasses
import datetime as dt
import hashlib
import inspect
import itertools
import json
import math
import os
import re
import subprocess
import sys
import types
import typing
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from tests.patience import HANG
from tests.terminal_corpus import observed, older, older_replay
from trusted_router import (
    authorize_candidates,
    catalog,
    custom_model_billing,
    design_billing,
    money,
    openai_service_tiers,
    partner_billing,
    stage_d,
    storage,
    storage_models,
    user_model_rules,
    video_billing,
)
from trusted_router.authorize_candidates import ADDITIONAL_COST_ROUTE_TYPES
from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.client_context import parse_client_context, parse_gateway_request_id
from trusted_router.image_generation import FIXED_IMAGE_PRICES_MICRODOLLARS, IMAGE_MODEL_ID_SET
from trusted_router.pricing import customer_fixed_price_microdollars
from trusted_router.request_attribution import validate_request_attribution
from trusted_router.request_tags import validate_tags
from trusted_router.routes.internal import gateway
from trusted_router.routes.internal.gateway import _actual_service_tier_or_error
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.services import settle_outbox_apply, shape_counts
from trusted_router.speech import SPEECH_MODELS
from trusted_router.transcription import TRANSCRIPTION_MODELS

_SIG_PARTS_RE = re.compile(
    r"wire=older kind=(?P<kind>settle|refund) again=(?P<again>[01]) "
    r"endpoint=(?P<endpoint>first|other|none) route=(?P<route>\S+) "
    r"fields=(?P<fields>[-ntf01smlp]+) extra=(?P<extra>[01])"
)


def _sig_parts(signature: str) -> dict[str, str]:
    match = _SIG_PARTS_RE.fullmatch(signature)
    assert match is not None, signature
    return match.groupdict()


def _make_signature(
    *,
    kind: str = "settle",
    again: int = 0,
    endpoint: str = "none",
    route: str = "none",
    overrides: dict[str, str] | None = None,
    extra: int = 0,
) -> str:
    chars = ["-"] * len(older.COUNTED_FIELDS)
    for field_name, cls in (overrides or {}).items():
        chars[older.FIELD_INDEX[field_name]] = cls
    return (
        f"wire=older kind={kind} again={again} endpoint={endpoint} "
        f"route={route} fields={''.join(chars)} extra={extra}"
    )


def _schema_declared_classes() -> dict[str, tuple[str, ...]]:
    """Parse expected classes per counted field from shape_counts' public fields_pattern."""
    counted_fields = tuple(
        name
        for name in GatewaySettleRequest.model_fields
        if name not in shape_counts.OLDER_SKIPPED
    )
    pattern = shape_counts.fields_pattern(
        GatewaySettleRequest, skip=shape_counts.OLDER_SKIPPED
    )
    groups = re.findall(r"\[([^\[\]]+)\]", pattern)
    assert "".join(f"[{group}]" for group in groups) == pattern
    assert len(groups) == len(counted_fields)
    return {name: tuple(group) for name, group in zip(counted_fields, groups, strict=True)}


def _expected_producible_classes() -> dict[str, tuple[str, ...]]:
    """Expected producible classes derived from the schema minus pinned exclusions."""
    declared = _schema_declared_classes()
    return {
        field_name: tuple(
            cls for cls in classes if (field_name, cls) not in older.UNPRODUCIBLE_PAIRS
        )
        for field_name, classes in declared.items()
    }


def _annotation_contains(annotation: Any, target: type[Any]) -> bool:
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return _annotation_contains(typing.get_args(annotation)[0], target)
    if origin in (typing.Union, types.UnionType):
        return any(_annotation_contains(arg, target) for arg in typing.get_args(annotation))
    return annotation is target


def _schema_fields_of_type(target: type[Any]) -> tuple[str, ...]:
    return tuple(
        name
        for name, field_info in GatewaySettleRequest.model_fields.items()
        if name not in shape_counts.OLDER_SKIPPED and _annotation_contains(field_info.annotation, target)
    )


# -- independent pinned test inventories (never read from older.py) ----------


_PINNED_CROSSING_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("prompt_accounting", ("actual_input_tokens", "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
    ("price_tier_prompt", ("actual_input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "price_tier_input_tokens")),
    ("price_tier_input_fallback", ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "price_tier_input_tokens")),
    ("price_tier_precedence", ("actual_input_tokens", "input_tokens", "price_tier_input_tokens")),
    ("endpoint_model_selection", ("selected_endpoint", "endpoint", "selected_model", "model")),
    ("polyphemus_zero_usage", ("actual_input_tokens", "input_tokens", "actual_output_tokens", "output_tokens")),
    ("priority_usage", ("actual_input_tokens", "actual_output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
    ("design_usage", ("actual_input_tokens", "input_tokens", "actual_output_tokens", "output_tokens")),
    ("partner_top_level_usage", ("actual_input_tokens", "input_tokens", "actual_output_tokens", "output_tokens")),
    ("partner_internal_usage", ("actual_input_tokens", "input_tokens", "actual_output_tokens", "output_tokens")),
    ("user_model_usage", ("actual_input_tokens", "input_tokens", "actual_output_tokens", "output_tokens")),
    ("video_output_surcharge_fixed", ("actual_output_tokens", "output_tokens", "additional_cost_microdollars")),
    ("video_output_surcharge_token", ("actual_output_tokens", "output_tokens", "additional_cost_microdollars")),
    ("video_input_guard", ("route_type", "actual_input_tokens", "input_tokens")),
    ("stream_throughput_ratio", ("actual_output_tokens", "output_tokens", "elapsed_seconds", "first_token_seconds")),
    ("stream_throughput_guard", ("streamed", "usage_estimated", "elapsed_seconds", "first_token_seconds")),
)

_PINNED_BOOL_ENCODINGS: tuple[tuple[Any, bool], ...] = (
    (0, False), (1, True), (0.0, False), (1.0, True),
    ("true", True), ("false", False), ("TRUE", True), ("FALSE", False),
    ("1", True), ("0", False), ("yes", True), ("no", False),
    ("y", True), ("n", False), ("on", True), ("off", False), ("t", True), ("f", False),
)
_PINNED_INT_FIXED_ENCODINGS: tuple[tuple[Any, int], ...] = (
    ("0", 0), ("1", 1), (0.0, 0), (1.0, 1), (True, 1), (False, 0),
)
_PINNED_FLOAT_ENCODINGS: tuple[tuple[Any, float], ...] = (
    ("1.5", 1.5), ("2", 2.0), ("1e0", 1.0), (2, 2.0), (True, 1.0),
)

_PINNED_NAMED_EXAMPLE_KINDS: dict[str, str] = {
    "named:design:ok": "settle",
    "named:design:fail_additional_cost": "settle",
    "named:fetch:ok": "settle",
    "named:fetch:fail_additional_cost": "settle",
    "named:transcription:additional_cost:ok": "settle",
    "named:transcription:additional_cost:fail": "settle",
    "named:speech:additional_cost:ok": "settle",
    "named:speech:additional_cost:fail": "settle",
    "named:video:additional_cost:ok": "settle",
    "named:video:additional_cost:fail": "settle",
    "named:hosted_surcharge:responses_web_search_planner:ok": "settle",
    "named:hosted_surcharge:responses_web_search_planner:fail_over_reservation": "settle",
    "named:hosted_surcharge:chat_web_search_planner:ok": "settle",
    "named:hosted_surcharge:chat_web_search_planner:fail_byok": "settle",
    "named:hosted_surcharge:messages:ok": "settle",
    "named:hosted_surcharge:images:ok": "settle",
    "named:hosted_surcharge:images:fail_over_reservation": "settle",
    "named:hosted_surcharge:unsupported_route:fail": "settle",
    "named:priority:ok": "settle",
    "named:priority:cache_write_1h": "settle",
    "named:priority:min_charge": "settle",
    "named:priority:zero_charge": "settle",
    "named:priority:fail_unavailable": "settle",
    "named:cache_lifetime:zero": "settle",
    "named:cache_lifetime:rounds_to_zero": "settle",
    "named:cache_lifetime:mixed": "settle",
    "named:refund:benchmark": "refund",
    "named:refund:benchmark_repeat": "refund",
    "named:refund:synthetic_skips_benchmark": "refund",
    "named:refund:funding_402_benchmark": "refund",
    "named:tier_272k:under": "settle",
    "named:tier_272k:at": "settle",
    "named:tier_272k:over": "settle",
    "named:tier_272k:basis_admitted_under": "settle",
    "named:tier_272k:basis_admitted_over": "settle",
    "named:tier_272k:basis_ignored_non_private": "settle",
    "named:timing:floor_below": "settle",
    "named:timing:floor_at": "settle",
    "named:timing:floor_above": "settle",
    "named:timing:elapsed_equal_first_token": "settle",
    "named:timing:elapsed_before_first_token": "settle",
    "named:timing:non_leased_control": "settle",
    "named:timing:leased_control": "settle",
    "named:leased:refund": "refund",
    "named:replay:asymmetric_settled": "settle",
    "named:replay:refunded": "refund",
    "named:replay:reaped_snapshot": "settle",
    "named:replay:zero_cost_settled": "settle",
    "named:replay:missing_outcome": "settle",
    "named:replay:user_model_refunded": "refund",
    "named:byok:settle_ok": "settle",
    "named:mixed_funding:byok_fallback": "settle",
    "named:mixed_funding:byok_fallback_model": "settle",
    "named:mixed_funding:byok_fallback_endpoint_alias": "settle",
    "named:mixed_funding:byok_fallback_refund": "refund",
    "named:mixed_funding:primary_endpoint_overrides_model": "settle",
    "named:mixed_funding:whitespace_selected_endpoint_alias": "settle",
    "named:mixed_funding:whitespace_selected_model_alias": "settle",
    "named:mixed_funding:literal_secondary_endpoint": "settle",
    "named:mixed_funding:literal_secondary_model": "settle",
    "named:mixed_funding:primary_endpoint_overrides_literal_model": "settle",
    "named:mixed_funding:model_only_byok_to_credits": "settle",
    "named:mixed_funding:model_only_credits_to_byok": "settle",
    "named:request_id:padded_whitespace": "settle",
    "named:request_id:equals_authorization_id": "settle",
    "named:request_id:literal_auth_placeholder": "settle",
    "named:request_id:literal_first_model_placeholder": "settle",
    "named:internal_surface:refill": "settle",
    "named:helpers:background_queue_scheduled_drain": "settle",
    "named:helpers:inline_drain_direct": "settle",
    "named:user_model:refund_503": "refund",
    "named:user_model:refund_caller_disconnect": "refund",
    "named:user_model:refund_timeout_no_status": "refund",
    "named:broadcast:strip_root_app_id": "settle",
}

_PINNED_INVALID_REPRESENTATIVE_FIELDS: tuple[str, ...] = (
    "service_tier", "client", "gateway_request_id", "http_referer", "app", "app_categories",
    "trace", "tags", "model", "selected_model", "endpoint", "selected_endpoint",
)

_PINNED_REFUSED_CASE_REASONS: dict[str, tuple[tuple[str, ...], str]] = {
    "refused:missing_authorization_id": (("authorization_id",), "missing"),
    "refused:empty_authorization_id": (("authorization_id",), "string_too_short"),
    "refused:zero_elapsed_seconds": (("elapsed_seconds",), "greater_than"),
    "refused:zero_first_token_seconds": (("first_token_seconds",), "greater_than"),
    "refused:empty_service_tier": (("service_tier",), "string_too_short"),
    "refused:long_service_tier": (("service_tier",), "string_too_long"),
    "refused:invalid_video_input_mode": (("video_input_mode",), "string_pattern_mismatch"),
    "refused:null_streamed": (("streamed",), "bool_type"),
    "refused:null_usage_estimated": (("usage_estimated",), "bool_type"),
    "refused:null_additional_cost_microdollars": (("additional_cost_microdollars",), "int_type"),
    "refused:below_min:actual_input_tokens": (("actual_input_tokens",), "greater_than_equal"),
    "refused:below_min:actual_output_tokens": (("actual_output_tokens",), "greater_than_equal"),
    "refused:below_min:input_tokens": (("input_tokens",), "greater_than_equal"),
    "refused:below_min:output_tokens": (("output_tokens",), "greater_than_equal"),
    "refused:below_min:cache_read_input_tokens": (("cache_read_input_tokens",), "greater_than_equal"),
    "refused:below_min:cache_creation_input_tokens": (("cache_creation_input_tokens",), "greater_than_equal"),
    "refused:below_min:cache_creation_1h_input_tokens": (("cache_creation_1h_input_tokens",), "greater_than_equal"),
    "refused:below_min:price_tier_input_tokens": (("price_tier_input_tokens",), "greater_than_equal"),
    "refused:below_min:reasoning_tokens": (("reasoning_tokens",), "greater_than_equal"),
    "refused:below_min:error_status": (("error_status",), "greater_than_equal"),
    "refused:above_max:error_status": (("error_status",), "less_than_equal"),
    "refused:below_min:additional_cost_microdollars": (("additional_cost_microdollars",), "greater_than_equal"),
    "refused:above_max:additional_cost_microdollars": (("additional_cost_microdollars",), "less_than_equal"),
    "refused:below_min:video_duration_seconds": (("video_duration_seconds",), "greater_than_equal"),
    "refused:above_max:video_duration_seconds": (("video_duration_seconds",), "less_than_equal"),
}


def test_generator_contains_inputs_only() -> None:
    assert not hasattr(older, "Condition")
    assert not [name for name in vars(older) if "_reaches_" in name]
    crossing_fields = {f.name for f in dataclasses.fields(older.CrossingGroup)}
    assert crossing_fields == {
        "name",
        "fields",
        "location",
        "companions",
        "field_overrides",
        "authorization_requirement",
    }
    named_fields = {f.name for f in dataclasses.fields(older.NamedExample)}
    assert named_fields == {
        "tag",
        "fields",
        "location",
        "kind",
        "again",
        "hold_relation",
        "authorization_requirement",
    }
    invalid_fields = {f.name for f in dataclasses.fields(older.InvalidRepresentative)}
    assert invalid_fields == {"field_name", "value", "location", "companion_fields"}
    auth_fields = {f.name for f in dataclasses.fields(older.AuthorizationRequirement)}
    assert "notes" not in auth_fields
    assert len(older.COUNTED_FIELDS) == 40


# -- representatives and unproducible pairs ----------------------------------


def test_unproducible_table_matches_discovered_failures_exactly() -> None:
    representatives, discovered_unproducible = older.discover_representatives()
    assert older.UNPRODUCIBLE_PAIRS == {}
    assert older.DISCOVERED_UNPRODUCIBLE == discovered_unproducible == set(older.UNPRODUCIBLE_PAIRS)
    for pair, reason in older.UNPRODUCIBLE_PAIRS.items():
        assert isinstance(reason, str) and reason.strip() and "\n" not in reason, pair
        assert pair not in representatives


def test_endpoint_relation_and_encodings_derive_from_validated_model() -> None:
    # Pydantic strips whitespace on str fields, so whitespace-only selected_endpoint
    # becomes "" (falsy) and older_settle_signature reports endpoint=none.
    ws_case = older._case_from_body(
        {"authorization_id": older.AUTH_ID, "selected_endpoint": "   "},
        tag="whitespace_endpoint",
    )
    assert ws_case.endpoint_relation == "none"
    assert _sig_parts(older.signature_of(ws_case))["endpoint"] == "none"

    padded_first = older._case_from_body(
        {"authorization_id": older.AUTH_ID, "selected_endpoint": f" {older.FIRST_ENDPOINT} "},
        tag="padded_first",
    )
    assert padded_first.endpoint_relation == "first"
    assert _sig_parts(older.signature_of(padded_first))["endpoint"] == "first"

    # A numeric field supplied as a coerced string still has validated type int
    # and yields its whole-float encoding variant, preserving hold_relation and
    # authorization_requirement.
    coerced_base = older._case_from_body(
        {"authorization_id": older.AUTH_ID, "actual_input_tokens": "5"},
        tag="coerced_base",
        hold_relation="over",
        authorization_requirement=older.PRIVATE_TIER_AUTHORIZATION_REQUIREMENT,
    )
    variants = older.encoding_variants(coerced_base)
    float_variants = [v for v in variants if v.tag.endswith(":enc:float")]
    assert len(float_variants) == 1
    assert float_variants[0].body["actual_input_tokens"] == 5.0
    assert float_variants[0].hold_relation == "over"
    assert float_variants[0].authorization.estimated_microdollars == older.CHARGE_OVER_HOLD
    assert float_variants[0].authorization_requirement == older.PRIVATE_TIER_AUTHORIZATION_REQUIREMENT
    assert older.signature_of(float_variants[0]) == older.signature_of(coerced_base)

    # Numeric base case yields both :enc:str and :enc:float variants preserving hold_relation.
    int_base = older._case_from_body(
        {"authorization_id": older.AUTH_ID, "actual_input_tokens": 5},
        tag="int_base",
        hold_relation="under",
    )
    int_variants = older.encoding_variants(int_base)
    assert len(int_variants) == 2
    for variant in int_variants:
        assert variant.hold_relation == "under"
        assert variant.authorization.estimated_microdollars == older.CHARGE_UNDER_HOLD


def test_every_representative_validates_and_matches_its_class_on_the_validated_model() -> None:
    declared = _schema_declared_classes()
    expected_total = sum(len(classes) for classes in declared.values())
    assert len(older.REPRESENTATIVES) + len(older.UNPRODUCIBLE_PAIRS) == expected_total

    for (field_name, cls), value in older.REPRESENTATIVES.items():
        body: dict[str, Any] = {"authorization_id": older.AUTH_ID}
        if cls == "-":
            assert value is older.UNSET
        else:
            body[field_name] = value
        validated = GatewaySettleRequest.model_validate_json(json.dumps(body))
        actual_cls = shape_counts.field_class(
            field_name in validated.model_fields_set,
            getattr(validated, field_name, None),
        )
        assert actual_cls == cls, (field_name, cls, value, actual_cls)


def test_lax_coercion_class_is_checked_on_the_validated_model() -> None:
    # True coerces to int 1 on int fields, so its validated class is '1', not 't'.
    assert older._validate_field_class(
        "actual_input_tokens", {"authorization_id": older.AUTH_ID, "actual_input_tokens": True}
    ) == "1"
    assert older._validate_field_class(
        "actual_input_tokens", {"authorization_id": older.AUTH_ID, "actual_input_tokens": "5"}
    ) == "s"
    assert older._validate_field_class(
        "actual_input_tokens", {"authorization_id": older.AUTH_ID, "actual_input_tokens": 5.0}
    ) == "s"


@pytest.fixture(scope="module")
def corpus() -> list[older.OlderCase]:
    """The public corpus returned by `older.generate_cases()`, built once per module."""
    return older.generate_cases()


@pytest.fixture(scope="module")
def corpus_signatures(corpus: list[older.OlderCase]) -> list[str]:
    """Production signatures for every case in `older.generate_cases()`."""
    return [older.signature_of(case) for case in corpus]


@pytest.fixture(scope="module")
def replay_bundle(
    corpus: list[older.OlderCase],
    corpus_signatures: list[str],
) -> older_replay.ReplayBundle:
    """One shared measured replay pass over the entire emitted corpus."""
    return older_replay.replay_cases(
        corpus,
        declared_signatures=corpus_signatures,
        watched=_watched_targets(),
    )


# -- replay fidelity, isolation, and outcome accounting ----------------------


def test_every_emitted_case_is_replayed_with_matching_signature_and_distinct_metadata(
    corpus: list[older.OlderCase],
    corpus_signatures: list[str],
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    assert len(replay_bundle.observations) == len(corpus)
    for idx, (case, sig, obs) in enumerate(
        zip(corpus, corpus_signatures, replay_bundle.observations, strict=True)
    ):
        assert obs.case_index == idx
        assert obs.tag == case.tag
        assert obs.declared_signature == sig
        assert obs.observed_signature == sig
        assert obs.unexpected_storage_calls == ()

    # Distinct hold relations sharing one signature remain distinct observations
    # with distinct concrete holds.
    hold_obs = [
        replay_bundle.by_tag["boundary:hold:under"],
        replay_bundle.by_tag["boundary:hold:at"],
        replay_bundle.by_tag["boundary:hold:over"],
    ]
    assert len({o.declared_signature for o in hold_obs}) == 1
    assert len({o.authorization_estimated_microdollars for o in hold_obs}) == 3

    # Encoding variants share signatures with their base cases yet remain distinct.
    enc_obs = [o for o in replay_bundle.observations if ":enc:" in o.tag]
    assert enc_obs
    for obs in enc_obs:
        base_tag, _sep, _kind = obs.tag.rpartition(":enc:")
        base_obs = replay_bundle.by_tag[base_tag]
        assert obs.declared_signature == base_obs.declared_signature
        assert obs.case_index != base_obs.case_index


def _observed_settles(
    corpus: list[older.OlderCase], replay_bundle: older_replay.ReplayBundle,
) -> list[tuple[older.OlderCase, older_replay.CaseObservation]]:
    """The first settles that production counted, each with what it came to."""
    return [(case, obs) for case, obs in zip(corpus, replay_bundle.observations, strict=True)
            if case.tag.startswith("observed:") and case.kind == "settle" and not case.again]


def test_every_observed_shape_is_settled_or_refunded(replay_bundle: older_replay.ReplayBundle) -> None:
    """A shape that production counted runs with an authorization that fits it
    (older._authorization_that_fits), so that its answer holds what it charges."""
    observed = [obs for obs in replay_bundle.observations if obs.tag.startswith("observed:")]
    assert len(observed) > 1_000 and not [obs.tag for obs in observed if obs.outcome_kind == "http_refusal"]


def test_every_observed_additional_cost_is_charged(
    corpus: list[older.OlderCase], replay_bundle: older_replay.ReplayBundle,
) -> None:
    """Whole, and beside what the same settle comes to without it. Audio at a
    quote is charged that alone, and is refused without it."""
    costly = [(case, obs, cost) for case, obs in _observed_settles(corpus, replay_bundle)
              if (cost := case.body.get("additional_cost_microdollars") or 0)]
    without = older_replay.replay_cases([
        dataclasses.replace(case, body={**case.body, "additional_cost_microdollars": 0}) for case, _, _ in costly])
    for (case, obs, cost), other in zip(costly, without.observations, strict=True):
        quoted = obs.route_word in ("audio.speech", "audio.transcriptions")
        assert other.outcome_kind == ("http_refusal" if quoted else "finalized_settle"), case.tag
        assert obs.charge_microdollars == cost + (0 if quoted else other.charge_microdollars or 0), case.tag
    assert {"audio.speech", "audio.transcriptions", "images", "messages", "videos"} < {
        obs.route_word for _, obs, _ in costly}


def _charge_by_tokens(case: older.OlderCase, input_rate: int, output_rate: int) -> int:
    """What a settle's tokens cost: each kind is rounded by itself, and a charge
    is a microdollar at least."""
    reported = GatewaySettleRequest.model_validate(case.body)
    return max(1, sum((tokens * rate + 500_000) // 1_000_000 for tokens, rate in (
        (reported.input_count, input_rate), (reported.output_count, output_rate))))


def test_every_observed_media_token_is_charged(
    corpus: list[older.OlderCase], replay_bundle: older_replay.ReplayBundle,
) -> None:
    metered = [(case, obs) for case, obs in _observed_settles(corpus, replay_bundle)
               if case.authorization_requirement.pricing_fixture in (
                   "speech_tokens", "transcription_tokens", "video_token_guard", "image_tokens")
               and not case.body.get("additional_cost_microdollars")]
    for case, obs in metered:
        endpoint = MODEL_ENDPOINTS[older_replay.primary_endpoint_id(case.authorization_requirement)]
        assert obs.charge_microdollars == _charge_by_tokens(
            case, endpoint.prompt_price_microdollars_per_million_tokens,
            endpoint.completion_price_microdollars_per_million_tokens), case.tag
    assert {obs.route_word for _, obs in metered} == {"audio.speech", "audio.transcriptions", "images", "videos"}


def _is_quoted(quote: Callable[[int], int], most: int, cost: int) -> bool:
    """Whether some length up to `most` is quoted at `cost`. A quote only rises."""
    lengths = range(1, most + 1)
    at = bisect.bisect_left(lengths, cost, key=quote)
    return at < len(lengths) and quote(lengths[at]) == cost


def test_every_observed_image_and_audio_quote_is_one_that_its_model_has(corpus: list[older.OlderCase]) -> None:
    seen: set[tuple[str, bool]] = set()
    for case in corpus:
        route, cost = case.body.get("route_type"), case.body.get("additional_cost_microdollars") or 0
        if not case.tag.startswith("observed:") or route not in ("images", "audio.speech", "audio.transcriptions"):
            continue
        endpoint = MODEL_ENDPOINTS[older_replay.primary_endpoint_id(case.authorization_requirement)]
        model, held = endpoint.model_id, case.authorization_requirement.additional_cost_reservation_microdollars or 0
        assert case.kind == "refund" or held == cost, case.tag
        if route == "images":
            assert model in IMAGE_MODEL_ID_SET, case.tag
            prices = FIXED_IMAGE_PRICES_MICRODOLLARS.get(model, {}).values()
            assert not cost or cost in map(customer_fixed_price_microdollars, prices), case.tag
        elif route == "audio.speech":
            speech = SPEECH_MODELS[model]
            assert not cost or _is_quoted(speech.quote, speech.max_characters, cost), case.tag
        else:
            recording = TRANSCRIPTION_MODELS[model]
            assert not cost or _is_quoted(
                lambda seconds, of=recording: of.quote(seconds * 1_000), recording.max_duration_seconds, cost), case.tag
        # By its tokens, or at its price: never both, and never neither.
        by_tokens = endpoint.completion_price_microdollars_per_million_tokens > 0
        assert case.kind == "refund" or by_tokens is (cost == 0), case.tag
        seen.add((route, cost > 0))
    assert seen == set(itertools.product(("images", "audio.speech", "audio.transcriptions"), (True, False)))


def test_every_observed_video_is_one_that_its_provider_makes(corpus: list[older.OlderCase]) -> None:
    models = json.loads((Path(video_billing.__file__).parent / "data/video_discovery.json").read_text())["models"]
    seen: set[tuple[bool, str, bool]] = set()
    for case in corpus:
        body = case.body
        if not case.tag.startswith("observed:") or body.get("route_type") != "videos" or case.kind == "refund":
            continue
        endpoint = MODEL_ENDPOINTS[older_replay.primary_endpoint_id(case.authorization_requirement)]
        model, seconds, sound = models[endpoint.model_id], body["video_duration_seconds"], body["video_generate_audio"]
        lengths, forms = model["parameters"]["duration"], model["parameters"].get("resolution", {})
        if "values" in lengths:
            assert seconds in lengths["values"], case.tag
        else:
            assert lengths["min"] <= seconds <= lengths["max"], case.tag
        assert body["video_resolution"] in forms.get("values", [forms.get("default", "720p")]), case.tag
        shape = model["parameters"].get("aspect_ratio")
        assert body["video_aspect_ratio"] in (shape["values"] if shape else ["source"]), case.tag
        assert model["legacy"]["trustedrouter"]["audio_mode"] in ("configurable", "always" if sound else "none"), case.tag
        cost = body.get("additional_cost_microdollars") or 0
        assert (endpoint.completion_price_microdollars_per_million_tokens > 0) is (cost == 0), case.tag
        if cost:
            assert cost in {
                int(round(float(example["cost_usd"]) * 1_000_000 * seconds / example["duration"]))
                for example in model["examples"][endpoint.provider]
                if (example["resolution"], example["generate_audio"]) == (body["video_resolution"], sound)
                and seconds in (example["duration"], *example.get("priced_durations", ()))
            }, case.tag
        seen.add((cost > 0, shape_counts.size(seconds), sound))
    assert len(seen) == 6


def test_an_observed_retry_is_answered_with_what_its_first_settle_came_to(
    corpus: list[older.OlderCase], replay_bundle: older_replay.ReplayBundle,
) -> None:
    again = [case for case in corpus if case.tag.startswith("observed:") and case.kind == "settle" and case.again]
    firsts = older_replay.replay_cases([dataclasses.replace(case, again=False) for case in again]).observations
    for case, first in zip(again, firsts, strict=True):
        retry = replay_bundle.by_tag[case.tag]
        reported = GatewaySettleRequest.model_validate(case.body)
        assert (first.outcome_kind, retry.outcome_kind) == ("finalized_settle", "already_finalized"), case.tag
        assert (retry.charge_microdollars, retry.selected_model_id, retry.selected_provider) == (
            first.charge_microdollars, first.selected_model_id, first.selected_provider), case.tag
        assert (retry.response_input_tokens, retry.response_output_tokens) == (
            reported.input_count, reported.output_count), case.tag
    assert {obs.route_word for obs in firsts} >= {"chat.completions", "messages", "videos"}


def test_observed_audio_is_charged_the_prices_of_its_admission(
    corpus: list[older.OlderCase], replay_bundle: older_replay.ReplayBundle, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As production freezes them for audio that is billed by its tokens."""
    metered = [(case, obs) for case, obs in _observed_settles(corpus, replay_bundle)
               if case.authorization_requirement.pricing_fixture in ("speech_tokens", "transcription_tokens")]
    built = {case.tag: older_replay.build_fixture(case, 0) for case, _ in metered}
    assert {(obs.route_word, built[case.tag].authorization.stage_d_reason) for case, obs in metered} == {
        ("audio.speech", stage_d.SPEECH_SNAPSHOT_REASON), ("audio.transcriptions", stage_d.TRANSCRIPTION_SNAPSHOT_REASON)}
    for case, _ in metered:
        name = older_replay.primary_endpoint_id(case.authorization_requirement)
        monkeypatch.setitem(MODEL_ENDPOINTS, name, dataclasses.replace(
            MODEL_ENDPOINTS[name], prompt_price_microdollars_per_million_tokens=90_002_000,
            completion_price_microdollars_per_million_tokens=91_002_000))
    cases = [case for case, _ in metered]
    later = older_replay.replay_cases(cases, fixture_builder=lambda case, _index: built[case.tag])
    assert [obs.charge_microdollars for obs in later.observations] == [obs.charge_microdollars for _, obs in metered]
    # A hold made at the new prices is charged those: each kind of token at its
    # own, rounded by itself. Together, or exchanged, they come to 45,342.
    uneven = [dataclasses.replace(case, body={
        **case.body, "actual_input_tokens": 250, "actual_output_tokens": 251}) for case in cases]
    anew = [obs.charge_microdollars for obs in older_replay.replay_cases(uneven).observations]
    assert anew == [_charge_by_tokens(case, 90_002_000, 91_002_000) for case in uneven] == [22_501 + 22_842] * len(metered)


@pytest.mark.parametrize(("route", "body", "fixture"), [
    ("audio.transcriptions", {"actual_input_tokens": 250, "actual_output_tokens": 0}, "transcription_tokens"),
    ("audio.transcriptions", {"input_tokens": 250}, "transcription_tokens"),
    ("audio.speech", {"output_tokens": 250}, "speech_tokens"),
    ("audio.speech", {"actual_output_tokens": 250}, "speech_tokens"),
    ("audio.speech", {"actual_input_tokens": 0, "output_tokens": None}, "speech_character_quote"),
    ("audio.transcriptions", {}, "transcription_audio_quote"),
    ("videos", {"output_tokens": 250}, "video_token_guard"),
    ("videos", {"actual_input_tokens": 250}, "video_fixed_price"),
    # What was counted goes before the estimate, also when it is nothing.
    ("videos", {"actual_output_tokens": 0, "output_tokens": 250}, "video_fixed_price"),
    ("audio.speech", {"actual_output_tokens": 0, "output_tokens": 250}, "speech_character_quote"),
    ("audio.transcriptions", {"actual_input_tokens": 0, "input_tokens": 250}, "transcription_audio_quote"),
])
def test_tokens_are_seen_in_whichever_field_reports_them(route: str, body: dict[str, Any], fixture: str) -> None:
    assert older._authorization_that_fits(route, body).pricing_fixture == fixture


def test_schema_refused_cases_fail_before_reaching_handler() -> None:
    first = older.generate_refused_cases()
    second = older.generate_refused_cases()
    assert first == second
    results = older_replay.validate_refused_before_handler(first)
    assert len(results) == len(first) == 25
    by_tag = {tag: (loc, err_type) for tag, loc, err_type in results}
    assert by_tag == _PINNED_REFUSED_CASE_REASONS
    for refused_case in first:
        _loc, expected_error_type = _PINNED_REFUSED_CASE_REASONS[refused_case.tag]
        assert refused_case.reason.strip()
        assert refused_case.reason.startswith(f"{expected_error_type}:"), (
            refused_case.tag,
            expected_error_type,
            refused_case.reason,
        )


def test_replay_isolation_outcome_classes_and_consistency(
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        replay_bundle.observations[0].charge_microdollars = 999  # type: ignore[misc]

    assert sys.monitoring.get_tool(replay_bundle.tool_id_used) is None
    for _rel, fn, _lines in _watched_targets():
        assert sys.monitoring.get_local_events(
            replay_bundle.tool_id_used, older_replay.resolve_function_code(fn)
        ) == 0

    assert {obs.outcome_kind for obs in replay_bundle.observations} == {
        "finalized_settle", "finalized_refund", "already_finalized",
        "leased_handoff", "http_refusal",
    }

    again_obs = replay_bundle.by_tag["word:again:1"]
    assert (
        again_obs.outcome_kind, again_obs.response_settled, again_obs.response_already_settled,
        again_obs.response_disposition, again_obs.response_finalization_outcome,
        again_obs.charge_microdollars, again_obs.response_generation_id,
    ) == ("already_finalized", True, True, "already_finalized", "settled", 100, f"gen-prior-{again_obs.case_index}")
    assert (
        again_obs.response_input_tokens, again_obs.response_output_tokens,
        again_obs.response_reasoning_tokens, again_obs.response_cache_read_input_tokens,
    ) == (120, 45, 7, 30)
    assert not again_obs.finalization_attempted and again_obs.finalization is None

    refund_obs = replay_bundle.by_tag["word:kind:refund"]
    assert refund_obs.outcome_kind == "finalized_refund" and refund_obs.charge_microdollars == 0
    assert refund_obs.finalization is not None and refund_obs.finalization.generation is None
    assert refund_obs.finalization.refund_benchmark is not None

    prio_unavail = replay_bundle.by_tag["named:priority:fail_unavailable"]
    assert (
        prio_unavail.outcome_kind,
        prio_unavail.charge_microdollars,
        prio_unavail.response_cost,
        prio_unavail.exception_type,
        prio_unavail.exception_message,
    ) == ("finalized_settle", 2_111, 0.002111, None, None)
    assert prio_unavail.finalization_attempted and prio_unavail.finalization is not None

    prio_ok = replay_bundle.by_tag["named:priority:ok"]
    assert prio_ok.finalization is not None
    prio_repair = json.loads(prio_ok.finalization.intent_settle_body_json)
    assert (
        prio_repair["authorization_id"], prio_repair["actual_input_tokens"],
        prio_repair["actual_output_tokens"], prio_repair["service_tier"], prio_repair["route_type"],
    ) == (prio_ok.authorization_id, 1_000, 500, "priority", "chat.completions")

    # Deterministic generation id literal pin and distinctness across distinct authorizations.
    base_obs = replay_bundle.by_tag["baseline"]
    assert base_obs.authorization_id == "gwa-corpus-000000"
    assert base_obs.response_generation_id == "gen-5c8d81e11c75533da312e37f6c99d699"
    assert base_obs.finalization is not None and base_obs.finalization.generation is not None
    assert base_obs.finalization.generation.id == "gen-5c8d81e11c75533da312e37f6c99d699"
    fresh_settles = [o for o in replay_bundle.observations if o.outcome_kind == "finalized_settle"]
    assert len({o.authorization_id for o in fresh_settles}) == len(fresh_settles)
    gen_ids = [o.response_generation_id for o in fresh_settles]
    assert all(isinstance(gid, str) and gid.startswith("gen-") for gid in gen_ids)
    assert len(set(gen_ids)) == len(fresh_settles)

    # Hand-computed literal dollar amount witness: 8,440 microdollars = $0.00844.
    assert prio_ok.charge_microdollars == 8_440 and type(prio_ok.response_cost) is float and prio_ok.response_cost == 0.00844

    # Refund benchmarks share a workspace (and two share identical benchmark inputs) yet carry distinct uuid4 ids.
    bench_pairs = [
        (
            o.tag,
            o.finalization.refund_benchmark.id
            if o.finalization is not None and o.finalization.refund_benchmark is not None
            else o.leased_handoff.refund_benchmark.id,
        )
        for o in replay_bundle.observations
        if (o.finalization is not None and o.finalization.refund_benchmark is not None)
        or (o.leased_handoff is not None and o.leased_handoff.refund_benchmark is not None)
    ]
    non_observed_bench_tags = {tag for tag, _ in bench_pairs if not tag.startswith("observed:")}
    assert non_observed_bench_tags == {
        "word:kind:refund",
        "named:refund:benchmark",
        "named:refund:benchmark_repeat",
        "named:refund:funding_402_benchmark",
        "named:leased:refund",
        "named:mixed_funding:byok_fallback_refund",
        "named:user_model:refund_503",
        "named:user_model:refund_caller_disconnect",
        "named:user_model:refund_timeout_no_status",
    }
    observed_bench_tags = {tag for tag, _ in bench_pairs if tag.startswith("observed:")}
    expected_observed_refund_tags = {
        o.tag
        for o in replay_bundle.observations
        if o.tag.startswith("observed:") and o.outcome_kind == "finalized_refund"
    }
    assert observed_bench_tags == expected_observed_refund_tags
    assert len(observed_bench_tags) >= 17
    assert all(older_replay.is_bench_uuid4(bid) for _, bid in bench_pairs)
    assert len({bid for _, bid in bench_pairs}) == 9 + len(observed_bench_tags)


def _usage_type_value(value: Any, *, require_enum: bool, tag: str) -> str:
    if require_enum:
        assert isinstance(value, storage_models.UsageType), (tag, type(value), value)
        text = value.value
    else:
        assert type(value) is str, (tag, type(value), value)
        text = value
    assert text in {"Credits", "BYOK"}, (tag, text)
    return text


def _validated_wire_str(field_name: str, value: Any) -> str | None:
    if value is None:
        return None
    validated = GatewaySettleRequest.model_validate(
        {"authorization_id": older.AUTH_ID, field_name: value}
    )
    raw = getattr(validated, field_name)
    return raw if isinstance(raw, str) and raw else None


def _validated_wire_int(field_name: str, value: Any) -> int | None:
    if value is None:
        return None
    validated = GatewaySettleRequest.model_validate(
        {"authorization_id": older.AUTH_ID, field_name: value}
    )
    raw = getattr(validated, field_name)
    return raw if type(raw) is int else None


def _expected_is_synthetic_refund(case: older.OlderCase) -> bool:
    if case.authorization_requirement.synthetic:
        return True
    if _validated_wire_str("app", case.body.get("app")) == "TrustedRouter Synthetic":
        return True
    metadata = case.body.get("metadata")
    if not isinstance(metadata, dict):
        return False
    return str(metadata.get("trustedrouter_synthetic")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _expected_selected_usage_type(
    case: older.OlderCase,
    obs: older_replay.CaseObservation,
) -> str:
    req = case.authorization_requirement
    if req.user_provided_model:
        return "Credits"
    if req.secondary_usage_type is None:
        return req.usage_type
    sel_ep = _validated_wire_str("selected_endpoint", case.body.get("selected_endpoint")) or _validated_wire_str(
        "endpoint", case.body.get("endpoint")
    )
    if sel_ep is not None:
        secondary_eps = set(obs.authorization_candidate_endpoint_ids) - {obs.authorization_endpoint_id}
        is_secondary = sel_ep == older.OTHER_ENDPOINT or sel_ep in secondary_eps
    else:
        sel_model = _validated_wire_str("selected_model", case.body.get("selected_model")) or _validated_wire_str(
            "model", case.body.get("model")
        )
        secondary_models = set(obs.authorization_candidate_model_ids) - {obs.authorization_model_id}
        is_secondary = sel_model == older.OTHER_MODEL or sel_model in secondary_models
    return req.secondary_usage_type if is_secondary else req.usage_type


def _assert_refund_benchmark(
    bench: older_replay.BenchmarkRecord,
    *,
    case: older.OlderCase,
    obs: older_replay.CaseObservation,
    expected_usage: str,
) -> None:
    assert type(bench.total_cost_microdollars) is int and bench.total_cost_microdollars == 0, obs.tag
    assert type(bench.workspace_id) is str and bench.workspace_id == obs.authorization_workspace_id, (
        obs.tag, bench.workspace_id, obs.authorization_workspace_id,
    )
    bench_usage = _usage_type_value(bench.usage_type, require_enum=True, tag=obs.tag)
    assert bench_usage == expected_usage, (obs.tag, bench_usage, expected_usage)
    assert type(bench.model) is str and bench.model == obs.selected_model_id, (
        obs.tag, bench.model, obs.selected_model_id,
    )
    expected_status = _validated_wire_int("error_status", case.body.get("error_status")) or 502
    assert type(bench.error_status) is int and bench.error_status == expected_status, (
        obs.tag, bench.error_status, expected_status,
    )
    expected_error_type = _validated_wire_str("error_type", case.body.get("error_type")) or "provider_error"
    assert type(bench.error_type) is str and bench.error_type == expected_error_type, (
        obs.tag, bench.error_type, expected_error_type,
    )


_PINNED_USER_MODEL_PAYOUT_KEYS: tuple[str, str, str] = (
    "_trustedrouter_user_model_payout_microdollars",
    "_trustedrouter_user_model_owner_user_id",
    "_trustedrouter_user_model_id",
)
_PINNED_ABSENT_PAYOUT_KEYS: tuple[str, ...] = (
    "_trustedrouter_app_markup_payout_microdollars",
    "_trustedrouter_app_markup_owner_user_id",
    "_trustedrouter_app_markup_app_id",
    "_trustedrouter_custom_model_markup_payout_microdollars",
    "_trustedrouter_custom_model_markup_owner_user_id",
    "_trustedrouter_custom_model_markup_model_id",
    "_trustedrouter_custom_model_markup_charge_microdollars",
)


def _assert_finalization_payouts_and_repair(
    fin: older_replay.FinalizationRecord,
    *,
    req: older.AuthorizationRequirement,
    expected_workspace_id: str,
    is_refund: bool,
    tag: str,
) -> None:
    assert fin.user_model_payout_present is req.user_provided_model, (
        tag, fin.user_model_payout_present, req.user_provided_model,
    )
    assert not fin.app_markup_payout_present and not fin.custom_model_markup_payout_present, (
        tag, fin.app_markup_payout_present, fin.custom_model_markup_payout_present,
    )
    repair_body = json.loads(fin.intent_settle_body_json)
    assert type(repair_body) is dict, tag
    if fin.user_model_payout_present:
        assert (
            type(fin.user_model_payout_payer_workspace_id) is str
            and fin.user_model_payout_payer_workspace_id == expected_workspace_id
        ), (tag, fin.user_model_payout_payer_workspace_id, expected_workspace_id)
        submitted = (fin.user_model_payout_amount, fin.user_model_payout_owner, fin.user_model_payout_model)
        assert type(submitted[0]) is int and type(submitted[1]) is str and type(submitted[2]) is str, (tag, submitted)
        if is_refund:
            assert submitted[0] == 0, (tag, submitted)
        for key, expected, expected_type in zip(_PINNED_USER_MODEL_PAYOUT_KEYS, submitted, (int, str, str), strict=True):
            assert key in repair_body, (tag, key)
            actual = repair_body[key]
            assert type(actual) is expected_type and actual == expected, (tag, key, actual, expected)
    else:
        for key in _PINNED_USER_MODEL_PAYOUT_KEYS:
            assert key not in repair_body, (tag, key, repair_body.get(key))
    for key in _PINNED_ABSENT_PAYOUT_KEYS:
        assert key not in repair_body, (tag, key, repair_body.get(key))


def _assert_non_regenerable_invariants(
    cases: list[older.OlderCase],
    replay_bundle: older_replay.ReplayBundle,
) -> int:
    """Permanent invariants that cannot be absorbed by regenerating older_golden.json."""
    dollar_witnesses_ge_one = 0

    for obs in replay_bundle.observations:
        case = cases[obs.case_index]
        req = case.authorization_requirement
        if case.tag.startswith("observed:"):
            obs_digest = hashlib.sha256(obs.declared_signature.encode("utf-8")).hexdigest()[:16]
            expected_id_suffix = f"obs-{obs_digest}"
            expected_auth_id = req.authorization_id or f"gwa-corpus-{expected_id_suffix}"
        else:
            expected_id_suffix = str(obs.case_index)
            expected_auth_id = req.authorization_id or f"gwa-corpus-{obs.case_index:06d}"
        expected_workspace_id = older_replay.DEFAULT_WORKSPACE_ID
        expected_key_hash = older_replay.DEFAULT_KEY_HASH
        expected_gen_id = f"gen-{uuid.uuid5(uuid.NAMESPACE_URL, f'trustedrouter:{expected_auth_id}').hex}"
        expected_usage = _expected_selected_usage_type(case, obs)
        expected_limit_usage = "Credits" if req.user_provided_model else req.usage_type
        assert obs.authorization_id == expected_auth_id, (obs.tag, obs.authorization_id, expected_auth_id)
        assert obs.authorization_workspace_id == expected_workspace_id, (
            obs.tag, obs.authorization_workspace_id, expected_workspace_id,
        )
        assert obs.authorization_key_hash == expected_key_hash, (
            obs.tag, obs.authorization_key_hash, expected_key_hash,
        )

        if obs.outcome_kind in ("finalized_settle", "finalized_refund", "already_finalized", "leased_handoff"):
            assert (
                type(obs.response_authorization_id) is str
                and obs.response_authorization_id == obs.authorization_id
            ), (obs.tag, obs.response_authorization_id, obs.authorization_id)

        if obs.outcome_kind in ("finalized_settle", "finalized_refund") or (
            obs.outcome_kind == "already_finalized"
            and req.finalized_outcome in {"settled", "reaped_snapshot", "refunded"}
        ):
            assert obs.response_has_money_keys, obs.tag
            assert type(obs.charge_microdollars) is int and obs.charge_microdollars >= 0, (
                obs.tag, obs.charge_microdollars,
            )
            assert (
                type(obs.response_cost) is float
                and obs.response_cost == float(obs.charge_microdollars) / 1_000_000
            ), (obs.tag, obs.response_cost, obs.charge_microdollars)
            if obs.charge_microdollars >= 1_000_000 and obs.charge_microdollars % 1_000_000 != 0:
                dollar_witnesses_ge_one += 1
        elif obs.outcome_kind != "leased_handoff":
            assert not obs.response_has_money_keys, obs.tag
            assert obs.charge_microdollars is None and obs.response_cost is None, (
                obs.tag, obs.charge_microdollars, obs.response_cost,
            )

        if obs.outcome_kind in ("finalized_settle", "finalized_refund"):
            is_refund = obs.kind == "refund"
            assert not case.again, (obs.tag, obs.outcome_kind)
            assert obs.response_settled is True and obs.response_already_settled is False, (
                obs.tag, obs.response_settled, obs.response_already_settled,
            )
            assert type(obs.response_disposition) is str and obs.response_disposition == "finalized", (
                obs.tag, obs.response_disposition,
            )
            expected_outcome = "refunded" if is_refund else "settled"
            assert (
                type(obs.response_finalization_outcome) is str
                and obs.response_finalization_outcome == expected_outcome
            ), (obs.tag, obs.response_finalization_outcome, expected_outcome)
            fin = obs.finalization
            assert fin is not None, obs.tag
            assert fin.success is (not is_refund), (obs.tag, fin.success)
            assert type(obs.response_limit_usage_type) is str and obs.response_limit_usage_type == expected_limit_usage, (
                obs.tag, obs.response_limit_usage_type, expected_limit_usage,
            )
            assert type(fin.authorization_id) is str and fin.authorization_id == expected_auth_id, (
                obs.tag, fin.authorization_id, expected_auth_id,
            )
            assert type(fin.intent_authorization_id) is str and fin.intent_authorization_id == expected_auth_id, (
                obs.tag, fin.intent_authorization_id, expected_auth_id,
            )
            assert (
                type(fin.intent_selected_endpoint_id) is str
                and fin.intent_selected_endpoint_id == obs.selected_endpoint_id
            ), (obs.tag, fin.intent_selected_endpoint_id, obs.selected_endpoint_id)
            assert type(fin.intent_model_id) is str and fin.intent_model_id == obs.selected_model_id, (
                obs.tag, fin.intent_model_id, obs.selected_model_id,
            )
            fin_usage = _usage_type_value(fin.selected_usage_type, require_enum=True, tag=obs.tag)
            intent_usage = _usage_type_value(fin.intent_selected_usage_type, require_enum=False, tag=obs.tag)
            resp_usage = _usage_type_value(obs.response_usage_type, require_enum=False, tag=obs.tag)
            if is_refund:
                assert fin.generation is None and obs.response_generation_id is None, (obs.tag, obs.response_generation_id)
                refund_charges = (fin.actual_microdollars, fin.intent_actual_cost_micro, obs.charge_microdollars)
                assert all(type(c) is int and c == 0 for c in refund_charges), (obs.tag, refund_charges)
                assert fin_usage == intent_usage == resp_usage == expected_usage, (
                    obs.tag, fin_usage, intent_usage, resp_usage, expected_usage,
                )
                assert (fin.refund_benchmark is None) is _expected_is_synthetic_refund(case), obs.tag
                if fin.refund_benchmark is not None:
                    _assert_refund_benchmark(
                        fin.refund_benchmark, case=case, obs=obs, expected_usage=expected_usage,
                    )
            else:
                assert fin.generation is not None, obs.tag
                settle_charges = (
                    fin.actual_microdollars,
                    fin.intent_actual_cost_micro,
                    fin.generation.total_cost_microdollars,
                    obs.charge_microdollars,
                )
                assert all(type(c) is int for c in settle_charges), (obs.tag, settle_charges)
                assert fin.actual_microdollars == fin.intent_actual_cost_micro == fin.generation.total_cost_microdollars == obs.charge_microdollars >= 0, (
                    obs.tag, settle_charges,
                )
                gen_usage = _usage_type_value(fin.generation.usage_type, require_enum=True, tag=obs.tag)
                assert fin_usage == gen_usage == intent_usage == resp_usage == expected_usage, (
                    obs.tag, fin_usage, gen_usage, intent_usage, resp_usage, expected_usage,
                )
                assert type(fin.generation.id) is str and fin.generation.id == expected_gen_id, (
                    obs.tag, fin.generation.id, expected_gen_id,
                )
                assert type(obs.response_generation_id) is str and obs.response_generation_id == expected_gen_id, (
                    obs.tag, obs.response_generation_id, expected_gen_id,
                )
                assert type(fin.generation.workspace_id) is str and fin.generation.workspace_id == expected_workspace_id, (
                    obs.tag, fin.generation.workspace_id, expected_workspace_id,
                )
                assert type(fin.generation.key_hash) is str and fin.generation.key_hash == obs.authorization_key_hash, (
                    obs.tag, fin.generation.key_hash, obs.authorization_key_hash,
                )
                assert fin.generation.model == obs.selected_model_id, (
                    obs.tag, fin.generation.model, obs.selected_model_id,
                )
                expected_req_id = (
                    _validated_wire_str("request_id", case.body.get("request_id"))
                    or f"req-{uuid.uuid5(uuid.NAMESPACE_URL, expected_auth_id)}"
                )
                assert type(fin.generation.request_id) is str and fin.generation.request_id == expected_req_id, (
                    obs.tag, fin.generation.request_id, expected_req_id,
                )
                expected_gw_req_id = parse_gateway_request_id(
                    _validated_wire_str("gateway_request_id", case.body.get("gateway_request_id"))
                )
                assert fin.generation.gateway_request_id == expected_gw_req_id, (
                    obs.tag, fin.generation.gateway_request_id, expected_gw_req_id,
                )
                if expected_gw_req_id is not None:
                    assert type(fin.generation.gateway_request_id) is str, (
                        obs.tag, type(fin.generation.gateway_request_id),
                    )
            _assert_finalization_payouts_and_repair(
                fin, req=req, expected_workspace_id=expected_workspace_id, is_refund=is_refund, tag=obs.tag,
            )
            is_customer = req.partner_mode != "internal"
            expected_post_commit = (
                1 if (not is_refund and is_customer and expected_usage == "Credits") else 0,
                1 if (not is_refund and is_customer) else 0,
                1 if (not is_refund and req.inline_drain and req.with_background_tasks) else 0,
                1 if (not is_refund and req.inline_drain and not req.with_background_tasks) else 0,
            )
            assert obs.post_commit_counts == expected_post_commit, (
                obs.tag, obs.post_commit_counts, expected_post_commit,
            )
            expected_durable_refill_ws = (
                obs.authorization_workspace_id
                if (not is_refund and is_customer and expected_usage == "Credits" and req.service_surface == "internal")
                else None
            )
            assert fin.intent_auto_refill_workspace_id == expected_durable_refill_ws, (
                obs.tag, fin.intent_auto_refill_workspace_id, expected_durable_refill_ws,
            )
        elif obs.outcome_kind == "leased_handoff":
            assert not case.again, (obs.tag, obs.outcome_kind)
            assert obs.post_commit_counts == (0, 0, 0, 0), (obs.tag, obs.post_commit_counts)
            lh = obs.leased_handoff
            assert lh is not None, obs.tag
            assert lh.success is (obs.kind == "settle"), (
                obs.tag, lh.success, obs.kind,
            )
            assert type(lh.authorization_id) is str and lh.authorization_id == expected_auth_id, (
                obs.tag, lh.authorization_id, expected_auth_id,
            )
            assert type(lh.intent_authorization_id) is str and lh.intent_authorization_id == expected_auth_id, (
                obs.tag, lh.intent_authorization_id, expected_auth_id,
            )
            assert type(lh.intent_model_id) is str and lh.intent_model_id == obs.selected_model_id, (
                obs.tag, lh.intent_model_id, obs.selected_model_id,
            )
            lh_usage = _usage_type_value(lh.selected_usage_type, require_enum=True, tag=obs.tag)
            intent_usage = _usage_type_value(lh.intent_selected_usage_type, require_enum=False, tag=obs.tag)
            if obs.kind == "settle":
                assert lh.generation is not None and lh.refund_benchmark is None, obs.tag
                leased_charges = (lh.actual_cost, lh.intent_actual_cost_micro, lh.generation.total_cost_microdollars)
                assert all(type(c) is int for c in leased_charges), (obs.tag, leased_charges)
                assert lh.actual_cost == lh.intent_actual_cost_micro == lh.generation.total_cost_microdollars >= 0, (
                    obs.tag, leased_charges,
                )
                gen_usage = _usage_type_value(lh.generation.usage_type, require_enum=True, tag=obs.tag)
                assert lh_usage == gen_usage == intent_usage == expected_usage, (
                    obs.tag, lh_usage, gen_usage, intent_usage, expected_usage,
                )
                assert type(lh.generation.id) is str and lh.generation.id == expected_gen_id, (
                    obs.tag, lh.generation.id, expected_gen_id,
                )
                assert type(lh.generation.workspace_id) is str and lh.generation.workspace_id == expected_workspace_id, (
                    obs.tag, lh.generation.workspace_id, expected_workspace_id,
                )
                assert type(lh.generation.key_hash) is str and lh.generation.key_hash == obs.authorization_key_hash, (
                    obs.tag, lh.generation.key_hash, obs.authorization_key_hash,
                )
                assert lh.generation.model == obs.selected_model_id, (
                    obs.tag, lh.generation.model, obs.selected_model_id,
                )
                expected_req_id = (
                    _validated_wire_str("request_id", case.body.get("request_id"))
                    or f"req-{uuid.uuid5(uuid.NAMESPACE_URL, expected_auth_id)}"
                )
                assert type(lh.generation.request_id) is str and lh.generation.request_id == expected_req_id, (
                    obs.tag, lh.generation.request_id, expected_req_id,
                )
                expected_gw_req_id = parse_gateway_request_id(
                    _validated_wire_str("gateway_request_id", case.body.get("gateway_request_id"))
                )
                assert lh.generation.gateway_request_id == expected_gw_req_id, (
                    obs.tag, lh.generation.gateway_request_id, expected_gw_req_id,
                )
            else:
                assert lh.generation is None, obs.tag
                assert all(type(c) is int and c == 0 for c in (lh.actual_cost, lh.intent_actual_cost_micro)), obs.tag
                assert lh_usage == intent_usage == expected_usage, (
                    obs.tag, lh_usage, intent_usage, expected_usage,
                )
                assert (lh.refund_benchmark is None) is _expected_is_synthetic_refund(case), obs.tag
                if lh.refund_benchmark is not None:
                    _assert_refund_benchmark(
                        lh.refund_benchmark, case=case, obs=obs, expected_usage=expected_usage,
                    )
        elif obs.outcome_kind == "already_finalized":
            assert case.again, (obs.tag, obs.outcome_kind)
            assert obs.post_commit_counts == (0, 0, 0, 0), (obs.tag, obs.post_commit_counts)
            expected_replay_outcome = req.finalized_outcome or "pending"
            expected_replay_disposition = (
                "reaped_snapshot" if req.finalized_outcome == "reaped_snapshot" else "already_finalized"
            )
            expected_replay_settled = req.finalized_outcome in {"settled", "reaped_snapshot"}
            assert obs.response_already_settled is True, obs.tag
            assert obs.response_settled is expected_replay_settled, (
                obs.tag, obs.response_settled, expected_replay_settled,
            )
            assert (
                type(obs.response_disposition) is str
                and obs.response_disposition == expected_replay_disposition
            ), (obs.tag, obs.response_disposition, expected_replay_disposition)
            assert (
                type(obs.response_finalization_outcome) is str
                and obs.response_finalization_outcome == expected_replay_outcome
            ), (obs.tag, obs.response_finalization_outcome, expected_replay_outcome)
            if req.finalized_outcome in {"settled", "reaped_snapshot"}:
                expected_frozen_cost = (
                    100 if req.finalized_cost_microdollars is None else int(req.finalized_cost_microdollars)
                )
                expected_frozen_usage = req.finalized_usage_type or obs.authorization_usage_type
                expected_frozen_model = req.finalized_model_id or obs.authorization_model_id
                expected_frozen_region = req.finalized_region or older_replay.DEFAULT_REGION
                assert obs.response_generation_id == f"gen-prior-{expected_id_suffix}", (
                    obs.tag, obs.response_generation_id,
                )
                # An observed one's cost and model are what its first settle came to:
                # test_an_observed_retry_is_answered_with_what_its_first_settle_came_to.
                observed_kind = obs.tag.startswith("observed:")
                assert observed_kind or obs.charge_microdollars == expected_frozen_cost, (
                    obs.tag, obs.charge_microdollars, expected_frozen_cost,
                )
                assert (
                    _usage_type_value(obs.response_usage_type, require_enum=False, tag=obs.tag)
                    == expected_frozen_usage
                ), (obs.tag, obs.response_usage_type, expected_frozen_usage)
                assert observed_kind or obs.selected_model_id == expected_frozen_model, (
                    obs.tag, obs.selected_model_id, expected_frozen_model,
                )
                assert obs.response_region == expected_frozen_region, (
                    obs.tag, obs.response_region, expected_frozen_region,
                )
            else:
                assert obs.response_generation_id is None, (obs.tag, obs.response_generation_id)
                if req.finalized_outcome == "refunded":
                    assert obs.charge_microdollars == 0, (obs.tag, obs.charge_microdollars)
        elif obs.outcome_kind == "http_refusal":
            assert obs.post_commit_counts == (0, 0, 0, 0), (obs.tag, obs.post_commit_counts)
            assert obs.http_exception_class == "HTTPException", (obs.tag, obs.http_exception_class)
            assert type(obs.http_status) is int and type(obs.http_error_code) is int, (
                obs.tag, obs.http_status, obs.http_error_code,
            )
            assert obs.http_error_code == obs.http_status, (obs.tag, obs.http_status, obs.http_error_code)
        else:
            assert obs.post_commit_counts == (0, 0, 0, 0), (obs.tag, obs.post_commit_counts)

    return dollar_witnesses_ge_one


def test_replay_non_regenerable_charge_payout_and_error_invariants(
    corpus: list[older.OlderCase],
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    assert _assert_non_regenerable_invariants(corpus, replay_bundle) >= 1


def test_supplemental_corpus_expectations() -> None:
    """Supplemental inputs for primary literal endpoints, control-char request IDs, and leased synthetic refunds."""
    credits_req = older.DEFAULT_AUTHORIZATION_REQUIREMENT
    byok_req = older.AuthorizationRequirement(usage_type="BYOK")
    leased_req = older.AuthorizationRequirement(leased=True)
    leased_syn_req = older.AuthorizationRequirement(leased=True, synthetic=True)
    credits_ep = older_replay.DEFAULT_PRIMARY_ENDPOINT_ID
    byok_ep = older_replay.DEFAULT_PRIMARY_BYOK_ENDPOINT_ID

    cases: list[older.OlderCase] = [
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "endpoint": credits_ep, "actual_input_tokens": 100, "actual_output_tokens": 50},
            tag="supp:primary:credits:endpoint", authorization_requirement=credits_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "selected_endpoint": credits_ep, "actual_input_tokens": 100, "actual_output_tokens": 50},
            tag="supp:primary:credits:selected_endpoint", authorization_requirement=credits_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "selected_endpoint": f"  {credits_ep}  ", "actual_input_tokens": 100, "actual_output_tokens": 50},
            tag="supp:primary:credits:padded", authorization_requirement=credits_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "selected_endpoint": older.FIRST_ENDPOINT, "actual_input_tokens": 100, "actual_output_tokens": 50},
            tag="supp:primary:credits:placeholder", authorization_requirement=credits_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "endpoint": byok_ep, "actual_input_tokens": 100, "actual_output_tokens": 50},
            tag="supp:primary:byok:endpoint", authorization_requirement=byok_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "selected_endpoint": byok_ep, "actual_input_tokens": 100, "actual_output_tokens": 50},
            tag="supp:primary:byok:selected_endpoint", authorization_requirement=byok_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "selected_endpoint": f"  {byok_ep}  ", "actual_input_tokens": 100, "actual_output_tokens": 50},
            tag="supp:primary:byok:padded", authorization_requirement=byok_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "selected_endpoint": older.FIRST_ENDPOINT, "actual_input_tokens": 100, "actual_output_tokens": 50},
            tag="supp:primary:byok:placeholder", authorization_requirement=byok_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "selected_endpoint": credits_ep, "actual_input_tokens": 100, "actual_output_tokens": 50},
            tag="supp:primary:byok_mismatch", authorization_requirement=byok_req,
        ),
        *[
            older._case_from_body(
                {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "request_id": value, "actual_input_tokens": 100, "actual_output_tokens": 50},
                tag=f"supp:req_id:ctrl_{i}",
            )
            for i, value in enumerate(("\u001cabc\u001c", "\u001c", "\u001d", "\u001e", "\u001f"))
        ],
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "app": "TrustedRouter Synthetic", "error_status": 503, "error_type": "provider_error"},
            kind="refund", tag="supp:leased_syn:app", authorization_requirement=leased_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "metadata": {"trustedrouter_synthetic": "true"}, "error_status": 503, "error_type": "provider_error"},
            kind="refund", tag="supp:leased_syn:metadata", authorization_requirement=leased_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "error_status": 503, "error_type": "provider_error"},
            kind="refund", tag="supp:leased_syn:auth_tag", authorization_requirement=leased_syn_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "error_status": 503, "error_type": "provider_error"},
            kind="refund", tag="supp:leased_syn:none", authorization_requirement=leased_req,
        ),
        older._case_from_body(
            {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "request_id": older.EQUAL_REQUEST_AUTH_ID, "actual_input_tokens": 100, "actual_output_tokens": 50},
            tag="supp:req_id:standalone_eq_auth",
            authorization_requirement=older.AuthorizationRequirement(authorization_id=older.EQUAL_REQUEST_AUTH_ID),
        ),
    ]

    for case in cases[:8]:
        assert case.endpoint_relation == "first", case.tag
        assert _sig_parts(older.signature_of(case))["endpoint"] == "first", case.tag
    assert cases[2].body["selected_endpoint"] == f"  {credits_ep}  "
    assert cases[6].body["selected_endpoint"] == f"  {byok_ep}  "
    assert cases[8].endpoint_relation == "other"
    assert _sig_parts(older.signature_of(cases[8]))["endpoint"] == "other"

    bundle = older_replay.replay_cases(cases)
    _assert_non_regenerable_invariants(cases, bundle)

    for case in cases[:8]:
        obs = bundle.by_tag[case.tag]
        assert obs.outcome_kind == "finalized_settle", case.tag
        assert _sig_parts(obs.observed_signature)["endpoint"] == "first", case.tag
    assert bundle.by_tag["supp:primary:byok_mismatch"].outcome_kind == "http_refusal"
    for i, value in enumerate(("\u001cabc\u001c", "\u001c", "\u001d", "\u001e", "\u001f")):
        obs = bundle.by_tag[f"supp:req_id:ctrl_{i}"]
        assert obs.finalization is not None and obs.finalization.generation is not None
        assert obs.finalization.generation.request_id == value
    for tag, expect_none in (
        ("supp:leased_syn:app", True),
        ("supp:leased_syn:metadata", True),
        ("supp:leased_syn:auth_tag", True),
        ("supp:leased_syn:none", False),
    ):
        obs = bundle.by_tag[tag]
        assert obs.outcome_kind == "leased_handoff" and obs.leased_handoff is not None, tag
        assert (obs.leased_handoff.refund_benchmark is None) is expect_none, tag
    eq_obs = bundle.by_tag["supp:req_id:standalone_eq_auth"]
    assert eq_obs.finalization is not None and eq_obs.finalization.generation is not None
    assert eq_obs.finalization.generation.request_id == eq_obs.authorization_id == older.EQUAL_REQUEST_AUTH_ID


_PINNED_NONDETERMINISTIC_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("SettleOutboxRow", "created_at", "Wall-clock iso_now() default assigned when constructing SettleOutboxRow."),
    ("SettleOutboxRow", "next_attempt_at", "Wall-clock iso_now() default assigned when constructing SettleOutboxRow."),
    ("ProviderBenchmarkSample", "id", "Random uuid4 bench-<hex> id assigned in ProviderBenchmarkSample.from_provider_error."),
    ("ProviderBenchmarkSample", "created_at", "Wall-clock iso_now() default assigned when constructing ProviderBenchmarkSample."),
)


def _assert_golden_digest_matches(bundle: older_replay.ReplayBundle, golden: older_replay.GoldenDigest) -> None:
    actual_counts = dict(sorted(Counter(obs.outcome_kind for obs in bundle.observations).items()))
    actual_digests = tuple(obs.digest for obs in bundle.observations)
    mismatches: list[str] = []
    total_diff = abs(len(bundle.observations) - golden.count)
    for idx in range(min(len(bundle.observations), len(golden.digests))):
        obs = bundle.observations[idx]
        if obs.digest != golden.digests[idx]:
            total_diff += 1
            if len(mismatches) < 5:
                mismatches.append(f"  [{idx}] tag={obs.tag!r} outcome_kind={obs.outcome_kind!r} expected={golden.digests[idx]} actual={obs.digest}")
    if total_diff == 0 and actual_counts == golden.outcome_counts and bundle.total_digest == golden.total_digest and actual_digests == golden.digests:
        return
    details = "\n".join(mismatches) if mismatches else "  (count or summary mismatch)"
    raise AssertionError(
        f"Older-wire replay golden digest mismatch ({total_diff} differing of expected {golden.count} vs actual {len(bundle.observations)}; "
        f"total expected={golden.total_digest} actual={bundle.total_digest}):\n{details}\n"
        f"Outcome counts expected={golden.outcome_counts} actual={actual_counts}\n"
        "Regenerate tests/terminal_corpus/older_golden.json with `.venv/bin/python -m tests.terminal_corpus.generate_golden` "
        "only when the behavior change is intended."
    )


def test_a_script_that_records_answers_reads_the_catalog_of_the_suite() -> None:
    environment = {k: v for k, v in os.environ.items() if not k.upper().startswith("TR_")} | {"PYTHONPATH": "src"}
    script = ("import tests.terminal_corpus.generate_golden\n"
              "from trusted_router import refreshed_data\n"
              "print(refreshed_data.DIRECTORY == refreshed_data.FROZEN)")
    told = subprocess.run([sys.executable, "-c", script], env=environment, cwd=Path(__file__).parents[1],  # noqa: S603 - a fixed script
                          capture_output=True, text=True, check=True, timeout=HANG)
    assert told.stdout == "True\n"


def test_replay_matches_golden_digest_and_canonical_contract(replay_bundle: older_replay.ReplayBundle) -> None:
    assert older_replay.NONDETERMINISTIC_FIELDS == _PINNED_NONDETERMINISTIC_FIELDS
    for dc_name, field_name, reason in _PINNED_NONDETERMINISTIC_FIELDS:
        assert dc_name and field_name and reason.strip() and "\n" not in reason

    assert older_replay.GOLDEN_PATH.is_file() and older_replay.GOLDEN_PATH.stat().st_size < 400_000
    golden = older_replay.load_golden()
    _assert_golden_digest_matches(replay_bundle, golden)

    # Mismatch diagnostics name differing observations, outcome kind, and regeneration warning.
    corrupted = dataclasses.replace(golden, digests=("0" * older_replay.DIGEST_HEX_LEN, *golden.digests[1:]), total_digest="0" * 64)
    with pytest.raises(AssertionError) as exc_info:
        _assert_golden_digest_matches(replay_bundle, corrupted)
    msg = str(exc_info.value)
    assert replay_bundle.observations[0].tag in msg and replay_bundle.observations[0].outcome_kind in msg
    assert "only when the behavior change is intended" in msg

    # Canonical serialization distinguishes int vs float and bool vs int, and refuses
    # out-of-window timestamps (1970, 2099) and non-uuid4 benchmark ids from normalization.
    assert older_replay.digest_canonical_record({"v": 367}) != older_replay.digest_canonical_record({"v": 367.0})
    assert older_replay.digest_canonical_record({"v": 1}) != older_replay.digest_canonical_record({"v": True})
    with pytest.raises(TypeError, match="non-string HTTP header"):
        older_replay._normalize_http_headers({"Retry-After": 1})
    with pytest.raises(TypeError, match="non-string HTTP header"):
        older_replay._normalize_http_headers({1: "1"})
    assert older_replay._normalize_http_headers({"Retry-After": "1"}) == (("Retry-After", "1"),)
    with pytest.raises(ValueError, match="duplicate JSON key"):
        older_replay.canonicalize_value('{"authorization_id":"a","authorization_id":"b"}', field_name="settle_body")
    intent_int = storage_models.SettleOutboxRow(
        authorization_id="a", intent_kind="settle", settle_origin="typed", actual_cost_micro=0, settle_body='{"payout":367}',
    )
    now = dt.datetime.now(dt.UTC).replace(microsecond=0)
    win = {"window_start": now - dt.timedelta(seconds=5), "window_end": now + dt.timedelta(seconds=5)}
    assert older_replay.digest_canonical_record(older_replay.canonicalize_value(intent_int, **win)) != (
        older_replay.digest_canonical_record(older_replay.canonicalize_value(dataclasses.replace(intent_int, settle_body='{"payout":367.0}'), **win))
    )
    for bad_intent in (
        dataclasses.replace(intent_int, created_at="1970-01-01T00:00:00Z"),
        dataclasses.replace(intent_int, created_at="<nondeterministic:iso_now>"),
        dataclasses.replace(intent_int, next_attempt_at="2099-01-01T00:00:00Z"),
        dataclasses.replace(intent_int, next_attempt_at="<nondeterministic:iso_now>"),
    ):
        with pytest.raises(ValueError, match="invalid nondeterministic SettleOutboxRow"):
            older_replay.canonicalize_value(bad_intent, **win)
    valid_bench_id = f"bench-{uuid.uuid4().hex}"
    for bad_bench in (
        storage_models.ProviderBenchmarkSample(
            id="ws-corpus-replay", model="m", provider="p", provider_name="P",
            status="error", usage_type=storage_models.UsageType.CREDITS, streamed=False,
        ),
        storage_models.ProviderBenchmarkSample(
            id="<nondeterministic:bench_uuid4>", model="m", provider="p", provider_name="P",
            status="error", usage_type=storage_models.UsageType.CREDITS, streamed=False,
        ),
        storage_models.ProviderBenchmarkSample(
            id=valid_bench_id, model="m", provider="p", provider_name="P",
            status="error", usage_type=storage_models.UsageType.CREDITS, streamed=False,
            created_at="1970-01-01T00:00:00Z",
        ),
        storage_models.ProviderBenchmarkSample(
            id=valid_bench_id, model="m", provider="p", provider_name="P",
            status="error", usage_type=storage_models.UsageType.CREDITS, streamed=False,
            created_at="<nondeterministic:iso_now>",
        ),
    ):
        with pytest.raises(ValueError, match="invalid nondeterministic ProviderBenchmarkSample"):
            older_replay.canonicalize_value(bad_bench, **win)

    # Reservation-id facts and RecordingTypedStore signature/snapshot guards.
    finalized = [o for o in replay_bundle.observations if o.outcome_kind in ("finalized_settle", "finalized_refund")]
    assert sum(1 for o in finalized if o.authorization_requirement.user_provided_model) == 2_407
    for obs in finalized:
        assert obs.finalization is not None
        res_id = obs.authorization_credit_reservation_id
        assert isinstance(res_id, str) and res_id and res_id != obs.authorization_id and obs.finalization.intent_reservation_id == res_id, obs.tag

    auth = older_replay.build_fixture(older.baseline_case(), 0).authorization
    valid_intent = storage_models.SettleOutboxRow(
        authorization_id=auth.id, intent_kind="settle", settle_origin="typed", actual_cost_micro=0,
        reservation_id=auth.credit_reservation_id, selected_endpoint_id=auth.endpoint_id,
        model_id=auth.model_id, selected_usage_type="Credits", settle_body="{}",
    )
    for bad_intent, bad_snap, extra_kw in (
        (valid_intent, copy.deepcopy(auth), {"authorization_id": auth.id}),
        (valid_intent, copy.deepcopy(auth), {"unknown_param": 1}),
        (dataclasses.replace(valid_intent, reservation_id=auth.id), copy.deepcopy(auth), {}),
        (valid_intent, None, {}),
        (valid_intent, auth, {}),
        (valid_intent, dataclasses.replace(auth, credit_reservation_id=None), {}),
    ):
        store = older_replay.RecordingTypedStore()
        store.begin_case(auth)
        with pytest.raises(older_replay.UnexpectedStorageCallError):
            store.typed_settle_one_commit_result(
                auth.id, settle_intent=bad_intent, success=True, actual_microdollars=0,
                selected_usage_type="Credits", authorization_snapshot=bad_snap, **extra_kw,
            )
        assert store.finalization is None and store.unexpected_calls


def test_replay_rejects_unexpected_storage_calls_and_exceptions(
    corpus: list[older.OlderCase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    by_tag = {case.tag: case for case in corpus}
    # Unexpected storage call is recorded and fails replay even if caught by handler.
    store = older_replay.RecordingTypedStore()
    store.begin_case(older_replay.build_fixture(older.baseline_case(), 0).authorization)
    with pytest.raises(older_replay.UnexpectedStorageCallError):
        store.get_gateway_authorization("gwa-corpus-000000")
    assert store.unexpected_calls == ["get_gateway_authorization('gwa-corpus-000000')"]

    # get_user_model(None) on an ordinary catalog authorization is unexpected.
    store.begin_case(older_replay.build_fixture(older.baseline_case(), 0).authorization)
    with pytest.raises(older_replay.UnexpectedStorageCallError):
        store.get_user_model(None)
    assert store.unexpected_calls == ["get_user_model(None)"]

    # Incompatible, unformattable, or malformed storage calls record the method
    # before formatting any argument, both directly and when swallowed by the handler.
    malformed_probes: tuple[tuple[Callable[[Any], Any], str], ...] = (
        (lambda s: s.typed_finalize_gateway_authorization("wrong", "args"), "typed_finalize_gateway_authorization"),
        (lambda s: s.typed_credit_snapshot(name="x"), "typed_credit_snapshot"),
        (lambda s: s.typed_credit_snapshot(self="x"), "typed_credit_snapshot"),
        (
            lambda s: s.typed_settle_one_commit_result(
                "gwa-corpus-000000",
                settle_intent=None,
                success=True,
                actual_microdollars=0,
                selected_usage_type="Credits",
            ),
            "typed_settle_one_commit_result(AttributeError:",
        ),
        (lambda s: s.get_user_model(), "get_user_model("),
        (lambda s: s.get_user_model(10**5000), "get_user_model(<unformattable ValueError>)"),
        (lambda s: s.design_purchases(123), "design_purchases("),
    )
    store.begin_case(older_replay.build_fixture(older.baseline_case(), 0).authorization)
    for probe, expected_prefix in malformed_probes:
        before = len(store.unexpected_calls)
        with pytest.raises(older_replay.UnexpectedStorageCallError):
            probe(store)
        assert len(store.unexpected_calls) == before + 1
        assert store.unexpected_calls[-1].startswith(expected_prefix), store.unexpected_calls[-1]
    assert store.finalization_attempts == 1

    orig_cost = gateway._endpoint_cost_microdollars
    for probe, expected_prefix in malformed_probes:
        swallowed = False

        def _swallow_bad_storage_call(
            *args: Any, _probe: Callable[[Any], Any] = probe, **kwargs: Any
        ) -> int:
            nonlocal swallowed
            try:
                _probe(storage.STORE)
            except Exception:
                swallowed = True
            return orig_cost(*args, **kwargs)

        monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", _swallow_bad_storage_call)
        with pytest.raises(AssertionError, match="unexpected storage calls") as exc_info:
            older_replay.replay_cases([older.baseline_case()])
        assert swallowed is True
        assert expected_prefix in str(exc_info.value)
        monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", orig_cost)

    # Design-job getter rejects and records unexpected job IDs.
    design_built = older_replay.build_fixture(by_tag["named:design:ok"], 1)
    store.begin_case(design_built.authorization, design_built.design_job)
    wrong_job_id = "design_" + "0" * 64
    with pytest.raises(older_replay.UnexpectedStorageCallError):
        store.design_purchases().get(wrong_job_id)
    assert store.unexpected_calls == [f"design_purchases.get({wrong_job_id!r})"]

    # Unexpected exception from inside pricing fails replay rather than being classified.
    def _boom(*_args: Any, **_kwargs: Any) -> int:
        raise ValueError("unexpected pricing failure")

    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", _boom)
    with pytest.raises(ValueError, match="unexpected pricing failure"):
        older_replay.replay_cases([older.baseline_case()])

    # Unrelated ValueError carrying the Priority error string on baseline is NOT classified
    # as expected_exception; neither is a ValueError subclass or altered message on the
    # unavailable-tariff fixture.
    def _fake_priority_err(*_args: Any, **_kwargs: Any) -> int:
        raise ValueError("OpenAI Priority processing is unavailable for openai/gpt-5.5")

    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", _fake_priority_err)
    with pytest.raises(ValueError, match="OpenAI Priority processing is unavailable"):
        older_replay.replay_cases([older.baseline_case()])

    class _PriorityValueErrorSubclass(ValueError):
        pass

    def _subclass_err(*_args: Any, **_kwargs: Any) -> int:
        raise _PriorityValueErrorSubclass(
            "OpenAI Priority processing is unavailable for openai/gpt-5.5"
        )

    prio_unavail_case = by_tag["named:priority:fail_unavailable"]
    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", _subclass_err)
    with pytest.raises(_PriorityValueErrorSubclass):
        older_replay.replay_cases([prio_unavail_case])

    def _wrong_msg_err(*_args: Any, **_kwargs: Any) -> int:
        raise ValueError("OpenAI Priority processing is unavailable for openai/gpt-5.5 (extra)")

    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", _wrong_msg_err)
    with pytest.raises(ValueError, match=r"\(extra\)"):
        older_replay.replay_cases([prio_unavail_case])
    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", orig_cost)

    # Swallowed malformed suppressed-helper calls record their binding TypeError and fail replay.
    swallowed_helper = False

    def _swallow_bad_helper_call(*args: Any, **kwargs: Any) -> int:
        nonlocal swallowed_helper
        try:
            gateway.enqueue_metadata_broadcast(None, {})  # type: ignore[misc,arg-type]
        except TypeError:
            swallowed_helper = True
        return orig_cost(*args, **kwargs)

    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", _swallow_bad_helper_call)
    with pytest.raises(AssertionError, match=r"gateway\.enqueue_metadata_broadcast\(TypeError:"):
        older_replay.replay_cases([older.baseline_case()])
    assert swallowed_helper is True
    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", orig_cost)

    # In-place mutation of Settings during a case fails replay.
    mutated_settings = older_replay.default_replay_settings()

    def _mutate_settings(*args: Any, **kwargs: Any) -> int:
        mutated_settings.fastpath_front_door_timeout_seconds = 0.001
        return orig_cost(*args, **kwargs)

    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", _mutate_settings)
    with pytest.raises(AssertionError, match="mutated settings object in place"):
        older_replay.replay_cases([older.baseline_case()], settings=mutated_settings)
    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", orig_cost)

    # Scoped Settings override restored before handler return fails when recording the call.
    scoped_settings = older_replay.default_replay_settings()
    orig_fee_min, orig_money_pair = scoped_settings.checkout_card_fee_minimum_cents, gateway.money_pair

    def _override_fee_min(*args: Any, **kwargs: Any) -> int:
        scoped_settings.checkout_card_fee_minimum_cents = orig_fee_min + 720
        return orig_cost(*args, **kwargs)

    def _restore_fee_min(*args: Any, **kwargs: Any) -> dict[str, object]:
        scoped_settings.checkout_card_fee_minimum_cents = orig_fee_min
        return orig_money_pair(*args, **kwargs)

    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", _override_fee_min)
    monkeypatch.setattr(gateway, "money_pair", _restore_fee_min)
    try:
        with pytest.raises(AssertionError, match="mutated settings object in place during call"):
            older_replay.replay_cases([older.baseline_case()], settings=scoped_settings)
    finally:
        scoped_settings.checkout_card_fee_minimum_cents = orig_fee_min
        monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", orig_cost)
        monkeypatch.setattr(gateway, "money_pair", orig_money_pair)

    # Swallowed malformed ROUTING_STATE calls record binding TypeError and fail replay.
    swallowed_routing = False

    def _swallow_bad_routing_call(*args: Any, **kwargs: Any) -> int:
        nonlocal swallowed_routing
        try:
            gateway.ROUTING_STATE.hold_provider_funding()  # type: ignore[call-arg]
        except TypeError:
            swallowed_routing = True
        return orig_cost(*args, **kwargs)

    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", _swallow_bad_routing_call)
    with pytest.raises(AssertionError, match=r"unexpected routing calls.*hold_provider_funding\(TypeError:"):
        older_replay.replay_cases([older.baseline_case()])
    assert swallowed_routing is True
    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", orig_cost)

    # Counting one arrival twice fails replay (exactly one shape observation is required).
    def _double_shape_count(*args: Any, **kwargs: Any) -> int:
        shape_counts.older_settle(
            GatewaySettleRequest.model_validate({"authorization_id": "gwa-corpus-000000"}),
            older_replay.build_fixture(older.baseline_case(), 0).authorization,
            success=True,
        )
        return orig_cost(*args, **kwargs)

    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", _double_shape_count)
    with pytest.raises(AssertionError, match=r"shape observation mismatch: count=2"):
        older_replay.replay_cases([older.baseline_case()])
    monkeypatch.setattr(gateway, "_endpoint_cost_microdollars", orig_cost)

    # Composing internal service_surface with inline_drain preserves both flags in replay settings.
    composed_case = older._case_from_body(
        {"authorization_id": older.AUTH_ID, "route_type": "chat.completions", "actual_input_tokens": 1_000, "actual_output_tokens": 500},
        tag="named:compose:internal_inline_drain",
        authorization_requirement=older.AuthorizationRequirement(service_surface="internal", inline_drain=True),
    )
    composed_bundle = older_replay.replay_cases([composed_case])
    composed_obs = composed_bundle.by_tag[composed_case.tag]
    assert composed_obs.finalization is not None
    assert composed_obs.finalization.intent_auto_refill_workspace_id == older_replay.DEFAULT_WORKSPACE_ID
    assert composed_obs.post_commit_counts == (1, 1, 0, 1)
    composed_drains = [c for c in composed_bundle.named_calls[composed_case.tag] if c["call"] == "gateway.drain_broadcast_queue"]
    assert len(composed_drains) == 1
    drain_summary = composed_drains[0]["args"]["settings"]["__settings__"]
    assert (drain_summary["service_surface"], drain_summary["broadcast_inline_drain_enabled"]) == ("internal", True)

    # Secondary funding direction is honored for implicit, explicit, and model-only default endpoints.
    luna_ep = older_replay.MODEL_ENDPOINTS[older_replay.DEFAULT_PRIMARY_ENDPOINT_ID]
    terra_ep = older_replay.MODEL_ENDPOINTS[older_replay.DEFAULT_SECONDARY_ENDPOINT_ID]
    for req, expected_pair in (
        (
            older.AuthorizationRequirement(usage_type="BYOK", secondary_usage_type="Credits"),
            (older_replay.DEFAULT_PRIMARY_BYOK_ENDPOINT_ID, older_replay.DEFAULT_SECONDARY_ENDPOINT_ID),
        ),
        (
            older.AuthorizationRequirement(
                model_id=luna_ep.model_id, provider=luna_ep.provider, usage_type="Credits", secondary_usage_type="BYOK",
            ),
            (older_replay.DEFAULT_PRIMARY_ENDPOINT_ID, older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID),
        ),
        (
            older.AuthorizationRequirement(
                model_id=luna_ep.model_id, provider=luna_ep.provider, usage_type="BYOK", secondary_usage_type="Credits",
            ),
            (older_replay.DEFAULT_PRIMARY_BYOK_ENDPOINT_ID, older_replay.DEFAULT_SECONDARY_ENDPOINT_ID),
        ),
        (
            older.AuthorizationRequirement(
                model_id=terra_ep.model_id, provider=terra_ep.provider, usage_type="Credits", secondary_usage_type="BYOK",
            ),
            (older_replay.DEFAULT_SECONDARY_ENDPOINT_ID, older_replay.DEFAULT_PRIMARY_BYOK_ENDPOINT_ID),
        ),
        (
            older.AuthorizationRequirement(
                model_id=terra_ep.model_id, provider=terra_ep.provider, usage_type="BYOK", secondary_usage_type="Credits",
            ),
            (older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID, older_replay.DEFAULT_PRIMARY_ENDPOINT_ID),
        ),
        (
            older.AuthorizationRequirement(
                model_id=luna_ep.model_id, usage_type="Credits", secondary_usage_type="BYOK",
            ),
            (older_replay.DEFAULT_PRIMARY_ENDPOINT_ID, older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID),
        ),
        (
            older.AuthorizationRequirement(
                model_id=luna_ep.model_id, usage_type="BYOK", secondary_usage_type="Credits",
            ),
            (older_replay.DEFAULT_PRIMARY_BYOK_ENDPOINT_ID, older_replay.DEFAULT_SECONDARY_ENDPOINT_ID),
        ),
        (
            older.AuthorizationRequirement(
                model_id=terra_ep.model_id, usage_type="Credits", secondary_usage_type="BYOK",
            ),
            (older_replay.DEFAULT_SECONDARY_ENDPOINT_ID, older_replay.DEFAULT_PRIMARY_BYOK_ENDPOINT_ID),
        ),
        (
            older.AuthorizationRequirement(
                model_id=terra_ep.model_id, usage_type="BYOK", secondary_usage_type="Credits",
            ),
            (older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID, older_replay.DEFAULT_PRIMARY_ENDPOINT_ID),
        ),
    ):
        ep1, ep2 = older_replay._resolve_endpoints(req)
        assert ep2 is not None and (ep1.id, ep2.id) == expected_pair, (req, ep1.id, ep2)
    single_ep1, single_ep2 = older_replay._resolve_endpoints(
        older.AuthorizationRequirement(model_id=luna_ep.model_id, usage_type="Credits")
    )
    assert single_ep1.id == older_replay.DEFAULT_PRIMARY_ENDPOINT_ID and single_ep2 is None

    for unsupported_req in (
        older.AuthorizationRequirement(model_id="anthropic/claude-haiku-4.5", secondary_usage_type="BYOK"),
        older.AuthorizationRequirement(
            model_id="anthropic/claude-haiku-4.5", provider="anthropic", secondary_usage_type="BYOK",
        ),
        older.AuthorizationRequirement(
            route_kind="design", model_id=older.DESIGN_MODEL_ID, secondary_usage_type="BYOK",
        ),
        older.AuthorizationRequirement(video_pricing_snapshot=True, secondary_usage_type="BYOK"),
    ):
        with pytest.raises(ValueError, match="secondary_usage_type"):
            older_replay._resolve_endpoints(unsupported_req)
    with pytest.raises(ValueError, match="secondary_usage_type"):
        older_replay.primary_endpoint_id(
            older.AuthorizationRequirement(user_provided_model=True, secondary_usage_type="BYOK")
        )


def test_post_commit_scheduling_helpers_preserve_refill_key_and_alert_workspace() -> None:
    from fastapi import BackgroundTasks

    from trusted_router.services.auto_refill import maybe_charge_after_settle
    from trusted_router.services.budget_alerts import maybe_send_budget_alerts

    combined = older_replay.default_replay_settings(service_surface="combined")
    internal = older_replay.default_replay_settings(service_surface="internal")

    refill_bg = BackgroundTasks()
    gateway._schedule_auto_refill("ws-refill-shared", "gwa-refill-1", combined, refill_bg)
    gateway._schedule_auto_refill("ws-refill-shared", "gwa-refill-2", combined, refill_bg)
    assert len(refill_bg.tasks) == 2
    key_1 = refill_bg.tasks[0].kwargs["idempotency_key"]
    key_2 = refill_bg.tasks[1].kwargs["idempotency_key"]
    assert refill_bg.tasks[0].func is maybe_charge_after_settle
    assert refill_bg.tasks[1].func is maybe_charge_after_settle
    assert refill_bg.tasks[0].args == ("ws-refill-shared",)
    assert refill_bg.tasks[1].args == ("ws-refill-shared",)
    assert type(key_1) is str and type(key_2) is str and key_1 != key_2
    assert refill_bg.tasks[0].kwargs["settings"] is combined

    internal_bg = BackgroundTasks()
    gateway._schedule_auto_refill("ws-refill-shared", "gwa-refill-3", internal, internal_bg)
    assert internal_bg.tasks == []

    auth = storage_models.GatewayAuthorization(
        id="gwa-followup-1",
        workspace_id="ws-followup-1",
        key_hash="kh-followup-1",
        model_id="openai/gpt-5.6-luna",
        provider="openai",
        usage_type=storage_models.UsageType.CREDITS,
        estimated_microdollars=1_000,
    )
    followup_bg = BackgroundTasks()
    gateway._schedule_successful_settle_followups(
        auth,
        settings=combined,
        background_tasks=followup_bg,
        model="openai/gpt-5.6-luna",
        provider="openai",
    )
    assert len(followup_bg.tasks) == 2
    assert followup_bg.tasks[0].func is gateway.record_successful_api_call_safely
    assert followup_bg.tasks[0].args == ("ws-followup-1",)
    assert followup_bg.tasks[0].kwargs == {"model": "openai/gpt-5.6-luna", "provider": "openai"}
    assert followup_bg.tasks[1].func is maybe_send_budget_alerts
    assert followup_bg.tasks[1].args == ()
    assert followup_bg.tasks[1].kwargs == {
        "api_key_hash": "kh-followup-1",
        "workspace_id": "ws-followup-1",
        "settings": combined,
    }


def test_replay_cleanup_restores_tool_id_and_store_when_set_local_events_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_before = storage._STORE_PROXY.target
    routing_before = gateway.ROUTING_STATE
    logger_before = gateway.logger.disabled
    older_settle_before = shape_counts.older_settle
    real_set_local_events = sys.monitoring.set_local_events
    watched = _watched_targets()
    acquired_tool_id: int | None = None
    injected = False

    def _failing_teardown_set_local_events(tool_id: int, code: Any, events: int) -> None:
        nonlocal acquired_tool_id, injected
        # set_local_events is process-wide. Coverage can also arm code while
        # replay is cleaning up; never inject into or claim another tool's ID.
        if sys.monitoring.get_tool(tool_id) != "older_corpus_replay":
            real_set_local_events(tool_id, code, events)
            return
        if events != 0:
            acquired_tool_id = tool_id
        elif not injected:
            injected = True
            raise RuntimeError("injected set_local_events teardown failure")
        real_set_local_events(tool_id, code, events)

    monkeypatch.setattr(sys.monitoring, "set_local_events", _failing_teardown_set_local_events)
    with pytest.raises(RuntimeError, match="injected set_local_events teardown failure"):
        older_replay.replay_cases([older.baseline_case()], watched=watched)

    assert injected is True
    assert acquired_tool_id is not None
    assert sys.monitoring.get_tool(acquired_tool_id) is None
    for _rel, fn, _lines in watched:
        code = older_replay.resolve_function_code(fn)
        assert sys.monitoring.get_local_events(acquired_tool_id, code) == 0, code.co_qualname

    # Re-acquiring the released tool ID must produce no unrequested line events.
    probe_events: list[tuple[str, int]] = []
    sys.monitoring.use_tool_id(acquired_tool_id, "teardown_probe")
    try:
        sys.monitoring.register_callback(
            acquired_tool_id,
            sys.monitoring.events.LINE,
            lambda c, ln: probe_events.append((c.co_qualname, ln)),
        )
        for _ in range(3):
            gateway._require_native_batch_route_binding("chat.completions", "idem-1")
    finally:
        sys.monitoring.register_callback(acquired_tool_id, sys.monitoring.events.LINE, None)
        sys.monitoring.free_tool_id(acquired_tool_id)
    assert probe_events == []
    assert storage._STORE_PROXY.target is store_before
    assert gateway.ROUTING_STATE is routing_before
    assert gateway.logger.disabled is logger_before
    assert shape_counts.older_settle is older_settle_before

    # Double failure before both initial clear and retry on the same code object:
    # never release the contaminated ID, fail loudly naming the residual mask,
    # restore store/patches, and leave no reusable contaminated ID.
    contaminated_id: int | None = None
    target_code: Any = None
    failures_on_target = 0

    def _double_failing_set_local_events(tool_id: int, code: Any, events: int) -> None:
        nonlocal contaminated_id, target_code, failures_on_target
        if sys.monitoring.get_tool(tool_id) != "older_corpus_replay":
            real_set_local_events(tool_id, code, events)
            return
        if events != 0:
            contaminated_id = tool_id
        else:
            if target_code is None:
                target_code = code
            if code is target_code and failures_on_target < 2:
                failures_on_target += 1
                raise RuntimeError(f"injected double failure #{failures_on_target}")
        real_set_local_events(tool_id, code, events)

    monkeypatch.setattr(sys.monitoring, "set_local_events", _double_failing_set_local_events)
    try:
        with pytest.raises(RuntimeError, match="residual local event masks") as exc_info:
            older_replay.replay_cases([older.baseline_case()], watched=watched)
        assert failures_on_target == 2
        assert contaminated_id is not None and target_code is not None
        residual = sys.monitoring.get_local_events(contaminated_id, target_code)
        assert residual == sys.monitoring.events.LINE
        assert str(residual) in str(exc_info.value)
        assert target_code.co_qualname in str(exc_info.value)
        assert sys.monitoring.get_tool(contaminated_id) == "older_corpus_replay"
        assert storage._STORE_PROXY.target is store_before
        assert gateway.ROUTING_STATE is routing_before
        assert gateway.logger.disabled is logger_before
        assert shape_counts.older_settle is older_settle_before
        # A later replay cannot reuse the contaminated ID and runs cleanly on a fresh ID.
        monkeypatch.setattr(sys.monitoring, "set_local_events", real_set_local_events)
        fresh = older_replay.replay_cases([older.baseline_case()], watched=watched)
        assert fresh.tool_id_used != contaminated_id
        assert sys.monitoring.get_tool(fresh.tool_id_used) is None
    finally:
        monkeypatch.setattr(sys.monitoring, "set_local_events", real_set_local_events)
        if contaminated_id is not None:
            if target_code is not None:
                real_set_local_events(contaminated_id, target_code, 0)
            if sys.monitoring.get_tool(contaminated_id) is not None:
                sys.monitoring.free_tool_id(contaminated_id)


def test_replay_releases_monitoring_without_disturbing_other_tools() -> None:
    # Find a free monitoring tool ID to simulate another active recorder.
    other_id = next(
        tid for tid in (5, 4, 3, 2, 0) if sys.monitoring.get_tool(tid) is None
    )
    store_before = storage._STORE_PROXY.target
    routing_before = gateway.ROUTING_STATE
    logger_before = gateway.logger.disabled
    settles_before = shape_counts.SETTLES.pending()
    sys.monitoring.use_tool_id(other_id, "other_active_tool")
    try:
        bundle = older_replay.replay_cases([older.baseline_case()])
        assert bundle.tool_id_used != other_id
        assert sys.monitoring.get_tool(bundle.tool_id_used) is None
        assert sys.monitoring.get_tool(other_id) == "other_active_tool"
    finally:
        sys.monitoring.free_tool_id(other_id)

    assert storage._STORE_PROXY.target is store_before
    assert gateway.ROUTING_STATE is routing_before
    assert gateway.logger.disabled is logger_before
    assert shape_counts.SETTLES.pending() == settles_before


def test_ignored_settlement_ticket_matches_ticket_free_companion_outcome(
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    base_obs = replay_bundle.by_tag["baseline"]
    ticket_obs = replay_bundle.by_tag["word:extra:settlement_ticket"]
    assert ticket_obs.outcome_kind == base_obs.outcome_kind == "finalized_settle"
    assert ticket_obs.charge_microdollars == base_obs.charge_microdollars == 0
    assert ticket_obs.selected_endpoint_id == base_obs.selected_endpoint_id
    assert ticket_obs.selected_model_id == base_obs.selected_model_id
    assert ticket_obs.selected_provider == base_obs.selected_provider
    assert ticket_obs.routing_observations == base_obs.routing_observations == ()
    assert base_obs.finalization is not None and base_obs.finalization.generation is not None
    assert ticket_obs.finalization is not None and ticket_obs.finalization.generation is not None
    assert dataclasses.replace(
        ticket_obs.finalization.generation, id="same", request_id="same"
    ) == dataclasses.replace(base_obs.finalization.generation, id="same", request_id="same")


# -- decision inventory, source checks, and AST fingerprints -----------------

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _strip_leading_docstring(stmts: list[ast.stmt]) -> list[ast.stmt]:
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        return stmts[1:]
    return stmts


def _normalized_ast_fingerprint(node: ast.AST) -> str:
    """Hash an AST excluding locations, comments, formatting, and docstrings."""
    cloned = copy.deepcopy(node)
    if isinstance(cloned, (ast.FunctionDef, ast.AsyncFunctionDef)):
        cloned.body = _strip_leading_docstring(cloned.body)
    dump = ast.dump(cloned, include_attributes=False)
    return hashlib.sha256(dump.encode("utf-8")).hexdigest()[:16]


def _normalized_stmts_fingerprint(stmts: list[ast.stmt]) -> str:
    dump = "\n".join(ast.dump(stmt, include_attributes=False) for stmt in stmts)
    return hashlib.sha256(dump.encode("utf-8")).hexdigest()[:16]


def _resolve_function_ast(
    obj: Any,
    tree_cache: dict[Path, tuple[ast.Module, list[str]]],
) -> tuple[str, str, set[int], ast.FunctionDef | ast.AsyncFunctionDef, list[str]]:
    """Resolve real function/property/classmethod to its source path, qualname, executable lines, and AST."""
    target = obj
    if isinstance(target, property):
        target = target.fget
    elif isinstance(target, (classmethod, staticmethod)):
        target = target.__func__
    unwrapped = inspect.unwrap(target)
    code = unwrapped.__code__
    src_file = inspect.getsourcefile(unwrapped)
    assert src_file is not None, obj
    src_path = Path(src_file).resolve()
    rel_path = str(src_path.relative_to(_REPO_ROOT))
    if src_path not in tree_cache:
        source_text = src_path.read_text(encoding="utf-8")
        tree_cache[src_path] = (ast.parse(source_text), source_text.splitlines())
    tree, src_lines = tree_cache[src_path]
    exec_lines = {ln for _, _, ln in code.co_lines() if ln is not None}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            candidate_lines = {node.lineno, *(dec.lineno for dec in node.decorator_list)}
            if code.co_firstlineno in candidate_lines and node.name == code.co_name:
                return rel_path, code.co_qualname, exec_lines, node, src_lines
    raise AssertionError(f"could not locate AST for {rel_path}::{code.co_qualname}")


_GW = "src/trusted_router/routes/internal/gateway.py"
_SD = "src/trusted_router/stage_d.py"
_AC = "src/trusted_router/authorize_candidates.py"
_OST = "src/trusted_router/openai_service_tiers.py"
_VB = "src/trusted_router/video_billing.py"
_PB = "src/trusted_router/partner_billing.py"
_CMB = "src/trusted_router/custom_model_billing.py"
_SOA = "src/trusted_router/services/settle_outbox_apply.py"
_SCH = "src/trusted_router/schemas.py"
_SM = "src/trusted_router/storage_models.py"

_PINNED_FUNCTION_FINGERPRINTS: tuple[tuple[str, Any, str, str, str], ...] = (
    ("schemas.input_count", GatewaySettleRequest.input_count, _SCH, "GatewaySettleRequest.input_count", "fca5b7bffa596ac0"),
    ("schemas.output_count", GatewaySettleRequest.output_count, _SCH, "GatewaySettleRequest.output_count", "001817c32416002d"),
    ("schemas.cache_read_count", GatewaySettleRequest.cache_read_count, _SCH, "GatewaySettleRequest.cache_read_count", "26b101c06f85055a"),
    ("schemas.cache_creation_count", GatewaySettleRequest.cache_creation_count, _SCH, "GatewaySettleRequest.cache_creation_count", "8fea192830e13862"),
    ("schemas.cache_creation_1h_count", GatewaySettleRequest.cache_creation_1h_count, _SCH, "GatewaySettleRequest.cache_creation_1h_count", "5acb2f5512860f23"),
    ("schemas.selected_model_id", GatewaySettleRequest.selected_model_id, _SCH, "GatewaySettleRequest.selected_model_id", "04b2403027cb1101"),
    ("schemas.selected_endpoint_id", GatewaySettleRequest.selected_endpoint_id, _SCH, "GatewaySettleRequest.selected_endpoint_id", "e49f1f3f7d669ed5"),
    ("settle_outbox_apply.normalized_prompt_accounting", settle_outbox_apply.normalized_prompt_accounting, _SOA, "normalized_prompt_accounting", "d675b988bbd06482"),
    ("gateway._select_authorized_endpoint", gateway._select_authorized_endpoint, _GW, "_select_authorized_endpoint", "7e7ab80b91f0384f"),
    ("gateway._authorized_endpoint_missing_here", gateway._authorized_endpoint_missing_here, _GW, "_authorized_endpoint_missing_here", "30d8c5376b4ca0ea"),
    ("gateway._authorized_user_model_pair", gateway._authorized_user_model_pair, _GW, "_authorized_user_model_pair", "9f1feb2f6b0c980d"),
    ("user_model_rules.user_model_gateway_pair", user_model_rules.user_model_gateway_pair, "src/trusted_router/user_model_rules.py", "user_model_gateway_pair", "e54d12ee052b3326"),
    # Delisted chat routes: authorization still precedes lookup; the archived
    # model is only used for its own endpoint when no live model remains.
    ("gateway._endpoint_for_id_compat", gateway._endpoint_for_id_compat, _GW, "_endpoint_for_id_compat", "bfc3d7d004066dd6"),
    ("gateway._model_for_authorized_endpoint", gateway._model_for_authorized_endpoint, _GW, "_model_for_authorized_endpoint", "50d4af90a8e47003"),
    # Held chat routes, consulted only for an endpoint already found authorized
    # and absent: a refund may use one, a settle only with its frozen prices, or
    # where its row shows that it was sold at the held row's own (was_sold_at;
    # both are held in tests/test_settle_held_chat_routes.py).
    ("gateway._held_settlement_endpoint", gateway._held_settlement_endpoint, _GW, "_held_settlement_endpoint", "3d62a3fb0242c348"),
    ("stage_d.tariffs", stage_d.tariffs, _SD, "tariffs", "1f8e4f571938f88b"),
    ("stage_d.was_sold_at", stage_d.was_sold_at, _SD, "was_sold_at", "b8f735b770e52401"),
    ("gateway._actual_service_tier_or_error", gateway._actual_service_tier_or_error, _GW, "_actual_service_tier_or_error", "d326d4337e31b884"),
    ("gateway._provider_price_tier_input_tokens", gateway._provider_price_tier_input_tokens, _GW, "_provider_price_tier_input_tokens", "168a2e85e8788cbe"),
    ("gateway._partner_billing_mode_or_error", gateway._partner_billing_mode_or_error, _GW, "_partner_billing_mode_or_error", "30b13eb09a0e9484"),
    ("gateway._native_batch_cost_or_error", gateway._native_batch_cost_or_error, _GW, "_native_batch_cost_or_error", "a9f233a3a487ad57"),
    ("gateway._require_native_batch_route_binding", gateway._require_native_batch_route_binding, _GW, "_require_native_batch_route_binding", "4efb528d4f2fd0ea"),
    ("gateway._settled_replay_response", gateway._settled_replay_response, _GW, "_settled_replay_response", "6894478d0eef3eb9"),
    ("gateway._settle_body_with_safe_attribution", gateway._settle_body_with_safe_attribution, _GW, "_settle_body_with_safe_attribution", "d59e9e08900de0f0"),
    ("gateway._settle_body_with_safe_client_context", gateway._settle_body_with_safe_client_context, _GW, "_settle_body_with_safe_client_context", "cdd361d5497a7184"),
    ("gateway._settle_repair_metadata", gateway._settle_repair_metadata, _GW, "_settle_repair_metadata", "8aa4ac1a16a1d47d"),
    # A video refused for the caller's own picture leaves no sample; no video is leased.
    ("gateway._refund_benchmark_sample_safely", gateway._refund_benchmark_sample_safely, _GW, "_refund_benchmark_sample_safely", "60efe6b6208e7a54"),
    ("catalog.effective_endpoint", catalog.effective_endpoint, "src/trusted_router/catalog.py", "effective_endpoint", "ff873214d154645c"),
    ("authorize_candidates.endpoint_cost_microdollars", authorize_candidates.endpoint_cost_microdollars, _AC, "endpoint_cost_microdollars", "0c4a78e55a92144c"),
    ("authorize_candidates.endpoint_cost_microdollars_from_document", authorize_candidates.endpoint_cost_microdollars_from_document, _AC, "endpoint_cost_microdollars_from_document", "cb1a331e28ee539f"),
    # The cache-write tariff now includes the model ID (Tencent Kimi K3.1).
    ("stage_d.endpoint_pricing_candidate", stage_d.endpoint_pricing_candidate, _SD, "endpoint_pricing_candidate", "428a1dec5293eab8"),
    ("stage_d.endpoint_cost_microdollars_from_document", stage_d.endpoint_cost_microdollars_from_document, _SD, "endpoint_cost_microdollars_from_document", "e36ddd9a1234df22"),
    ("stage_d.pricing_candidate_for_endpoint", stage_d.pricing_candidate_for_endpoint, _SD, "pricing_candidate_for_endpoint", "7413574654d58964"),
    ("stage_d.endpoint_cost_microdollars_from_candidate", stage_d.endpoint_cost_microdollars_from_candidate, _SD, "endpoint_cost_microdollars_from_candidate", "e85ad191b3dc6c97"),
    ("stage_d.billing_pricing_snapshot", stage_d.billing_pricing_snapshot, _SD, "billing_pricing_snapshot", "9bd44d78dfe7fd0c"),
    ("openai_service_tiers._customer_priority_pricing", openai_service_tiers._customer_priority_pricing, _OST, "_customer_priority_pricing", "457e64c24a71ba02"),
    ("openai_service_tiers.openai_priority_pricing", openai_service_tiers.openai_priority_pricing, _OST, "openai_priority_pricing", "1e9d4ddc58ad4749"),
    ("openai_service_tiers.openai_priority_cost_microdollars", openai_service_tiers.openai_priority_cost_microdollars, _OST, "openai_priority_cost_microdollars", "09465c62b1086de5"),
    ("video_billing.video_cost_microdollars", video_billing.video_cost_microdollars, _VB, "video_cost_microdollars", "4241d71d3de10f93"),
    ("partner_billing.partner_billing_mode", partner_billing.partner_billing_mode, _PB, "partner_billing_mode", "f5ee152e5aac2d07"),
    ("partner_billing.partner_cost_microdollars", partner_billing.partner_cost_microdollars, _PB, "partner_cost_microdollars", "6461611877542d31"),
    ("custom_model_billing.custom_model_cost_microdollars", custom_model_billing.custom_model_cost_microdollars, _CMB, "custom_model_cost_microdollars", "e228ee14d4aad4af"),
    ("custom_model_billing.owner_share_microdollars", custom_model_billing.owner_share_microdollars, _CMB, "owner_share_microdollars", "6e346f355c42af38"),
    ("money.token_cost_microdollars", money.token_cost_microdollars, "src/trusted_router/money.py", "token_cost_microdollars", "4c7064063eb8db8c"),
    ("storage_models.Generation.from_settle_body", storage_models.Generation.from_settle_body, _SM, "Generation.from_settle_body", "3223510ffac00d25"),
    ("storage_models.ProviderBenchmarkSample.from_provider_error", storage_models.ProviderBenchmarkSample.from_provider_error, _SM, "ProviderBenchmarkSample.from_provider_error", "675cba1fc6b86127"),
)

_PINNED_GATEWAY_REGION_FINGERPRINTS: tuple[tuple[str, str, str, str], ...] = (
    ("gateway.replay_tags_and_attribution", "zero_reap_pending = authorization.settled", "settle_body.pop(APP_MARKUP_APP_ID_SETTLE_FIELD, None)", "6866141a11c9320a"),
    ("gateway.selection_polyphemus_and_usage", "user_model_pair = _authorized_user_model_pair(authoriza", "price_tier_input_tokens = _provider_price_tier_input_to", "c46b9439fb127c1e"),
    ("gateway.video_and_base_pricing", "video_cost = None", "actual_cost = video_cost if video_cost is not None else", "0d00d403e9d8ca37"),
    ("gateway.caps_guards_and_surcharges", "app_markup_micro = 0", "if not zero_reap_pending and success and (selected_usage_type == UsageType.CREDITS)", "a00acdfeeddcc006"),
    ("gateway.records_payouts_benchmark_and_leased", "generation_model_id = PARASAIL_LIBERTY_2_0_MODEL_ID if ", "if authorization.fastpath_envelope is not None and _typ", "075e2a260fc50268"),
    ("gateway.routing_observation", "if success and (not held_route) and (body.route_type in ", "if success and (not held_route) and (body.route_type in ", "3b347d976349adbf"),
)

ArmKind = Literal[
    "successful_pricing",
    "successful_record",
    "refund",
    "replay",
    "leased_handoff",
    "rejection_http",
    "rejection_exception",
    "excluded",
]
ObligationKind = Literal[
    "product",
    "single",
    "named",
    "boundary",
    "word",
    "invalid_rep",
    "catalog_change",
    "excluded",
]


@dataclasses.dataclass(frozen=True)
class DecisionArm:
    """One independently reviewed decision arm resolved from its normalized AST identity."""

    decision_id: str
    rel_path: str
    func_ref: Any
    qualname: str
    ast_node_type: type[ast.AST]
    ast_expr: str
    arm_kind: ArmKind
    obligation_kind: ObligationKind
    obligation_ref: str
    parent_expr: str = ""
    expected_http_status: int | None = None
    expected_error_substring: str | None = None
    behavioral_check: Callable[[older_replay.CaseObservation], bool] | None = None
    exclusion_reason: str = ""


def _excl(
    decision_id: str, rel_path: str, func_ref: Any, qualname: str,
    ast_node_type: type[ast.AST], ast_expr: str, reason: str, *, parent_expr: str = "",
) -> DecisionArm:
    return DecisionArm(
        decision_id, rel_path, func_ref, qualname, ast_node_type, ast_expr,
        "excluded", "excluded", "excluded", parent_expr=parent_expr, exclusion_reason=reason,
    )


_SETTLE_FN = gateway._settle_gateway_authorization
_SELECT_FN = gateway._select_authorized_endpoint
_ATTR_FN = gateway._settle_body_with_safe_attribution
_CTX_FN = gateway._settle_body_with_safe_client_context
_TIER_FN = gateway._actual_service_tier_or_error
_PT_FN = gateway._provider_price_tier_input_tokens
_BENCH_FN = gateway._refund_benchmark_sample_safely
_BATCH_FN = gateway._require_native_batch_route_binding
_NPA_FN = settle_outbox_apply.normalized_prompt_accounting
_SD_CAND_FN = stage_d.endpoint_cost_microdollars_from_candidate
_AC_COST_FN = authorize_candidates.endpoint_cost_microdollars
_PRIO_FN = openai_service_tiers.openai_priority_cost_microdollars
_VID_FN = video_billing.video_cost_microdollars
_PMODE_FN = partner_billing.partner_billing_mode
_PCOST_FN = partner_billing.partner_cost_microdollars
_CM_FN = custom_model_billing.custom_model_cost_microdollars

_DECISION_INVENTORY: tuple[DecisionArm, ...] = (
    # Schema count properties
    DecisionArm("schemas.input_count.actual", _SCH, GatewaySettleRequest.input_count, "GatewaySettleRequest.input_count", ast.Return, "return self.actual_input_tokens", "successful_pricing", "product", "prompt_accounting"),
    DecisionArm("schemas.input_count.fallback", _SCH, GatewaySettleRequest.input_count, "GatewaySettleRequest.input_count", ast.Return, "return self.input_tokens or 0", "successful_pricing", "product", "prompt_accounting"),
    DecisionArm("schemas.output_count.actual", _SCH, GatewaySettleRequest.output_count, "GatewaySettleRequest.output_count", ast.Return, "return self.actual_output_tokens", "successful_pricing", "product", "polyphemus_zero_usage"),
    DecisionArm("schemas.output_count.fallback", _SCH, GatewaySettleRequest.output_count, "GatewaySettleRequest.output_count", ast.Return, "return self.output_tokens or 0", "successful_pricing", "product", "polyphemus_zero_usage"),
    DecisionArm("schemas.cache_creation_1h.unclamped", _SCH, GatewaySettleRequest.cache_creation_1h_count, "GatewaySettleRequest.cache_creation_1h_count", ast.Return, "return min(self.cache_creation_1h_input_tokens or 0, self.cache_creation_count)", "successful_pricing", "boundary", "boundary:cache_creation_1h:under", behavioral_check=lambda o: o.charge_microdollars == 2_320),
    DecisionArm("schemas.cache_creation_1h.clamped", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Call, "logger.warning('gateway.settle cache_creation_1h_input_tokens clamped to cache creation total')", "successful_pricing", "boundary", "boundary:cache_creation_1h:over"),
    # Prompt accounting arms
    DecisionArm("prompt_accounting.cache_exclusive", _SOA, _NPA_FN, "normalized_prompt_accounting", ast.Assign, "uncached_input = input_tokens", "successful_pricing", "named", "named:cache_lifetime:mixed"),
    DecisionArm("prompt_accounting.cache_inclusive_subtraction", _SOA, _NPA_FN, "normalized_prompt_accounting", ast.Assign, "uncached_input = max(", "successful_pricing", "product", "prompt_accounting"),
    DecisionArm("prompt_accounting.no_cache", _SOA, _NPA_FN, "normalized_prompt_accounting", ast.Assign, "uncached_input = total_input = input_tokens", "successful_pricing", "product", "prompt_accounting"),
    # Endpoint and model selection
    DecisionArm("selection.explicit_endpoint_unauthorized", _GW, _SELECT_FN, "_select_authorized_endpoint", ast.Return, "return None", "rejection_http", "invalid_rep", "invalid:selected_endpoint", parent_expr="if selected_endpoint_id not in authorized_endpoint_ids:", expected_http_status=400, expected_error_substring="selected endpoint was not authorized"),
    DecisionArm("selection.explicit_endpoint_authorized", _GW, _SELECT_FN, "_select_authorized_endpoint", ast.Return, "return _endpoint_for_id_compat(selected_endpoint_id)", "successful_pricing", "product", "endpoint_model_selection"),
    DecisionArm("selection.primary_model_default", _GW, _SELECT_FN, "_select_authorized_endpoint", ast.Return, "return _endpoint_for_id_compat(authorization.endpoint_id)", "successful_pricing", "product", "endpoint_model_selection"),
    DecisionArm("selection.alternative_candidate_model", _GW, _SELECT_FN, "_select_authorized_endpoint", ast.Return, "return endpoint", "successful_pricing", "product", "endpoint_model_selection"),
    DecisionArm("selection.unauthorized_model", _GW, _SELECT_FN, "_select_authorized_endpoint", ast.Return, "return None", "rejection_http", "invalid_rep", "invalid:selected_model", parent_expr="if selected_model_id not in authorized_model_ids:", expected_http_status=400, expected_error_substring="selected endpoint was not authorized"),
    DecisionArm("selection.unauthorized_400_raise", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'selected endpoint was not authorized for this gateway request'", "rejection_http", "invalid_rep", "invalid:endpoint", expected_http_status=400, expected_error_substring="selected endpoint was not authorized"),
    DecisionArm("selection.missing_in_catalog_503", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise unavailable(SETTLE_ENDPOINT_NOT_IN_THIS_CATALOG)", "rejection_http", "catalog_change", "catalog_change:missing_endpoint", parent_expr="if selected_endpoint is None and missing_here is not None:", expected_http_status=503, expected_error_substring="temporarily unavailable"),
    # Replay, tags, attribution, client context
    DecisionArm("replay.already_settled", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Return, "return _settled_replay_response(authorization)", "replay", "word", "word:again:1", parent_expr="if authorization.settled and (not zero_reap_pending):"),
    DecisionArm("tags.invalid_ignored", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.ExceptHandler, "except InvalidTags as exc:", "successful_record", "invalid_rep", "invalid:tags"),
    DecisionArm("attribution.invalid_dropped", _GW, _ATTR_FN, "_settle_body_with_safe_attribution", ast.For, "for key in attribution_keys:", "successful_record", "invalid_rep", "invalid:http_referer", parent_expr="except InvalidAttribution as exc:", behavioral_check=lambda o: o.finalization is not None and o.finalization.generation is not None and o.finalization.generation.user is None),
    DecisionArm("attribution.valid_retained", _GW, _ATTR_FN, "_settle_body_with_safe_attribution", ast.Call, "settle_body.update(attribution.body_fields())", "successful_record", "single", "single:user:p", behavioral_check=lambda o: o.finalization is not None and o.finalization.generation is not None and o.finalization.generation.user == "user-1"),
    DecisionArm("client_context.invalid_client_dropped", _GW, _CTX_FN, "_settle_body_with_safe_client_context", ast.Call, "settle_body.pop('client', None)", "successful_record", "invalid_rep", "invalid:client"),
    DecisionArm("client_context.valid_client_kept", _GW, _CTX_FN, "_settle_body_with_safe_client_context", ast.Assign, "settle_body['client'] = client_context.model_dump(exclude_none=True)", "successful_record", "single", "single:client:p"),
    DecisionArm("client_context.invalid_gateway_request_id_dropped", _GW, _CTX_FN, "_settle_body_with_safe_client_context", ast.Call, "settle_body.pop('gateway_request_id', None)", "successful_record", "invalid_rep", "invalid:gateway_request_id"),
    DecisionArm("client_context.valid_gateway_request_id_kept", _GW, _CTX_FN, "_settle_body_with_safe_client_context", ast.Assign, "settle_body['gateway_request_id'] = gateway_request_id", "successful_record", "single", "single:gateway_request_id:p"),
    # Service tier and private price-tier basis
    DecisionArm("service_tier.absent", _GW, _TIER_FN, "_actual_service_tier_or_error", ast.Return, "return None", "successful_pricing", "product", "prompt_accounting"),
    DecisionArm("service_tier.invalid_400", _GW, _TIER_FN, "_actual_service_tier_or_error", ast.Raise, "raise api_error(400, 'settlement service_tier must be the actual default or priority tier'", "rejection_http", "invalid_rep", "invalid:service_tier", expected_http_status=400, expected_error_substring="settlement service_tier must be the actual default or priority tier"),
    DecisionArm("service_tier.accepted", _GW, _TIER_FN, "_actual_service_tier_or_error", ast.Return, "return normalized", "successful_pricing", "named", "named:priority:ok"),
    DecisionArm("price_tier.private_basis_admitted", _GW, _PT_FN, "_provider_price_tier_input_tokens", ast.Return, "return reported_input_tokens", "successful_pricing", "product", "price_tier_prompt"),
    DecisionArm("price_tier.non_private_ignored", _GW, _PT_FN, "_provider_price_tier_input_tokens", ast.Return, "return None", "successful_pricing", "named", "named:tier_272k:basis_ignored_non_private"),
    DecisionArm("stage_d.private_tier_prompt_assigned", _SD, _SD_CAND_FN, "endpoint_cost_microdollars_from_candidate", ast.Assign, "tier_prompt = int(price_tier_input_tokens)", "successful_pricing", "product", "price_tier_prompt"),
    DecisionArm("stage_d.tier_selected", _SD, _SD_CAND_FN, "endpoint_cost_microdollars_from_candidate", ast.Assign, "selected_rates = tier.get('rates')", "successful_pricing", "named", "named:tier_272k:over"),
    DecisionArm("stage_d.zero_charge", _SD, _SD_CAND_FN, "endpoint_cost_microdollars_from_candidate", ast.Return, "return max(cost, 1) if positive else 0", "successful_pricing", "named", "named:cache_lifetime:zero", behavioral_check=lambda o: o.charge_microdollars == 0),
    DecisionArm("stage_d.min_charge_clamp", _SD, _SD_CAND_FN, "endpoint_cost_microdollars_from_candidate", ast.Return, "return max(cost, 1) if positive else 0", "successful_pricing", "named", "named:cache_lifetime:rounds_to_zero", behavioral_check=lambda o: o.charge_microdollars == 1),
    DecisionArm("stage_d.positive_charge", _SD, _SD_CAND_FN, "endpoint_cost_microdollars_from_candidate", ast.Return, "return max(cost, 1) if positive else 0", "successful_pricing", "named", "named:cache_lifetime:mixed", behavioral_check=lambda o: (o.charge_microdollars or 0) > 1),
    # Priority pricing
    DecisionArm("pricing.priority_dispatch", _AC, _AC_COST_FN, "endpoint_cost_microdollars", ast.Return, "return openai_priority_cost_microdollars(", "successful_pricing", "named", "named:priority:ok"),
    DecisionArm("pricing.standard_catalog_dispatch", _AC, _AC_COST_FN, "endpoint_cost_microdollars", ast.Assign, "document = endpoint_pricing_document((endpoint,))", "successful_pricing", "product", "prompt_accounting"),
    DecisionArm("priority.zero_charge", _OST, _PRIO_FN, "openai_priority_cost_microdollars", ast.Return, "return max(cost, 1) if has_positive_charge else 0", "successful_pricing", "named", "named:priority:zero_charge", behavioral_check=lambda o: o.charge_microdollars == 0),
    DecisionArm("priority.min_charge_clamp", _OST, _PRIO_FN, "openai_priority_cost_microdollars", ast.Return, "return max(cost, 1) if has_positive_charge else 0", "successful_pricing", "named", "named:priority:min_charge", behavioral_check=lambda o: o.charge_microdollars == 1),
    DecisionArm("priority.positive_charge", _OST, _PRIO_FN, "openai_priority_cost_microdollars", ast.Return, "return max(cost, 1) if has_positive_charge else 0", "successful_pricing", "named", "named:priority:ok", behavioral_check=lambda o: (o.charge_microdollars or 0) > 1),
    # Selector legacy fee replacement and hold cap
    DecisionArm("polyphemus.legacy_zero_usage_fee_swap", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "selected_endpoint = replace(selected_endpoint,", "successful_pricing", "product", "polyphemus_zero_usage"),
    DecisionArm("polyphemus.hold_cap_applied", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "actual_cost = ", "successful_pricing", "boundary", "boundary:hold_selector:over", parent_expr="if success and selected_endpoint.model_id == POLYPHEMUS_MODEL_ID:", behavioral_check=lambda o: o.charge_microdollars == o.authorization_estimated_microdollars == 4_999),
    # Video pricing and guards
    DecisionArm("video.input_guard_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Video settlement requires video output usage only'", "rejection_http", "product", "video_input_guard", expected_http_status=400, expected_error_substring="Video settlement requires video output usage only"),
    DecisionArm("video.cost_error_to_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, str(exc), ErrorType.BAD_REQUEST) from exc", "rejection_http", "product", "video_output_surcharge_fixed", expected_http_status=400, expected_error_substring="Fixed-price video must not include output token usage"),
    DecisionArm("video.token_billed_reject_400", _VB, _VID_FN, "video_cost_microdollars", ast.Raise, "raise ValueError('Token-billed video requires bounded output usage without a fixed surcharge')", "rejection_http", "product", "video_output_surcharge_token", expected_http_status=400, expected_error_substring="Token-billed video requires bounded output usage without a fixed surcharge"),
    DecisionArm("video.fixed_price_rejects_output_tokens", _VB, _VID_FN, "video_cost_microdollars", ast.Raise, "raise ValueError('Fixed-price video must not include output token usage')", "rejection_http", "product", "video_output_surcharge_fixed", expected_http_status=400, expected_error_substring="Fixed-price video must not include output token usage"),
    DecisionArm("video.fixed_price_success", _VB, _VID_FN, "video_cost_microdollars", ast.Return, "return endpoint_cost_microdollars_from_candidate(candidate, 0, output_tokens)", "successful_pricing", "product", "video_output_surcharge_fixed", behavioral_check=lambda o: o.outcome_kind == "finalized_settle" and o.authorization_endpoint_id == older_replay.VIDEO_FIXED_ENDPOINT_ID),
    DecisionArm("video.token_billed_success", _VB, _VID_FN, "video_cost_microdollars", ast.Return, "return endpoint_cost_microdollars_from_candidate(candidate, 0, output_tokens)", "successful_pricing", "product", "video_output_surcharge_token", behavioral_check=lambda o: o.outcome_kind == "finalized_settle" and o.authorization_endpoint_id == older_replay.VIDEO_METERED_ENDPOINT_ID and (o.charge_microdollars or 0) > 0),
    DecisionArm("video.token_reservation_overrun_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Video token cost exceeds the authorized reservation'", "rejection_http", "boundary", "boundary:video_reservation:over", expected_http_status=400, expected_error_substring="Video token cost exceeds the authorized reservation"),
    # User-provided custom model selection, pricing, cap, and payout
    DecisionArm("selection.user_model_accept", _GW, _SELECT_FN, "_select_authorized_endpoint", ast.Return, "return frozen_endpoint", "successful_pricing", "product", "user_model_usage"),
    DecisionArm("custom_model.cost_min_charge", _CMB, _CM_FN, "custom_model_cost_microdollars", ast.Return, "return 1", "successful_pricing", "product", "user_model_usage", behavioral_check=lambda o: o.charge_microdollars == 1),
    DecisionArm("custom_model.cost_regular", _CMB, _CM_FN, "custom_model_cost_microdollars", ast.Return, "return cost", "successful_pricing", "product", "user_model_usage"),
    DecisionArm("custom_model.hold_cap", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "actual_cost = authorization.estimated_microdollars", "successful_pricing", "product", "user_model_usage", behavioral_check=lambda o: o.charge_microdollars == o.authorization_estimated_microdollars),
    DecisionArm("custom_model.owner_payout", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "user_model_payout = UserModelPayout(", "successful_pricing", "product", "user_model_usage", behavioral_check=lambda o: o.finalization is not None and o.finalization.user_model_payout_amount is not None),
    # Partner billing modes and costs
    DecisionArm("partner.mode_top_level", _PB, _PMODE_FN, "partner_billing_mode", ast.Return, "return PartnerBillingMode.TOP_LEVEL", "successful_pricing", "word", "word:route:partner.top_level"),
    DecisionArm("partner.mode_internal", _PB, _PMODE_FN, "partner_billing_mode", ast.Return, "return PartnerBillingMode.INTERNAL", "successful_pricing", "word", "word:route:partner.internal"),
    DecisionArm("partner.mode_none", _PB, _PMODE_FN, "partner_billing_mode", ast.Return, "return None", "successful_pricing", "product", "prompt_accounting"),
    DecisionArm("partner.cost_internal_zero", _PB, _PCOST_FN, "partner_cost_microdollars", ast.Return, "return 0", "successful_pricing", "word", "word:route:partner.internal", behavioral_check=lambda o: o.charge_microdollars == 0),
    DecisionArm("partner.cost_top_level", _PB, _PCOST_FN, "partner_cost_microdollars", ast.Return, "return max(token_cost, PARASAIL_LIBERTY_2_0_MINIMUM_CHARGE_MICRODOLLARS)", "successful_pricing", "word", "word:route:partner.top_level", behavioral_check=lambda o: (o.charge_microdollars or 0) >= 1_000),
    DecisionArm("partner.internal_operator_cost", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Call, "_endpoint_cost_microdollars(", "successful_pricing", "word", "word:route:partner.internal", parent_expr="operator_cost ="),
    # Base pricing dispatch paths
    DecisionArm("pricing.snapshot_document_dispatch", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Call, "_endpoint_cost_microdollars_from_document(billing_snapshot, selected_endpoint.id,", "successful_pricing", "named", "named:fetch:ok"),
    DecisionArm("pricing.live_catalog_dispatch", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Call, "_endpoint_cost_microdollars(selected_endpoint, uncached_input, output_tokens,", "successful_pricing", "product", "prompt_accounting", parent_expr="actual_cost ="),
    # Refund path and benchmark
    DecisionArm("refund.zero_cost_reset", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "actual_cost = 0", "refund", "named", "named:refund:benchmark", parent_expr="if not success:\n    actual_cost = 0\nelif user_model_pair is not None:"),
    DecisionArm("refund.benchmark_built", _GW, _BENCH_FN, "_refund_benchmark_sample_safely", ast.Return, "return ProviderBenchmarkSample.from_provider_error(", "refund", "named", "named:refund:benchmark", behavioral_check=lambda o: o.finalization is not None and o.finalization.refund_benchmark is not None),
    # Design, fetch, transcription, speech, hosted surcharges, native batch binding
    DecisionArm("design.receipt_mismatch_409", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(409, 'Design settlement requires a matching terminal receipt'", "rejection_http", "named", "named:design:fail_additional_cost", expected_http_status=409, expected_error_substring="Design settlement requires a matching terminal receipt"),
    DecisionArm("design.receipt_match_cost", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "actual_cost = job.cost", "successful_pricing", "named", "named:design:ok"),
    DecisionArm("design.non_design_auth_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Authorization is not for a design purchase'", "rejection_http", "word", "word:route:designs", expected_http_status=400, expected_error_substring="Authorization is not for a design purchase"),
    DecisionArm("fetch.mismatch_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Fetch settlement must match its frozen request fee'", "rejection_http", "named", "named:fetch:fail_additional_cost", expected_http_status=400, expected_error_substring="Fetch settlement must match its frozen request fee"),
    DecisionArm("fetch.non_fetch_auth_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Authorization is not for Fetch'", "rejection_http", "word", "word:route:tools.fetch", expected_http_status=400, expected_error_substring="Authorization is not for Fetch"),
    DecisionArm("transcription.quote_mismatch_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Transcription settlement must match its frozen audio quote'", "rejection_http", "named", "named:transcription:additional_cost:fail", expected_http_status=400, expected_error_substring="Transcription settlement must match its frozen audio quote"),
    DecisionArm("transcription.non_token_zero_base", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "actual_cost = 0", "successful_pricing", "named", "named:transcription:additional_cost:ok", parent_expr="if not transcription_spec.token_billed:"),
    DecisionArm("transcription.non_transcription_auth_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Authorization is not for transcription'", "rejection_http", "word", "word:route:audio.transcriptions", expected_http_status=400, expected_error_substring="Authorization is not for transcription"),
    DecisionArm("speech.quote_mismatch_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Speech settlement must match its frozen character quote'", "rejection_http", "named", "named:speech:additional_cost:fail", expected_http_status=400, expected_error_substring="Speech settlement must match its frozen character quote"),
    DecisionArm("speech.non_token_zero_base", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "actual_cost = 0", "successful_pricing", "named", "named:speech:additional_cost:ok", parent_expr="if not speech_spec.token_billed:"),
    DecisionArm("speech.non_speech_auth_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Authorization is not for speech'", "rejection_http", "word", "word:route:audio.speech", expected_http_status=400, expected_error_substring="Authorization is not for speech"),
    DecisionArm("additional_cost.unsupported_route_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'additional cost settlement requires a supported hosted tool or media route'", "rejection_http", "named", "named:hosted_surcharge:unsupported_route:fail", expected_http_status=400, expected_error_substring="additional cost settlement requires a supported hosted tool or media route"),
    DecisionArm("additional_cost.over_reservation_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'additional cost exceeds the authorized reservation'", "rejection_http", "named", "named:hosted_surcharge:images:fail_over_reservation", expected_http_status=400, expected_error_substring="additional cost exceeds the authorized reservation"),
    DecisionArm("additional_cost.byok_refused_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'additional cost settlement requires a Credits route'", "rejection_http", "named", "named:hosted_surcharge:chat_web_search_planner:fail_byok", expected_http_status=400, expected_error_substring="additional cost settlement requires a Credits route"),
    DecisionArm("additional_cost.added", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.AugAssign, "actual_cost += additional_cost", "successful_pricing", "named", "named:hosted_surcharge:images:ok"),
    DecisionArm("native_batch.route_binding_400", _GW, _BATCH_FN, "_require_native_batch_route_binding", ast.Raise, "raise api_error(400, 'native Batch route must use its enclave-generated idempotency key'", "rejection_http", "word", "word:route:batch.native.chat.completions", expected_http_status=400, expected_error_substring="native Batch route must use its enclave-generated idempotency key"),
    # Hold overrun, leased handoff, routing observation
    DecisionArm("hold.catalog_overrun_logged", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Call, "logger.warning('billing.settlement_exceeded_reservation'", "successful_pricing", "boundary", "boundary:hold:over", behavioral_check=lambda o: o.charge_microdollars is not None and o.charge_microdollars > o.authorization_estimated_microdollars),
    DecisionArm("leased.handoff_early_return", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Return, "return _settle_leased_authorization(", "leased_handoff", "named", "named:timing:leased_control"),
    DecisionArm("throughput.routing_state_observe", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.BinOp, "(body.output_count - 1) / (body.elapsed_seconds - body.first_token_seconds)", "successful_record", "product", "stream_throughput_ratio", behavioral_check=lambda o: len(o.routing_observations) == 1),
    # Explicit exclusions within reviewed gateway regions and pricing helpers
    _excl("excluded.retired_settlement_409", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(409, 'Authorization belongs to a retired settlement kind'", "retired legacy settlement kinds are outside active older-wire shapes"),
    _excl("excluded.missing_model_500", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(500, 'Authorized model is no longer configured'", "corrupt catalog state (endpoint without model entry), not a valid wire input"),
    _excl("excluded.user_model_with_partner_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'User-provided models do not support partner billing'", "authorize never combines user-provided models with partner billing"),
    _excl("excluded.partner_byok_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Parasail Liberty does not support BYOK routes'", "authorize only admits Credits endpoints for partner routes"),
    _excl("excluded.ultrafast_lowered_charge", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Call, "_endpoint_cost_microdollars(lowered_endpoint, uncached_input,", "an OpenAI Ultrafast route served at a lower tier is priced by Python alone; tests/test_openai_ultrafast.py holds it", parent_expr="actual_cost ="),
    _excl("excluded.rampart_fee_charge", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "actual_cost = rampart_charge_microdollars(", "fee-bearing rampart authorizations stay on Python and are outside this corpus"),
    _excl("excluded.signed_receipt_fee_charge", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "actual_cost = signed_receipt_price_microdollars(", "signed receipt fee authorizations stay on Python and are outside this corpus"),
    _excl("excluded.custom_model_markup_charge", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "custom_model_markup_micro = custom_model_markup_microdollars(", "prompt-wrapper custom model markup overlays have dedicated marketplace tests"),
    _excl("excluded.transcription_token_billed_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Invalid transcription token settlement'", "corpus exercises quote-billed transcription; token-billed audio stays on Python"),
    _excl("excluded.speech_token_billed_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'Invalid speech token settlement'", "corpus exercises quote-billed speech; token-billed audio stays on Python"),
    _excl("excluded.user_model_additional_cost_400", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Raise, "raise api_error(400, 'User-provided models do not support additional settlement cost'", "user-provided model authorizations never reserve additional settlement cost"),
    _excl("excluded.app_markup_charge", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Assign, "proposed_app_markup_micro = app_markup_microdollars(", "app-markup payout overlays have dedicated app-billing tests"),
    _excl("excluded.cache_affinity_remember", _GW, _SETTLE_FN, "_settle_gateway_authorization", ast.Call, "ROUTING_STATE.remember(", "cache_affinity_key and cache_affinity_explicit are in shape_counts.OLDER_SKIPPED"),
    _excl("excluded.select_default_model_fallback", _GW, _SELECT_FN, "_select_authorized_endpoint", ast.Return, "return default_endpoint_for_model(model) if model is not None else None", "reached when the catalog of the settle's day has none of the authorized model's authorized endpoints (a route held or removed since), and the settle names the model alone; the corpus's catalog does not change under a request"),
    _excl("excluded.stage_d_last_tier_fallback", _SD, _SD_CAND_FN, "endpoint_cost_microdollars_from_candidate", ast.Assign, "selected_rates = tiers[-1].get('rates')", "defensive fallback only reachable on malformed snapshots without an uncapped tail tier"),
    _excl("excluded.partner_marker_mismatch_top_level", _PB, _PMODE_FN, "partner_billing_mode", ast.Raise, "raise ValueError('Parasail Liberty top-level billing markers do not match')", "partner marker mismatch guards are covered by partner_billing unit tests"),
    _excl("excluded.partner_marker_mismatch_top_idempotency", _PB, _PMODE_FN, "partner_billing_mode", ast.Raise, "raise ValueError('Parasail Liberty top-level request used an internal idempotency key')", "partner marker mismatch guards are covered by partner_billing unit tests"),
    _excl("excluded.partner_marker_mismatch_internal", _PB, _PMODE_FN, "partner_billing_mode", ast.Raise, "raise ValueError('Parasail Liberty internal billing markers do not match')", "partner marker mismatch guards are covered by partner_billing unit tests"),
    _excl("excluded.priority_unavailable_value_error", _OST, _PRIO_FN, "openai_priority_cost_microdollars", ast.Raise, "raise ValueError(f'OpenAI Priority processing is unavailable for {model_id}')", "defensive guard unreachable through settle because endpoint_cost_microdollars checks priority tariff availability first"),
)

_PINNED_CORPUS_DECISION_IDS: frozenset[str] = frozenset({
    "schemas.input_count.actual", "schemas.input_count.fallback",
    "schemas.output_count.actual", "schemas.output_count.fallback",
    "schemas.cache_creation_1h.unclamped", "schemas.cache_creation_1h.clamped",
    "prompt_accounting.cache_exclusive", "prompt_accounting.cache_inclusive_subtraction", "prompt_accounting.no_cache",
    "selection.explicit_endpoint_unauthorized", "selection.explicit_endpoint_authorized",
    "selection.primary_model_default", "selection.alternative_candidate_model",
    "selection.unauthorized_model", "selection.unauthorized_400_raise",
    "replay.already_settled", "tags.invalid_ignored",
    "attribution.invalid_dropped", "attribution.valid_retained",
    "client_context.invalid_client_dropped", "client_context.valid_client_kept",
    "client_context.invalid_gateway_request_id_dropped", "client_context.valid_gateway_request_id_kept",
    "service_tier.absent", "service_tier.invalid_400", "service_tier.accepted",
    "price_tier.private_basis_admitted", "price_tier.non_private_ignored",
    "stage_d.private_tier_prompt_assigned", "stage_d.tier_selected",
    "stage_d.zero_charge", "stage_d.min_charge_clamp", "stage_d.positive_charge",
    "pricing.priority_dispatch", "pricing.standard_catalog_dispatch",
    "priority.zero_charge", "priority.min_charge_clamp", "priority.positive_charge",
    "polyphemus.legacy_zero_usage_fee_swap", "polyphemus.hold_cap_applied",
    "video.input_guard_400", "video.cost_error_to_400", "video.token_billed_reject_400",
    "video.fixed_price_rejects_output_tokens", "video.fixed_price_success",
    "video.token_billed_success", "video.token_reservation_overrun_400",
    "selection.user_model_accept", "custom_model.cost_min_charge", "custom_model.cost_regular",
    "custom_model.hold_cap", "custom_model.owner_payout",
    "partner.mode_top_level", "partner.mode_internal", "partner.mode_none",
    "partner.cost_internal_zero", "partner.cost_top_level", "partner.internal_operator_cost",
    "pricing.snapshot_document_dispatch", "pricing.live_catalog_dispatch",
    "refund.zero_cost_reset", "refund.benchmark_built",
    "design.receipt_mismatch_409", "design.receipt_match_cost", "design.non_design_auth_400",
    "fetch.mismatch_400", "fetch.non_fetch_auth_400",
    "transcription.quote_mismatch_400", "transcription.non_token_zero_base", "transcription.non_transcription_auth_400",
    "speech.quote_mismatch_400", "speech.non_token_zero_base", "speech.non_speech_auth_400",
    "additional_cost.unsupported_route_400", "additional_cost.over_reservation_400",
    "additional_cost.byok_refused_400", "additional_cost.added",
    "native_batch.route_binding_400", "hold.catalog_overrun_logged",
    "leased.handoff_early_return", "throughput.routing_state_observe",
})
_PINNED_CATALOG_CHANGE_DECISION_IDS: frozenset[str] = frozenset({"selection.missing_in_catalog_503"})
_PINNED_EXCLUDED_DECISION_IDS: frozenset[str] = frozenset({
    "excluded.retired_settlement_409", "excluded.missing_model_500",
    "excluded.user_model_with_partner_400", "excluded.partner_byok_400",
    "excluded.ultrafast_lowered_charge",
    "excluded.rampart_fee_charge", "excluded.signed_receipt_fee_charge",
    "excluded.custom_model_markup_charge", "excluded.transcription_token_billed_400",
    "excluded.speech_token_billed_400", "excluded.user_model_additional_cost_400",
    "excluded.app_markup_charge", "excluded.cache_affinity_remember",
    "excluded.select_default_model_fallback", "excluded.stage_d_last_tier_fallback",
    "excluded.partner_marker_mismatch_top_level", "excluded.partner_marker_mismatch_top_idempotency",
    "excluded.partner_marker_mismatch_internal",
    "excluded.priority_unavailable_value_error",
})
_PINNED_DECISION_IDS: frozenset[str] = (
    _PINNED_CORPUS_DECISION_IDS
    | _PINNED_CATALOG_CHANGE_DECISION_IDS
    | _PINNED_EXCLUDED_DECISION_IDS
)

_TAG_OBLIGATION_PREFIXES: dict[str, str] = {
    "named": "named:",
    "boundary": "boundary:",
    "word": "word:",
    "invalid_rep": "invalid:",
    "single": "single:",
}


def _guard_lines_for_branch(anc: ast.AST, branch_field: str) -> tuple[str, set[int]] | None:
    """Return `(guard_kind, guard_lines)` for a guarded branch ancestor."""
    if isinstance(anc, ast.If) and branch_field in ("body", "orelse"):
        return "if", {anc.lineno, *range(anc.test.lineno, (anc.test.end_lineno or anc.test.lineno) + 1)}
    if isinstance(anc, ast.IfExp) and branch_field in ("body", "orelse"):
        return "if-expression", set(range(anc.test.lineno, (anc.test.end_lineno or anc.test.lineno) + 1))
    if isinstance(anc, (ast.For, ast.AsyncFor)) and branch_field in ("body", "orelse"):
        return "for", {anc.lineno, *range(anc.iter.lineno, (anc.iter.end_lineno or anc.iter.lineno) + 1)}
    if isinstance(anc, ast.ExceptHandler) and branch_field == "body":
        lines = {anc.lineno}
        if anc.type is not None:
            lines.update(range(anc.type.lineno, (anc.type.end_lineno or anc.type.lineno) + 1))
        return "except", lines
    return None


def _resolve_arm_location_in_func(
    arm: DecisionArm,
    rel_path: str,
    qualname: str,
    exec_lines: set[int],
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[str, str, int]:
    """Resolve `arm` inside `func_node` by explicit AST node type and reject guard-shared lines."""
    matched: list[tuple[ast.AST, list[tuple[ast.AST, str]]]] = []

    def _walk(node: ast.AST, branch_ancestors: list[tuple[ast.AST, str]]) -> None:
        if type(node) is arm.ast_node_type:
            if ast.unparse(node).splitlines()[0].startswith(arm.ast_expr) and (
                not arm.parent_expr
                or any(
                    isinstance(anc, (ast.stmt, ast.ExceptHandler))
                    and ast.unparse(anc).startswith(arm.parent_expr)
                    for anc, _ in branch_ancestors
                )
            ):
                matched.append((node, branch_ancestors))
        for field_name, field_val in ast.iter_fields(node):
            if isinstance(field_val, ast.AST):
                _walk(field_val, [*branch_ancestors, (node, field_name)])
            elif isinstance(field_val, list):
                for item in field_val:
                    if isinstance(item, ast.AST):
                        _walk(item, [*branch_ancestors, (node, field_name)])

    _walk(func_node, [])
    assert len(matched) == 1, (
        f"{arm.decision_id}: expected unique {arm.ast_node_type.__name__} AST match for "
        f"{arm.ast_expr!r} (parent={arm.parent_expr!r}) in {rel_path}::{qualname}, "
        f"got {[getattr(n, 'lineno', None) for n, _ in matched]}"
    )
    node, branch_ancestors = matched[0]
    line = getattr(node, "lineno", None)
    assert isinstance(line, int) and line in exec_lines, (
        f"{arm.decision_id}: resolved line {line} is not executable in {rel_path}::{qualname}"
    )
    for anc, branch_field in branch_ancestors:
        guard = _guard_lines_for_branch(anc, branch_field)
        if guard is not None:
            guard_kind, guard_lines = guard
            if line in (guard_lines & exec_lines):
                raise AssertionError(
                    f"{arm.decision_id}: arm at {rel_path}:{line} shares executable line {line} "
                    f"with its {guard_kind} guard in {qualname}"
                )
    return rel_path, qualname, line


def _resolve_arm_location(
    arm: DecisionArm,
    tree_cache: dict[Path, tuple[ast.Module, list[str]]],
) -> tuple[str, str, int]:
    """Resolve one reviewed decision arm to `(rel_path, qualname, executable_line)` from AST identity."""
    rel_path, qualname, exec_lines, func_node, _src_lines = _resolve_function_ast(
        arm.func_ref, tree_cache
    )
    assert rel_path == arm.rel_path, (arm.decision_id, rel_path, arm.rel_path)
    assert qualname == arm.qualname, (arm.decision_id, qualname, arm.qualname)
    return _resolve_arm_location_in_func(arm, rel_path, qualname, exec_lines, func_node)


_RESOLVED_ARMS_CACHE: dict[str, tuple[str, int]] | None = None


def _resolved_arms() -> dict[str, tuple[str, int]]:
    global _RESOLVED_ARMS_CACHE
    if _RESOLVED_ARMS_CACHE is None:
        tree_cache: dict[Path, tuple[ast.Module, list[str]]] = {}
        _RESOLVED_ARMS_CACHE = {
            arm.decision_id: (rel, ln)
            for arm in _DECISION_INVENTORY
            for rel, _qual, ln in (_resolve_arm_location(arm, tree_cache),)
        }
    return _RESOLVED_ARMS_CACHE


def _watched_targets() -> tuple[tuple[str, Any, tuple[int, ...]], ...]:
    """Derive selective tracing targets directly from the reviewed decision inventory."""
    resolved = _resolved_arms()
    by_fn: dict[int, tuple[str, Any, list[int]]] = {}
    for arm in _DECISION_INVENTORY:
        if arm.arm_kind == "excluded":
            continue
        rel_path, line = resolved[arm.decision_id]
        key = id(arm.func_ref)
        entry = by_fn.get(key)
        if entry is None:
            by_fn[key] = (rel_path, arm.func_ref, [line])
        elif line not in entry[2]:
            entry[2].append(line)
    return tuple((rel, fn, tuple(sorted(lines))) for rel, fn, lines in by_fn.values())


def _hit(
    bundle: older_replay.ReplayBundle,
    obs: older_replay.CaseObservation,
    decision_id: str,
) -> bool:
    rel_path, line = _resolved_arms()[decision_id]
    return bundle.hit(obs, rel_path, line)


def _resolve_obligation_cases(
    arm: DecisionArm,
    bundle: older_replay.ReplayBundle,
    matched_products: dict[str, dict[tuple[str, ...], older_replay.CaseObservation]] | None = None,
) -> list[older_replay.CaseObservation]:
    """Resolve `arm.obligation_ref` strictly to its declared candidate cases."""
    if arm.obligation_kind == "product":
        assert matched_products is not None and arm.obligation_ref in matched_products, (
            f"{arm.decision_id}: unknown product obligation {arm.obligation_ref!r}"
        )
        return list(matched_products[arm.obligation_ref].values())
    if arm.obligation_kind in _TAG_OBLIGATION_PREFIXES:
        prefix = _TAG_OBLIGATION_PREFIXES[arm.obligation_kind]
        assert arm.obligation_ref.startswith(prefix), (
            f"{arm.decision_id}: {arm.obligation_kind} obligation {arm.obligation_ref!r} "
            f"must start with {prefix!r}"
        )
        assert arm.obligation_ref in bundle.by_tag, (
            f"{arm.decision_id}: obligation tag {arm.obligation_ref!r} not found in replay"
        )
        return [bundle.by_tag[arm.obligation_ref]]
    if arm.obligation_kind == "catalog_change":
        assert arm.obligation_ref == "catalog_change:missing_endpoint", (
            f"{arm.decision_id}: unknown catalog_change obligation {arm.obligation_ref!r}"
        )
        return [
            bundle.by_tag["catalog_change:with_snapshot"],
            bundle.by_tag["catalog_change:without_snapshot"],
        ]
    raise AssertionError(
        f"{arm.decision_id}: cannot resolve obligation {arm.obligation_kind!r}:{arm.obligation_ref!r}"
    )


def _assert_decision_arm_witnessed(
    arm: DecisionArm,
    bundle: older_replay.ReplayBundle,
    candidates: list[older_replay.CaseObservation],
) -> list[older_replay.CaseObservation]:
    assert candidates, f"decision arm {arm.decision_id} resolved to empty obligation {arm.obligation_ref!r}"
    rel_path, line = _resolved_arms()[arm.decision_id]
    witnesses = [
        obs
        for obs in candidates
        if bundle.hit(obs, rel_path, line)
        and (arm.behavioral_check is None or arm.behavioral_check(obs))
    ]
    if arm.arm_kind in ("successful_pricing", "successful_record"):
        fresh = [
            obs
            for obs in witnesses
            if obs.outcome_kind == "finalized_settle"
            and obs.finalization is not None
            and obs.finalization.generation is not None
        ]
        assert fresh, (
            f"decision arm {arm.decision_id} has no fresh record-making witness "
            f"within obligation {arm.obligation_kind}:{arm.obligation_ref}"
        )
        return fresh
    if arm.arm_kind == "refund":
        refunds = [obs for obs in witnesses if obs.outcome_kind == "finalized_refund" and obs.charge_microdollars == 0]
        assert refunds, f"decision arm {arm.decision_id} has no finalized_refund witness within {arm.obligation_ref}"
        return refunds
    if arm.arm_kind == "replay":
        replays = [obs for obs in witnesses if obs.outcome_kind == "already_finalized" and obs.finalization is None]
        assert replays, f"decision arm {arm.decision_id} has no already_finalized witness within {arm.obligation_ref}"
        return replays
    if arm.arm_kind == "leased_handoff":
        leased = [obs for obs in witnesses if obs.outcome_kind == "leased_handoff"]
        assert leased, f"decision arm {arm.decision_id} has no leased_handoff witness within {arm.obligation_ref}"
        return leased
    if arm.arm_kind == "rejection_http":
        refused = [
            obs
            for obs in witnesses
            if obs.outcome_kind == "http_refusal"
            and obs.http_status == arm.expected_http_status
            and not obs.finalization_attempted
            and (arm.expected_error_substring is None or arm.expected_error_substring in (obs.error_message or ""))
        ]
        assert refused, (
            f"decision arm {arm.decision_id} has no {arm.expected_http_status} refusal witness "
            f"matching {arm.expected_error_substring!r} within {arm.obligation_ref}"
        )
        return refused
    if arm.arm_kind == "rejection_exception":
        exc_obs = [
            obs
            for obs in witnesses
            if obs.outcome_kind == "expected_exception"
            and not obs.finalization_attempted
            and (arm.expected_error_substring is None or arm.expected_error_substring in (obs.exception_message or ""))
        ]
        assert exc_obs, (
            f"decision arm {arm.decision_id} has no expected_exception witness "
            f"matching {arm.expected_error_substring!r} within {arm.obligation_ref}"
        )
        return exc_obs
    raise AssertionError(f"unexpected arm_kind for witness check: {arm.arm_kind!r}")


def test_decision_inventory_source_checks_and_ast_fingerprints() -> None:
    # Verify AST normalization ignores comments, formatting, and line shifts,
    # while detecting real logic changes.
    sample_a = ast.parse("def f(x):\n    '''doc'''\n    # comment\n    return x <= 10\n").body[0]
    sample_b = ast.parse("\n\n\ndef f(x):\n    '''other doc'''\n    return (\n        x <= 10\n    )\n").body[0]
    sample_c = ast.parse("def f(x):\n    return x < 10\n").body[0]
    assert _normalized_ast_fingerprint(sample_a) == _normalized_ast_fingerprint(sample_b)
    assert _normalized_ast_fingerprint(sample_a) != _normalized_ast_fingerprint(sample_c)

    # Pin exact partition of the 101 reviewed decision IDs.
    assert not (_PINNED_CORPUS_DECISION_IDS & _PINNED_CATALOG_CHANGE_DECISION_IDS)
    assert not (_PINNED_CORPUS_DECISION_IDS & _PINNED_EXCLUDED_DECISION_IDS)
    assert not (_PINNED_CATALOG_CHANGE_DECISION_IDS & _PINNED_EXCLUDED_DECISION_IDS)
    assert len(_PINNED_DECISION_IDS) == 101

    tree_cache: dict[Path, tuple[ast.Module, list[str]]] = {}

    # Pin normalized AST fingerprints of all reviewed pricing/selection/record functions.
    seen_fn_labels: set[str] = set()
    for label, fn_ref, expected_rel, expected_qualname, expected_fp in _PINNED_FUNCTION_FINGERPRINTS:
        assert label not in seen_fn_labels, label
        seen_fn_labels.add(label)
        rel_path, qualname, _exec_lines, func_node, _src_lines = _resolve_function_ast(
            fn_ref, tree_cache
        )
        assert rel_path == expected_rel, (label, rel_path, expected_rel)
        assert qualname == expected_qualname, (label, qualname, expected_qualname)
        actual_fp = _normalized_ast_fingerprint(func_node)
        assert actual_fp == expected_fp, (
            f"AST fingerprint changed for function {label} ({rel_path}::{qualname}): "
            f"expected {expected_fp}, got {actual_fp}; review _DECISION_INVENTORY"
        )
    assert len(seen_fn_labels) == 46

    # Pin normalized AST fingerprints of the reviewed decision regions in _settle_gateway_authorization.
    gw_rel, gw_qual, _gw_exec, gw_node, _gw_lines = _resolve_function_ast(
        gateway._settle_gateway_authorization, tree_cache
    )
    assert gw_rel == _GW and gw_qual == "_settle_gateway_authorization"
    unparsed_heads = [ast.unparse(stmt).splitlines()[0] for stmt in gw_node.body]
    for region_name, start_anchor, end_anchor, expected_fp in _PINNED_GATEWAY_REGION_FINGERPRINTS:
        start_matches = [i for i, h in enumerate(unparsed_heads) if h.startswith(start_anchor)]
        end_matches = [i for i, h in enumerate(unparsed_heads) if h.startswith(end_anchor)]
        assert len(start_matches) == 1 and len(end_matches) == 1, (region_name, start_matches, end_matches)
        start_i, end_i = start_matches[0], end_matches[0]
        assert start_i <= end_i, (region_name, start_i, end_i)
        actual_fp = _normalized_stmts_fingerprint(gw_node.body[start_i : end_i + 1])
        assert actual_fp == expected_fp, (
            f"AST fingerprint changed for gateway region {region_name}: "
            f"expected {expected_fp}, got {actual_fp}; review _DECISION_INVENTORY"
        )

    # Verify exact inventory membership and that every nominated decision arm
    # resolves uniquely from its AST identity to an executable line with a valid obligation.
    pinned_product_names = {name for name, _ in _PINNED_CROSSING_SPECS}
    pinned_invalid_tags = {f"invalid:{f}" for f in _PINNED_INVALID_REPRESENTATIVE_FIELDS}
    seen_ids: set[str] = set()
    for arm in _DECISION_INVENTORY:
        assert arm.decision_id not in seen_ids, arm.decision_id
        seen_ids.add(arm.decision_id)
        _resolve_arm_location(arm, tree_cache)
        if arm.arm_kind == "excluded":
            assert arm.obligation_kind == "excluded" and arm.obligation_ref == "excluded"
            assert arm.exclusion_reason.strip(), arm.decision_id
        else:
            assert arm.obligation_kind != "excluded", arm.decision_id
            if arm.obligation_kind == "product":
                assert arm.obligation_ref in pinned_product_names, (arm.decision_id, arm.obligation_ref)
            elif arm.obligation_kind == "named":
                assert arm.obligation_ref in _PINNED_NAMED_EXAMPLE_KINDS, (arm.decision_id, arm.obligation_ref)
            elif arm.obligation_kind == "invalid_rep":
                assert arm.obligation_ref in pinned_invalid_tags, (arm.decision_id, arm.obligation_ref)
            elif arm.obligation_kind in _TAG_OBLIGATION_PREFIXES:
                assert arm.obligation_ref.startswith(_TAG_OBLIGATION_PREFIXES[arm.obligation_kind]), (
                    arm.decision_id,
                    arm.obligation_ref,
                )
            elif arm.obligation_kind == "catalog_change":
                assert arm.obligation_ref == "catalog_change:missing_endpoint", (arm.decision_id, arm.obligation_ref)
            else:
                raise AssertionError((arm.decision_id, arm.obligation_kind, arm.obligation_ref))
    assert seen_ids == _PINNED_DECISION_IDS
    arms_by_id = {arm.decision_id: arm for arm in _DECISION_INVENTORY}
    with pytest.raises(AssertionError, match="expected unique Return AST match"):
        _resolve_arm_location(
            dataclasses.replace(arms_by_id["schemas.input_count.actual"], ast_expr="return nonexistent_symbol"),
            tree_cache,
        )
    with pytest.raises(AssertionError, match="expected unique Return AST match"):
        _resolve_arm_location(
            dataclasses.replace(arms_by_id["schemas.cache_creation_1h.clamped"], ast_node_type=ast.Return),
            tree_cache,
        )

    def _compile_func(src: str) -> tuple[ast.FunctionDef, set[int]]:
        mod = ast.parse(src)
        fn = mod.body[0]
        assert isinstance(fn, ast.FunctionDef)
        code = next(c for c in compile(mod, "<mem>", "exec").co_consts if isinstance(c, types.CodeType))
        return fn, {ln for _, _, ln in code.co_lines() if ln is not None}

    # Harmless layout edits (blank line, comment, rewrap, parenthesized call across lines)
    # still resolve uniquely; one-line guard+body edits fail loudly.
    paren_fn, paren_exec = _compile_func(
        "def _settle_gateway_authorization(clamped):\n"
        "    if clamped:\n"
        "        (\n"
        "            logger.warning(\n"
        "                'gateway.settle cache_creation_1h_input_tokens clamped to cache creation total'\n"
        "            )\n"
        "        )\n"
    )
    assert _resolve_arm_location_in_func(
        arms_by_id["schemas.cache_creation_1h.clamped"], _GW, "_settle_gateway_authorization", paren_exec, paren_fn
    ) == (_GW, "_settle_gateway_authorization", 4)

    oneline_in_fn, oneline_in_exec = _compile_func(
        "def input_count(self):\n"
        "    if self.actual_input_tokens is not None: return self.actual_input_tokens\n"
        "    return self.input_tokens or 0\n"
    )
    with pytest.raises(AssertionError, match=r"schemas\.input_count\.actual:.*shares executable line 2 with its if guard"):
        _resolve_arm_location_in_func(
            arms_by_id["schemas.input_count.actual"], _SCH, "GatewaySettleRequest.input_count", oneline_in_exec, oneline_in_fn
        )

    oneline_pt_fn, oneline_pt_exec = _compile_func(
        "def endpoint_cost_microdollars_from_candidate(price_tier_input_tokens, total_prompt):\n"
        "    if price_tier_input_tokens is not None and int(price_tier_input_tokens) <= total_prompt: tier_prompt = int(price_tier_input_tokens)\n"
    )
    with pytest.raises(AssertionError, match=r"stage_d\.private_tier_prompt_assigned:.*shares executable line 2 with its if guard"):
        _resolve_arm_location_in_func(
            arms_by_id["stage_d.private_tier_prompt_assigned"], _SD, "endpoint_cost_microdollars_from_candidate", oneline_pt_exec, oneline_pt_fn
        )


def _match_all_products(
    corpus: list[older.OlderCase],
    replay_bundle: older_replay.ReplayBundle,
) -> dict[str, dict[tuple[str, ...], older_replay.CaseObservation]]:
    """Structurally match every pinned crossing product to concrete emitted observations."""
    specs_by_name = dict(_PINNED_CROSSING_SPECS)
    luna = older_replay.DEFAULT_PRIMARY_ENDPOINT_ID
    terra = older_replay.DEFAULT_SECONDARY_ENDPOINT_ID
    fugu = "sakana-ai/fugu-ultra-v1.1@sakana/prepaid"
    default_hold = older_replay.DEFAULT_HOLD_MICRODOLLARS

    def has_base_fixture(
        o: older_replay.CaseObservation,
        *,
        endpoint: str | None = None,
        reservation: int = 0,
        hold: int = default_hold,
        video: bool = False,
        snap: bool = False,
    ) -> bool:
        return (
            (endpoint is None or o.authorization_endpoint_id == endpoint)
            and o.authorization_usage_type == "Credits"
            and o.authorization_estimated_microdollars == hold
            and o.authorization_additional_cost_reservation_microdollars == reservation
            and o.authorization_has_pricing_snapshot is snap
            and o.authorization_has_video_pricing_snapshot is video
        )

    def is_fugu(c: older.OlderCase, o: older_replay.CaseObservation) -> bool:
        return (
            has_base_fixture(o, endpoint=fugu)
            and o.authorization_candidate_endpoint_ids == (fugu,)
            and c.authorization_requirement.pricing_fixture == "private_price_tier_basis"
        )

    def is_luna_plain(c: older.OlderCase, o: older_replay.CaseObservation) -> bool:
        req = c.authorization_requirement
        return (
            has_base_fixture(o, endpoint=luna)
            and o.authorization_candidate_endpoint_ids == (luna, terra)
            and not req.user_provided_model
            and req.partner_mode is None
            and not req.leased
            and not req.synthetic
            and req.pricing_fixture == "positive_rate"
        )

    def is_video(
        c: older.OlderCase,
        o: older_replay.CaseObservation,
        *,
        endpoint: str,
        reservation: int,
        mode: str,
        fixture: str,
        limit: int | None = None,
    ) -> bool:
        req = c.authorization_requirement
        return (
            has_base_fixture(o, endpoint=endpoint, reservation=reservation, video=True)
            and req.video_mode == mode
            and req.pricing_fixture == fixture
            and (limit is None or req.video_output_token_limit == limit)
        )

    match_defs: dict[
        str,
        tuple[dict[str, Any], Callable[[older.OlderCase, older_replay.CaseObservation], bool]],
    ] = {
        "prompt_accounting": ({"route_type": "chat.completions"}, is_luna_plain),
        "price_tier_prompt": ({"route_type": "chat.completions"}, is_fugu),
        "price_tier_input_fallback": ({"route_type": "chat.completions"}, is_fugu),
        "price_tier_precedence": ({"route_type": "chat.completions"}, is_fugu),
        "endpoint_model_selection": ({"route_type": "chat.completions"}, is_luna_plain),
        "polyphemus_zero_usage": (
            {"route_type": shape_counts.SELECT_ROUTE},
            lambda c, o: has_base_fixture(o, endpoint="trustedrouter/polyphemus-1.0@telluvian/prepaid")
            and c.authorization_requirement.pricing_fixture == "polyphemus_selector",
        ),
        "priority_usage": (
            {"route_type": "chat.completions", "service_tier": "priority"},
            lambda c, o: has_base_fixture(o, endpoint=luna)
            and c.authorization_requirement.pricing_fixture == "openai_priority"
            and c.authorization_requirement.created_at == older_replay.DEFAULT_CREATED_AT,
        ),
        "design_usage": (
            {"route_type": older.DESIGN_ROUTE_TYPE},
            lambda c, o: has_base_fixture(o, reservation=design_billing.JUICE_V1.hold, hold=design_billing.JUICE_V1.hold)
            and o.authorization_model_id == design_billing.MODEL
            and c.authorization_requirement.design_job_status == "settle_due"
            and (c.authorization_requirement.design_prompt_tokens, c.authorization_requirement.design_completion_tokens, c.authorization_requirement.design_cost_microdollars) == (250, 250, 491_750),
        ),
        "partner_top_level_usage": (
            {"route_type": partner_billing.PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE},
            lambda c, o: has_base_fixture(o)
            and c.authorization_requirement.partner_mode == "top_level"
            and c.authorization_requirement.requested_model_id == partner_billing.PARASAIL_LIBERTY_2_0_MODEL_ID
            and not c.authorization_requirement.user_provided_model,
        ),
        "partner_internal_usage": (
            {"route_type": f"{partner_billing.PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX}worker"},
            lambda c, o: has_base_fixture(o)
            and c.authorization_requirement.partner_mode == "internal"
            and c.authorization_requirement.idempotency_key_prefix == partner_billing.PARASAIL_LIBERTY_2_0_IDEMPOTENCY_PREFIX
            and not c.authorization_requirement.user_provided_model,
        ),
        "user_model_usage": (
            {"route_type": "chat.completions"},
            lambda c, o: has_base_fixture(o, hold=500_000)
            and c.authorization_requirement.user_provided_model
            and o.authorization_model_id == older_replay.DEFAULT_USER_MODEL_ID
            and (c.authorization_requirement.user_model_prompt_price, c.authorization_requirement.user_model_completion_price) == (100_000, 2_000_000),
        ),
        "video_output_surcharge_token": (
            {"route_type": "videos"},
            lambda c, o: is_video(c, o, endpoint=older_replay.VIDEO_METERED_ENDPOINT_ID, reservation=100_000_000, mode="token", fixture="video_token_billed", limit=100_000),
        ),
        "video_output_surcharge_fixed": (
            {"route_type": "videos"},
            lambda c, o: is_video(c, o, endpoint=older_replay.VIDEO_FIXED_ENDPOINT_ID, reservation=100_000_000, mode="fixed", fixture="video_fixed_price"),
        ),
        "video_input_guard": (
            {"actual_output_tokens": 250},
            lambda c, o: is_video(c, o, endpoint=older_replay.VIDEO_METERED_ENDPOINT_ID, reservation=0, mode="token", fixture="video_token_guard", limit=100_000),
        ),
        "stream_throughput_ratio": ({"route_type": "chat.completions", "streamed": True, "usage_estimated": False}, is_luna_plain),
        "stream_throughput_guard": ({"route_type": "chat.completions", "actual_output_tokens": 250}, is_luna_plain),
    }
    assert set(match_defs) == set(specs_by_name)
    matched = {
        name: _match_product_observations(
            corpus,
            replay_bundle,
            fields=specs_by_name[name],
            companions=companions,
            fixture_pred=fixture_pred,
        )
        for name, (companions, fixture_pred) in match_defs.items()
    }
    selected_indices = {obs.case_index for m in matched.values() for obs in m.values()}
    emitted_indices = {idx for idx, c in enumerate(corpus) if c.tag.startswith("cross:")}
    assert selected_indices == emitted_indices, (
        len(selected_indices - emitted_indices),
        len(emitted_indices - selected_indices),
    )
    return matched


@pytest.fixture(scope="module")
def matched_products(
    corpus: list[older.OlderCase],
    replay_bundle: older_replay.ReplayBundle,
) -> dict[str, dict[tuple[str, ...], older_replay.CaseObservation]]:
    """Shared structural matches for all 16 pinned crossing products."""
    return _match_all_products(corpus, replay_bundle)


def test_decision_inventory_measured_witnesses(
    replay_bundle: older_replay.ReplayBundle,
    matched_products: dict[str, dict[tuple[str, ...], older_replay.CaseObservation]],
) -> None:
    resolved = _resolved_arms()
    checked_ids: set[str] = set()
    catalog_ids: set[str] = set()
    excluded_ids: set[str] = set()
    for arm in _DECISION_INVENTORY:
        if arm.arm_kind == "excluded":
            excluded_ids.add(arm.decision_id)
            continue
        assert resolved[arm.decision_id] in replay_bundle.line_bits, (
            f"{arm.decision_id}: {resolved[arm.decision_id]} is not traced by replay"
        )
        if arm.obligation_kind == "catalog_change":
            catalog_ids.add(arm.decision_id)
            continue
        candidates = _resolve_obligation_cases(arm, replay_bundle, matched_products)
        _assert_decision_arm_witnessed(arm, replay_bundle, candidates)
        checked_ids.add(arm.decision_id)
    assert checked_ids == _PINNED_CORPUS_DECISION_IDS
    assert catalog_ids == _PINNED_CATALOG_CHANGE_DECISION_IDS
    assert excluded_ids == _PINNED_EXCLUDED_DECISION_IDS
    assert checked_ids | catalog_ids | excluded_ids == _PINNED_DECISION_IDS


# -- generated corpus validity, coverage, determinism, and bounds ------------


def test_every_generated_case_validates_and_matches_settle_pattern(
    corpus: list[older.OlderCase],
    corpus_signatures: list[str],
) -> None:
    allowed = shape_counts.settle_names()
    assert corpus
    for case, sig in zip(corpus, corpus_signatures, strict=True):
        raw = json.dumps(case.body, separators=(",", ":"))
        validated = GatewaySettleRequest.model_validate_json(raw)
        assert allowed(sig), (case.tag, sig)
        assert sig == shape_counts.older_settle_signature(
            validated, case.authorization, success=case.success
        )
        parts = _sig_parts(sig)
        assert parts["kind"] == case.kind
        assert parts["again"] == ("1" if case.again else "0")
        assert parts["endpoint"] == case.endpoint_relation


def test_singles_cover_every_producible_field_class_and_differ_only_in_one_field(
    corpus_signatures: list[str],
) -> None:
    expected_producible = _expected_producible_classes()
    counted_fields = tuple(expected_producible)
    baseline_fields = "-" * len(counted_fields)

    covered: set[tuple[str, str]] = set()
    for sig in corpus_signatures:
        parts = _sig_parts(sig)
        if parts["kind"] != "settle" or parts["again"] != "0" or parts["extra"] != "0":
            continue
        fields = parts["fields"]
        diffs = [
            (index, fields[index])
            for index in range(len(counted_fields))
            if fields[index] != baseline_fields[index]
        ]
        if len(diffs) > 1:
            continue
        if not diffs:
            for field_name in counted_fields:
                covered.add((field_name, "-"))
        else:
            index, cls = diffs[0]
            covered.add((counted_fields[index], cls))

    expected_singles = {
        (field_name, cls)
        for field_name, classes in expected_producible.items()
        for cls in classes
    }
    missing = expected_singles - covered
    assert not missing, f"missing {len(missing)} single-field cases, first: {next(iter(missing))}"


_EXCLUDED_SUCCESSFUL_PAIRS: frozenset[tuple[str, str, str, str]] = frozenset(
    {
        ("route_type", "-", "additional_cost_microdollars", "1"),
        ("route_type", "-", "additional_cost_microdollars", "s"),
        ("route_type", "-", "additional_cost_microdollars", "m"),
        ("route_type", "-", "additional_cost_microdollars", "l"),
        ("route_type", "n", "additional_cost_microdollars", "1"),
        ("route_type", "n", "additional_cost_microdollars", "s"),
        ("route_type", "n", "additional_cost_microdollars", "m"),
        ("route_type", "n", "additional_cost_microdollars", "l"),
    }
)


def test_pairwise_cases_cover_every_pair_of_producible_field_classes(
    corpus_signatures: list[str],
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    expected_producible = _expected_producible_classes()
    counted_fields = tuple(expected_producible)
    n_fields = len(counted_fields)

    # Independently enumerate every producible pair (field_a, class_x, field_b, class_y).
    all_pairs: set[tuple[str, str, str, str]] = set()
    for a in range(n_fields):
        fa = counted_fields[a]
        for b in range(a + 1, n_fields):
            fb = counted_fields[b]
            for cls_a in expected_producible[fa]:
                for cls_b in expected_producible[fb]:
                    all_pairs.add((fa, cls_a, fb, cls_b))
    assert len(all_pairs) == 12_737
    assert len(_EXCLUDED_SUCCESSFUL_PAIRS) == 8
    assert _EXCLUDED_SUCCESSFUL_PAIRS <= all_pairs

    seen_any: set[tuple[int, str, int, str]] = set()
    seen_ok: set[tuple[int, str, int, str]] = set()
    seen_exclusion_refusals: set[tuple[str, str, str, str]] = set()

    route_idx = older.FIELD_INDEX["route_type"]
    cost_idx = older.FIELD_INDEX["additional_cost_microdollars"]

    assert len(corpus_signatures) == len(replay_bundle.observations)
    for obs in replay_bundle.observations:
        vec = obs.fields_vector
        assert len(vec) == n_fields
        is_fresh_success = (
            obs.outcome_kind == "finalized_settle"
            and obs.finalization is not None
            and obs.finalization.generation is not None
        )
        # Check exact 400 refusal on the 8 impossible (route_type in {-, n}, positive cost) pairs.
        excl_key = ("route_type", vec[route_idx], "additional_cost_microdollars", vec[cost_idx])
        if (
            excl_key in _EXCLUDED_SUCCESSFUL_PAIRS
            and obs.outcome_kind == "http_refusal"
            and obs.http_status == 400
            and obs.error_type == "bad_request"
            and not obs.finalization_attempted
            and "additional cost settlement requires a supported hosted tool or media route"
            in (obs.error_message or "")
        ):
            seen_exclusion_refusals.add(excl_key)

        for a in range(n_fields):
            va = vec[a]
            for b in range(a + 1, n_fields):
                pair_idx = (a, va, b, vec[b])
                seen_any.add(pair_idx)
                if is_fresh_success:
                    seen_ok.add(pair_idx)

    named_any = {(counted_fields[a], ca, counted_fields[b], cb) for a, ca, b, cb in seen_any}
    named_ok = {(counted_fields[a], ca, counted_fields[b], cb) for a, ca, b, cb in seen_ok}

    assert named_any == all_pairs, (
        f"missing {len(all_pairs - named_any)} emitted pairs, first: {next(iter(all_pairs - named_any))}"
    )
    assert len(named_ok) == 12_729
    assert all_pairs - named_ok == _EXCLUDED_SUCCESSFUL_PAIRS
    assert seen_exclusion_refusals == _EXCLUDED_SUCCESSFUL_PAIRS

    # Literal charge witnesses for output billing when cache reads are present
    # and for mixed cached usage with positive uncached input, cache read, cache
    # write, and output (Terra <= 272k tier: prompt 2,110,000/M, output
    # 12,660,000/M, cached read 211,000/M, 1h cache write 4,220,000/M).
    #
    # pair:5:zero_surcharge_ok (Terra, inclusive):
    #   input=25,000, output=25,000, cache_read=25,000, cache_creation=25,000 (all 1h)
    #   25,000 reads exhaust the prompt, leaving zero writes and zero uncached.
    #   output:     25,000 * 12,660,000 / 1,000,000 = 316,500
    #   cache_read: 25,000 *    211,000 / 1,000,000 =   5,275
    #   total = 316,500 + 5,275 = 321,775 microdollars.
    p5 = replay_bundle.by_tag["pair:5:zero_surcharge_ok"]
    assert p5.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_ENDPOINT_ID
    assert p5.outcome_kind == "finalized_settle"
    assert p5.charge_microdollars == 321_775
    assert p5.finalization is not None and p5.finalization.generation is not None
    assert p5.finalization.generation.tokens_prompt == 25_000
    assert p5.finalization.generation.tokens_completion == 25_000
    assert p5.finalization.generation.cached_input_tokens == 25_000

    # pair:52 (Terra, inclusive, all four usage components positive):
    #   input=250,000, output=1, cache_read=250, cache_creation=1 (all 1h)
    #   uncached = 250,000 - 250 - 1 = 249,749, total_input = 250,000
    #   uncached:   249,749 *  2,110,000 / 1,000,000 = 526,970.39 -> 526,970
    #   output:           1 * 12,660,000 / 1,000,000 =      12.66 ->      13
    #   cache_read:     250 *    211,000 / 1,000,000 =      52.75 ->      53
    #   write_1h:         1 *  4,220,000 / 1,000,000 =       4.22 ->       4
    #   total = 526,970 + 13 + 53 + 4 = 527,040 microdollars.
    p52 = replay_bundle.by_tag["pair:52"]
    assert p52.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_ENDPOINT_ID
    assert p52.outcome_kind == "finalized_settle"
    assert p52.charge_microdollars == 527_040
    assert p52.finalization is not None and p52.finalization.generation is not None
    assert p52.finalization.generation.tokens_prompt == 250_000
    assert p52.finalization.generation.tokens_completion == 1
    assert p52.finalization.generation.cached_input_tokens == 250

    # pair:6 (Luna <= 272k tier: the same cached prompt cannot count twice
    # and lift both input and output into the upper tier):
    #   input_tokens=250,000 (actual_input unset), actual_output=250,000,
    #   cache_read=250,000, cache_creation=250,000 (all 1h)
    #   tier_prompt = 250,000 reads, zero uncached and zero writes
    #   output:     250,000 * 1,266,000 / 1,000,000 = 316,500
    #   cache_read: 250,000 *    21,100 / 1,000,000 =   5,275
    #   total = 316,500 + 5,275 = 321,775 microdollars.
    p6 = replay_bundle.by_tag["pair:6"]
    assert p6.selected_endpoint_id == older_replay.DEFAULT_PRIMARY_ENDPOINT_ID
    assert p6.outcome_kind == "finalized_settle"
    assert p6.charge_microdollars == 321_775
    assert p6.finalization is not None and p6.finalization.generation is not None
    assert p6.finalization.generation.tokens_prompt == 250_000
    assert p6.finalization.generation.tokens_completion == 250_000
    assert p6.finalization.generation.cached_input_tokens == 250_000


def _match_product_observations(
    corpus: list[older.OlderCase],
    replay_bundle: older_replay.ReplayBundle,
    *,
    fields: tuple[str, ...],
    companions: dict[str, Any],
    fixture_pred: Callable[[older.OlderCase, older_replay.CaseObservation], bool],
) -> dict[tuple[str, ...], older_replay.CaseObservation]:
    """Match a full schema Cartesian product to concrete emitted crossing bodies and fixtures.

    Restricts matching to emitted crossings while preserving intentional sharing
    across overlapping products.
    """
    expected_producible = _expected_producible_classes()
    field_index = {name: idx for idx, name in enumerate(expected_producible)}
    product_indices = tuple(field_index[fname] for fname in fields)
    allowed_set_indices = set(product_indices) | {
        field_index[cname] for cname in companions if cname in field_index
    }
    expected_combos = set(
        itertools.product(*(expected_producible[fname] for fname in fields))
    )
    matched: dict[tuple[str, ...], older_replay.CaseObservation] = {}
    for case, obs in zip(corpus, replay_bundle.observations, strict=True):
        if (
            not case.tag.startswith("cross:")
            or case.kind != "settle"
            or case.again
            or case.hold_relation != "default"
        ):
            continue
        if not fixture_pred(case, obs):
            continue
        if any(case.body.get(k) != v for k, v in companions.items()):
            continue
        vec = obs.fields_vector
        if any(
            vec[idx] != "-"
            for idx in range(len(vec))
            if idx not in allowed_set_indices
        ):
            continue
        combo = tuple(vec[idx] for idx in product_indices)
        matched.setdefault(combo, obs)
    missing = expected_combos - set(matched)
    assert not missing, (
        f"product over {fields} missing {len(missing)} of {len(expected_combos)} "
        f"combinations, first: {next(iter(missing))}"
    )
    assert len(matched) == len(expected_combos)
    return matched


def _assert_outcomes(
    obs_map: dict[tuple[str, ...], older_replay.CaseObservation],
    expected: dict[str, int],
) -> None:
    assert Counter(o.outcome_kind for o in obs_map.values()) == expected


def _partition_by_arm(
    bundle: older_replay.ReplayBundle,
    obs_map: dict[tuple[str, ...], older_replay.CaseObservation],
    decision_id: str,
) -> tuple[list[older_replay.CaseObservation], list[older_replay.CaseObservation]]:
    hits: list[older_replay.CaseObservation] = []
    misses: list[older_replay.CaseObservation] = []
    for obs in obs_map.values():
        (hits if _hit(bundle, obs, decision_id) else misses).append(obs)
    return hits, misses


def test_crossings_cover_every_full_cartesian_product_in_generate_cases(
    replay_bundle: older_replay.ReplayBundle,
    matched_products: dict[str, dict[tuple[str, ...], older_replay.CaseObservation]],
) -> None:
    # Pin the exact crossing group inventory (names and fields) independently
    # of older.CROSSING_GROUPS so no group can be silently deleted or narrowed.
    groups_by_name = {group.name: group for group in older.CROSSING_GROUPS}
    assert len(groups_by_name) == len(older.CROSSING_GROUPS)
    assert dict(_PINNED_CROSSING_SPECS) == {g.name: g.fields for g in older.CROSSING_GROUPS}
    for name, pinned_fields in _PINNED_CROSSING_SPECS:
        group = groups_by_name[name]
        assert 3 <= len(pinned_fields) <= 4 and len(set(pinned_fields)) == len(pinned_fields), name
        path_part, sep, lines_part = group.location.partition(":")
        assert sep == ":" and lines_part.strip() and (_REPO_ROOT / path_part).is_file(), group.location

    # 1. prompt_accounting (2,401): inclusive subtraction (1,960 / 441), no-cache (441 / 1,960).
    prompt_matched = matched_products["prompt_accounting"]
    assert prompt_matched[("-", "-", "-", "-")].tag == "cross:prompt_accounting:----"
    assert prompt_matched[("-", "-", "-", "-")].case_index == matched_products["endpoint_model_selection"][("-", "-", "-", "-")].case_index
    _assert_outcomes(prompt_matched, {"finalized_settle": 2_401})
    incl_hits, incl_misses = _partition_by_arm(
        replay_bundle, prompt_matched, "prompt_accounting.cache_inclusive_subtraction"
    )
    nocache_hits, nocache_misses = _partition_by_arm(
        replay_bundle, prompt_matched, "prompt_accounting.no_cache"
    )
    assert (len(incl_hits), len(incl_misses)) == (1_960, 441)
    assert (len(nocache_hits), len(nocache_misses)) == (441, 1_960)
    # Inclusive prompt accounting witness on Luna (<= 272k tier: prompt 211,000/M,
    # cached read 21,100/M, 5m cache write 263,750/M):
    #   actual_input=25,000, cache_read=250, cache_creation=250, output=0
    #   uncached = 25,000 - 250 - 250 = 24,500; total_input = 25,000 (not uncached)
    #   uncached:   24,500 * 211,000 / 1,000,000 = 5,169.5 -> 5,170
    #   cache_read:    250 *  21,100 / 1,000,000 =   5.275 ->     5
    #   write_5m:      250 * 263,750 / 1,000,000 = 65.9375 ->    66
    #   total = 5,170 + 5 + 66 = 5,241 microdollars.
    incl_sample = prompt_matched[("m", "-", "s", "s")]
    assert incl_sample.charge_microdollars == 5_241
    assert incl_sample.finalization is not None and incl_sample.finalization.generation is not None
    assert incl_sample.finalization.generation.tokens_prompt == 25_000
    assert incl_sample.finalization.generation.cached_input_tokens == 250
    excl_obs = replay_bundle.by_tag["named:cache_lifetime:mixed"]
    assert excl_obs.outcome_kind == "finalized_settle"
    assert _hit(replay_bundle, excl_obs, "prompt_accounting.cache_exclusive")
    assert excl_obs.finalization is not None and excl_obs.finalization.generation is not None
    assert excl_obs.finalization.generation.tokens_prompt == 16_000
    assert _hit(replay_bundle, replay_bundle.by_tag["named:cache_lifetime:zero"], "prompt_accounting.no_cache")

    # 2 & 3. A positive tier hint can be at most the inclusive prompt:
    # 1+2+3+4 valid pairs, independent of the 7 x 7 cache combinations.
    pt_actual = matched_products["price_tier_prompt"]
    pt_fallback = matched_products["price_tier_input_fallback"]
    for pt_map in (pt_actual, pt_fallback):
        _assert_outcomes(pt_map, {"finalized_settle": 2_401})
        hits, misses = _partition_by_arm(replay_bundle, pt_map, "stage_d.private_tier_prompt_assigned")
        assert (len(hits), len(misses)) == (490, 1_911)
    assert len({o.case_index for o in pt_actual.values()} & {o.case_index for o in pt_fallback.values()}) == 343

    # 4. endpoint_model_selection (81): 45 explicit / 36 fallback (24 primary, 12 alternative).
    ep_sel = matched_products["endpoint_model_selection"]
    _assert_outcomes(ep_sel, {"finalized_settle": 81})
    sel_explicit, sel_non_explicit = _partition_by_arm(
        replay_bundle, ep_sel, "selection.explicit_endpoint_authorized"
    )
    sel_primary, _ = _partition_by_arm(replay_bundle, ep_sel, "selection.primary_model_default")
    sel_alt, _ = _partition_by_arm(replay_bundle, ep_sel, "selection.alternative_candidate_model")
    assert (len(sel_explicit), len(sel_non_explicit)) == (45, 36)
    assert (len(sel_primary), len(sel_alt)) == (24, 12)
    ep1_id = older_replay.DEFAULT_PRIMARY_ENDPOINT_ID
    ep2_id = older_replay.DEFAULT_SECONDARY_ENDPOINT_ID
    for (c_sel_ep, c_ep, c_sel_m, _c_m), obs in ep_sel.items():
        expected_ep = ep2_id if c_sel_ep == "p" else ep1_id if c_ep == "p" else ep2_id if c_sel_m == "p" else ep1_id
        assert obs.selected_endpoint_id == expected_ep, (c_sel_ep, c_ep, c_sel_m, obs.tag)
        assert obs.selected_model_id == MODEL_ENDPOINTS[expected_ep].model_id, obs.tag

    # 5. polyphemus_zero_usage (2,401): legacy fee swap 169 hit / 2,232 miss.
    poly_matched = matched_products["polyphemus_zero_usage"]
    _assert_outcomes(poly_matched, {"finalized_settle": 2_401})
    poly_hits, poly_misses = _partition_by_arm(
        replay_bundle, poly_matched, "polyphemus.legacy_zero_usage_fee_swap"
    )
    assert (len(poly_hits), len(poly_misses)) == (169, 2_232)
    assert all(o.charge_microdollars == 1 for o in poly_hits)
    assert any((o.charge_microdollars or 0) > 1 for o in poly_misses)

    # 6. stream_throughput_ratio (441): 27 hit / 414 miss.
    ratio_matched = matched_products["stream_throughput_ratio"]
    _assert_outcomes(ratio_matched, {"finalized_settle": 441})
    ratio_hits, ratio_misses = _partition_by_arm(
        replay_bundle, ratio_matched, "throughput.routing_state_observe"
    )
    assert (len(ratio_hits), len(ratio_misses)) == (27, 414)
    assert all(len(o.routing_observations) == 1 for o in ratio_hits)
    assert all(len(o.routing_observations) == 0 for o in ratio_misses)

    # 7. stream_throughput_guard (81, 9 shared with ratio): 2 hit / 79 miss.
    guard_matched = matched_products["stream_throughput_guard"]
    _assert_outcomes(guard_matched, {"finalized_settle": 81})
    guard_hits, guard_misses = _partition_by_arm(
        replay_bundle, guard_matched, "throughput.routing_state_observe"
    )
    assert (len(guard_hits), len(guard_misses)) == (2, 79)
    for o in guard_hits:
        assert len(o.routing_observations) == 1
        assert o.routing_observations[0].endpoint_id == older_replay.DEFAULT_PRIMARY_ENDPOINT_ID
        assert o.routing_observations[0].latency == pytest.approx(0.25)
        assert o.routing_observations[0].throughput == pytest.approx((250 - 1) / (1.5 - 0.25))
    assert all(len(o.routing_observations) == 0 for o in guard_misses)
    assert len({o.case_index for o in ratio_matched.values()} & {o.case_index for o in guard_matched.values()}) == 9


def test_missing_products_in_generate_cases(
    replay_bundle: older_replay.ReplayBundle,
    matched_products: dict[str, dict[tuple[str, ...], older_replay.CaseObservation]],
) -> None:
    # 1. price_tier_precedence (343 on Fugu): 90 hits / 253 misses; actual overrides fallback.
    pt_prec = matched_products["price_tier_precedence"]
    _assert_outcomes(pt_prec, {"finalized_settle": 343})
    prec_hits, prec_misses = _partition_by_arm(
        replay_bundle, pt_prec, "stage_d.private_tier_prompt_assigned"
    )
    assert (len(prec_hits), len(prec_misses)) == (90, 253)
    prec_override = pt_prec[("l", "s", "m")]
    assert _hit(replay_bundle, prec_override, "stage_d.private_tier_prompt_assigned")
    assert prec_override.finalization is not None and prec_override.finalization.generation is not None
    assert prec_override.finalization.generation.tokens_prompt == 250_000
    prec_reject = pt_prec[("s", "l", "m")]
    assert not _hit(replay_bundle, prec_reject, "stage_d.private_tier_prompt_assigned")
    assert prec_reject.finalization is not None and prec_reject.finalization.generation is not None
    assert prec_reject.finalization.generation.tokens_prompt == 250

    # 2. priority_usage: 3 x 3 absent/zero input and output states give
    # zero for all 7 x 7 combinations of the two inclusive cache fields.
    prio_matched = matched_products["priority_usage"]
    _assert_outcomes(prio_matched, {"finalized_settle": 2_401})
    assert all(
        _hit(replay_bundle, o, "pricing.priority_dispatch")
        and _hit(replay_bundle, o, "priority.positive_charge")
        for o in prio_matched.values()
    )
    prio_zero = sum(o.charge_microdollars == 0 for o in prio_matched.values())
    prio_one = sum(o.charge_microdollars == 1 for o in prio_matched.values())
    prio_gt_one = sum((o.charge_microdollars or 0) > 1 for o in prio_matched.values())
    assert prio_zero == 441 and prio_one > 0 and prio_zero + prio_one + prio_gt_one == 2_401
    # Concrete Priority witnesses on Luna Priority tariff (prompt 2,110,000/M,
    # cached read 211,000/M, 5m cache write 1.25x = 2,637,500/M, output 12,660,000/M):
    # 1) 250 input, 250 output:
    #    250 * 2,110,000 / 1,000,000 = 527.5 -> 528; 250 * 12,660,000 / 1,000,000 = 3,165
    #    total = 528 + 3,165 = 3,693 microdollars.
    assert prio_matched[("s", "s", "-", "-")].charge_microdollars == 3_693
    # 2) Pure 250-token 5m cache write (verifies the 1.25x cache-write multiplier):
    #    250 * 2,637,500 / 1,000,000 = 659.375 -> 659 microdollars (without 1.25x: 528).
    assert prio_matched[("s", "-", "-", "s")].charge_microdollars == 659
    assert prio_matched[("-", "-", "-", "s")].charge_microdollars == 0
    # 3) Mixed cached usage with output (25,000 input, 250 output, 250 read, 250 write):
    #    uncached = 25,000 - 250 - 250 = 24,500; total_input = 25,000
    #    uncached:   24,500 *  2,110,000 / 1,000,000 = 51,695
    #    cache_read:    250 *    211,000 / 1,000,000 =  52.75 ->    53
    #    write_5m:      250 *  2,637,500 / 1,000,000 = 659.375 ->  659
    #    output:        250 * 12,660,000 / 1,000,000 =  3,165
    #    total = 51,695 + 53 + 659 + 3,165 = 55,572 microdollars.
    prio_mixed = prio_matched[("m", "s", "s", "s")]
    assert prio_mixed.charge_microdollars == 55_572
    assert prio_mixed.finalization is not None and prio_mixed.finalization.generation is not None
    assert prio_mixed.finalization.generation.tokens_prompt == 25_000
    assert prio_mixed.finalization.generation.tokens_completion == 250
    assert prio_mixed.finalization.generation.cached_input_tokens == 250

    # 3. design_usage (2,401 on Juice fixed 250/250 receipt): 81 settle, 2,320 refuse 409.
    design_matched = matched_products["design_usage"]
    _assert_outcomes(design_matched, {"finalized_settle": 81, "http_refusal": 2_320})
    for obs in design_matched.values():
        if obs.outcome_kind == "finalized_settle":
            assert _hit(replay_bundle, obs, "design.receipt_match_cost")
            assert obs.charge_microdollars == 491_750
            assert obs.finalization is not None and obs.finalization.generation is not None
            assert (obs.finalization.generation.tokens_prompt, obs.finalization.generation.tokens_completion) == (250, 250)
        else:
            assert _hit(replay_bundle, obs, "design.receipt_mismatch_409")
            assert obs.http_status == 409 and not obs.finalization_attempted
            assert "Design settlement requires a matching terminal receipt" in (obs.error_message or "")

    # 4. partner_top_level_usage (2,401): all finalize, minimum 1,000 vs above-minimum.
    ptop_matched = matched_products["partner_top_level_usage"]
    _assert_outcomes(ptop_matched, {"finalized_settle": 2_401})
    ptop_min = 0
    for obs in ptop_matched.values():
        assert _hit(replay_bundle, obs, "partner.mode_top_level")
        assert _hit(replay_bundle, obs, "partner.cost_top_level")
        assert obs.finalization is not None and obs.finalization.generation is not None
        gen = obs.finalization.generation
        assert gen.model == partner_billing.PARASAIL_LIBERTY_2_0_MODEL_ID
        assert gen.provider == "parasail" and gen.operator_cost_microdollars is None
        assert obs.charge_microdollars is not None and obs.charge_microdollars >= 1_000
        ptop_min += obs.charge_microdollars == 1_000
    assert 0 < ptop_min < 2_401
    # Concrete samples: 0/0 -> 1,000 min; 250/0 -> 500 clamped to 1,000; 250/250 -> 500 + 4,750 = 5,250.
    assert ptop_matched[("0", "-", "0", "-")].charge_microdollars == 1_000
    assert ptop_matched[("s", "-", "0", "-")].charge_microdollars == 1_000
    assert ptop_matched[("s", "-", "s", "-")].charge_microdollars == 5_250

    # 5. partner_internal_usage (2,401): customer charge 0, operator cost 169 zero / 2,232 positive.
    pint_matched = matched_products["partner_internal_usage"]
    _assert_outcomes(pint_matched, {"finalized_settle": 2_401})
    pint_zero_op = 0
    for obs in pint_matched.values():
        assert _hit(replay_bundle, obs, "partner.mode_internal")
        assert _hit(replay_bundle, obs, "partner.cost_internal_zero")
        assert _hit(replay_bundle, obs, "partner.internal_operator_cost")
        assert obs.charge_microdollars == 0
        assert obs.finalization is not None and obs.finalization.generation is not None
        gen = obs.finalization.generation
        assert gen.total_cost_microdollars == 0 and gen.operator_cost_microdollars is not None
        frozen_body = json.loads(obs.finalization.intent_settle_body_json)
        assert frozen_body[partner_billing.PARTNER_OPERATOR_COST_SETTLE_FIELD] == gen.operator_cost_microdollars
        pint_zero_op += gen.operator_cost_microdollars == 0
    assert (pint_zero_op, 2_401 - pint_zero_op) == (169, 2_232)
    # Concrete Luna operator cost samples (<= 272k: prompt 211,000/M, output 1,266,000/M):
    #   25,000 in / 25,000 out -> 5,275 + 31,650 = 36,925
    #   250 in / 25,000 out    -> 53 + 31,650 = 31,703 (swapped: 5,275 + 317 = 5,592)
    pint_sample = pint_matched[("m", "-", "m", "-")]
    assert pint_sample.finalization is not None and pint_sample.finalization.generation is not None
    assert pint_sample.finalization.generation.operator_cost_microdollars == 36_925
    pint_asym = pint_matched[("s", "-", "m", "-")]
    assert pint_asym.tag == "cross:partner_internal_usage:s-m-"
    assert pint_asym.finalization is not None and pint_asym.finalization.generation is not None
    assert (
        pint_asym.finalization.generation.tokens_prompt,
        pint_asym.finalization.generation.tokens_completion,
        pint_asym.finalization.generation.operator_cost_microdollars,
    ) == (250, 25_000, 31_703)

    # 6. user_model_usage (2,401): prompt 100k/M, completion 2M/M, hold 500,000, 70% payout.
    um_matched = matched_products["user_model_usage"]
    _assert_outcomes(um_matched, {"finalized_settle": 2_401})
    um_zero = um_min_clamp = um_capped = 0
    for obs in um_matched.values():
        assert _hit(replay_bundle, obs, "selection.user_model_accept")
        assert _hit(replay_bundle, obs, "custom_model.owner_payout")
        assert obs.charge_microdollars is not None and 0 <= obs.charge_microdollars <= 500_000
        assert obs.finalization is not None and obs.finalization.generation is not None
        fin, gen = obs.finalization, obs.finalization.generation
        assert gen.model == older_replay.DEFAULT_USER_MODEL_ID and gen.provider == "trustedrouter"
        expected_payout = (obs.charge_microdollars * 7_000) // 10_000
        assert fin.user_model_payout_amount == expected_payout == gen.operator_cost_microdollars
        assert fin.user_model_payout_owner == older_replay.DEFAULT_USER_MODEL_OWNER_ID
        assert fin.user_model_payout_model == older_replay.DEFAULT_USER_MODEL_ID
        um_zero += obs.charge_microdollars == 0
        if _hit(replay_bundle, obs, "custom_model.cost_min_charge"):
            assert obs.charge_microdollars == 1
            um_min_clamp += 1
        if _hit(replay_bundle, obs, "custom_model.hold_cap"):
            assert obs.charge_microdollars == 500_000 and fin.user_model_payout_amount == 350_000
            um_capped += 1
    assert (um_zero, um_min_clamp, um_capped) == (169, 117, 243)
    # Concrete samples: 250/250 -> 25 + 500 = 525 (payout 367); 250k/250k -> 500,000 cap (payout 350,000).
    assert um_matched[("s", "-", "s", "-")].charge_microdollars == 525
    um_cap_sample = um_matched[("l", "-", "l", "-")]
    assert um_cap_sample.charge_microdollars == 500_000
    assert _hit(replay_bundle, um_cap_sample, "custom_model.hold_cap")


def test_video_modes_and_video_boundaries(
    replay_bundle: older_replay.ReplayBundle,
    matched_products: dict[str, dict[tuple[str, ...], older_replay.CaseObservation]],
) -> None:
    # 1. Token-billed video output/surcharge product (294, limit 100,000): 54 ok / 240 refused.
    vt_matched = matched_products["video_output_surcharge_token"]
    _assert_outcomes(vt_matched, {"finalized_settle": 54, "http_refusal": 240})
    for obs in vt_matched.values():
        if obs.outcome_kind == "finalized_settle":
            assert _hit(replay_bundle, obs, "video.token_billed_success")
            assert (obs.charge_microdollars or 0) > 0
        else:
            assert _hit(replay_bundle, obs, "video.token_billed_reject_400")
            assert _hit(replay_bundle, obs, "video.cost_error_to_400")
            assert obs.http_status == 400 and not obs.finalization_attempted
            assert "Token-billed video requires bounded output usage without a fixed surcharge" in (obs.error_message or "")
    assert vt_matched[("1", "-", "-")].charge_microdollars == 7
    assert vt_matched[("s", "-", "-")].charge_microdollars == 1_846
    assert vt_matched[("m", "-", "-")].charge_microdollars == 184_625

    # 2. Fixed-price video output/surcharge product (294, reservation 100M): 78 ok / 216 refused.
    vf_matched = matched_products["video_output_surcharge_fixed"]
    _assert_outcomes(vf_matched, {"finalized_settle": 78, "http_refusal": 216})
    vf_positive_surcharge = 0
    for (_out_a, _out_f, cost_cls), obs in vf_matched.items():
        if obs.outcome_kind == "finalized_settle":
            assert _hit(replay_bundle, obs, "video.fixed_price_success")
            if cost_cls in ("-", "0"):
                assert obs.charge_microdollars == 0
            else:
                assert _hit(replay_bundle, obs, "additional_cost.added")
                assert (obs.charge_microdollars or 0) > 0
                vf_positive_surcharge += 1
        else:
            assert _hit(replay_bundle, obs, "video.fixed_price_rejects_output_tokens")
            assert _hit(replay_bundle, obs, "video.cost_error_to_400")
            assert obs.http_status == 400 and not obs.finalization_attempted
            assert "Fixed-price video must not include output token usage" in (obs.error_message or "")
    assert vf_positive_surcharge == 52
    assert vf_matched[("0", "-", "s")].charge_microdollars == 250
    assert vf_matched[("-", "-", "l")].charge_microdollars == 250_000

    # 3. Video input guard product (147 with valid output companion=250): 13 ok / 134 guard 400.
    vg_matched = matched_products["video_input_guard"]
    vg_p = vg_matched[("p", "-", "-")]
    vt_s = vt_matched[("s", "-", "-")]
    assert vg_p.case_index != vt_s.case_index
    assert vg_p.tag == "cross:video_input_guard:p--"
    assert vt_s.tag == "cross:video_output_surcharge_token:s--"
    assert (
        vg_p.authorization_additional_cost_reservation_microdollars,
        vt_s.authorization_additional_cost_reservation_microdollars,
    ) == (0, 100_000_000)
    _assert_outcomes(vg_matched, {"finalized_settle": 13, "http_refusal": 134})
    for obs in vg_matched.values():
        if obs.outcome_kind == "finalized_settle":
            assert _hit(replay_bundle, obs, "video.token_billed_success")
            assert obs.charge_microdollars == 1_846
        else:
            assert _hit(replay_bundle, obs, "video.input_guard_400")
            assert obs.http_status == 400 and not obs.finalization_attempted
            assert "Video settlement requires video output usage only" in (obs.error_message or "")

    # 4. Token-billed video output limit boundaries (99,999 / 100,000 / 100,001).
    lim_under, lim_at, lim_over = (
        replay_bundle.by_tag[f"boundary:video_output_limit:{rel}"] for rel in ("under", "at", "over")
    )
    assert lim_under.outcome_kind == "finalized_settle" and lim_under.charge_microdollars == 738_493
    assert _hit(replay_bundle, lim_under, "video.token_billed_success")
    assert lim_at.outcome_kind == "finalized_settle" and lim_at.charge_microdollars == 738_500
    assert _hit(replay_bundle, lim_at, "video.token_billed_success")
    assert lim_over.outcome_kind == "http_refusal" and lim_over.http_status == 400
    assert not lim_over.finalization_attempted and _hit(replay_bundle, lim_over, "video.token_billed_reject_400")
    assert "Token-billed video requires bounded output usage without a fixed surcharge" in (lim_over.error_message or "")

    # 5. Token-billed video reservation boundaries (cost 7,385 vs holds 7,386 / 7,385 / 7,384).
    res_under, res_at, res_over = (
        replay_bundle.by_tag[f"boundary:video_reservation:{rel}"] for rel in ("under", "at", "over")
    )
    assert (res_under.authorization_estimated_microdollars, res_under.outcome_kind, res_under.charge_microdollars) == (7_386, "finalized_settle", 7_385)
    assert not _hit(replay_bundle, res_under, "video.token_reservation_overrun_400")
    assert (res_at.authorization_estimated_microdollars, res_at.outcome_kind, res_at.charge_microdollars) == (7_385, "finalized_settle", 7_385)
    assert not _hit(replay_bundle, res_at, "video.token_reservation_overrun_400")
    assert (res_over.authorization_estimated_microdollars, res_over.outcome_kind, res_over.http_status) == (7_384, "http_refusal", 400)
    assert not res_over.finalization_attempted and _hit(replay_bundle, res_over, "video.token_reservation_overrun_400")
    assert "Video token cost exceeds the authorized reservation" in (res_over.error_message or "")


def test_corpus_covers_every_signature_word(
    corpus: list[older.OlderCase],
    corpus_signatures: list[str],
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    parsed = [_sig_parts(sig) for sig in corpus_signatures]

    assert {p["kind"] for p in parsed} == {"settle", "refund"}
    assert {p["again"] for p in parsed} == {"0", "1"}
    assert {p["endpoint"] for p in parsed} == {"first", "other", "none"}
    assert {p["extra"] for p in parsed} == {"0", "1"}

    expected_routes = {
        *shape_counts.ROUTES,
        *shape_counts.ROUTE_FAMILIES,
        *shape_counts.ROUTE_WORDS,
    }
    assert {p["route"] for p in parsed} == expected_routes

    by_tag = {case.tag: case for case in corpus}
    # Every non-none route word must have its own isolated minimal word case
    # (only authorization_id and route_type sent), never shadowed by products.
    for route_word in sorted(expected_routes - {"none"}):
        tag = f"word:route:{route_word}"
        assert tag in by_tag, f"missing dedicated word case {tag}"
        case = by_tag[tag]
        assert set(case.body) == {"authorization_id", "route_type"}, (tag, case.body)
        obs = replay_bundle.by_tag[tag]
        assert obs.route_word == route_word

    # Video word case must carry a real video pricing snapshot and execute video pricing.
    video_word_obs = replay_bundle.by_tag["word:route:videos"]
    assert video_word_obs.authorization_has_video_pricing_snapshot is True
    assert video_word_obs.outcome_kind == "finalized_settle"
    assert _hit(replay_bundle, video_word_obs, "video.fixed_price_success")
    # Pin exact word cases independently: refund, again, all 5 endpoint shapes
    # (including precedence), generic extra, and literal "settlement_ticket".
    assert by_tag["word:kind:refund"].kind == "refund"
    assert by_tag["word:again:1"].again is True
    assert by_tag["word:endpoint:first:selected"].body["selected_endpoint"] == "$first"
    assert by_tag["word:endpoint:first:endpoint"].body["endpoint"] == "$first"
    assert by_tag["word:endpoint:other:selected"].body["selected_endpoint"] == "$other"
    assert by_tag["word:endpoint:other:endpoint"].body["endpoint"] == "$other"

    precedence = by_tag["word:endpoint:other:precedence"]
    assert precedence.body["selected_endpoint"] == "$other"
    assert precedence.body["endpoint"] == "$first"
    assert precedence.endpoint_relation == "other"
    assert _sig_parts(older.signature_of(precedence))["endpoint"] == "other"
    prec_obs = replay_bundle.by_tag["word:endpoint:other:precedence"]
    assert prec_obs.outcome_kind == "finalized_settle"
    assert _hit(replay_bundle, prec_obs, "selection.explicit_endpoint_authorized")
    assert prec_obs.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_ENDPOINT_ID
    assert prec_obs.selected_model_id == MODEL_ENDPOINTS[older_replay.DEFAULT_SECONDARY_ENDPOINT_ID].model_id

    extra_case = by_tag["word:extra:1"]
    assert "_extra" in extra_case.body
    ticket_case = by_tag["word:extra:settlement_ticket"]
    assert "settlement_ticket" in ticket_case.body
    ticket_model = GatewaySettleRequest.model_validate_json(json.dumps(ticket_case.body))
    assert ticket_model.model_extra is not None
    assert "settlement_ticket" in ticket_model.model_extra
    assert _sig_parts(older.signature_of(ticket_case))["extra"] == "1"


def test_encodings_and_matrix_in_generate_cases(corpus: list[older.OlderCase]) -> None:
    by_tag = {case.tag: case for case in corpus}

    # Check compact numeric string and whole-float variants directly in generate_cases().
    str_covered: set[tuple[str, str]] = set()
    float_covered: set[tuple[str, str]] = set()
    pair_enc_cases = [c for c in corpus if ":enc:" in c.tag]
    assert pair_enc_cases

    for variant in pair_enc_cases:
        base_tag, sep, kind = variant.tag.rpartition(":enc:")
        assert sep == ":enc:" and kind in ("str", "float"), variant.tag
        base = by_tag[base_tag]
        assert older.signature_of(variant) == older.signature_of(base)
        assert json.dumps(variant.body, sort_keys=True) != json.dumps(base.body, sort_keys=True)

        base_model = GatewaySettleRequest.model_validate_json(json.dumps(base.body))
        var_model = GatewaySettleRequest.model_validate_json(json.dumps(variant.body))
        assert var_model == base_model
        assert var_model.model_fields_set == base_model.model_fields_set

        if kind == "str":
            assert any(
                type(variant.body[k]) is str and type(getattr(var_model, k)) in (int, float)
                for k in variant.body
                if k in older.FIELD_INDEX
            )
            for k, v in variant.body.items():
                if k in older.FIELD_INDEX and type(v) is str:
                    val = getattr(var_model, k)
                    if type(val) in (int, float):
                        str_covered.add((k, shape_counts.field_class(True, val)))
        else:
            assert any(
                type(variant.body[k]) is float and type(getattr(var_model, k)) is int
                for k in variant.body
                if k in older.FIELD_INDEX
            )
            for k, v in variant.body.items():
                if k in older.FIELD_INDEX and type(v) is float:
                    val = getattr(var_model, k)
                    if type(val) is int:
                        float_covered.add((k, shape_counts.field_class(True, val)))

    expected_producible = _expected_producible_classes()
    expected_int: set[tuple[str, str]] = {
        (name, cls)
        for name, classes in expected_producible.items()
        if _annotation_contains(GatewaySettleRequest.model_fields[name].annotation, int)
        for cls in classes
        if cls in ("0", "1", "s", "m", "l")
    }
    expected_float: set[tuple[str, str]] = {
        (name, cls)
        for name, classes in expected_producible.items()
        if _annotation_contains(GatewaySettleRequest.model_fields[name].annotation, float)
        for cls in classes
        if cls == "p"
    }
    expected_numeric = expected_int | expected_float
    assert str_covered == expected_numeric
    assert float_covered == expected_int

    # Independently derive coercible fields from GatewaySettleRequest annotations
    # and check pinned encoding obligations directly against emitted bodies in corpus.
    schema_int_fields = _schema_fields_of_type(int)
    schema_bool_fields = _schema_fields_of_type(bool)
    schema_float_fields = _schema_fields_of_type(float)
    assert len(schema_int_fields) == 12
    assert set(schema_bool_fields) == {"streamed", "usage_estimated", "video_generate_audio"}
    assert set(schema_float_fields) == {"elapsed_seconds", "first_token_seconds"}

    # Index raw (type, value) occurrences per field across generated bodies.
    observed_raw: dict[str, set[tuple[type[Any], Any]]] = {}
    for case in corpus:
        for fname, val in case.body.items():
            if fname in older.FIELD_INDEX and not isinstance(val, (dict, list)):
                observed_raw.setdefault(fname, set()).add((type(val), val))

    # Every boolean field must carry every pinned boolean wire encoding.
    for field_name in schema_bool_fields:
        seen_raw = observed_raw.get(field_name, set())
        for wire_val, expected_bool in _PINNED_BOOL_ENCODINGS:
            assert (type(wire_val), wire_val) in seen_raw, (field_name, wire_val)
            validated = GatewaySettleRequest.model_validate_json(
                json.dumps({"authorization_id": older.AUTH_ID, field_name: wire_val})
            )
            assert getattr(validated, field_name) is expected_bool

    # Every integer field must carry every in-bounds fixed encoding (0/1 strings,
    # 0.0/1.0 floats, True/False) plus an in-bounds small numeric string,
    # small whole-float string, and small whole float.
    for field_name in schema_int_fields:
        seen_raw = observed_raw.get(field_name, set())
        for wire_val, exp_int in _PINNED_INT_FIXED_ENCODINGS:
            probe = json.dumps({"authorization_id": older.AUTH_ID, field_name: wire_val})
            try:
                validated = GatewaySettleRequest.model_validate_json(probe)
            except ValidationError:
                continue
            assert type(getattr(validated, field_name)) is int
            assert getattr(validated, field_name) == exp_int
            assert (type(wire_val), wire_val) in seen_raw, (field_name, wire_val)

        # Small integer (> 1) as decimal string, whole-float string, and whole float.
        has_small_str = any(
            t is str and re.fullmatch(r"[2-9][0-9]*", str(v)) is not None for t, v in seen_raw
        )
        has_small_whole_float_str = any(
            t is str and re.fullmatch(r"[2-9][0-9]*\.0", str(v)) is not None for t, v in seen_raw
        )
        has_small_whole_float = any(
            t is float and float(v) >= 2.0 and float(v).is_integer() for t, v in seen_raw
        )
        assert has_small_str, f"{field_name} missing small numeric string encoding"
        assert has_small_whole_float_str, f"{field_name} missing small whole-float string encoding"
        assert has_small_whole_float, f"{field_name} missing small whole-float encoding"

    # Every float field must carry every pinned float wire encoding.
    for field_name in schema_float_fields:
        seen_raw = observed_raw.get(field_name, set())
        for wire_val, exp_float in _PINNED_FLOAT_ENCODINGS:
            assert (type(wire_val), wire_val) in seen_raw, (field_name, wire_val)
            validated = GatewaySettleRequest.model_validate_json(
                json.dumps({"authorization_id": older.AUTH_ID, field_name: wire_val})
            )
            actual = getattr(validated, field_name)
            assert type(actual) is float and actual == exp_float


def test_valid_and_invalid_handler_representatives_in_generate_cases(
    corpus: list[older.OlderCase],
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    by_tag = {case.tag: case for case in corpus}

    # Check emitted single-field bodies (not lookup tables) for every
    # handler-validated field, and verify EVERY non-invalid emitted body in
    # generate_cases() passes the handler's own validators.
    required_valid_single_fields = (
        "service_tier",
        "client",
        "gateway_request_id",
        "user",
        "session_id",
        "http_referer",
        "app",
        "app_categories",
        "trace",
        "tags",
        "model",
        "selected_model",
        "endpoint",
        "selected_endpoint",
        "elapsed_seconds",
        "first_token_seconds",
    )
    for fname in required_valid_single_fields:
        assert f"single:{fname}:p" in by_tag, fname
        assert by_tag[f"single:{fname}:p"].body[fname] is not None, fname

    non_ordered_timing_tags = {
        "named:timing:floor_at",
        "named:timing:elapsed_equal_first_token",
        "named:timing:elapsed_before_first_token",
    }
    validated_counts: dict[str, int] = {
        "service_tier": 0,
        "client": 0,
        "gateway_request_id": 0,
        "attribution": 0,
        "tags": 0,
        "timings": 0,
    }
    attr_fields = ("user", "session_id", "trace", "app", "http_referer", "app_categories")
    attr_invalid_tags = {f"invalid:{f}" for f in ("http_referer", "app", "app_categories", "trace")}

    for case in corpus:
        body = case.body
        has_checked_field = (
            "service_tier" in body
            or "client" in body
            or "gateway_request_id" in body
            or "tags" in body
            or any(f in body for f in attr_fields)
            or ("elapsed_seconds" in body and "first_token_seconds" in body)
        )
        if not has_checked_field:
            continue
        validated = GatewaySettleRequest.model_validate_json(
            json.dumps(body, separators=(",", ":"))
        )
        if validated.service_tier is not None and case.tag != "invalid:service_tier":
            assert _actual_service_tier_or_error(validated.service_tier) in {
                "default",
                "priority",
            }, (case.tag, validated.service_tier)
            validated_counts["service_tier"] += 1
        if validated.client is not None and case.tag != "invalid:client":
            assert parse_client_context(validated.client) is not None, (case.tag, validated.client)
            validated_counts["client"] += 1
        if validated.gateway_request_id is not None and case.tag != "invalid:gateway_request_id":
            assert (
                parse_gateway_request_id(validated.gateway_request_id)
                == validated.gateway_request_id
            ), (case.tag, validated.gateway_request_id)
            validated_counts["gateway_request_id"] += 1
        if any(getattr(validated, f) is not None for f in attr_fields) and case.tag not in attr_invalid_tags:
            attr = validate_request_attribution(
                user=validated.user,
                session_id=validated.session_id,
                trace=validated.trace,
                app=validated.app,
                http_referer=validated.http_referer,
                app_categories=validated.app_categories,
            )
            attr_body = attr.body_fields()
            for f in attr_fields:
                supplied = getattr(validated, f)
                if supplied is not None and supplied != []:
                    assert f in attr_body, (case.tag, f, supplied)
            validated_counts["attribution"] += 1
        if validated.tags is not None and case.tag != "invalid:tags":
            assert validate_tags(validated.tags) == validated.tags, (case.tag, validated.tags)
            validated_counts["tags"] += 1
        if (
            validated.elapsed_seconds is not None
            and validated.first_token_seconds is not None
            and case.tag not in non_ordered_timing_tags
        ):
            assert validated.elapsed_seconds > validated.first_token_seconds, (
                case.tag,
                validated.elapsed_seconds,
                validated.first_token_seconds,
            )
            validated_counts["timings"] += 1

    for key, count in validated_counts.items():
        assert count > 0, f"expected emitted bodies exercising valid {key}"

    # Pin every handler-invalid example independently by field name and verify
    # each one passes schema validation yet triggers handler rejection/drop.
    assert {spec.field_name for spec in older.INVALID_REPRESENTATIVES} == set(
        _PINNED_INVALID_REPRESENTATIVE_FIELDS
    )
    for field_name in _PINNED_INVALID_REPRESENTATIVE_FIELDS:
        tag = f"invalid:{field_name}"
        assert tag in by_tag, tag
        case = by_tag[tag]
        assert field_name in case.body, tag
        obs = replay_bundle.by_tag[tag]

        if field_name == "service_tier":
            assert obs.outcome_kind == "http_refusal" and obs.http_status == 400
            assert not obs.finalization_attempted
            assert _hit(replay_bundle, obs, "service_tier.invalid_400")
            assert "settlement service_tier must be the actual default or priority tier" in (
                obs.error_message or ""
            )
        elif field_name == "tags":
            assert obs.outcome_kind == "finalized_settle"
            assert _hit(replay_bundle, obs, "tags.invalid_ignored")
            assert obs.finalization is not None and obs.finalization.generation is not None
            assert obs.finalization.generation.tags == ()
        elif field_name in ("model", "selected_model"):
            assert obs.outcome_kind == "http_refusal" and obs.http_status == 400
            assert not obs.finalization_attempted
            assert _hit(replay_bundle, obs, "selection.unauthorized_model")
            assert _hit(replay_bundle, obs, "selection.unauthorized_400_raise")
            assert "selected endpoint was not authorized" in (obs.error_message or "")
        elif field_name in ("endpoint", "selected_endpoint"):
            assert obs.outcome_kind == "http_refusal" and obs.http_status == 400
            assert not obs.finalization_attempted
            assert _hit(replay_bundle, obs, "selection.explicit_endpoint_unauthorized")
            assert _hit(replay_bundle, obs, "selection.unauthorized_400_raise")
            assert "selected endpoint was not authorized" in (obs.error_message or "")
        elif field_name == "client":
            assert obs.outcome_kind == "finalized_settle"
            assert _hit(replay_bundle, obs, "client_context.invalid_client_dropped")
            assert obs.finalization is not None and obs.finalization.generation is not None
            gen = obs.finalization.generation
            assert (gen.client_source, gen.client_sdk, gen.client_attempt) == (None, None, None)
        elif field_name == "gateway_request_id":
            assert obs.outcome_kind == "finalized_settle"
            assert _hit(replay_bundle, obs, "client_context.invalid_gateway_request_id_dropped")
            assert obs.finalization is not None and obs.finalization.generation is not None
            assert obs.finalization.generation.gateway_request_id is None
        elif field_name in ("http_referer", "app", "app_categories", "trace"):
            assert case.body.get("user") == "user-1", f"{tag} should carry valid companion user"
            assert obs.outcome_kind == "finalized_settle"
            assert _hit(replay_bundle, obs, "attribution.invalid_dropped")
            assert obs.finalization is not None and obs.finalization.generation is not None
            gen = obs.finalization.generation
            # Invalid attribution drops the whole attribution bundle including companion user,
            # leaving app at the default gateway label and omitting trace from settle_body.
            assert gen.user is None and gen.http_referer is None
            assert gen.app == "TrustedRouter Gateway" and gen.app_categories == ()
            frozen_body = json.loads(obs.finalization.intent_settle_body_json)
            assert "user" not in frozen_body and "trace" not in frozen_body
        else:
            raise AssertionError(f"untested invalid representative field: {field_name}")


def test_non_invalid_cases_pass_authorized_endpoint_selection_and_partner_routes_activate(
    corpus: list[older.OlderCase],
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    selection_fields = ("endpoint", "selected_endpoint", "model", "selected_model")
    unauthorized_tags = {
        "invalid:model",
        "invalid:selected_model",
        "invalid:endpoint",
        "invalid:selected_endpoint",
    }

    checked_with_selection = 0
    finalized_with_selection = 0
    for case, obs in zip(corpus, replay_bundle.observations, strict=True):
        if case.tag in unauthorized_tags:
            continue
        if not any(field in case.body for field in selection_fields):
            continue
        checked_with_selection += 1
        assert not _hit(replay_bundle, obs, "selection.unauthorized_400_raise"), (
            case.tag,
            obs.error_message,
        )
        assert not _hit(replay_bundle, obs, "selection.explicit_endpoint_unauthorized"), case.tag
        assert not _hit(replay_bundle, obs, "selection.unauthorized_model"), case.tag
        if obs.outcome_kind in ("finalized_settle", "finalized_refund", "leased_handoff"):
            finalized_with_selection += 1
            assert obs.selected_endpoint_id in obs.authorization_candidate_endpoint_ids, (
                case.tag,
                obs.selected_endpoint_id,
                obs.authorization_candidate_endpoint_ids,
            )
            if case.authorization_requirement.partner_mode == "top_level":
                # Top-level partner settles record the partner model id on the generation.
                assert obs.selected_model_id == older.PARASAIL_LIBERTY_2_0_MODEL_ID, (
                    case.tag,
                    obs.selected_model_id,
                )
            else:
                assert obs.selected_model_id in obs.authorization_candidate_model_ids, (
                    case.tag,
                    obs.selected_model_id,
                    obs.authorization_candidate_model_ids,
                )
    assert checked_with_selection >= 81
    assert finalized_with_selection >= 81

    # Partner route representatives activate real partner billing modes in replay
    # while preserving their exact route words.
    by_tag = {case.tag: case for case in corpus}
    for tag, route_word, partner_mode, mode_arm, cost_arm in (
        ("word:route:partner.top_level", "partner.top_level", "top_level", "partner.mode_top_level", "partner.cost_top_level"),
        ("word:route:partner.internal", "partner.internal", "internal", "partner.mode_internal", "partner.cost_internal_zero"),
        ("word:route:partner", "partner", None, "partner.mode_none", None),
    ):
        case = by_tag[tag]
        obs = replay_bundle.by_tag[tag]
        assert _sig_parts(older.signature_of(case))["route"] == route_word
        assert case.authorization_requirement.partner_mode == partner_mode
        if partner_mode == "internal":
            assert case.authorization_requirement.idempotency_key_prefix is not None
        assert obs.outcome_kind == "finalized_settle"
        assert _hit(replay_bundle, obs, mode_arm)
        if cost_arm is not None:
            assert _hit(replay_bundle, obs, cost_arm)


def test_generator_is_deterministic_and_bounded(corpus: list[older.OlderCase]) -> None:
    first = corpus
    second = older.generate_cases()
    assert len(first) == len(second)
    for c1, c2 in zip(first, second, strict=True):
        assert c1 == c2
        assert (
            c1.kind, c1.again, c1.endpoint_relation, c1.hold_relation,
            c1.authorization_requirement, c1.tag, json.dumps(c1.body, sort_keys=True),
        ) == (
            c2.kind, c2.again, c2.endpoint_relation, c2.hold_relation,
            c2.authorization_requirement, c2.tag, json.dumps(c2.body, sort_keys=True),
        )

    # Expected size ceiling computed independently from the schema and pinned
    # test inventories (never from older.py's tables), plus explicit headroom
    # for greedy pairwise and compact pair-encoding variation.
    expected_producible = _expected_producible_classes()
    expected_singles = 1 + sum(
        len(classes) - 1 for classes in expected_producible.values()
    )
    max_pairs = 260
    # 16 pinned crossing products minus exact deduplicated overlaps:
    #   price_tier_input_fallback shares 343 with price_tier_prompt;
    #   price_tier_precedence shares 49 + 49 - 7 = 91 with price_tier_prompt/fallback;
    #   endpoint_model_selection shares 1 with prompt_accounting;
    #   stream_throughput_guard shares 9 with stream_throughput_ratio.
    pinned_raw_crossings = sum(
        math.prod(len(expected_producible[fname]) for fname in fields)
        for _name, fields in _PINNED_CROSSING_SPECS
    )
    expected_crossings = pinned_raw_crossings - (343 + 91 + 1 + 9)
    # refund + again + 5 endpoint shapes + all non-none route words + _extra + settlement_ticket
    expected_non_none_routes = (
        len(shape_counts.ROUTES)
        + len(shape_counts.ROUTE_FAMILIES)
        + len(shape_counts.ROUTE_WORDS)
        - 1
    )
    expected_words = 1 + 1 + 5 + expected_non_none_routes + 2
    # Matrix encodings: 18 per bool field (3*18=54), 5 per float field (2*5=10),
    # 3 small-int encodings per int field (12*3=36) + in-bounds fixed int encodings (11*6=66) = 166.
    schema_int_fields = _schema_fields_of_type(int)
    schema_bool_fields = _schema_fields_of_type(bool)
    schema_float_fields = _schema_fields_of_type(float)
    in_bounds_fixed_ints = 0
    for field_name in schema_int_fields:
        for wire_val, _exp in _PINNED_INT_FIXED_ENCODINGS:
            try:
                GatewaySettleRequest.model_validate_json(
                    json.dumps({"authorization_id": older.AUTH_ID, field_name: wire_val})
                )
            except ValidationError:
                continue
            in_bounds_fixed_ints += 1
    expected_matrix_encodings = (
        len(schema_bool_fields) * len(_PINNED_BOOL_ENCODINGS)
        + len(schema_float_fields) * len(_PINNED_FLOAT_ENCODINGS)
        + len(schema_int_fields) * 3
        + in_bounds_fixed_ints
    )
    max_encodings = 40 + expected_matrix_encodings
    # 2 int64 boundaries per unbounded int + bounded min/max + 3*3 clamp triples + 3 hold cases
    unbounded_count = sum(
        1
        for name in schema_int_fields
        if not any(
            getattr(meta, "le", None) is not None
            for meta in GatewaySettleRequest.model_fields[name].metadata
        )
    )
    bounded_count = len(schema_int_fields) - unbounded_count
    expected_boundaries = 2 * unbounded_count + 2 * bounded_count + 9 + 3 + 6 + 6
    expected_named = len(_PINNED_NAMED_EXAMPLE_KINDS)
    expected_invalid_reps = len(_PINNED_INVALID_REPRESENTATIVE_FIELDS)
    # Production's kinds that the generator has not of itself: as many as the
    # file has of this wire, which a gate's read adds to and nothing takes from.
    base = {older.signature_of(case) for case in older._base_cases()}
    expected_observed = sum(
        1 for kind in observed.read_kinds() if observed.wire_of(kind) == "older" and kind not in base)
    assert expected_observed >= 914
    room = 50
    expected_ceiling = (
        expected_singles
        + max_pairs
        + expected_crossings
        + expected_words
        + max_encodings
        + expected_boundaries
        + expected_named
        + expected_invalid_reps
        + expected_observed
        + room
    )
    expected_floor = (
        expected_singles
        + expected_crossings
        + expected_words
        + expected_matrix_encodings
        + expected_boundaries
        + expected_named
        + expected_invalid_reps
        + expected_observed
    )
    assert len(older.singles_cases()) == expected_singles
    assert len(older.pairwise_cases()) <= max_pairs
    assert len(older.crossing_cases()) == expected_crossings
    assert len(older.word_cases()) == expected_words
    assert len(older.encoding_matrix_cases()) == expected_matrix_encodings
    assert len(older.boundary_cases()) == expected_boundaries
    assert len(older.named_example_cases()) == expected_named
    assert len(older.invalid_representative_cases()) == expected_invalid_reps
    assert sum(1 for c in first if c.tag.startswith("observed:")) == expected_observed
    assert expected_floor <= len(first) <= expected_ceiling


def test_boundary_cases_in_generate_cases_cover_int64_clamps_and_holds(
    corpus: list[older.OlderCase],
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    refused = older.generate_refused_cases()
    assert corpus
    assert refused

    by_tag = {case.tag: case for case in corpus}
    refused_by_tag = {case.tag: case for case in refused}

    # Independently identify unbounded and bounded integer counted fields from
    # the schema's type annotations (not from whether class "0" is declared).
    unbounded_ints: list[str] = []
    bounded_ints: dict[str, tuple[int | None, int]] = {}
    for name, field_info in GatewaySettleRequest.model_fields.items():
        if name in shape_counts.OLDER_SKIPPED:
            continue
        if not _annotation_contains(field_info.annotation, int):
            continue
        lower: int | None = None
        upper: int | None = None
        for meta in field_info.metadata:
            ge = getattr(meta, "ge", None)
            if isinstance(ge, int) and not isinstance(ge, bool):
                lower = ge
            le = getattr(meta, "le", None)
            if isinstance(le, int) and not isinstance(le, bool):
                upper = le
        if upper is None:
            unbounded_ints.append(name)
        else:
            bounded_ints[name] = (lower, upper)

    assert unbounded_ints == list(older.UNBOUNDED_INT_FIELDS)
    assert bounded_ints == older.BOUNDED_INT_FIELDS
    assert set(bounded_ints) == {
        "error_status",
        "additional_cost_microdollars",
        "video_duration_seconds",
    }

    for field_name in unbounded_ints:
        max_case = by_tag[f"boundary:int64_max:{field_name}"]
        over_case = by_tag[f"boundary:int64_over:{field_name}"]
        assert max_case.body[field_name] == 2**63 - 1
        assert over_case.body[field_name] == 2**63
        max_model = GatewaySettleRequest.model_validate_json(json.dumps(max_case.body))
        over_model = GatewaySettleRequest.model_validate_json(json.dumps(over_case.body))
        assert getattr(max_model, field_name) == 2**63 - 1
        assert getattr(over_model, field_name) == 2**63
        assert refused_by_tag[f"refused:below_min:{field_name}"].body[field_name] == -1

    # Bounded integer accepted extremes and refused one-past-bound values.
    for field_name, (lower, upper) in bounded_ints.items():
        if lower is not None:
            min_case = by_tag[f"boundary:min:{field_name}"]
            assert min_case.body[field_name] == lower
            min_model = GatewaySettleRequest.model_validate_json(json.dumps(min_case.body))
            assert getattr(min_model, field_name) == lower
            below_case = refused_by_tag[f"refused:below_min:{field_name}"]
            assert below_case.body[field_name] == lower - 1
        max_case = by_tag[f"boundary:max:{field_name}"]
        assert max_case.body[field_name] == upper
        max_model = GatewaySettleRequest.model_validate_json(json.dumps(max_case.body))
        assert getattr(max_model, field_name) == upper
        above_case = refused_by_tag[f"refused:above_max:{field_name}"]
        assert above_case.body[field_name] == upper + 1

    assert by_tag["boundary:min:error_status"].body["error_status"] == 100
    assert by_tag["boundary:max:error_status"].body["error_status"] == 599
    assert refused_by_tag["refused:below_min:error_status"].body["error_status"] == 99
    assert refused_by_tag["refused:above_max:error_status"].body["error_status"] == 600
    assert by_tag["boundary:min:additional_cost_microdollars"].body["additional_cost_microdollars"] == 0
    assert (
        by_tag["boundary:max:additional_cost_microdollars"].body["additional_cost_microdollars"]
        == 100_000_000
    )
    assert (
        refused_by_tag["refused:below_min:additional_cost_microdollars"].body[
            "additional_cost_microdollars"
        ]
        == -1
    )
    assert (
        refused_by_tag["refused:above_max:additional_cost_microdollars"].body[
            "additional_cost_microdollars"
        ]
        == 100_000_001
    )
    assert by_tag["boundary:min:video_duration_seconds"].body["video_duration_seconds"] == 0
    assert by_tag["boundary:max:video_duration_seconds"].body["video_duration_seconds"] == 60
    assert refused_by_tag["refused:below_min:video_duration_seconds"].body["video_duration_seconds"] == -1
    assert refused_by_tag["refused:above_max:video_duration_seconds"].body["video_duration_seconds"] == 61

    # 1. One-hour cache clamp on Terra: literal charges (2,320, 2,321, 2,321)
    #    with clamp warning firing only on over.
    c1h_under, c1h_at, c1h_over = (
        replay_bundle.by_tag[f"boundary:cache_creation_1h:{rel}"] for rel in ("under", "at", "over")
    )
    for obs, raw_1h in ((c1h_under, 99), (c1h_at, 100), (c1h_over, 101)):
        case = by_tag[obs.tag]
        assert (
            case.body["actual_input_tokens"],
            case.body["cache_creation_input_tokens"],
            case.body["cache_creation_1h_input_tokens"],
        ) == (1_000, 100, raw_1h)
        assert obs.authorization_endpoint_id == older_replay.DEFAULT_SECONDARY_ENDPOINT_ID
        assert obs.outcome_kind == "finalized_settle"
    assert (c1h_under.charge_microdollars, c1h_at.charge_microdollars, c1h_over.charge_microdollars) == (
        2_320, 2_321, 2_321
    )
    assert tuple(
        _hit(replay_bundle, o, "schemas.cache_creation_1h.clamped") for o in (c1h_under, c1h_at, c1h_over)
    ) == (False, False, True)

    # 2. Terra includes cache tokens in the prompt: after 60 reads, only
    #    40 writes can be charged, even if the provider reports a 41st.
    uc_under, uc_at, uc_over = (
        replay_bundle.by_tag[f"boundary:prompt_uncached_clamp:{rel}"] for rel in ("under", "at", "over")
    )
    for obs, cc_val in ((uc_under, 39), (uc_at, 40), (uc_over, 41)):
        case = by_tag[obs.tag]
        assert (
            case.body["actual_input_tokens"],
            case.body["cache_read_input_tokens"],
            case.body["cache_creation_input_tokens"],
        ) == (100, 60, cc_val)
        assert obs.authorization_endpoint_id == older_replay.DEFAULT_SECONDARY_ENDPOINT_ID
        assert obs.outcome_kind == "finalized_settle"
        assert _hit(replay_bundle, obs, "prompt_accounting.cache_inclusive_subtraction")
    assert (uc_under.charge_microdollars, uc_at.charge_microdollars, uc_over.charge_microdollars) == (
        118, 119, 119
    )
    # Inclusive accounting preserves total prompt tokens (100) even when uncached clamps to 0.
    for obs in (uc_under, uc_at, uc_over):
        assert obs.finalization is not None and obs.finalization.generation is not None
        assert obs.finalization.generation.tokens_prompt == 100
        assert obs.finalization.generation.cached_input_tokens == 60

    # 3. Private-tier prompt basis cap on Fugu (272,001 actual vs basis 272,000 / 272,001 / 272,002):
    #    literal charges (1,360,005, 2,720,010, 2,720,010), at vs over distinguished by tier assignment.
    pt_under, pt_at, pt_over = (
        replay_bundle.by_tag[f"boundary:price_tier_prompt:{rel}"] for rel in ("under", "at", "over")
    )
    for obs, tier_val in ((pt_under, 272_000), (pt_at, 272_001), (pt_over, 272_002)):
        case = by_tag[obs.tag]
        assert (case.body["actual_input_tokens"], case.body["price_tier_input_tokens"]) == (272_001, tier_val)
        assert obs.authorization_endpoint_id == "sakana-ai/fugu-ultra-v1.1@sakana/prepaid"
        assert obs.outcome_kind == "finalized_settle"
    assert (pt_under.charge_microdollars, pt_at.charge_microdollars, pt_over.charge_microdollars) == (
        1_360_005, 2_720_010, 2_720_010
    )
    assert tuple(
        _hit(replay_bundle, o, "stage_d.private_tier_prompt_assigned") for o in (pt_under, pt_at, pt_over)
    ) == (True, True, False)

    # 4. Fugu actual input crossing 272,000 (271,999 / 272,000 / 272,001).
    assert tuple(
        replay_bundle.by_tag[f"named:tier_272k:{rel}"].charge_microdollars
        for rel in ("under", "at", "over")
    ) == (1_359_995, 1_360_000, 2_720_010)

    # 5. Ordinary catalog hold boundary on Luna: C=33,760 vs holds (33,761, 33,760, 33,759).
    hold_cases: list[older.OlderCase] = []
    hold_obs: list[older_replay.CaseObservation] = []
    for rel, placeholder, expected_hold in (
        ("under", older.CHARGE_UNDER_HOLD, 33_761),
        ("at", older.CHARGE_AT_HOLD, 33_760),
        ("over", older.CHARGE_OVER_HOLD, 33_759),
    ):
        case = by_tag[f"boundary:hold:{rel}"]
        obs = replay_bundle.by_tag[f"boundary:hold:{rel}"]
        hold_cases.append(case)
        hold_obs.append(obs)
        assert case.hold_relation == rel and case.authorization.estimated_microdollars == placeholder
        assert obs.authorization_estimated_microdollars == expected_hold and obs.outcome_kind == "finalized_settle"
    assert len({older.signature_of(c) for c in hold_cases}) == 1
    assert tuple(o.charge_microdollars for o in hold_obs) == (33_760, 33_760, 33_760)
    assert tuple(_hit(replay_bundle, o, "hold.catalog_overrun_logged") for o in hold_obs) == (False, False, True)

    # 6. User-model hold boundary: C=120,000 vs holds (120,001, 120,000, 119,999).
    um_obs = [replay_bundle.by_tag[f"boundary:hold_user_model:{rel}"] for rel in ("under", "at", "over")]
    assert tuple(o.authorization_estimated_microdollars for o in um_obs) == (120_001, 120_000, 119_999)
    assert all(o.outcome_kind == "finalized_settle" for o in um_obs)
    assert tuple(o.charge_microdollars for o in um_obs) == (120_000, 120_000, 119_999)
    assert tuple(_hit(replay_bundle, o, "custom_model.hold_cap") for o in um_obs) == (False, False, True)
    assert tuple(o.finalization.user_model_payout_amount for o in um_obs if o.finalization is not None) == (
        84_000, 84_000, 83_999
    )
    assert tuple(_hit(replay_bundle, o, "hold.catalog_overrun_logged") for o in um_obs) == (False, False, False)

    # 7. Selector hold boundary on Polyphemus: C=5,000 vs holds (5,001, 5,000, 4,999).
    sel_obs = [replay_bundle.by_tag[f"boundary:hold_selector:{rel}"] for rel in ("under", "at", "over")]
    assert tuple(o.authorization_estimated_microdollars for o in sel_obs) == (5_001, 5_000, 4_999)
    assert all(o.outcome_kind == "finalized_settle" for o in sel_obs)
    assert tuple(o.charge_microdollars for o in sel_obs) == (5_000, 5_000, 4_999)
    assert all(_hit(replay_bundle, o, "polyphemus.hold_cap_applied") for o in sel_obs)
    assert tuple(o.charge_microdollars == o.authorization_estimated_microdollars for o in sel_obs) == (False, True, True)
    assert sel_obs[2].charge_microdollars == 4_999 < 5_000
    assert tuple(_hit(replay_bundle, o, "hold.catalog_overrun_logged") for o in sel_obs) == (False, False, False)


def test_named_examples_reach_branches_and_observable_boundaries(
    corpus: list[older.OlderCase],
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    by_tag = {case.tag: case for case in corpus}
    assert {ex.tag: ex.kind for ex in older.NAMED_EXAMPLES} == _PINNED_NAMED_EXAMPLE_KINDS
    seen_tags: set[str] = set()
    for example in older.NAMED_EXAMPLES:
        assert example.tag not in seen_tags and example.tag in by_tag, example.tag
        seen_tags.add(example.tag)
        path_part, sep, lines_part = example.location.partition(":")
        assert sep == ":" and lines_part.strip() and (_REPO_ROOT / path_part).is_file(), example.location
        assert by_tag[example.tag].authorization_requirement == example.authorization_requirement

    verified_tags: set[str] = set()

    def _expect_named(
        tag: str,
        *,
        kind: str = "settle",
        body_items: dict[str, Any],
        endpoint_id: str | None = None,
        outcome_kind: older_replay.OutcomeKind,
        charge: int | None = None,
        http_status: int | None = None,
        error_substring: str | None = None,
        exception_substring: str | None = None,
        hit_arms: tuple[str, ...] = (),
        miss_arms: tuple[str, ...] = (),
    ) -> older_replay.CaseObservation:
        verified_tags.add(tag)
        case = by_tag[tag]
        obs = replay_bundle.by_tag[tag]
        assert case.kind == kind, tag
        for key, expected_val in body_items.items():
            assert key in case.body and case.body[key] == expected_val, (tag, key, case.body)
        if endpoint_id is not None:
            assert obs.authorization_endpoint_id == endpoint_id, (tag, obs.authorization_endpoint_id)
        assert obs.outcome_kind == outcome_kind, (tag, obs.outcome_kind, obs.error_message)
        if charge is not None:
            assert obs.charge_microdollars == charge, (tag, obs.charge_microdollars, charge)
        if http_status is not None:
            assert obs.http_status == http_status and not obs.finalization_attempted, tag
        if error_substring is not None:
            assert error_substring in (obs.error_message or ""), (tag, obs.error_message)
        if exception_substring is not None:
            assert not obs.finalization_attempted, tag
            assert exception_substring in (obs.exception_message or ""), (tag, obs.exception_message)
        for arm_id in hit_arms:
            assert _hit(replay_bundle, obs, arm_id), (tag, "expected hit", arm_id)
        for arm_id in miss_arms:
            assert not _hit(replay_bundle, obs, arm_id), (tag, "expected miss", arm_id)
        return obs

    def _assert_rejection_companion(
        ok_tag: str,
        fail_tag: str,
        *,
        expected_usage_type: str = "Credits",
        expected_reservation: int | None = None,
        diff_keys: set[str],
    ) -> None:
        ok_case, fail_case = by_tag[ok_tag], by_tag[fail_tag]
        ok_obs, fail_obs = replay_bundle.by_tag[ok_tag], replay_bundle.by_tag[fail_tag]
        assert fail_obs.authorization_usage_type == expected_usage_type, fail_tag
        if expected_reservation is not None:
            assert fail_obs.authorization_additional_cost_reservation_microdollars == expected_reservation, fail_tag
        if expected_usage_type == ok_obs.authorization_usage_type:
            assert fail_case.authorization_requirement == ok_case.authorization_requirement, fail_tag
            assert fail_obs.authorization_estimated_microdollars == ok_obs.authorization_estimated_microdollars, fail_tag
            assert fail_obs.authorization_has_pricing_snapshot == ok_obs.authorization_has_pricing_snapshot, fail_tag
            assert fail_obs.authorization_has_video_pricing_snapshot == ok_obs.authorization_has_video_pricing_snapshot, fail_tag
        assert {k: v for k, v in ok_case.body.items() if k not in diff_keys} == {
            k: v for k, v in fail_case.body.items() if k not in diff_keys
        }, fail_tag

    luna = older_replay.DEFAULT_PRIMARY_ENDPOINT_ID
    terra = older_replay.DEFAULT_SECONDARY_ENDPOINT_ID
    luna_byok = older_replay.DEFAULT_PRIMARY_BYOK_ENDPOINT_ID
    fugu = "sakana-ai/fugu-ultra-v1.1@sakana/prepaid"
    haiku = "anthropic/claude-haiku-5.5@anthropic/prepaid"

    # Design receipt match and additional-cost rejection (409).
    obs_d_ok = _expect_named(
        "named:design:ok",
        body_items={"route_type": older.DESIGN_ROUTE_TYPE, "actual_input_tokens": 100, "actual_output_tokens": 50, "additional_cost_microdollars": 0},
        endpoint_id="magicpath/juice-1@juice/prepaid",
        outcome_kind="finalized_settle",
        charge=483_800,
        hit_arms=("design.receipt_match_cost",),
        miss_arms=("design.receipt_mismatch_409",),
    )
    assert obs_d_ok.finalization is not None and obs_d_ok.finalization.generation is not None
    assert (obs_d_ok.finalization.generation.tokens_prompt, obs_d_ok.finalization.generation.tokens_completion) == (100, 50)

    obs_d_fail = _expect_named(
        "named:design:fail_additional_cost",
        body_items={"route_type": older.DESIGN_ROUTE_TYPE, "actual_input_tokens": 100, "actual_output_tokens": 50, "additional_cost_microdollars": 500},
        endpoint_id="magicpath/juice-1@juice/prepaid",
        outcome_kind="http_refusal",
        http_status=409,
        error_substring="Design settlement requires a matching terminal receipt",
        hit_arms=("design.receipt_mismatch_409",),
        miss_arms=("design.receipt_match_cost",),
    )
    # Pin independent design fixture facts so additional_cost is the sole
    # distinguishing invalid input on named:design:fail_additional_cost.
    design_ok_case, design_fail_case = by_tag["named:design:ok"], by_tag["named:design:fail_additional_cost"]
    assert design_ok_case.authorization_requirement.design_job_status == "settle_due"
    assert design_fail_case.authorization_requirement.design_job_status == "settle_due"
    design_ok_fix = older_replay.build_fixture(design_ok_case, obs_d_ok.case_index)
    design_fail_fix = older_replay.build_fixture(design_fail_case, obs_d_fail.case_index)
    for fix in (design_ok_fix, design_fail_fix):
        auth, job = fix.authorization, fix.design_job
        assert job is not None and job.status == "settle_due"
        assert (job.authorization_id, job.workspace_id, job.key_hash) == (auth.id, auth.workspace_id, auth.key_hash)
        assert (job.prompt_tokens, job.completion_tokens, job.images_generated, job.cost) == (100, 50, 1, 483_800)
        assert job.held_microdollars == auth.estimated_microdollars == auth.additional_cost_reservation_microdollars == 12_500_000
    assert dataclasses.replace(design_ok_fix.authorization, id="same", credit_reservation_id="same", idempotency_key="same") == dataclasses.replace(design_fail_fix.authorization, id="same", credit_reservation_id="same", idempotency_key="same")
    assert design_ok_fix.design_job is not None and design_fail_fix.design_job is not None
    assert dataclasses.replace(design_ok_fix.design_job, id="same", authorization_id="same", provider_id="same") == dataclasses.replace(design_fail_fix.design_job, id="same", authorization_id="same", provider_id="same")
    assert {k: v for k, v in design_ok_case.body.items() if k != "additional_cost_microdollars"} == {
        k: v for k, v in design_fail_case.body.items() if k != "additional_cost_microdollars"
    }

    # Fetch frozen request fee match and additional-cost rejection.
    obs_f_ok = _expect_named(
        "named:fetch:ok",
        body_items={"route_type": older.FETCH_ROUTE_TYPE, "additional_cost_microdollars": 0},
        endpoint_id="deepseek/fetch@deepseek/prepaid",
        outcome_kind="finalized_settle",
        charge=792,
        hit_arms=("pricing.snapshot_document_dispatch",),
        miss_arms=("fetch.mismatch_400",),
    )
    assert obs_f_ok.authorization_has_pricing_snapshot is True
    assert obs_f_ok.finalization is not None and obs_f_ok.finalization.generation is not None
    assert obs_f_ok.finalization.generation.operator_cost_microdollars == 750
    obs_f_fail = _expect_named(
        "named:fetch:fail_additional_cost",
        body_items={"route_type": older.FETCH_ROUTE_TYPE, "additional_cost_microdollars": 500},
        endpoint_id="deepseek/fetch@deepseek/prepaid",
        outcome_kind="http_refusal",
        http_status=400,
        error_substring="Fetch settlement must match its frozen request fee",
        hit_arms=("fetch.mismatch_400",),
    )
    assert obs_f_fail.authorization_has_pricing_snapshot is True and obs_f_fail.authorization_estimated_microdollars == 792
    _assert_rejection_companion("named:fetch:ok", "named:fetch:fail_additional_cost", expected_reservation=0, diff_keys={"additional_cost_microdollars"})

    # Transcription and speech non-token quote match vs mismatch.
    _expect_named(
        "named:transcription:additional_cost:ok",
        body_items={"route_type": "audio.transcriptions", "additional_cost_microdollars": 5_000},
        endpoint_id="fish-audio/transcribe-1-pro@fish-audio/prepaid",
        outcome_kind="finalized_settle",
        charge=5_000,
        hit_arms=("transcription.non_token_zero_base", "additional_cost.added"),
        miss_arms=("transcription.quote_mismatch_400",),
    )
    _expect_named(
        "named:transcription:additional_cost:fail",
        body_items={"route_type": "audio.transcriptions", "additional_cost_microdollars": 5_001},
        endpoint_id="fish-audio/transcribe-1-pro@fish-audio/prepaid",
        outcome_kind="http_refusal",
        http_status=400,
        error_substring="Transcription settlement must match its frozen audio quote",
        hit_arms=("transcription.quote_mismatch_400",),
    )
    _assert_rejection_companion("named:transcription:additional_cost:ok", "named:transcription:additional_cost:fail", expected_reservation=5_000, diff_keys={"additional_cost_microdollars"})
    _expect_named(
        "named:speech:additional_cost:ok",
        body_items={"route_type": "audio.speech", "additional_cost_microdollars": 5_000},
        endpoint_id="x-ai/grok-voice-tts-1.0@grok/prepaid",
        outcome_kind="finalized_settle",
        charge=5_000,
        hit_arms=("speech.non_token_zero_base", "additional_cost.added"),
        miss_arms=("speech.quote_mismatch_400",),
    )
    _expect_named(
        "named:speech:additional_cost:fail",
        body_items={"route_type": "audio.speech", "additional_cost_microdollars": 5_001},
        endpoint_id="x-ai/grok-voice-tts-1.0@grok/prepaid",
        outcome_kind="http_refusal",
        http_status=400,
        error_substring="Speech settlement must match its frozen character quote",
        hit_arms=("speech.quote_mismatch_400",),
    )
    _assert_rejection_companion("named:speech:additional_cost:ok", "named:speech:additional_cost:fail", expected_reservation=5_000, diff_keys={"additional_cost_microdollars"})

    # Video fixed-price surcharge ok vs over-reservation.
    obs_v_ok = _expect_named(
        "named:video:additional_cost:ok",
        body_items={"route_type": "videos", "additional_cost_microdollars": 5_000},
        endpoint_id=older_replay.VIDEO_FIXED_ENDPOINT_ID,
        outcome_kind="finalized_settle",
        charge=5_000,
        hit_arms=("video.fixed_price_success", "additional_cost.added"),
    )
    obs_v_fail = _expect_named(
        "named:video:additional_cost:fail",
        body_items={"route_type": "videos", "additional_cost_microdollars": 5_001},
        endpoint_id=older_replay.VIDEO_FIXED_ENDPOINT_ID,
        outcome_kind="http_refusal",
        http_status=400,
        error_substring="additional cost exceeds the authorized reservation",
        hit_arms=("additional_cost.over_reservation_400",),
    )
    assert obs_v_ok.authorization_has_video_pricing_snapshot is True and obs_v_fail.authorization_has_video_pricing_snapshot is True
    _assert_rejection_companion("named:video:additional_cost:ok", "named:video:additional_cost:fail", expected_reservation=5_000, diff_keys={"additional_cost_microdollars"})

    # Hosted surcharges on every supported route + over-reservation, BYOK, and unsupported route.
    _expect_named(
        "named:hosted_surcharge:responses_web_search_planner:ok",
        body_items={"route_type": "responses.web_search.planner", "actual_input_tokens": 100, "actual_output_tokens": 50, "additional_cost_microdollars": 5_000},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=5_084,
        hit_arms=("additional_cost.added",),
    )
    _expect_named(
        "named:hosted_surcharge:responses_web_search_planner:fail_over_reservation",
        body_items={"route_type": "responses.web_search.planner", "actual_input_tokens": 100, "actual_output_tokens": 50, "additional_cost_microdollars": 5_001},
        endpoint_id=luna,
        outcome_kind="http_refusal",
        http_status=400,
        error_substring="additional cost exceeds the authorized reservation",
        hit_arms=("additional_cost.over_reservation_400",),
    )
    _assert_rejection_companion("named:hosted_surcharge:responses_web_search_planner:ok", "named:hosted_surcharge:responses_web_search_planner:fail_over_reservation", expected_reservation=5_000, diff_keys={"additional_cost_microdollars"})
    _expect_named(
        "named:hosted_surcharge:chat_web_search_planner:ok",
        body_items={"route_type": "chat.completions.web_search.planner", "actual_input_tokens": 100, "actual_output_tokens": 50, "additional_cost_microdollars": 5_000},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=5_084,
        hit_arms=("additional_cost.added",),
    )
    _expect_named(
        "named:hosted_surcharge:chat_web_search_planner:fail_byok",
        body_items={"route_type": "chat.completions.web_search.planner", "actual_input_tokens": 100, "actual_output_tokens": 50, "additional_cost_microdollars": 5_000},
        endpoint_id=luna_byok,
        outcome_kind="http_refusal",
        http_status=400,
        error_substring="additional cost settlement requires a Credits route",
        hit_arms=("additional_cost.byok_refused_400",),
    )
    _assert_rejection_companion("named:hosted_surcharge:chat_web_search_planner:ok", "named:hosted_surcharge:chat_web_search_planner:fail_byok", expected_usage_type="BYOK", expected_reservation=5_000, diff_keys=set())
    _expect_named(
        "named:hosted_surcharge:messages:ok",
        body_items={"route_type": "messages", "actual_input_tokens": 100, "actual_output_tokens": 50, "additional_cost_microdollars": 5_000},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=5_084,
        hit_arms=("additional_cost.added",),
    )
    _expect_named(
        "named:hosted_surcharge:images:ok",
        body_items={"route_type": "images", "additional_cost_microdollars": 5_000},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=5_000,
        hit_arms=("additional_cost.added",),
    )
    _expect_named(
        "named:hosted_surcharge:images:fail_over_reservation",
        body_items={"route_type": "images", "additional_cost_microdollars": 5_001},
        endpoint_id=luna,
        outcome_kind="http_refusal",
        http_status=400,
        error_substring="additional cost exceeds the authorized reservation",
        hit_arms=("additional_cost.over_reservation_400",),
    )
    _assert_rejection_companion("named:hosted_surcharge:images:ok", "named:hosted_surcharge:images:fail_over_reservation", expected_reservation=5_000, diff_keys={"additional_cost_microdollars"})
    obs_unsup = _expect_named(
        "named:hosted_surcharge:unsupported_route:fail",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 100, "actual_output_tokens": 50, "additional_cost_microdollars": 5_000},
        endpoint_id=luna,
        outcome_kind="http_refusal",
        http_status=400,
        error_substring="additional cost settlement requires a supported hosted tool or media route",
        hit_arms=("additional_cost.unsupported_route_400",),
    )
    assert obs_unsup.authorization_usage_type == "Credits" and obs_unsup.authorization_additional_cost_reservation_microdollars == 5_000

    # Confirm positive additional cost succeeds on every route that permits one at settle time.
    surcharge_permitted_routes = ADDITIONAL_COST_ROUTE_TYPES - {"designs"}
    positive_cost_ok_routes = {
        by_tag[tag].body.get("route_type")
        for tag in _PINNED_NAMED_EXAMPLE_KINDS
        if tag.endswith(":ok")
        and by_tag[tag].body.get("additional_cost_microdollars", 0) > 0
        and replay_bundle.by_tag[tag].outcome_kind == "finalized_settle"
    }
    assert surcharge_permitted_routes <= positive_cost_ok_routes

    # Priority tier: positive charge, minimum charge 1, true zero 0, and standard fallback when no priority tariff exists.
    _expect_named(
        "named:priority:ok",
        body_items={"route_type": "chat.completions", "service_tier": "priority", "actual_input_tokens": 1_000, "actual_output_tokens": 500},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=8_440,
        hit_arms=("service_tier.accepted", "pricing.priority_dispatch", "priority.positive_charge"),
    )
    # 250 1h cache-write tokens on Luna Priority (2x prompt 2,110,000/M = 4,220,000/M):
    # 250 * 4,220,000 / 1,000,000 = 1,055 microdollars (without 2x multiplier: 528).
    _expect_named(
        "named:priority:cache_write_1h",
        body_items={"route_type": "chat.completions", "service_tier": "priority", "actual_input_tokens": 250, "cache_creation_input_tokens": 250, "cache_creation_1h_input_tokens": 250},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=1_055,
        hit_arms=("service_tier.accepted", "pricing.priority_dispatch", "priority.positive_charge"),
    )
    _expect_named(
        "named:priority:min_charge",
        body_items={"route_type": "chat.completions", "service_tier": "priority", "actual_input_tokens": 1, "cache_read_input_tokens": 1},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=1,
        hit_arms=("service_tier.accepted", "pricing.priority_dispatch", "priority.min_charge_clamp"),
    )
    _expect_named(
        "named:priority:zero_charge",
        body_items={"route_type": "chat.completions", "service_tier": "priority", "actual_input_tokens": 0, "actual_output_tokens": 0},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=0,
        hit_arms=("service_tier.accepted", "pricing.priority_dispatch", "priority.zero_charge"),
    )
    # Model without a priority tariff settles at standard catalog rates (<= 272k tier:
    # prompt 5,275,000/M -> 100 = 528; output 31,650,000/M -> 50 = 1,583; total = 2,111).
    obs_prio_fail = _expect_named(
        "named:priority:fail_unavailable",
        body_items={"route_type": "chat.completions", "service_tier": "priority", "actual_input_tokens": 100, "actual_output_tokens": 50},
        endpoint_id="openai/gpt-5.5@openai/prepaid",
        outcome_kind="finalized_settle",
        charge=2_111,
        hit_arms=("service_tier.accepted", "pricing.live_catalog_dispatch", "pricing.standard_catalog_dispatch", "stage_d.positive_charge"),
        miss_arms=("pricing.priority_dispatch",),
    )
    assert obs_prio_fail.exception_type is None and obs_prio_fail.authorization_usage_type == "Credits"
    assert obs_prio_fail.authorization_has_pricing_snapshot is False
    assert by_tag["named:priority:fail_unavailable"].authorization_requirement.pricing_fixture == "openai_no_priority"

    # Cache lifetimes on cache-exclusive Haiku 5.5: true zero, rounds-to-zero -> 1, mixed 5m/1h.
    _expect_named(
        "named:cache_lifetime:zero",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 0, "actual_output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "cache_creation_1h_input_tokens": 0},
        endpoint_id=haiku,
        outcome_kind="finalized_settle",
        charge=0,
        hit_arms=("prompt_accounting.no_cache",),
    )
    _expect_named(
        "named:cache_lifetime:rounds_to_zero",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 0, "actual_output_tokens": 0, "cache_creation_input_tokens": 2, "cache_creation_1h_input_tokens": 1},
        endpoint_id=haiku,
        outcome_kind="finalized_settle",
        charge=1,
        hit_arms=("prompt_accounting.cache_exclusive", "stage_d.min_charge_clamp"),
    )
    obs_mixed = _expect_named(
        "named:cache_lifetime:mixed",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 1_000, "cache_read_input_tokens": 5_000, "cache_creation_input_tokens": 10_000, "cache_creation_1h_input_tokens": 4_000},
        endpoint_id=haiku,
        outcome_kind="finalized_settle",
        charge=1_794,
        hit_arms=("prompt_accounting.cache_exclusive", "stage_d.positive_charge"),
    )
    assert obs_mixed.finalization is not None and obs_mixed.finalization.generation is not None
    assert (obs_mixed.finalization.generation.tokens_prompt, obs_mixed.finalization.generation.cached_input_tokens) == (16_000, 5_000)

    # Refund benchmark contents and synthetic suppression.
    obs_rb = _expect_named(
        "named:refund:benchmark",
        kind="refund",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 1_200, "actual_output_tokens": 40, "elapsed_seconds": 1.25, "streamed": True, "error_status": 503, "error_type": "upstream_unavailable"},
        endpoint_id=luna,
        outcome_kind="finalized_refund",
        charge=0,
        hit_arms=("refund.zero_cost_reset", "refund.benchmark_built"),
    )
    assert obs_rb.finalization is not None and obs_rb.finalization.generation is None
    bench = obs_rb.finalization.refund_benchmark
    assert bench is not None
    assert (bench.model, bench.provider, bench.input_tokens, bench.elapsed_milliseconds) == ("openai/gpt-5.6-luna", "openai", 1_200, 1_250)
    assert (bench.streamed, bench.error_status, bench.error_type, bench.total_cost_microdollars) == (True, 503, "upstream_unavailable", 0)
    obs_rb2 = _expect_named(
        "named:refund:benchmark_repeat",
        kind="refund",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 1_200, "actual_output_tokens": 40, "elapsed_seconds": 1.25, "streamed": True, "error_status": 503, "error_type": "upstream_unavailable"},
        endpoint_id=luna,
        outcome_kind="finalized_refund",
        charge=0,
        hit_arms=("refund.zero_cost_reset", "refund.benchmark_built"),
    )
    assert by_tag["named:refund:benchmark_repeat"].body == by_tag["named:refund:benchmark"].body
    assert obs_rb2.finalization is not None and obs_rb2.finalization.generation is None
    bench2 = obs_rb2.finalization.refund_benchmark
    assert bench2 is not None
    assert dataclasses.replace(bench2, id=bench.id) == bench
    obs_rs = _expect_named(
        "named:refund:synthetic_skips_benchmark",
        kind="refund",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 1_200, "actual_output_tokens": 40, "elapsed_seconds": 1.25, "streamed": True, "error_status": 503, "error_type": "upstream_unavailable", "app": "TrustedRouter Synthetic"},
        endpoint_id=luna,
        outcome_kind="finalized_refund",
        charge=0,
        hit_arms=("refund.zero_cost_reset",),
        miss_arms=("refund.benchmark_built",),
    )
    assert obs_rs.finalization is not None and obs_rs.finalization.generation is None and obs_rs.finalization.refund_benchmark is None
    obs_rb_402 = _expect_named(
        "named:refund:funding_402_benchmark",
        kind="refund",
        body_items={
            "route_type": "chat.completions",
            "actual_input_tokens": 1_200,
            "actual_output_tokens": 0,
            "elapsed_seconds": 0.5,
            "streamed": False,
            "error_status": 402,
            "error_type": "provider_funding",
        },
        endpoint_id=luna,
        outcome_kind="finalized_refund",
        charge=0,
        hit_arms=("refund.zero_cost_reset", "refund.benchmark_built"),
    )
    assert obs_rb_402.finalization is not None and obs_rb_402.finalization.generation is None
    bench_402 = obs_rb_402.finalization.refund_benchmark
    assert bench_402 is not None
    assert (bench_402.model, bench_402.error_status, bench_402.error_type, bench_402.total_cost_microdollars) == (
        "openai/gpt-5.6-luna", 402, "provider_funding", 0,
    )

    # 272k context tier transition and private basis admission vs non-private ignore.
    for rel, tokens, expected_charge in (("under", 271_999, 1_359_995), ("at", 272_000, 1_360_000), ("over", 272_001, 2_720_010)):
        _expect_named(
            f"named:tier_272k:{rel}",
            body_items={"route_type": "chat.completions", "actual_input_tokens": tokens},
            endpoint_id=fugu,
            outcome_kind="finalized_settle",
            charge=expected_charge,
        )
    for rel, basis, expected_charge in (("under", 272_000, 1_500_000), ("over", 272_001, 3_000_000)):
        _expect_named(
            f"named:tier_272k:basis_admitted_{rel}",
            body_items={"route_type": "chat.completions", "actual_input_tokens": 300_000, "price_tier_input_tokens": basis},
            endpoint_id=fugu,
            outcome_kind="finalized_settle",
            charge=expected_charge,
            hit_arms=("price_tier.private_basis_admitted", "stage_d.private_tier_prompt_assigned"),
        )
    _expect_named(
        "named:tier_272k:basis_ignored_non_private",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 300_000, "price_tier_input_tokens": 272_000},
        endpoint_id=terra,
        outcome_kind="finalized_settle",
        charge=1_266_000,
        hit_arms=("price_tier.non_private_ignored",),
        miss_arms=("stage_d.private_tier_prompt_assigned",),
    )

    # Timing floor examples and leased/non-leased controls (full handoff checks live
    # in test_throughput_and_leased_control_measured).
    obs_t_below = _expect_named(
        "named:timing:floor_below",
        body_items={"route_type": "chat.completions", "actual_output_tokens": 10, "elapsed_seconds": 0.0005, "first_token_seconds": 0.0002, "streamed": True, "usage_estimated": False},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=13,
        hit_arms=("throughput.routing_state_observe",),
    )
    assert obs_t_below.finalization is not None and obs_t_below.finalization.generation is not None
    assert (obs_t_below.finalization.generation.elapsed_milliseconds, obs_t_below.finalization.generation.first_token_milliseconds) == (1, 1)
    assert obs_t_below.finalization.generation.speed_tokens_per_second == pytest.approx(10_000.0)
    assert len(obs_t_below.routing_observations) == 1
    assert obs_t_below.routing_observations[0].latency == pytest.approx(0.0002)
    assert obs_t_below.routing_observations[0].throughput == pytest.approx(9 / 0.0003)

    obs_t_at = _expect_named(
        "named:timing:floor_at",
        body_items={"route_type": "chat.completions", "actual_output_tokens": 10, "elapsed_seconds": 0.001, "first_token_seconds": 0.001, "streamed": True, "usage_estimated": False},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=13,
        miss_arms=("throughput.routing_state_observe",),
    )
    assert obs_t_at.finalization is not None and obs_t_at.finalization.generation is not None
    assert (obs_t_at.finalization.generation.elapsed_milliseconds, obs_t_at.finalization.generation.first_token_milliseconds) == (1, 1)
    assert obs_t_at.routing_observations == ()

    obs_t_above = _expect_named(
        "named:timing:floor_above",
        body_items={"route_type": "chat.completions", "actual_output_tokens": 10, "elapsed_seconds": 0.003, "first_token_seconds": 0.002, "streamed": True, "usage_estimated": False},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=13,
        hit_arms=("throughput.routing_state_observe",),
    )
    assert obs_t_above.finalization is not None and obs_t_above.finalization.generation is not None
    assert (obs_t_above.finalization.generation.elapsed_milliseconds, obs_t_above.finalization.generation.first_token_milliseconds) == (3, 2)
    assert len(obs_t_above.routing_observations) == 1
    assert obs_t_above.routing_observations[0].latency == pytest.approx(0.002)
    assert obs_t_above.routing_observations[0].throughput == pytest.approx(9_000.0)

    _expect_named(
        "named:timing:elapsed_equal_first_token",
        body_items={"route_type": "chat.completions", "actual_output_tokens": 10, "elapsed_seconds": 0.5, "first_token_seconds": 0.5, "streamed": True, "usage_estimated": False},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=13,
        miss_arms=("throughput.routing_state_observe",),
    )
    _expect_named(
        "named:timing:elapsed_before_first_token",
        body_items={"route_type": "chat.completions", "actual_output_tokens": 10, "elapsed_seconds": 0.25, "first_token_seconds": 0.5, "streamed": True, "usage_estimated": False},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=13,
        miss_arms=("throughput.routing_state_observe",),
    )
    _expect_named(
        "named:timing:non_leased_control",
        body_items={"route_type": "chat.completions", "actual_output_tokens": 250, "elapsed_seconds": 1.5, "first_token_seconds": 0.25, "streamed": True, "usage_estimated": False},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=317,
        hit_arms=("throughput.routing_state_observe",),
        miss_arms=("leased.handoff_early_return",),
    )
    _expect_named(
        "named:timing:leased_control",
        body_items={"route_type": "chat.completions", "actual_output_tokens": 250, "elapsed_seconds": 1.5, "first_token_seconds": 0.25, "streamed": True, "usage_estimated": False},
        endpoint_id=luna,
        outcome_kind="leased_handoff",
        charge=317,
        hit_arms=("leased.handoff_early_return",),
        miss_arms=("throughput.routing_state_observe",),
    )
    obs_leased_refund = _expect_named(
        "named:leased:refund",
        kind="refund",
        body_items={
            "route_type": "chat.completions",
            "actual_input_tokens": 1_200,
            "actual_output_tokens": 40,
            "elapsed_seconds": 1.25,
            "streamed": True,
            "error_status": 503,
            "error_type": "upstream_unavailable",
        },
        endpoint_id=luna,
        outcome_kind="leased_handoff",
        charge=0,
        hit_arms=("refund.zero_cost_reset", "refund.benchmark_built", "leased.handoff_early_return"),
    )
    assert obs_leased_refund.leased_handoff is not None
    assert obs_leased_refund.leased_handoff.success is False and obs_leased_refund.leased_handoff.generation is None
    leased_bench = obs_leased_refund.leased_handoff.refund_benchmark
    assert leased_bench is not None
    assert (leased_bench.model, leased_bench.provider, leased_bench.input_tokens, leased_bench.elapsed_milliseconds) == (
        "openai/gpt-5.6-luna", "openai", 1_200, 1_250,
    )
    assert (leased_bench.streamed, leased_bench.error_status, leased_bench.error_type, leased_bench.total_cost_microdollars) == (
        True, 503, "upstream_unavailable", 0,
    )

    # Asymmetric already-finalized replay (frozen model, provider, usage type, and region differ
    # from authorization), already-refunded and reaped_snapshot replays, mixed-funding BYOK fallback,
    # and internal-surface settle carrying the refill workspace.
    obs_asym_replay = _expect_named(
        "named:replay:asymmetric_settled",
        body_items={"route_type": "chat.completions"},
        endpoint_id=luna,
        outcome_kind="already_finalized",
        charge=100,
        hit_arms=("replay.already_settled",),
    )
    assert obs_asym_replay.authorization_model_id == "openai/gpt-5.6-luna"
    assert obs_asym_replay.authorization_usage_type == "Credits"
    assert obs_asym_replay.selected_model_id == "anthropic/claude-haiku-5.5"
    assert obs_asym_replay.selected_provider == "anthropic"
    assert obs_asym_replay.response_usage_type == "BYOK"
    assert obs_asym_replay.response_region == "europe-west4"
    assert (
        obs_asym_replay.response_settled,
        obs_asym_replay.response_already_settled,
        obs_asym_replay.response_finalization_outcome,
        obs_asym_replay.response_cost,
    ) == (True, True, "settled", 0.0001)
    assert not obs_asym_replay.finalization_attempted

    obs_refund_replay = _expect_named(
        "named:replay:refunded",
        kind="refund",
        body_items={"route_type": "chat.completions"},
        endpoint_id=luna,
        outcome_kind="already_finalized",
        charge=0,
        hit_arms=("replay.already_settled",),
    )
    assert (
        obs_refund_replay.response_settled,
        obs_refund_replay.response_already_settled,
        obs_refund_replay.response_finalization_outcome,
        obs_refund_replay.response_cost,
    ) == (False, True, "refunded", 0.0)
    assert not obs_refund_replay.finalization_attempted

    obs_reaped_replay = _expect_named(
        "named:replay:reaped_snapshot",
        body_items={"route_type": "chat.completions"},
        endpoint_id=luna,
        outcome_kind="already_finalized",
        charge=4_321,
        hit_arms=("replay.already_settled",),
    )
    assert (
        obs_reaped_replay.response_settled,
        obs_reaped_replay.response_already_settled,
        obs_reaped_replay.response_disposition,
        obs_reaped_replay.response_finalization_outcome,
        obs_reaped_replay.response_cost,
    ) == (True, True, "reaped_snapshot", "reaped_snapshot", 0.004321)
    assert not obs_reaped_replay.finalization_attempted

    obs_zero_settled_replay = _expect_named(
        "named:replay:zero_cost_settled",
        body_items={"route_type": "chat.completions"},
        endpoint_id=luna,
        outcome_kind="already_finalized",
        charge=0,
        hit_arms=("replay.already_settled",),
    )
    assert (
        obs_zero_settled_replay.response_settled,
        obs_zero_settled_replay.response_already_settled,
        obs_zero_settled_replay.response_disposition,
        obs_zero_settled_replay.response_finalization_outcome,
        obs_zero_settled_replay.response_cost,
        obs_zero_settled_replay.response_generation_id,
        obs_zero_settled_replay.response_usage_type,
        obs_zero_settled_replay.response_input_tokens,
        obs_zero_settled_replay.response_output_tokens,
    ) == (
        True,
        True,
        "already_finalized",
        "settled",
        0.0,
        f"gen-prior-{obs_zero_settled_replay.case_index}",
        "Credits",
        120,
        45,
    )
    assert not obs_zero_settled_replay.finalization_attempted

    assert older_replay.build_fixture(by_tag["named:replay:missing_outcome"], 0).authorization.finalization_outcome is None
    obs_missing_outcome = _expect_named(
        "named:replay:missing_outcome",
        body_items={"route_type": "chat.completions"},
        endpoint_id=luna,
        outcome_kind="already_finalized",
        hit_arms=("replay.already_settled",),
    )
    assert (
        obs_missing_outcome.response_settled,
        obs_missing_outcome.response_already_settled,
        obs_missing_outcome.response_disposition,
        obs_missing_outcome.response_finalization_outcome,
        obs_missing_outcome.charge_microdollars,
        obs_missing_outcome.response_cost,
        obs_missing_outcome.response_generation_id,
    ) == (False, True, "already_finalized", "pending", None, None, None)
    assert not obs_missing_outcome.finalization_attempted

    um_sentinel = f"{older_replay.DEFAULT_USER_MODEL_ID}@trustedrouter/credits"
    obs_um_refund_replay = _expect_named(
        "named:replay:user_model_refunded",
        kind="refund",
        body_items={"route_type": "chat.completions"},
        endpoint_id=um_sentinel,
        outcome_kind="already_finalized",
        charge=0,
        hit_arms=("replay.already_settled",),
    )
    assert not obs_um_refund_replay.finalization_attempted
    um_replay_calls = replay_bundle.named_calls[obs_um_refund_replay.tag]
    um_replay_rel = [c for c in um_replay_calls if c["call"] == "gateway.release_user_model_slot"]
    assert len(um_replay_rel) == 1 and um_replay_rel[0]["args"]["model_id"] == older_replay.DEFAULT_USER_MODEL_ID
    assert um_replay_rel[0]["args"]["authorization_id"] == obs_um_refund_replay.authorization_id
    assert not any(c["call"] == "gateway.record_user_model_gateway_result" for c in um_replay_calls)

    obs_byok_ok = _expect_named(
        "named:byok:settle_ok",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 1_000, "actual_output_tokens": 500},
        endpoint_id=older_replay.DEFAULT_PRIMARY_BYOK_ENDPOINT_ID,
        outcome_kind="finalized_settle",
        charge=844,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_byok_ok.authorization_usage_type == "BYOK"
    assert obs_byok_ok.selected_endpoint_id == older_replay.DEFAULT_PRIMARY_BYOK_ENDPOINT_ID
    assert (obs_byok_ok.response_usage_type, obs_byok_ok.response_limit_usage_type) == ("BYOK", "BYOK")

    obs_mixed_funding = _expect_named(
        "named:mixed_funding:byok_fallback",
        body_items={
            "route_type": "chat.completions",
            "selected_endpoint": older.OTHER_ENDPOINT,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=8_440,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_mixed_funding.authorization_usage_type == "Credits"
    assert obs_mixed_funding.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
    assert (obs_mixed_funding.response_usage_type, obs_mixed_funding.response_limit_usage_type) == ("BYOK", "Credits")
    mixed_bg_calls = replay_bundle.named_calls[obs_mixed_funding.tag]
    assert not any(c["call"] == "gateway._schedule_auto_refill" for c in mixed_bg_calls)
    mixed_followups = [c for c in mixed_bg_calls if c["call"] == "gateway._schedule_successful_settle_followups"]
    assert len(mixed_followups) == 1 and mixed_followups[0]["args"]["background_tasks"] == {"__ref__": "replay_background_tasks"}

    obs_mixed_model = _expect_named(
        "named:mixed_funding:byok_fallback_model",
        body_items={
            "route_type": "chat.completions",
            "selected_model": older.OTHER_MODEL,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=8_440,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_mixed_model.authorization_usage_type == "Credits"
    assert obs_mixed_model.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
    assert (obs_mixed_model.response_usage_type, obs_mixed_model.response_limit_usage_type) == ("BYOK", "Credits")

    obs_mixed_alias = _expect_named(
        "named:mixed_funding:byok_fallback_endpoint_alias",
        body_items={
            "route_type": "chat.completions",
            "endpoint": older.OTHER_ENDPOINT,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=8_440,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_mixed_alias.authorization_usage_type == "Credits"
    assert obs_mixed_alias.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
    assert (obs_mixed_alias.response_usage_type, obs_mixed_alias.response_limit_usage_type) == ("BYOK", "Credits")

    obs_mixed_refund = _expect_named(
        "named:mixed_funding:byok_fallback_refund",
        kind="refund",
        body_items={
            "route_type": "chat.completions",
            "selected_endpoint": older.OTHER_ENDPOINT,
            "error_status": 402,
            "error_type": "provider_error",
        },
        endpoint_id=luna,
        outcome_kind="finalized_refund",
        charge=0,
        hit_arms=("refund.zero_cost_reset", "refund.benchmark_built"),
    )
    assert obs_mixed_refund.authorization_usage_type == "Credits"
    assert obs_mixed_refund.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
    assert (obs_mixed_refund.response_usage_type, obs_mixed_refund.response_limit_usage_type) == ("BYOK", "Credits")

    obs_mixed_precedence = _expect_named(
        "named:mixed_funding:primary_endpoint_overrides_model",
        body_items={
            "route_type": "chat.completions",
            "selected_endpoint": older.FIRST_ENDPOINT,
            "selected_model": older.OTHER_MODEL,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=844,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_mixed_precedence.authorization_usage_type == "Credits"
    assert obs_mixed_precedence.selected_endpoint_id == luna
    assert (obs_mixed_precedence.response_usage_type, obs_mixed_precedence.response_limit_usage_type) == ("Credits", "Credits")

    obs_ws_ep = _expect_named(
        "named:mixed_funding:whitespace_selected_endpoint_alias",
        body_items={
            "route_type": "chat.completions",
            "selected_endpoint": "   ",
            "endpoint": older.OTHER_ENDPOINT,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=8_440,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_ws_ep.authorization_usage_type == "Credits"
    assert obs_ws_ep.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
    assert (obs_ws_ep.response_usage_type, obs_ws_ep.response_limit_usage_type) == ("BYOK", "Credits")

    obs_ws_model = _expect_named(
        "named:mixed_funding:whitespace_selected_model_alias",
        body_items={
            "route_type": "chat.completions",
            "selected_model": "   ",
            "model": older.OTHER_MODEL,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=8_440,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_ws_model.authorization_usage_type == "Credits"
    assert obs_ws_model.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
    assert (obs_ws_model.response_usage_type, obs_ws_model.response_limit_usage_type) == ("BYOK", "Credits")

    obs_lit_ep = _expect_named(
        "named:mixed_funding:literal_secondary_endpoint",
        body_items={
            "route_type": "chat.completions",
            "selected_endpoint": older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=8_440,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_lit_ep.authorization_usage_type == "Credits"
    assert obs_lit_ep.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
    assert (obs_lit_ep.response_usage_type, obs_lit_ep.response_limit_usage_type) == ("BYOK", "Credits")

    obs_lit_model = _expect_named(
        "named:mixed_funding:literal_secondary_model",
        body_items={
            "route_type": "chat.completions",
            "selected_model": "openai/gpt-5.6-terra",
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=8_440,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_lit_model.authorization_usage_type == "Credits"
    assert obs_lit_model.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
    assert (obs_lit_model.response_usage_type, obs_lit_model.response_limit_usage_type) == ("BYOK", "Credits")

    obs_lit_prec = _expect_named(
        "named:mixed_funding:primary_endpoint_overrides_literal_model",
        body_items={
            "route_type": "chat.completions",
            "selected_endpoint": older.FIRST_ENDPOINT,
            "selected_model": "openai/gpt-5.6-terra",
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=844,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_lit_prec.authorization_usage_type == "Credits"
    assert obs_lit_prec.selected_endpoint_id == luna
    assert (obs_lit_prec.response_usage_type, obs_lit_prec.response_limit_usage_type) == ("Credits", "Credits")

    obs_model_byok_to_cred = _expect_named(
        "named:mixed_funding:model_only_byok_to_credits",
        body_items={
            "route_type": "chat.completions",
            "selected_endpoint": older.OTHER_ENDPOINT,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna_byok,
        outcome_kind="finalized_settle",
        charge=8_440,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_model_byok_to_cred.authorization_usage_type == "BYOK"
    assert obs_model_byok_to_cred.selected_endpoint_id == terra
    assert (obs_model_byok_to_cred.response_usage_type, obs_model_byok_to_cred.response_limit_usage_type) == ("Credits", "BYOK")

    obs_model_cred_to_byok = _expect_named(
        "named:mixed_funding:model_only_credits_to_byok",
        body_items={
            "route_type": "chat.completions",
            "selected_endpoint": older.OTHER_ENDPOINT,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=8_440,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_model_cred_to_byok.authorization_usage_type == "Credits"
    assert obs_model_cred_to_byok.selected_endpoint_id == older_replay.DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
    assert (obs_model_cred_to_byok.response_usage_type, obs_model_cred_to_byok.response_limit_usage_type) == ("BYOK", "Credits")

    funding_calls = {"routing_state.hold_provider_funding", "routing_state.release_provider_funding"}
    byok_no_funding_tags = {
        tag
        for tag in _PINNED_NAMED_EXAMPLE_KINDS
        if replay_bundle.by_tag[tag].outcome_kind in ("finalized_settle", "finalized_refund")
        and replay_bundle.by_tag[tag].response_usage_type == "BYOK"
        and not by_tag[tag].body.get("route_failures")
    }
    assert {
        obs_byok_ok.tag,
        obs_mixed_funding.tag,
        obs_mixed_model.tag,
        obs_mixed_alias.tag,
        obs_mixed_refund.tag,
        obs_ws_ep.tag,
        obs_ws_model.tag,
        obs_lit_ep.tag,
        obs_lit_model.tag,
        obs_model_cred_to_byok.tag,
    } <= byok_no_funding_tags
    for tag in sorted(byok_no_funding_tags):
        assert not any(c["call"] in funding_calls for c in replay_bundle.named_calls[tag]), tag

    obs_req_id = _expect_named(
        "named:request_id:padded_whitespace",
        body_items={
            "route_type": "chat.completions",
            "request_id": "  req-valid  ",
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=844,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_req_id.finalization is not None and obs_req_id.finalization.generation is not None
    assert obs_req_id.finalization.generation.request_id == "req-valid"

    obs_req_same_auth = _expect_named(
        "named:request_id:equals_authorization_id",
        body_items={
            "route_type": "chat.completions",
            "request_id": older.EQUAL_REQUEST_AUTH_ID,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=844,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_req_same_auth.finalization is not None and obs_req_same_auth.finalization.generation is not None
    assert obs_req_same_auth.finalization.generation.request_id == obs_req_same_auth.authorization_id == older.EQUAL_REQUEST_AUTH_ID

    obs_req_lit_auth = _expect_named(
        "named:request_id:literal_auth_placeholder",
        body_items={
            "route_type": "chat.completions",
            "request_id": older.AUTH_ID,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=844,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_req_lit_auth.finalization is not None and obs_req_lit_auth.finalization.generation is not None
    assert obs_req_lit_auth.finalization.generation.request_id == older.AUTH_ID

    obs_req_lit_model = _expect_named(
        "named:request_id:literal_first_model_placeholder",
        body_items={
            "route_type": "chat.completions",
            "request_id": older.FIRST_MODEL,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=844,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert obs_req_lit_model.finalization is not None and obs_req_lit_model.finalization.generation is not None
    assert obs_req_lit_model.finalization.generation.request_id == older.FIRST_MODEL

    # Luna standard <= 272k: 1,000 * 211,000/1M + 500 * 1,266,000/1M = 211 + 633 = 844 ($0.000844).
    obs_refill = _expect_named(
        "named:internal_surface:refill",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 1_000, "actual_output_tokens": 500},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=844,
        hit_arms=("pricing.live_catalog_dispatch",),
    )
    assert type(obs_refill.response_cost) is float and obs_refill.response_cost == 0.000844
    assert obs_refill.finalization is not None
    assert obs_refill.finalization.intent_auto_refill_workspace_id == older_replay.DEFAULT_WORKSPACE_ID
    prio_combined = replay_bundle.by_tag["named:priority:ok"]
    assert prio_combined.finalization is not None
    assert prio_combined.finalization.intent_auto_refill_workspace_id is None

    # Targeted post-commit helper paths: recording background queue, scheduled and direct
    # inline broadcast drain, user-model 503 vs caller-disconnect refunds, and root app_id stripping.
    obs_bg = _expect_named(
        "named:helpers:background_queue_scheduled_drain",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 1_000, "actual_output_tokens": 500},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=844,
    )
    bg_calls = replay_bundle.named_calls[obs_bg.tag]
    refill_calls = [c for c in bg_calls if c["call"] == "gateway._schedule_auto_refill"]
    followup_calls = [c for c in bg_calls if c["call"] == "gateway._schedule_successful_settle_followups"]
    add_task_calls = [c for c in bg_calls if c["call"] == "background_tasks.add_task"]
    assert len(refill_calls) == 1 and refill_calls[0]["args"]["background_tasks"] == {"__ref__": "replay_background_tasks"}
    assert len(followup_calls) == 1 and followup_calls[0]["args"]["background_tasks"] == {"__ref__": "replay_background_tasks"}
    assert len(add_task_calls) == 1
    assert add_task_calls[0]["args"]["task"] == "gateway.drain_broadcast_queue"
    assert add_task_calls[0]["args"]["args"]["settings"]["__settings__"]["broadcast_inline_drain_enabled"] is True
    assert not any(c["call"] == "gateway.drain_broadcast_queue" for c in bg_calls)

    obs_drain = _expect_named(
        "named:helpers:inline_drain_direct",
        body_items={"route_type": "chat.completions", "actual_input_tokens": 1_000, "actual_output_tokens": 500},
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=844,
    )
    drain_calls = replay_bundle.named_calls[obs_drain.tag]
    direct_drain = [c for c in drain_calls if c["call"] == "gateway.drain_broadcast_queue"]
    assert len(direct_drain) == 1
    assert direct_drain[0]["args"]["settings"]["__settings__"]["broadcast_inline_drain_enabled"] is True
    assert not any(c["call"] == "background_tasks.add_task" for c in drain_calls)

    obs_um_503 = _expect_named(
        "named:user_model:refund_503",
        kind="refund",
        body_items={"route_type": "chat.completions", "error_status": 503, "error_type": "upstream_unavailable"},
        endpoint_id=um_sentinel,
        outcome_kind="finalized_refund",
        charge=0,
    )
    um_503_calls = replay_bundle.named_calls[obs_um_503.tag]
    um_503_rel = [c for c in um_503_calls if c["call"] == "gateway.release_user_model_slot"]
    um_503_rec = [c for c in um_503_calls if c["call"] == "gateway.record_user_model_gateway_result"]
    assert len(um_503_rel) == 1 and um_503_rel[0]["args"]["model_id"] == older_replay.DEFAULT_USER_MODEL_ID
    assert um_503_rel[0]["args"]["authorization_id"] == obs_um_503.authorization_id
    assert len(um_503_rec) == 1 and um_503_rec[0]["args"]["model_id"] == older_replay.DEFAULT_USER_MODEL_ID
    assert um_503_rec[0]["args"]["success"] is False

    obs_um_disc = _expect_named(
        "named:user_model:refund_caller_disconnect",
        kind="refund",
        body_items={"route_type": "chat.completions", "error_status": 502, "error_type": "client_closed"},
        endpoint_id=um_sentinel,
        outcome_kind="finalized_refund",
        charge=0,
    )
    um_disc_calls = replay_bundle.named_calls[obs_um_disc.tag]
    um_disc_rel = [c for c in um_disc_calls if c["call"] == "gateway.release_user_model_slot"]
    um_disc_rec = [c for c in um_disc_calls if c["call"] == "gateway.record_user_model_gateway_result"]
    assert len(um_disc_rel) == 1 and um_disc_rel[0]["args"]["model_id"] == older_replay.DEFAULT_USER_MODEL_ID
    assert um_disc_rel[0]["args"]["authorization_id"] == obs_um_disc.authorization_id
    assert um_disc_rec == []

    obs_um_timeout = _expect_named(
        "named:user_model:refund_timeout_no_status",
        kind="refund",
        body_items={"route_type": "chat.completions", "error_type": "timeout"},
        endpoint_id=um_sentinel,
        outcome_kind="finalized_refund",
        charge=0,
    )
    um_timeout_calls = replay_bundle.named_calls[obs_um_timeout.tag]
    um_timeout_rel = [c for c in um_timeout_calls if c["call"] == "gateway.release_user_model_slot"]
    um_timeout_rec = [c for c in um_timeout_calls if c["call"] == "gateway.record_user_model_gateway_result"]
    assert len(um_timeout_rel) == 1 and um_timeout_rel[0]["args"]["model_id"] == older_replay.DEFAULT_USER_MODEL_ID
    assert um_timeout_rel[0]["args"]["authorization_id"] == obs_um_timeout.authorization_id
    assert len(um_timeout_rec) == 1 and um_timeout_rec[0]["args"]["model_id"] == older_replay.DEFAULT_USER_MODEL_ID
    assert um_timeout_rec[0]["args"]["success"] is False

    obs_app_id = _expect_named(
        "named:broadcast:strip_root_app_id",
        body_items={
            "route_type": "chat.completions",
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 500,
            "app_id": "forged-caller-app",
        },
        endpoint_id=luna,
        outcome_kind="finalized_settle",
        charge=844,
    )
    bcast_calls = [
        c for c in replay_bundle.named_calls[obs_app_id.tag] if c["call"] == "gateway.enqueue_metadata_broadcast"
    ]
    assert len(bcast_calls) == 1
    assert "app_id" not in bcast_calls[0]["args"]["settle_body"]

    assert verified_tags == set(_PINNED_NAMED_EXAMPLE_KINDS)


def test_catalog_change_measured_on_both_pricing_paths() -> None:
    luna_id = older_replay.DEFAULT_PRIMARY_ENDPOINT_ID
    original_ep = MODEL_ENDPOINTS[luna_id]
    base_body = {
        "authorization_id": older.AUTH_ID,
        "route_type": "chat.completions",
        "actual_input_tokens": 100_000,
        "actual_output_tokens": 10_000,
    }
    with_snap_case = older._case_from_body(
        dict(base_body),
        tag="catalog_change:with_snapshot",
        authorization_requirement=older.AuthorizationRequirement(pricing_snapshot="required"),
    )
    no_snap_case = older._case_from_body(
        dict(base_body),
        tag="catalog_change:without_snapshot",
        authorization_requirement=older.AuthorizationRequirement(pricing_snapshot="none"),
    )
    unauth_case = older._case_from_body(
        {**base_body, "selected_endpoint": older.UNAUTHORIZED_ENDPOINT},
        tag="catalog_change:unauthorized_selection",
        authorization_requirement=older.AuthorizationRequirement(pricing_snapshot="required"),
    )

    # Freeze authorization fixtures BEFORE mutating MODEL_ENDPOINTS so snapshots
    # carry the authorization-time tariff.
    frozen_with_snap = older_replay.build_fixture(with_snap_case, 900_001)
    frozen_no_snap = older_replay.build_fixture(no_snap_case, 900_002)
    frozen_unauth = older_replay.build_fixture(unauth_case, 900_003)
    assert frozen_with_snap.authorization.pricing_snapshot is not None
    assert frozen_no_snap.authorization.pricing_snapshot is None

    def _scaled_tier(tier: Any, factor: int) -> Any:
        return dataclasses.replace(
            tier,
            prompt_price_microdollars_per_million_tokens=tier.prompt_price_microdollars_per_million_tokens * factor,
            completion_price_microdollars_per_million_tokens=tier.completion_price_microdollars_per_million_tokens * factor,
            prompt_cached_price_microdollars_per_million_tokens=(
                tier.prompt_cached_price_microdollars_per_million_tokens * factor
                if tier.prompt_cached_price_microdollars_per_million_tokens is not None
                else None
            ),
        )

    repriced_ep = dataclasses.replace(
        original_ep,
        prompt_price_microdollars_per_million_tokens=original_ep.prompt_price_microdollars_per_million_tokens * 10,
        completion_price_microdollars_per_million_tokens=original_ep.completion_price_microdollars_per_million_tokens * 10,
        published_prompt_price_microdollars_per_million_tokens=original_ep.published_prompt_price_microdollars_per_million_tokens * 10,
        published_completion_price_microdollars_per_million_tokens=original_ep.published_completion_price_microdollars_per_million_tokens * 10,
        price_tiers=tuple(_scaled_tier(t, 10) for t in original_ep.price_tiers),
        published_price_tiers=tuple(_scaled_tier(t, 10) for t in original_ep.published_price_tiers),
    )

    original_items = list(MODEL_ENDPOINTS.items())
    original_index = list(MODEL_ENDPOINTS).index(luna_id)
    watched = _watched_targets()

    try:
        # 1. Repriced 10x in settlement catalog: frozen snapshot honors 33,760;
        #    live catalog without snapshot settles at 337,600.
        MODEL_ENDPOINTS[luna_id] = repriced_ep
        repriced_fixtures = {with_snap_case.tag: frozen_with_snap, no_snap_case.tag: frozen_no_snap}
        repriced_bundle = older_replay.replay_cases(
            [with_snap_case, no_snap_case],
            watched=watched,
            fixture_builder=lambda case, _i: repriced_fixtures[case.tag],
        )
        obs_snap = repriced_bundle.by_tag[with_snap_case.tag]
        obs_live = repriced_bundle.by_tag[no_snap_case.tag]
        assert obs_snap.outcome_kind == "finalized_settle" and obs_snap.charge_microdollars == 33_760
        assert _hit(repriced_bundle, obs_snap, "pricing.snapshot_document_dispatch")
        assert not _hit(repriced_bundle, obs_snap, "pricing.live_catalog_dispatch")
        assert obs_live.outcome_kind == "finalized_settle" and obs_live.charge_microdollars == 337_600
        assert _hit(repriced_bundle, obs_live, "pricing.live_catalog_dispatch")
        assert not _hit(repriced_bundle, obs_live, "pricing.snapshot_document_dispatch")

        # 2. Authorized endpoint genuinely absent from settlement catalog:
        #    current handler refuses with retryable 503 and Retry-After: 1 on BOTH paths.
        del MODEL_ENDPOINTS[luna_id]
        missing_bundle = older_replay.replay_cases(
            [with_snap_case, no_snap_case],
            watched=watched,
            fixture_builder=lambda case, _i: repriced_fixtures[case.tag],
        )
        expected_503_response: dict[str, Any] = {
            "exception_class": "ExpectedHTTPException",
            "status": 503,
            "headers": [["Retry-After", "1"]],
            "body": {
                "error": {
                    "code": 503,
                    "message": "Persistent storage is temporarily unavailable; retry.",
                    "type": "service_unavailable",
                    "source": "router",
                }
            },
        }
        for tag in (with_snap_case.tag, no_snap_case.tag):
            obs = missing_bundle.by_tag[tag]
            assert obs.outcome_kind == "http_refusal" and obs.http_status == 503, tag
            assert not obs.finalization_attempted, tag
            assert _hit(missing_bundle, obs, "selection.missing_in_catalog_503")
            expected_record: dict[str, Any] = {
                "tag": tag,
                "outcome_kind": "http_refusal",
                "observed_signature": obs.declared_signature,
                "response": expected_503_response,
                "exception": None,
                "calls": [],
            }
            assert obs.digest == older_replay.digest_canonical_record(expected_record), tag
        missing_arm = next(arm for arm in _DECISION_INVENTORY if arm.decision_id == "selection.missing_in_catalog_503")
        _assert_decision_arm_witnessed(missing_arm, missing_bundle, _resolve_obligation_cases(missing_arm, missing_bundle))
    finally:
        MODEL_ENDPOINTS.clear()
        MODEL_ENDPOINTS.update(original_items)

    assert list(MODEL_ENDPOINTS) == [key for key, _ in original_items]
    assert list(MODEL_ENDPOINTS).index(luna_id) == original_index

    # 3. Unauthorized endpoint selection returns 400 without attempting finalization.
    unauth_bundle = older_replay.replay_cases(
        [unauth_case],
        watched=watched,
        fixture_builder=lambda _c, _i: frozen_unauth,
    )
    obs_unauth = unauth_bundle.by_tag[unauth_case.tag]
    assert obs_unauth.outcome_kind == "http_refusal" and obs_unauth.http_status == 400
    assert not obs_unauth.finalization_attempted
    assert _hit(unauth_bundle, obs_unauth, "selection.unauthorized_400_raise")
    assert "selected endpoint was not authorized" in (obs_unauth.error_message or "")


def test_throughput_and_leased_control_measured(
    corpus: list[older.OlderCase],
    replay_bundle: older_replay.ReplayBundle,
) -> None:
    by_tag = {case.tag: case for case in corpus}
    non_leased_case = by_tag["named:timing:non_leased_control"]
    leased_case = by_tag["named:timing:leased_control"]
    assert non_leased_case.body == leased_case.body
    assert non_leased_case.authorization_requirement.leased is False
    assert leased_case.authorization_requirement.leased is True

    non_leased = replay_bundle.by_tag["named:timing:non_leased_control"]
    leased = replay_bundle.by_tag["named:timing:leased_control"]
    assert non_leased.outcome_kind == "finalized_settle"
    assert _hit(replay_bundle, non_leased, "throughput.routing_state_observe")
    assert not _hit(replay_bundle, non_leased, "leased.handoff_early_return")
    assert len(non_leased.routing_observations) == 1
    ro = non_leased.routing_observations[0]
    assert (ro.endpoint_id, ro.region) == (older_replay.DEFAULT_PRIMARY_ENDPOINT_ID, older_replay.DEFAULT_REGION)
    assert ro.latency == pytest.approx(0.25)
    assert ro.throughput == pytest.approx((250 - 1) / (1.5 - 0.25))
    assert non_leased.finalization is not None and non_leased.finalization.generation is not None
    assert (non_leased.finalization.generation.elapsed_milliseconds, non_leased.finalization.generation.first_token_milliseconds) == (1_500, 250)
    assert non_leased.finalization.generation.speed_tokens_per_second == pytest.approx(250 / 1.5)

    assert leased.outcome_kind == "leased_handoff"
    assert _hit(replay_bundle, leased, "leased.handoff_early_return")
    assert not _hit(replay_bundle, leased, "throughput.routing_state_observe")
    assert leased.routing_observations == ()
    assert leased.leased_handoff is not None and leased.leased_handoff.generation is not None
    assert leased.leased_handoff.actual_cost == non_leased.charge_microdollars == 317
    assert leased.leased_handoff.generation.speed_tokens_per_second == pytest.approx(250 / 1.5)

    # Equal and reversed timings must never emit a routing observation.
    for tag in ("named:timing:floor_at", "named:timing:elapsed_equal_first_token", "named:timing:elapsed_before_first_token"):
        obs = replay_bundle.by_tag[tag]
        assert obs.outcome_kind == "finalized_settle" and obs.routing_observations == (), tag
        assert not _hit(replay_bundle, obs, "throughput.routing_state_observe"), tag


# -- inverse: case_for(signature) --------------------------------------------


def test_case_for_round_trips_every_generated_case(
    corpus: list[older.OlderCase],
    corpus_signatures: list[str],
) -> None:
    seen: set[str] = set()
    for case, sig in zip(corpus, corpus_signatures, strict=True):
        if sig in seen:
            continue
        seen.add(sig)
        rebuilt = older.case_for(sig)
        assert older.signature_of(rebuilt) == sig, (case.tag, sig)


@pytest.mark.parametrize(
    "signature",
    [
        _make_signature(),
        _make_signature(kind="refund", again=1, extra=1),
        _make_signature(endpoint="first", overrides={"endpoint": "p"}),
        _make_signature(endpoint="other", overrides={"endpoint": "p", "selected_endpoint": "n"}),
        _make_signature(endpoint="first", overrides={"selected_endpoint": "p"}),
        _make_signature(endpoint="other", overrides={"endpoint": "p", "selected_endpoint": "p"}),
        _make_signature(endpoint="none", overrides={"selected_endpoint": "p"}),
        _make_signature(endpoint="none", overrides={"endpoint": "n", "selected_endpoint": "p"}),
        _make_signature(
            kind="settle", again=1, endpoint="first", route="chat.completions", extra=1,
            overrides={
                "actual_input_tokens": "l", "actual_output_tokens": "m", "input_tokens": "s",
                "output_tokens": "1", "cache_read_input_tokens": "0", "cache_creation_input_tokens": "n",
                "streamed": "t", "usage_estimated": "f", "elapsed_seconds": "p", "error_status": "s",
                "selected_endpoint": "p", "route_type": "p", "trace": "p", "app_categories": "p",
                "additional_cost_microdollars": "l", "video_input_mode": "p",
                "video_duration_seconds": "s", "video_generate_audio": "t",
            },
        ),
        _make_signature(route="fusion", overrides={"route_type": "p"}),
        _make_signature(route="select", overrides={"route_type": "p"}),
        _make_signature(route="partner.top_level", overrides={"route_type": "p"}),
        _make_signature(route="partner.internal", overrides={"route_type": "p"}),
        _make_signature(route="partner", overrides={"route_type": "p"}),
        _make_signature(route="other", overrides={"route_type": "p"}),
    ],
)
def test_case_for_hand_written_signatures(signature: str) -> None:
    case = older.case_for(signature)
    assert older.signature_of(case) == signature


def test_case_for_rejects_unproducible_and_inconsistent_signatures() -> None:
    allowed = shape_counts.settle_names()
    for field_name, cls in older.UNPRODUCIBLE_PAIRS:
        sig = _make_signature(overrides={field_name: cls})
        assert allowed(sig)
        with pytest.raises(ValueError, match="unproducible"):
            older.case_for(sig)

    rejected_by_validator = [
        _make_signature(overrides={"error_status": "0"}),
        _make_signature(overrides={"video_duration_seconds": "m"}),
        _make_signature(route="chat.completions", overrides={"route_type": "-"}),
        _make_signature(route="fusion", overrides={"route_type": "n"}),
        _make_signature(route="none", overrides={"route_type": "p"}),
        _make_signature(endpoint="first", overrides={"endpoint": "-", "selected_endpoint": "-"}),
        _make_signature(endpoint="other", overrides={"endpoint": "n", "selected_endpoint": "n"}),
        _make_signature(endpoint="none", overrides={"endpoint": "p", "selected_endpoint": "-"}),
        _make_signature(endpoint="none", overrides={"endpoint": "p", "selected_endpoint": "p"}),
    ]
    for sig in rejected_by_validator:
        assert not allowed(sig), sig
        with pytest.raises(ValueError):
            older.case_for(sig)

    non_older = [
        shape_counts.OTHER,
        shape_counts.INVALID,
        shape_counts.OLDER_NOT_ADMITTED,
        (
            "wire=async-v1 kind=settle mode=async candidates=1 route=chat.completions "
            "stream=f raw=11000 usage=111000 charge=s observed=----------------------"
        ),
        "wire=older kind=settle",
    ]
    for sig in non_older:
        with pytest.raises(ValueError):
            older.case_for(sig)


_NON_NONE_ROUTES: tuple[str, ...] = tuple(
    word for word in older.ALL_ROUTE_WORDS if word != "none"
)


_EXPECTED_PRODUCIBLE: dict[str, tuple[str, ...]] = _expected_producible_classes()


@st.composite
def _producible_older_signatures(draw: st.DrawFn) -> str:
    field_chars = [
        draw(st.sampled_from(_EXPECTED_PRODUCIBLE[name]))
        for name in older.COUNTED_FIELDS
    ]
    kind = draw(st.sampled_from(("settle", "refund")))
    again = draw(st.sampled_from((0, 1)))
    extra = draw(st.sampled_from((0, 1)))

    route_cls = field_chars[older.FIELD_INDEX["route_type"]]
    route = "none" if route_cls in ("-", "n") else draw(st.sampled_from(_NON_NONE_ROUTES))

    ep_cls = field_chars[older.FIELD_INDEX["endpoint"]]
    sel_cls = field_chars[older.FIELD_INDEX["selected_endpoint"]]
    if ep_cls in ("-", "n") and sel_cls in ("-", "n"):
        endpoint = "none"
    elif ep_cls == "p":
        endpoint = draw(st.sampled_from(("first", "other")))
    else:
        endpoint = draw(st.sampled_from(("first", "other", "none")))

    return (
        f"wire=older kind={kind} again={again} endpoint={endpoint} "
        f"route={route} fields={''.join(field_chars)} extra={extra}"
    )


@given(signature=_producible_older_signatures())
@settings(max_examples=200, deadline=None, derandomize=True)
def test_case_for_inverts_arbitrary_producible_signatures(signature: str) -> None:
    assert shape_counts.settle_names()(signature)
    case = older.case_for(signature)
    assert older.signature_of(case) == signature


# -- gaps(lines, cases) ------------------------------------------------------


def _drain_real_lines(
    metric: str,
    counts: dict[str, int],
    names: Callable[[str], bool] | None,
) -> list[str]:
    """Write count lines through the real production `shape_counts.line()` until drained."""
    remaining = dict(counts)
    written: list[str] = []
    while remaining:
        packed = shape_counts.line(metric, remaining, names)
        assert packed is not None
        text, taken = packed
        assert taken
        assert len(text.encode("ascii", "backslashreplace")) < shape_counts.LINE_BYTES
        written.append(text)
        for key in taken:
            del remaining[key]
    return written


def test_gaps_reports_none_for_corpus_lines(
    corpus: list[older.OlderCase],
    corpus_signatures: list[str],
) -> None:
    unique_sigs = sorted(set(corpus_signatures))
    counts = {sig: index + 1 for index, sig in enumerate(unique_sigs)}
    # Real writer-to-reader round trip through shape_counts.line(): packing thousands
    # of signatures emits multiple real more=1 lines ending with more=0, all under LINE_BYTES,
    # with spaces preserved inside every signature key.
    written = _drain_real_lines(
        shape_counts.SETTLES.metric, counts, shape_counts.settle_names()
    )
    assert len(written) > 1
    assert all("more=1 " in line for line in written[:-1])
    assert "more=0 " in written[-1]

    report = older.gaps(written, corpus)
    assert report.missing == ()
    assert report.missing_total == 0
    assert report.covered_total == sum(counts.values())
    assert report.other_metrics == 0
    assert report.async_v1 == 0
    assert report.other == 0
    assert report.invalid == 0
    assert report.not_admitted == 0
    assert report.invalid_older == ()
    assert report.invalid_older_total == 0
    assert report.more_lines == len(written) - 1


def test_gaps_reports_removed_cases_sorted_largest_first_and_closes_gap_with_case_for(
    corpus: list[older.OlderCase],
    corpus_signatures: list[str],
) -> None:
    sig_set = set(corpus_signatures)
    # Construct two uncovered signatures outside the corpus, and remove one
    # corpus-owned signature (`word:kind:refund`) so all three appear as gaps.
    sig_small = older.signature_of(
        older.case_for(_make_signature(kind="refund", again=1, extra=1))
    )
    sig_large = older.signature_of(
        older.case_for(
            _make_signature(
                kind="refund",
                again=1,
                route="select",
                overrides={"route_type": "p", "actual_input_tokens": "l"},
            )
        )
    )
    assert sig_small not in sig_set and sig_large not in sig_set

    removed_case = next(c for c in corpus if c.tag == "word:kind:refund")
    removed_sig = older.signature_of(removed_case)
    reduced_cases = [
        c for c, sig in zip(corpus, corpus_signatures, strict=True) if sig != removed_sig
    ]

    # Build a real MinuteCounts tally and drain it through shape_counts.line().
    tally = shape_counts.MinuteCounts(shape_counts.SETTLES.metric, names=shape_counts.settle_names)
    for sig, n in (
        (removed_sig, 7),
        (sig_small, 3),
        (sig_large, 19),
        (older.signature_of(older.baseline_case()), 4),
    ):
        for _ in range(n):
            tally.add(sig)
    written = _drain_real_lines(tally.metric, tally.pending(), shape_counts.settle_names())
    assert len(written) == 1
    report = older.gaps(written, reduced_cases)

    assert report.missing == ((sig_large, 19), (removed_sig, 7), (sig_small, 3))
    assert report.missing_total == 29
    assert report.covered_total == 4
    assert report.more_lines == 0

    # Adding case_for(sig) for every gap closes all gaps.
    patched_cases = [*reduced_cases, *(older.case_for(sig) for sig, _ in report.missing)]
    closed = older.gaps(written, patched_cases)
    assert closed.missing == ()
    assert closed.covered_total == 33


def test_gaps_sums_across_lines_tracks_more_and_separates_ignored_totals(
    corpus: list[older.OlderCase],
    corpus_signatures: list[str],
) -> None:
    cases = corpus
    settle_allowed = shape_counts.settle_names()
    heartbeat_allowed = shape_counts.heartbeat_names()
    leased_allowed = shape_counts.leased_names()

    missing_a = _make_signature(kind="refund", again=1, extra=1)
    missing_b = _make_signature(
        kind="refund",
        again=1,
        endpoint="first",
        overrides={"selected_endpoint": "p", "error_status": "s"},
    )
    covered_sigs = sorted(set(corpus_signatures))[:40]
    async_sig = (
        "wire=async-v1 kind=settle mode=async candidates=1 route=chat.completions "
        "stream=f raw=11000 usage=111000 charge=s observed=----------------------"
    )

    # First settle tally overflows LINE_BYTES so real shape_counts.line() produces more=1 lines.
    overflow_counts: dict[str, int] = {
        missing_a: 4,
        async_sig: 6,
        shape_counts.OTHER: 2,
        shape_counts.OLDER_NOT_ADMITTED: 5,
        # Unallowed name is folded into "invalid" by real shape_counts.line().
        "not-a-valid-signature": 3,
    }
    for sig in covered_sigs:
        overflow_counts[sig] = 1
    overflow_lines = _drain_real_lines(
        shape_counts.SETTLES.metric, overflow_counts, settle_allowed
    )
    assert len(overflow_lines) >= 2
    expected_more_lines = sum(1 for ln in overflow_lines if "more=1 " in ln)
    assert expected_more_lines >= 1

    # Second and third settle lines sum counts across lines and test alphabetical tie-break.
    batch_2 = _drain_real_lines(
        shape_counts.SETTLES.metric,
        {missing_a: 5, missing_b: 9, async_sig: 4, shape_counts.OTHER: 1},
        settle_allowed,
    )
    batch_3 = _drain_real_lines(
        shape_counts.SETTLES.metric,
        {missing_a: 2, missing_b: 2},
        settle_allowed,
    )
    # Other tallies written through real shape_counts.line() count toward other_metrics.
    hb_lines = _drain_real_lines(
        shape_counts.HEARTBEATS.metric,
        {"accepted": 8, "replay": 4, shape_counts.OTHER: 1, "bad_hb_verdict": 2},
        heartbeat_allowed,
    )
    leased_lines = _drain_real_lines(
        shape_counts.LEASED.metric,
        {"authorize async=ticket": 5, shape_counts.OTHER: 1},
        leased_allowed,
    )

    lines: list[str] = [
        *overflow_lines,
        *batch_2,
        *batch_3,
        *hb_lines,
        *leased_lines,
        "",
        "INFO trusted_router.app ordinary log message\n",
    ]

    report = older.gaps(lines, cases)
    # Tie-break check: missing_a = 4 + 5 + 2 = 11, missing_b = 9 + 2 = 11 -> alphabetical tie-break.
    assert report.missing == tuple(sorted(((missing_a, 11), (missing_b, 11)), key=lambda x: x[0]))
    assert report.missing_total == 22
    assert report.covered_total == len(covered_sigs)
    assert report.other_metrics == 21
    assert report.async_v1 == 10
    assert report.other == 3
    assert report.invalid == 3
    assert report.not_admitted == 5
    assert report.invalid_older == ()
    assert report.invalid_older_total == 0
    assert report.more_lines == expected_more_lines


_SAMPLE_OLDER_SIG = _make_signature(kind="refund", again=1, extra=1)
_SAMPLE_ASYNC_SIG = (
    "wire=async-v1 kind=settle mode=async candidates=1 route=chat.completions "
    "stream=f raw=11000 usage=111000 charge=s observed=----------------------"
)
_P = shape_counts.PREFIX
_S = f"{_P}metric=settle_shapes more=0 "


def _COMPACT(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"))


@pytest.mark.parametrize(
    ("label", "damaged_line"),
    [
        ("bare_prefix_with_space", _P),
        ("unknown_metric_settle_shape", f'{_P}metric=settle_shape more=0 counts={{"other":1}}'),
        ("missing_metric_header", f'{_P}more=0 counts={{"other":1}}'),
        ("missing_more_header", f'{_P}metric=settle_shapes counts={{"other":1}}'),
        ("missing_counts_payload", f"{_P}metric=settle_shapes more=0"),
        ("extra_legacy_seconds_token", f'{_P}metric=settle_shapes seconds=60 more=0 counts={{"other":1}}'),
        ("extra_legacy_run_batch_part_tokens", f'{_S}run=01234567 batch=1 part=1/1 counts={{"other":1}}'),
        ("extra_header_token", f'{_S}region=r1 counts={{"other":1}}'),
        ("stray_header_token", f'{_S}stray counts={{"other":1}}'),
        ("swapped_header_order", f'{_P}more=0 metric=settle_shapes counts={{"other":1}}'),
        ("double_space_between_tokens", f'{_P}metric=settle_shapes  more=0 counts={{"other":1}}'),
        ("duplicate_metric_header", f'{_P}metric=settle_shapes metric=settle_shapes more=0 counts={{"other":1}}'),
        ("more_is_2", f'{_P}metric=settle_shapes more=2 counts={{"other":1}}'),
        ("more_is_negative", f'{_P}metric=settle_shapes more=-1 counts={{"other":1}}'),
        ("more_is_bool_word", f'{_P}metric=settle_shapes more=true counts={{"other":1}}'),
        ("more_is_01", f'{_P}metric=settle_shapes more=01 counts={{"other":1}}'),
        ("more_is_empty", f'{_P}metric=settle_shapes more= counts={{"other":1}}'),
        ("counts_before_header_and_again", f'{_P}counts={{"other":7}} metric=settle_shapes more=0 counts={{"other":2}}'),
        ("counts_before_more", f'{_P}metric=settle_shapes counts={{"other":1}} more=0'),
        ("counts_twice_at_end", f'{_S}counts={{"other":1}} counts={{"other":2}}'),
        ("counts_twice_with_scalar_first", f'{_S}counts=1 counts={{"other":2}}'),
        ("empty_json_object", f"{_S}counts={{}}"),
        ("non_object_json_list", f"{_S}counts=[1,2]"),
        ("non_object_json_int", f"{_S}counts=4"),
        ("truncated_json", f'{_S}counts={{"other":1'),
        ("duplicate_json_key", f'{_S}counts={{"other":1,"other":2}}'),
        ("trailing_text_after_object", f'{_S}counts={{"other":1}} trailing'),
        ("trailing_second_object", f'{_S}counts={{"other":1}}{{"other":2}}'),
        ("trailing_space_after_object", f'{_S}counts={{"other":1}} '),
        ("leading_space_before_object", f'{_S}counts= {{"other":1}}'),
        ("count_is_string", f'{_S}counts={{"other":"3"}}'),
        ("count_is_float", f'{_S}counts={{"other":2.5}}'),
        ("count_is_whole_float", f'{_S}counts={{"other":2.0}}'),
        ("count_is_negative", f'{_S}counts={{"other":-1}}'),
        ("count_is_zero", f'{_S}counts={{"other":0}}'),
        ("count_is_bool", f'{_S}counts={{"other":true}}'),
        ("count_is_null", f'{_S}counts={{"other":null}}'),
        ("count_is_nan", f'{_S}counts={{"other":NaN}}'),
        ("count_int_too_large_to_convert", f'{_S}counts={{"other":{"9" * 5000}}}'),
        ("settle_signature_on_heartbeat_line", f"{_P}metric=heartbeat_verdicts more=0 counts={_COMPACT({_SAMPLE_OLDER_SIG: 9})}"),
        ("settle_signature_on_leased_line", f"{_P}metric=leased_wire more=0 counts={_COMPACT({_SAMPLE_OLDER_SIG: 2})}"),
        ("async_signature_on_heartbeat_line", f"{_P}metric=heartbeat_verdicts more=0 counts={_COMPACT({_SAMPLE_ASYNC_SIG: 2})}"),
        ("heartbeat_name_on_settle_line", f'{_S}counts={{"accepted":1}}'),
        ("heartbeat_name_on_leased_line", f'{_P}metric=leased_wire more=0 counts={{"accepted":1}}'),
        ("leased_name_on_settle_line", f'{_S}counts={{"authorize async=ticket":1}}'),
        ("leased_name_on_heartbeat_line", f'{_P}metric=heartbeat_verdicts more=0 counts={{"authorize async=ticket":1}}'),
        ("malformed_older_name_on_settle_line", f'{_S}counts={{"wire=older kind=settle bogus=1":1}}'),
        ("short_fields_older_name_on_settle_line", f'{_S}counts={{"wire=older kind=settle again=0 endpoint=none route=none fields=--- extra=0":1}}'),
        ("out_of_bounds_int_class_on_settle_line", f"{_S}counts={_COMPACT({_make_signature(overrides={'error_status': '0'}): 1})}"),
        ("inconsistent_route_on_settle_line", f"{_S}counts={_COMPACT({_make_signature(route='fusion', overrides={'route_type': '-'}): 1})}"),
        ("malformed_async_name_on_settle_line", f'{_S}counts={{"wire=async-v1 kind=settle bogus=1":1}}'),
        ("unknown_name_on_settle_line", f'{_S}counts={{"not-a-valid-signature":1}}'),
        ("non_compact_space_after_colon", f'{_S}counts={{"other": 1}}'),
        ("non_compact_space_after_comma", f'{_S}counts={{"other":1, "invalid":2}}'),
        ("non_compact_space_inside_braces", f'{_S}counts={{ "other":1 }}'),
        ("non_compact_tab_whitespace", f'{_S}counts={{"other":\t1}}'),
        ("nested_object_value", f'{_S}counts={{"other":{{"nested":1}}}}'),
        ("nested_array_value", f'{_S}counts={{"other":[1]}}'),
        ("excessive_nesting_depth_arrays", f'{_S}counts={{"other":' + "[" * 1400 + "]" * 1400 + "}"),
        ("excessive_nesting_depth_objects", f'{_S}counts={{"other":' + '{"a":' * 500 + "1" + "}" * 500 + "}"),
        (
            "excessive_line_size",
            f"{_S}counts=" + _COMPACT({
                _make_signature(kind="refund", again=i % 2, overrides={"actual_input_tokens": "01sml"[i % 5], "input_tokens": "01sml"[(i // 5) % 5]}): 1
                for i in range(35)
            }),
        ),
        (
            "endpoint_none_with_endpoint_present_rejected",
            f"{_S}counts={_COMPACT({_make_signature(endpoint='none', overrides={'endpoint': 'p', 'selected_endpoint': '-'}): 1})}",
        ),
    ],
)
def test_gaps_raises_on_damaged_count_records(label: str, damaged_line: str) -> None:
    cases = [older.baseline_case()]
    lines = [
        "INFO trusted_router.app unrelated log line\n",
        damaged_line + "\n",
    ]
    with pytest.raises(older.CountLineError) as exc_info:
        older.gaps(lines, cases)
    assert exc_info.value.line_number == 2, label
    assert "line 2:" in str(exc_info.value), label


def test_gaps_ignores_unrelated_log_lines_including_other_metric_logs() -> None:
    cases = [older.baseline_case()]
    covered_sig = older.signature_of(cases[0])
    real_lines = _drain_real_lines(
        shape_counts.SETTLES.metric, {covered_sig: 4}, shape_counts.settle_names()
    )
    lines = [
        "",
        "   \n",
        "INFO trusted_router.app ordinary log message\n",
        "metric=latency counts=4\n",
        "INFO other.logger sampling metric=settle_shapes disabled\n",
        "INFO trusted_router.services.async_settle metric=async_settle_edge_ticket outcome=issued\n",
        "WARNING trusted_router.app counts={not-json-at-all\n",
        f'{shape_counts.PREFIX.rstrip()}\n',
        f'{shape_counts.PREFIX.rstrip()}.child metric=settle_shapes more=0 counts={{"other":1}}\n',
        f' {shape_counts.PREFIX}metric=settle_shapes more=0 counts={{"other":1}}\n',
        'metric=settle_shapes seconds=60 counts={"other":1}\n',
        *real_lines,
    ]
    report = older.gaps(lines, cases)
    assert report.missing == ()
    assert report.covered_total == 4
    assert report.other_metrics == 0
    assert report.other == 0
    assert report.invalid == 0
    assert report.invalid_older == ()
    assert report.invalid_older_total == 0
    assert report.more_lines == 0


def test_gaps_reports_non_reconstructible_older_names_apart_from_real_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = [older.baseline_case()]
    allowed = shape_counts.settle_names()
    real_gap = _make_signature(kind="refund", again=1, extra=1)
    # shape_counts.settle_names() now rejects endpoint=none when endpoint='p',
    # so the real writer folds them into "invalid" and gaps() rejects them if raw.
    non_reconstructible_a = _make_signature(
        endpoint="none", overrides={"endpoint": "p", "selected_endpoint": "-"}
    )
    non_reconstructible_b = _make_signature(
        endpoint="none", overrides={"endpoint": "p", "selected_endpoint": "p"}
    )
    assert not allowed(non_reconstructible_a)
    assert not allowed(non_reconstructible_b)
    packed_folded = shape_counts.line(
        shape_counts.SETTLES.metric, {non_reconstructible_a: 5, real_gap: 2}, allowed
    )
    assert packed_folded is not None
    folded_report = older.gaps([packed_folded[0]], cases)
    assert folded_report.missing == ((real_gap, 2),)
    assert folded_report.invalid == 5
    assert folded_report.invalid_older == ()

    # If a future tally validator admits an older-wire name that case_for() cannot
    # reconstruct, gaps() still separates it into invalid_older rather than missing.
    def _permissive_validator(name: str) -> bool:
        return allowed(name) or name in {non_reconstructible_a, non_reconstructible_b}

    monkeypatch.setitem(
        older._TALLY_VALIDATORS, shape_counts.SETTLES.metric, _permissive_validator
    )
    batch_1 = _drain_real_lines(
        shape_counts.SETTLES.metric,
        {
            real_gap: 6,
            non_reconstructible_a: 5,
            non_reconstructible_b: 2,
            shape_counts.OLDER_NOT_ADMITTED: 1,
            "disallowed_name": 3,
        },
        _permissive_validator,
    )
    batch_2 = _drain_real_lines(
        shape_counts.SETTLES.metric,
        {non_reconstructible_a: 3},
        _permissive_validator,
    )

    report = older.gaps([*batch_1, *batch_2], cases)
    assert report.missing == ((real_gap, 6),)
    assert report.missing_total == 6
    assert report.invalid_older == (
        (non_reconstructible_a, 8),
        (non_reconstructible_b, 2),
    )
    assert report.invalid_older_total == 10
    assert report.invalid == 3
    assert report.not_admitted == 1
    assert report.async_v1 == 0
    assert report.more_lines == 0
    for name, _ in report.invalid_older:
        assert all(sig != name for sig, _ in report.missing)
        with pytest.raises(ValueError):
            older.case_for(name)


def test_gaps_byte_limit_includes_newline_and_rejects_surrogates() -> None:
    cases = [older.baseline_case()]
    header = f"{shape_counts.PREFIX}metric=settle_shapes more=0 counts="

    def _compact_record_of_bytes(total_with_newline: int) -> str:
        # Pack valid older-wire signatures and adjust the last count's digits
        # to hit an exact UTF-8 byte length including the trailing newline.
        sigs = [
            _make_signature(
                kind="refund",
                again=i % 2,
                overrides={
                    "actual_input_tokens": "01sml"[i % 5],
                    "input_tokens": "01sml"[(i // 5) % 5],
                },
            )
            for i in range(40)
        ]
        counts: dict[str, int] = {}
        for sig in sigs:
            candidate = {**counts, sig: 1}
            line_text = header + json.dumps(candidate, separators=(",", ":")) + "\n"
            if len(line_text.encode("utf-8")) > total_with_newline:
                break
            counts = candidate
        last_sig = next(reversed(counts))
        base_len = len((header + json.dumps(counts, separators=(",", ":")) + "\n").encode("utf-8"))
        pad_digits = total_with_newline - base_len
        assert pad_digits >= 0
        counts[last_sig] = 10**pad_digits
        record = header + json.dumps(counts, separators=(",", ":")) + "\n"
        assert len(record.encode("utf-8")) == total_with_newline
        return record

    rec_3499 = _compact_record_of_bytes(shape_counts.LINE_BYTES - 1)
    rec_3500 = _compact_record_of_bytes(shape_counts.LINE_BYTES)
    rec_3501 = _compact_record_of_bytes(shape_counts.LINE_BYTES + 1)

    # 3,499 bytes including newline (within strict < 3,500 writer contract) is accepted.
    rep_with_nl = older.gaps([rec_3499], cases)
    rep_no_nl = older.gaps([rec_3499.rstrip("\n")], cases)
    assert rep_with_nl.missing_total == rep_no_nl.missing_total > 0

    # 3,500 and 3,501 bytes including newline violate the writer's strict limit.
    for bad in (rec_3500, rec_3500.rstrip("\n"), rec_3501):
        with pytest.raises(older.CountLineError) as exc_info:
            older.gaps(["INFO unrelated\n", bad], cases)
        assert exc_info.value.line_number == 2
        assert "line 2:" in str(exc_info.value)

    # Unpaired surrogates translate into line-numbered CountLineError, not UnicodeEncodeError.
    surrogate_line = f'{header}{{"other":1}}\ud800\n'
    with pytest.raises(older.CountLineError) as exc_info:
        older.gaps(["INFO unrelated\n", surrogate_line], cases)
    assert exc_info.value.line_number == 2
    assert "line 2:" in str(exc_info.value)
