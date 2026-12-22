"""Hold fastpath/testdata/edge_heartbeats_v1.json to scripts/fastpath/edge_heartbeat_vectors.py."""

from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path
from typing import Any

import pytest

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
})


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
    assert len(hash_names) == len(set(hash_names))
    assert len(verdict_names) == len(set(verdict_names))
    assert len(pure_names) == len(set(pure_names))
    assert set(hash_names) == REQUIRED_HASH_CASES
    assert set(verdict_names) == REQUIRED_VERDICT_CASES
    assert set(pure_names) == REQUIRED_PURE_CASES

    # Every accepted hash case's sha256 matches its canonical_json bytes, and
    # null usage fields hash identically to absent fields.
    hash_by_name = {c["name"]: c for c in data["hash_cases"]}
    for c in data["hash_cases"]:
        if c["accept"]:
            assert hashlib.sha256(c["canonical_json"].encode("ascii")).hexdigest() == c["sha256"], c["name"]
    assert hash_by_name["null_usage_fields_dropped"]["sha256"] == hash_by_name["only_input_output"]["sha256"]
    assert hash_by_name["unsorted_keys_and_pretty_whitespace"]["sha256"] == hash_by_name["only_input_output"]["sha256"]
    assert hash_by_name["trimmed_ascii_and_unicode_spaces"]["sha256"] == hash_by_name["only_input_output"]["sha256"]

    # Every pre-owner refusal reason is represented with its exact HTTP status,
    # and accepts cover both unclamped (running < cap) and clamped (running > cap).
    verdict_by_name = {c["name"]: c for c in data["verdict_cases"]}
    refusals = {(c["expect"]["status"], c["expect"]["reason"]) for c in data["verdict_cases"] if not c["expect"]["accepted"]}
    assert refusals == {
        (503, "heartbeats_disabled"),
        (404, "unknown_authorization"),
        (401, "boot_not_accepted"),
        (409, "out_of_cohort"),
        (400, "bad_started_at"),
        (400, "bad_usage"),
        (409, "already_terminal"),
        (409, "endpoint_mismatch"),
        (409, "usage_exceeds_cap"),
    }
    unclamped = verdict_by_name["accept_under_cap_unclamped"]["expect"]
    assert unclamped["running_micro"] < unclamped["cap_micro"]
    assert unclamped["clamped_running"] == unclamped["running_micro"]
    clamped = verdict_by_name["accept_prompt_overrun_clamped_to_cap"]["expect"]
    assert clamped["running_micro"] > clamped["cap_micro"]
    assert clamped["clamped_running"] == clamped["cap_micro"]

    # Generator docstring uses uv run python, never ./py.sh.
    gen_source = (ROOT / "scripts" / "fastpath" / "edge_heartbeat_vectors.py").read_text(encoding="utf-8")
    assert "./py.sh" not in gen_source
    assert "uv run python scripts/fastpath/edge_heartbeat_vectors.py" in gen_source
