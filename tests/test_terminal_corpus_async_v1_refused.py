"""Tests for async-v1 pre-count refusals, schema coverage, post-count refusals, probes, and replay states."""

from __future__ import annotations

import ast
import contextlib
import copy
import dataclasses
import datetime as dt
import importlib
import inspect
import json
import sys
import textwrap
import types
from collections.abc import Callable, Sequence
from typing import Annotated, Any, Literal, Union, get_args, get_origin

import pytest
from annotated_types import Ge, Le, MaxLen, MinLen
from fastapi import HTTPException
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic.types import Strict

from tests.terminal_corpus import async_v1, async_v1_answers, async_v1_cases, async_v1_refused
from tests.terminal_corpus._async_v1_test_helpers import (
    _PINNED_COERCION_PROBES,
    _PINNED_VERSION_TYPE_PROBES,
    _cached_corpus,
    _call_real_handle,
    _CountPointCall,
    _fake_typed_store,
    _instrument_calls,
    _parse_bad_request,
    _PreCountExpectation,
    _replace_json_location_bytes,
    _run_case_with_seeded_reservation,
    _selected_candidate,
    _strict_json_diffs,
    _swap_store,
    assert_memory_queue_preserved,
    invoke_case,
    invoke_handler,
    seed_open_reservation_for_case,
    setup_invoke,
    snapshot_memory_queue,
)
from trusted_router import async_settle_ticket as ticket_mod
from trusted_router import async_settle_timing as timing
from trusted_router import billing_snapshot as billing
from trusted_router import detached_jws, provider_contracts, storage_models
from trusted_router.async_settle_ticket import (
    PURPOSE,
    TYP,
    TicketClaims,
    TicketSigner,
    verify_lookup_ticket,
    verify_ticket,
)
from trusted_router.config import Settings
from trusted_router.detached_jws import JWSError, TrustedKey
from trusted_router.detached_jws import verify as verify_jws
from trusted_router.services import async_settle as async_settle_mod
from trusted_router.services import async_settle_handler as handler
from trusted_router.services.async_settle_memory import MemoryHandoff


@pytest.fixture(scope="module")
def corpus() -> tuple[async_v1.AsyncV1Case, ...]:
    return _cached_corpus()[0]


def _verify_unauthorized(cause: str) -> _PreCountExpectation:
    return _PreCountExpectation("verify", 401, "unauthorized", "Invalid settlement ticket", cause)


def _verify_bad_request(cause: str) -> _PreCountExpectation:
    return _PreCountExpectation("verify", 400, "bad_request", "Invalid async settlement snapshot", cause)


def _authority_sync_required(cause: str) -> _PreCountExpectation:
    return _PreCountExpectation("authority", 200, "sync_required", "not_eligible", cause)


@dataclasses.dataclass(frozen=True)
class _CountedRefusalExpectation:
    outcome: str
    status: int
    sync_reason: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    cause: str | None = None


def _sync_required_expect(reason: str, *, cause: str | None = None) -> _CountedRefusalExpectation:
    return _CountedRefusalExpectation("sync_required", 200, sync_reason=reason, cause=cause)


def _counted_bad_request_expect(cause: str) -> _CountedRefusalExpectation:
    return _CountedRefusalExpectation("error", 400, error_type="bad_request", error_message="Invalid async settlement snapshot", cause=cause)


def _counted_unauthorized_expect(cause: str) -> _CountedRefusalExpectation:
    return _CountedRefusalExpectation("error", 401, error_type="unauthorized", error_message="Invalid settlement ticket", cause=cause)


def _counted_conflict_expect(cause: str = "amount_mismatch") -> _CountedRefusalExpectation:
    return _CountedRefusalExpectation("error", 409, error_type="conflict", error_message="Async settlement amount mismatch", cause=cause)


def _counted_unavailable_expect(cause: str) -> _CountedRefusalExpectation:
    return _CountedRefusalExpectation("error", 503, error_type="service_unavailable", error_message="Persistent storage is temporarily unavailable; retry.", cause=cause)


_PINNED_OLDER_WIRE_FIELDS: tuple[str, ...] = (
    "metadata", "app", "client", "elapsed_seconds", "first_token_seconds", "gateway_request_id",
)
_PINNED_USAGE_FIELDS: tuple[str, ...] = (
    "uncached_input_tokens", "total_prompt_tokens", "output_tokens",
    "cache_read_tokens", "cache_creation_tokens", "reasoning_tokens",
)
_PINNED_RAW_AND_OBS_INT_FIELDS: tuple[str, ...] = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
    "reasoning_tokens", "app_markup", "custom_markup", "receipt_fee", "request_fee",
)

_PINNED_REFUSED_EXPECTATIONS: dict[str, _PreCountExpectation] = {
    **{tag: _parse_bad_request("outer shape") for tag in (
        "refused:no_ticket", "refused:unknown_outer_field", "refused:outer_non_dict", "refused:outer_ticket_non_string",
        *(f"refused:older_field:{fn}" for fn in _PINNED_OLDER_WIRE_FIELDS),
    )},
    "refused:over_limit:charge_micro": _parse_bad_request("less_than_equal:charge_micro"),
    "refused:under_limit:charge_micro": _parse_bad_request("greater_than_equal:charge_micro"),
    **{f"refused:over_limit:usage:{fn}": _parse_bad_request(f"less_than_equal:usage.{fn}") for fn in _PINNED_USAGE_FIELDS},
    **{f"refused:under_limit:usage:{fn}": _parse_bad_request(f"greater_than_equal:usage.{fn}") for fn in _PINNED_USAGE_FIELDS},
    **{f"refused:over_limit:{fn}": _parse_bad_request(f"less_than_equal:{fn}") for fn in _PINNED_RAW_AND_OBS_INT_FIELDS},
    **{f"refused:under_limit:{fn}": _parse_bad_request(f"greater_than_equal:{fn}") for fn in _PINNED_RAW_AND_OBS_INT_FIELDS},
    **{tag: _parse_bad_request(probe.cause) for tag, probe in _PINNED_VERSION_TYPE_PROBES.items()},
    **{f"refused:version_type:{lbl}": _parse_bad_request("unknown price version") for lbl in (
        "raw_usage_v_bool", "observed_v_bool", "terminal_usage_v_bool", "candidate_rates_v_bool", "tier_v_bool", "tier_rates_v_bool",
    )},
    **{f"refused:wire:deep_nesting:{k}": _parse_bad_request("json_invalid") for k in ("billing_snapshot", "terminal", "observed")},
    "refused:wire:int_max_str_digits": _parse_bad_request("int_max_str_digits"),
    "refused:wire:duplicate_json_key": _parse_bad_request("duplicate JSON key"),
    "refused:wire:unpaired_surrogate": _parse_bad_request("invalid_string"),
    "refused:wire:invalid_json": _parse_bad_request("json_decode_error"),
    **{f"refused:wire:{k}": _parse_bad_request("invalid_encoding") for k in ("utf8_bom", "nul_byte", "invalid_utf8")},
    "refused:invalid_normalized_accounting:prompt_sum_mismatch": _parse_bad_request("malformed_usage"),
    "refused:invalid_normalized_accounting:reasoning_exceeds_output": _parse_bad_request("malformed_usage"),
    "refused:invalid_normalized_accounting:prompt_sum_overflow": _parse_bad_request("arithmetic_overflow"),
    "refused:decide_streamed": _parse_bad_request("decide must not be streamed"),
    "refused:refund_nonzero_charge": _parse_bad_request("refund must be zero"),
    **{tag: _parse_bad_request(probe.cause) for tag, probe in _PINNED_COERCION_PROBES.items()},
    "refused:wrong_key_ticket": _verify_unauthorized("signature"),
    "refused:future_ticket": _verify_unauthorized("ticket lookup validity"),
    "refused:ticket_clock_offset_minus_61": _verify_unauthorized("ticket lookup validity"),
    "refused:ticket_decide_streamed": _verify_unauthorized("decide must not be streamed"),
    **{f"refused:{lbl}": _verify_unauthorized("terminal binding") for lbl in (
        "terminal_binding_mismatch", "wrong_terminal_kind", "observed_route_binding_mismatch", "observed_stream_binding_mismatch",
    )},
    "refused:snapshot_hash_mismatch": _verify_bad_request("snapshot_hash_mismatch"),
    "refused:authority:no_runtime": _authority_sync_required("no_runtime"),
    "refused:authority:no_signer": _authority_sync_required("no_signer"),
    "refused:snapshot:duplicate_candidate": _parse_bad_request("candidates must be unique and sorted by endpoint_id"),
    "refused:snapshot:unsorted_candidates": _parse_bad_request("candidates must be unique and sorted by endpoint_id"),
    "refused:candidate:request_fee": _parse_bad_request("request_fee"),
    "refused:candidate:wrong_prompt_convention": _parse_bad_request("unsupported prompt convention for adapter"),
    "refused:candidate:unbounded_tier_not_last": _parse_bad_request("unbounded tier must be last"),
    "refused:candidate:decreasing_tier_boundaries": _parse_bad_request("tier boundaries must increase"),
    **{f"refused:jws:{r}": _verify_unauthorized(r) for r in (
        "compact", "base64", "json", "duplicate_key", "fields", "string",
        "canonical_header", "algorithm", "type", "key", "integer",
    )},
    "refused:ticket:snapshot_version_bool": _verify_unauthorized("unknown price version"),
    **{f"refused:ticket:{lbl}": _verify_unauthorized("ticket lookup validity") for lbl in (
        "non_canonical_payload", "wrong_iss", "wrong_aud", "non_positive_ttl", "ttl_exceeds_max", "zero_epoch", "generation_id_mismatch",
    )},
    "refused:schema:raw:missing:output_tokens": _parse_bad_request("missing:output_tokens"),
    "refused:schema:terminal:missing:usage.cache_read_tokens": _parse_bad_request("missing:usage.cache_read_tokens"),
    "refused:schema:observed:extra_forbidden:extra": _parse_bad_request("extra_forbidden:extra"),
    "refused:schema:snapshot:literal_error:v": _parse_bad_request("literal_error:v"),
    "refused:schema:snapshot:too_short:candidates": _parse_bad_request("too_short:candidates"),
    "refused:boundary:candidates_65": _parse_bad_request("too_long:candidates"),
    "refused:boundary:tiers_65": _parse_bad_request("too_long:candidates.0.tiers"),
    "refused:boundary:identity_endpoint_513": _parse_bad_request("string_too_long:candidates.0.endpoint_id"),
    "refused:boundary:nonce_65": _parse_bad_request("string_too_long:invocation_nonce"),
}


