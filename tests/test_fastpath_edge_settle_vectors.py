"""Hold fastpath/testdata/edge_settles_v1.json to scripts/fastpath/edge_settle_vectors.py."""

from __future__ import annotations

import base64
import hashlib
import importlib
import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from trusted_router.services import async_settle_handler, fastpath_settle

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "fastpath" / "testdata" / "edge_settles_v1.json"

# Roster of every case name that must appear in edge_settles_v1.json,
# maintained independently of scripts/fastpath/edge_settle_vectors.py.
REQUIRED_CASES: frozenset[str] = frozenset(
    {
        "chat_stream_minimal",
        "responses_stream_all_optionals",
        "decide_non_stream",
        "chat_non_stream",
        "responses_non_stream",
        "with_heartbeats_and_multi_candidates",
        "without_heartbeats_null_seq",
        "cache_exclusive_anthropic_all_usage",
        "cache_exclusive_bedrock_claude_all_usage",
        "cache_inclusive_all_usage_nonzero",
        "all_usage_zero_charge_zero",
        "nonzero_usage_zero_charge",
        "only_input_nonzero_others_zero",
        "only_cache_read_and_output_nonzero",
        "only_cache_creation_and_reasoning_eq_output",
        "texts_quotes_controls_non_bmp",
        "region_empty_string",
        "end_of_life_offset_no_micros",
        "end_of_life_offset_with_micros",
        "auth_id_url_quote_chars",
        "synthetic_monitoring_tag",
        "tiered_pricing_and_max_int64",
        "end_of_life_offset_plus_2359",
        "end_of_life_offset_minus_2359",
        "raw_usage_omit_cache_read",
        "raw_usage_omit_cache_creation",
        "raw_usage_omit_reasoning",
        "raw_usage_omit_all_optional",
        "charge_below_hold",
        "charge_at_hold",
        "charge_over_hold",
        "int64_max_free_input_and_cache_read_omit_rest",
        "int64_max_free_cache_creation_and_output_omit_read",
        "int64_max_excludes_cache_sum",
        "charge_minimum_one",
        "counts_size_one_excludes_cache",
        "tier_below_boundary",
        "tier_at_boundary",
        "tier_above_boundary",
        *(
            f"prompt_parts_{conv}_u{u}_r{r}_c{c}"
            for conv in ("includes", "excludes")
            for u, r, c in itertools.product((0, 1), repeat=3)
        ),
        "endpoint_repriced_in_live_catalog",
        "endpoint_retired_from_live_catalog",
        "stage_d_prompt_zero_output_one",
        "endpoint_at_128_chars",
        "leased_not_streaming_chat",
        "leased_messages_non_stream_includes_cache",
        "leased_messages_non_stream_excludes_cache",
        "leased_messages_stream_includes_cache",
        "leased_messages_stream_excludes_cache",
        "refuse_unmarked_row",
        "refuse_settled_normal",
        "refuse_settled_refunded",
        "refuse_settled_zero_reap",
        "refuse_lease_mark_col_null_payload_set",
        "refuse_lease_mark_col_set_payload_absent",
        "refuse_lease_mark_col_set_payload_other",
        "refuse_payload_null",
        "refuse_payload_invalid_json",
        "refuse_payload_not_object",
        "refuse_payload_non_canonical_order",
        "refuse_payload_with_spaces",
        "refuse_payload_leading_space",
        "refuse_payload_trailing_newline",
        "refuse_payload_unnecessary_escape",
        "refuse_payload_duplicate_key",
        "refuse_payload_unknown_member",
        "refuse_payload_missing_required",
        "refuse_payload_explicit_null_optional",
        "refuse_payload_empty_tags",
        "refuse_payload_bool_as_int",
        "refuse_payload_float_as_int",
        "refuse_payload_has_zero_reap_at",
        "refuse_payload_has_lease_id",
        "refuse_payload_lone_surrogate",
        "refuse_payload_int_over_int64",
        "refuse_col_workspace_mismatch",
        "refuse_col_key_hash_mismatch",
        "refuse_col_reservation_id_mismatch",
        "refuse_col_model_id_mismatch",
        "refuse_col_provider_mismatch",
        "refuse_col_usage_type_mismatch",
        "refuse_col_estimated_mismatch",
        "refuse_col_created_at_mismatch",
        "refuse_col_created_at_sub_microsecond",
        "refuse_col_idempotency_fingerprint_mismatch",
        "refuse_col_pricing_snapshot_mismatch",
        "refuse_col_stage_d_boot_kid_mismatch",
        "refuse_col_invocation_nonce_mismatch",
        "refuse_col_gateway_request_id_mismatch",
        "refuse_col_settled_true_alone",
        "refuse_settled_cols_with_payload_settled_false",
        "refuse_settled_true_without_end",
        "refuse_open_with_zero_reap_at",
        "refuse_open_with_finalized_generation_id_col",
        "refuse_open_with_finalization_outcome",
        "refuse_open_with_finalized_cost",
        "refuse_open_with_finalized_usage_type",
        "refuse_open_with_finalized_input_tokens",
        "refuse_heartbeat_seq_negative",
        "refuse_heartbeat_seq_zero_with_started_at",
        "refuse_heartbeat_seq_positive_missing_started_at",
        "refuse_heartbeat_seq_positive_missing_heartbeat_at",
        "refuse_heartbeat_seq_positive_missing_heartbeat_hash",
        "refuse_heartbeat_seq_positive_missing_selected_endpoint_id",
        "refuse_heartbeat_seq_positive_missing_delivered_usage",
        "refuse_open_payload_heartbeat_seq_nonzero",
        "refuse_open_payload_heartbeat_seq_absent",
        "refuse_open_payload_has_started_at",
        "refuse_lease_id_null",
        "refuse_fastpath_envelope_empty",
        "refuse_fastpath_envelope_absent",
        "refuse_settlement_deferred_home",
        "refuse_usage_type_byok",
        "refuse_stage_d_reason_not_ok",
        "refuse_leased_not_streaming_second_mark",
        "refuse_leased_messages_second_mark",
        "refuse_pricing_snapshot_absent",
        "refuse_pricing_snapshot_non_canonical",
        "refuse_pricing_snapshot_extra_candidate",
        "refuse_stage_d_prompt_tokens_absent",
        "refuse_stage_d_prompt_tokens_negative",
        "refuse_stage_d_max_output_tokens_absent",
        "refuse_stage_d_max_output_tokens_zero",
        "refuse_gateway_request_id_bad_form",
        "refuse_stage_d_boot_kid_empty",
        "refuse_end_of_life_absent",
        "refuse_end_of_life_zero_micros",
        "refuse_end_of_life_plus_zero",
        "refuse_end_of_life_lower_z",
        "refuse_end_of_life_offset_plus_2400",
        "refuse_end_of_life_offset_minus_2400",
        "refuse_partner_requested_model",
        "refuse_partner_requested_model_padded_case",
        "refuse_partner_idempotency_key",
        "refuse_native_batch_idempotency_key",
        "refuse_key_reserved_nonzero",
        "refuse_rampart_fee_nonzero",
        "refuse_app_markup_nonzero",
        "refuse_receipt_fee_nonzero",
        "refuse_custom_model_markup_nonzero",
        "refuse_additional_cost_nonzero",
        "refuse_native_batch_eligible_true",
        "refuse_custom_model_id_set",
        "refuse_user_provided_model_id_set",
        "refuse_video_pricing_snapshot_set",
        "refuse_endpoint_id_mismatch",
        "refuse_candidate_models_length_mismatch",
        "refuse_candidate_endpoint_byok",
        "refuse_ticket_workspace_mismatch",
        "refuse_ticket_key_hash_mismatch",
        "refuse_ticket_reservation_mismatch",
        "refuse_row_reservation_missing",
        "refuse_ticket_nonce_mismatch",
        "refuse_row_nonce_missing",
        "refuse_endpoint_not_in_candidates",
        "refuse_model_not_in_candidates",
        "refuse_endpoint_over_128_chars",
        "refuse_model_over_128_chars",
        # What a settle says of its request, in the rows made of it.
        "activity_least",
        "activity_whole",
        "activity_lowest",
        "activity_highest",
        "activity_nothing_written",
        "activity_past_midnight",
        "activity_past_all_time",
        "activity_not_streaming",
        "activity_responses", "activity_other_request_id",
        "activity_fastest",
    }
)


