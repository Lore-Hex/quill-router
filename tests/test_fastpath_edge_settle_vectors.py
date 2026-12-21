"""Hold fastpath/testdata/edge_settles_v1.json to scripts/fastpath/edge_settle_vectors.py."""

from __future__ import annotations

import base64
import hashlib
import importlib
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
    assert routes == {"chat.completions", "responses", "decide"}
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
        assert case["expect"]["refusal"]["stage"]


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
    raw_bytes, _facts = vectors._signed_settle_request(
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
    raw_bytes, _facts = vectors._signed_settle_request(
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