def test_every_pre_count_refused_case_matches_real_handler_and_asserts_mutation_and_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = async_v1.generate_refused_cases()
    second = async_v1.generate_refused_cases()
    assert first == second
    assert len({rc.tag for rc in first}) == len(first)
    assert set(_PINNED_REFUSED_EXPECTATIONS) <= {rc.tag for rc in first}

    with _fake_typed_store(monkeypatch):
        for rc in first:
            assert rc.counted is False and rc.reason.strip() and rc.mutation.strip(), rc.tag
            actual = async_v1.check_refused_case(rc)
            if rc.tag in _PINNED_REFUSED_EXPECTATIONS:
                assert actual == _PINNED_REFUSED_EXPECTATIONS[rc.tag].as_tuple(), (rc.tag, actual)
            if rc.expected_outcome == "sync_required":
                assert actual == (rc.stage, rc.expected_status, "sync_required", rc.expected_sync_required_reason, rc.cause), rc.tag
            else:
                assert actual == (rc.stage, rc.expected_status, rc.expected_error_type, rc.expected_error_message, rc.cause), rc.tag
            with pytest.raises(ValueError, match="uncounted"):
                async_v1.signature_of(rc)

            # Confirm the full public handler.handle returns the exact pre-count
            # refusal or sync_required response without reaching the count point.
            resp, exc, count_calls = invoke_case(rc)
            assert count_calls == [], (rc.tag, count_calls)
            if rc.expected_outcome == "sync_required":
                assert exc is None and resp is not None and resp.status_code == 200 == rc.expected_status, rc.tag
                payload = json.loads(bytes(resp.body))
                assert payload["data"]["acceptance"] == {"status": "sync_required", "payload_hash": None, "settlement_status": None}, rc.tag
                assert payload["data"]["reason"] == "not_eligible" == rc.expected_sync_required_reason, rc.tag
            else:
                assert resp is None and exc is not None and exc.status_code == rc.expected_status, rc.tag
                assert isinstance(exc.detail, dict), rc.tag
                err = exc.detail["error"]
                assert err["type"] == rc.expected_error_type and err["message"] == rc.expected_error_message, rc.tag
                if rc.tag == "refused:snapshot_hash_mismatch":
                    assert exc.__cause__ is None
                else:
                    assert async_v1.cause_label(exc.__cause__) == rc.cause, rc.tag

    # Pre-count authority fixtures have no runtime / no signer, and counted builders still refuse them.
    by_tag = {rc.tag: rc for rc in first}
    no_rt_rc = by_tag["refused:authority:no_runtime"]
    no_signer_rc = by_tag["refused:authority:no_signer"]
    assert no_rt_rc.fixture.runtime_present is False
    assert no_rt_rc.handler_runtime() is None
    assert no_signer_rc.fixture.runtime_present is True and no_signer_rc.fixture.signer_present is False
    no_signer_rt = no_signer_rc.handler_runtime()
    assert no_signer_rt is not None and no_signer_rt.signer is None
    for authority_rc in (no_rt_rc, no_signer_rc):
        with pytest.raises(ValueError):
            async_v1.build_case(
                raw_usage={"input_tokens": 100, "output_tokens": 50},
                fixture=authority_rc.fixture,
                tag=f"bad_counted:{authority_rc.tag}",
            )
    with pytest.raises(TypeError):
        async_v1.build_case(  # type: ignore[call-arg]
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            runtime=no_signer_rt,
            tag="bad_counted:missing_signer_rt",
        )

    # Assert the distinguishing input mutations and underlying exception classes
    # for the named parse, authority, and verify refusals pinned above.
    expected_outer_keys = frozenset({
        "billing_snapshot", "settlement_ticket", "raw_usage", "observed", "terminal",
    })
    assert tuple(name for name, _val in async_v1_refused.OLDER_WIRE_OWN_FIELDS) == _PINNED_OLDER_WIRE_FIELDS
    assert set(json.loads(by_tag["refused:no_ticket"].wire_bytes())) == (
        expected_outer_keys - {"settlement_ticket"}
    )
    assert set(json.loads(by_tag["refused:unknown_outer_field"].wire_bytes())) == (
        expected_outer_keys | {"_extra"}
    )
    for older_field in _PINNED_OLDER_WIRE_FIELDS:
        older_wire_obj = json.loads(by_tag[f"refused:older_field:{older_field}"].wire_bytes())
        assert set(older_wire_obj) == (expected_outer_keys | {older_field}), older_field

    # Version field type refusals: exact single-location wire bytes and cause.
    for tag, vprobe in _PINNED_VERSION_TYPE_PROBES.items():
        vrc = by_tag[tag]
        assert vrc.raw_body is not None, tag
        v_wire_bytes = vrc.wire_bytes()
        expected_v_wire = _replace_json_location_bytes(vrc.body, vprobe.path, vprobe.raw_token)
        assert v_wire_bytes == expected_v_wire, tag
        v_wire_obj = json.loads(v_wire_bytes)
        v_diffs = _strict_json_diffs(vrc.body, v_wire_obj)
        expected_v_val = json.loads(vprobe.raw_token)
        assert len(v_diffs) == 1, (tag, v_diffs)
        assert v_diffs[0][0] == tuple(str(p) for p in vprobe.path), (tag, v_diffs[0][0], vprobe.path)
        assert type(v_diffs[0][2]) is type(expected_v_val) and v_diffs[0][2] == expected_v_val, tag
        with pytest.raises(HTTPException) as v_exc:
            handler.parse(v_wire_bytes)
        assert v_exc.value.status_code == 400, tag
        assert async_v1.cause_label(v_exc.value.__cause__) == "unknown price version", tag

    # Inherited Frozen.integer_versions refusals at all six model locations without declared version fields.
    for tag, expected_model, expected_loc, wire_path in (
        ("refused:version_type:raw_usage_v_bool", "RawUsage", (), ("raw_usage", "v")),
        ("refused:version_type:observed_v_bool", "Eligibility", (), ("observed", "v")),
        ("refused:version_type:terminal_usage_v_bool", "TerminalEnvelope", ("usage",), ("terminal", "usage", "v")),
        ("refused:version_type:candidate_rates_v_bool", "BillingSnapshot", ("candidates", 0, "rates"), ("billing_snapshot", "candidates", 0, "rates", "v")),
        ("refused:version_type:tier_v_bool", "BillingSnapshot", ("candidates", 0, "tiers", 0), ("billing_snapshot", "candidates", 0, "tiers", 0, "v")),
        ("refused:version_type:tier_rates_v_bool", "BillingSnapshot", ("candidates", 0, "tiers", 0, "rates"), ("billing_snapshot", "candidates", 0, "tiers", 0, "rates", "v")),
    ):
        iv_wire = by_tag[tag].wire_bytes()
        node: Any = json.loads(iv_wire)
        for part in wire_path:
            node = node[part]
        assert node is False, (tag, wire_path, node)
        with pytest.raises(HTTPException) as iv_exc:
            handler.parse(iv_wire)
        assert iv_exc.value.status_code == 400 and isinstance(iv_exc.value.__cause__, ValidationError), tag
        assert iv_exc.value.__cause__.title == expected_model, tag
        assert iv_exc.value.__cause__.errors()[0]["loc"] == expected_loc, tag
        assert async_v1.cause_label(iv_exc.value.__cause__) == "unknown price version", tag

    # Second JSON decoding boundary (deep nesting rejected by Pydantic's model_validate_json)
    # and interpreter integer digit limit (normalized independently of diagnostic text).
    for section_key, expected_model in (
        ("billing_snapshot", "BillingSnapshot"),
        ("terminal", "TerminalEnvelope"),
        ("observed", "Eligibility"),
    ):
        nest_tag = f"refused:wire:deep_nesting:{section_key}"
        nest_rc = by_tag[nest_tag]
        assert nest_rc.raw_body is not None, nest_tag
        nest_wire = nest_rc.wire_bytes()
        assert b"[" * 240 + b"]" * 240 in nest_wire, nest_tag
        # Outer Python strict_json_loads accepts the 240-deep array; Pydantic rejects it.
        outer_decoded = billing.strict_json_loads(nest_wire)
        assert isinstance(outer_decoded[section_key], list), nest_tag
        with pytest.raises(HTTPException) as nest_exc:
            handler.parse(nest_wire)
        assert nest_exc.value.status_code == 400, nest_tag
        assert isinstance(nest_exc.value.__cause__, ValidationError), nest_tag
        assert nest_exc.value.__cause__.title == expected_model, nest_tag
        assert nest_exc.value.__cause__.errors()[0]["loc"] == (), nest_tag
        assert nest_exc.value.__cause__.errors()[0]["type"] == "json_invalid", nest_tag

    digit_rc = by_tag["refused:wire:int_max_str_digits"]
    assert digit_rc.raw_body is not None
    digit_wire = digit_rc.wire_bytes()
    assert sys.get_int_max_str_digits() == async_v1.REQUIRED_INT_MAX_STR_DIGITS == 4300
    assert (b"9" * 4301) in digit_wire and (b"9" * 4302) not in digit_wire
    with pytest.raises(ValueError) as digit_direct_exc:
        billing.strict_json_loads(digit_wire)
    assert async_v1.is_int_max_str_digits_error(digit_direct_exc.value)
    assert async_v1.cause_label(digit_direct_exc.value) == "int_max_str_digits"
    # Verify normalization works for any over-limit digit count and ignores unrelated ValueErrors.
    with pytest.raises(ValueError) as digit_larger_exc:
        int("9" * 4800)
    assert async_v1.is_int_max_str_digits_error(digit_larger_exc.value)
    assert async_v1.cause_label(digit_larger_exc.value) == "int_max_str_digits"
    assert not async_v1.is_int_max_str_digits_error(ValueError("unrelated error"))

    # Wire decoding refusals: verify exact distinguishing bytes for every probe so none can substitute for another.
    dup_rc = by_tag["refused:wire:duplicate_json_key"]
    assert dup_rc.raw_body is not None
    dup_wire = dup_rc.wire_bytes()
    assert not dup_wire.startswith(b"\xef\xbb\xbf") and b"\x00" not in dup_wire
    assert dup_wire.count(b'"input_tokens":') == 2
    assert json.loads(dup_wire)["raw_usage"]["input_tokens"] == dup_rc.body["raw_usage"]["input_tokens"]
    with pytest.raises(ValueError, match="^duplicate JSON key$"):
        billing.strict_json_loads(dup_wire)

    bom_rc = by_tag["refused:wire:utf8_bom"]
    assert bom_rc.raw_body is not None
    bom_wire = bom_rc.wire_bytes()
    assert bom_wire.startswith(b"\xef\xbb\xbf") and b"\x00" not in bom_wire
    assert bom_wire.decode("utf-8", errors="strict").startswith("\ufeff")
    assert handler.parse(bom_wire[3:]) is not None
    with pytest.raises(ValueError, match="^invalid_encoding$"):
        billing.strict_json_loads(bom_wire)

    nul_rc = by_tag["refused:wire:nul_byte"]
    assert nul_rc.raw_body is not None
    nul_wire = nul_rc.wire_bytes()
    assert b"\x00" in nul_wire and not nul_wire.startswith(b"\xef\xbb\xbf")
    nul_stripped = nul_wire.replace(b"\x00", b"")
    assert nul_stripped.decode("utf-8", errors="strict")
    assert handler.parse(nul_stripped) is not None
    with pytest.raises(ValueError, match="^invalid_encoding$"):
        billing.strict_json_loads(nul_wire)

    bad_utf8_rc = by_tag["refused:wire:invalid_utf8"]
    assert bad_utf8_rc.raw_body is not None
    bad_utf8_wire = bad_utf8_rc.wire_bytes()
    assert b"\x00" not in bad_utf8_wire and not bad_utf8_wire.startswith(b"\xef\xbb\xbf")
    with pytest.raises(UnicodeDecodeError):
        bad_utf8_wire.decode("utf-8", errors="strict")
    with pytest.raises(ValueError, match="^invalid_encoding$"):
        billing.strict_json_loads(bad_utf8_wire)

    bad_json_rc = by_tag["refused:wire:invalid_json"]
    assert bad_json_rc.raw_body is not None
    bad_json_wire = bad_json_rc.wire_bytes()
    assert b"\x00" not in bad_json_wire and not bad_json_wire.startswith(b"\xef\xbb\xbf")
    bad_json_text = bad_json_wire.decode("utf-8", errors="strict")
    with pytest.raises(json.JSONDecodeError):
        json.loads(bad_json_text)

    surr_rc = by_tag["refused:wire:unpaired_surrogate"]
    assert surr_rc.raw_body is not None
    surr_wire = surr_rc.wire_bytes()
    assert b'"\\ud800"' in surr_wire
    assert json.loads(surr_wire)["observed"]["service_tier"] == "\ud800"
    with pytest.raises(ValueError, match="^invalid_string$"):
        billing.strict_json_loads(surr_wire)

    # Outer shape probes: distinguish non-object outer JSON and non-string ticket from missing-ticket body.
    non_dict_wire = by_tag["refused:outer_non_dict"].wire_bytes()
    non_dict_val = billing.strict_json_loads(non_dict_wire)
    assert not isinstance(non_dict_val, dict) and isinstance(non_dict_val, list)

    non_str_ticket_wire = by_tag["refused:outer_ticket_non_string"].wire_bytes()
    non_str_ticket_obj = billing.strict_json_loads(non_str_ticket_wire)
    assert isinstance(non_str_ticket_obj, dict)
    assert set(non_str_ticket_obj) == expected_outer_keys
    assert not isinstance(non_str_ticket_obj["settlement_ticket"], str)

    # Candidate ordering vs duplicates: tell unsorted unique candidates apart from duplicate candidates.
    dup_cand_obj = json.loads(by_tag["refused:snapshot:duplicate_candidate"].wire_bytes())
    dup_cand_ids = [c["endpoint_id"] for c in dup_cand_obj["billing_snapshot"]["candidates"]]
    assert len(dup_cand_ids) >= 2 and len(set(dup_cand_ids)) < len(dup_cand_ids)

    unsorted_cand_obj = json.loads(by_tag["refused:snapshot:unsorted_candidates"].wire_bytes())
    unsorted_cand_ids = [c["endpoint_id"] for c in unsorted_cand_obj["billing_snapshot"]["candidates"]]
    assert len(unsorted_cand_ids) >= 2
    assert len(set(unsorted_cand_ids)) == len(unsorted_cand_ids)
    assert unsorted_cand_ids != sorted(unsorted_cand_ids)

    # Candidate.supported witnesses checked directly on decoded wire bytes.
    req_fee_cand = json.loads(by_tag["refused:candidate:request_fee"].wire_bytes())["billing_snapshot"]["candidates"][0]
    assert req_fee_cand["request_fee_micro"] > 0
    wrong_conv_cand = json.loads(by_tag["refused:candidate:wrong_prompt_convention"].wire_bytes())["billing_snapshot"]["candidates"][0]
    expected_conv = (
        "excludes_cache"
        if provider_contracts.provider_input_excludes_cache(wrong_conv_cand["provider"], wrong_conv_cand["model_id"])
        else "includes_cache"
    )
    assert wrong_conv_cand["prompt_convention"] != expected_conv
    unb_tiers = json.loads(by_tag["refused:candidate:unbounded_tier_not_last"].wire_bytes())["billing_snapshot"]["candidates"][0]["tiers"]
    assert len(unb_tiers) >= 2 and unb_tiers[0]["max_prompt_tokens"] is None
    dec_tiers = json.loads(by_tag["refused:candidate:decreasing_tier_boundaries"].wire_bytes())["billing_snapshot"]["candidates"][0]["tiers"]
    assert len(dec_tiers) >= 2 and dec_tiers[0]["max_prompt_tokens"] >= dec_tiers[1]["max_prompt_tokens"]

    # Normalized accounting refusals: assert each case's distinct arithmetic relation directly on wire bytes.
    def _prompt_sum(u: dict[str, int]) -> int:
        return u["uncached_input_tokens"] + u["cache_read_tokens"] + u["cache_creation_tokens"]

    norm_sum_u = json.loads(by_tag["refused:invalid_normalized_accounting:prompt_sum_mismatch"].wire_bytes())["terminal"]["usage"]
    assert _prompt_sum(norm_sum_u) <= async_v1.INT64_MAX and norm_sum_u["total_prompt_tokens"] != _prompt_sum(norm_sum_u)
    assert norm_sum_u["reasoning_tokens"] <= norm_sum_u["output_tokens"]

    norm_reas_u = json.loads(by_tag["refused:invalid_normalized_accounting:reasoning_exceeds_output"].wire_bytes())["terminal"]["usage"]
    assert norm_reas_u["total_prompt_tokens"] == _prompt_sum(norm_reas_u) and norm_reas_u["reasoning_tokens"] > norm_reas_u["output_tokens"]

    norm_ov_u = json.loads(by_tag["refused:invalid_normalized_accounting:prompt_sum_overflow"].wire_bytes())["terminal"]["usage"]
    assert all(norm_ov_u[f] <= async_v1.INT64_MAX for f in billing.NormalizedUsage.model_fields)
    assert _prompt_sum(norm_ov_u) > async_v1.INT64_MAX and norm_ov_u["reasoning_tokens"] <= norm_ov_u["output_tokens"]

    # Wrong key: ticket verifies cleanly under a fresh other-key signer, fails with JWSError('signature') under corpus fixture.
    corpus_signer = async_v1.CORPUS_FIXTURE.build_signer()
    other_signer = async_v1.make_signer(async_v1.OTHER_KEY_SEED_HEX)
    corpus_rt = async_v1.CORPUS_FIXTURE.build_runtime()
    wrong_key_rc = by_tag["refused:wrong_key_ticket"]
    parsed_wk = handler.parse(wrong_key_rc.wire_bytes())
    verify_lookup_ticket(parsed_wk.ticket, [other_signer.trusted], async_v1.NOW)
    with pytest.raises(HTTPException) as wk_exc:
        handler.verify(parsed_wk, corpus_rt, wrong_key_rc.kind, async_v1.NOW)
    assert isinstance(wk_exc.value.__cause__, JWSError)
    assert str(wk_exc.value.__cause__) == "signature"

    # Future ticket and all seven additional ticket lookup-validity witnesses:
    # decode each signed JWS payload independently via verify_jws (proving valid Ed25519
    # signature under corpus_signer) and assert that ONLY its named lookup-validity
    # predicate fails while all seven other predicates hold.
    lookup_validity_witness_checks: tuple[tuple[str, str], ...] = (
        ("refused:future_ticket", "iat_ok"),
        ("refused:ticket:non_canonical_payload", "canon_ok"),
        ("refused:ticket:wrong_iss", "iss_ok"),
        ("refused:ticket:wrong_aud", "aud_ok"),
        ("refused:ticket:non_positive_ttl", "ttl_pos_ok"),
        ("refused:ticket:ttl_exceeds_max", "ttl_max_ok"),
        ("refused:ticket:zero_epoch", "epoch_ok"),
        ("refused:ticket:generation_id_mismatch", "gen_ok"),
    )
    for lv_tag, failing_check in lookup_validity_witness_checks:
        lv_rc = by_tag[lv_tag]
        parsed_lv = handler.parse(lv_rc.wire_bytes())
        lv_raw_claims, lv_key, lv_raw_payload = verify_jws(
            parsed_lv.ticket, [corpus_signer.trusted], TYP, PURPOSE
        )
        lv_parsed_claims = TicketClaims.model_validate(lv_raw_claims)
        predicates: dict[str, bool] = {
            "canon_ok": lv_raw_payload == detached_jws.canonical(lv_raw_claims),
            "iss_ok": lv_parsed_claims.iss == lv_key.iss,
            "aud_ok": lv_parsed_claims.aud == lv_key.aud and lv_parsed_claims.aud == "router-settlement",
            "iat_ok": lv_parsed_claims.iat <= async_v1.NOW,
            "ttl_pos_ok": (lv_parsed_claims.exp - lv_parsed_claims.iat) > 0,
            "ttl_max_ok": (lv_parsed_claims.exp - lv_parsed_claims.iat) <= async_v1.MAX_TTL_SECONDS,
            "epoch_ok": lv_parsed_claims.epoch >= 1,
            "gen_ok": (
                lv_parsed_claims.generation_id
                == storage_models.generation_id_for_authorization(lv_parsed_claims.authorization_id)
            ),
        }
        failed = [name for name, ok in predicates.items() if not ok]
        assert failed == [failing_check], (lv_tag, failing_check, failed, predicates)
        with pytest.raises(HTTPException) as lv_exc:
            handler.verify(parsed_lv, corpus_rt, lv_rc.kind, async_v1.NOW)
        assert lv_exc.value.status_code == 401, lv_tag
        assert type(lv_exc.value.__cause__) is ValueError, lv_tag
        assert str(lv_exc.value.__cause__) == "ticket lookup validity", lv_tag

    # Ticket snapshot_version=True: valid Ed25519 signature, non-int version rejected by Frozen.integer_versions.
    tv_rc = by_tag["refused:ticket:snapshot_version_bool"]
    parsed_tv = handler.parse(tv_rc.wire_bytes())
    tv_raw_claims, _tv_key, tv_raw_payload = verify_jws(
        parsed_tv.ticket, [corpus_signer.trusted], TYP, PURPOSE
    )
    assert tv_raw_payload == detached_jws.canonical(tv_raw_claims)
    assert tv_raw_claims["snapshot_version"] is True

    # Ticket decide+streamed: Ed25519 signature is valid; TicketClaims rejects decide+streamed.
    tds_rc = by_tag["refused:ticket_decide_streamed"]
    parsed_tds = handler.parse(tds_rc.wire_bytes())
    raw_claims, _key, _payload = verify_jws(parsed_tds.ticket, [corpus_signer.trusted], TYP, PURPOSE)
    assert raw_claims["route_type"] == "decide" and raw_claims["streamed"] is True
    with pytest.raises(HTTPException) as tds_exc:
        handler.verify(parsed_tds, corpus_rt, tds_rc.kind, async_v1.NOW)
    assert isinstance(tds_exc.value.__cause__, ValidationError)
    assert "decide must not be streamed" in str(tds_exc.value.__cause__)

    # Complete binding difference set verified directly on decoded wire bytes for every
    # terminal, observed, kind, and snapshot-hash binding witness so no extra mismatch can hide.
    def _binding_diffs_from_wire(rc: async_v1.RefusedCase) -> set[str]:
        parsed_rc = handler.parse(rc.wire_bytes())
        signer_rc = rc.fixture.build_signer()
        rc_claims = verify_lookup_ticket(parsed_rc.ticket, [signer_rc.trusted], async_v1.NOW)
        term_dump = parsed_rc.terminal.model_dump(mode="json")
        claims_dump = rc_claims.model_dump(mode="json")
        diffs: set[str] = set()
        if parsed_rc.terminal.terminal_kind != rc.kind:
            diffs.add("terminal.terminal_kind")
        for key in term_dump.keys() & claims_dump.keys():
            if term_dump[key] != claims_dump[key]:
                diffs.add(f"terminal.{key}")
        if parsed_rc.observed.route_type != rc_claims.route_type:
            diffs.add("observed.route_type")
        if parsed_rc.observed.streamed != rc_claims.streamed:
            diffs.add("observed.streamed")
        if billing.canonical_hash(parsed_rc.snapshot) != rc_claims.snapshot_hash:
            diffs.add("snapshot_hash")
        return diffs

    for bind_tag, expected_diffs in (
        ("refused:terminal_binding_mismatch", {"terminal.workspace_id"}),
        ("refused:wrong_terminal_kind", {"terminal.terminal_kind"}),
        ("refused:observed_route_binding_mismatch", {"observed.route_type"}),
        ("refused:observed_stream_binding_mismatch", {"observed.streamed"}),
        ("refused:snapshot_hash_mismatch", {"snapshot_hash"}),
    ):
        assert _binding_diffs_from_wire(by_tag[bind_tag]) == expected_diffs, bind_tag




_PreCountCauseKey = tuple[str, str, tuple[str, ...], str]

_CLASSIFIED_FROZEN_MODEL_VALIDATORS: frozenset[str] = frozenset({
    "strict_wire_path",
    "integer_versions",
    "scalar_strings",
})
_EXPECTED_FROZEN_CONFIG: dict[str, Any] = {
    "frozen": True,
    "extra": "forbid",
    "validate_default": True,
}

# Non-schema pre-count boundary causes (behavioral change detection across
# emitted cases, state scenarios, and storage faults lives in async_v1_answers).
_PRE_COUNT_BOUNDARY_CAUSES: frozenset[_PreCountCauseKey] = frozenset({
    ("authority", "runtime", (), "no_runtime"),
    ("authority", "runtime", (), "no_signer"),
    ("parse", "parse", (), "outer shape"),
    ("parse", "parse", (), "duplicate JSON key"),
    ("parse", "parse", (), "invalid_encoding"),
    ("parse", "parse", (), "invalid_string"),
    ("parse", "strict_json_loads", (), "json_decode_error"),
    ("parse", "strict_json_loads", (), "int_max_str_digits"),
    ("parse", "Frozen", (), "value_error:unsupported_wire_path"),
    ("parse", "Frozen", (), "value_error:invalid_string"),
    ("parse", "Frozen", (), "type_error:unsupported_option: strict=False"),
    ("parse", "Frozen", (), "type_error:unsupported_option: extra"),
    ("parse", "Frozen", (), "type_error:unsupported_option: JSON context must be a dict or None"),
    ("parse", "Frozen", (), "type_error:JSON text must be bytes or str"),
    ("verify", "handler.verify", (), "ticket key unavailable"),
    ("verify", "handler.verify", (), "terminal binding"),
    ("verify", "handler.verify", (), "ticket lookup validity"),
    ("verify", "handler.verify", (), "snapshot_hash_mismatch"),
    *(
        ("verify", "detached_jws", (), reason)
        for reason in (
            "compact", "base64", "json", "duplicate_key", "fields", "string",
            "canonical_header", "algorithm", "type", "key", "purpose", "signature", "integer",
        )
    ),
})


