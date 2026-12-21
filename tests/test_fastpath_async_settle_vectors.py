"""Hold fastpath/testdata/async_settle_bodies_v1.json to its generator script."""

from __future__ import annotations

import base64
import importlib.util
import itertools
import json
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
VECTOR_SCRIPT = ROOT / "scripts" / "fastpath" / "async_settle_vectors.py"

EXPECTED_REFUSALS = {
    "parse",
    "ticket_form",
    "ticket_signature",
    "ticket_claims",
    "ticket_audience",
    "refund",
    "ticket_binding",
    "snapshot_hash",
    "exclusion",
    "decide_off",
    "price",
    "usage",
    "ticket_expired",
    "ticket_epoch",
    "journal_region",
}

# Sixteen billing exclusion fields from billing_snapshot.py, kept here so
# dropping any single or pair case from the generator fails this test.
BILLING_EXCLUSION_FIELDS = (
    "app_markup",
    "custom_markup",
    "receipt_fee",
    "request_fee",
    "custom_model",
    "user_model",
    "tool_cost",
    "search_cost",
    "image_cost",
    "video_cost",
    "partner",
    "liberty",
    "native_batch",
    "fusion",
    "polyphemus",
    "private_tier_basis",
)

# Roster of every case name that must appear in async_settle_bodies_v1.json,
# maintained independently of scripts/fastpath/async_settle_vectors.py.
REQUIRED_CASES: frozenset[str] = frozenset(
    {
        "route_chat_completions_plain",
        "route_chat_completions_streamed",
        "route_responses_plain",
        "route_responses_streamed",
        "route_decide_plain",
        "observed_defaults_empty_object",
        "observed_service_tier_default",
        "ticket_async_eligible_false",
        "ticket_at_iat_boundary",
        "ticket_at_exp_minus_one",
        "convention_includes_cache_openai",
        "convention_includes_cache_bedrock_other",
        "convention_excludes_cache_anthropic",
        "convention_excludes_cache_bedrock_anthropic",
        "convention_excludes_cache_vertex_anthropic",
        "tier_below_boundary",
        "tier_at_boundary",
        "tier_above_boundary",
        "tier_at_second_boundary",
        "tier_unbounded_last",
        "tier_last_fallback",
        "cache_creation_half_up_and_reasoning",
        "charge_zero_no_tokens",
        "charge_zero_free_rates",
        "charge_minimum_one",
        "int64_max_counts_epoch_and_times",
        "int64_max_rate_and_min_times",
        "multi_candidate_first",
        "multi_candidate_middle",
        "multi_candidate_last",
        "two_keys_first",
        "two_keys_second",
        "refuse_body_truncated",
        "refuse_body_utf8_bom",
        "refuse_body_invalid_utf8",
        "refuse_body_raw_nul",
        "refuse_body_lone_surrogate",
        "refuse_body_missing_member",
        "refuse_body_extra_member",
        "refuse_body_duplicate_outer_key",
        "refuse_body_duplicate_inner_key",
        "refuse_body_ticket_not_string",
        "refuse_body_ticket_null",
        "refuse_body_ticket_missing",
        "refuse_body_float_in_raw_usage",
        "refuse_body_exponent_in_snapshot",
        "refuse_body_bool_for_int",
        "refuse_body_int_for_bool",
        "refuse_body_huge_int",
        "refuse_body_unsorted_candidates",
        "refuse_body_wrong_prompt_convention",
        "refuse_body_terminal_decide_streamed",
        "refuse_body_refund_nonzero_charge",
        "refuse_body_endpoint_over_128",
        "refuse_body_model_over_128",
        "refuse_ticket_two_parts",
        "refuse_ticket_over_65536",
        "refuse_ticket_padded_header_b64",
        "refuse_ticket_header_noncanonical",
        "refuse_ticket_header_wrong_alg",
        "refuse_ticket_header_wrong_typ",
        "refuse_ticket_header_extra_field",
        "refuse_ticket_payload_backslash",
        "refuse_ticket_payload_float",
        "refuse_ticket_payload_duplicate_key",
        "refuse_ticket_payload_not_object",
        "refuse_ticket_payload_negative_int",
        "refuse_ticket_payload_huge_int",
        "refuse_ticket_noncanonical_b64",
        "refuse_ticket_bad_signature",
        "refuse_ticket_unknown_kid",
        "refuse_ticket_duplicate_kid",
        "refuse_ticket_wrong_public_key",
        "refuse_ticket_bad_public_key_encoding",
        "refuse_claim_missing",
        "refuse_claim_extra",
        "refuse_claim_noncanonical_spacing",
        "refuse_claim_wrong_type",
        "refuse_claim_bad_nonce_alphabet",
        "refuse_claim_workspace_over_64",
        "refuse_claim_billing_authority",
        "refuse_claim_settle_origin",
        "refuse_claim_snapshot_version",
        "refuse_claim_bad_snapshot_hash",
        "refuse_claim_decide_streamed",
        "refuse_claim_wrong_issuer",
        "refuse_claim_future_iat",
        "refuse_claim_zero_ttl",
        "refuse_claim_ttl_over_300",
        "refuse_claim_epoch_zero",
        "refuse_claim_wrong_generation_id",
        "refuse_audience_claim_wrong",
        "refuse_audience_key_and_claim_wrong",
        "refuse_audience_key_mismatch",
        "refuse_refund",
        "refuse_binding_authorization_id",
        "refuse_binding_generation_id",
        "refuse_binding_workspace_id",
        "refuse_binding_key_id",
        "refuse_binding_invocation_nonce",
        "refuse_binding_journal_region",
        "refuse_binding_epoch",
        "refuse_binding_snapshot_hash",
        "refuse_binding_terminal_route_type",
        "refuse_binding_terminal_streamed",
        "refuse_binding_observed_route_type",
        "refuse_binding_observed_streamed",
        "refuse_snapshot_hash_mismatch",
        "refuse_excluded_untyped",
        "refuse_excluded_non_credits",
        "refuse_excluded_authority",
        "refuse_excluded_service_tier",
        "refuse_decide_off",
        "refuse_price_mismatch",
        "refuse_price_unknown_endpoint",
        "refuse_price_overflow",
        "refuse_usage_mismatch",
        "refuse_usage_cache_exceeds_input",
        "refuse_usage_reasoning_exceeds_output",
        "refuse_usage_sum_overflow",
        "refuse_ticket_expired_exact",
        "refuse_ticket_expired_past",
        "refuse_ticket_wrong_epoch",
        "refuse_ticket_wrong_journal_region",
        *(f"refuse_excluded_{field}" for field in BILLING_EXCLUSION_FIELDS),
        *(
            f"refuse_excluded_pair_{first}_and_{second}"
            for first, second in itertools.combinations(BILLING_EXCLUSION_FIELDS, 2)
        ),
    }
)

