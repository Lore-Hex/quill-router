"""Hold fastpath/testdata/edge_heartbeats_v1.json to scripts/fastpath/edge_heartbeat_vectors.py."""

from __future__ import annotations

import ast
import copy
import datetime as dt
import hashlib
import importlib
import inspect
import json
import re
import textwrap
import threading
import time
from pathlib import Path
from typing import Any, get_args
from unittest import mock

import pytest

import trusted_router.catalog as catalog
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.config import Settings
from trusted_router.request_body_limit import RequestBodyLimitMiddleware
from trusted_router.routes.internal import gateway
from trusted_router.services import edge_policy_publisher, fastpath_frontdoor, shape_counts
from trusted_router.stage_d import (
    billing_pricing_snapshot,
    parse_pricing_snapshot,
    pricing_candidate_for_endpoint,
)
from trusted_router.storage_gcp_stage_d import (
    HeartbeatReason,
    _selected_provider,
    _usage_exceeds_authorized_tokens,
    delivered_usage_charge_microdollars,
    evaluate_heartbeat_pure,
    normalized_delivered_prompt,
    selected_endpoint_identity,
    stage_d_ceiling_microdollars,
)
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "fastpath" / "testdata" / "edge_heartbeats_v1.json"

REQUIRED_HASH_CASES: frozenset[str] = frozenset({
    "minimal_empty_usage",
    "only_input_output",
    "all_eight_usage_fields",
    "actual_zero_overrides_nonzero",
    "null_usage_fields_dropped",
    "single_usage_actual_input_tokens",
    "single_usage_actual_output_tokens",
    "single_usage_input_tokens",
    "single_usage_output_tokens",
    "single_usage_cache_read_input_tokens",
    "single_usage_cache_creation_input_tokens",
    "single_usage_price_tier_input_tokens",
    "single_usage_reasoning_tokens",
    "unsorted_keys_and_pretty_whitespace",
    "trimmed_ascii_and_unicode_spaces",
    "non_ascii_escaped_ids",
    "large_integers",
    "stream_false",
    "id_128_ascii_runes",
    "id_128_multibyte_runes",
    "reject_empty_body",
    "reject_not_object",
    "reject_missing_authorization_id",
    "reject_missing_seq",
    "reject_missing_started_at_ms",
    "reject_missing_selected_endpoint_id",
    "reject_missing_usage",
    "reject_missing_elapsed_ms",
    "reject_missing_stream",
    "reject_extra_top_field",
    "reject_extra_usage_field",
    "reject_seq_zero",
    "reject_seq_negative",
    "reject_started_at_negative",
    "reject_elapsed_negative",
    "reject_usage_negative",
    "reject_empty_auth_id",
    "reject_whitespace_auth_id",
    "reject_auth_id_129_runes",
    "reject_endpoint_129_runes",
    "reject_usage_not_object",
    "reject_lax_seq_string",
    "reject_lax_seq_float",
    "reject_lax_stream_int",
    "reject_duplicate_key",
})

REQUIRED_VERDICT_CASES: frozenset[str] = frozenset({
    "refuse_heartbeats_disabled",
    "refuse_unknown_authorization",
    "refuse_boot_absent",
    "refuse_boot_repeated",
    "refuse_boot_malformed",
    "refuse_boot_wrong_kid",
    "refuse_boot_unknown_boot",
    "refuse_boot_unverified_boot",
    "refuse_boot_bad_signature",
    "refuse_untyped_store",
    "accept_started_at_ms_max",
    "refuse_started_at_ms_overflow",
    "refuse_counts_fit_single_output_over_int64",
    "refuse_counts_fit_four_sum_over_int64",
    "refuse_counts_fit_price_tier_over_int64",
    "refuse_counts_fit_reasoning_over_int64",
    "accept_counts_fit_at_int64_max_sum",
    "refuse_settled_row",
    "refuse_settled_row_bad_boot_first",
    "refuse_settled_row_bad_started_at_first",
    "refuse_settled_row_bad_usage_first",
    "refuse_stream_false",
    "accept_seq_int64_max",
    "refuse_seq_over_int64",
    "accept_token_budget_prompt_lends_to_output",
    "refuse_token_budget_prompt_lends_exceeded_by_one",
    "accept_token_budget_prompt_overrun_output_at_limit",
    "refuse_token_budget_prompt_overrun_output_over_by_one",
    "accept_zero_prompt_limit_output_at_limit",
    "refuse_zero_prompt_limit_output_over",
    "accept_anthropic_cache_exclusive_at_budget",
    "refuse_anthropic_cache_exclusive_over_budget",
    "accept_fallback_bedrock_claude_catalog",
    "accept_fallback_bedrock_meta_cache_inclusive",
    "accept_fallback_vertex_claude_retired_id_shape",
    "refuse_fallback_vertex_claude_retired_over_budget",
    "accept_fallback_vertex_gemini_retired_cache_inclusive",
    "accept_retired_model_containing_at_sign",
    "accept_azure_claude_opus_5_6_cache_exclusive_at_budget",
    "refuse_azure_claude_opus_5_6_cache_exclusive_over_budget",
    "accept_azure_claude_sonnet_5_6_retired_id_at_budget",
    "refuse_azure_claude_sonnet_5_6_retired_id_over_budget",
    "accept_azure_non_5_6_claude_cache_inclusive",
    "accept_azure_openai_cache_inclusive",
    "accept_cache_inclusive_cached_exceeds_input_clamps_uncached",
    "refuse_endpoint_not_in_pricing_snapshot",
    "accept_rounding_half_up_below_half_floor_to_one",
    "accept_rounding_half_up_exact_half",
    "accept_zero_charge_on_free_endpoint",
    "accept_request_fee_with_zero_tokens",
    "accept_tiered_at_boundary_100",
    "accept_tiered_above_boundary_101_ignores_price_tier_basis",
    "accept_fugu_honors_price_tier_basis_in_catalog",
    "accept_fugu_honors_price_tier_basis_retired_id_fallback",
    "accept_fugu_ignores_price_tier_basis_above_total_prompt",
    "accept_under_cap_unclamped",
    "accept_prompt_overrun_clamped_to_cap",
    "refuse_prompt_overrun_exceeds_ceiling_by_one_output",
    "refuse_charge_over_cap_without_prompt_overrun",
    "accept_actual_tokens_override_in_pricing",
    "accept_tiered_prompt_overrun_clamped",
    "refuse_tiered_prompt_overrun_exceeds_ceiling",
    "accept_deadline_above_half_millisecond",
})

REQUIRED_PURE_CASES: frozenset[str] = frozenset({
    "catalog_precedes_id_shape_cache_exclusive",
    "legacy_fallback_row_provider_anthropic",
    "legacy_receipt_and_app_fees",
    "legacy_receipt_and_app_fees_prompt_overrun",
    "legacy_non_billing_snapshot_honors_price_tier_basis",
    "missing_pricing_snapshot",
    "missing_prompt_limit",
    "missing_output_limit",
    "unsupported_rounding",
    "invalid_receipt_fee_below_standard",
    "legacy_receipt_fee_max_int64",
    "speech_snapshot_gemini_2_5_flash_tts_strips_price_tier_basis",
    "speech_snapshot_gemini_2_5_pro_tts_strips_price_tier_basis",
    "speech_snapshot_gemini_3_1_flash_tts_preview_strips_price_tier_basis",
    "speech_snapshot_unlisted_preview_tts_keeps_price_tier_basis",
    "leased_not_streaming_refused",
})

REQUIRED_ROW_CASES: frozenset[str] = frozenset({
    "open_valid",
    "open_not_marked_settle_only",
    "open_not_marked_unmarked",
    "settled_valid_no_heartbeats",
    "settled_valid_with_heartbeats",
    "settled_unreadable_payload_heartbeat_seq_differs",
    "settled_unreadable_typed_heartbeat_seq_differs",
    "settled_unreadable_heartbeat_hash_differs",
    "settled_unreadable_started_at_differs",
    "settled_unreadable_heartbeat_at_differs",
    "settled_unreadable_selected_endpoint_differs",
    "settled_unreadable_delivered_usage_differs",
    "settled_unreadable_extra_heartbeat_fields_when_seq_zero",
    "settled_unreadable_missing_heartbeat_seq",
    "settled_unreadable_app_id_null",
    "settled_unreadable_missing_app_id",
    "settled_unreadable_missing_app_markup_bps",
    "settled_unreadable_missing_receipt_fee_bps",
    "settled_unreadable_missing_custom_markup_bps",
    "settled_unreadable_missing_additional_cost",
    "settled_unreadable_missing_native_batch",
    "settled_unreadable_extra_finalized_request_id",
    "settled_unreadable_null_region",
    "settled_unreadable_null_started_at",
    "settled_unreadable_extra_unknown_field",
    "settled_unreadable_null_finalized_generation_id",
    "settled_valid_without_idempotency_key",
    "settled_valid_without_idempotency_fields",
    "settled_valid_without_idempotency_fingerprint",
    "settled_valid_non_hex_idempotency_fingerprint",
    "settled_unreadable_null_idempotency_key",
    "settled_unreadable_null_idempotency_fingerprint",
    "settled_unreadable_missing_payload_idempotency_fingerprint",
    "settled_unreadable_extra_payload_idempotency_fingerprint",
    "open_not_marked_leased_not_streaming",
    "open_unreadable_leased_not_streaming_second_mark",
    "settled_unreadable_leased_not_streaming_second_mark",
})