@pytest.fixture(scope="module")
def vectors() -> Any:
    with pytest.MonkeyPatch.context() as path:
        path.syspath_prepend(str(ROOT / "scripts" / "fastpath"))
        return importlib.import_module("edge_settle_vectors")


def test_edge_settle_vectors_match_generator(vectors: Any) -> None:
    assert FIXTURE.read_text(encoding="utf-8") == vectors.render()


def test_edge_settle_vectors_cover_good_and_refused_shapes() -> None:
    data: list[dict[str, Any]] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    names = [case["name"] for case in data]
    assert len(names) == len(set(names))
    missing = REQUIRED_CASES - set(names)
    extra = set(names) - REQUIRED_CASES
    assert not missing, f"missing required vector cases: {sorted(missing)}"
    assert not extra, f"unlisted vector cases must be added to REQUIRED_CASES: {sorted(extra)}"

    good = [case for case in data if case["expect"]["ask"] is not None]
    refused = [case for case in data if case["expect"]["refusal"] is not None]
    assert len(good) + len(refused) == len(data)
    assert len(good) >= 20
    assert len(refused) >= 90

    routes = {case["settle"]["route_type"] for case in good}
    assert routes == {"chat.completions", "responses", "decide", "messages"}
    assert {case["settle"]["streamed"] for case in good} == {True, False}
    assert any(case["settle"]["charge"] == 0 for case in good)
    assert any(case["settle"]["charge"] > 0 for case in good)
    assert any((case["row"]["heartbeat_seq"] or 0) > 0 for case in good)
    assert any(case["row"]["heartbeat_seq"] == 0 for case in good)
    assert any(case["row"]["heartbeat_seq"] is None for case in good)
    assert any("." in case["row"]["created_at"] for case in good)
    assert any("." not in case["row"]["created_at"] for case in good)

    for usage_field in (
        "uncached_input_tokens",
        "total_prompt_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "reasoning_tokens",
    ):
        assert any(case["settle"]["usage"][usage_field] == 0 for case in good), usage_field
        assert any(case["settle"]["usage"][usage_field] > 0 for case in good), usage_field

    for case in good:
        ask = case["expect"]["ask"]
        assert case["expect"]["refusal"] is None
        assert ask["origin"] == "async_v1"
        full_bytes = ask["full"].encode("utf-8")
        assert hashlib.sha256(full_bytes).hexdigest() == ask["full_sha256"]
        wire = json.loads(ask["frontdoor_body"])
        assert wire["Envelope"] == ask["envelope"]
        assert wire["Row"] == ask["row"]
        assert wire["Charge"] == ask["charge"] == case["settle"]["charge"]
        assert base64.b64decode(wire["Full"]) == full_bytes
        assert base64.b64decode(wire["Money"]) == ask["money"].encode("utf-8")
        assert wire["Origin"] == "async_v1"
        won = json.loads(ask["won"])
        assert won["data"]["acceptance"] == {
            "status": "duplicate",
            "payload_hash": case["settle"]["payload_hash"],
            "settlement_status": "settled",
        }
        assert won["data"]["trusted_router_settlement"]["settlement_status"] == "settled"
        assert won["data"]["trusted_router_settlement"]["poll_after_ms"] is None

    reasons = {case["expect"]["refusal"]["reason"] for case in refused}
    assert reasons == {
        "body",
        "not_marked",
        "settled",
        "not_as_written",
        "not_the_tickets",
        "not_let_in",
    }
    stages = {case["expect"]["refusal"]["stage"] for case in refused}
    assert stages == {"intent", "unmarked", "settled", "read_row", "ticketed_row", "let_in"}
    for case in refused:
        assert case["expect"]["ask"] is None
        assert case["expect"]["refusal"]["python_rule"]
        stage = case["expect"]["refusal"]["stage"]
        assert stage
        if stage == "intent":
            assert case["settle"] is None, case["name"]
        else:
            assert case["settle"] is not None, case["name"]


