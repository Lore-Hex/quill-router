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
        "observed_service_tier_null",
        "raw_usage_omit_cache_read",
        "raw_usage_omit_cache_creation",
        "raw_usage_omit_reasoning",
        "raw_usage_omit_all_optional",
        "ticket_async_eligible_false",
        "ticket_at_iat_boundary",
        "ticket_at_exp_minus_one",
        "convention_includes_cache_openai",
        "convention_includes_cache_bedrock_other",
        "convention_excludes_cache_anthropic",
        "convention_excludes_cache_bedrock_anthropic",
        "convention_excludes_cache_vertex_anthropic",
        *(
            f"prompt_parts_{conv}_u{u}_r{r}_c{c}"
            for conv in ("includes", "excludes")
            for u, r, c in itertools.product((0, 1), repeat=3)
        ),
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
        "counts_size_one_excludes_cache",
        "counts_size_one_includes_cache",
        "int64_max_counts_epoch_and_times",
        "int64_max_free_input_and_cache_read_omit_rest",
        "int64_max_free_cache_creation_and_output_omit_read",
        "int64_max_excludes_cache_sum",
        "int64_max_rate_and_min_times",
        "endpoint_at_128",
        "model_at_128",
        "claim_workspace_at_64",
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
        "refuse_body_older_wire_app",
        "refuse_body_older_wire_metadata",
        "refuse_body_older_wire_client",
        "refuse_body_older_wire_latency",
        "refuse_body_older_wire_gateway_request_id",
        "refuse_body_duplicate_outer_key",
        "refuse_body_duplicate_inner_key",
        "refuse_body_ticket_not_string",
        "refuse_body_ticket_null",
        "refuse_body_ticket_missing",
        "refuse_body_float_in_raw_usage",
        "refuse_body_exponent_in_snapshot",
        "refuse_body_bool_for_int",
        "refuse_body_int_for_bool",
        "refuse_body_int_for_bool_observed",
        "refuse_body_negative_int",
        "refuse_body_huge_int",
        "refuse_body_unsorted_candidates",
        "refuse_body_wrong_prompt_convention",
        "refuse_body_terminal_decide_streamed",
        "refuse_body_refund_nonzero_charge",
        "refuse_body_endpoint_over_128",
        "refuse_body_model_over_128",
        "refuse_ticket_two_parts",
        "refuse_claim_ticket_at_65536",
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
        "price_no_overflow",
        "refuse_price_rounding_overflow",
        "price_rounding_no_overflow",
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
# What a settle says of its request: each member with what it may be and what not.
ACTIVITY_CASES = frozenset(
    """
        activity_least activity_whole activity_client_words_0 activity_client_words_1
        activity_client_words_2 activity_client_words_3 activity_client_words_4 activity_client_words_5
        activity_client_words_6 activity_client_words_7 activity_client_words_8 activity_client_words_9
        activity_client_words_10 activity_client_words_11 activity_client_words_12 activity_client_words_13
        activity_client_words_14 activity_client_words_15 activity_client_words_16 activity_app_shortest
        activity_app_longest refuse_activity_app_too_long refuse_activity_app_number activity_user_shortest
        activity_user_longest refuse_activity_user_too_long refuse_activity_user_number
        activity_session_id_shortest activity_session_id_longest refuse_activity_session_id_too_long
        refuse_activity_session_id_number activity_http_referer_shortest activity_http_referer_longest
        activity_http_referer_port refuse_activity_http_referer_too_long refuse_activity_http_referer_number
        refuse_activity_http_referer_empty refuse_activity_http_referer_words refuse_activity_http_referer_no_scheme
        refuse_activity_http_referer_other_scheme refuse_activity_http_referer_no_host refuse_activity_http_referer_high_port
        refuse_activity_app_empty
        activity_finish_reason_longest refuse_activity_finish_reason_empty
        refuse_activity_finish_reason_too_long refuse_activity_finish_reason_space
        refuse_activity_finish_reason_not_ascii refuse_activity_finish_reason_line_end
        refuse_activity_finish_reason_number activity_elapsed_ms_least activity_elapsed_ms_most
        refuse_activity_elapsed_ms_zero refuse_activity_elapsed_ms_negative
        refuse_activity_elapsed_ms_too_much refuse_activity_elapsed_ms_float refuse_activity_elapsed_ms_text
        refuse_activity_elapsed_ms_bool activity_first_token_ms_least activity_first_token_ms_most
        refuse_activity_first_token_ms_zero refuse_activity_first_token_ms_negative
        refuse_activity_first_token_ms_too_much refuse_activity_first_token_ms_float
        refuse_activity_first_token_ms_text refuse_activity_first_token_ms_bool refuse_activity_without_v
        refuse_activity_v_null refuse_activity_without_app refuse_activity_app_null
        refuse_activity_without_finish_reason refuse_activity_finish_reason_null
        refuse_activity_without_elapsed_ms refuse_activity_elapsed_ms_null refuse_activity_v_two
        refuse_activity_v_text refuse_activity_v_float refuse_activity_v_bool refuse_activity_synthetic_one
        refuse_activity_synthetic_text refuse_activity_synthetic_null
        refuse_activity_gateway_request_id_short refuse_activity_gateway_request_id_long
        refuse_activity_gateway_request_id_upper refuse_activity_gateway_request_id_other
        refuse_activity_gateway_request_id_empty refuse_activity_gateway_request_id_line_end
        activity_app_categories_none activity_app_categories_longest refuse_activity_app_categories_three
        refuse_activity_app_categories_too_long refuse_activity_app_categories_upper
        refuse_activity_app_categories_empty refuse_activity_app_categories_dash
        refuse_activity_app_categories_number refuse_activity_app_categories_text
        refuse_activity_app_categories_null refuse_activity_app_categories_line_end
        refuse_activity_unknown_member refuse_activity_null refuse_activity_list refuse_activity_text
        refuse_activity_empty activity_client_empty refuse_activity_client_unknown_member
        refuse_activity_client_v_two refuse_activity_client_v_float refuse_activity_client_v_bool refuse_activity_client_list refuse_activity_client_text
        refuse_activity_client_source_unknown refuse_activity_client_source_number
        refuse_activity_client_sdk_unknown refuse_activity_client_sdk_number
        refuse_activity_client_lang_unknown refuse_activity_client_lang_number
        refuse_activity_client_os_unknown refuse_activity_client_os_number
        refuse_activity_client_arch_unknown refuse_activity_client_arch_number
        refuse_activity_client_prev_outcome_unknown refuse_activity_client_prev_outcome_number
        refuse_activity_client_prev_error_class_unknown refuse_activity_client_prev_error_class_number
        refuse_activity_client_prev_host_unknown refuse_activity_client_prev_host_number
        activity_client_timeout_ms_least activity_client_timeout_ms_most
        refuse_activity_client_timeout_ms_too_little refuse_activity_client_timeout_ms_too_much
        refuse_activity_client_timeout_ms_float activity_client_attempt_least activity_client_attempt_most
        refuse_activity_client_attempt_too_little refuse_activity_client_attempt_too_much
        refuse_activity_client_attempt_float activity_client_prev_elapsed_ms_least
        activity_client_prev_elapsed_ms_most refuse_activity_client_prev_elapsed_ms_too_little
        refuse_activity_client_prev_elapsed_ms_too_much refuse_activity_client_prev_elapsed_ms_float
        activity_client_since_first_ms_least activity_client_since_first_ms_most
        refuse_activity_client_since_first_ms_too_little refuse_activity_client_since_first_ms_too_much
        refuse_activity_client_since_first_ms_float activity_client_stream_yes activity_client_stream_no
        refuse_activity_client_stream_number refuse_activity_client_stream_text
        activity_client_failover_used_yes activity_client_failover_used_no
        refuse_activity_client_failover_used_number refuse_activity_client_failover_used_text
        activity_client_sdk_version_longest refuse_activity_client_sdk_version_too_long
        refuse_activity_client_sdk_version_two_parts refuse_activity_client_sdk_version_wide_part
        refuse_activity_client_sdk_version_number activity_client_runtime_longest
        refuse_activity_client_runtime_wide_name refuse_activity_client_runtime_wide_version
        refuse_activity_client_runtime_no_version refuse_activity_client_runtime_upper
        refuse_activity_client_runtime_number refuse_activity_twice_in_body
        refuse_activity_twice_in_activity refuse_activity_twice_in_client refuse_activity_lone_surrogate
        refuse_activity_wrong_price
    """.split()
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

    missing = (REQUIRED_CASES | ACTIVITY_CASES) - set(by_name)
    extra = set(by_name) - REQUIRED_CASES - ACTIVITY_CASES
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
            said = json.loads(raw).get("activity")
            assert set(case["settle"]) == SETTLE_FIELDS | ({"activity"} if said is not None else set()), name
            if said is not None:  # as the body says it, but for what the version and an empty list say
                assert case["settle"]["activity"] == {
                    member: value for member, value in said.items()
                    if member not in {"v", "synthetic"} and value != []
                }, name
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


def _decode_jws_parts(ticket: str) -> tuple[dict[str, object], dict[str, object]]:
    """Decode compact JWS header and payload directly without generator helpers."""
    parts = ticket.split(".")
    assert len(parts) == 3
    header = json.loads(base64.urlsafe_b64decode(parts[0] + "=" * (-len(parts[0]) % 4)))
    payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    return header, payload


def _active_billing_exclusions(observed: dict[str, object]) -> set[str]:
    int_fields = {"app_markup", "custom_markup", "receipt_fee", "request_fee"}
    active: set[str] = set()
    for field in BILLING_EXCLUSION_FIELDS:
        default = 0 if field in int_fields else False
        val = observed.get(field, default)
        if val != default:
            active.add(field)
    return active


def _assert_cohort_gates_eligible(observed: dict[str, object]) -> None:
    assert observed.get("typed", True) is True
    assert observed.get("usage_type", "Credits") == "Credits"
    assert observed.get("authority", "local") == "local"
    assert observed.get("service_tier", None) in (None, "default")


def test_async_settle_vectors_crossing_contents() -> None:
    """Verify every named crossing family actually carries its named members."""
    fixture_path = ROOT / "fastpath" / "testdata" / "async_settle_bodies_v1.json"
    parsed = json.loads(fixture_path.read_text(encoding="utf-8"))
    by_name = {case["name"]: case for case in parsed}

    # 1. Billing exclusions: 16 singles and 120 pairs, plus 4 cohort gates.
    for field in BILLING_EXCLUSION_FIELDS:
        obs = json.loads(by_name[f"refuse_excluded_{field}"]["body"])["observed"]
        _assert_cohort_gates_eligible(obs)
        assert _active_billing_exclusions(obs) == {field}, field

    for first, second in itertools.combinations(BILLING_EXCLUSION_FIELDS, 2):
        pair_name = f"refuse_excluded_pair_{first}_and_{second}"
        pair_obs = json.loads(by_name[pair_name]["body"])["observed"]
        first_obs = json.loads(by_name[f"refuse_excluded_{first}"]["body"])["observed"]
        second_obs = json.loads(by_name[f"refuse_excluded_{second}"]["body"])["observed"]
        _assert_cohort_gates_eligible(pair_obs)
        assert _active_billing_exclusions(pair_obs) == {first, second}, pair_name
        assert pair_obs != first_obs and pair_obs != second_obs, pair_name

    cohort_cases = {
        "refuse_excluded_untyped": ("typed", False),
        "refuse_excluded_non_credits": ("usage_type", "BYOK"),
        "refuse_excluded_authority": ("authority", "remote"),
        "refuse_excluded_service_tier": ("service_tier", "priority"),
    }
    for name, (field, expected_val) in cohort_cases.items():
        obs = json.loads(by_name[name]["body"])["observed"]
        assert _active_billing_exclusions(obs) == set(), name
        assert obs[field] == expected_val, name
        for other_field, _ in cohort_cases.values():
            if other_field != field:
                assert other_field not in obs, (name, other_field)

    # 2. Route x streamed crossing across observed, terminal, ticket claims, and settle.
    for name, route, streamed in (
        ("route_chat_completions_plain", "chat.completions", False),
        ("route_chat_completions_streamed", "chat.completions", True),
        ("route_responses_plain", "responses", False),
        ("route_responses_streamed", "responses", True),
        ("route_decide_plain", "decide", False),
    ):
        case = by_name[name]
        body = json.loads(case["body"])
        _, claims = _decode_jws_parts(body["settlement_ticket"])
        assert (body["observed"]["route_type"], body["observed"]["streamed"]) == (route, streamed), name
        assert (body["terminal"]["route_type"], body["terminal"]["streamed"]) == (route, streamed), name
        assert (claims["route_type"], claims["streamed"]) == (route, streamed), name
        assert (case["settle"]["route_type"], case["settle"]["streamed"]) == (route, streamed), name

    # 3. Optional raw_usage counter omissions and int64 max cases.
    max_int = (1 << 63) - 1
    assert set(json.loads(by_name["raw_usage_omit_cache_read"]["body"])["raw_usage"]) == {
        "input_tokens", "output_tokens", "cache_creation_tokens", "reasoning_tokens",
    }
    assert set(json.loads(by_name["raw_usage_omit_cache_creation"]["body"])["raw_usage"]) == {
        "input_tokens", "output_tokens", "cache_read_tokens", "reasoning_tokens",
    }
    assert set(json.loads(by_name["raw_usage_omit_reasoning"]["body"])["raw_usage"]) == {
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
    }
    assert set(json.loads(by_name["raw_usage_omit_all_optional"]["body"])["raw_usage"]) == {
        "input_tokens", "output_tokens",
    }
    assert json.loads(by_name["observed_service_tier_null"]["body"])["observed"]["service_tier"] is None
    assert "service_tier" not in json.loads(by_name["observed_defaults_empty_object"]["body"])["observed"]

    max_cr = by_name["int64_max_free_input_and_cache_read_omit_rest"]
    assert json.loads(max_cr["body"])["raw_usage"] == {
        "input_tokens": max_int, "output_tokens": 0, "cache_read_tokens": max_int,
    }
    assert max_cr["settle"]["charge"] == 0
    assert max_cr["settle"]["usage"]["cache_read_tokens"] == max_int
    assert max_cr["settle"]["usage"]["uncached_input_tokens"] == 0

    max_cc = by_name["int64_max_free_cache_creation_and_output_omit_read"]
    assert json.loads(max_cc["body"])["raw_usage"] == {
        "input_tokens": max_int, "output_tokens": max_int,
        "cache_creation_tokens": max_int, "reasoning_tokens": max_int,
    }
    assert max_cc["settle"]["charge"] == 0
    assert max_cc["settle"]["usage"]["cache_creation_tokens"] == max_int

    max_ex = by_name["int64_max_excludes_cache_sum"]
    assert max_ex["settle"]["usage"]["total_prompt_tokens"] == max_int
    assert max_ex["settle"]["usage"]["uncached_input_tokens"] == max_int - 1
    assert max_ex["settle"]["usage"]["cache_read_tokens"] == 1

    # 4. Prompt-convention and 16-case prompt-parts full crossing.
    seen_prompt_parts: set[tuple[str, bool, bool, bool]] = set()
    for conv in ("includes", "excludes"):
        want_conv = f"{conv}_cache"
        for u_flag, r_flag, c_flag in itertools.product((0, 1), repeat=3):
            name = f"prompt_parts_{conv}_u{u_flag}_r{r_flag}_c{c_flag}"
            case = by_name[name]
            body = json.loads(case["body"])
            cand = body["billing_snapshot"]["candidates"][0]
            usage = case["settle"]["usage"]
            assert cand["prompt_convention"] == want_conv, name
            got = (
                want_conv,
                usage["uncached_input_tokens"] > 0,
                usage["cache_read_tokens"] > 0,
                usage["cache_creation_tokens"] > 0,
            )
            assert got == (want_conv, bool(u_flag), bool(r_flag), bool(c_flag)), name
            seen_prompt_parts.add(got)
    assert len(seen_prompt_parts) == 16

    for name, want_conv, want_provider in (
        ("convention_includes_cache_openai", "includes_cache", "openai"),
        ("convention_includes_cache_bedrock_other", "includes_cache", "amazon-bedrock"),
        ("convention_excludes_cache_anthropic", "excludes_cache", "anthropic"),
        ("convention_excludes_cache_bedrock_anthropic", "excludes_cache", "amazon-bedrock"),
        ("convention_excludes_cache_vertex_anthropic", "excludes_cache", "google-vertex"),
    ):
        cand = json.loads(by_name[name]["body"])["billing_snapshot"]["candidates"][0]
        assert cand["prompt_convention"] == want_conv, name
        assert cand["provider"] == want_provider, name

    # 5. Tier boundaries, multi-candidate positions, and two-key signing.
    def _prompt_tokens(case_name: str) -> int:
        return int(by_name[case_name]["settle"]["usage"]["total_prompt_tokens"])

    t_cand = json.loads(by_name["tier_at_boundary"]["body"])["billing_snapshot"]["candidates"][0]
    first_bound = t_cand["tiers"][0]["max_prompt_tokens"]
    second_bound = t_cand["tiers"][1]["max_prompt_tokens"]
    assert _prompt_tokens("tier_below_boundary") == first_bound - 1
    assert _prompt_tokens("tier_at_boundary") == first_bound
    assert _prompt_tokens("tier_above_boundary") == first_bound + 1
    assert _prompt_tokens("tier_at_second_boundary") == second_bound
    assert _prompt_tokens("tier_unbounded_last") == second_bound + 1
    assert t_cand["tiers"][-1]["max_prompt_tokens"] is None
    fb_cand = json.loads(by_name["tier_last_fallback"]["body"])["billing_snapshot"]["candidates"][0]
    assert fb_cand["tiers"][-1]["max_prompt_tokens"] is not None
    assert _prompt_tokens("tier_last_fallback") > fb_cand["tiers"][-1]["max_prompt_tokens"]

    for name, check_pos in (
        ("multi_candidate_first", lambda idx, total: idx == 0),
        ("multi_candidate_middle", lambda idx, total: 0 < idx < total - 1),
        ("multi_candidate_last", lambda idx, total: idx == total - 1),
    ):
        body = json.loads(by_name[name]["body"])
        ids = [c["endpoint_id"] for c in body["billing_snapshot"]["candidates"]]
        idx = ids.index(body["terminal"]["selected_endpoint"])
        assert len(ids) >= 3 and check_pos(idx, len(ids)), (name, idx, ids)

    for name, key_idx in (("two_keys_first", 0), ("two_keys_second", 1)):
        case = by_name[name]
        assert len(case["rules"]["keys"]) == 2
        header, _ = _decode_jws_parts(json.loads(case["body"])["settlement_ticket"])
        assert header["kid"] == case["rules"]["keys"][key_idx]["kid"], name

    # 6. Ticket binding refusals: each mutates only its one named field.
    binding_fields = (
        ("refuse_binding_authorization_id", "terminal", "authorization_id"),
        ("refuse_binding_generation_id", "terminal", "generation_id"),
        ("refuse_binding_workspace_id", "terminal", "workspace_id"),
        ("refuse_binding_key_id", "terminal", "key_id"),
        ("refuse_binding_invocation_nonce", "terminal", "invocation_nonce"),
        ("refuse_binding_journal_region", "terminal", "journal_region"),
        ("refuse_binding_epoch", "terminal", "epoch"),
        ("refuse_binding_snapshot_hash", "terminal", "snapshot_hash"),
        ("refuse_binding_terminal_route_type", "terminal", "route_type"),
        ("refuse_binding_terminal_streamed", "terminal", "streamed"),
        ("refuse_binding_observed_route_type", "observed", "route_type"),
        ("refuse_binding_observed_streamed", "observed", "streamed"),
    )
    shared_terminal_keys = {
        "authorization_id", "billing_authority", "epoch", "generation_id", "invocation_nonce",
        "journal_region", "key_id", "route_type", "snapshot_hash", "snapshot_version",
        "streamed", "workspace_id",
    }
    for name, section, field in binding_fields:
        body = json.loads(by_name[name]["body"])
        _, claims = _decode_jws_parts(body["settlement_ticket"])
        diffs = {
            ("terminal", k)
            for k in shared_terminal_keys
            if body["terminal"][k] != claims[k]
        } | {
            ("observed", k)
            for k in ("route_type", "streamed")
            if body["observed"][k] != claims[k]
        }
        assert diffs == {(section, field)}, (name, diffs)

    # 7. Audience refusal three-way crossing.
    for name, want_claim_ok, want_key_ok in (
        ("refuse_audience_claim_wrong", False, True),
        ("refuse_audience_key_and_claim_wrong", False, False),
        ("refuse_audience_key_mismatch", True, False),
    ):
        case = by_name[name]
        _, claims = _decode_jws_parts(json.loads(case["body"])["settlement_ticket"])
        key_aud = case["rules"]["keys"][0]["audience"]
        assert (claims["aud"] == "router-settlement") is want_claim_ok, name
        assert (key_aud == "router-settlement") is want_key_ok, name

    # 8. Int-for-bool and boundary pair targets.
    int_bool_term = json.loads(by_name["refuse_body_int_for_bool"]["body"])
    assert type(int_bool_term["terminal"]["streamed"]) is int
    assert int_bool_term["observed"]["streamed"] is False
    int_bool_obs = json.loads(by_name["refuse_body_int_for_bool_observed"]["body"])
    assert type(int_bool_obs["observed"]["streamed"]) is int
    assert int_bool_obs["terminal"]["streamed"] is False

    at_65k = json.loads(by_name["refuse_claim_ticket_at_65536"]["body"])["settlement_ticket"]
    over_65k = json.loads(by_name["refuse_ticket_over_65536"]["body"])["settlement_ticket"]
    assert len(at_65k) == 65536 and at_65k.count(".") == 2
    assert len(over_65k) == 65537 and over_65k.count(".") == 2
    assert by_name["refuse_claim_ticket_at_65536"]["refused"] == "ticket_claims"
    assert by_name["refuse_ticket_over_65536"]["refused"] == "ticket_form"

    assert len(by_name["endpoint_at_128"]["settle"]["endpoint"]) == 128
    assert len(json.loads(by_name["refuse_body_endpoint_over_128"]["body"])["terminal"]["selected_endpoint"]) == 129
    assert len(by_name["model_at_128"]["settle"]["model"]) == 128
    assert len(
        json.loads(by_name["refuse_body_model_over_128"]["body"])["billing_snapshot"]["candidates"][0]["model_id"]
    ) == 129
    assert len(by_name["claim_workspace_at_64"]["settle"]["workspace_id"]) == 64
    ws_over_body = json.loads(by_name["refuse_claim_workspace_over_64"]["body"])
    _, ws_over_claims = _decode_jws_parts(ws_over_body["settlement_ticket"])
    assert len(str(ws_over_claims["workspace_id"])) == 65
    assert ws_over_body["terminal"]["workspace_id"] == ws_over_claims["workspace_id"]

    for field in ("app", "metadata", "client", "latency", "gateway_request_id"):
        body = json.loads(by_name[f"refuse_body_older_wire_{field}"]["body"])
        assert set(body) == {
            "billing_snapshot", "settlement_ticket", "raw_usage", "observed", "terminal", field,
        }

    # 9. Rounding-addition overflow boundary pair: exact terminal charge and usage
    # on both vectors, differing by 1 in input_micro_per_million.
    ovf_case = by_name["refuse_price_rounding_overflow"]
    ok_case = by_name["price_rounding_no_overflow"]
    ovf_body = json.loads(ovf_case["body"])
    ok_body = json.loads(ok_case["body"])
    ovf_rate = ovf_body["billing_snapshot"]["candidates"][0]["rates"]["input_micro_per_million"]
    ok_rate = ok_body["billing_snapshot"]["candidates"][0]["rates"]["input_micro_per_million"]
    assert ovf_rate == max_int - 500_000 + 1
    assert ok_rate == ovf_rate - 1
    assert ovf_body["raw_usage"] == ok_body["raw_usage"] == {
        "input_tokens": 1, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0,
    }
    assert ovf_body["terminal"]["usage"] == ok_body["terminal"]["usage"] == {
        "uncached_input_tokens": 1, "total_prompt_tokens": 1, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0,
    }
    assert ovf_body["terminal"]["charge_micro"] == (1 * ovf_rate + 500_000) // 1_000_000
    assert ok_body["terminal"]["charge_micro"] == (1 * ok_rate + 500_000) // 1_000_000
    assert ovf_case["refused"] == "price"
    assert ok_case["refused"] == ""
    assert ok_case["settle"]["charge"] == ok_body["terminal"]["charge_micro"]

    # 10. Multiplication overflow pair: exact terminal usage and charge on both
    # vectors for the same MAX_INT input, with rate 2 overflowing and rate 0
    # accepted (rate 1 would still overflow rounding addition at MAX_INT).
    mul_ovf_case = by_name["refuse_price_overflow"]
    mul_ok_case = by_name["price_no_overflow"]
    mul_ovf_body = json.loads(mul_ovf_case["body"])
    mul_ok_body = json.loads(mul_ok_case["body"])
    mul_ovf_rate = mul_ovf_body["billing_snapshot"]["candidates"][0]["rates"]["input_micro_per_million"]
    mul_ok_rate = mul_ok_body["billing_snapshot"]["candidates"][0]["rates"]["input_micro_per_million"]
    assert mul_ovf_rate == 2
    assert mul_ok_rate == 0
    assert mul_ovf_body["raw_usage"] == mul_ok_body["raw_usage"] == {
        "input_tokens": max_int, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0,
    }
    assert mul_ovf_body["terminal"]["usage"] == mul_ok_body["terminal"]["usage"] == {
        "uncached_input_tokens": max_int, "total_prompt_tokens": max_int, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0,
    }
    assert mul_ovf_body["terminal"]["charge_micro"] == (max_int * mul_ovf_rate + 500_000) // 1_000_000
    assert mul_ok_body["terminal"]["charge_micro"] == (max_int * mul_ok_rate + 500_000) // 1_000_000
    assert mul_ovf_case["refused"] == "price"
    assert mul_ok_case["refused"] == ""
    assert mul_ok_case["settle"]["charge"] == mul_ok_body["terminal"]["charge_micro"]


def test_async_settle_generator_rejects_noop_mutations() -> None:
    """Structural mutation helpers fail loudly if a member does not change."""
    generator = _load_vectors_module()
    sample = {"a": {"b": 1, "flag": False}}
    for call in (
        lambda: generator._set_member(sample, ("a", "b"), 1),
        lambda: generator._set_member(sample, ("a", "missing"), 2),
        lambda: generator._add_member(sample, ("a", "b"), 2),
        lambda: generator._del_member(sample, ("a", "missing")),
        lambda: generator._encode_raw_member(sample, ("a", "b"), b"1"),
    ):
        try:
            call()
        except AssertionError:
            pass
        else:
            raise AssertionError("expected structural mutation helper to fail")
    # Type change (False -> 0) counts as a change.
    assert generator._set_member(sample, ("a", "flag"), 0)["a"]["flag"] == 0