REQUIRED_PASS_CASES: frozenset[str] = frozenset({
    "pass_boot_unread_matching_kid",
    "pass_boot_unchecked",
    "pass_usage_overflow_unleased",
})

STREAM_CONVENTIONS: dict[str, tuple[str, str, str]] = {
    # convention_name -> (provider, model_id, endpoint_id)
    "openai": ("openai", "openai/gpt-made-up", "openai/gpt-made-up@openai/prepaid"),
    "anthropic": ("anthropic", "anthropic/claude-made-up", "anthropic/claude-made-up@anthropic/prepaid"),
    "azure_claude_5_6": ("azure", "anthropic/claude-opus-5.6", "anthropic/claude-opus-5.6@azure/prepaid"),
    "bedrock_claude": ("amazon-bedrock", "anthropic/claude-bedrock-made-up", "anthropic/claude-bedrock-made-up@amazon-bedrock/prepaid"),
    "vertex_claude": ("google-vertex", "anthropic/claude-vertex-made-up", "anthropic/claude-vertex-made-up@google-vertex/prepaid"),
}

STREAM_SCENARIOS: tuple[str, ...] = (
    "under_estimate",
    "prompt_overrun",
    "fallback_before_first_heartbeat",
    "usage_in_steps",
    "retried_each_heartbeat",
)

REQUIRED_STREAM_CASES: frozenset[str] = frozenset({
    *(f"stream_{conv}_{scenario}" for conv in STREAM_CONVENTIONS for scenario in STREAM_SCENARIOS),
    "stream_first_heartbeat_gap_seq_2",
    "stream_usage_regression",
})


def _python_pre_owner_refusals_from_code() -> set[tuple[int, str]]:
    """Derive Python's pre-owner heartbeat (status, reason) vocabulary directly
    from Python's own handler and pure evaluator ASTs and constants rather than
    a handwritten list."""
    reasons: set[tuple[int, str]] = set()
    not_taken_seen: set[str] = set()
    pure_reasons: set[str] = set()
    pure_valid = set(get_args(HeartbeatReason))

    def _const_str(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return None

    def _const_int(node: ast.AST) -> int | None:
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        return None

    def _rejection_status(reason: str) -> int:
        # Call the real rejection helper under a snapshot-safe mock of shape_counts
        # so status codes come straight from gateway._heartbeat_rejection.
        orig = shape_counts.heartbeat_refused
        shape_counts.heartbeat_refused = lambda _r, **_kw: None  # type: ignore[assignment]
        try:
            err = gateway._heartbeat_rejection(reason)
        finally:
            shape_counts.heartbeat_refused = orig
        return int(err.status_code)

    # 1. Pre-owner refusals raised directly in heartbeat_gateway and _heartbeat_gateway_sync.
    for fn in (gateway.heartbeat_gateway, gateway._heartbeat_gateway_sync):
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        for node in ast.walk(tree):
            # Track block statements that call shape_counts.heartbeat_not_taken(...)
            # paired with api_error(status, ...).
            body_stmts = getattr(node, "body", None)
            if isinstance(body_stmts, list):
                pending_not_taken: str | None = None
                for stmt in body_stmts:
                    for sub in ast.walk(stmt):
                        if not isinstance(sub, ast.Call):
                            continue
                        if (
                            isinstance(sub.func, ast.Attribute)
                            and sub.func.attr == "heartbeat_not_taken"
                            and sub.args
                        ):
                            why = _const_str(sub.args[0])
                            if why is not None:
                                not_taken_seen.add(why)
                                pending_not_taken = why
                        elif (
                            isinstance(sub.func, ast.Name)
                            and sub.func.id == "api_error"
                            and pending_not_taken is not None
                            and sub.args
                        ):
                            code = _const_int(sub.args[0])
                            if code is not None:
                                vec_reason = "heartbeats_disabled" if pending_not_taken == "disabled" else pending_not_taken
                                reasons.add((code, vec_reason))
                                pending_not_taken = None
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_heartbeat_rejection"
                and node.args
            ):
                lit = _const_str(node.args[0])
                if lit is not None:
                    assert lit in shape_counts.HEARTBEAT_REASONS, lit
                    reasons.add((_rejection_status(lit), lit))

    assert not_taken_seen == set(shape_counts.HEARTBEAT_NOT_TAKEN), (
        not_taken_seen,
        shape_counts.HEARTBEAT_NOT_TAKEN,
    )

    # 2. Pure evaluator refusal reasons in storage_gcp_stage_d.evaluate_heartbeat_pure.
    pure_tree = ast.parse(textwrap.dedent(inspect.getsource(evaluate_heartbeat_pure)))
    for node in ast.walk(pure_tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "HeartbeatResult"
        ):
            for kw in node.keywords:
                if kw.arg == "reason":
                    lit = _const_str(kw.value)
                    if lit is not None:
                        assert lit in pure_valid and lit in shape_counts.HEARTBEAT_REASONS, lit
                        pure_reasons.add(lit)
                        reasons.add((_rejection_status(lit), lit))

    assert pure_reasons, "failed to extract any pure refusal reasons from evaluate_heartbeat_pure"
    return reasons


@pytest.fixture(scope="module")
def vectors() -> Any:
    with pytest.MonkeyPatch.context() as path:
        path.syspath_prepend(str(ROOT / "scripts" / "fastpath"))
        return importlib.import_module("edge_heartbeat_vectors")


def test_edge_heartbeat_vectors_match_generator(vectors: Any) -> None:
    assert FIXTURE.read_text(encoding="utf-8") == vectors.render(), (
        "fastpath/testdata/edge_heartbeats_v1.json is stale: run "
        "`uv run python scripts/fastpath/edge_heartbeat_vectors.py` and check the Go reader"
    )