def test_refusal_stage_comes_from_python_execution(vectors: Any) -> None:
    """The generator catches a refusal whose reason disagrees with the stage Python ran."""
    long_ep = vectors._endpoint("fixture-lab/" + "m" * 95, vectors.PROVIDER_SLUG)
    long_auth = vectors._auth("gwa-edge-stage-check", endpoints=[long_ep])
    with pytest.raises(AssertionError):
        vectors._run_case(
            "mislabelled_intent_refusal",
            db_row=vectors._db_row_from_auth(long_auth),
            ticket_auth=long_auth,
            snapshot=vectors._billing_snapshot([long_ep]),
            selected_endpoint=long_ep.id,
            raw_usage={
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "reasoning_tokens": 0,
            },
            expect_reason="not_let_in",
            expect_rule="intent:endpoint_id_over_128",
            expect_status=400,
        )

    # A ticket refused early in verify with 401 must not pass as a row-level ticket check.
    base = vectors._auth("gwa-edge-early-401")
    db_row = vectors._db_row_from_auth(base)
    snap = vectors._billing_snapshot([vectors.BASE_ENDPOINT])
    cfg = vectors._settings()
    rt = vectors._runtime()
    raw_bytes = vectors._signed_settle_request(
        ticket_auth=base,
        snapshot=snap,
        selected_endpoint=vectors.ENDPOINT_ID,
        raw_usage={
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 0,
        },
        route_type="chat.completions",
        streamed=True,
        rt=rt,
        cfg=cfg,
    )
    bad_body = json.loads(raw_bytes.decode("utf-8"))
    bad_body["terminal"]["invocation_nonce"] = "nonce-tampered"
    bad_raw = json.dumps(bad_body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    providers = {vectors.PROVIDER_SLUG: vectors._provider(vectors.PROVIDER_SLUG, vectors.PROVIDER_NAME)}
    models = {vectors.MODEL_ID: vectors._model(vectors.MODEL_ID, vectors.PROVIDER_SLUG)}
    endpoints = {vectors.ENDPOINT_ID: vectors.BASE_ENDPOINT}
    trace: dict[str, Any] = {"row_read": False, "enqueued": False}
    with vectors._patched_env(
        db_row, cfg, providers=providers, models=models, endpoints=endpoints, trace=trace,
    ) as (sent, _outbox):
        with pytest.raises(vectors.HTTPException) as exc_info:
            async_settle_handler.handle(
                bad_raw,
                kind="settle",
                runtime=rt,
                settings=cfg,
                started=0.0,
                synchronous=False,
            )
    assert len(sent) == 0
    assert exc_info.value.status_code == 401
    assert not trace["row_read"]
    stage = vectors._observed_refusal_stage("early_401", trace, 401, None)
    assert stage == "verify"
    assert "not_the_tickets" not in vectors.READ_STAGE_REASONS[stage]


def test_messages_money_vectors_match_independent_calculation() -> None:
    """Money parity for /v1/messages (stream and non-stream, includes_cache and
    excludes_cache with cached tokens): check Python billing_snapshot.evaluate
    and the shared edge_settles_v1.json cases (which Go tests verify identically)
    against independent hand-computed microdollar totals."""
    from trusted_router import billing_snapshot

    by_name = {case["name"]: case for case in json.loads(FIXTURE.read_text(encoding="utf-8"))}
    expected_cases = [
        # includes_cache: 100*1.0 + 40*0.5 + 10*1.25 + 60*2.0 = 252.5 -> 253
        ("leased_messages_non_stream_includes_cache", False, 100, 150, 253),
        ("leased_messages_stream_includes_cache", True, 100, 150, 253),
        # excludes_cache: 120*1.0 + 40*0.5 + 15*1.25 + 80*2.0 = 318.75 -> 319
        ("leased_messages_non_stream_excludes_cache", False, 120, 175, 319),
        ("leased_messages_stream_excludes_cache", True, 120, 175, 319),
    ]
    for name, streamed, want_uncached, want_total_prompt, want_charge in expected_cases:
        case = by_name[name]
        body = json.loads(case["body"])
        snapshot = billing_snapshot.parse_snapshot(json.dumps(body["billing_snapshot"]))
        raw = billing_snapshot.RawUsage.model_validate(body["raw_usage"])
        observed = billing_snapshot.Eligibility.model_validate(body["observed"])
        evaluated = billing_snapshot.evaluate(snapshot, body["terminal"]["selected_endpoint"], raw, observed)
        assert evaluated.charge_micro == want_charge, name
        assert evaluated.usage.uncached_input_tokens == want_uncached, name
        assert evaluated.usage.total_prompt_tokens == want_total_prompt, name
        assert case["expect"]["ask"]["charge"] == want_charge, name
        full = json.loads(case["expect"]["ask"]["full"])
        assert full["charge"] == want_charge, name
        assert json.loads(full["authorization"]["payload"])["stage_d_reason"] == "leased_messages", name
        assert json.loads(full["generation"]["payload"])["route_type"] == "messages", name
        assert json.loads(full["generation"]["payload"])["streamed"] is streamed, name
        assert json.loads(full["activity"]["payload"])["streamed"] is streamed, name
        assert json.loads(full["benchmark"]["payload"])["route_type"] == "messages", name
        assert json.loads(full["benchmark"]["payload"])["streamed"] is streamed, name


def test_refusal_rule_comes_from_python_checks(vectors: Any) -> None:
    """The generator rejects any refusal whose rule disagrees with Python's first failing check."""
    data: list[dict[str, Any]] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    by_name = {case["name"]: case for case in data}
    assert by_name["refuse_endpoint_id_mismatch"]["expect"]["refusal"]["python_rule"] == (
        "_let_in_as_written:endpoint_id_mismatch"
    )
    assert by_name["refuse_candidate_models_length_mismatch"]["expect"]["refusal"]["python_rule"] == (
        "_let_in_as_written:candidate_models_length_mismatch"
    )

    base = vectors._auth(
        "gwa-edge-rule-check",
        region="us-central1",
        requested_model_id=vectors.MODEL_ID,
        gateway_request_id="rlog_0123456789abcdef0123456789abcdef",
    )
    snap = vectors._billing_snapshot([vectors.BASE_ENDPOINT])
    usage = {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "reasoning_tokens": 0,
    }
    base_obj = json.loads(vectors._authorization_payload_json(base))

    for case_name, changes, bad_rule, expected_owner in (
        (
            "bad_endpoint_id_rule",
            {"endpoint_id": vectors.ALT_ENDPOINT_ID},
            "not_admitted_so:endpoint_id_mismatch",
            "_let_in_as_written",
        ),
        (
            "bad_candidate_models_rule",
            {"candidate_model_ids": [vectors.MODEL_ID, vectors.ALT_MODEL_ID]},
            "not_admitted_so:candidate_models_length_mismatch",
            "_let_in_as_written",
        ),
        (
            "bad_key_reserved_rule",
            {"key_reserved_microdollars": 1},
            "_let_in_as_written:key_reserved",
            "not_admitted_so",
        ),
    ):
        mutated = {**base_obj, **changes}
        db_row = vectors._db_row_from_auth(base, payload_override=vectors.json_body(mutated))
        with pytest.raises(AssertionError, match=expected_owner):
            vectors._run_case(
                case_name,
                db_row=db_row,
                ticket_auth=base,
                snapshot=snap,
                selected_endpoint=vectors.ENDPOINT_ID,
                raw_usage=usage,
                expect_reason="not_as_written",
                expect_rule=bad_rule,
                expect_status=503,
            )


def test_oversized_marked_record_is_not_sent_to_front_door(vectors: Any) -> None:
    """A marked row whose full record exceeds FULL_RECORD_MAX_BYTES never calls /v1/settle."""
    # The tag appears in authorization, generation and activity payloads, so
    # 700 KiB puts the encoded version 1 record past the 2 MiB bound.
    huge_auth = vectors._auth(
        "gwa-edge-oversized",
        tags={"blob": "x" * 700_000},
        region="us-central1",
    )
    db_row = vectors._db_row_from_auth(huge_auth)
    snap = vectors._billing_snapshot([vectors.BASE_ENDPOINT])
    cfg = vectors._settings()
    rt = vectors._runtime()
    raw_bytes = vectors._signed_settle_request(
        ticket_auth=huge_auth,
        snapshot=snap,
        selected_endpoint=vectors.ENDPOINT_ID,
        raw_usage={
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 0,
        },
        route_type="chat.completions",
        streamed=True,
        rt=rt,
        cfg=cfg,
    )
    providers = {vectors.PROVIDER_SLUG: vectors._provider(vectors.PROVIDER_SLUG, vectors.PROVIDER_NAME)}
    models = {vectors.MODEL_ID: vectors._model(vectors.MODEL_ID, vectors.PROVIDER_SLUG)}
    endpoints = {vectors.ENDPOINT_ID: vectors.BASE_ENDPOINT}
    assert fastpath_settle.FULL_RECORD_MAX_BYTES == 2 << 20
    with vectors._patched_env(
        db_row, cfg, providers=providers, models=models, endpoints=endpoints
    ) as (sent, _outbox):
        resp = async_settle_handler.handle(
            raw_bytes,
            kind="settle",
            runtime=rt,
            settings=cfg,
            started=0.0,
            synchronous=False,
        )
    assert len(sent) == 0
    assert resp.status_code == 200
    body = json.loads(bytes(resp.body).decode("utf-8"))
    assert body["data"]["acceptance"]["status"] == "sync_required"


def _decode_ticket_claims(ticket: str) -> dict[str, Any]:
    parts = ticket.split(".")
    assert len(parts) == 3
    return json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))