def _direct_literal_raises(
    fn: Any,
    *,
    allowed_exc_types: frozenset[str],
) -> set[tuple[str, str]]:
    """Extract literal `raise Exc('msg')` statements from `fn`'s own AST (no call walk)."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    out: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Raise):
            continue
        if (
            isinstance(node.exc, ast.Call)
            and isinstance(node.exc.func, ast.Name)
            and node.exc.func.id in allowed_exc_types
            and len(node.exc.args) == 1
            and not node.exc.keywords
            and isinstance(node.exc.args[0], ast.Constant)
            and isinstance(node.exc.args[0].value, str)
        ):
            out.add((node.exc.func.id, node.exc.args[0].value))
        else:
            raise AssertionError(f"unclassified raise in {fn.__qualname__}: {ast.dump(node)}")
    return out


def _enumerate_pre_count_causes_from_schemas() -> set[_PreCountCauseKey]:
    """Enumerate schema-derived pre-count negative cases plus boundary causes.

    Behavioral change detection lives in `async_v1_answers`; this enumerator
    provides semantic coverage over the Pydantic validation models so every
    reachable field type, bound, pattern, extra-key, version, and model
    validator refusal has a real witness in `generate_refused_cases()`.
    """
    causes: set[_PreCountCauseKey] = set(_PRE_COUNT_BOUNDARY_CAUSES)

    # Pydantic JSON-decoding boundary (`json_invalid`) plus any explicit ValueError
    # raised directly in a `parse_*` entry point (normalized to ("parse", "parse", (), msg)).
    for ep_fn, ep_cls in (
        (billing.parse_snapshot, billing.BillingSnapshot),
        (billing.parse_envelope, billing.TerminalEnvelope),
        (billing.parse_eligibility, billing.Eligibility),
    ):
        causes.add(("parse", ep_cls.__name__, (), "json_invalid"))
        for exc_name, msg in _direct_literal_raises(
            ep_fn, allowed_exc_types=frozenset({"ValueError", "TypeError"})
        ):
            if exc_name == "ValueError":
                causes.add(("parse", "parse", (), msg))
            else:
                causes.add(("parse", "parse", (), f"type_error:{msg}"))

    def _unwrap_ann_strict(model_name: str, field_name: str, info: Any) -> tuple[Any, list[Any]]:
        ann = info.annotation
        metas = list(info.metadata)
        while True:
            origin = get_origin(ann)
            if origin is Union or origin is types.UnionType:
                non_none = [arg for arg in get_args(ann) if arg is not type(None)]
                if len(non_none) != 1:
                    raise AssertionError(
                        f"unclassified Union annotation on {model_name}.{field_name}: {ann!r}"
                    )
                ann = non_none[0]
                continue
            if origin is Annotated:
                ann_args = get_args(ann)
                ann = ann_args[0]
                for meta in ann_args[1:]:
                    if hasattr(meta, "metadata"):
                        metas.extend(meta.metadata)
                    else:
                        metas.append(meta)
                continue
            break
        return ann, metas

    def _walk_model(
        stage: str,
        root_model: str,
        model_cls: type[BaseModel],
        loc_prefix: tuple[str, ...],
    ) -> None:
        if dict(model_cls.model_config) != _EXPECTED_FROZEN_CONFIG:
            raise AssertionError(
                f"unclassified model_config on {model_cls.__name__}: {model_cls.model_config!r}"
            )
        if not loc_prefix:
            causes.add((stage, root_model, (), "model_type"))
        causes.add((stage, root_model, (*loc_prefix, "*"), "extra_forbidden"))

        dec = model_cls.__pydantic_decorators__
        if dec.root_validators:
            raise AssertionError(
                f"unclassified root_validators on {model_cls.__name__}: {sorted(dec.root_validators)}"
            )
        for mv_name, mv in dec.model_validators.items():
            fn = mv.func
            if fn.__qualname__.startswith("Frozen."):
                if fn.__name__ not in _CLASSIFIED_FROZEN_MODEL_VALIDATORS:
                    raise AssertionError(
                        f"unclassified inherited Frozen model validator {mv_name!r} "
                        f"({fn.__qualname__}) on {model_cls.__name__}"
                    )
                if fn.__name__ == "integer_versions":
                    causes.add((stage, root_model, loc_prefix, "value_error:unknown price version"))
                    if stage == "verify":
                        causes.add((stage, root_model, loc_prefix, "value_error:invalid_string"))
                continue
            for _exc_name, msg in _direct_literal_raises(
                fn, allowed_exc_types=frozenset({"ValueError"})
            ):
                causes.add((stage, root_model, loc_prefix, f"value_error:{msg}"))
            if "checked" in fn.__code__.co_names:
                causes.add((stage, root_model, loc_prefix, "value_error:arithmetic_overflow"))
        for fv_name, fv in dec.field_validators.items():
            if not fv.info.fields:
                raise AssertionError(f"unclassified field validator {fv_name!r} on {model_cls.__name__}")
            for _exc_name, msg in _direct_literal_raises(
                fv.func, allowed_exc_types=frozenset({"ValueError"})
            ):
                for target_field in fv.info.fields:
                    causes.add((stage, root_model, (*loc_prefix, target_field), f"value_error:{msg}"))

        for field_name, info in model_cls.model_fields.items():
            field_loc = (*loc_prefix, field_name)
            ann, metas = _unwrap_ann_strict(model_cls.__name__, field_name, info)
            if info.is_required():
                causes.add((stage, root_model, field_loc, "missing"))
            origin = get_origin(ann)
            scalar_err = {type(None): "none_required", int: "int_type", bool: "bool_type", str: "string_type"}.get(ann)
            if scalar_err is not None:
                causes.add((stage, root_model, field_loc, scalar_err))
            elif origin is Literal:
                causes.add((stage, root_model, field_loc, "literal_error"))
            elif origin is tuple:
                causes.add((stage, root_model, field_loc, "tuple_type"))
            elif isinstance(ann, type) and issubclass(ann, BaseModel):
                causes.add((stage, root_model, field_loc, "model_type"))
                _walk_model(stage, root_model, ann, field_loc)
            else:
                raise AssertionError(f"unclassified field annotation on {model_cls.__name__}.{field_name}: {ann!r}")

            for meta in metas:
                if isinstance(meta, Ge) and ann is int:
                    causes.add((stage, root_model, field_loc, "greater_than_equal"))
                elif isinstance(meta, Le) and ann is int:
                    causes.add((stage, root_model, field_loc, "less_than_equal"))
                elif isinstance(meta, MinLen) and (ann is str or origin is tuple):
                    causes.add((stage, root_model, field_loc, "string_too_short" if ann is str else "too_short"))
                elif isinstance(meta, MaxLen) and (ann is str or origin is tuple):
                    causes.add((stage, root_model, field_loc, "string_too_long" if ann is str else "too_long"))
                elif isinstance(meta, Strict) and meta.strict is True and ann in (int, bool):
                    continue
                elif (
                    type(meta).__name__ == "_PydanticGeneralMetadata"
                    and set(vars(meta)) == {"pattern"}
                    and isinstance(getattr(meta, "pattern", None), str)
                    and ann is str
                ):
                    causes.add((stage, root_model, field_loc, "string_pattern_mismatch"))
                else:
                    raise AssertionError(
                        f"unclassified field constraint metadata on {model_cls.__name__}.{field_name}: {meta!r} ({type(meta).__name__})"
                    )

            if origin is tuple:
                elem_args = get_args(ann)
                if not (len(elem_args) == 2 and elem_args[1] is Ellipsis and isinstance(elem_args[0], type) and issubclass(elem_args[0], BaseModel)):
                    raise AssertionError(f"unclassified tuple element annotation on {model_cls.__name__}.{field_name}: {ann!r}")
                item_loc = (*field_loc, "*")
                causes.add((stage, root_model, item_loc, "model_type"))
                _walk_model(stage, root_model, elem_args[0], item_loc)

    for root_cls in (billing.BillingSnapshot, billing.TerminalEnvelope, billing.RawUsage, billing.Eligibility):
        _walk_model("parse", root_cls.__name__, root_cls, ())
    _walk_model("verify", TicketClaims.__name__, TicketClaims, ())
    return causes


_UNREACHABLE_PRE_COUNT_CAUSES: dict[_PreCountCauseKey, str] = {
    ("parse", "Frozen", (), "value_error:unsupported_wire_path"): (
        "handler.parse uses parse_* (which opens an active _WireContext) and RawUsage.model_validate (Python mode)"
    ),
    ("parse", "Frozen", (), "value_error:invalid_string"): (
        "strict_json_loads runs _validate_strings on the whole decoded JSON tree before any model validator runs"
    ),
    ("parse", "Frozen", (), "type_error:unsupported_option: strict=False"): (
        "handler.parse never passes strict=False to Pydantic model validation"
    ),
    ("parse", "Frozen", (), "type_error:unsupported_option: extra"): (
        "handler.parse never passes extra=... to Pydantic model validation"
    ),
    ("parse", "Frozen", (), "type_error:unsupported_option: JSON context must be a dict or None"): (
        "handler.parse never passes a custom validation context to parse_*"
    ),
    ("parse", "Frozen", (), "type_error:JSON text must be bytes or str"): (
        "handler.parse always passes json.dumps(...) str output to parse_*"
    ),
    ("verify", "handler.verify", (), "ticket key unavailable"): (
        "handler._handle returns 200 sync_required('not_eligible') before calling verify when runtime.signer is None"
    ),
    ("verify", "detached_jws", (), "purpose"): (
        "TicketSigner.__init__ enforces trusted.purpose == PURPOSE, matching verify_lookup_ticket's constant PURPOSE"
    ),
    ("verify", "TicketClaims", (), "model_type"): (
        "detached_jws.verify rejects non-dict JWS payloads with JWSError('fields') before TicketClaims.model_validate"
    ),
    ("verify", "TicketClaims", (), "value_error:invalid_string"): (
        "detached_jws._json_bytes rejects non-ASCII bytes and backslash escapes with JWSError('json') before TicketClaims"
    ),
    **{
        ("verify", "TicketClaims", (int_field,), bound_err): (
            "detached_jws._parse_int rejects negative integers and values > MAX_INT with JWSError('integer') "
            "before TicketClaims.model_validate"
        )
        for int_field in ("epoch", "iat", "exp")
        for bound_err in ("greater_than_equal", "less_than_equal")
    },
}


def _assert_handle_blocked(
    monkeypatch: pytest.MonkeyPatch,
    raw: bytes,
    *,
    kind: str = "settle",
    fixture: async_v1.HandlerFixture | None = None,
    synchronous: bool = False,
    expect_status: int,
    expect_counts: int,
    expect_reason: str | None = None,
    expect_cause_type: type[BaseException] | None = None,
    expect_cause_str: str | None = None,
    expect_cause_is_none: bool = False,
    blocked: Sequence[tuple[Any, str]] = (),
    label: str = "",
) -> None:
    """Invoke real `handler.handle` asserting the exact response, count calls, and zero calls to `blocked`."""
    with contextlib.ExitStack() as stack:
        watched = [stack.enter_context(_instrument_calls(monkeypatch, owner, attr)) for owner, attr in blocked]
        resp, exc, counts = _call_real_handle(
            monkeypatch, raw, kind=kind, fixture=fixture, synchronous=synchronous
        )
    assert len(counts) == expect_counts, (label, counts)
    if expect_reason is not None:
        assert exc is None and resp is not None and resp.status_code == expect_status, (label, resp, exc)
        assert json.loads(bytes(resp.body))["data"]["reason"] == expect_reason, label
    else:
        assert resp is None and exc is not None and exc.status_code == expect_status, (label, resp, exc)
        if expect_cause_is_none:
            assert exc.__cause__ is None, (label, exc.__cause__)
        if expect_cause_type is not None:
            assert type(exc.__cause__) is expect_cause_type, (label, type(exc.__cause__), exc.__cause__)
        if expect_cause_str is not None:
            actual_cause = async_v1.cause_label(exc.__cause__) if expect_cause_type is None else str(exc.__cause__)
            assert actual_cause == expect_cause_str, (label, actual_cause, expect_cause_str)
    for (owner, attr), calls in zip(blocked, watched, strict=True):
        assert calls == [], (label, f"{owner}.{attr} must not execute", calls)


def _assert_live_call_observation(
    monkeypatch: pytest.MonkeyPatch,
    raw: bytes,
    owner: Any,
    attr: str,
    check_calls: Callable[[list[Any]], None],
) -> None:
    """Invoke real `handler.handle` on an accepted request and inspect recorded calls to `owner.attr`."""
    with _instrument_calls(monkeypatch, owner, attr) as calls:
        resp, exc, counts = _call_real_handle(monkeypatch, raw)
    assert exc is None and resp is not None and resp.status_code == 202
    assert len(counts) == 1
    check_calls(calls)


def _run_unreachable_pre_count_precedence_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prove every entry in `_UNREACHABLE_PRE_COUNT_CAUSES` via real `handler.handle` plus instrumentation."""
    base = async_v1.baseline_case()
    base_body = base.body
    base_parsed = handler.parse(base.wire_bytes())
    signer = async_v1.make_signer()
    valid_claims = verify_lookup_ticket(
        base.body["settlement_ticket"], [signer.trusted], async_v1.NOW
    ).model_dump(mode="json")
    valid_hdr = detached_jws.canonical({"alg": "EdDSA", "kid": signer.trusted.kid, "typ": TYP})
    snap_json = json.dumps(base_body["billing_snapshot"], separators=(",", ":"))

    def _raw_with_ticket(token: str) -> bytes:
        body = copy.deepcopy(base_body)
        body["settlement_ticket"] = token
        return json.dumps(body, separators=(",", ":")).encode("utf-8")

    def _probe_unsupported_wire_path() -> None:
        with pytest.raises(ValidationError) as direct_exc:
            TypeAdapter(billing.BillingSnapshot).validate_json(snap_json)
        assert async_v1.cause_label(direct_exc.value) == "unsupported_wire_path"
        _assert_live_call_observation(
            monkeypatch, base.wire_bytes(), billing, "_authorized_wire",
            lambda calls: _assert_all(len(calls) >= 3 and all(r.returned and r.result is True for r in calls)),
        )

    def _probe_frozen_invalid_string() -> None:
        with pytest.raises(ValidationError) as direct_exc:
            billing.Eligibility.model_validate({"service_tier": "\ud800"})
        assert async_v1.cause_label(direct_exc.value) == "invalid_string"
        surr_body = copy.deepcopy(base_body)
        surr_body["observed"]["service_tier"] = "default"
        surr_raw = async_v1_refused._mutate_single_json_location(surr_body, ("observed", "service_tier"), '"\\ud800"')
        _assert_handle_blocked(
            monkeypatch, surr_raw, expect_status=400, expect_counts=0,
            expect_cause_type=ValueError, expect_cause_str="invalid_string",
            blocked=((billing.Frozen, "model_validate_json"), (billing.Frozen, "model_validate")),
            label="frozen_invalid_string",
        )

    def _make_option_probe(
        control_fn: Callable[[], Any],
        match_msg: str,
        owner: Any,
        attr: str,
        check_calls: Callable[[list[Any]], None],
    ) -> Callable[[], None]:
        def _probe() -> None:
            with pytest.raises(TypeError, match=match_msg):
                control_fn()
            _assert_live_call_observation(monkeypatch, base.wire_bytes(), owner, attr, check_calls)

        return _probe

    def _probe_ticket_key_unavailable() -> None:
        no_signer_fx = async_v1.HandlerFixture.no_signer()
        with pytest.raises(HTTPException) as direct_exc:
            handler.verify(base_parsed, no_signer_fx.build_runtime(), "settle", async_v1.NOW)
        assert direct_exc.value.status_code == 401 and str(direct_exc.value.__cause__) == "ticket key unavailable"
        _assert_handle_blocked(
            monkeypatch, base.wire_bytes(), fixture=no_signer_fx,
            expect_status=200, expect_counts=0, expect_reason="not_eligible",
            blocked=((handler, "verify"),), label="ticket_key_unavailable",
        )

    def _probe_jws_purpose() -> None:
        wrong_purpose_key = TrustedKey(
            signer.trusted.kid, "wrong-purpose", signer.trusted.public_key_b64url,
            signer.trusted.iss, signer.trusted.aud,
        )
        with pytest.raises(JWSError, match="^purpose$"):
            detached_jws.verify(base_parsed.ticket, [wrong_purpose_key], TYP, PURPOSE)
        with pytest.raises(ValueError, match="ticket key configuration"):
            TicketSigner(signer.private, wrong_purpose_key)
        _assert_live_call_observation(
            monkeypatch, base.wire_bytes(), ticket_mod, "verify",
            lambda calls: _assert_all(
                len(calls) == 2
                and all(r.args[2] == TYP and r.args[3] == PURPOSE and all(k.purpose == PURPOSE for k in r.args[1]) for r in calls)
            ),
        )

    def _probe_ticket_model_type() -> None:
        with pytest.raises(ValidationError) as direct_exc:
            TicketClaims.model_validate([])
        assert direct_exc.value.errors()[0]["type"] == "model_type"
        _assert_handle_blocked(
            monkeypatch, _raw_with_ticket(async_v1_refused._sign_raw_jws_bytes(signer, valid_hdr, b"[]")),
            expect_status=401, expect_counts=0, expect_cause_type=JWSError, expect_cause_str="fields",
            blocked=((TicketClaims, "model_validate"),), label="ticket_model_type",
        )

    def _probe_ticket_invalid_string() -> None:
        with pytest.raises(ValidationError) as direct_exc:
            TicketClaims.model_validate({**valid_claims, "iss": "\ud800"})
        assert async_v1.cause_label(direct_exc.value) == "invalid_string"
        surr_payload = detached_jws.canonical({**valid_claims, "iss": "REPLACE"}).replace(b'"REPLACE"', b'"\\ud800"', 1)
        _assert_handle_blocked(
            monkeypatch, _raw_with_ticket(async_v1_refused._sign_raw_jws_bytes(signer, valid_hdr, surr_payload)),
            expect_status=401, expect_counts=0, expect_cause_type=JWSError, expect_cause_str="json",
            blocked=((TicketClaims, "model_validate"),), label="ticket_invalid_string",
        )

    def _make_ticket_int_bound_probe(field_name: str, bound_err: str) -> Callable[[], None]:
        bad_val = -1 if bound_err == "greater_than_equal" else async_v1.INT64_OVER

        def _probe() -> None:
            with pytest.raises(ValidationError) as direct_exc:
                TicketClaims.model_validate({**valid_claims, field_name: bad_val})
            first_err = direct_exc.value.errors()[0]
            assert first_err["loc"] == (field_name,) and first_err["type"] == bound_err
            _assert_handle_blocked(
                monkeypatch,
                _raw_with_ticket(async_v1_refused._sign_raw_jws_claims(signer, {**valid_claims, field_name: bad_val})),
                expect_status=401, expect_counts=0, expect_cause_type=JWSError, expect_cause_str="integer",
                blocked=((TicketClaims, "model_validate"),), label=f"ticket_int:{field_name}:{bound_err}",
            )

        return _probe

    def _assert_all(cond: bool) -> None:
        assert cond

    probes: dict[_PreCountCauseKey, Callable[[], None]] = {
        ("parse", "Frozen", (), "value_error:unsupported_wire_path"): _probe_unsupported_wire_path,
        ("parse", "Frozen", (), "value_error:invalid_string"): _probe_frozen_invalid_string,
        ("parse", "Frozen", (), "type_error:unsupported_option: strict=False"): _make_option_probe(
            lambda: billing.RawUsage.model_validate({"input_tokens": 1, "output_tokens": 1}, strict=False),
            "unsupported_option: strict=False", billing, "_validation_options",
            lambda calls: _assert_all(len(calls) == 6 and all(r.args[0] is None for r in calls)),
        ),
        ("parse", "Frozen", (), "type_error:unsupported_option: extra"): _make_option_probe(
            lambda: billing.RawUsage.model_validate({"input_tokens": 1, "output_tokens": 1}, extra="ignore"),
            "unsupported_option: extra", billing, "_validation_options",
            lambda calls: _assert_all(len(calls) == 6 and all(r.args[1] is None for r in calls)),
        ),
        ("parse", "Frozen", (), "type_error:unsupported_option: JSON context must be a dict or None"): _make_option_probe(
            lambda: billing.BillingSnapshot.model_validate_json(snap_json, context="bad"),
            "unsupported_option: JSON context must be a dict or None", billing.Frozen, "model_validate_json",
            lambda calls: _assert_all(len(calls) == 3 and all(r.kwargs.get("context") is None for r in calls)),
        ),
        ("parse", "Frozen", (), "type_error:JSON text must be bytes or str"): _make_option_probe(
            lambda: billing.BillingSnapshot.model_validate_json(bytearray(snap_json.encode("utf-8"))),
            "JSON text must be bytes or str", billing.Frozen, "model_validate_json",
            lambda calls: _assert_all(len(calls) == 3 and all(type(r.args[1]) is str for r in calls)),
        ),
        ("verify", "handler.verify", (), "ticket key unavailable"): _probe_ticket_key_unavailable,
        ("verify", "detached_jws", (), "purpose"): _probe_jws_purpose,
        ("verify", "TicketClaims", (), "model_type"): _probe_ticket_model_type,
        ("verify", "TicketClaims", (), "value_error:invalid_string"): _probe_ticket_invalid_string,
        **{
            ("verify", "TicketClaims", (int_field,), bound_err): _make_ticket_int_bound_probe(int_field, bound_err)
            for int_field in ("epoch", "iat", "exp")
            for bound_err in ("greater_than_equal", "less_than_equal")
        },
    }
    assert set(probes) == set(_UNREACHABLE_PRE_COUNT_CAUSES)
    for probe in probes.values():
        probe()


def test_pre_count_unreachable_precedence_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run all 16 executable precedence probes for the unreachable pre-count causes."""
    _run_unreachable_pre_count_precedence_probes(monkeypatch)


def test_pre_count_refusals_cover_every_cause_enumerated_from_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enumerate every pre-count refusal cause from schemas and boundary specs and require 100% coverage."""
    enumerated = _enumerate_pre_count_causes_from_schemas()
    unreachable = set(_UNREACHABLE_PRE_COUNT_CAUSES)
    assert unreachable <= enumerated, f"stale unreachable entries: {sorted(unreachable - enumerated)}"
    for unreach_key, why in _UNREACHABLE_PRE_COUNT_CAUSES.items():
        assert isinstance(why, str) and why.strip() and "\n" not in why, unreach_key

    refused_cases = async_v1.generate_refused_cases()
    observed_by_cause: dict[_PreCountCauseKey, list[str]] = {}

    with _fake_typed_store(monkeypatch):
        for rc in refused_cases:
            rt, stg = rc.handler_runtime(), rc.handler_settings()
            resp, exc, count_calls = invoke_case(rc, runtime=rt, settings=stg)
            assert count_calls == [], (rc.tag, count_calls)
            if exc is not None:
                cause = exc.__cause__
                parsed_rc: handler.Input | None = None
                try:
                    parsed_rc = handler.parse(rc.wire_bytes())
                    stage = "verify"
                except HTTPException:
                    stage = "parse"
                if isinstance(cause, ValidationError):
                    first_err = cause.errors()[0]
                    err_type = str(first_err["type"])
                    norm_loc = tuple("*" if isinstance(p, int) else str(p) for p in first_err["loc"])
                    if err_type == "extra_forbidden" and norm_loc:
                        norm_loc = (*norm_loc[:-1], "*")
                    if err_type == "value_error":
                        ctx = first_err.get("ctx")
                        assert isinstance(ctx, dict) and "error" in ctx, (rc.tag, first_err)
                        key: _PreCountCauseKey = (stage, cause.title, norm_loc, f"value_error:{ctx['error']}")
                    else:
                        key = (stage, cause.title, norm_loc, err_type)
                elif isinstance(cause, json.JSONDecodeError):
                    key = ("parse", "strict_json_loads", (), "json_decode_error")
                elif async_v1.is_int_max_str_digits_error(cause):
                    key = ("parse", "strict_json_loads", (), "int_max_str_digits")
                elif isinstance(cause, JWSError):
                    key = ("verify", "detached_jws", (), str(cause))
                elif cause is None and stage == "verify" and exc.status_code == 400:
                    assert parsed_rc is not None and rt is not None and rt.signer is not None, rc.tag
                    rc_claims = verify_lookup_ticket(parsed_rc.ticket, [rt.signer.trusted], async_v1.NOW)
                    assert billing.canonical_hash(parsed_rc.snapshot) != rc_claims.snapshot_hash, rc.tag
                    key = ("verify", "handler.verify", (), "snapshot_hash_mismatch")
                elif isinstance(cause, TypeError) and stage == "parse":
                    key = ("parse", "parse", (), f"type_error:{cause}")
                else:
                    assert isinstance(cause, ValueError), (rc.tag, type(cause), cause)
                    key = (stage, "parse" if stage == "parse" else "handler.verify", (), str(cause))
            else:
                assert resp is not None and resp.status_code == 200, rc.tag
                payload = json.loads(bytes(resp.body))
                assert payload["data"]["acceptance"]["status"] == "sync_required" and payload["data"]["reason"] == "not_eligible", rc.tag
                key = ("authority", "runtime", (), "no_runtime" if rt is None else "no_signer")
            observed_by_cause.setdefault(key, []).append(rc.tag)

    observed = set(observed_by_cause)
    expected_reachable = enumerated - unreachable
    missing = sorted(expected_reachable - observed)
    unexpected = sorted(observed - expected_reachable)
    assert not missing, f"uncovered pre-count refusal causes ({len(missing)}): {missing[:10]}"
    assert not unexpected, (
        f"unexpected pre-count refusal causes ({len(unexpected)}): "
        f"{[(k, observed_by_cause[k]) for k in unexpected[:10]]}"
    )
    assert observed.isdisjoint(unreachable), (
        f"unreachable causes were observed: "
        f"{[(k, observed_by_cause[k]) for k in sorted(observed & unreachable)]}"
    )
    assert len(unreachable) == 16


