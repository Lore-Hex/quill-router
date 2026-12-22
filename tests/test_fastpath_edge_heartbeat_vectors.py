"""Hold fastpath/testdata/edge_heartbeats_v1.json to scripts/fastpath/edge_heartbeat_vectors.py."""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib
import inspect
import json
import textwrap
import threading
import time
from pathlib import Path
from typing import Any, get_args

import pytest

from trusted_router.routes.internal import gateway
from trusted_router.services import fastpath_frontdoor, shape_counts
from trusted_router.storage_gcp_stage_d import (
    HeartbeatReason,
    evaluate_heartbeat_pure,
    normalized_delivered_prompt,
)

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
    "settled_unreadable_null_idempotency_key",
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

    # Every case or stream step whose label claims clamped/unclamped must match
    # its actual running_micro vs cap_micro and clamped_running.
    _assert_clamp_labels(data)

    # Settled payload without idempotency_key is valid in Python and Go.
    row_by_name = {c["name"]: c for c in data["row_cases"]}
    no_idem = row_by_name["settled_valid_without_idempotency_key"]
    assert no_idem["expect_status"] == "ok"
    assert "idempotency_key" not in json.loads(no_idem["row"]["payload"])

    # Whole stream coverage: each (accounting convention, stream scenario) pair
    # checked on its own, with genuine growing usage (never sequence numbers alone).
    _assert_stream_coverage(data["stream_cases"])

    # Generator docstring uses uv run python, never ./py.sh.
    gen_source = (ROOT / "scripts" / "fastpath" / "edge_heartbeat_vectors.py").read_text(encoding="utf-8")
    assert "./py.sh" not in gen_source
    assert "uv run python scripts/fastpath/edge_heartbeat_vectors.py" in gen_source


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


def _usage_dict(req: dict[str, Any]) -> dict[str, int]:
    u = req["usage"]
    return {
        "input_tokens": int(u.get("actual_input_tokens") if u.get("actual_input_tokens") is not None else u.get("input_tokens", 0)),
        "output_tokens": int(u.get("actual_output_tokens") if u.get("actual_output_tokens") is not None else u.get("output_tokens", 0)),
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
                saw_unclamped_overrun = False
                saw_clamped_overrun = False
                saw_monetary_refusal = False
                prev_out, prev_run = -1, -1
                for step, req in parsed_steps:
                    exp = step["expect"]
                    assert req["selected_endpoint_id"] == endpoint_id, (name, step["name"])
                    u = _usage_dict(req)
                    _uncached, total_prompt = normalized_delivered_prompt(provider, u, model_id=model_id)
                    assert total_prompt > prompt_limit, (name, step["name"], total_prompt, prompt_limit)
                    if exp["accepted"]:
                        assert u["output_tokens"] > prev_out and exp["running_micro"] > prev_run, (name, step["name"])
                        prev_out, prev_run = u["output_tokens"], exp["running_micro"]
                        if exp["running_micro"] < exp["cap_micro"]:
                            saw_unclamped_overrun = True
                        elif exp["running_micro"] > exp["cap_micro"] and exp["clamped_running"] == exp["cap_micro"]:
                            saw_clamped_overrun = True
                    else:
                        assert exp["refusal_by"] == "python" and exp["reason"] == "usage_exceeds_cap", (name, step["name"])
                        # Must pass token budget so refusal genuinely exercises the monetary ceiling.
                        assert min(total_prompt, prompt_limit) + u["output_tokens"] <= prompt_limit + output_limit, (
                            name, step["name"],
                        )
                        saw_monetary_refusal = True
                assert saw_unclamped_overrun and saw_clamped_overrun and saw_monetary_refusal, (
                    name, saw_unclamped_overrun, saw_clamped_overrun, saw_monetary_refusal,
                )

            elif scenario == "fallback_before_first_heartbeat":
                cands = payload["candidate_endpoint_ids"]
                assert len(cands) >= 2 and cands[0] == payload["endpoint_id"] and cands[1] == endpoint_id, (name, cands)
                assert parsed_steps[0][1]["selected_endpoint_id"] == endpoint_id, name
                assert parsed_steps[0][0]["expect"]["accepted"] is True, name
                saw_owner_switch = False
                saw_cap_end = False
                prev_out, prev_run = -1, -1
                for step, req in parsed_steps:
                    exp = step["expect"]
                    u = _usage_dict(req)
                    if exp["accepted"]:
                        assert req["selected_endpoint_id"] == endpoint_id, (name, step["name"])
                        assert u["output_tokens"] > prev_out and exp["running_micro"] > prev_run, (name, step["name"])
                        prev_out, prev_run = u["output_tokens"], exp["running_micro"]
                    elif exp["refusal_by"] == "owner":
                        assert req["selected_endpoint_id"] == cands[0] and exp["reason"] == "endpoint_mismatch", (name, step["name"])
                        saw_owner_switch = True
                    else:
                        assert req["selected_endpoint_id"] == endpoint_id and exp["refusal_by"] == "python" and exp["reason"] == "usage_exceeds_cap", (
                            name, step["name"],
                        )
                        saw_cap_end = True
                assert saw_owner_switch and saw_cap_end, (name, saw_owner_switch, saw_cap_end)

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

    # A step labeled clamped whose running_micro does not exceed cap_micro must fail.
    bad_clamp = copy.deepcopy(data)
    azure_over = next(sc for sc in bad_clamp["stream_cases"] if sc["name"] == "stream_azure_claude_5_6_prompt_overrun")
    azure_over["steps"][0]["name"] = "seq1_overrun_clamped"
    with pytest.raises(AssertionError):
        _assert_clamp_labels(bad_clamp)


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