def test_edge_settle_vectors_crossing_contents() -> None:
    """Verify every named crossing family in edge_settles_v1.json holds its named members."""
    data: list[dict[str, Any]] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    by_name = {case["name"]: case for case in data}

    # 1. Generator docstring uses uv run python, never ./py.sh.
    gen_source = (ROOT / "scripts" / "fastpath" / "edge_settle_vectors.py").read_text(encoding="utf-8")
    assert "./py.sh" not in gen_source
    assert "uv run python scripts/fastpath/edge_settle_vectors.py" in gen_source

    # 2. Route x streamed crossing across body, settle, and full record payloads.
    for name, route, streamed in (
        ("chat_stream_minimal", "chat.completions", True),
        ("chat_non_stream", "chat.completions", False),
        ("responses_stream_all_optionals", "responses", True),
        ("responses_non_stream", "responses", False),
        ("decide_non_stream", "decide", False),
    ):
        case = by_name[name]
        body = json.loads(case["body"])
        full = json.loads(case["expect"]["ask"]["full"])
        gen = json.loads(full["generation"]["payload"])
        bench = json.loads(full["benchmark"]["payload"])
        assert (body["observed"]["route_type"], body["observed"]["streamed"]) == (route, streamed), name
        assert (body["terminal"]["route_type"], body["terminal"]["streamed"]) == (route, streamed), name
        assert (case["settle"]["route_type"], case["settle"]["streamed"]) == (route, streamed), name
        assert (gen["route_type"], gen["streamed"]) == (route, streamed), name
        assert (bench["route_type"], bench["streamed"]) == (route, streamed), name

    # 3. Optional raw_usage counter omissions.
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

    # 4. Charge vs hold crossing (below, equal, over), never clamped to the hold.
    for name, want_charge in (
        ("charge_below_hold", 999),
        ("charge_at_hold", 1000),
        ("charge_over_hold", 1001),
    ):
        case = by_name[name]
        ask = case["expect"]["ask"]
        assert case["row"]["estimated_microdollars"] == 1000, name
        assert case["settle"]["charge"] == want_charge, name
        assert ask["charge"] == want_charge, name
        assert json.loads(ask["money"]) == {"charge": want_charge, "estimate": 1000}, name
        full = json.loads(ask["full"])
        assert full["charge"] == want_charge and full["estimate"] == 1000, name
        assert full["key_usage"]["amount"] == want_charge, name
        assert json.loads(full["authorization"]["payload"])["finalized_cost_microdollars"] == want_charge, name
        assert json.loads(full["generation"]["payload"])["total_cost_microdollars"] == want_charge, name

    # 5. Int64 max usage counters inside the settle and full record.
    max_int = (1 << 63) - 1
    max_cr = by_name["int64_max_free_input_and_cache_read_omit_rest"]
    assert json.loads(max_cr["body"])["raw_usage"] == {
        "input_tokens": max_int, "output_tokens": 0, "cache_read_tokens": max_int,
    }
    max_cr_gen = json.loads(json.loads(max_cr["expect"]["ask"]["full"])["generation"]["payload"])
    assert max_cr_gen["tokens_prompt"] == max_int
    assert max_cr_gen["cached_input_tokens"] == max_int
    assert max_cr_gen["total_cost_microdollars"] == 0

    max_cc = by_name["int64_max_free_cache_creation_and_output_omit_read"]
    assert json.loads(max_cc["body"])["raw_usage"] == {
        "input_tokens": max_int, "output_tokens": max_int,
        "cache_creation_tokens": max_int, "reasoning_tokens": max_int,
    }
    max_cc_gen = json.loads(json.loads(max_cc["expect"]["ask"]["full"])["generation"]["payload"])
    assert max_cc_gen["tokens_prompt"] == max_int
    assert max_cc_gen["tokens_completion"] == max_int
    assert max_cc_gen["reasoning_tokens"] == max_int

    max_ex = by_name["int64_max_excludes_cache_sum"]
    assert max_ex["settle"]["usage"]["total_prompt_tokens"] == max_int

    # 6. Full 16-case prompt-parts crossing.
    seen_prompt_parts: set[tuple[str, bool, bool, bool]] = set()
    for conv in ("includes", "excludes"):
        want_conv = f"{conv}_cache"
        for u_flag, r_flag, c_flag in itertools.product((0, 1), repeat=3):
            name = f"prompt_parts_{conv}_u{u_flag}_r{r_flag}_c{c_flag}"
            case = by_name[name]
            cand = json.loads(case["body"])["billing_snapshot"]["candidates"][0]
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

    # 7. Tier boundaries around 100.
    assert by_name["tier_below_boundary"]["settle"]["usage"]["total_prompt_tokens"] == 99
    assert by_name["tier_at_boundary"]["settle"]["usage"]["total_prompt_tokens"] == 100
    assert by_name["tier_above_boundary"]["settle"]["usage"]["total_prompt_tokens"] == 101
    assert by_name["tier_above_boundary"]["settle"]["charge"] > by_name["tier_at_boundary"]["settle"]["charge"] * 1.5

    # 8. Column-mismatch refusal family: only the named column differs from payload.
    col_to_payload_key = {
        "workspace_id": "workspace_id",
        "key_hash": "key_hash",
        "reservation_id": "credit_reservation_id",
        "model_id": "model_id",
        "provider": "provider",
        "usage_type": "usage_type",
        "estimated_microdollars": "estimated_microdollars",
        "created_at": "created_at",
        "idempotency_fingerprint": "idempotency_fingerprint",
        "pricing_snapshot": "pricing_snapshot",
        "stage_d_boot_kid": "stage_d_boot_kid",
        "invocation_nonce": "invocation_nonce",
        "gateway_request_id": "gateway_request_id",
    }
    col_cases = (
        ("refuse_col_workspace_mismatch", "workspace_id"),
        ("refuse_col_key_hash_mismatch", "key_hash"),
        ("refuse_col_reservation_id_mismatch", "reservation_id"),
        ("refuse_col_model_id_mismatch", "model_id"),
        ("refuse_col_provider_mismatch", "provider"),
        ("refuse_col_usage_type_mismatch", "usage_type"),
        ("refuse_col_estimated_mismatch", "estimated_microdollars"),
        ("refuse_col_created_at_mismatch", "created_at"),
        ("refuse_col_created_at_sub_microsecond", "created_at"),
        ("refuse_col_idempotency_fingerprint_mismatch", "idempotency_fingerprint"),
        ("refuse_col_pricing_snapshot_mismatch", "pricing_snapshot"),
        ("refuse_col_stage_d_boot_kid_mismatch", "stage_d_boot_kid"),
        ("refuse_col_invocation_nonce_mismatch", "invocation_nonce"),
        ("refuse_col_gateway_request_id_mismatch", "gateway_request_id"),
    )
    for name, target_col in col_cases:
        row = by_name[name]["row"]
        payload = json.loads(row["payload"])
        mismatched = {
            col for col, pkey in col_to_payload_key.items() if row[col] != payload.get(pkey)
        }
        assert mismatched == {target_col}, (name, mismatched)

    # 9. Heartbeat missing-column refusal family: only the named column is None.
    hb_cols = (
        "started_at", "heartbeat_at", "heartbeat_hash", "selected_endpoint_id", "delivered_usage",
    )
    for missing_col in hb_cols:
        row = by_name[f"refuse_heartbeat_seq_positive_missing_{missing_col}"]["row"]
        assert row["heartbeat_seq"] > 0
        absent = {c for c in hb_cols if row[c] is None}
        assert absent == {missing_col}, (missing_col, absent)

    # 10. Ticket-vs-row refusal family: only the named field differs from ticket claims.
    ticket_row_map = {
        "workspace_id": "workspace_id",
        "key_hash": "key_id",
        "reservation_id": "reservation_id",
        "invocation_nonce": "invocation_nonce",
    }
    for name, target_field in (
        ("refuse_ticket_workspace_mismatch", "workspace_id"),
        ("refuse_ticket_key_hash_mismatch", "key_hash"),
        ("refuse_ticket_reservation_mismatch", "reservation_id"),
        ("refuse_row_reservation_missing", "reservation_id"),
        ("refuse_ticket_nonce_mismatch", "invocation_nonce"),
        ("refuse_row_nonce_missing", "invocation_nonce"),
    ):
        case = by_name[name]
        claims = _decode_ticket_claims(json.loads(case["body"])["settlement_ticket"])
        diffs = {
            rfield for rfield, cfield in ticket_row_map.items() if case["row"][rfield] != claims[cfield]
        }
        assert diffs == {target_field}, (name, diffs)

    # 11. Refusal isolation and boundary checks for endpoint/model/BYOK/settled cases.
    assert len(by_name["endpoint_at_128_chars"]["settle"]["endpoint"]) == 128
    assert by_name["refuse_endpoint_over_128_chars"]["settle"] is None
    long_ep_cand = json.loads(by_name["refuse_endpoint_over_128_chars"]["body"])["billing_snapshot"]["candidates"][0]
    assert len(long_ep_cand["endpoint_id"]) == 129
    assert len(long_ep_cand["model_id"]) <= 128
    assert by_name["refuse_model_over_128_chars"]["settle"] is None
    long_model_cand = json.loads(by_name["refuse_model_over_128_chars"]["body"])["billing_snapshot"]["candidates"][0]
    assert len(long_model_cand["endpoint_id"]) <= 128
    assert len(long_model_cand["model_id"]) == 129

    byok_payload = json.loads(by_name["refuse_candidate_endpoint_byok"]["row"]["payload"])
    assert len(byok_payload["candidate_endpoint_ids"]) == 2
    assert byok_payload["candidate_endpoint_ids"][0] == byok_payload["endpoint_id"]
    assert byok_payload["candidate_endpoint_ids"][1].endswith("/byok")

    split_case = by_name["refuse_model_not_in_candidates"]
    split_settle = split_case["settle"]
    split_payload = json.loads(split_case["row"]["payload"])
    assert split_settle["endpoint"] == f"{split_settle['model']}@{split_settle['provider']}/prepaid"
    assert split_settle["endpoint"] == split_payload["candidate_endpoint_ids"][0]
    assert split_settle["model"] != split_payload["candidate_model_ids"][0]

    settled_false = by_name["refuse_settled_cols_with_payload_settled_false"]["row"]
    assert settled_false["settled"] is True
    assert settled_false["finalization_outcome"] is not None
    assert settled_false["finalized_cost_microdollars"] is not None
    assert json.loads(settled_false["payload"])["settled"] is False

    # 12. End-of-life offset and format crossing family.
    for name, expected_eol in (
        ("end_of_life_offset_no_micros", "2026-10-14T16:00:00+02:00"),
        ("end_of_life_offset_with_micros", "2026-10-14T09:00:00.050000-05:00"),
        ("end_of_life_offset_plus_2359", "2026-10-15T13:59:00+23:59"),
        ("end_of_life_offset_minus_2359", "2026-10-13T14:01:00-23:59"),
        ("refuse_end_of_life_zero_micros", "2026-10-14T14:00:00.000000Z"),
        ("refuse_end_of_life_plus_zero", "2026-10-14T14:00:00+00:00"),
        ("refuse_end_of_life_lower_z", "2026-10-14T14:00:00z"),
        ("refuse_end_of_life_offset_plus_2400", "2026-10-15T14:00:00+24:00"),
        ("refuse_end_of_life_offset_minus_2400", "2026-10-13T14:00:00-24:00"),
    ):
        payload = json.loads(by_name[name]["row"]["payload"])
        assert payload["fastpath_end_of_life"] == expected_eol, name
    assert "fastpath_end_of_life" not in json.loads(by_name["refuse_end_of_life_absent"]["row"]["payload"])