_POST_COUNT_IMPLIED_GUARDS: dict[str, str] = {
    "billing.exclusion:unsupported_route": (
        "handler.verify binds observed.route_type and observed.streamed to TicketClaims, "
        "which already restricts route_type to chat.completions/responses/decide and forbids streamed decide"
    ),
    "billing.require_eligible:excluded": (
        "handler._handle runs billing.exclusion(value.observed) and returns sync_required('unsupported_cohort') "
        "before calling price(value) -> billing.evaluate"
    ),
    "billing.evaluate:cost_sum_overflow": (
        "Candidate.supported enforces request_fee_micro == 0 and checked(product + 500_000) bounds each of the "
        "4 terms to INT64_MAX // 1_000_000, so their sum cannot exceed 4 * (INT64_MAX // 1_000_000) << INT64_MAX"
    ),
    "billing.validate_envelope:snapshot_hash_mismatch": (
        "handler.verify already confirmed canonical_hash(snapshot) == claims.snapshot_hash == terminal.snapshot_hash"
    ),
    "billing.validate_envelope:unsupported_endpoint": (
        "billing.evaluate already looked up terminal.selected_endpoint in snapshot.candidates before validate_envelope"
    ),
    "billing.validate_envelope:charge_mismatch": (
        "handler.price already verified amount == terminal.charge_micro and result.usage == terminal.usage "
        "using the exact same deterministic billing.evaluate calculation"
    ),
    "verify_ticket:jws_verify": (
        "pre-count handler.verify already passed the exact token, trusted key, TYP, and PURPOSE through verify_lookup_ticket"
    ),
    "validate_claims:ticket_validity": (
        "verify_lookup_ticket already checked epoch >= 1, iat <= now, 0 < exp - iat <= MAX_TTL_SECONDS, "
        "and generation_id, and _handle returns ticket_expired before verify_ticket whenever now >= claims.exp"
    ),
    "verify_ticket:issuer_or_encoding": (
        "verify_lookup_ticket already checked payload == canonical(claims), iss == key.iss, and aud == key.aud"
    ),
    "verify_ticket:ticket_binding_other_fields": (
        "_handle builds expected from claims.model_dump(mode='json') overriding only journal_region, epoch, "
        "iss=key.iss, and aud='router-settlement', and verify_lookup_ticket already checked iss and aud"
    ),
}


def _run_post_count_implied_guard_probes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    by_tag: dict[str, async_v1.AsyncV1Case],
) -> None:
    """Prove every entry in `_POST_COUNT_IMPLIED_GUARDS` via real `handler.handle` plus instrumentation."""
    base = async_v1.baseline_case()
    base_parsed = handler.parse(base.wire_bytes())
    signer = async_v1.make_signer()
    valid_claims = verify_lookup_ticket(
        base_parsed.ticket, [signer.trusted], async_v1.NOW
    ).model_dump(mode="json")
    refused_by_tag = {rc.tag: rc for rc in async_v1.generate_refused_cases()}

    def _probe_exclusion_unsupported_route() -> None:
        assert billing.exclusion(billing.Eligibility(route_type="images")) == "unsupported_route"
        assert billing.exclusion(billing.Eligibility(route_type="decide", streamed=True)) == "unsupported_route"
        bad_obs = copy.deepcopy(base.body)
        bad_obs["observed"]["route_type"] = "images"
        _assert_handle_blocked(
            monkeypatch, json.dumps(bad_obs, separators=(",", ":")).encode("utf-8"),
            expect_status=401, expect_counts=0, expect_cause_str="terminal binding",
            blocked=((billing, "exclusion"),), label="unsupported_route:images",
        )
        for tag, status in (("refused:decide_streamed", 400), ("refused:ticket_decide_streamed", 401)):
            rc = refused_by_tag[tag]
            _assert_handle_blocked(
                monkeypatch, rc.wire_bytes(), kind=rc.kind, fixture=rc.fixture, synchronous=rc.synchronous,
                expect_status=status, expect_counts=0, blocked=((billing, "exclusion"),), label=tag,
            )

    def _probe_require_eligible_excluded() -> None:
        with pytest.raises(ValueError, match="^tool_cost$"):
            billing.require_eligible(billing.Eligibility(tool_cost=True))
        c = by_tag["exclusion:single:tool_cost"]
        _assert_handle_blocked(
            monkeypatch, c.wire_bytes(), kind=c.kind, fixture=c.fixture, synchronous=c.synchronous,
            expect_status=200, expect_counts=1, expect_reason="unsupported_cohort",
            blocked=((handler, "price"), (billing, "require_eligible")), label="require_eligible_excluded",
        )

    def _probe_cost_sum_overflow_impossible() -> None:
        req_fee_rc = refused_by_tag["refused:candidate:request_fee"]
        _assert_handle_blocked(
            monkeypatch, req_fee_rc.wire_bytes(), expect_status=400, expect_counts=0,
            expect_cause_str="request_fee", blocked=((billing, "evaluate"),), label="request_fee",
        )
        assert len(billing.Rates.model_fields) == 4
        max_single_term = async_v1.INT64_MAX // 1_000_000
        ov_case = by_tag["boundary:overflow:rounding_add_500k"]
        _assert_handle_blocked(
            monkeypatch, ov_case.wire_bytes(), kind=ov_case.kind, fixture=ov_case.fixture,
            expect_status=400, expect_counts=1, expect_cause_str="arithmetic_overflow", label="rounding_overflow",
        )
        max_case = async_v1_cases.max_evaluated_charge_case()
        assert 4 * max_single_term == async_v1.MAX_EVALUATED_CHARGE_MICRO < async_v1.INT64_MAX
        assert billing.checked(4 * max_single_term) == async_v1.MAX_EVALUATED_CHARGE_MICRO
        with _instrument_calls(monkeypatch, handler, "price") as price_calls:
            resp, exc, counts = _call_real_handle(
                monkeypatch, max_case.wire_bytes(), kind=max_case.kind, fixture=max_case.fixture
            )
        assert exc is None and resp is not None and resp.status_code == 200 and len(counts) == 1
        assert json.loads(bytes(resp.body))["data"]["reason"] == "handoff_queue_full"
        assert len(price_calls) == 1 and price_calls[0].returned and price_calls[0].result == async_v1.MAX_EVALUATED_CHARGE_MICRO

    def _probe_validate_envelope_hash() -> None:
        with pytest.raises(ValueError, match="^snapshot_hash_mismatch$"):
            billing.validate_envelope(base_parsed.snapshot, base_parsed.terminal.model_copy(update={"snapshot_hash": "0" * 64}))
        _assert_handle_blocked(
            monkeypatch, refused_by_tag["refused:snapshot_hash_mismatch"].wire_bytes(),
            expect_status=400, expect_counts=0, expect_cause_is_none=True,
            blocked=((billing, "validate_envelope"),), label="ve_hash:snapshot",
        )
        bad_term_body = copy.deepcopy(base.body)
        bad_term_body["terminal"]["snapshot_hash"] = "0" * 64
        _assert_handle_blocked(
            monkeypatch, json.dumps(bad_term_body, separators=(",", ":")).encode("utf-8"),
            expect_status=401, expect_counts=0, expect_cause_str="terminal binding",
            blocked=((billing, "validate_envelope"),), label="ve_hash:terminal",
        )

    def _probe_validate_envelope_endpoint() -> None:
        with pytest.raises(ValueError, match="^unsupported_endpoint$"):
            billing.validate_envelope(base_parsed.snapshot, base_parsed.terminal.model_copy(update={"selected_endpoint": "missing/ep"}))
        ep_case = by_tag["counted_refused:unsupported_selected_endpoint"]
        with (
            _instrument_calls(monkeypatch, billing, "evaluate") as eval_calls,
            _instrument_calls(monkeypatch, billing, "validate_envelope") as ve_calls,
        ):
            resp, exc, counts = _call_real_handle(
                monkeypatch, ep_case.wire_bytes(), kind=ep_case.kind, fixture=ep_case.fixture
            )
        assert resp is None and exc is not None and exc.status_code == 400 and len(counts) == 1
        assert async_v1.cause_label(exc.__cause__) == "unsupported_endpoint"
        assert len(eval_calls) == 1 and not eval_calls[0].returned and ve_calls == []

    def _probe_validate_envelope_charge() -> None:
        with pytest.raises(ValueError, match="^charge_mismatch$"):
            billing.validate_envelope(
                base_parsed.snapshot,
                base_parsed.terminal.model_copy(update={"charge_micro": base_parsed.terminal.charge_micro + 1}),
            )
        charge_case = by_tag["counted_refused:charge_mismatch"]
        _assert_handle_blocked(
            monkeypatch, charge_case.wire_bytes(), kind=charge_case.kind, fixture=charge_case.fixture,
            expect_status=409, expect_counts=1, blocked=((billing, "validate_envelope"),), label="ve_charge:409",
        )
        usage_case = by_tag["counted_refused:usage_mismatch"]
        _assert_handle_blocked(
            monkeypatch, usage_case.wire_bytes(), kind=usage_case.kind, fixture=usage_case.fixture,
            expect_status=400, expect_counts=1, expect_cause_str="usage mismatch",
            blocked=((billing, "validate_envelope"),), label="ve_charge:usage",
        )

    def _probe_verify_ticket_jws() -> None:
        with pytest.raises(JWSError, match="^compact$"):
            verify_ticket("bad", [signer.trusted], valid_claims, async_v1.NOW)
        for tag, expected_jws in (("refused:jws:compact", "compact"), ("refused:wrong_key_ticket", "signature")):
            rc = refused_by_tag[tag]
            _assert_handle_blocked(
                monkeypatch, rc.wire_bytes(), kind=rc.kind, expect_status=401, expect_counts=0,
                expect_cause_type=JWSError, expect_cause_str=expected_jws,
                blocked=((handler, "verify_ticket"),), label=tag,
            )

    def _probe_validate_claims_validity() -> None:
        with pytest.raises(ValueError, match="^ticket validity$"):
            ticket_mod.validate_claims({**valid_claims, "iat": async_v1.NOW - 400, "exp": async_v1.NOW - 100}, async_v1.NOW)
        exp_case = by_tag["counted_refused:expired_ticket_async"]
        _assert_handle_blocked(
            monkeypatch, exp_case.wire_bytes(), kind=exp_case.kind, fixture=exp_case.fixture,
            expect_status=200, expect_counts=1, expect_reason="ticket_expired",
            blocked=((handler, "verify_ticket"), (ticket_mod, "validate_claims")), label="expired_ticket",
        )
        fut_rc = refused_by_tag["refused:future_ticket"]
        _assert_handle_blocked(
            monkeypatch, fut_rc.wire_bytes(), kind=fut_rc.kind, expect_status=401, expect_counts=0,
            expect_cause_str="ticket lookup validity",
            blocked=((handler, "verify_ticket"), (ticket_mod, "validate_claims")), label="future_ticket",
        )

    def _probe_verify_ticket_issuer_or_encoding() -> None:
        hdr = detached_jws.canonical({"alg": "EdDSA", "kid": signer.trusted.kid, "typ": TYP})
        non_canon_tok = async_v1_refused._sign_raw_jws_bytes(signer, hdr, b" " + detached_jws.canonical(valid_claims))
        with pytest.raises(ValueError, match="^ticket issuer or encoding$"):
            verify_ticket(non_canon_tok, [signer.trusted], valid_claims, async_v1.NOW)
        for tag in ("refused:ticket:non_canonical_payload", "refused:ticket:wrong_iss", "refused:ticket:wrong_aud"):
            rc = refused_by_tag[tag]
            _assert_handle_blocked(
                monkeypatch, rc.wire_bytes(), kind=rc.kind, expect_status=401, expect_counts=0,
                expect_cause_str="ticket lookup validity", blocked=((handler, "verify_ticket"),), label=tag,
            )

    def _probe_verify_ticket_other_fields() -> None:
        with pytest.raises(ValueError, match="^ticket binding$"):
            verify_ticket(base_parsed.ticket, [signer.trusted], {**valid_claims, "workspace_id": "ws-different"}, async_v1.NOW)
        with _instrument_calls(monkeypatch, handler, "verify_ticket") as vt_calls:
            resp, exc, counts = _call_real_handle(monkeypatch, base.wire_bytes())
        assert exc is None and resp is not None and resp.status_code == 202 and len(counts) == 1 and len(vt_calls) == 1
        actual_expected = vt_calls[0].args[2]
        assert set(actual_expected) == set(TicketClaims.model_fields)
        for fn in set(TicketClaims.model_fields) - {"journal_region", "epoch", "iss", "aud"}:
            assert actual_expected[fn] == valid_claims[fn], fn
        tb_rc = refused_by_tag["refused:terminal_binding_mismatch"]
        _assert_handle_blocked(
            monkeypatch, tb_rc.wire_bytes(), kind=tb_rc.kind, expect_status=401, expect_counts=0,
            expect_cause_str="terminal binding", blocked=((handler, "verify_ticket"),), label="terminal_binding",
        )
        _assert_authority_mismatch_witness(
            monkeypatch, by_tag["counted_refused:stale_authority_epoch_async"], field_name="epoch", mode="async"
        )

    probes: dict[str, Callable[[], None]] = {
        "billing.exclusion:unsupported_route": _probe_exclusion_unsupported_route,
        "billing.require_eligible:excluded": _probe_require_eligible_excluded,
        "billing.evaluate:cost_sum_overflow": _probe_cost_sum_overflow_impossible,
        "billing.validate_envelope:snapshot_hash_mismatch": _probe_validate_envelope_hash,
        "billing.validate_envelope:unsupported_endpoint": _probe_validate_envelope_endpoint,
        "billing.validate_envelope:charge_mismatch": _probe_validate_envelope_charge,
        "verify_ticket:jws_verify": _probe_verify_ticket_jws,
        "validate_claims:ticket_validity": _probe_validate_claims_validity,
        "verify_ticket:issuer_or_encoding": _probe_verify_ticket_issuer_or_encoding,
        "verify_ticket:ticket_binding_other_fields": _probe_verify_ticket_other_fields,
    }
    assert set(probes) == set(_POST_COUNT_IMPLIED_GUARDS)
    for probe in probes.values():
        probe()




# -- unified post-count refusal specification and witnesses ------------------


@dataclasses.dataclass(frozen=True)
class _PostCountRefusalSpec:
    """Single specification for one post-count refusal witness.

    Unifies the covered post-count guard inventory, expected error/sync_required
    contract, instrumented deciding-guard proof, and optional wire/arithmetic
    validator in one place.
    """

    tag: str
    expect: _CountedRefusalExpectation
    guard_id: str | None = None
    deciding_guard: str | None = None
    validator: Callable[[async_v1.AsyncV1Case], None] | None = None


def _validate_409_amounts(expected_micro: int, claimed_micro: int) -> Callable[[async_v1.AsyncV1Case], None]:
    def _check(case: async_v1.AsyncV1Case) -> None:
        assert (
            case.expected.expected_cost_microdollars,
            case.expected.claimed_cost_microdollars,
        ) == (expected_micro, claimed_micro), case.tag

    return _check


def _validate_zero_tokens_409(expected_claimed: int) -> Callable[[async_v1.AsyncV1Case], None]:
    def _check(case: async_v1.AsyncV1Case) -> None:
        assert (
            case.expected.expected_cost_microdollars,
            case.expected.claimed_cost_microdollars,
        ) == (0, expected_claimed), case.tag
        parsed = handler.parse(case.wire_bytes())
        assert all(getattr(parsed.raw, f) == 0 for f in billing.RawUsage.model_fields)
        assert all(getattr(parsed.terminal.usage, f) == 0 for f in billing.NormalizedUsage.model_fields)
        evaluated = billing.evaluate(
            parsed.snapshot, parsed.terminal.selected_endpoint, parsed.raw, parsed.observed
        )
        assert evaluated.charge_micro == 0 and parsed.terminal.charge_micro == expected_claimed

    return _check


def _validate_usage_diff(expected_diff_fields: set[str]) -> Callable[[async_v1.AsyncV1Case], None]:
    def _check(case: async_v1.AsyncV1Case) -> None:
        parsed = handler.parse(case.wire_bytes())
        evaluated = billing.evaluate(
            parsed.snapshot, parsed.terminal.selected_endpoint, parsed.raw, parsed.observed
        )
        assert evaluated.charge_micro == parsed.terminal.charge_micro, case.tag
        diff_fields = {
            f
            for f in billing.NormalizedUsage.model_fields
            if getattr(evaluated.usage, f) != getattr(parsed.terminal.usage, f)
        }
        assert diff_fields == expected_diff_fields, (case.tag, diff_fields, expected_diff_fields)

    return _check


def _validate_cached_exceeds_input(case: async_v1.AsyncV1Case) -> None:
    parsed = handler.parse(case.wire_bytes())
    cand = next(c for c in parsed.snapshot.candidates if c.endpoint_id == parsed.terminal.selected_endpoint)
    assert cand.prompt_convention == "includes_cache"
    cached_sum = parsed.raw.cache_read_tokens + parsed.raw.cache_creation_tokens
    assert parsed.raw.input_tokens < cached_sum <= async_v1.INT64_MAX
    assert parsed.raw.reasoning_tokens <= parsed.raw.output_tokens


def _validate_reasoning_exceeds_output(case: async_v1.AsyncV1Case) -> None:
    parsed = handler.parse(case.wire_bytes())
    assert parsed.raw.cache_read_tokens + parsed.raw.cache_creation_tokens <= parsed.raw.input_tokens
    assert parsed.raw.reasoning_tokens > parsed.raw.output_tokens


def _validate_cache_sum_overflow(case: async_v1.AsyncV1Case) -> None:
    parsed = handler.parse(case.wire_bytes())
    assert parsed.raw.cache_read_tokens <= async_v1.INT64_MAX
    assert parsed.raw.cache_creation_tokens <= async_v1.INT64_MAX
    assert parsed.raw.cache_read_tokens + parsed.raw.cache_creation_tokens > async_v1.INT64_MAX
    assert parsed.raw.reasoning_tokens <= parsed.raw.output_tokens


def _validate_excludes_cache_total_overflow(case: async_v1.AsyncV1Case) -> None:
    parsed = handler.parse(case.wire_bytes())
    cand = next(c for c in parsed.snapshot.candidates if c.endpoint_id == parsed.terminal.selected_endpoint)
    assert cand.prompt_convention == "excludes_cache"
    cached = parsed.raw.cache_read_tokens + parsed.raw.cache_creation_tokens
    assert cached <= async_v1.INT64_MAX and parsed.raw.input_tokens + cached > async_v1.INT64_MAX
    assert parsed.raw.reasoning_tokens <= parsed.raw.output_tokens


def _validate_product_overflow(case: async_v1.AsyncV1Case) -> None:
    parsed = handler.parse(case.wire_bytes())
    cand = next(c for c in parsed.snapshot.candidates if c.endpoint_id == parsed.terminal.selected_endpoint)
    assert cand.prompt_convention == "includes_cache"
    cached = parsed.raw.cache_read_tokens + parsed.raw.cache_creation_tokens
    assert cached <= parsed.raw.input_tokens and parsed.raw.reasoning_tokens <= parsed.raw.output_tokens
    assert (parsed.raw.input_tokens - cached) * cand.rates.input_micro_per_million > async_v1.INT64_MAX


def _validate_unsupported_endpoint(case: async_v1.AsyncV1Case) -> None:
    parsed = handler.parse(case.wire_bytes())
    assert parsed.terminal.selected_endpoint not in {c.endpoint_id for c in parsed.snapshot.candidates}


def _validate_both_129(case: async_v1.AsyncV1Case) -> None:
    cand = _selected_candidate(json.loads(case.wire_bytes()))
    assert len(cand["endpoint_id"]) == 129 and len(cand["model_id"]) == 129