def test_edge_heartbeat_vectors_cover_all_rules_and_reasons() -> None:
    data: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert data["generator"] == "scripts/fastpath/edge_heartbeat_vectors.py"
    assert data["omitted_response_headers"] == ["date"]
    assert data["max_request_body_bytes"] == Settings.model_fields["max_request_body_bytes"].default
    timeout_vec = data["body_read_timeout"]
    assert timeout_vec["status"] == 408
    assert timeout_vec["request_headers"] == {"X-Request-Id": "hb-42"}
    assert timeout_vec["response_body"] == (
        '{"error":{"code":408,"message":"Request body timed out","type":"bad_request","source":"router"}}'
    )
    timeout_headers = timeout_vec["response_headers"]
    assert timeout_headers["connection"] == "close"
    assert timeout_headers["x-trustedrouter-request-id"] == "hb-42"
    assert int(timeout_headers["content-length"]) == len(timeout_vec["response_body"].encode("utf-8"))

    hash_names = [c["name"] for c in data["hash_cases"]]
    verdict_names = [c["name"] for c in data["verdict_cases"]]
    pure_names = [c["name"] for c in data["pure_cases"]]
    row_names = [c["name"] for c in data["row_cases"]]
    pass_names = [c["name"] for c in data["pass_cases"]]
    stream_names = [c["name"] for c in data["stream_cases"]]
    assert len(hash_names) == len(set(hash_names))
    assert len(verdict_names) == len(set(verdict_names))
    assert len(pure_names) == len(set(pure_names))
    assert len(row_names) == len(set(row_names))
    assert len(pass_names) == len(set(pass_names))
    assert len(stream_names) == len(set(stream_names))
    assert set(hash_names) == REQUIRED_HASH_CASES
    assert set(verdict_names) == REQUIRED_VERDICT_CASES
    assert set(pure_names) == REQUIRED_PURE_CASES
    assert set(row_names) == REQUIRED_ROW_CASES
    assert set(pass_names) == REQUIRED_PASS_CASES
    assert set(stream_names) == REQUIRED_STREAM_CASES

    # Every accepted hash case's sha256 matches its canonical_json bytes, and
    # null usage fields hash identically to absent fields.
    hash_by_name = {c["name"]: c for c in data["hash_cases"]}
    for c in data["hash_cases"]:
        if c["accept"]:
            assert hashlib.sha256(c["canonical_json"].encode("ascii")).hexdigest() == c["sha256"], c["name"]
    assert hash_by_name["null_usage_fields_dropped"]["sha256"] == hash_by_name["only_input_output"]["sha256"]
    assert hash_by_name["unsorted_keys_and_pretty_whitespace"]["sha256"] == hash_by_name["only_input_output"]["sha256"]
    assert hash_by_name["trimmed_ascii_and_unicode_spaces"]["sha256"] == hash_by_name["only_input_output"]["sha256"]

    # Every pre-owner refusal reason declared in Python's code is represented
    # with its exact HTTP status, and accepts cover both unclamped and clamped.
    verdict_by_name = {c["name"]: c for c in data["verdict_cases"]}
    refusals = {(c["expect"]["status"], c["expect"]["reason"]) for c in data["verdict_cases"] if not c["expect"]["accepted"]}
    assert refusals == _python_pre_owner_refusals_from_code()
    unclamped = verdict_by_name["accept_under_cap_unclamped"]["expect"]
    assert unclamped["running_micro"] < unclamped["cap_micro"]
    assert unclamped["clamped_running"] == unclamped["running_micro"]
    clamped = verdict_by_name["accept_prompt_overrun_clamped_to_cap"]["expect"]
    assert clamped["running_micro"] > clamped["cap_micro"]
    assert clamped["clamped_running"] == clamped["cap_micro"]
    required_middleware_headers = {
        "content-length",
        "content-type",
        "referrer-policy",
        "strict-transport-security",
        "x-content-type-options",
        "x-frame-options",
        "x-trustedrouter-request-id",
    }
    assert required_middleware_headers <= set(timeout_headers), timeout_headers
    saw_verdict_above_half_ms = False
    for vc in data["verdict_cases"]:
        exp = vc["expect"]
        assert isinstance(exp["response_body"], str) and exp["response_body"], vc["name"]
        headers = exp["response_headers"]
        assert isinstance(headers, dict), vc["name"]
        assert required_middleware_headers <= set(headers), (vc["name"], headers)
        assert headers["x-trustedrouter-request-id"] == vc["request_headers"]["X-Request-Id"], vc["name"]
        assert isinstance(vc["owner_deadline"], str) and vc["owner_deadline"], vc["name"]
        if exp["accepted"]:
            assert isinstance(exp["expires_at_ms"], int), vc["name"]
            assert isinstance(exp.get("owner_ask"), dict), vc["name"]
            parsed_dl = dt.datetime.fromisoformat(vc["owner_deadline"][:26] + "+00:00")
            sub_ms_us = parsed_dl.microsecond % 1000
            floored_ms = int((parsed_dl - dt.datetime(1970, 1, 1, tzinfo=dt.UTC)) // dt.timedelta(milliseconds=1))
            assert exp["expires_at_ms"] == floored_ms, (vc["name"], vc["owner_deadline"], exp["expires_at_ms"])
            if sub_ms_us > 500:
                saw_verdict_above_half_ms = True
        else:
            assert "owner_ask" not in exp, vc["name"]
    assert saw_verdict_above_half_ms, "verdict_cases must include an accepted deadline above the half millisecond"

    # Every case or stream step whose label names a clamp, ceiling, budget, or
    # refusal boundary must match the actual computed values and refusal cause.
    _assert_label_invariants(data)

    # Settled payload idempotency fields follow Python's reader: omitting
    # idempotency_key alone or omitting both fields with a NULL typed
    # fingerprint is accepted in Python and Go.
    row_by_name = {c["name"]: c for c in data["row_cases"]}
    no_idem = row_by_name["settled_valid_without_idempotency_key"]
    assert no_idem["expect_status"] == "ok"
    assert "idempotency_key" not in json.loads(no_idem["row"]["payload"])
    no_both = row_by_name["settled_valid_without_idempotency_fields"]
    assert no_both["expect_status"] == "ok"
    no_both_payload = json.loads(no_both["row"]["payload"])
    assert "idempotency_key" not in no_both_payload
    assert "idempotency_fingerprint" not in no_both_payload
    assert no_both["row"]["idempotency_fingerprint"] is None

    # Whole stream coverage: each (accounting convention, stream scenario) pair
    # checked on its own, with genuine growing usage (never sequence numbers alone).
    _assert_stream_coverage(data["stream_cases"])

    # Generator docstring uses uv run python, never ./py.sh.
    gen_source = (ROOT / "scripts" / "fastpath" / "edge_heartbeat_vectors.py").read_text(encoding="utf-8")
    assert "./py.sh" not in gen_source
    assert "uv run python scripts/fastpath/edge_heartbeat_vectors.py" in gen_source


_MAX_INT64 = (1 << 63) - 1
_MAX_STARTED_AT_MS = 253402300799999


def _catalog_map(cat_eps: list[dict[str, Any]]) -> dict[str, ModelEndpoint]:
    return {
        ep["id"]: ModelEndpoint(
            id=ep["id"],
            model_id=ep["model_id"],
            provider=ep["provider"],
            usage_type=UsageType.CREDITS,
        )
        for ep in cat_eps
    }


def _auth_from_row_vector(row: dict[str, Any]) -> GatewayAuthorization:
    payload = json.loads(row["payload"])
    known = GatewayAuthorization.__dataclass_fields__
    return GatewayAuthorization(**{k: v for k, v in payload.items() if k in known})


def _auth_from_pure_row(row: dict[str, Any], name: str) -> GatewayAuthorization:
    return GatewayAuthorization(
        id=f"gwa-pure-{name}",
        workspace_id="ws-made-up",
        key_hash="key-made-up",
        model_id=row["model_id"],
        provider=row["provider"],
        usage_type=UsageType.CREDITS,
        estimated_microdollars=int(row["estimated_microdollars"]),
        settled=bool(row["settled"]),
        endpoint_id=row["endpoint_id"] or None,
        candidate_endpoint_ids=list(row["candidate_endpoint_ids"]),
        candidate_model_ids=list(row["candidate_model_ids"]),
        pricing_snapshot=row["pricing_snapshot"],
        stage_d_reason=row["stage_d_reason"],
        stage_d_prompt_tokens=row["stage_d_prompt_tokens"],
        stage_d_max_output_tokens=row["stage_d_max_output_tokens"],
        receipt_fee_basis_points=int(row["receipt_fee_basis_points"]),
        app_markup_basis_points=int(row["app_markup_basis_points"]),
    )


def _eval_usage_metrics(
    auth: GatewayAuthorization | None,
    cat_eps: list[dict[str, Any]],
    selected_endpoint_id: str,
    usage: dict[str, int],
) -> tuple[bool | None, int | None, int | None, int | None, int | None, int | None]:
    """Compute (token_over, total_prompt, used_tokens, token_budget, running_charge, ceiling_micro)."""
    if auth is None:
        return None, None, None, None, None, None
    by_id = _catalog_map(cat_eps)
    with mock.patch.object(catalog, "MODEL_ENDPOINTS", by_id):
        provider = _selected_provider(auth, selected_endpoint_id)
        ep = by_id.get(selected_endpoint_id)
        if ep is not None:
            model_id = ep.model_id
        elif "@" in selected_endpoint_id and "/" in selected_endpoint_id.rsplit("@", 1)[1]:
            model_id = selected_endpoint_id.rsplit("@", 1)[0]
        else:
            model_id = auth.model_id
        _uncached, total_prompt = normalized_delivered_prompt(provider, usage, model_id=model_id)
        token_over = _usage_exceeds_authorized_tokens(auth, usage, selected_endpoint_id)
        used_tokens: int | None = None
        token_budget: int | None = None
        if auth.stage_d_prompt_tokens is not None and auth.stage_d_max_output_tokens is not None:
            p_lim = int(auth.stage_d_prompt_tokens)
            o_lim = int(auth.stage_d_max_output_tokens)
            used_tokens = min(total_prompt, p_lim) + int(usage["output_tokens"])
            token_budget = p_lim + o_lim
        running_charge: int | None = None
        ceiling_micro: int | None = None
        if auth.pricing_snapshot is not None:
            try:
                doc = parse_pricing_snapshot(auth.pricing_snapshot)
                running_charge = delivered_usage_charge_microdollars(auth, doc, provider, selected_endpoint_id, usage)
                ceiling_micro = stage_d_ceiling_microdollars(auth, doc, provider, selected_endpoint_id, usage)
            except ValueError:
                pass
    return token_over, total_prompt, used_tokens, token_budget, running_charge, ceiling_micro


def _flat_rate_parts(
    auth: GatewayAuthorization,
    cat_eps: list[dict[str, Any]],
    selected_endpoint_id: str,
    usage: dict[str, int],
) -> list[int]:
    """Each priced part of a delivered charge, tokens times its rate per million,
    before its half-up rounding, as stage_d.endpoint_cost_microdollars_from_candidate
    splits it. Only a flat-rate candidate is read: one with tiers is refused (a
    prompt-tier count only picks a tier, so without tiers it changes nothing)."""
    by_id = _catalog_map(cat_eps)
    with mock.patch.object(catalog, "MODEL_ENDPOINTS", by_id):
        # The provider and model the usage is billed in, as the charge reads them.
        provider, model_id = selected_endpoint_identity(auth, selected_endpoint_id)
        uncached, _total_prompt = normalized_delivered_prompt(provider, usage, model_id=model_id)
    assert auth.pricing_snapshot is not None, "a priced row"
    # The charge prices from the billing snapshot when there is one (storage_gcp_stage_d).
    document = billing_pricing_snapshot(auth) or parse_pricing_snapshot(auth.pricing_snapshot)
    candidate = pricing_candidate_for_endpoint(document, selected_endpoint_id)
    assert not candidate.get("tiers"), "flat rates only"
    rates = candidate["rates"]
    return [
        uncached * int(rates["input_micro_per_million"]),
        int(usage["output_tokens"]) * int(rates["output_micro_per_million"]),
        int(usage["cache_read_input_tokens"]) * int(rates["cached_input_micro_per_million"]),
        int(usage["cache_creation_input_tokens"]) * int(rates["cache_creation_micro_per_million"]),
    ]


def _assert_clamp_labels(data: dict[str, Any]) -> None:
    """Every case or stream step whose label says clamped must genuinely clamp
    its running total to the cap (running_micro > cap_micro and
    clamped_running == cap_micro); unclamped must not clamp."""
    entries: list[tuple[str, dict[str, Any]]] = [
        *((c["name"], c["expect"]) for c in data["verdict_cases"]),
        *((c["name"], c["expect"]) for c in data["pure_cases"]),
        *(
            (f"{sc['name']}/{step['name']}", step["expect"])
            for sc in data["stream_cases"]
            for step in sc["steps"]
        ),
    ]
    for label, exp in entries:
        leaf = label.rsplit("/", 1)[-1]
        tokens = set(leaf.split("_"))
        if "clamped" in tokens:
            assert exp["accepted"] is True, f"{label} claims clamped but was not accepted"
            assert exp["running_micro"] > exp["cap_micro"], (
                f"{label} claims clamped but running_micro={exp['running_micro']} <= cap_micro={exp['cap_micro']}"
            )
            assert exp["clamped_running"] == exp["cap_micro"], (
                f"{label} claims clamped but clamped_running={exp['clamped_running']} != cap_micro={exp['cap_micro']}"
            )
        if "unclamped" in tokens:
            assert exp["accepted"] is True, f"{label} claims unclamped but was not accepted"
            assert exp["running_micro"] <= exp["cap_micro"], (
                f"{label} claims unclamped but running_micro={exp['running_micro']} > cap_micro={exp['cap_micro']}"
            )
            assert exp["clamped_running"] == exp["running_micro"], (
                f"{label} claims unclamped but clamped_running={exp['clamped_running']} != running_micro={exp['running_micro']}"
            )


def _assert_label_invariants(data: dict[str, Any]) -> None:
    """Hold every case and stream step to every boundary and refusal reason its
    label names: clamped/unclamped, at_ceiling exact equality, token-budget
    boundaries, monetary vs token-budget usage_exceeds_cap causes, and every
    other named refusal reason."""
    _assert_clamp_labels(data)

    # Collect (label, auth, cat_eps, selected_ep, usage, req_or_none, exp, is_verdict).
    records: list[tuple[str, GatewayAuthorization | None, list[dict[str, Any]], str, dict[str, int], dict[str, Any] | None, dict[str, Any], bool]] = []
    for vc in data["verdict_cases"]:
        req = json.loads(vc["request_body"])
        auth = _auth_from_row_vector(vc["row"]) if vc["row_found"] and vc["row"] is not None else None
        records.append((
            vc["name"],
            auth,
            vc["catalog_endpoints"],
            req["selected_endpoint_id"],
            _usage_dict(req),
            req,
            vc["expect"],
            True,
        ))
    for pc in data["pure_cases"]:
        auth = _auth_from_pure_row(pc["row"], pc["name"])
        records.append((
            pc["name"],
            auth,
            pc["catalog_endpoints"],
            pc["selected_endpoint_id"],
            {k: int(v) for k, v in pc["usage"].items()},
            None,
            pc["expect"],
            False,
        ))
    for sc in data["stream_cases"]:
        auth = _auth_from_row_vector(sc["row"])
        for step in sc["steps"]:
            req = json.loads(step["request_body"])
            records.append((
                f"{sc['name']}/{step['name']}",
                auth,
                sc["catalog_endpoints"],
                req["selected_endpoint_id"],
                _usage_dict(req),
                req,
                step["expect"],
                False,
            ))

    for label, auth, cat_eps, sel_ep, usage, req, exp, is_verdict in records:
        leaf = label.rsplit("/", 1)[-1]
        token_over, total_prompt, used_tokens, token_budget, running_charge, ceiling_micro = _eval_usage_metrics(
            auth, cat_eps, sel_ep, usage,
        )

        if is_verdict:
            if leaf.startswith("accept_"):
                assert exp["accepted"] is True and exp["status"] == 200 and exp["reason"] == "", (label, exp)
            elif leaf.startswith("refuse_"):
                assert exp["accepted"] is False and exp["status"] != 200 and exp["reason"] != "", (label, exp)

        if "under_cap" in leaf:
            assert exp["accepted"] is True, label
            assert exp["running_micro"] < exp["cap_micro"], (label, exp)

        if "at_ceiling" in leaf:
            assert exp["accepted"] is True, label
            assert ceiling_micro is not None and running_charge is not None, label
            assert exp["running_micro"] == running_charge == ceiling_micro, (
                f"{label}: running_micro={exp['running_micro']} != ceiling={ceiling_micro}"
            )

        if "at_budget" in leaf or "at_limit" in leaf:
            assert exp["accepted"] is True, label
            assert token_over is False and used_tokens is not None and token_budget is not None, label
            assert used_tokens == token_budget, (label, used_tokens, token_budget)

        if "exceeded_by_one" in leaf or "over_by_one" in leaf:
            assert exp["accepted"] is False and exp["reason"] == "usage_exceeds_cap", (label, exp)
            assert token_over is True and used_tokens is not None and token_budget is not None, label
            assert used_tokens == token_budget + 1, (label, used_tokens, token_budget)

        # Monetary ceiling/cap refusal must pass token budget and exceed monetary ceiling.
        if any(tag in leaf for tag in ("monetary_ceiling", "monetary_cap", "exceeds_ceiling", "charge_over_cap")):
            assert exp["accepted"] is False and exp["reason"] == "usage_exceeds_cap", (label, exp)
            if "refusal_by" in exp:
                assert exp["refusal_by"] == "python", (label, exp)
            assert token_over is False, f"{label} refused on token budget instead of monetary ceiling"
            assert running_charge is not None and ceiling_micro is not None and running_charge > ceiling_micro, (
                f"{label}: running_charge={running_charge} <= ceiling={ceiling_micro}"
            )
            assert auth is not None
            if "without_prompt_overrun" in leaf:
                assert ceiling_micro == auth.estimated_microdollars, (label, ceiling_micro, auth.estimated_microdollars)
            elif "prompt_overrun" in leaf:
                assert ceiling_micro > auth.estimated_microdollars, (label, ceiling_micro, auth.estimated_microdollars)

        # A token-budget refusal must exceed the token budget; its charge may also
        # be over the monetary ceiling.
        if (
            "exceeds_token_budget" in leaf
            or "over_budget" in leaf
            or leaf.endswith("_output_over")
            or "output_over_by_one" in leaf
            or ("token_budget" in leaf and leaf.startswith("refuse_"))
        ):
            assert exp["accepted"] is False and exp["reason"] == "usage_exceeds_cap", (label, exp)
            if "refusal_by" in exp:
                assert exp["refusal_by"] == "python", (label, exp)
            # Python reads the token budget first, so a charge also over the
            # ceiling is still a token-budget refusal.
            assert token_over is True, f"{label} did not exceed token budget"

        # Every refusal reason named in a label must match the expected reason (and status/refusal_by).
        if "heartbeats_disabled" in leaf:
            assert exp["accepted"] is False and exp["reason"] == "heartbeats_disabled" and exp["status"] == 503, (label, exp)
        if "unknown_authorization" in leaf:
            assert exp["accepted"] is False and exp["reason"] == "unknown_authorization" and exp["status"] == 404, (label, exp)
        if "bad_boot" in leaf or leaf.startswith("refuse_boot_"):
            assert exp["accepted"] is False and exp["reason"] == "boot_not_accepted" and exp["status"] == 401, (label, exp)
        if "bad_started_at" in leaf or "started_at_ms_overflow" in leaf:
            assert exp["accepted"] is False and exp["reason"] == "bad_started_at" and exp["status"] == 400, (label, exp)
        if "bad_usage" in leaf or (leaf.startswith("refuse_counts_fit_")):
            assert exp["accepted"] is False and exp["reason"] == "bad_usage" and exp["status"] == 400, (label, exp)
        if "untyped_store" in leaf or "stream_false" in leaf or "missing_pricing_snapshot" in leaf:
            assert exp["accepted"] is False and exp["reason"] == "out_of_cohort", (label, exp)
        if "settled_row" in leaf and not any(x in leaf for x in ("bad_boot_first", "bad_started_at_first", "bad_usage_first")):
            assert exp["accepted"] is False and exp["reason"] == "already_terminal" and exp["status"] == 409, (label, exp)
        if any(
            tag in leaf
            for tag in (
                "seq_over_int64",
                "endpoint_not_in_pricing_snapshot",
                "unsupported_rounding",
                "invalid_receipt_fee_below_standard",
                "switch_primary",
                "first_heartbeat_gap",
            )
        ):
            assert exp["accepted"] is False and exp["reason"] == "endpoint_mismatch", (label, exp)
        if "stale" in leaf:
            assert exp["accepted"] is False and exp["reason"] == "stale_seq", (label, exp)
        if "usage_regression" in leaf:
            assert exp["accepted"] is False and exp["reason"] == "usage_regression", (label, exp)
        if "owner_refusal" in leaf:
            assert exp["accepted"] is False and exp["refusal_by"] == "owner", (label, exp)
        if "missing_prompt_limit" in leaf or "missing_output_limit" in leaf:
            assert exp["accepted"] is False and exp["reason"] == "usage_exceeds_cap" and token_over is True, (label, exp)

        # Named numeric boundaries.
        if "started_at_ms_max" in leaf and req is not None:
            assert int(req["started_at_ms"]) == _MAX_STARTED_AT_MS, (label, req["started_at_ms"])
        if "seq_int64_max" in leaf and req is not None:
            assert int(req["seq"]) == _MAX_INT64, (label, req["seq"])
        if "at_int64_max_sum" in leaf:
            four_sum = (
                usage["input_tokens"]
                + usage["output_tokens"]
                + usage["cache_read_input_tokens"]
                + usage["cache_creation_input_tokens"]
            )
            assert four_sum == _MAX_INT64, (label, four_sum)
        if "by_one_output" in leaf:
            one_less = {**usage, "output_tokens": usage["output_tokens"] - 1}
            less = _eval_usage_metrics(auth, cat_eps, sel_ep, one_less)
            assert less[4] is not None and less[5] is not None and less[4] <= less[5], (
                f"{label}: one output token less still charges {less[4]} over {less[5]}"
            )
        if "exact_half" in leaf:
            assert auth is not None, label
            remainders = [part % 1_000_000 for part in _flat_rate_parts(auth, cat_eps, sel_ep, usage)]
            assert 500_000 in remainders, (f"{label}: no part of the charge is an exact half", remainders)
        if "at_boundary_100" in leaf:
            assert total_prompt == 100, (label, total_prompt)
        if "above_boundary_101" in leaf:
            assert total_prompt == 101, (label, total_prompt)


def _first_count(u: dict[str, Any], *keys: str) -> int:
    """The first of keys that is present and not null, else 0 (a null count is zero)."""
    for key in keys:
        if u.get(key) is not None:
            return int(u[key])
    return 0


def _usage_dict(req: dict[str, Any]) -> dict[str, int]:
    u = req["usage"]
    return {
        "input_tokens": _first_count(u, "actual_input_tokens", "input_tokens"),
        "output_tokens": _first_count(u, "actual_output_tokens", "output_tokens"),
        "cache_read_input_tokens": int(u.get("cache_read_input_tokens") or 0),
        "cache_creation_input_tokens": int(u.get("cache_creation_input_tokens") or 0),
        "price_tier_input_tokens": int(u.get("price_tier_input_tokens") or 0),
        "reasoning_tokens": int(u.get("reasoning_tokens") or 0),
    }


def _assert_stream_coverage(stream_cases: list[dict[str, Any]]) -> None:
    """Hold each (cache/reasoning accounting convention, stream scenario) pair
    to section 8.1 item 2 individually, verifying real usage growth."""
    by_name = {sc["name"]: sc for sc in stream_cases}
    for sc in stream_cases:
        assert sc["row"]["settled"] is False, sc["name"]
        assert sc["row"]["lease_mark"] == "settle,hb", sc["name"]

    for conv_name, (provider, model_id, endpoint_id) in STREAM_CONVENTIONS.items():
        for scenario in STREAM_SCENARIOS:
            name = f"stream_{conv_name}_{scenario}"
            assert name in by_name, f"missing stream case {name}"
            sc = by_name[name]
            payload = json.loads(sc["row"]["payload"])
            prompt_limit = int(payload["stage_d_prompt_tokens"])
            output_limit = int(payload["stage_d_max_output_tokens"])
            steps = sc["steps"]
            assert len(steps) >= 3, (name, len(steps))
            parsed_steps = [(step, json.loads(step["request_body"])) for step in steps]

            # Every convention's five streams start at seq 1 and carry cached and reasoning tokens.
            assert int(parsed_steps[0][1]["seq"]) == 1, name
            for step, req in parsed_steps:
                u = _usage_dict(req)
                assert u["cache_read_input_tokens"] > 0, (name, step["name"])
                assert u["reasoning_tokens"] > 0, (name, step["name"])

            if scenario == "under_estimate":
                prev_out, prev_reason, prev_run = -1, -1, -1
                for step, req in parsed_steps:
                    exp = step["expect"]
                    assert exp["accepted"] is True, (name, step["name"])
                    assert req["selected_endpoint_id"] == endpoint_id, (name, step["name"])
                    u = _usage_dict(req)
                    _uncached, total_prompt = normalized_delivered_prompt(provider, u, model_id=model_id)
                    assert total_prompt < prompt_limit, (name, step["name"], total_prompt, prompt_limit)
                    assert exp["running_micro"] < exp["cap_micro"], (name, step["name"])
                    assert exp["clamped_running"] == exp["running_micro"], (name, step["name"])
                    assert u["output_tokens"] > prev_out and u["reasoning_tokens"] > prev_reason and exp["running_micro"] > prev_run, (
                        name, step["name"],
                    )
                    prev_out, prev_reason, prev_run = u["output_tokens"], u["reasoning_tokens"], exp["running_micro"]

            elif scenario == "prompt_overrun":
                auth = _auth_from_row_vector(sc["row"])
                saw_unclamped_overrun = False
                saw_clamped_below_ceiling = False
                saw_at_ceiling = False
                saw_monetary_refusal = False
                prev_out, prev_run = -1, -1
                for step, req in parsed_steps:
                    exp = step["expect"]
                    assert req["selected_endpoint_id"] == endpoint_id, (name, step["name"])
                    u = _usage_dict(req)
                    token_over, total_prompt, _, _, running_charge, ceiling_micro = _eval_usage_metrics(
                        auth, sc["catalog_endpoints"], endpoint_id, u,
                    )
                    assert total_prompt is not None and total_prompt > prompt_limit, (
                        name, step["name"], total_prompt, prompt_limit,
                    )
                    assert running_charge is not None and ceiling_micro is not None, (name, step["name"])
                    if exp["accepted"]:
                        assert u["output_tokens"] > prev_out and exp["running_micro"] > prev_run, (name, step["name"])
                        assert exp["running_micro"] == running_charge, (name, step["name"])
                        prev_out, prev_run = u["output_tokens"], exp["running_micro"]
                        if exp["running_micro"] < exp["cap_micro"]:
                            saw_unclamped_overrun = True
                        elif exp["running_micro"] > exp["cap_micro"] and exp["clamped_running"] == exp["cap_micro"]:
                            if exp["running_micro"] == ceiling_micro:
                                saw_at_ceiling = True
                            else:
                                saw_clamped_below_ceiling = True
                    else:
                        assert exp["refusal_by"] == "python" and exp["reason"] == "usage_exceeds_cap", (name, step["name"])
                        # Must pass token budget and exceed monetary ceiling.
                        assert token_over is False and running_charge > ceiling_micro, (
                            name, step["name"], token_over, running_charge, ceiling_micro,
                        )
                        saw_monetary_refusal = True
                assert saw_unclamped_overrun and saw_clamped_below_ceiling and saw_at_ceiling and saw_monetary_refusal, (
                    name, saw_unclamped_overrun, saw_clamped_below_ceiling, saw_at_ceiling, saw_monetary_refusal,
                )

            elif scenario == "fallback_before_first_heartbeat":
                auth = _auth_from_row_vector(sc["row"])
                cands = payload["candidate_endpoint_ids"]
                assert len(cands) >= 2 and cands[0] == payload["endpoint_id"] and cands[1] == endpoint_id, (name, cands)
                assert parsed_steps[0][1]["selected_endpoint_id"] == endpoint_id, name
                assert parsed_steps[0][0]["expect"]["accepted"] is True, name
                accepted_count = 0
                saw_fallback_growth = False
                saw_owner_switch = False
                saw_monetary_cap_end = False
                prev_seq, prev_out, prev_reason, prev_run = 0, -1, -1, -1
                for step, req in parsed_steps:
                    exp = step["expect"]
                    u = _usage_dict(req)
                    if exp["accepted"]:
                        seq = int(req["seq"])
                        assert req["selected_endpoint_id"] == endpoint_id, (name, step["name"])
                        assert seq > prev_seq, (name, step["name"])
                        assert (
                            u["output_tokens"] > prev_out
                            and u["reasoning_tokens"] > prev_reason
                            and exp["running_micro"] > prev_run
                        ), (name, step["name"])
                        accepted_count += 1
                        if accepted_count >= 2:
                            saw_fallback_growth = True
                        prev_seq, prev_out, prev_reason, prev_run = seq, u["output_tokens"], u["reasoning_tokens"], exp["running_micro"]
                    elif exp["refusal_by"] == "owner":
                        assert req["selected_endpoint_id"] == cands[0] and exp["reason"] == "endpoint_mismatch", (name, step["name"])
                        saw_owner_switch = True
                    else:
                        assert req["selected_endpoint_id"] == endpoint_id and exp["refusal_by"] == "python" and exp["reason"] == "usage_exceeds_cap", (
                            name, step["name"],
                        )
                        token_over, _, _, _, running_charge, ceiling_micro = _eval_usage_metrics(
                            auth, sc["catalog_endpoints"], endpoint_id, u,
                        )
                        assert token_over is False and running_charge is not None and ceiling_micro is not None and running_charge > ceiling_micro, (
                            name, step["name"], token_over, running_charge, ceiling_micro,
                        )
                        saw_monetary_cap_end = True
                assert accepted_count >= 2 and saw_fallback_growth and saw_owner_switch and saw_monetary_cap_end, (
                    name, accepted_count, saw_fallback_growth, saw_owner_switch, saw_monetary_cap_end,
                )

            elif scenario == "usage_in_steps":
                accepted_advances = 0
                prev_seq, prev_out, prev_reason, prev_run = 0, -1, -1, -1
                saw_gap = False
                saw_stale = False
                saw_token_budget_cap = False
                for step, req in parsed_steps:
                    exp = step["expect"]
                    assert req["selected_endpoint_id"] == endpoint_id, (name, step["name"])
                    seq = int(req["seq"])
                    u = _usage_dict(req)
                    if exp["accepted"]:
                        assert seq > prev_seq, (name, step["name"])
                        if prev_seq > 0 and seq - prev_seq > 1:
                            saw_gap = True
                        assert u["output_tokens"] > prev_out and u["reasoning_tokens"] > prev_reason and exp["running_micro"] > prev_run, (
                            f"{name}/{step['name']}: usage did not strictly grow"
                        )
                        accepted_advances += 1
                        prev_seq, prev_out, prev_reason, prev_run = seq, u["output_tokens"], u["reasoning_tokens"], exp["running_micro"]
                    elif exp["refusal_by"] == "owner":
                        assert exp["reason"] == "stale_seq", (name, step["name"])
                        saw_stale = True
                    else:
                        assert exp["refusal_by"] == "python" and exp["reason"] == "usage_exceeds_cap", (name, step["name"])
                        _uncached, total_prompt = normalized_delivered_prompt(provider, u, model_id=model_id)
                        assert min(total_prompt, prompt_limit) + u["output_tokens"] > prompt_limit + output_limit, (
                            name, step["name"],
                        )
                        saw_token_budget_cap = True
                assert accepted_advances >= 3 and saw_gap and saw_stale and saw_token_budget_cap, (
                    name, accepted_advances, saw_gap, saw_stale, saw_token_budget_cap,
                )

            elif scenario == "retried_each_heartbeat":
                assert len(parsed_steps) >= 6 and len(parsed_steps) % 2 == 0, (name, len(parsed_steps))
                prev_seq, prev_out, prev_reason, prev_run = 0, -1, -1, -1
                for i in range(0, len(parsed_steps), 2):
                    first_step, first_req = parsed_steps[i]
                    retry_step, retry_req = parsed_steps[i + 1]
                    assert first_step["request_body"] == retry_step["request_body"], (name, first_step["name"], retry_step["name"])
                    assert first_step["owner_deadline"] != retry_step["owner_deadline"], (
                        name, first_step["name"], retry_step["name"], first_step["owner_deadline"],
                    )
                    assert first_step["expect"] == retry_step["expect"], (name, first_step["name"], retry_step["name"])
                    exp = first_step["expect"]
                    assert exp["accepted"] is True, (name, first_step["name"])
                    assert first_req["selected_endpoint_id"] == endpoint_id, (name, first_step["name"])
                    seq = int(first_req["seq"])
                    u = _usage_dict(first_req)
                    assert seq > prev_seq, (name, first_step["name"])
                    assert u["output_tokens"] > prev_out and u["reasoning_tokens"] > prev_reason and exp["running_micro"] > prev_run, (
                        name, first_step["name"],
                    )
                    assert retry_req == first_req
                    prev_seq, prev_out, prev_reason, prev_run = seq, u["output_tokens"], u["reasoning_tokens"], exp["running_micro"]

    # Initial gap at seq 2 stream is also held.
    init_gap = by_name["stream_first_heartbeat_gap_seq_2"]
    assert len(init_gap["steps"]) == 1
    assert init_gap["steps"][0]["expect"]["refusal_by"] == "owner"
    assert init_gap["steps"][0]["pre_owner"]["accepted"] is True

    # Usage regression stream holds the third owner refusal rule (usage_regression).
    usage_reg = by_name["stream_usage_regression"]
    assert len(usage_reg["steps"]) == 2
    assert usage_reg["steps"][0]["expect"]["accepted"] is True
    assert usage_reg["steps"][1]["expect"]["refusal_by"] == "owner"
    assert usage_reg["steps"][1]["expect"]["reason"] == "usage_regression"
    assert usage_reg["steps"][1]["pre_owner"]["accepted"] is True

    # Every verdict case and stream step carries Python's exact response bytes and headers,
    # and every owner-asked case carries the unpacked POST /v1/heartbeat fields.
    required_middleware_headers = {
        "content-length",
        "content-type",
        "referrer-policy",
        "strict-transport-security",
        "x-content-type-options",
        "x-frame-options",
        "x-trustedrouter-request-id",
    }
    owner_reasons: set[str] = set()
    saw_stream_above_half_ms = False
    saw_distinct_stream_deadlines = False
    saw_replay_distinct_deadline = False
    for sc in stream_cases:
        accepted_deadlines_ms: set[int] = set()
        held_seq: int | None = None
        held_hash = ""
        held_deadline = ""
        for step in sc["steps"]:
            exp = step["expect"]
            assert isinstance(exp["response_body"], str) and exp["response_body"], (sc["name"], step["name"])
            headers = exp["response_headers"]
            assert isinstance(headers, dict), (sc["name"], step["name"])
            assert required_middleware_headers <= set(headers), (sc["name"], step["name"], headers)
            assert headers["x-trustedrouter-request-id"] == step["request_headers"]["X-Request-Id"], (sc["name"], step["name"])
            assert isinstance(step["owner_deadline"], str) and step["owner_deadline"], (sc["name"], step["name"])
            if exp["accepted"]:
                parsed_dl = dt.datetime.fromisoformat(step["owner_deadline"][:26] + "+00:00")
                cand_ms = int((parsed_dl - dt.datetime(1970, 1, 1, tzinfo=dt.UTC)) // dt.timedelta(milliseconds=1))
                if held_seq == exp["seq"] and held_hash == exp["canonical_hash"]:
                    orig_dl = dt.datetime.fromisoformat(held_deadline[:26] + "+00:00")
                    orig_ms = int((orig_dl - dt.datetime(1970, 1, 1, tzinfo=dt.UTC)) // dt.timedelta(milliseconds=1))
                    assert cand_ms != orig_ms, (sc["name"], step["name"], step["owner_deadline"], held_deadline)
                    assert exp["expires_at_ms"] == orig_ms, (sc["name"], step["name"], held_deadline, exp["expires_at_ms"])
                    saw_replay_distinct_deadline = True
                else:
                    held_seq = exp["seq"]
                    held_hash = exp["canonical_hash"]
                    held_deadline = step["owner_deadline"]
                    assert exp["expires_at_ms"] == cand_ms, (sc["name"], step["name"], step["owner_deadline"], exp["expires_at_ms"])
                    if parsed_dl.microsecond % 1000 > 500:
                        saw_stream_above_half_ms = True
                accepted_deadlines_ms.add(exp["expires_at_ms"])
            if exp["accepted"] or exp["refusal_by"] == "owner":
                assert isinstance(exp.get("owner_ask"), dict), (sc["name"], step["name"])
            if exp["refusal_by"] == "owner":
                owner_reasons.add(exp["reason"])
        if len(accepted_deadlines_ms) >= 2:
            saw_distinct_stream_deadlines = True
    assert owner_reasons == fastpath_frontdoor.HOLD_RULES, owner_reasons
    assert saw_stream_above_half_ms, "stream_cases must include an accepted deadline above the half millisecond"
    assert saw_distinct_stream_deadlines, "stream_cases must include at least one stream with distinct accepted deadline milliseconds"
    assert saw_replay_distinct_deadline, "stream_cases must include a replay with a distinct candidate deadline"


def test_vector_generator_uses_no_real_wait_or_worker_thread(
    vectors: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Front-door mock calls in the vector generator run inline without worker
    threads or Event.wait timeouts, so a slow machine can never turn a case
    into 503."""
    monkeypatch.setattr(threading.Event, "wait", lambda self, timeout=None: False)
    orig_start = threading.Thread.start

    def _forbid_front_door_thread(self: threading.Thread) -> None:
        if self.name == "fastpath-front-door":
            raise AssertionError("unexpected fastpath-front-door worker thread started")
        orig_start(self)

    monkeypatch.setattr(threading.Thread, "start", _forbid_front_door_thread)

    auth = vectors._auth("gwa-sync-fd-single", endpoints=[vectors.OPENAI_EP])
    case = vectors._run_handler_case(
        name="sync_fd_single",
        catalog_endpoints=[vectors.OPENAI_EP],
        auth=auth,
        req_dict=vectors._hb_body(auth.id),
    )
    assert case["expect"]["accepted"] is True
    assert case["expect"]["status"] == 200

    stream_auth = vectors._auth("gwa-sync-fd-stream", endpoints=[vectors.OPENAI_EP])
    stream = vectors._run_stream_case(
        name="sync_fd_stream",
        catalog_endpoints=[vectors.OPENAI_EP],
        auth=stream_auth,
        step_specs=[("s1", vectors._hb_body(stream_auth.id, seq=1))],
    )
    assert stream["steps"][0]["expect"]["accepted"] is True
    assert stream["steps"][0]["expect"]["status"] == 200


def test_stream_coverage_and_clamp_label_guards() -> None:
    data: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))

    # A constant-usage stream with increasing sequence numbers must fail coverage.
    const_usage = copy.deepcopy(data["stream_cases"])
    target = next(sc for sc in const_usage if sc["name"] == "stream_openai_usage_in_steps")
    step0_req = json.loads(target["steps"][0]["request_body"])
    step1_req = json.loads(target["steps"][1]["request_body"])
    step1_req["usage"] = dict(step0_req["usage"])
    target["steps"][1]["request_body"] = json.dumps(step1_req, separators=(",", ":"))
    target["steps"][1]["expect"]["running_micro"] = target["steps"][0]["expect"]["running_micro"]
    with pytest.raises(AssertionError):
        _assert_stream_coverage(const_usage)

    # A retry stream that skips retrying one heartbeat must fail coverage.
    missing_retry = copy.deepcopy(data["stream_cases"])
    retry_sc = next(sc for sc in missing_retry if sc["name"] == "stream_openai_retried_each_heartbeat")
    retry_sc["steps"].pop(3)
    with pytest.raises(AssertionError):
        _assert_stream_coverage(missing_retry)

    # A replay that reuses its original candidate deadline must fail coverage.
    same_replay_deadline = copy.deepcopy(data["stream_cases"])
    same_sc = next(sc for sc in same_replay_deadline if sc["name"] == "stream_openai_retried_each_heartbeat")
    same_sc["steps"][1]["owner_deadline"] = same_sc["steps"][0]["owner_deadline"]
    with pytest.raises(AssertionError):
        _assert_stream_coverage(same_replay_deadline)

    # A step labeled clamped whose running_micro does not exceed cap_micro must fail.
    bad_clamp = copy.deepcopy(data)
    azure_over = next(sc for sc in bad_clamp["stream_cases"] if sc["name"] == "stream_azure_claude_5_6_prompt_overrun")
    azure_over["steps"][0]["name"] = "seq1_overrun_clamped"
    with pytest.raises(AssertionError):
        _assert_clamp_labels(bad_clamp)

    # Removing seq2_fallback_growing leaves only one accept and must fail stream coverage.
    no_fallback_growth = copy.deepcopy(data["stream_cases"])
    fb_sc = next(sc for sc in no_fallback_growth if sc["name"] == "stream_openai_fallback_before_first_heartbeat")
    fb_sc["steps"] = [st for st in fb_sc["steps"] if st["name"] != "seq2_fallback_growing"]
    with pytest.raises(AssertionError):
        _assert_stream_coverage(no_fallback_growth)

    # Changing Azure prompt_overrun seq3 from 50 to 49 output tokens gives 1193
    # against a ceiling of 1208: still clamped, but must fail at_ceiling checks.
    under_ceiling = copy.deepcopy(data)
    azure_ceil = next(sc for sc in under_ceiling["stream_cases"] if sc["name"] == "stream_azure_claude_5_6_prompt_overrun")
    seq3 = next(st for st in azure_ceil["steps"] if st["name"] == "seq3_at_ceiling_clamped")
    seq3_req = json.loads(seq3["request_body"])
    seq3_req["usage"]["output_tokens"] = 49
    seq3["request_body"] = json.dumps(seq3_req, separators=(",", ":"))
    seq3["expect"]["running_micro"] = 1193
    with pytest.raises(AssertionError):
        _assert_label_invariants(under_ceiling)
    with pytest.raises(AssertionError):
        _assert_stream_coverage(under_ceiling["stream_cases"])

    # Turning a fallback monetary cap refusal into a token-budget refusal must fail.
    fb_token_refusal = copy.deepcopy(data)
    fb_mon = next(sc for sc in fb_token_refusal["stream_cases"] if sc["name"] == "stream_openai_fallback_before_first_heartbeat")
    fb_end = next(st for st in fb_mon["steps"] if st["name"] == "seq3_fallback_exceeds_monetary_cap")
    fb_end_req = json.loads(fb_end["request_body"])
    fb_end_req["usage"]["output_tokens"] = 500
    fb_end["request_body"] = json.dumps(fb_end_req, separators=(",", ":"))
    with pytest.raises(AssertionError):
        _assert_label_invariants(fb_token_refusal)
    with pytest.raises(AssertionError):
        _assert_stream_coverage(fb_token_refusal["stream_cases"])

    # Giving a refusal case a reason different from what its label names must fail.
    bad_refusal_label = copy.deepcopy(data)
    stale_sc = next(sc for sc in bad_refusal_label["stream_cases"] if sc["name"] == "stream_openai_usage_in_steps")
    stale_step = next(st for st in stale_sc["steps"] if st["name"] == "seq3_stale_owner_refusal")
    stale_step["expect"]["reason"] = "endpoint_mismatch"
    with pytest.raises(AssertionError):
        _assert_label_invariants(bad_refusal_label)

    # A token-budget refusal whose usage is back within its token budget must fail.
    bad_tok_refusal = copy.deepcopy(data)
    tok_sc = next(sc for sc in bad_tok_refusal["stream_cases"] if sc["name"] == "stream_openai_usage_in_steps")
    tok_step = next(st for st in tok_sc["steps"] if st["name"] == "seq5_exceeds_token_budget")
    tok_req = json.loads(tok_step["request_body"])
    tok_req["usage"]["output_tokens"] = 10
    tok_step["request_body"] = json.dumps(tok_req, separators=(",", ":"))
    with pytest.raises(AssertionError):
        _assert_label_invariants(bad_tok_refusal)

    def _with_verdict_case(name: str, change: Any) -> dict[str, Any]:
        changed = copy.deepcopy(data)
        vc = next(v for v in changed["verdict_cases"] if v["name"] == name)
        req = json.loads(vc["request_body"])
        change(req, vc)
        vc["request_body"] = json.dumps(req, separators=(",", ":"))
        return changed

    # A case named one output token past the ceiling must be exactly that.
    def _one_more_output(req: dict[str, Any], _vc: dict[str, Any]) -> None:
        u = req["usage"]
        key = "actual_output_tokens" if u.get("actual_output_tokens") is not None else "output_tokens"
        u[key] += 1

    with pytest.raises(AssertionError):
        _assert_label_invariants(_with_verdict_case("refuse_prompt_overrun_exceeds_ceiling_by_one_output", _one_more_output))

    # A case named an exact half must have a part of its charge on the half. The
    # case prices input and output only, at one micro-dollar per million, and its
    # input is the half.
    half = "accept_rounding_half_up_exact_half"
    off_half = "no part of the charge is an exact half"

    def _one_more_input(req: dict[str, Any], _vc: dict[str, Any]) -> None:
        u = req["usage"]
        effective = _usage_dict(req)
        # It relies on the input being the half: no cache counts and output off
        # the half. It moves the input count the reader reads.
        assert not effective["cache_read_input_tokens"] and not effective["cache_creation_input_tokens"], u
        assert effective["output_tokens"] % 1_000_000 != 500_000, u
        key = "actual_input_tokens" if u.get("actual_input_tokens") is not None else "input_tokens"
        u[key] += 1

    with pytest.raises(AssertionError, match=off_half):
        _assert_label_invariants(_with_verdict_case(half, _one_more_input))

    # A prompt-tier count only picks a tier, and a case with no output, or whose
    # output is overridden to zero, still has its input on the half.
    def _tier_count_no_output(req: dict[str, Any], _vc: dict[str, Any]) -> None:
        req["usage"]["price_tier_input_tokens"] = 50
        req["usage"]["output_tokens"] = 0

    def _output_overridden_to_zero(req: dict[str, Any], _vc: dict[str, Any]) -> None:
        req["usage"]["output_tokens"] = 500_000
        req["usage"]["actual_output_tokens"] = 0

    for change in (_tier_count_no_output, _output_overridden_to_zero):
        _assert_label_invariants(_with_verdict_case(half, change))

        def _then_one_more_input(req: dict[str, Any], vc: dict[str, Any], change: Any = change) -> None:
            change(req, vc)
            _one_more_input(req, vc)

        with pytest.raises(AssertionError, match=off_half):
            _assert_label_invariants(_with_verdict_case(half, _then_one_more_input))

    # Each part is read as the charge reads it: cache creation moves the uncached
    # input off the half, and a creation part on the half is a half.
    def _creation_off_half(req: dict[str, Any], _vc: dict[str, Any]) -> None:
        req["usage"]["cache_creation_input_tokens"] = 500_001

    with pytest.raises(AssertionError, match=off_half):
        _assert_label_invariants(_with_verdict_case(half, _creation_off_half))

    def _creation_on_half(req: dict[str, Any], _vc: dict[str, Any]) -> None:
        req["usage"]["input_tokens"] = 1_500_001
        req["usage"]["cache_creation_input_tokens"] = 500_000

    _assert_label_invariants(_with_verdict_case(half, _creation_on_half))

    # Tiered prices are refused, not guessed.
    def _tiered(_req: dict[str, Any], vc: dict[str, Any]) -> None:
        payload = json.loads(vc["row"]["payload"])
        snapshot = json.loads(payload["pricing_snapshot"])
        for candidate in snapshot["candidates"]:
            candidate["tiers"] = [{"max_prompt_tokens": 10, "rates": candidate["rates"]}]
        payload["pricing_snapshot"] = json.dumps(snapshot, separators=(",", ":"))
        vc["row"]["payload"] = json.dumps(payload, separators=(",", ":"))
        vc["row"]["pricing_snapshot"] = payload["pricing_snapshot"]

    with pytest.raises(AssertionError, match="flat rates only"):
        _assert_label_invariants(_with_verdict_case(half, _tiered))

    # A fallback the catalog no longer lists is billed in its own provider and
    # model, not the primary's: a Vertex Claude endpoint's input count excludes
    # its cache counts, so one creation token leaves 1,500,000 input on the half.
    half_case = next(v for v in data["verdict_cases"] if v["name"] == half)
    retired = "anthropic/claude-made-up@google-vertex/prepaid"
    assert retired not in {ep["id"] for ep in half_case["catalog_endpoints"]}
    retired_payload = json.loads(half_case["row"]["payload"])
    retired_snapshot = json.loads(retired_payload["pricing_snapshot"])
    retired_snapshot["candidates"].append({**retired_snapshot["candidates"][0], "endpoint_id": retired})
    retired_payload["pricing_snapshot"] = json.dumps(retired_snapshot, separators=(",", ":"))
    retired_payload["candidate_endpoint_ids"] = [*retired_payload["candidate_endpoint_ids"], retired]
    retired_payload["candidate_model_ids"] = [*retired_payload["candidate_model_ids"], "anthropic/claude-made-up"]
    retired_auth = _auth_from_row_vector({"payload": json.dumps(retired_payload)})
    # The fallback is priced from the billing snapshot, as the charge prices it.
    assert billing_pricing_snapshot(retired_auth) is not None

    def _retired_remainders(input_tokens: int) -> list[int]:
        usage = {
            "input_tokens": input_tokens, "output_tokens": 499_999, "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 1, "price_tier_input_tokens": 0, "reasoning_tokens": 0,
        }
        parts = _flat_rate_parts(retired_auth, half_case["catalog_endpoints"], retired, usage)
        return [part % 1_000_000 for part in parts]

    assert 500_000 in _retired_remainders(1_500_000)
    assert 500_000 not in _retired_remainders(1_500_001)

    # Null counts are zero, as Python's and Go's readers take them.
    def _null_counts(req: dict[str, Any], _vc: dict[str, Any]) -> None:
        req["usage"]["input_tokens"] = None
        req["usage"]["output_tokens"] = None

    _assert_label_invariants(_with_verdict_case("accept_request_fee_with_zero_tokens", _null_counts))

    # A token-budget refusal whose charge is also over the ceiling is still one:
    # Python reads the token budget first.
    def _low_estimate(_req: dict[str, Any], vc: dict[str, Any]) -> None:
        vc["row"]["estimated_microdollars"] = 200
        payload = json.loads(vc["row"]["payload"])
        payload["estimated_microdollars"] = 200
        vc["row"]["payload"] = json.dumps(payload, separators=(",", ":"))

    both_breached = _with_verdict_case("refuse_token_budget_prompt_overrun_output_over_by_one", _low_estimate)
    case = next(v for v in both_breached["verdict_cases"] if v["name"] == "refuse_token_budget_prompt_overrun_output_over_by_one")
    req = json.loads(case["request_body"])
    metrics = _eval_usage_metrics(
        _auth_from_row_vector(case["row"]), case["catalog_endpoints"], req["selected_endpoint_id"], _usage_dict(req),
    )
    assert metrics[4] is not None and metrics[5] is not None and metrics[4] > metrics[5], metrics
    _assert_label_invariants(both_breached)


def test_vector_generator_ignores_real_monotonic_clock(vectors: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """FrontDoorClient inside the vector generator uses an injected fixed clock
    so scheduling pauses cannot expire the budget and turn accepts into 503."""
    ticks = iter(float(i * 100) for i in range(1, 1000))
    orig_init = fastpath_frontdoor.FrontDoorClient.__init__
    seen_clocks: list[Any] = []

    def wrapped_init(self: Any, *args: Any, **kwargs: Any) -> None:
        clock = kwargs.get("clock")
        seen_clocks.append(clock)
        if clock is None or clock is time.monotonic:
            kwargs["clock"] = lambda: next(ticks)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(fastpath_frontdoor.FrontDoorClient, "__init__", wrapped_init)

    auth = vectors._auth("gwa-clock-test", endpoints=[vectors.OPENAI_EP])
    case = vectors._run_handler_case(
        name="clock_test_single",
        catalog_endpoints=[vectors.OPENAI_EP],
        auth=auth,
        req_dict=vectors._hb_body(auth.id),
    )
    assert case["expect"]["accepted"] is True
    assert case["expect"]["status"] == 200

    stream_auth = vectors._auth("gwa-clock-stream", endpoints=[vectors.OPENAI_EP])
    stream = vectors._run_stream_case(
        name="clock_test_stream",
        catalog_endpoints=[vectors.OPENAI_EP],
        auth=stream_auth,
        step_specs=[("s1", vectors._hb_body(stream_auth.id, seq=1))],
    )
    assert stream["steps"][0]["expect"]["accepted"] is True
    assert stream["steps"][0]["expect"]["status"] == 200
    assert len(seen_clocks) == 2
    assert all(c is not None and c is not time.monotonic for c in seen_clocks)


def _eval_int_const(expr: str) -> int:
    node = ast.parse(expr.strip(), mode="eval").body

    def _walk(n: ast.AST) -> int:
        if isinstance(n, ast.Constant) and type(n.value) is int:
            return n.value
        if isinstance(n, ast.BinOp):
            left, right = _walk(n.left), _walk(n.right)
            if isinstance(n.op, ast.LShift):
                return left << right
            if isinstance(n.op, ast.Mult):
                return left * right
            if isinstance(n.op, ast.Add):
                return left + right
        raise AssertionError(f"unsupported integer constant expression: {expr!r}")

    return _walk(node)


def _eval_go_duration_seconds(expr: str) -> float:
    units = {
        "Nanosecond": 1e-9,
        "Microsecond": 1e-6,
        "Millisecond": 1e-3,
        "Second": 1.0,
        "Minute": 60.0,
        "Hour": 3600.0,
    }
    cleaned = expr.strip()
    if cleaned in {f"time.{name}" for name in units}:
        return units[cleaned.split(".", 1)[1]]
    match = re.fullmatch(r"(.+?)\s*\*\s*time\.([A-Za-z]+)", cleaned)
    assert match is not None and match.group(2) in units, f"unsupported Go duration expression: {expr!r}"
    return float(_eval_int_const(match.group(1))) * units[match.group(2)]


def test_go_heartbeat_body_limit_matches_python_default() -> None:
    """Pin the Go edge and publisher heartbeat body limits to Python's default."""
    py_limit = Settings.model_fields["max_request_body_bytes"].default
    assert type(py_limit) is int
    assert edge_policy_publisher.EDGE_HEARTBEAT_MAX_BODY_BYTES == py_limit

    hb_source = (ROOT / "fastpath" / "internal" / "edge" / "heartbeat.go").read_text(encoding="utf-8")
    match = re.search(r"^\s*maxHeartbeatBody\s*=\s*([^\n/]+)", hb_source, re.MULTILINE)
    assert match is not None, "maxHeartbeatBody constant missing from fastpath/internal/edge/heartbeat.go"
    go_limit = _eval_int_const(match.group(1))
    assert go_limit == py_limit, (go_limit, py_limit)


def test_go_heartbeat_body_read_timeout_matches_python_default() -> None:
    """Pin the Go edge and publisher upload deadlines to Python's default."""
    py_timeout = Settings.model_fields["request_body_read_timeout_seconds"].default
    assert isinstance(py_timeout, (int, float))
    mw_default = inspect.signature(RequestBodyLimitMiddleware.__init__).parameters["read_timeout_seconds"].default
    assert mw_default == py_timeout
    assert edge_policy_publisher.EDGE_HEARTBEAT_BODY_READ_TIMEOUT_SECONDS == py_timeout

    hb_source = (ROOT / "fastpath" / "internal" / "edge" / "heartbeat.go").read_text(encoding="utf-8")
    match = re.search(r"^\s*heartbeatBodyReadTimeout\s*=\s*([^\n/]+)", hb_source, re.MULTILINE)
    assert match is not None, "heartbeatBodyReadTimeout constant missing from fastpath/internal/edge/heartbeat.go"
    go_timeout = _eval_go_duration_seconds(match.group(1))
    assert go_timeout == py_timeout, (go_timeout, py_timeout)


def test_default_limit_checks_ignore_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exported TR_* overrides must not fail the default vector and constant checks."""
    monkeypatch.setenv("TR_MAX_REQUEST_BODY_BYTES", "1048576")
    monkeypatch.setenv("TR_REQUEST_BODY_READ_TIMEOUT_SECONDS", "60")
    test_edge_heartbeat_vectors_cover_all_rules_and_reasons()
    test_go_heartbeat_body_limit_matches_python_default()
    test_go_heartbeat_body_read_timeout_matches_python_default()