SETTLE_FIELDS = {
    "authorization_id",
    "generation_id",
    "workspace_id",
    "key_hash",
    "reservation_id",
    "invocation_nonce",
    "endpoint",
    "model",
    "provider",
    "route_type",
    "streamed",
    "usage",
    "charge",
    "payload_hash",
    "expires",
}


def _load_vectors_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("async_settle_vectors", VECTOR_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _body_bytes(case: dict[str, object]) -> bytes:
    has_body = "body" in case
    has_b64 = "body_b64" in case
    assert has_body != has_b64, case["name"]
    if has_body:
        text = case["body"]
        assert isinstance(text, str)
        return text.encode("utf-8")
    encoded = case["body_b64"]
    assert isinstance(encoded, str)
    return base64.b64decode(encoded)


def test_async_settle_vectors_match_script() -> None:
    generator = _load_vectors_module()
    on_disk = generator.OUTPUT.read_text(encoding="utf-8")
    assert on_disk == generator.render(), (
        "fastpath/testdata/async_settle_bodies_v1.json is stale: run "
        "PYTHONPATH=src .venv/bin/python scripts/fastpath/async_settle_vectors.py"
    )

    parsed = json.loads(on_disk)
    by_name = {}
    for case in parsed:
        name = case["name"]
        assert name not in by_name, f"duplicate case {name}"
        by_name[name] = case

    missing = REQUIRED_CASES - set(by_name)
    extra = set(by_name) - REQUIRED_CASES
    assert not missing, f"missing required vector cases: {sorted(missing)}"
    assert not extra, f"unlisted vector cases must be added to REQUIRED_CASES: {sorted(extra)}"

    refusals_seen = set()
    accepted = []
    for name, case in by_name.items():
        raw = _body_bytes(case)
        settle, refused = generator.run_python(raw, case["rules"], case["now"])
        assert refused == case["refused"], name
        if refused == "":
            assert case["settle"] == settle, name
            assert set(case["settle"]) == SETTLE_FIELDS, name
            accepted.append(case)
        else:
            assert "settle" not in case, name
            refusals_seen.add(refused)

    assert refusals_seen == EXPECTED_REFUSALS

    # Coverage of accepted scenarios.
    routes = {(c["settle"]["route_type"], c["settle"]["streamed"]) for c in accepted}
    assert {
        ("chat.completions", False),
        ("chat.completions", True),
        ("responses", False),
        ("responses", True),
        ("decide", False),
    } <= routes
    charges = {c["settle"]["charge"] for c in accepted}
    assert {0, 1} <= charges
    assert by_name["tier_below_boundary"]["settle"]["charge"] < by_name["tier_at_boundary"]["settle"]["charge"]
    # Crossing the inclusive boundary of 1000 jumps from 1M to 2M per million.
    assert by_name["tier_above_boundary"]["settle"]["charge"] > by_name["tier_at_boundary"]["settle"]["charge"] * 1.5
    assert by_name["int64_max_counts_epoch_and_times"]["settle"]["usage"]["total_prompt_tokens"] == (1 << 63) - 1
    assert by_name["two_keys_first"]["settle"] is not None
    assert by_name["two_keys_second"]["settle"] is not None
    for position in ("multi_candidate_first", "multi_candidate_middle", "multi_candidate_last"):
        assert by_name[position]["settle"] is not None