_POST_COUNT_REFUSAL_SPECS: tuple[_PostCountRefusalSpec, ...] = (
    *(
        _PostCountRefusalSpec(
            f"exclusion:single:{reason}",
            _sync_required_expect("unsupported_cohort", cause=reason),
            guard_id=f"billing.exclusion:{reason}",
        )
        for reason in ("untyped", "non_credits", "settlement_authority", "service_tier", *async_v1_cases.BILLING_EXCLUSION_LOOP_FIELDS)
    ),
    _PostCountRefusalSpec("counted_refused:exclusion:decide_route_disabled", _sync_required_expect("unsupported_cohort", cause="unsupported_route"), guard_id="handler._handle:decide_route_disabled", deciding_guard="decide_route_disabled"),
    _PostCountRefusalSpec("counted_refused:unsupported_selected_endpoint", _counted_bad_request_expect("unsupported_endpoint"), guard_id="billing.evaluate:unsupported_endpoint", validator=_validate_unsupported_endpoint),
    _PostCountRefusalSpec("counted_refused:invalid_raw_accounting:cache_sum_overflow", _counted_bad_request_expect("arithmetic_overflow"), guard_id="billing.evaluate:cache_sum_overflow", validator=_validate_cache_sum_overflow),
    _PostCountRefusalSpec("counted_refused:invalid_raw_accounting:cached_exceeds_input", _counted_bad_request_expect("malformed_usage"), guard_id="billing.evaluate:includes_cache_cached_exceeds_input", validator=_validate_cached_exceeds_input),
    _PostCountRefusalSpec("counted_refused:invalid_raw_accounting:excludes_cache_total_overflow", _counted_bad_request_expect("arithmetic_overflow"), guard_id="billing.evaluate:excludes_cache_total_overflow", validator=_validate_excludes_cache_total_overflow),
    _PostCountRefusalSpec("counted_refused:invalid_raw_accounting:reasoning_exceeds_output", _counted_bad_request_expect("malformed_usage"), guard_id="billing.evaluate:normalized_usage_reasoning_exceeds_output", validator=_validate_reasoning_exceeds_output),
    _PostCountRefusalSpec("counted_refused:pricing_overflow:product", _counted_bad_request_expect("arithmetic_overflow"), guard_id="billing.evaluate:product_overflow", validator=_validate_product_overflow),
    _PostCountRefusalSpec("boundary:overflow:rounding_add_500k", _counted_bad_request_expect("arithmetic_overflow"), guard_id="billing.evaluate:rounding_add_500k_overflow"),
    _PostCountRefusalSpec("counted_refused:charge_mismatch", _counted_conflict_expect(), guard_id="handler.price:amount_mismatch", validator=_validate_409_amounts(75, 76)),
    _PostCountRefusalSpec("counted_refused:charge_at_int64_max", _counted_conflict_expect(), validator=_validate_409_amounts(75, async_v1.INT64_MAX)),
    _PostCountRefusalSpec("counted_refused:usage_mismatch", _counted_bad_request_expect("usage mismatch"), guard_id="handler.price:usage_mismatch", validator=_validate_usage_diff({"reasoning_tokens"})),
    _PostCountRefusalSpec("counted_refused:intent_id:endpoint_129:async", _counted_bad_request_expect("endpoint_id_length"), guard_id="handler.intent:endpoint_id_length"),
    _PostCountRefusalSpec("counted_refused:intent_id:endpoint_129:sync", _counted_bad_request_expect("endpoint_id_length")),
    _PostCountRefusalSpec("counted_refused:intent_id:model_129:async", _counted_bad_request_expect("model_id_length"), guard_id="handler.intent:model_id_length"),
    _PostCountRefusalSpec("counted_refused:intent_id:model_129:sync", _counted_bad_request_expect("model_id_length")),
    _PostCountRefusalSpec("counted_refused:intent_id:both_129:async", _counted_bad_request_expect("endpoint_id_and_model_id_length"), guard_id="handler.intent:endpoint_id_and_model_id_length", validator=_validate_both_129),
    _PostCountRefusalSpec("counted_refused:intent_id:endpoint_512:async", _counted_bad_request_expect("endpoint_id_length")),
    _PostCountRefusalSpec("counted_refused:expired_ticket_async", _sync_required_expect("ticket_expired", cause="ticket validity"), guard_id="handler._handle:ticket_expired"),
    _PostCountRefusalSpec("counted_refused:admission:disabled", _sync_required_expect("disabled", cause="disabled"), guard_id="handler._handle:admission_disabled", deciding_guard="disabled"),
    _PostCountRefusalSpec("counted_refused:sync:refill_unattached", _counted_unavailable_expect("refill_unattached"), guard_id="handler._handle:sync_refill_unattached", deciding_guard="sync_refill_unattached"),
    _PostCountRefusalSpec("counted_refused:stale_authority_epoch_async", _counted_unauthorized_expect("ticket binding"), guard_id="verify_ticket:ticket_binding_epoch"),
    _PostCountRefusalSpec("counted_refused:other_journal_region_async", _counted_unauthorized_expect("ticket binding"), guard_id="verify_ticket:ticket_binding_journal_region"),
    _PostCountRefusalSpec("counted_refused:admission:region_not_accepting", _sync_required_expect("unsupported_cohort", cause="region_not_accepting"), guard_id="handler._handle:region_not_accepting", deciding_guard="region_not_accepting"),
    _PostCountRefusalSpec("counted_refused:admission:pilot_not_allowed", _sync_required_expect("not_eligible", cause="pilot_not_allowed"), guard_id="handler._handle:pilot_not_allowed", deciding_guard="pilot_not_allowed"),
    _PostCountRefusalSpec("counted_refused:admission:fastpath_workspace_excluded", _sync_required_expect("not_eligible", cause="pilot_not_allowed"), deciding_guard="pilot_not_allowed"),
    _PostCountRefusalSpec("counted_refused:admission:fastpath_all_reserved_excluded", _sync_required_expect("not_eligible", cause="pilot_not_allowed"), deciding_guard="pilot_not_allowed"),
    _PostCountRefusalSpec("counted_refused:admission:runtime_without_admission", _sync_required_expect("not_eligible", cause="ticket_not_eligible"), guard_id="handler._handle:ticket_not_eligible", deciding_guard="ticket_not_eligible"),
    _PostCountRefusalSpec("counted_refused:admission:admission_stale", _sync_required_expect("admission_stale", cause="admission_stale"), guard_id="handler.admission_reason:admission_stale", deciding_guard="admission_stale"),
    _PostCountRefusalSpec("counted_refused:admission:drain_unhealthy", _sync_required_expect("drain_unhealthy", cause="drain_unhealthy"), guard_id="handler.admission_reason:drain_unhealthy", deciding_guard="drain_unhealthy"),
    _PostCountRefusalSpec("counted_refused:admission:outbox_health_refresh_unhealthy", _sync_required_expect("drain_unhealthy", cause="drain_unhealthy"), guard_id="async_settle.decode_health:p95_unhealthy", deciding_guard="drain_unhealthy"),
    _PostCountRefusalSpec("counted_refused:admission:unsupported_tier_not_eligible", _sync_required_expect("not_eligible", cause="not_eligible"), guard_id="handler.admission_reason:unsupported_tier_not_eligible", deciding_guard="unsupported_tier"),
    _PostCountRefusalSpec("counted_refused:admission:cap_exceeded", _sync_required_expect("cap_exceeded", cause="cap_exceeded"), guard_id="handler.admission_reason:cap_exceeded", deciding_guard="cap_exceeded"),
    _PostCountRefusalSpec("counted_refused:admission:placeholder_without_health", _sync_required_expect("admission_stale", cause="admission_stale"), deciding_guard="admission_stale"),
    _PostCountRefusalSpec("counted_refused:admission:p95_exact_5_cap_exceeded", _sync_required_expect("cap_exceeded", cause="cap_exceeded"), deciding_guard="cap_exceeded"),
    _PostCountRefusalSpec("counted_refused:admission:stale_health_age_5_over_cap", _sync_required_expect("admission_stale", cause="admission_stale"), deciding_guard="admission_stale"),
    _PostCountRefusalSpec("counted_refused:admission:stale_workspace_age_5_over_cap", _sync_required_expect("admission_stale", cause="admission_stale"), deciding_guard="admission_stale"),
    _PostCountRefusalSpec("counted_refused:admission:negative_p95_at_exact_cap", _sync_required_expect("admission_stale", cause="admission_stale"), deciding_guard="admission_stale"),
    _PostCountRefusalSpec("counted_refused:admission:memory_no_queue", _sync_required_expect("handoff_unhealthy", cause="handoff_unhealthy"), guard_id="handler._handle:memory_no_queue", deciding_guard="memory_no_queue"),
    _PostCountRefusalSpec("counted_refused:admission:memory_no_queue_excluded", _sync_required_expect("unsupported_cohort", cause="tool_cost")),
    _PostCountRefusalSpec("counted_refused:admission:memory_writer_stopped", _sync_required_expect("handoff_unhealthy", cause="handoff_unhealthy"), guard_id="memory_handoff.accept:writer_stopped", deciding_guard="memory_writer_stopped"),
    _PostCountRefusalSpec("boundary:memory_cap:over:memory", _sync_required_expect("handoff_queue_full", cause="handoff_queue_full"), guard_id="memory_handoff.accept:amount_cap_exceeded", deciding_guard="memory_amount_cap"),
    _PostCountRefusalSpec("counted_refused:precedence:exclusion_over_amount_and_usage", _sync_required_expect("unsupported_cohort", cause="tool_cost")),
    _PostCountRefusalSpec("counted_refused:precedence:exclusion_over_amount_and_usage:prompt_output", _sync_required_expect("unsupported_cohort", cause="tool_cost")),
    _PostCountRefusalSpec("counted_refused:precedence:amount_over_usage", _counted_conflict_expect(), validator=_validate_409_amounts(75, 999_999)),
    _PostCountRefusalSpec("counted_refused:precedence:intent_over_expired_async", _counted_bad_request_expect("endpoint_id_length")),
    _PostCountRefusalSpec("counted_refused:precedence:disabled_over_stale_epoch", _sync_required_expect("disabled", cause="disabled")),
    _PostCountRefusalSpec("counted_refused:precedence:stale_epoch_over_region_pilot_and_ineligible", _counted_unauthorized_expect("ticket binding")),
    _PostCountRefusalSpec("counted_refused:usage_disagreement:output", _counted_bad_request_expect("usage mismatch"), validator=_validate_usage_diff({"output_tokens"})),
    _PostCountRefusalSpec("counted_refused:usage_disagreement:cache_read", _counted_bad_request_expect("usage mismatch"), validator=_validate_usage_diff({"cache_read_tokens", "total_prompt_tokens"})),
    _PostCountRefusalSpec("counted_refused:usage_disagreement:cache_creation", _counted_bad_request_expect("usage mismatch"), validator=_validate_usage_diff({"cache_creation_tokens", "total_prompt_tokens"})),
    _PostCountRefusalSpec("counted_refused:usage_disagreement:reasoning", _counted_bad_request_expect("usage mismatch"), validator=_validate_usage_diff({"reasoning_tokens"})),
    _PostCountRefusalSpec("counted_refused:usage_disagreement:prompt", _counted_bad_request_expect("usage mismatch"), validator=_validate_usage_diff({"uncached_input_tokens", "total_prompt_tokens"})),
    _PostCountRefusalSpec("counted_refused:usage_disagreement:raw_reasoning_exceeds_output", _counted_bad_request_expect("malformed_usage"), validator=_validate_reasoning_exceeds_output),
    *(
        _PostCountRefusalSpec(
            f"counted_refused:zero_tokens_positive_charge:{charge_cls}",
            _counted_conflict_expect(),
            validator=_validate_zero_tokens_409(claimed_amount),
        )
        for charge_cls, claimed_amount in (("1", 1), ("s", 250), ("m", 25_000), ("l", 250_000))
    ),
)


_POST_COUNT_TRACE_GUARDS: tuple[tuple[str, Any, str, Callable[[Any], Any]], ...] = (
    ("exclusion", billing, "exclusion", lambda res: res),
    ("price", handler, "price", lambda _res: "ok"),
    ("intent", handler, "intent", lambda _res: "ok"),
    ("finish", handler, "finish", lambda _res: "ok"),
    ("verify_ticket", handler, "verify_ticket", lambda _res: "ok"),
    ("accept_region", Settings, "async_settle_accept_region_allowed", lambda res: bool(res)),
    ("pilot_allows", Settings, "async_settle_pilot_allows", lambda res: bool(res)),
    ("eligible", timing, "eligible", lambda res: bool(res)),
    ("admission_reason", handler, "admission_reason", lambda res: str(res)),
    ("memory_accept", MemoryHandoff, "accept", lambda res: int(res.status_code)),
)


def _assert_post_count_guard_witness(
    monkeypatch: pytest.MonkeyPatch,
    case: async_v1.AsyncV1Case,
    deciding_guard: str,
) -> None:
    """Capture one ordered top-level guard trace through real `handle` and compare with the expected stop point."""
    raw_bytes = case.wire_bytes()
    rt = case.handler_runtime()
    stg = case.handler_settings()
    parsed = handler.parse(raw_bytes)
    claims = handler.verify(parsed, rt, case.kind, async_v1.NOW)

    trace: list[tuple[str, Any]] = []
    active: list[str] = []
    with monkeypatch.context() as mp:
        for guard_name, owner, attr, summarize in _POST_COUNT_TRACE_GUARDS:
            orig = getattr(owner, attr)

            def _make_wrapper(
                fn: Any = orig, name: str = guard_name, fmt: Callable[[Any], Any] = summarize
            ) -> Any:
                def _wrapped(*args: Any, **kwargs: Any) -> Any:
                    if active:
                        return fn(*args, **kwargs)
                    active.append(name)
                    try:
                        res = fn(*args, **kwargs)
                    finally:
                        active.pop()
                    trace.append((name, fmt(res)))
                    return res

                return _wrapped

            mp.setattr(owner, attr, _make_wrapper())
        resp, exc, counts = _call_real_handle(
            mp, raw_bytes, kind=case.kind, fixture=case.fixture, synchronous=case.synchronous
        )

    assert len(counts) == 1, (case.tag, counts)
    prefix_intent: list[tuple[str, Any]] = [("exclusion", None), ("price", "ok"), ("intent", "ok")]
    prefix_pilot: list[tuple[str, Any]] = [*prefix_intent, ("verify_ticket", "ok"), ("accept_region", True), ("pilot_allows", True)]
    expected_trace: list[tuple[str, Any]]
    expected_status: int
    expected_reason: str | None

    if deciding_guard == "decide_route_disabled":
        assert not case.synchronous and claims.route_type == "decide" and not stg.async_settle_decide_route
        expected_trace, expected_status, expected_reason = [("exclusion", None)], 200, "unsupported_cohort"
    elif deciding_guard == "sync_refill_unattached":
        assert case.synchronous and stg.service_surface == "internal"
        expected_trace, expected_status, expected_reason = prefix_intent, 503, None
    elif deciding_guard == "disabled":
        assert not case.synchronous and async_v1.NOW < claims.exp and not stg.async_settle_admission_enabled
        expected_trace, expected_status, expected_reason = prefix_intent, 200, "disabled"
    elif deciding_guard == "region_not_accepting":
        expected_trace = [*prefix_intent, ("verify_ticket", "ok"), ("accept_region", False)]
        expected_status, expected_reason = 200, "unsupported_cohort"
    elif deciding_guard == "pilot_not_allowed":
        assert claims.async_eligible is True
        expected_trace = [*prefix_intent, ("verify_ticket", "ok"), ("accept_region", True), ("pilot_allows", False)]
        expected_status, expected_reason = 200, "not_eligible"
    elif deciding_guard == "ticket_not_eligible":
        assert claims.async_eligible is False
        expected_trace, expected_status, expected_reason = prefix_pilot, 200, "not_eligible"
    elif deciding_guard in ("admission_stale", "drain_unhealthy", "unsupported_tier", "cap_exceeded"):
        expected_reason = "not_eligible" if deciding_guard == "unsupported_tier" else deciding_guard
        if deciding_guard == "unsupported_tier":
            settle_adm = case.fixture.effective_settlement_admission()
            assert settle_adm is not None and settle_adm.tier is not None
            assert async_settle_mod.admission_cap(settle_adm.tier, stg.async_settle_pilot_cap_micro) is None
        elig_step: list[tuple[str, Any]] = [] if rt.admission is None else [("eligible", False)]
        expected_trace, expected_status = [*prefix_pilot, *elig_step, ("admission_reason", expected_reason)], 200
    elif deciding_guard == "memory_no_queue":
        assert stg.async_settle_handoff_mode == "memory" and rt.memory is None
        expected_trace, expected_status, expected_reason = [*prefix_pilot, ("eligible", True)], 200, "handoff_unhealthy"
    elif deciding_guard in ("memory_writer_stopped", "memory_amount_cap"):
        assert stg.async_settle_handoff_mode == "memory" and isinstance(rt.memory, MemoryHandoff)
        expected_reason = "handoff_unhealthy" if deciding_guard == "memory_writer_stopped" else "handoff_queue_full"
        expected_trace = [*prefix_pilot, ("eligible", True), ("memory_accept", 200)]
        expected_status = 200
    else:
        raise AssertionError(f"unhandled deciding_guard: {deciding_guard!r}")

    assert trace == expected_trace, (case.tag, deciding_guard, trace, expected_trace)
    if expected_reason is None:
        assert resp is None and exc is not None and exc.status_code == expected_status, (case.tag, exc)
    else:
        assert exc is None and resp is not None and resp.status_code == expected_status, (case.tag, resp, exc)
        assert json.loads(bytes(resp.body))["data"]["reason"] == expected_reason, case.tag


def test_post_count_refusal_specs_witnesses_implied_probes_and_storage_faults(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the unified post-count refusal spec, guard witnesses, implied probes, authority modes, and storage faults."""
    spec_tags = [s.tag for s in _POST_COUNT_REFUSAL_SPECS]
    assert len(set(spec_tags)) == len(spec_tags)
    covered_guards = [s.guard_id for s in _POST_COUNT_REFUSAL_SPECS if s.guard_id is not None]
    assert len(set(covered_guards)) == len(covered_guards)
    assert set(covered_guards).isdisjoint(_POST_COUNT_IMPLIED_GUARDS)
    assert len(_POST_COUNT_IMPLIED_GUARDS) == 10
    for guard_id, why in _POST_COUNT_IMPLIED_GUARDS.items():
        assert isinstance(why, str) and why.strip() and "\n" not in why, guard_id

    by_tag = {c.tag: c for c in corpus}
    with _fake_typed_store(monkeypatch):
        for spec in _POST_COUNT_REFUSAL_SPECS:
            case, expect = by_tag[spec.tag], spec.expect
            assert case.counted is True and not case.accepted, spec.tag
            assert (case.expected.outcome, case.expected.status_code, case.expected.error_type, case.expected.error_message) == (
                expect.outcome, expect.status, expect.error_type, expect.error_message
            ), spec.tag
            if expect.sync_reason is not None:
                assert case.expected.sync_required_reason == expect.sync_reason, spec.tag
            if expect.cause is not None:
                assert case.expected.cause == expect.cause, spec.tag
            resp, exc, count_calls = invoke_case(case)
            assert len(count_calls) == 1, spec.tag
            if expect.outcome == "sync_required":
                assert exc is None and resp is not None and resp.status_code == 200, spec.tag
                payload = json.loads(bytes(resp.body))
                assert payload["data"]["acceptance"]["status"] == "sync_required" and payload["data"]["reason"] == expect.sync_reason, spec.tag
            else:
                assert resp is None and exc is not None and exc.status_code == expect.status, spec.tag
                assert isinstance(exc.detail, dict), spec.tag
                err = exc.detail["error"]
                assert err["type"] == expect.error_type and err["message"] == expect.error_message, spec.tag
                if expect.status == 503:
                    assert exc.__cause__ is None and exc.headers == {"Retry-After": "1"}, spec.tag
            if spec.validator is not None:
                spec.validator(case)

    # Instrument deciding guard and assert passage through every earlier guard.
    for spec in _POST_COUNT_REFUSAL_SPECS:
        if spec.deciding_guard is not None:
            _assert_post_count_guard_witness(monkeypatch, by_tag[spec.tag], spec.deciding_guard)

    # Authority differences: complete decoded-claims vs effective-runtime diff-set check
    # parameterized over both authority fields and both modes.
    for tag, field_name, mode in (
        ("word:authority:stale_epoch_sync", "epoch", "sync"),
        ("counted_refused:stale_authority_epoch_async", "epoch", "async"),
        ("word:authority:other_journal_region_sync", "journal_region", "sync"),
        ("counted_refused:other_journal_region_async", "journal_region", "async"),
    ):
        _assert_authority_mismatch_witness(monkeypatch, by_tag[tag], field_name=field_name, mode=mode)

    # Instrument observe_health and decode_health on both health refresh witnesses and run
    # a p95-removed control on the unhealthy witness to prove it fails only for p95 > 5s.
    _assert_health_refresh_witnesses(
        monkeypatch,
        healthy=by_tag["boundary:outbox:health_refresh_healthy"],
        unhealthy=by_tag["counted_refused:admission:outbox_health_refresh_unhealthy"],
    )

    # Run all 10 executable implied-guard probes.
    _run_post_count_implied_guard_probes(monkeypatch, by_tag=by_tag)

    # Verify the pinned reviewed set of deferred storage faults carries no claimed answers
    # and resolves every handler_site and reviewed precondition.
    storage_faults = async_v1.REPLAY_STORAGE_FAULTS
    assert {f.name for f in dataclasses.fields(async_v1.ReplayStorageFault)} == {
        "fault_id",
        "handler_site",
        "precondition",
    }
    assert "replay step pins" in (async_v1.ReplayStorageFault.__doc__ or "").lower()
    fault_ids = [f.fault_id for f in storage_faults]
    assert len(set(fault_ids)) == len(fault_ids)
    assert set(fault_ids) == set(_PINNED_DEFERRED_STORAGE_FAULTS)
    for f in storage_faults:
        expected_site, required_terms = _PINNED_DEFERRED_STORAGE_FAULTS[f.fault_id]
        _resolve_service_site(f.handler_site)
        assert f.handler_site == expected_site, (f.fault_id, f.handler_site, expected_site)
        precond_lower = f.precondition.lower()
        for term in required_terms:
            assert term.lower() in precond_lower, (f.fault_id, term, f.precondition)
    state_ids = [o.outcome_id for o in async_v1.REPLAY_STATE_OUTCOMES]
    assert len(set(state_ids)) == len(state_ids)
    assert set(state_ids).isdisjoint(fault_ids)
    corpus_tags = {c.tag for c in corpus}
    assert corpus_tags.isdisjoint(fault_ids) and corpus_tags.isdisjoint(state_ids)


_PINNED_DEFERRED_STORAGE_FAULTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "outbox_reservation_unreadable": ("async_settle_handler._handle", ("ReservationNotOpen", "typed_billing_store")),
    "outbox_reservation_inconsistent_unsettled": ("async_settle_handler._handle", ("ReservationNotOpen", "settled=False")),
    "outbox_reservation_not_open_duplicate_race": ("async_settle_handler._handle", ("ReservationNotOpen", "matching outbox row", "202 duplicate")),
    "outbox_reservation_not_open_worker_settled": ("async_settle_handler._handle", ("ReservationNotOpen", "_claim_one", "200 settled")),
    "outbox_already_exists_duplicate_race": ("async_settle_handler.enqueue_failure", ("AlreadyExists", "matching")),
    "outbox_already_exists_conflict_race": ("async_settle_handler.enqueue_failure", ("AlreadyExists", "conflicting")),
    "outbox_already_exists_unresolved": ("async_settle_handler._handle", ("AlreadyExists", "None")),
    "outbox_enqueue_uncertain_commit": ("async_settle_handler._handle", ("commit", "unconfirmed")),
    "outbox_enqueue_uncertain_commit_retry_succeeds": ("async_settle_handler._handle", ("before writing", "real enqueue", "202 duplicate")),
    "outbox_enqueue_uncertain_commit_lost_reply": ("async_settle_handler._handle", ("commits", "loses its reply", "202 duplicate")),
    "outbox_enqueue_uncertain_commit_worker_settled": ("async_settle_handler._handle", ("_claim_one", "reply is lost", "200 settled")),
    "outbox_enqueue_commit_elapsed_499ms": ("async_settle_handler._handle", ("0.499", "0.5 s", "202 accepted")),
    "outbox_enqueue_commit_elapsed_500ms": ("async_settle_handler._handle", ("0.500", "0.5 s", "503")),
    "outbox_enqueue_commit_elapsed_501ms": ("async_settle_handler._handle", ("0.501", "0.5 s", "503")),
    "outbox_enqueue_uncertain_commit_deadline_competing_conflict": (
        "async_settle_handler._handle",
        ("125-microdollar", "0.500", "409"),
    ),
    "outbox_enqueue_uncertain_commit_deadline_during_auth_read": (
        "async_settle_handler._handle",
        ("0.499", "0.500", "authorization read", "503"),
    ),
    "finish_attach_missing_refill_failed": ("async_settle_handler.finish", ("finish()", "refill")),
    "finish_attach_missing_refill_concurrent_race": (
        "async_settle_handler.finish",
        ("attach_auto_refill", "get_auto_refill()", "0 rows"),
    ),
    "finish_done_row_unreadable": ("async_settle_handler.finish", ("done", "200")),
    "finish_post_apply_conflicting_readback": (
        "async_settle_handler.finish",
        ("125-microdollar", "apply_frozen_settle", "75-microdollar"),
    ),
    "finish_pre_apply_legacy_async_version_readback": (
        "async_settle_handler.finish",
        ("async_version=None", "miss 2", "synchronous"),
    ),
    "lookup_interleave_sync_after_1_abandoned": (
        "async_settle_handler._handle",
        ("release_approved", "miss 1", "200 failed"),
    ),
    "lookup_interleave_sync_pending_to_done_between_reads": (
        "async_settle_handler.finish",
        ("done", "drain worker", "200 settled"),
    ),
    "lookup_interleave_sync_pending_to_done_after_pre_apply_readback": (
        "async_settle_handler.finish",
        ("done", "drain worker", "settle_body", "200 settled"),
    ),
    "lookup_interleave_sync_pending_to_done_after_pre_apply_readback_repair_failed": (
        "settle_outbox_apply._apply_typed",
        ("drain worker", "_repair_durable_delivery", "ACTIVITY_PENDING", "200 settled"),
    ),
    "lookup_interleave_sync_refund_worker_apply_claimed": (
        "settle_outbox_worker._apply_claimed",
        ("_apply_claimed", "second lookup hit", "booked_by='worker'", "200 refunded"),
    ),
    "lookup_interleave_sync_after_3_matching_late_claim": (
        "async_settle_handler.finish",
        ("claimed by drain", "miss 3", "repair body"),
    ),
    "lookup_interleave_sync_after_3_competing_equal_cost_worker_settled": (
        "settle_outbox_apply._apply_typed",
        ("equal-cost 75-microdollar", "reasoning_tokens=1", "drain worker", "miss 3", "409"),
    ),
    "lookup_interleave_sync_after_3_matching_worker_settled": (
        "settle_outbox_apply._apply_typed",
        ("Matching 75-microdollar", "drain worker", "miss 3", "payload_hash"),
    ),
    **{
        spec.fault_id: (
            spec.handler_site,
            (
                "125-microdollar" if spec.insertion == "competing"
                else ("equal-cost 75-microdollar" if spec.insertion == "competing_equal_cost" else "75-microdollar"),
                "real enqueue",
                spec.request_kind,
            ),
        )
        for spec in async_v1_refused.LOOKUP_INTERLEAVING_SPECS
    },
    "finish_apply_unconfirmed_or_front_door_failed": ("async_settle_handler.finish", ("apply_frozen_settle", "200")),
    "finish_pending_row_missing_reservation_marks_dead": (
        "settle_outbox_apply._apply_typed",
        ("Pending 75-microdollar", "missing", "dead", "reservation_missing"),
    ),
    "finish_get_authorization_unavailable": (
        "settle_outbox_apply.apply_frozen_settle",
        ("get_gateway_authorization", "StoreUnavailable", "typed store unavailable", "503"),
    ),
    "finish_pending_row_missing_authorization_marks_dead": (
        "settle_outbox_apply.apply_frozen_settle",
        ("authorization is missing", "dead", "reservation_missing", "503"),
    ),
    "finish_pending_row_damaged_settle_body_marks_dead": (
        "settle_outbox_drain._resolve_row",
        ("settle_body lacks authorization_id", "dead", "invalid_row", "503"),
    ),
    "finish_typed_billing_store_none": (
        "settle_outbox_apply._apply_typed",
        ("typed_billing_store", "None", "typed store unavailable", "503"),
    ),
    "finish_pending_row_credit_release_shortfall_errors": (
        "settle_outbox_apply._apply_typed",
        ("reserved set to zero", "SettleOutcome.ERROR", "apply_frozen_settle error", "503"),
    ),
    "finish_pending_row_credit_release_shortfall_exhausts_retries": (
        "settle_outbox_drain._resolve_row",
        ("seven synchronous setup retries", "+127s", "dead", "attempts=8"),
    ),
    "finish_credit_overrun_marks_debt": (
        "settle_outbox_apply._apply_typed",
        ("74-microdollar hold", "total_credits", "in_debt=True", "200 settled"),
    ),
    "finish_credit_overrun_debt_read_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("read_credit_rows", "StoreUnavailable", "nothing booked", "503"),
    ),
    "finish_credit_overrun_two_shard_covers_from_donor": (
        "settle_outbox_apply._apply_typed",
        ("credit_balance_seed_rows", "148 credits", "donor shard 1", "200 settled"),
    ),
    "finish_credit_overrun_three_shard_unequal_holds": (
        "settle_outbox_apply._apply_typed",
        ("222 credits", "credit hold 74 on shard 1", "key estimate 75 on shard 2", "lowest donor shard 0"),
    ),
    "finish_credit_overrun_three_shard_exact_zero_sum": (
        "settle_outbox_apply._apply_typed",
        ("include_byok_in_limit=False", "exact zero sum", "skips zero-headroom shard 0", "shard 2"),
    ),
    "finish_credit_refund_multi_shard_partial_repay": (
        "settle_outbox_apply._apply_typed",
        ("[2, -10, -80]", "synchronous refund frees 75", "skips positive shard 0", "still marked in_debt=True"),
    ),
    "finish_credit_under_hold_multi_shard_stays_in_debt": (
        "settle_outbox_apply._apply_typed",
        ("[-50, 0, 0]", "distinct from hold 100", "[-25, 0, 0]", "still marked in_debt=True"),
    ),
    "finish_credit_under_hold_payment_claim_after_dispute_won_restore": (
        "settle_outbox_apply._apply_typed",
        ("take_inflow(absorb=None)", "headroom 11", "absorbs only 1", "leaving 4 unrecovered"),
    ),
    "finish_credit_under_hold_multi_shard_exits_debt_and_absorbs_claims": (
        "settle_outbox_apply._apply_typed",
        ("[-10, 0, -4]", "100-microdollar hold", "absorbs 8 across both claims", "landing shard 2"),
    ),
    "finish_credit_under_hold_multi_shard_exits_debt_partial_claims": (
        "settle_outbox_apply._apply_typed",
        ("[-3, 0, 0]", "absorbs all 22 across claims 1", "claim 3 untouched", "keeping principal_recovery"),
    ),
    "finish_credit_under_hold_multi_shard_exact_repay_payment_read_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("135", "[-25, 0, 0]", "unrecovered-payment SELECT unavailable", "skips the payment SELECT"),
    ),
    "finish_credit_under_hold_clears_debt": (
        "settle_outbox_apply._apply_typed",
        ("76-microdollar hold", "in_debt=True", "take_inflow", "in_debt=False"),
    ),
    "finish_credit_under_hold_payment_claim_recovery": (
        "settle_outbox_apply._apply_typed",
        ("credit_workspace_typed_direct", "record_adverse_trust_event", "principal_recovery", "pause_epoch=2"),
    ),
    "finish_credit_under_hold_payment_claim_partial_recovery": (
        "settle_outbox_apply._apply_typed",
        ("2-microdollar adverse refund", "debit_status=partial", "pause_epoch=1", "billing_paused=True"),
    ),
    "finish_credit_under_hold_payment_claim_recovery_keeps_abuse_pause": (
        "settle_outbox_apply._apply_typed",
        ("record_workspace_abuse_and_demote", "replicated abuse pause", "pause_epoch=3", "billing_paused=True"),
    ),
    "finish_credit_under_hold_payment_claim_recovery_abuse_during_lookup": (
        "settle_outbox_apply._apply_typed",
        ("unrelated record_workspace_abuse_and_demote", "first synchronous outbox lookup miss", "unowned demotion commit", "pause_epoch=3"),
    ),
    "finish_credit_independent_checkout_topup_during_lookup": (
        "settle_outbox_apply._apply_typed",
        ("checkout top-up of 10", "first synchronous outbox lookup miss", "160", "charge 75"),
    ),
    "finish_credit_independent_operator_grant_during_lookup": (
        "settle_outbox_apply._apply_typed",
        ("operator grant of 10", "first synchronous outbox lookup miss", "160", "charge 75"),
    ),
    "finish_credit_independent_other_auth_refund_during_lookup": (
        "settle_outbox_apply._apply_typed",
        ("10-microdollar authorization", "independent worker refund", "first synchronous outbox lookup miss", "final reserved 0"),
    ),
    "finish_credit_independent_other_auth_paid_settle_during_lookup": (
        "settle_outbox_apply._apply_typed",
        ("10-microdollar authorization", "apply_frozen_settle", "final usage 85", "independent_records"),
    ),
    "finish_credit_independent_other_auth_paid_settle_after_async_enqueue": (
        "settle_outbox_apply._apply_typed",
        ("10-microdollar authorization", "after the target enqueues", "HTTP 202", "independent_records"),
    ),
    "finish_credit_independent_other_auth_app_markup_zero_during_lookup": (
        "settle_outbox_apply._apply_typed",
        ("0 basis points markup", "800000", "no payout writes", "800075"),
    ),
    "finish_credit_independent_other_auth_app_markup_500bps_during_lookup": (
        "settle_outbox_apply._apply_typed",
        ("500 basis points markup", "800000", "26666", "tr_earnings_balance"),
    ),
    "finish_credit_under_hold_payment_claim_recovery_keeps_doc_pause": (
        "settle_outbox_apply._apply_typed",
        ("update_workspace(billing_paused=True)", "migration pause", "pause_epoch=2", "billing_paused=True"),
    ),
    "finish_credit_under_hold_payment_claim_recovery_prior_clock_ahead": (
        "settle_outbox_apply._apply_typed",
        ("two seconds ahead", "NOW + 2 vs NOW", "without cross-operation monotonicity"),
    ),
    "finish_sync_decide_zero_credit_hold_positive_charge": (
        "settle_outbox_apply._apply_typed",
        ("decisionmodelsio/s1-fast", "estimated_input_tokens=0", "max_output_tokens=1", "credit_total_usage=2"),
    ),
    "finish_ordinary_reaper_snapshot_during_lookup": (
        "settle_outbox_drain.drain_settle_outbox",
        ("NOW + 60", "100/40 heartbeat", "reaped_snapshot", "worker booking of 70"),
    ),
    "finish_ordinary_reaper_unheartbeated_during_lookup": (
        "settle_outbox_drain.drain_settle_outbox",
        ("NOW + 60", "no heartbeat", "refunded", "worker booking of 0"),
    ),
    "finish_ordinary_reaper_unheartbeated_leased_during_lookup": (
        "settle_outbox_drain.drain_settle_outbox",
        ("leased streamed", "no heartbeat", "no front door", "leaves it to its lease", "answers 503", "nothing charged"),
    ),
    "finish_ordinary_reaper_unheartbeated_leased_credit_release_unavailable": (
        "settle_outbox_drain.drain_settle_outbox",
        ("release_credit RETURNING", "releases nothing for a leased row", "never tried", "answers 503", "nothing charged"),
    ),
    "finish_ordinary_reaper_started_before_request": (
        "settle_outbox_drain.drain_settle_outbox",
        ("NOW + 61", "NOW + 62", "pass clock NOW + 61"),
    ),
    "finish_ordinary_reaper_retry_reuses_generation": (
        "settle_outbox_drain.drain_settle_outbox",
        ("reaped at NOW + 61", "booked_by=preexisting", "generation terminal_at"),
    ),
    "finish_ordinary_reaper_snapshot_cache_and_reasoning": (
        "settle_outbox_drain.drain_settle_outbox",
        ("cache_read_input_tokens=10", "reasoning_tokens=5", "persisted generation"),
    ),
    "finish_ordinary_reaper_snapshot_fallback_model_cache_convention": (
        "settle_outbox_drain.drain_settle_outbox",
        ("a-lab/billing-v1", "anthropic/billing-v1@amazon-bedrock/prepaid", "prompt count 110", "charge 75"),
    ),
    "finish_ordinary_reaper_heartbeated_leased_skips_reap": (
        "settle_outbox_drain.drain_settle_outbox",
        ("LEASED_STREAM", "without refunding", "charge 75"),
    ),
    "finish_ordinary_reaper_outbox_guarded_after_stale_scan": (
        "settle_outbox_drain.drain_settle_outbox",
        ("advisory snapshot scan", "OUTBOX_GUARDED", "charge 75"),
    ),
    "finish_sync_settle_preserves_gateway_request_id": (
        "settle_outbox_apply._apply_typed",
        ("gateway_request_id", "rlog_", "charge 75", "preserves gateway_request_id"),
    ),
    "finish_sync_refund_sequential_with_pending_settle_sibling": (
        "settle_outbox_apply._apply_typed",
        ("intent_kind=refund", "pending settle sibling", "terminal_at null"),
    ),
    "finish_sync_settle_overrun_with_pending_refund_sibling": (
        "settle_outbox_apply._apply_typed",
        ("intent_kind=settle", "pending refund sibling", "terminal_at null"),
    ),
    "finish_sync_settle_overrun_with_pending_refund_sibling_debt_read_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("74-to-75 overrun", "all-credit-shards SELECT", "cover_or_mark is skipped", "charge 75"),
    ),
    "finish_sync_settle_overrun_exact_zero_headroom_debt_read_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("initial credits 75", "exact-zero remaining headroom", "all-credit-shards SELECT", "charge 75"),
    ),
    "finish_credit_overrun_already_marked_debt_read_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("initial credits 174", "already marked in_debt=True", "all-credit-shards SELECT", "charge 75"),
    ),
    "finish_credit_refund_unmarked_debt_read_and_debit_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("1-microdollar hold", "all-credit-shards SELECT", "principal recovery debit UPDATE", "charge 0"),
    ),
    "finish_sync_settle_speculative_zero_key_hold_current_windows_sequential_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("skip_key_limit=True", "current key windows", "sequential release_credit RETURNING", "1 to 76"),
    ),
    "finish_sync_settle_speculative_under_hold_sequential_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("76-microdollar hold", "sequential release_credit RETURNING", "speculative batch succeeds", "charge 75"),
    ),
    "finish_sync_settle_speculative_zero_charge_sequential_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("charge 0", "1-microdollar hold", "sequential release_credit RETURNING", "speculative batch succeeds"),
    ),
    "finish_sync_settle_speculative_midnight_cross_sequential_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("2026-10-05T23:59:59Z", "2026-10-06T00:00:00Z", "sequential release_credit RETURNING", "503 finish_unconfirmed"),
    ),
    "finish_sync_settle_speculative_midnight_cross_retries_sequential": (
        "settle_outbox_apply._apply_typed",
        ("2026-10-05T23:59:59Z", "2026-10-06T00:00:00Z", "day_usage 75", "total usage 76"),
    ),
    "finish_sync_refund_sequential_credit_release_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("refund", "1-microdollar hold", "success=True", "503 finish_unconfirmed"),
    ),
    "finish_sync_decide_zero_credit_hold_zero_charge_lock_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("decide-route zero-charge settle", "lock_credit_release_statement", "credit_reserved_micro > 0", "charge 0"),
    ),
    "finish_sync_settle_speculative_fold_retention_second_batch_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("second batch_update", "UNAVAILABLE", "fold_retention", "charge 75"),
    ),
    "finish_sync_settle_activity_outbox_disabled_leaves_retention_unarmed": (
        "settle_outbox_apply._apply_typed",
        ("operational_analytics_outbox", "activity_durable", "terminal_at unarmed", "charge 75"),
    ),
    "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback": (
        "settle_outbox_apply._apply_typed",
        ("request_record_write_mode='legacy'", "typed_zero", "legacy entity fallback", "charge 75"),
    ),
    "finish_pending_row_key_release_shortfall_errors": (
        "settle_outbox_apply._apply_typed",
        ("tr_key_limit", "key_release_zero", "key_count != 1", "503 finish_unconfirmed"),
    ),
    "finish_leased_settle_missing_shard_falls_back_to_shard_zero": (
        "settle_outbox_apply._apply_leased",
        ("stale count 16", "reshard_key_usage", "falls back to shard 0", "usage 75 once"),
    ),
    "finish_ordinary_settle_skip_key_limit_missing_shard": (
        "settle_outbox_apply._apply_typed",
        ("skip_key_limit=True", "reshard_key_usage", "falls back to shard 0", "usage 75"),
    ),
    "finish_ordinary_settle_skip_key_limit_missing_shard_payment_read_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("free=0", "unrecovered-payment SELECT", "returns early on free=0", "charge 75"),
    ),
    "finish_ordinary_refund_skip_key_limit_missing_shard": (
        "settle_outbox_apply._apply_typed",
        ("skip_key_limit=True", "reshard_key_usage", "actual_micro == 0", "untouched"),
    ),
    "finish_ordinary_refund_skip_key_limit_missing_shard_exists_read_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("key_limit_exists SELECT", "bound shard 6", "rolls back", "503 finish_unconfirmed"),
    ),
    "finish_worker_books_across_midnight_during_lookup": (
        "settle_outbox_apply._apply_typed",
        ("NOW - 2", "NOW - 1", "2026-10-06T00:00:00Z", "worker's clock"),
    ),
    "finish_sibling_retention_armed_by_earlier_clock_second_committer": (
        "settle_outbox_drain._resolve_row",
        ("00:01:02Z", "00:01:01Z", "completes refund second"),
    ),
    "finish_paid_settle_preserves_later_midnight_key_window": (
        "settle_outbox_apply._apply_typed",
        ("NOW - 10", "release_key", "2026-10-06T00:00:00Z", "day_usage=76"),
    ),
    "finish_retry_first_completed_sibling_preserves_retention": (
        "settle_outbox_drain._resolve_row",
        ("outbox_sync_refund_after_settle_winner", "00:01:01Z", "NOW + 61", "200"),
    ),
    "finish_sync_settle_after_sync_refund_no_row_sibling_lookup_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("no durable outbox row", "StoreUnavailable", "refund lookups", "200 refunded"),
    ),
    "finish_sync_settle_after_sync_settle_no_row_park_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("no durable outbox row", "park raises StoreUnavailable", "200 settled"),
    ),
    "finish_post_booking_mark_unavailable": (
        "async_settle_handler.finish",
        ("SpannerSettleOutbox.mark", "StoreUnavailable", "503", "refill note"),
    ),
    "finish_post_booking_readback_unavailable": (
        "async_settle_handler.finish",
        ("SpannerSettleOutbox.get", "StoreUnavailable", "503", "refill note"),
    ),
    "finish_post_booking_activity_pending": (
        "settle_outbox_apply._apply_typed",
        ("activity_durable=False", "ACTIVITY_PENDING", "booked_by='request'", "200 settled"),
    ),
    "finish_post_booking_activity_repair_succeeds": (
        "settle_outbox_apply._apply_typed",
        ("activity_durable=False", "repair succeeding", "booked_by='request'", "200 settled"),
    ),
    "finish_read_typed_reservation_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("read_typed_reservation", "StoreUnavailable", "typed store unavailable", "200 settled"),
    ),
    "finish_zero_cost_settle_after_refund_activity_repair_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("Zero-cost settle", "ACTIVITY_PENDING", "200 refunded"),
    ),
    "finish_zero_cost_settle_after_refund_sibling_lookup_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("Zero-cost settle", "refund lookups", "200 refunded"),
    ),
    "finish_typed_finalize_lost_reply_sync": (
        "async_settle_handler.finish",
        ("Direct synchronous", "tr_finalize", "ServiceUnavailable", "charge 75"),
    ),
    "finish_typed_finalize_lost_reply_pending": (
        "async_settle_handler.finish",
        ("Accepted pending", "tr_finalize", "ServiceUnavailable", "typed store unavailable"),
    ),
    "finish_typed_finalize_unavailable": (
        "settle_outbox_apply._apply_typed",
        ("typed_finalize_gateway", "StoreUnavailable", "attempts=0", "typed store unavailable"),
    ),
    "finish_typed_finalize_unavailable_second_retry": (
        "settle_outbox_drain._resolve_row",
        ("Second synchronous retry", "typed store unavailable", "activity repair timestamp"),
    ),
    "finish_activity_repair_at_6h_boundary": (
        "settle_outbox_drain._resolve_row",
        ("21600s", "StoreUnavailable", "attempts=0", "200 settled"),
    ),
    "finish_activity_repair_past_6h_expired": (
        "settle_outbox_drain._resolve_row",
        ("21601s", "dead", "activity_repair_expired", "200 settled"),
    ),
    "finish_activity_repair_typed_outage_preserves_since_to_expiry": (
        "settle_outbox_drain._resolve_row",
        ("21540s", "read_typed_reservation", "21601s", "activity_repair_expired"),
    ),
    "finish_activity_repair_succeeds_resolves_pending": (
        "settle_outbox_apply._apply_typed",
        ("settled without resolution", "done", "200 settled"),
    ),
    "finish_activity_repair_future_since_clamped": (
        "settle_outbox_drain._resolve_row",
        ("+3600s", "clamps since", "attempts=0"),
    ),
    "finish_leased_undecided_at_60s_parks": (
        "settle_outbox_drain._leased_undecided_park_seconds",
        ("60s later", "fast path undecided", "attempts=0", "+60s"),
    ),
    "finish_leased_undecided_at_3h_boundary": (
        "settle_outbox_apply._apply_leased",
        ("10800s", "fast path undecided", "attempts=0", "+300s"),
    ),
    "finish_leased_undecided_past_3h_errors": (
        "settle_outbox_apply._apply_leased",
        ("10801s", "apply_frozen_settle error", "attempts=1", "+1s"),
    ),
    "finish_leased_settle_after_zero_settled_marks_done": (
        "settle_outbox_apply._apply_leased",
        ("settled at 0", "done", "200 refunded"),
    ),
    "finish_leased_refund_after_zero_settled_marks_done": (
        "settle_outbox_apply._apply_leased",
        ("refund", "ALREADY_RELEASED_FREE", "done", "200 refunded"),
    ),
    "finish_leased_refund_won_finalizes": (
        "settle_outbox_apply._apply_leased",
        ("won/refund/0", "typed_finalize_leased_result", "done", "200 refunded"),
    ),
    "finish_leased_refund_won_preserves_prior_day_windows": (
        "settle_outbox_apply._apply_leased",
        ("preceding day's floors", "2026-10-05T00:00:00Z", "unchanged", "200 refunded"),
    ),
    "finish_leased_settle_won_refund_parks": (
        "fastpath_settle.forward_terminal",
        ("won/refund/0", "no zero-reap mark", "outbox row done", "200 refunded"),
    ),
    "finish_leased_refund_closed_settled_parks": (
        "fastpath_settle.forward_terminal",
        ("closed paid settled", "cost 70", "Undecided", "503 finish_unconfirmed"),
    ),
    "finish_leased_stream_closed_reaped_snapshot_finalizes": (
        "fastpath_settle.forward_terminal",
        ("no setup finalization", "reaped_snapshot", "100/40", "zero benchmark events"),
    ),
    "finish_leased_settle_closed_refund_finalizes": (
        "settle_outbox_apply._apply_leased",
        ("closed prior refund", "known cost 0", "success=False", "200 refunded"),
    ),
    "finish_leased_frontdoor_failed_parks_pending_row": (
        "settle_outbox_apply._apply_leased",
        ("front door answers failed", "fast path undecided", "attempts=0"),
    ),
    "finish_leased_frontdoor_recorded_parks_pending_row": (
        "settle_outbox_apply._apply_leased",
        ("front door answers recorded", "LeaseRecordedOutcome", "503 lease_recorded"),
    ),
    "finish_leased_frontdoor_recorded_then_worker_refunded": (
        "async_settle_handler.finish",
        ("front door answers recorded", "typed_finalize_leased_result", "200 refunded", "charge 0"),
    ),
    "finish_leased_frontdoor_recorded_past_3h_errors": (
        "settle_outbox_apply._apply_leased",
        ("10801 seconds", "ApplyOutcome.ERROR", "503 finish_unconfirmed"),
    ),
    "finish_leased_frontdoor_recorded_no_outbox_row": (
        "async_settle_handler.finish",
        ("no prior outbox row", "front door answers recorded", "503 lease_recorded"),
    ),
    "finish_leased_typed_finalize_unavailable": (
        "settle_outbox_apply._apply_leased",
        ("typed_finalize_leased_result", "StoreUnavailable", "typed store unavailable", "+60s"),
    ),
    "finish_leased_paid_settle_finalizes": (
        "settle_outbox_apply._apply_leased",
        ("won/settle/75", "typed_finalize_leased_result", "leased_charge=75", "200 settled"),
    ),
    "finish_leased_paid_settle_sharded_finalizes": (
        "settle_outbox_apply._apply_leased",
        ("16 partitioned usage shards", "shard 6", "key_usage=75", "200 settled"),
    ),
    "finish_leased_paid_settle_cache_refresh_uses_booking_shard": (
        "settle_outbox_apply._apply_leased",
        ("warmed at 1", "16 shards", "past its TTL", "shard 0"),
    ),
    "finish_leased_settle_closed_different_charge_finalizes": (
        "fastpath_settle.forward_terminal",
        ("closed paid disposition", "cost 70", "reconciles", "200 settled"),
    ),
    "finish_leased_settle_won_different_charge_finalizes": (
        "fastpath_settle.forward_terminal",
        ("won/settle", "charge 70", "closed=False", "200 settled"),
    ),
    "finish_leased_settle_closed_released_finalizes": (
        "fastpath_settle.forward_terminal",
        ("closed released", "known cost 0", "200 refunded"),
    ),
    "finish_leased_settle_closed_pending_unknown_cost_parks": (
        "fastpath_settle.forward_terminal",
        ("closed pending", "unknown cost", "503 finish_unconfirmed"),
    ),
    "finish_leased_settle_closed_reaped_snapshot_no_snapshot_finalizes": (
        "fastpath_settle.forward_terminal",
        ("no snapshot", "reaped_snapshot", "marked refund", "100/50 generation", "200 refunded"),
    ),
    "finish_leased_reaped_snapshot_retry": (
        "settle_outbox_apply.apply_frozen_settle",
        ("heartbeat (70)", "REAPED_SNAPSHOT", "leased_charge=70", "noted for refill"),
    ),
    "finish_leased_reaped_snapshot_retry_sibling_lookup_unavailable": (
        "settle_outbox_apply.apply_frozen_settle",
        ("reaped leased stream", "StoreUnavailable", "REAPED_SNAPSHOT", "sibling refund lookup"),
    ),
    "handler_deadline_near_limit": ("async_settle_handler.handle", ("1.999", "started + 2")),
    "handler_deadline_exceeded": ("async_settle_handler.handle", ("started + 2", "monotonic")),
    "handler_deadline_exceeded_during_followups": (
        "async_settle_handler.handle",
        ("started + 2", "note_followups()", "503"),
    ),
    "handler_transient_store_error": ("async_settle_handler.handle", ("Transient", "handle()")),
    "outbox_admission_refresh_health_expires_during_read": (
        "async_settle.AdmissionCache.eligible",
        ("10.125", "5.125", "admission_stale"),
    ),
    "outbox_admission_health_refresh_at_1s_boundary_unhealthy": (
        "async_settle.AdmissionCache.eligible",
        ("9.0", "1s boundary", "drain_unhealthy"),
    ),
    "outbox_admission_refresh_workspace_expires_during_health_read": (
        "async_settle.AdmissionCache.eligible",
        ("10.125", "5.125", "admission_stale"),
    ),
    "outbox_admission_health_refresh_subsecond_suppressed_after_failure": (
        "async_settle.AdmissionCache.eligible",
        ("9.125", "suppresses health refresh", "drain_unhealthy"),
    ),
    "outbox_admission_health_refresh_at_0s_suppressed": (
        "async_settle.AdmissionCache.eligible",
        ("0s elapsed", "suppresses health refresh", "drain_unhealthy"),
    ),
    "outbox_admission_health_refresh_clock_zero_accepted": (
        "async_settle.observe_health",
        ("clock 0.0", "202"),
    ),
    "outbox_admission_negative_pending_rejected": (
        "async_settle.AdmissionCache.eligible",
        ("pending_micro=-1", "admission_stale"),
    ),
    "outbox_admission_bool_tier_rejected": (
        "async_settle.admission_cap",
        ("tier=True", "not_eligible"),
    ),
    "outbox_admission_bool_pending_rejected": (
        "async_settle.AdmissionCache.eligible",
        ("pending_micro=True", "admission_stale"),
    ),
    **{
        fid: (site, ("malformed record", detail, "drain_unhealthy"))
        for fid, site, detail in async_v1_refused.INVALID_HEALTH_REFRESH_SPECS
    },
    "outbox_admission_health_refresh_exact_4096_bytes_accepted": (
        "async_settle.valid_health_record",
        ("exactly 4096 bytes", "accepts", "202"),
    ),
    "outbox_admission_cache_full_entry_missing": (
        "async_settle.AdmissionCache.eligible",
        ("4096", "target workspace missing", "admission_stale"),
    ),
    "outbox_admission_workspace_read_unavailable": (
        "async_settle.AdmissionCache.eligible",
        ("StoreUnavailable", "fails closed", "admission_stale"),
    ),
    "outbox_admission_health_refresh_incomplete_record": (
        "async_settle.observe_health",
        ("complete=False", "drain_unhealthy"),
    ),
    "outbox_admission_health_refresh_clock_advances_during_read": (
        "async_settle.AdmissionCache.eligible",
        ("10.25", "NOW-4.8", "202 accepted"),
    ),
    "memory_admission_cached_only_skips_health_read": (
        "async_settle.AdmissionCache.eligible",
        ("cached_only", "health_read", "202 accepted"),
    ),
    "outbox_admission_cache_full_prunes_stale_entry": (
        "async_settle.AdmissionCache.eligible",
        ("4095", "prunes", "202 accepted"),
    ),
    "outbox_admission_full_cache_refresh_keeps_peer_demand": (
        "async_settle.AdmissionCache.eligible",
        ("4096-entry", "AdmissionRefresher.refresh_once()", "202 accepted", "one outbox row"),
    ),
    "outbox_admission_stale_workspace_refreshes_at_5s": (
        "async_settle.AdmissionCache.eligible",
        ("5s", "read()", "202 accepted"),
    ),
    "outbox_admission_ignores_installed_memory_queue": (
        "async_settle_handler._handle",
        ("installed MemoryHandoff", "tier-1 cap", "admission_stale"),
    ),
    "outbox_admission_lock_contended": (
        "async_settle.AdmissionCache.eligible",
        ("lock double", "0.2s", "nonblocking", "admission_stale"),
    ),
    "zero_reap_sync_settle_records_once": (
        "async_settle_handler._apply_with_zero_reap",
        ("zero reap", "zero cost", "once", "200 refunded"),
    ),
    "zero_reap_sync_settle_pending_intent_marks_done": (
        "async_settle_handler._finish",
        ("unleased pending", "marks the intent done", "200 refunded"),
    ),
    "zero_reap_sync_settle_leased_pending_intent_leaves_pending": (
        "async_settle_handler._finish",
        ("leased pending", "leaves the leased intent pending", "200 refunded"),
    ),
    "zero_reap_sync_settle_dead_intent_records_and_keeps_dead": (
        "async_settle_handler._finish",
        ("dead async-v1", "leaves the dead intent unchanged", "200 refunded"),
    ),
    "zero_reap_sync_settle_duplicate_already_recorded": (
        "settle_outbox_apply._apply_zero_reap_settle",
        ("finalized_generation_id", "already set", "no new records"),
    ),
    "zero_reap_sync_settle_duplicate_after_generation_deleted": (
        "settle_outbox_apply._apply_zero_reap_settle",
        ("finalized_generation_id", "deleted", "writes nothing"),
    ),
    "zero_reap_sync_settle_conflict_different_payload": (
        "async_settle_handler._handle",
        ("different payload hash", "409 conflict"),
    ),
    "zero_reap_sync_settle_conflict_abandoned_intent": (
        "async_settle_handler._finish",
        ("release_approved", "409 conflict"),
    ),
    "zero_reap_sync_settle_conflict_legacy_async_version": (
        "async_settle_handler._handle",
        ("async_version=None", "409 conflict"),
    ),
    "zero_reap_sync_settle_conflict_raced_pending_insert": (
        "async_settle_handler._apply_with_zero_reap",
        ("ZeroReapIntentConflict", "409 conflict"),
    ),
    "zero_reap_async_duplicate_reconciles_outstanding": (
        "async_settle_handler._resolve_duplicate",
        ("finish_here", "finalized_generation_id", "200 refunded"),
    ),
    "zero_reap_async_duplicate_on_excluded_reconciles": (
        "async_settle_handler._resolve_duplicate",
        ("tool_cost=True", "reconciles", "200 refunded"),
    ),
    "zero_reap_async_duplicate_on_price_error_reconciles": (
        "async_settle_handler._resolve_duplicate",
        ("price evaluation disagrees", "reconciles", "200 refunded"),
    ),
    "zero_reap_async_duplicate_on_admission_disabled_reconciles": (
        "async_settle_handler._handle",
        ("admission disabled", "reconciles", "200 refunded"),
    ),
    "zero_reap_async_duplicate_already_recorded": (
        "async_settle_handler._resolve_duplicate",
        ("done settle intent", "already set", "writes nothing"),
    ),
    "zero_reap_async_fresh_settle_reservation_not_open": (
        "async_settle_handler._handle",
        ("sync_required", "reservation_not_open"),
    ),
    "zero_reap_sync_done_intent_outstanding_returns_503": (
        "async_settle_handler._finish",
        ("done async-v1", "503", "done_row_unreadable"),
    ),
    "zero_reap_sync_refund_no_generation": (
        "settle_outbox_apply._apply_typed",
        ("refund", "no generation", "200 refunded"),
    ),
    "zero_reap_sync_missing_generation_capability_503": (
        "async_settle_handler._finish",
        ("_generation_records_enabled", "503", "finish_unconfirmed"),
    ),
    "zero_reap_sync_settle_race_loser_rereads_winner": (
        "settle_outbox_apply._apply_zero_reap_settle",
        ("typed_record_zero_reap_settle", "rereads the winner", "200 refunded"),
    ),
    "zero_reap_sync_competing_zero_reap_after_initial_read": (
        "async_settle_handler._finish",
        ("_reconcile_outstanding_zero_reap", "zero cost", "200 refunded"),
    ),
    "zero_reap_sync_leased_finalize_race_recovers": (
        "settle_outbox_apply._apply_leased",
        ("leased", "ZeroReapAuthorizationSettled", "_apply_zero_reap_settle", "200 refunded"),
    ),
    "zero_reap_sync_leased_undecided_recovers": (
        "async_settle_handler._finish",
        ("leased", "undecided", "before resolution", "200 refunded"),
    ),
    "zero_reap_sync_leased_undecided_expired_recovers": (
        "settle_outbox_apply._apply_leased",
        ("10,801s", "undecided", "expired", "200 refunded"),
    ),
    "zero_reap_sync_leased_undecided_expired_guarded_mark_recovers": (
        "settle_outbox_drain._resolve_row",
        ("10,801s", "pre-resolution read", "guard_zero_reap=True", "200 refunded"),
    ),
    "zero_reap_memory_fresh_accept_does_not_resolve": (
        "async_settle_memory.MemoryHandoff.accept",
        ("MemoryHandoff", "202 accepted", "no Spanner writes"),
    ),
    "zero_reap_memory_duplicate_does_not_reconcile": (
        "async_settle_memory.MemoryHandoff.accept",
        ("MemoryHandoff", "202 duplicate", "reconcile_here=None"),
    ),
    "zero_reap_uncertain_sdk_unknown_maps_503": (
        "async_settle_handler.finish",
        ("Unknown", "uncertain_store_error_types", "transient_store_error"),
    ),
}


def _resolve_service_site(handler_site: str) -> tuple[Any, str]:
    """Resolve `module.qualname` under `trusted_router.services` into `(owner, attr_name)`."""
    parts = handler_site.split(".")
    assert len(parts) >= 2, f"invalid handler_site: {handler_site!r}"
    mod = importlib.import_module(f"trusted_router.services.{parts[0]}")
    owner: Any = mod
    for part in parts[1:-1]:
        owner = inspect.getattr_static(owner, part)
    attr_name = parts[-1]
    target = inspect.getattr_static(owner, attr_name)
    assert callable(target), f"handler_site is not callable: {handler_site!r}"
    return owner, attr_name


def _assert_authority_mismatch_witness(
    monkeypatch: pytest.MonkeyPatch,
    case: async_v1.AsyncV1Case,
    *,
    field_name: str,
    mode: str,
) -> None:
    """Assert decoded ticket claims differ from effective runtime in exactly `field_name`."""
    assert case.mode == mode and case.ticket_live is True, case.tag
    assert case.accepted is (mode == "sync"), case.tag
    rt = case.handler_runtime()
    assert rt.signer is not None, case.tag
    decoded_claims = verify_lookup_ticket(
        case.body["settlement_ticket"], [rt.signer.trusted], async_v1.NOW
    ).model_dump(mode="json")
    runtime_expected = {
        **decoded_claims,
        "journal_region": rt.effective_journal_region,
        "epoch": rt.epoch,
        "iss": rt.signer.trusted.iss,
        "aud": "router-settlement",
    }
    diff_keys = {k for k in TicketClaims.model_fields if runtime_expected[k] != decoded_claims[k]}
    assert diff_keys == {field_name}, (
        case.tag,
        diff_keys,
        decoded_claims[field_name],
        runtime_expected[field_name],
    )
    if mode == "async":
        with _instrument_calls(monkeypatch, handler, "verify_ticket") as vt_calls:
            resp, exc, counts = _call_real_handle(
                monkeypatch, case.wire_bytes(), kind=case.kind, fixture=case.fixture
            )
        assert resp is None and exc is not None and exc.status_code == 401, case.tag
        assert str(exc.__cause__) == "ticket binding" and len(counts) == 1, case.tag
        assert len(vt_calls) == 1 and not vt_calls[0].returned, case.tag
        actual_expected = vt_calls[0].args[2]
        actual_diff_keys = {
            k for k in TicketClaims.model_fields if actual_expected[k] != decoded_claims[k]
        }
        assert actual_diff_keys == {field_name}, (case.tag, actual_diff_keys)
    else:
        with _instrument_calls(monkeypatch, handler, "verify_ticket") as vt_calls:
            res = _run_case_with_seeded_reservation(case, monkeypatch)
        assert vt_calls == [] and len(res.count_calls) == 1, case.tag
        assert res.status_code == 200 == case.expected.status_code and res.outbox_count == 0
        assert res.payload["data"]["acceptance"]["status"] == "duplicate"
        assert res.payload["data"]["trusted_router_settlement"]["settlement_status"] == "settled"
        assert res.reservation["actual_micro"] == case.expected.expected_cost_microdollars


def _assert_health_refresh_witnesses(
    monkeypatch: pytest.MonkeyPatch,
    *,
    healthy: async_v1.AsyncV1Case,
    unhealthy: async_v1.AsyncV1Case,
) -> None:
    """Verify observe_health and decode_health on both refresh witnesses plus an admitting p95-removed control."""

    def _run_refresh(case: async_v1.AsyncV1Case, expected_p95: float, *, expect_admit: bool) -> None:
        with monkeypatch.context() as mp:
            with (
                _instrument_calls(mp, async_settle_mod, "observe_health") as obs_calls,
                _instrument_calls(mp, async_settle_mod, "decode_health") as dec_calls,
            ):
                res = _run_case_with_seeded_reservation(case, mp)
        assert len(obs_calls) == 1 and len(dec_calls) == 1
        rec, wall = obs_calls[0].args[0], obs_calls[0].kwargs["wall"]
        assert isinstance(rec, dict) and rec["complete"] is True, (case.tag, rec)
        assert 0 <= wall - rec["observed_at"] < async_settle_mod.CACHE_SECONDS, (case.tag, rec, wall)
        assert 0 <= wall - rec["worker_heartbeat"] < async_settle_mod.CACHE_SECONDS, (case.tag, rec, wall)
        obs = obs_calls[0].result
        assert isinstance(obs, async_settle_mod.DrainHealth) and obs.p95_age_seconds == expected_p95
        if expect_admit:
            assert dec_calls[0].result == obs and res.status_code == 202
            assert res.payload["data"]["acceptance"]["status"] == "accepted"
        else:
            assert dec_calls[0].result is None and res.status_code == 200
            assert res.payload["data"]["reason"] == "drain_unhealthy"

    _run_refresh(healthy, 4.0, expect_admit=True)
    _run_refresh(unhealthy, 6.0, expect_admit=False)

    # Control: identical unhealthy witness with only the p95 > 5 condition removed must admit (202).
    ctrl_rt, ctrl_stg = unhealthy.handler_runtime(), unhealthy.handler_settings()
    assert ctrl_rt.admission is not None and ctrl_rt.admission.health_read is not None
    orig_read = ctrl_rt.admission.health_read
    ctrl_rt.admission.health_read = lambda: (None if (r := orig_read()) is None else {**r, "p95_age_seconds": 5.0})
    ctrl_store, _ctrl_db, _claims = seed_open_reservation_for_case(unhealthy, runtime=ctrl_rt, settings=ctrl_stg)
    with _swap_store(ctrl_store), monkeypatch.context() as mp:
        with (
            _instrument_calls(mp, async_settle_mod, "observe_health") as obs_ctrl,
            _instrument_calls(mp, async_settle_mod, "decode_health") as dec_ctrl,
        ):
            ctrl_resp, ctrl_exc, ctrl_counts = invoke_case(unhealthy, runtime=ctrl_rt, settings=ctrl_stg)
    assert ctrl_exc is None and ctrl_resp is not None and len(ctrl_counts) == 1 and ctrl_resp.status_code == 202
    assert json.loads(bytes(ctrl_resp.body))["data"]["acceptance"]["status"] == "accepted"
    assert len(obs_ctrl) == 1 and len(dec_ctrl) == 1
    assert isinstance(obs_ctrl[0].result, async_settle_mod.DrainHealth) and obs_ctrl[0].result.p95_age_seconds == 5.0
    assert dec_ctrl[0].result == obs_ctrl[0].result


def test_replay_state_outcomes_pinned_by_real_handler_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay every reproducible store/queue state outcome, verify preconditions, and pin exact answers."""

    def _extract(
        resp: Any | None, exc: HTTPException | None, counts: list[_CountPointCall], label: str
    ) -> tuple[int, str | None, str | None, str]:
        assert len(counts) == 1, (label, counts)
        if exc is not None:
            detail: Any = exc.detail
            return exc.status_code, None, None, str(detail["error"]["type"])
        assert resp is not None, label
        data = json.loads(bytes(resp.body))["data"]
        acc = data["acceptance"]
        acc_status = str(acc["status"])
        return (
            resp.status_code,
            acc_status,
            acc["settlement_status"],
            str(data["reason"]) if acc_status == "sync_required" else acc_status,
        )

    assert len(async_v1.REPLAY_STATE_OUTCOMES) == 91
    assert set(async_v1_refused.REPLAY_STATE_REQUIREMENTS) == {
        o.outcome_id for o in async_v1.REPLAY_STATE_OUTCOMES
    }
    for spec in async_v1.REPLAY_STATE_OUTCOMES:
        owner, attr_name = _resolve_service_site(spec.handler_site)
        scenario = async_v1_refused.prepare_replay_state_scenario(
            spec.outcome_id,
            seed_reservation=seed_open_reservation_for_case,
            invoke=setup_invoke,
        )
        async_v1_refused.verify_replay_scenario_precondition(spec, scenario)
        req = async_v1_refused.REPLAY_STATE_REQUIREMENTS[spec.outcome_id]
        with pytest.raises(AssertionError):
            async_v1_refused.verify_replay_scenario_precondition(
                spec, dataclasses.replace(scenario, synchronous=not scenario.synchronous)
            )
        flipped_kind: Literal["settle", "refund"] = "refund" if scenario.kind == "settle" else "settle"
        with pytest.raises(AssertionError):
            async_v1_refused.verify_replay_scenario_precondition(
                spec, dataclasses.replace(scenario, kind=flipped_kind)
            )
        if req.mutation_kind is not None and scenario.original_raw is not None:
            unmutated = dataclasses.replace(scenario, raw=scenario.original_raw)
            with pytest.raises(AssertionError):
                async_v1_refused.verify_replay_scenario_precondition(spec, unmutated)
        if spec.outcome_id == "memory_pending_duplicate_on_admission_cache_unhealthy":
            adm = scenario.runtime.admission
            assert adm is not None and adm.health is not None
            orig_health = adm.health
            orig_entries = dict(adm.entries)
            try:
                adm.health = None
                with pytest.raises(AssertionError):
                    async_v1_refused.verify_replay_scenario_precondition(spec, scenario)
                adm.health = async_settle_mod.DrainHealth(
                    observed_at=adm.clock() - async_settle_mod.CACHE_SECONDS - 1.0,
                    p95_age_seconds=6.0,
                )
                with pytest.raises(AssertionError):
                    async_v1_refused.verify_replay_scenario_precondition(spec, scenario)
                adm.health = orig_health
                adm.entries.clear()
                with pytest.raises(AssertionError):
                    async_v1_refused.verify_replay_scenario_precondition(spec, scenario)
            finally:
                adm.health = orig_health
                adm.entries.clear()
                adm.entries.update(orig_entries)
        if req.store_state in (
            "outbox_pending",
            "outbox_pending_legacy_version",
            "outbox_resolved",
            "outbox_competing_settle_won",
            "outbox_competing_refund_won",
            "outbox_competing_refund_won_zero_settle",
            "outbox_abandoned",
        ):
            outbox_row = scenario.db.settle_outbox[(async_v1.AUTH_ID, scenario.kind)]
            orig_payload_hash = outbox_row["payload_hash"]
            try:
                outbox_row["payload_hash"] = "0" * 64
                with pytest.raises(AssertionError):
                    async_v1_refused.verify_replay_scenario_precondition(spec, scenario)
            finally:
                outbox_row["payload_hash"] = orig_payload_hash
        if req.store_state == "outbox_pending_legacy_version":
            outbox_row = scenario.db.settle_outbox[(async_v1.AUTH_ID, scenario.kind)]
            try:
                outbox_row["async_version"] = 1
                with pytest.raises(AssertionError):
                    async_v1_refused.verify_replay_scenario_precondition(spec, scenario)
            finally:
                outbox_row["async_version"] = None
        if req.store_state == "outbox_pending_null_workspace":
            outbox_row = scenario.db.settle_outbox[(async_v1.AUTH_ID, scenario.kind)]
            try:
                outbox_row["workspace_id"] = async_v1.WORKSPACE_ID
                with pytest.raises(AssertionError):
                    async_v1_refused.verify_replay_scenario_precondition(spec, scenario)
            finally:
                outbox_row["workspace_id"] = None
        if req.store_state == "outbox_pending_claimed":
            outbox_row = scenario.db.settle_outbox[(async_v1.AUTH_ID, scenario.kind)]
            try:
                outbox_row["lease_owner"] = None
                with pytest.raises(AssertionError):
                    async_v1_refused.verify_replay_scenario_precondition(spec, scenario)
            finally:
                outbox_row["lease_owner"] = "drain"
        mem_handoff = (
            scenario.runtime.memory
            if isinstance(scenario.runtime.memory, MemoryHandoff)
            else None
        )
        pre_queue = snapshot_memory_queue(mem_handoff)
        pre_clock = mem_handoff.clock() if mem_handoff is not None else None
        pre_keys = {key for key, *_ in pre_queue}
        pre_outbox_row = (
            copy.deepcopy(scenario.db.settle_outbox.get((async_v1.AUTH_ID, scenario.kind)))
            if scenario.db is not None
            else None
        )
        with (
            _swap_store(scenario.store),
            async_v1_answers._observe_followups(defer_milestone_workspaces=scenario.defer_milestone_workspaces) as followups,
            monkeypatch.context() as mp,
        ):
            with (
                _instrument_calls(mp, owner, attr_name) as site_calls,
                _instrument_calls(mp, timing, "eligible") as elig_calls,
            ):
                resp, exc, counts = invoke_handler(
                    scenario.raw,
                    kind=scenario.kind,
                    runtime=scenario.runtime,
                    settings=scenario.settings,
                    synchronous=scenario.synchronous,
                    now=scenario.now,
                )
        expected_new_key = (
            (async_v1.AUTH_ID, scenario.kind)
            if (
                mem_handoff is not None
                and scenario.settings.async_settle_handoff_mode == "memory"
                and spec.status_code == 202
                and (async_v1.AUTH_ID, scenario.kind) not in pre_keys
            )
            else None
        )
        assert_memory_queue_preserved(
            pre_queue, mem_handoff, case_id=spec.outcome_id,
            expected_new_key=expected_new_key, expected_clock=pre_clock,
        )
        assert site_calls, (spec.outcome_id, spec.handler_site, "declared handler_site never executed")
        if spec.outcome_id == "memory_pending_duplicate_on_missing_admission_cache":
            assert elig_calls == [], (spec.outcome_id, elig_calls)
        elif spec.outcome_id == "memory_pending_duplicate_on_admission_cache_unhealthy":
            assert len(elig_calls) == 1 and elig_calls[0].result is False, (spec.outcome_id, elig_calls)
        actual = _extract(resp, exc, counts, spec.outcome_id)
        expected = (spec.status_code, spec.acceptance_status, spec.settlement_status, spec.reason_or_error)
        assert actual == expected, (spec.outcome_id, actual, expected)
        if spec.outcome_id == "memory_pending_duplicate_at_amount_cap":
            assert mem_handoff is not None and len(mem_handoff.index) == 1
            assert mem_handoff.pending(async_v1.WORKSPACE_ID) == 1_000_000
            assert len(followups["refill"]) == 1 and len(followups["settle"]) == 1
        elif spec.outcome_id == "memory_pending_duplicate_on_expired_head":
            assert mem_handoff is not None and list(mem_handoff.index) == [(async_v1.AUTH_ID, "settle")]
            assert mem_handoff.index[(async_v1.AUTH_ID, "settle")].accepted_at == 10.0
            assert len(followups["refill"]) == 1 and len(followups["settle"]) == 1
        elif spec.outcome_id == "memory_queue_oldest_entry_expired":
            assert mem_handoff is not None
            assert list(mem_handoff.index) == [("auth-older-mem", "settle"), ("auth-younger-mem", "settle")]
            assert [e.accepted_at for e in mem_handoff.index.values()] == [10.0, 15.0]
        elif spec.outcome_id == "memory_queue_amount_cap_exact":
            assert mem_handoff is not None and mem_handoff.pending(async_v1.WORKSPACE_ID) == 1_000_000
        elif spec.outcome_id == "memory_queue_amount_cap_exceeded":
            assert mem_handoff is not None and mem_handoff.pending(async_v1.WORKSPACE_ID) == 700_001
        elif spec.outcome_id == "memory_queue_amount_cap_exceeded_other_workspace":
            assert mem_handoff is not None
            assert mem_handoff.pending(async_v1.WORKSPACE_ID) == 0
            assert mem_handoff.pending("ws-other-mem") == 700_001
            assert sum(p.row.actual_cost_micro for p in mem_handoff.index.values()) == 700_001
        elif spec.outcome_id == "memory_queued_cost_other_workspace_tier1":
            assert mem_handoff is not None
            assert mem_handoff.pending(async_v1.WORKSPACE_ID) == 300_000
            assert mem_handoff.pending("ws-other-mem") == 75
            assert sum(p.row.actual_cost_micro for p in mem_handoff.index.values()) == 300_075
        elif spec.outcome_id == "memory_admission_cache_full_entry_missing_no_health":
            assert scenario.runtime.admission is not None
            assert len(scenario.runtime.admission.entries) == 4096
            assert async_v1.WORKSPACE_ID not in scenario.runtime.admission.entries
        elif spec.outcome_id == "memory_deferred_acquisition_milestone":
            assert followups["refill"] == [{"workspace_id": async_v1.WORKSPACE_ID, "authorization_id": async_v1.AUTH_ID}]
            assert followups["settle"] == [{
                "key_hash": async_v1.KEY_ID,
                "workspace_id": async_v1.WORKSPACE_ID,
                "authorization_id": async_v1.AUTH_ID,
                "milestone": None,
            }]
        elif spec.outcome_id == "outbox_pending_duplicate_null_workspace":
            assert followups["refill"] == [{"workspace_id": None, "authorization_id": async_v1.AUTH_ID}]
            assert followups["settle"] == [{
                "key_hash": async_v1.KEY_ID,
                "workspace_id": async_v1.WORKSPACE_ID,
                "authorization_id": async_v1.AUTH_ID,
                "milestone": ["fixture-lab/billing-v1", "fixture-provider"],
            }]
        elif spec.outcome_id in (
            "outbox_sync_retry_internal_attaches_refill_pending",
            "outbox_sync_retry_internal_attaches_refill_done",
        ):
            ob_after = scenario.db.settle_outbox[(async_v1.AUTH_ID, scenario.kind)]
            assert ob_after["status"] == "done" and ob_after["settle_body"] is None, (spec.outcome_id, ob_after)
            assert ob_after["auto_refill_workspace_id"] == async_v1.WORKSPACE_ID, (spec.outcome_id, ob_after)
            assert ob_after["auto_refill_status"] == "pending" and ob_after["auto_refill_attempts"] == 0
            enq_dt = dt.datetime.fromisoformat(ob_after["auto_refill_enqueued_at"].replace("Z", "+00:00"))
            upd_dt = dt.datetime.fromisoformat(ob_after["auto_refill_updated_at"].replace("Z", "+00:00"))
            next_dt = dt.datetime.fromisoformat(ob_after["auto_refill_next_attempt_at"].replace("Z", "+00:00"))
            assert upd_dt == enq_dt and next_dt - enq_dt == dt.timedelta(seconds=60), (spec.outcome_id, ob_after)
        elif spec.outcome_id == "outbox_sync_retry_different_payload_without_outbox_row":
            assert (async_v1.AUTH_ID, "settle") not in scenario.db.settle_outbox
            res_after = scenario.db.reservations[async_v1.RESERVATION_ID]
            assert res_after["settled"] is True and res_after["actual_micro"] == 75
            assert len(scenario.db.generation_records) == 1
            gen_after = json.loads(next(iter(scenario.db.generation_records.values()))["payload"])
            assert gen_after["total_cost_microdollars"] == 75 and gen_after["tokens_prompt"] == 100
            assert len(scenario.db.operational_analytics_outbox) == 1
            assert len(scenario.db.analytics_outbox) == 1
        elif spec.outcome_id == "outbox_sync_retry_resolves_pending_refund_intent":
            ob_after = scenario.db.settle_outbox[(async_v1.AUTH_ID, "refund")]
            res_after = scenario.db.reservations[async_v1.RESERVATION_ID]
            assert res_after["settled"] is True and res_after["actual_micro"] == 0
            assert ob_after["intent_kind"] == "refund" and ob_after["status"] == "done"
            assert ob_after["settle_body"] is None
            assert not scenario.db.generation_records and not scenario.db.operational_analytics_outbox
            assert not scenario.db.analytics_outbox
            assert followups["refill"] == [] and followups["settle"] == []
        elif spec.outcome_id == "outbox_sync_retry_resolves_claimed_pending_intent":
            ob_after = scenario.db.settle_outbox[(async_v1.AUTH_ID, scenario.kind)]
            res_after = scenario.db.reservations[async_v1.RESERVATION_ID]
            assert res_after["settled"] is True and res_after["actual_micro"] == 75
            assert ob_after["status"] == "pending"
            assert ob_after["lease_owner"] == "drain"
            assert ob_after["leased_until"] == "2099-01-01T00:00:00Z"
            assert ob_after["attempts"] == 0
            assert isinstance(ob_after["settle_body"], str) and pre_outbox_row is not None
            assert ob_after["settle_body"] == pre_outbox_row["settle_body"]
        if spec.outcome_id == "outbox_pending_conflict_on_price_disagreement":
            assert exc is not None and resp is None and pre_outbox_row is not None
            detail_obj: Any = exc.detail
            err_obj = detail_obj["error"]
            assert err_obj["message"] == "Async settlement amount mismatch", err_obj
            assert err_obj["expected_cost_microdollars"] == 75 and err_obj["claimed_cost_microdollars"] == 76
            assert scenario.db.settle_outbox[(async_v1.AUTH_ID, scenario.kind)] == pre_outbox_row
        if exc is None and resp is not None:
            view = json.loads(bytes(resp.body))["data"].get("trusted_router_settlement")
            if isinstance(view, dict):
                if spec.cost_microdollars is not None:
                    assert type(view["cost_microdollars"]) is int
                    assert view["cost_microdollars"] == spec.cost_microdollars, (spec.outcome_id, view)
                assert ("review_required" in view) is spec.review_required, (spec.outcome_id, view)
                if spec.review_required:
                    assert view["review_required"] is True, (spec.outcome_id, view)
                if spec.outcome_id in (
                    "outbox_resolved_refund_after_settle_winner",
                    "outbox_sync_refund_after_settle_winner",
                    "outbox_resolved_settle_after_refund_winner",
                    "outbox_sync_settle_after_refund_winner",
                    "outbox_resolved_duplicate_on_admission_disabled",
                ):
                    losing_row = scenario.db.settle_outbox[(async_v1.AUTH_ID, scenario.kind)]
                    stored_res = scenario.db.reservations[async_v1.RESERVATION_ID]
                    stored_auth = json.loads(scenario.db.gateway_authorizations[async_v1.AUTH_ID]["payload"])
                    expected_losing_cost = 0 if scenario.kind == "refund" else 75
                    assert losing_row["actual_cost_micro"] == expected_losing_cost, (spec.outcome_id, losing_row)
                    assert losing_row["actual_cost_micro"] != spec.cost_microdollars
                    assert stored_res["actual_micro"] == spec.cost_microdollars
                    assert stored_auth["finalized_cost_microdollars"] == spec.cost_microdollars
                    assert view["settlement_status"] == spec.settlement_status
                    assert view["cost_microdollars"] == spec.cost_microdollars
                    if spec.outcome_id == "outbox_sync_refund_after_settle_winner":
                        assert losing_row["status"] == "done" and losing_row["settle_body"] is None
                        assert losing_row["last_error"] is None
                    elif spec.outcome_id == "outbox_sync_settle_after_refund_winner":
                        assert losing_row["status"] == "dead" and pre_outbox_row is not None
                        assert isinstance(losing_row["settle_body"], str)
                        assert losing_row["settle_body"] == pre_outbox_row["settle_body"]
                        assert losing_row["last_error"] == "already_released_free: settle charge was lost"
                    elif spec.outcome_id == "outbox_resolved_duplicate_on_admission_disabled":
                        assert losing_row["status"] == "pending"
                        assert followups["refill"] == [] and followups["settle"] == []
