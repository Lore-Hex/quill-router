"""Tests for recorded real-handler answers of the async-v1 terminal corpus."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import logging
import time
import warnings
from collections import Counter
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.exceptions import HTTPException as StarletteHTTPException

from tests.settle_budget_clock import HandoffBudgetClock
from tests.terminal_corpus import async_v1, async_v1_answers, async_v1_refused
from tests.terminal_corpus._async_v1_test_helpers import (
    _cached_corpus,
    _fake_typed_store,
    _instrument_calls,
    _replay_counted_case,
    observe_count_point,
    seed_open_reservation_for_case,
)
from trusted_router import (
    async_settle_timing as timing,
)
from trusted_router import (
    main as app_main,
)
from trusted_router import (
    spend_windows,
    storage_gcp_async_settle,
    storage_gcp_authorize,
    storage_gcp_counter_dml,
    storage_gcp_generation_records,
    storage_gcp_io,
    storage_gcp_request_records,
)
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import (
    refill_followups,
    settle_followups,
    settle_outbox_apply,
    settle_outbox_drain,
    shape_counts,
)
from trusted_router.services.async_settle_memory import RETRY_SECONDS, MemoryHandoff
from trusted_router.storage import _STORE_PROXY, InMemoryStore, configure_store
from trusted_router.storage_gcp_async_settle import enqueue as real_enqueue
from trusted_router.storage_gcp_generations import SpannerGenerations
from trusted_router.storage_gcp_operational_analytics_outbox import (
    SpannerOperationalAnalyticsOutbox,
)


@pytest.fixture(scope="module")
def corpus() -> tuple[async_v1.AsyncV1Case, ...]:
    return _cached_corpus()[0]


def _collect(
    cases: Sequence[async_v1.AsyncV1Case] = (),
    refused: Sequence[async_v1.RefusedCase] = (),
    *, states: bool = False, faults: bool = False,
) -> list[dict[str, Any]]:
    return async_v1_answers.collect_answers(
        cases=cases, refused=refused, include_state_scenarios=states, include_storage_faults=faults,
    )


def _assert_match(
    path: Path,
    cases: Sequence[async_v1.AsyncV1Case] = (),
    refused: Sequence[async_v1.RefusedCase] = (),
    *, states: bool = False, faults: bool = False,
) -> dict[str, dict[str, Any]]:
    return async_v1_answers.assert_answers_match(
        cases=cases, refused=refused, path=path, include_state_scenarios=states, include_storage_faults=faults,
    )


def _expect_patched_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    patches: Sequence[tuple[Any, str, Any]],
    path: Path,
    *,
    cases: Sequence[async_v1.AsyncV1Case] = (),
    refused: Sequence[async_v1.RefusedCase] = (),
    states: bool = False,
    match: str | None = None,
) -> str:
    with monkeypatch.context() as mp:
        for owner, attr, val in patches:
            mp.setattr(owner, attr, val)
        with pytest.raises(AssertionError, match=match) as exc_info:
            _assert_match(path, cases=cases, refused=refused, states=states)
    return str(exc_info.value)


def test_recorded_answers_match_real_handler(
    corpus: tuple[async_v1.AsyncV1Case, ...],
) -> None:
    """Replay every emitted case, state scenario, and storage fault against the checked-in record."""
    refused = async_v1.generate_refused_cases()
    actual = async_v1_answers.assert_answers_match(corpus, refused)

    groups = Counter(rec["group"] for rec in actual.values())
    assert groups == {
        "counted": len(corpus),
        "refused": len(refused),
        "state": len(async_v1.REPLAY_STATE_OUTCOMES),
        "fault": len(async_v1.REPLAY_STORAGE_FAULTS),
    }
    assert set(async_v1_answers.NORMALIZED_FIELDS) == {
        "body",
        "memory_intent.settle_body",
        "outbox_row.settle_body",
        "enqueued_outbox_row.settle_body",
        "front_door_requests.full",
        "front_door_requests.money",
        "authorization.terminal_at",
        "reservation.terminal_at",
        "reservation.credit_updated_at",
        "reservation.workspace_updated_at",
        "generation.terminal_at",
    }

    raw_lines = async_v1_answers.ANSWERS_PATH.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == len(actual)
    expected_ids = sorted(actual)
    parsed_ids: list[str] = []
    for line in raw_lines:
        rec = json.loads(line)
        parsed_ids.append(rec["id"])
        assert list(rec)[:5] == ["id", "group", "status", "handoff", "booked_by"], rec["id"]
        assert rec["booked_by"] in {"request", "worker", "preexisting", "none"}, (rec["id"], rec["booked_by"])
        assert "tally_delta" not in rec, rec["id"]
        assert line == async_v1_answers._serialize_record(rec), rec["id"]
        assert isinstance(rec.get("body_raw_sha256"), str) and len(rec["body_raw_sha256"]) == 64, rec["id"]
        assert type(rec.get("content_length")) is int and rec["content_length"] > 0, rec["id"]
        has_body = "body" in rec
        has_hash = "body_sha256" in rec
        assert has_body != has_hash, rec["id"]
        if has_body:
            body_bytes = json.dumps(rec["body"], sort_keys=True, separators=(",", ":")).encode("utf-8")
            assert len(body_bytes) <= async_v1_answers.BODY_HASH_THRESHOLD, rec["id"]
    assert parsed_ids == expected_ids

    # Confirm the internal-surface refill and zero-charge sync settle witnesses are pinned.
    mem_refill = actual["word:surface:internal:memory"]
    assert mem_refill["status"] == 202 and mem_refill["handoff"] == "memory"
    assert mem_refill["memory_intent"]["auto_refill_workspace_id"] == async_v1.WORKSPACE_ID
    outbox_refill = actual["word:surface:internal:outbox"]
    assert outbox_refill["status"] == 202 and outbox_refill["handoff"] == "outbox"
    assert outbox_refill["outbox_row"]["auto_refill_workspace_id"] == async_v1.WORKSPACE_ID
    assert outbox_refill["outbox_row"]["auto_refill_status"] == "pending"
    zero_sync = actual["word:charge:0:sync"]
    assert zero_sync["status"] == 200 and zero_sync["handoff"] == "sync" and zero_sync["charge"] == 0
    assert zero_sync["authorization"]["settled"] is True
    assert zero_sync["reservation"]["settled"] is True and zero_sync["reservation"]["actual_micro"] == 0
    assert zero_sync["generation"]["total_cost_microdollars"] == 0
    assert len(zero_sync["activity_events"]) == 1 and len(zero_sync["benchmark_events"]) == 1
    assert "followups" not in zero_sync
    prov_sync = actual["word:provenance:sync"]
    assert prov_sync["status"] == 200 and prov_sync["handoff"] == "sync" and prov_sync["charge"] == 300_000
    assert prov_sync["authorization"]["app_id"] == "app-corpus"
    assert prov_sync["authorization"]["tags"] == {"env": "corpus"}
    assert prov_sync["authorization"]["created_at"] == "2026-10-05T23:59:16Z"
    assert prov_sync["generation"]["app_id"] == "app-corpus"
    assert prov_sync["generation"]["tags"] == {"env": "corpus"}
    assert prov_sync["generation"]["created_at"] == "2026-10-05T23:59:16Z"
    assert prov_sync["reservation"]["key_day_start"] == "2026-10-06T00:00:00Z"
    assert len(prov_sync["activity_events"]) == 1
    act_payload = prov_sync["activity_events"][0]["payload"]
    assert act_payload["app_id"] == "app-corpus"
    assert act_payload["tags"] == {"env": "corpus"}
    assert act_payload["created_at"] == "2026-10-05T23:59:16Z"
    refund_lost = actual["outbox_resolved_refund_after_settle_winner"]
    assert refund_lost["status"] == 200 and refund_lost["settlement_status"] == "settled"
    assert refund_lost["charge"] == 75 and refund_lost["reservation"]["actual_micro"] == 75
    assert refund_lost["authorization"]["finalized_cost_microdollars"] == 75
    assert refund_lost["outbox_row"]["intent_kind"] == "refund" and refund_lost["outbox_row"]["actual_cost_micro"] == 0
    refund_lost_view = refund_lost["body"]["data"]["trusted_router_settlement"]
    assert refund_lost_view["cost_microdollars"] == 75 and refund_lost_view["review_required"] is True
    settle_lost = actual["outbox_resolved_settle_after_refund_winner"]
    assert settle_lost["status"] == 200 and settle_lost["settlement_status"] == "refunded"
    assert settle_lost["charge"] == 0 and settle_lost["reservation"]["actual_micro"] == 0
    assert settle_lost["authorization"]["finalized_cost_microdollars"] == 0
    assert settle_lost["outbox_row"]["intent_kind"] == "settle" and settle_lost["outbox_row"]["actual_cost_micro"] == 75
    settle_lost_view = settle_lost["body"]["data"]["trusted_router_settlement"]
    assert settle_lost_view["cost_microdollars"] == 0 and "review_required" not in settle_lost_view
    price_conflict = actual["outbox_pending_conflict_on_price_disagreement"]
    assert price_conflict["status"] == 409
    assert price_conflict["body"]["error"]["message"] == "Async settlement amount mismatch"
    assert price_conflict["body"]["error"]["expected_cost_microdollars"] == 75
    assert price_conflict["body"]["error"]["claimed_cost_microdollars"] == 76
    assert price_conflict["outbox_row"]["status"] == "pending"
    assert price_conflict["outbox_row"]["actual_cost_micro"] == 75
    reseller_async = actual["word:reseller:excludes_cache:async"]
    assert reseller_async["status"] == 202 and reseller_async["charge"] == 85
    assert reseller_async["memory_intent"]["selected_endpoint_id"] == "anthropic/billing-v1@amazon-bedrock/prepaid"
    assert reseller_async["memory_intent"]["model_id"] == "anthropic/billing-v1"
    assert reseller_async["memory_intent"]["settle_body"]["actual_input_tokens"] == 100
    assert reseller_async["memory_intent"]["settle_body"]["cache_read_input_tokens"] == 20
    reseller_sync = actual["word:reseller:excludes_cache:sync"]
    assert reseller_sync["status"] == 200 and reseller_sync["charge"] == 85
    assert reseller_sync["generation"]["provider"] == "amazon-bedrock"
    assert reseller_sync["generation"]["model"] == "anthropic/billing-v1"
    assert reseller_sync["generation"]["tokens_prompt"] == 120
    assert reseller_sync["generation"]["cached_input_tokens"] == 20
    reseller_ctrl_async = actual["word:reseller:includes_cache_control:async"]
    assert reseller_ctrl_async["status"] == 202 and reseller_ctrl_async["charge"] == 85
    assert reseller_ctrl_async["memory_intent"]["selected_endpoint_id"] == "fixture-lab/billing-v1@amazon-bedrock/prepaid"
    assert reseller_ctrl_async["memory_intent"]["settle_body"]["actual_input_tokens"] == 120
    reseller_ctrl_sync = actual["word:reseller:includes_cache_control:sync"]
    assert reseller_ctrl_sync["status"] == 200 and reseller_ctrl_sync["charge"] == 85
    assert reseller_ctrl_sync["generation"]["provider"] == "amazon-bedrock"
    assert reseller_ctrl_sync["generation"]["model"] == "fixture-lab/billing-v1"
    assert reseller_ctrl_sync["generation"]["tokens_prompt"] == 120
    assert reseller_ctrl_sync["generation"]["cached_input_tokens"] == 20
    sync_refill_unattached = actual["counted_refused:sync:refill_unattached"]
    assert sync_refill_unattached["status"] == 503
    assert sync_refill_unattached["reservation"]["settled"] is False
    assert sync_refill_unattached["authorization"]["settled"] is False
    for oid in (
        "memory_pending_duplicate_ordinary_does_not_resolve_store",
        "memory_pending_duplicate_pilot_denied_does_not_resolve_store",
        "memory_pending_duplicate_disabled_does_not_resolve_store",
        "memory_pending_duplicate_exclusion_does_not_resolve_store",
        "memory_pending_duplicate_price_disagreement_does_not_resolve_store",
    ):
        mem_no_resolve = actual[oid]
        assert mem_no_resolve["status"] == 202 and mem_no_resolve["settlement_status"] == "pending"
        assert mem_no_resolve["authorization"]["settled"] is True
        assert mem_no_resolve["authorization"]["finalization_outcome"] == "refunded"
        assert mem_no_resolve["authorization"]["finalized_cost_microdollars"] == 0
        assert mem_no_resolve["reservation"]["settled"] is True and mem_no_resolve["reservation"]["actual_micro"] == 0
        mem_view = mem_no_resolve["body"]["data"]["trusted_router_settlement"]
        assert mem_view["settlement_status"] == "pending" and mem_view["cost_microdollars"] == 300_000
        assert len(mem_no_resolve["followups"]["refill"]) == 1 and len(mem_no_resolve["followups"]["settle"]) == 1
    done_sync = actual["outbox_sync_retry_resolved_done_intent"]
    assert done_sync["status"] == 200 and done_sync["settlement_status"] == "settled" and done_sync["charge"] == 75
    missing_res = actual["outbox_reservation_missing"]
    assert missing_res["status"] == 200 and missing_res["body"]["data"]["reason"] == "reservation_not_open"
    assert "reservation" not in missing_res and missing_res["authorization"]["settled"] is False
    deferred_ms = actual["memory_deferred_acquisition_milestone"]
    assert deferred_ms["status"] == 202 and deferred_ms["handoff"] == "memory"
    assert deferred_ms["followups"]["refill"] == [{"workspace_id": async_v1.WORKSPACE_ID, "authorization_id": async_v1.AUTH_ID}]
    assert deferred_ms["followups"]["settle"] == [{
        "key_hash": async_v1.KEY_ID, "workspace_id": async_v1.WORKSPACE_ID,
        "authorization_id": async_v1.AUTH_ID, "milestone": None,
    }]
    null_ws = actual["outbox_pending_duplicate_null_workspace"]
    assert null_ws["status"] == 202 and null_ws["handoff"] == "outbox"
    assert null_ws["outbox_row"]["workspace_id"] is None and null_ws["outbox_row"]["async_version"] == 1
    assert null_ws["followups"]["refill"] == [{"workspace_id": None, "authorization_id": async_v1.AUTH_ID}]
    assert null_ws["followups"]["settle"] == [{
        "key_hash": async_v1.KEY_ID, "workspace_id": async_v1.WORKSPACE_ID,
        "authorization_id": async_v1.AUTH_ID, "milestone": ["fixture-lab/billing-v1", "fixture-provider"],
    }]
    other_ws_tier1 = actual["memory_queued_cost_other_workspace_tier1"]
    assert other_ws_tier1["status"] == 202 and other_ws_tier1["handoff"] == "memory" and other_ws_tier1["charge"] == 300_000
    other_ws_cap = actual["memory_queue_amount_cap_exceeded_other_workspace"]
    assert other_ws_cap["status"] == 200 and other_ws_cap["body"]["data"]["reason"] == "handoff_queue_full"
    claimed_sync = actual["outbox_sync_retry_resolves_claimed_pending_intent"]
    assert claimed_sync["status"] == 200 and claimed_sync["handoff"] == "outbox" and claimed_sync["booked_by"] == "request" and claimed_sync["charge"] == 75
    assert claimed_sync["reservation"]["settled"] is True and claimed_sync["reservation"]["actual_micro"] == 75
    assert claimed_sync["outbox_row"]["status"] == "pending"
    assert claimed_sync["outbox_row"]["lease_owner"] == "drain"
    assert claimed_sync["outbox_row"]["leased_until"] == "2099-01-01T00:00:00Z"
    assert claimed_sync["outbox_row"]["attempts"] == 0
    assert isinstance(claimed_sync["outbox_row"]["settle_body"], dict)
    url_rec = actual["boundary:status_url:reserved_chars"]
    assert url_rec["status"] == 202 and url_rec["handoff"] == "memory"
    url_view = url_rec["body"]["data"]["trusted_router_settlement"]
    assert url_view["settlement_id"] == "a/b+c:d@e.settle"
    assert url_view["status_url"] == "/v1/settlements/a%2Fb%2Bc%3Ad%40e.settle"
    for eq_oid in (
        "outbox_conflict_equal_cost_different_payload",
        "outbox_pending_conflict_equal_cost_on_price_disagreement",
        "outbox_sync_conflict_equal_cost_different_payload",
    ):
        eq_rec = actual[eq_oid]
        assert eq_rec["status"] == 409 and eq_rec["handoff"] is None, (eq_oid, eq_rec)
        assert eq_rec["reservation"]["settled"] is False and eq_rec["authorization"]["settled"] is False, eq_oid
        assert eq_rec["outbox_row"]["status"] == "pending" and eq_rec["outbox_row"]["actual_cost_micro"] == 75, eq_oid
        assert eq_rec["outbox_row"]["settle_body"]["reasoning_tokens"] == 0, eq_oid
    for refill_id in (
        "outbox_sync_retry_internal_attaches_refill_pending",
        "outbox_sync_retry_internal_attaches_refill_done",
        "finish_attach_missing_refill_concurrent_race",
    ):
        ref_rec = actual[refill_id]
        assert ref_rec["status"] == 200 and ref_rec["settlement_status"] == "settled" and ref_rec["charge"] == 75, refill_id
        assert ref_rec["reservation"]["settled"] is True and ref_rec["reservation"]["actual_micro"] == 75, refill_id
        ob = ref_rec["outbox_row"]
        assert ob["status"] == "done" and ob["settle_body"] is None, (refill_id, ob)
        assert ob["auto_refill_workspace_id"] == async_v1.WORKSPACE_ID, (refill_id, ob)
        assert ob["auto_refill_status"] == "pending" and ob["auto_refill_attempts"] == 0, (refill_id, ob)
        assert ob["auto_refill_enqueued_at"] == "2026-10-06T00:00:01Z", (refill_id, ob)
        assert ob["auto_refill_updated_at"] == "2026-10-06T00:00:01Z", (refill_id, ob)
        assert ob["auto_refill_next_attempt_at"] == "2026-10-06T00:01:01Z", (refill_id, ob)
        assert ob["auto_refill_terminal_at"] is None and ob["auto_refill_lease_owner"] is None, (refill_id, ob)
    refund_sync = actual["outbox_sync_retry_resolves_pending_refund_intent"]
    assert refund_sync["status"] == 200 and refund_sync["settlement_status"] == "refunded" and refund_sync["charge"] == 0
    assert refund_sync["reservation"]["settled"] is True and refund_sync["reservation"]["actual_micro"] == 0
    assert refund_sync["outbox_row"]["intent_kind"] == "refund" and refund_sync["outbox_row"]["status"] == "done"
    assert refund_sync["outbox_row"]["settle_body"] is None
    assert "generation" not in refund_sync and "followups" not in refund_sync
    assert "activity_events" not in refund_sync and "benchmark_events" not in refund_sync
    sync_no_ob = actual["outbox_sync_retry_different_payload_without_outbox_row"]
    assert sync_no_ob["status"] == 200 and sync_no_ob["settlement_status"] == "settled" and sync_no_ob["charge"] == 75
    assert "outbox_row" not in sync_no_ob
    assert sync_no_ob["reservation"]["settled"] is True and sync_no_ob["reservation"]["actual_micro"] == 75
    assert sync_no_ob["authorization"]["settled"] is True and sync_no_ob["authorization"]["finalized_cost_microdollars"] == 75
    assert sync_no_ob["generation"]["total_cost_microdollars"] == 75 and sync_no_ob["generation"]["tokens_prompt"] == 100
    assert len(sync_no_ob["activity_events"]) == 1
    assert sync_no_ob["activity_events"][0]["payload"]["total_cost_microdollars"] == 75
    assert len(sync_no_ob["benchmark_events"]) == 1
    sync_ref_loses = actual["outbox_sync_refund_after_settle_winner"]
    assert sync_ref_loses["status"] == 200 and sync_ref_loses["settlement_status"] == "settled" and sync_ref_loses["charge"] == 75
    assert sync_ref_loses["body"]["data"]["trusted_router_settlement"]["review_required"] is True
    assert sync_ref_loses["outbox_row"]["intent_kind"] == "refund" and sync_ref_loses["outbox_row"]["status"] == "done"
    assert sync_ref_loses["outbox_row"]["settle_body"] is None and sync_ref_loses["outbox_row"]["last_error"] is None
    sync_set_loses = actual["outbox_sync_settle_after_refund_winner"]
    assert sync_set_loses["status"] == 200 and sync_set_loses["settlement_status"] == "refunded" and sync_set_loses["charge"] == 0
    assert "review_required" not in sync_set_loses["body"]["data"]["trusted_router_settlement"]
    assert sync_set_loses["outbox_row"]["intent_kind"] == "settle" and sync_set_loses["outbox_row"]["status"] == "dead"
    assert isinstance(sync_set_loses["outbox_row"]["settle_body"], dict)
    assert sync_set_loses["outbox_row"]["last_error"] == "already_released_free: settle charge was lost"
    dis_res = actual["outbox_resolved_duplicate_on_admission_disabled"]
    assert dis_res["status"] == 200 and dis_res["settlement_status"] == "refunded" and dis_res["charge"] == 0
    assert dis_res["body"]["data"]["trusted_router_settlement"]["cost_microdollars"] == 0
    assert dis_res["outbox_row"]["status"] == "pending" and dis_res["outbox_row"]["actual_cost_micro"] == 75
    assert "followups" not in dis_res
    for mem_dup_id, exp_charge in (
        ("memory_pending_duplicate_at_amount_cap", 1_000_000),
        ("memory_pending_duplicate_on_expired_head", 300_000),
    ):
        mdup = actual[mem_dup_id]
        assert mdup["status"] == 202 and mdup["handoff"] == "memory" and mdup["charge"] == exp_charge, mem_dup_id
        assert mdup["body"]["data"]["acceptance"]["status"] == "duplicate" and mdup["settlement_status"] == "pending", mem_dup_id
        assert len(mdup["followups"]["refill"]) == 1 and len(mdup["followups"]["settle"]) == 1, mem_dup_id
    sec_allow = actual["boundary:admission:region_secondary_serving_allowed"]
    assert sec_allow["status"] == 202 and sec_allow["handoff"] == "memory"
    sec_deny = actual["counted_refused:admission:region_secondary_serving_denied"]
    assert sec_deny["status"] == 200 and sec_deny["handoff"] is None
    assert sec_deny["body"]["data"]["acceptance"]["status"] == "sync_required"
    assert sec_deny["body"]["data"]["reason"] == "unsupported_cohort"
    fp_deny = actual["counted_refused:admission:fastpath_workspace_excluded"]
    assert fp_deny["status"] == 200 and fp_deny["handoff"] is None and fp_deny["booked_by"] == "none"
    assert fp_deny["body"]["data"]["acceptance"]["status"] == "sync_required"
    assert fp_deny["body"]["data"]["reason"] == "not_eligible"
    fp_allow = actual["boundary:admission:fastpath_overlap_allowed"]
    assert fp_allow["status"] == 202 and fp_allow["handoff"] == "memory" and fp_allow["booked_by"] == "none"
    assert fp_allow["charge"] == 75
    fp_all_deny = actual["counted_refused:admission:fastpath_all_reserved_excluded"]
    assert fp_all_deny["status"] == 200 and fp_all_deny["handoff"] is None and fp_all_deny["booked_by"] == "none"
    assert fp_all_deny["body"]["data"]["acceptance"]["status"] == "sync_required"
    assert fp_all_deny["body"]["data"]["reason"] == "not_eligible"
    assert "outbox_row" not in fp_all_deny
    fp_all_allow = actual["boundary:admission:fastpath_all_unreserved_allowed"]
    assert fp_all_allow["status"] == 202 and fp_all_allow["handoff"] == "outbox" and fp_all_allow["booked_by"] == "none"
    assert fp_all_allow["charge"] == 75 and fp_all_allow["outbox_row"]["actual_cost_micro"] == 75
    rec_fp = actual["boundary:admission:fastpath_all_pilot_with_exclude_allowed"]
    assert rec_fp["status"] == 202 and rec_fp["handoff"] == "outbox" and rec_fp["charge"] == 75
    cw_only = actual["word:candidates:s:excludes_cache:cache_creation_only"]
    assert cw_only["status"] == 200 and cw_only["generation"]["tokens_prompt"] == 120
    both_deny = actual["counted_refused:admission:region_and_pilot_both_denied"]
    assert both_deny["status"] == 200 and both_deny["body"]["data"]["reason"] == "unsupported_cohort"
    unh_full = actual["memory_queue_unhealthy_and_full"]
    assert unh_full["status"] == 200 and unh_full["body"]["data"]["reason"] == "handoff_unhealthy"
    null_ws_int = actual["outbox_sync_retry_internal_null_workspace_skips_refill"]
    assert null_ws_int["status"] == 200 and null_ws_int["outbox_row"]["auto_refill_workspace_id"] is None
    assert {"unplaced_authorization_id": async_v1.AUTH_ID} in null_ws_int["followups"]["refill"]
    sync_ref_no_ob = actual["outbox_sync_settle_after_sync_refund_without_outbox_row"]
    assert sync_ref_no_ob["status"] == 200 and sync_ref_no_ob["settlement_status"] == "refunded"
    assert "followups" not in sync_ref_no_ob and "outbox_row" not in sync_ref_no_ob
    zero_set = actual["outbox_sync_zero_cost_settle_after_refund_winner"]
    assert zero_set["status"] == 200 and zero_set["settlement_status"] == "refunded"
    assert zero_set["outbox_row"]["status"] == "done" and zero_set["outbox_row"]["settle_body"] is None
    assert len(zero_set["activity_events"]) == 1 and len(zero_set["benchmark_events"]) == 1
    mem_then_sync = actual["memory_pending_then_sync_on_same_runtime"]
    assert mem_then_sync["status"] == 200 and mem_then_sync["handoff"] == "sync" and mem_then_sync["booked_by"] == "request"
    assert mem_then_sync["charge"] == 300_000 and mem_then_sync["reservation"]["settled"] is True
    assert mem_then_sync["memory_intent"]["actual_cost_micro"] == 300_000
    assert actual["outbox_reservation_unsettled_authorization_mismatch"]["status"] == 401


def test_deferred_storage_faults_hit_intended_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify every deferred storage fault triggers its exact unavailable reason or race outcome."""
    expected_unavailable_reasons: dict[str, str | None] = {
        "outbox_reservation_unreadable": "reservation_unreadable",
        "outbox_reservation_inconsistent_unsettled": "reservation_unsettled",
        "outbox_reservation_not_open_duplicate_race": None,
        "outbox_reservation_not_open_worker_settled": None,
        "outbox_already_exists_duplicate_race": None,
        "outbox_already_exists_conflict_race": None,
        "outbox_already_exists_unresolved": "duplicate_unresolved",
        "outbox_enqueue_uncertain_commit": "enqueue_unconfirmed",
        "outbox_enqueue_uncertain_commit_retry_succeeds": None,
        "outbox_enqueue_uncertain_commit_lost_reply": None,
        "outbox_enqueue_uncertain_commit_worker_settled": None,
        "outbox_enqueue_commit_elapsed_499ms": None,
        "outbox_enqueue_commit_elapsed_500ms": "enqueue_unconfirmed",
        "outbox_enqueue_commit_elapsed_501ms": "enqueue_unconfirmed",
        "outbox_enqueue_uncertain_commit_deadline_competing_conflict": None,
        "outbox_enqueue_uncertain_commit_deadline_during_auth_read": "enqueue_unconfirmed",
        "finish_attach_missing_refill_failed": "refill_unattached",
        "finish_attach_missing_refill_concurrent_race": None,
        "finish_done_row_unreadable": "done_row_unreadable",
        "finish_post_apply_conflicting_readback": None,
        "finish_pre_apply_legacy_async_version_readback": None,
        "lookup_interleave_sync_after_1_abandoned": None,
        "lookup_interleave_sync_pending_to_done_between_reads": None,
        "lookup_interleave_sync_pending_to_done_after_pre_apply_readback": None,
        "lookup_interleave_sync_pending_to_done_after_pre_apply_readback_repair_failed": None,
        "lookup_interleave_sync_refund_worker_apply_claimed": None,
        "lookup_interleave_sync_after_3_matching_late_claim": None,
        "lookup_interleave_sync_after_3_competing_equal_cost_worker_settled": None,
        "lookup_interleave_sync_after_3_matching_worker_settled": None,
        **{spec.fault_id: None for spec in async_v1_refused.LOOKUP_INTERLEAVING_SPECS},
        "finish_apply_unconfirmed_or_front_door_failed": "finish_unconfirmed",
        "finish_pending_row_missing_reservation_marks_dead": "finish_unconfirmed",
        "finish_get_authorization_unavailable": "transient_store_error",
        "finish_pending_row_missing_authorization_marks_dead": "finish_unconfirmed",
        "finish_pending_row_damaged_settle_body_marks_dead": "finish_unconfirmed",
        "finish_typed_billing_store_none": "finish_unconfirmed",
        "finish_pending_row_credit_release_shortfall_errors": "finish_unconfirmed",
        "finish_pending_row_credit_release_shortfall_exhausts_retries": "finish_unconfirmed",
        "finish_credit_overrun_marks_debt": None,
        "finish_credit_overrun_debt_read_unavailable": "finish_unconfirmed",
        "finish_credit_overrun_two_shard_covers_from_donor": None,
        "finish_credit_overrun_three_shard_unequal_holds": None,
        "finish_credit_overrun_three_shard_exact_zero_sum": None,
        "finish_credit_refund_multi_shard_partial_repay": None,
        "finish_credit_under_hold_multi_shard_stays_in_debt": None,
        "finish_credit_under_hold_multi_shard_exact_repay_payment_read_unavailable": None,
        "finish_credit_under_hold_payment_claim_after_dispute_won_restore": None,
        "finish_credit_under_hold_multi_shard_exits_debt_and_absorbs_claims": None,
        "finish_credit_under_hold_multi_shard_exits_debt_partial_claims": None,
        "finish_credit_under_hold_clears_debt": None,
        "finish_credit_under_hold_payment_claim_recovery": None,
        "finish_credit_under_hold_payment_claim_partial_recovery": None,
        "finish_credit_under_hold_payment_claim_recovery_keeps_abuse_pause": None,
        "finish_credit_under_hold_payment_claim_recovery_abuse_during_lookup": None,
        "finish_credit_independent_checkout_topup_during_lookup": None,
        "finish_credit_independent_operator_grant_during_lookup": None,
        "finish_credit_under_hold_payment_claim_recovery_keeps_doc_pause": None,
        "finish_credit_under_hold_payment_claim_recovery_prior_clock_ahead": None,
        "finish_sync_decide_zero_credit_hold_positive_charge": None,
        "finish_ordinary_reaper_snapshot_during_lookup": None,
        "finish_ordinary_reaper_snapshot_cache_and_reasoning": None,
        "finish_ordinary_reaper_snapshot_fallback_model_cache_convention": None,
        "finish_ordinary_reaper_unheartbeated_during_lookup": None,
        "finish_ordinary_reaper_unheartbeated_leased_during_lookup": None,
        "finish_ordinary_reaper_unheartbeated_leased_credit_release_unavailable": None,
        "finish_ordinary_reaper_started_before_request": None,
        "finish_ordinary_reaper_retry_reuses_generation": None,
        "finish_ordinary_reaper_heartbeated_leased_skips_reap": None,
        "finish_ordinary_reaper_outbox_guarded_after_stale_scan": None,
        "finish_sync_settle_preserves_gateway_request_id": None,
        "finish_sync_refund_sequential_with_pending_settle_sibling": None,
        "finish_sync_settle_overrun_with_pending_refund_sibling": None,
        "finish_sync_settle_overrun_with_pending_refund_sibling_debt_read_unavailable": None,
        "finish_sync_settle_overrun_exact_zero_headroom_debt_read_unavailable": None,
        "finish_credit_overrun_already_marked_debt_read_unavailable": None,
        "finish_credit_refund_unmarked_debt_read_and_debit_unavailable": None,
        "finish_sync_settle_speculative_zero_key_hold_current_windows_sequential_unavailable": None,
        "finish_leased_settle_missing_shard_falls_back_to_shard_zero": None,
        "finish_ordinary_settle_skip_key_limit_missing_shard": None,
        "finish_ordinary_settle_skip_key_limit_missing_shard_payment_read_unavailable": None,
        "finish_ordinary_refund_skip_key_limit_missing_shard": None,
        "finish_ordinary_refund_skip_key_limit_missing_shard_exists_read_unavailable": "finish_unconfirmed",
        "finish_worker_books_across_midnight_during_lookup": None,
        "finish_sibling_retention_armed_by_earlier_clock_second_committer": None,
        "finish_paid_settle_preserves_later_midnight_key_window": None,
        "finish_retry_first_completed_sibling_preserves_retention": None,
        "finish_sync_settle_after_sync_refund_no_row_sibling_lookup_unavailable": None,
        "finish_sync_settle_after_sync_settle_no_row_park_unavailable": None,
        "finish_post_booking_mark_unavailable": "transient_store_error",
        "finish_post_booking_readback_unavailable": "transient_store_error",
        "finish_post_booking_activity_pending": None,
        "finish_post_booking_activity_repair_succeeds": None,
        "finish_read_typed_reservation_unavailable": None,
        "finish_zero_cost_settle_after_refund_activity_repair_unavailable": None,
        "finish_zero_cost_settle_after_refund_sibling_lookup_unavailable": None,
        "finish_typed_finalize_unavailable": "finish_unconfirmed",
        "finish_typed_finalize_unavailable_second_retry": "finish_unconfirmed",
        "finish_activity_repair_at_6h_boundary": None,
        "finish_activity_repair_past_6h_expired": None,
        "finish_activity_repair_typed_outage_preserves_since_to_expiry": None,
        "finish_activity_repair_succeeds_resolves_pending": None,
        "finish_activity_repair_future_since_clamped": None,
        "finish_leased_undecided_at_60s_parks": "finish_unconfirmed",
        "finish_leased_undecided_at_3h_boundary": "finish_unconfirmed",
        "finish_leased_undecided_past_3h_errors": "finish_unconfirmed",
        "finish_leased_settle_after_zero_settled_marks_done": None,
        "finish_leased_refund_after_zero_settled_marks_done": None,
        "finish_leased_refund_won_finalizes": None,
        "finish_leased_refund_won_preserves_prior_day_windows": None,
        "finish_leased_settle_won_refund_parks": "finish_unconfirmed",
        "finish_leased_refund_closed_settled_parks": "finish_unconfirmed",
        "finish_leased_settle_closed_refund_finalizes": None,
        "finish_leased_frontdoor_failed_parks_pending_row": "finish_unconfirmed",
        "finish_leased_frontdoor_recorded_parks_pending_row": "lease_recorded",
        "finish_leased_frontdoor_recorded_past_3h_errors": "finish_unconfirmed",
        "finish_leased_frontdoor_recorded_no_outbox_row": "lease_recorded",
        "finish_leased_typed_finalize_unavailable": "finish_unconfirmed",
        "finish_leased_paid_settle_finalizes": None,
        "finish_leased_paid_settle_sharded_finalizes": None,
        "finish_leased_paid_settle_cache_refresh_uses_booking_shard": None,
        "finish_leased_settle_closed_different_charge_finalizes": None,
        "finish_leased_settle_won_different_charge_finalizes": None,
        "finish_leased_settle_closed_released_finalizes": None,
        "finish_leased_settle_closed_pending_unknown_cost_parks": "finish_unconfirmed",
        "finish_leased_settle_closed_reaped_snapshot_no_snapshot_finalizes": None,
        "finish_leased_stream_closed_reaped_snapshot_finalizes": None,
        "finish_leased_reaped_snapshot_retry": None,
        "finish_leased_reaped_snapshot_retry_sibling_lookup_unavailable": None,
        "handler_deadline_near_limit": None,
        "handler_deadline_exceeded": "deadline_exceeded",
        "handler_deadline_exceeded_during_followups": "deadline_exceeded",
        "handler_transient_store_error": "transient_store_error",
        "outbox_admission_refresh_health_expires_during_read": None,
        "outbox_admission_health_refresh_at_1s_boundary_unhealthy": None,
        "outbox_admission_refresh_workspace_expires_during_health_read": None,
        "outbox_admission_health_refresh_subsecond_suppressed_after_failure": None,
        "outbox_admission_health_refresh_at_0s_suppressed": None,
        "outbox_admission_health_refresh_clock_zero_accepted": None,
        "outbox_admission_negative_pending_rejected": None,
        "outbox_admission_bool_tier_rejected": None,
        "outbox_admission_bool_pending_rejected": None,
        **{fid: None for fid, _site, _detail in async_v1_refused.INVALID_HEALTH_REFRESH_SPECS},
        "outbox_admission_health_refresh_exact_4096_bytes_accepted": None,
        "outbox_admission_cache_full_entry_missing": None,
        "outbox_admission_workspace_read_unavailable": None,
        "outbox_admission_health_refresh_incomplete_record": None,
        "outbox_admission_health_refresh_clock_advances_during_read": None,
        "memory_admission_cached_only_skips_health_read": None,
        "outbox_admission_cache_full_prunes_stale_entry": None,
        "outbox_admission_full_cache_refresh_keeps_peer_demand": None,
        "outbox_admission_stale_workspace_refreshes_at_5s": None,
        "outbox_admission_ignores_installed_memory_queue": None,
        "outbox_admission_lock_contended": None,
    }
    assert set(expected_unavailable_reasons) == {f.fault_id for f in async_v1_refused.REPLAY_STORAGE_FAULTS}

    for fault in async_v1_refused.REPLAY_STORAGE_FAULTS:
        with (
            _instrument_calls(monkeypatch, handler, "unavailable") as unavail_calls,
            _instrument_calls(monkeypatch, handler, "SettleFrontDoorFailed") as fd_failed_calls,
            _instrument_calls(monkeypatch, timing, "measure") as measure_calls,
        ):
            rec = async_v1_answers.record_storage_fault(fault.fault_id)
        if fault.fault_id in ("finish_leased_frontdoor_failed_parks_pending_row", "finish_leased_undecided_at_60s_parks"):
            assert len(fd_failed_calls) == 1, (fault.fault_id, fd_failed_calls)
        else:
            assert fd_failed_calls == [], (fault.fault_id, fd_failed_calls)
        expected_reason = expected_unavailable_reasons[fault.fault_id]
        assert len(rec["count_calls"]) == 1, fault.fault_id
        if expected_reason is None:
            assert unavail_calls == [], fault.fault_id
            assert rec["status"] in (200, 202, 409), (fault.fault_id, rec["status"])
            assert rec.get("headers", []) == [], fault.fault_id
        else:
            expected_calls = 8 if fault.fault_id == "finish_pending_row_credit_release_shortfall_exhausts_retries" else 1
            assert [c.args[0] for c in unavail_calls] == [expected_reason] * expected_calls, (fault.fault_id, unavail_calls)
            assert rec["status"] == 503, (fault.fault_id, rec["status"])
            assert rec["content_type"] == "application/json", fault.fault_id
            assert rec["headers"] == [["retry-after", "1"]], fault.fault_id
        if fault.fault_id == "finish_attach_missing_refill_concurrent_race":
            assert rec["status"] == 200 and rec["settlement_status"] == "settled" and rec["charge"] == 75
            ob = rec["outbox_row"]
            assert ob["auto_refill_workspace_id"] == async_v1.WORKSPACE_ID
            assert ob["auto_refill_status"] == "pending"
            assert ob["auto_refill_enqueued_at"] == "2026-10-06T00:00:01Z"
            assert ob["auto_refill_updated_at"] == "2026-10-06T00:00:01Z"
            assert ob["auto_refill_next_attempt_at"] == "2026-10-06T00:01:01Z"
        if fault.fault_id == "lookup_interleave_sync_pending_to_done_between_reads":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "worker" and rec["settlement_status"] == "settled" and rec["charge"] == 75
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
            assert len(rec["activity_events"]) == 1 and len(rec["benchmark_events"]) == 1
            assert len(rec["followups"]["refill"]) == 1 and len(rec["followups"]["settle"]) == 1
        if fault.fault_id == "lookup_interleave_sync_pending_to_done_after_pre_apply_readback":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "worker" and rec["settlement_status"] == "settled" and rec["charge"] == 75
            assert rec["reservation"]["settled"] is True and rec["reservation"]["actual_micro"] == 75
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
            assert rec["outbox_row"]["attempts"] == 1
            assert len(rec["activity_events"]) == 2
            assert len(rec["followups"]["refill"]) == 2 and len(rec["followups"]["settle"]) == 1
        if fault.fault_id == "lookup_interleave_sync_pending_to_done_after_pre_apply_readback_repair_failed":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "worker" and rec["settlement_status"] == "settled" and rec["charge"] == 75
            assert rec["reservation"]["settled"] is True and rec["reservation"]["actual_micro"] == 75
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
            assert rec["outbox_row"]["attempts"] == 1
            assert len(rec["activity_events"]) == 1
            assert len(rec["followups"]["refill"]) == 2 and len(rec["followups"]["settle"]) == 1
        if fault.fault_id == "lookup_interleave_sync_refund_worker_apply_claimed":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "worker"
            assert rec["settlement_status"] == "refunded" and rec["charge"] == 0
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["attempts"] == 1
        if fault.fault_id == "lookup_interleave_sync_after_3_matching_late_claim":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "request" and rec["settlement_status"] == "settled" and rec["charge"] == 75
            assert rec["reservation"]["settled"] is True and rec["reservation"]["actual_micro"] == 75
            assert rec["outbox_row"]["status"] == "pending"
            assert rec["outbox_row"]["lease_owner"] == "drain"
            assert rec["outbox_row"]["leased_until"] == "2099-01-01T00:00:00Z"
            assert isinstance(rec["outbox_row"]["settle_body"], dict)
        if fault.fault_id == "lookup_interleave_sync_after_3_competing_equal_cost_worker_settled":
            assert rec["status"] == 409 and rec["handoff"] is None and rec["booked_by"] == "worker"
            assert rec["reservation"]["settled"] is True and rec["reservation"]["actual_micro"] == 75
            assert rec["authorization"]["settled"] is True and rec["authorization"]["finalized_cost_microdollars"] == 75
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["actual_cost_micro"] == 75
            assert rec["outbox_row"]["settle_body"] is None
            assert rec["generation"]["total_cost_microdollars"] == 75 and rec["generation"]["reasoning_tokens"] == 1
            assert len(rec["activity_events"]) == 1
            assert rec["activity_events"][0]["payload"]["reasoning_tokens"] == 1
            assert len(rec["benchmark_events"]) == 1
            assert "followups" not in rec
        if fault.fault_id == "finish_pending_row_missing_reservation_marks_dead":
            assert rec["status"] == 503 and rec["outbox_row"]["status"] == "dead"
            assert rec["outbox_row"]["last_error"] == "reservation_missing"
            assert rec["outbox_row"]["settle_body"] is not None
        if fault.fault_id == "finish_pending_row_damaged_settle_body_marks_dead":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert rec["authorization"]["settled"] is False and rec["reservation"]["settled"] is False
            ob = rec["outbox_row"]
            assert ob["status"] == "dead" and ob["attempts"] == 1
            assert ob["last_error"] == "invalid_row" and ob["next_attempt_at"] is None
            assert isinstance(ob["settle_body"], dict) and "authorization_id" not in ob["settle_body"]
        if fault.fault_id == "finish_pending_row_credit_release_shortfall_errors":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert rec["authorization"]["settled"] is False and rec["authorization"].get("finalized_cost_microdollars") is None
            res = rec["reservation"]
            assert res["settled"] is False and res["actual_micro"] is None
            assert res["credit_reserved_micro"] == 75 and res["credit_reserved"] == 0 and res["credit_total_usage"] == 0
            assert res["key_reserved"] == 75 and res["key_usage"] == 0
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 1
            assert ob["last_error"] == "apply_frozen_settle error"
            assert ob["next_attempt_at"] == "2026-10-06T00:00:02Z"
            assert isinstance(ob["settle_body"], dict)
            assert "generation" not in rec and "activity_events" not in rec and "benchmark_events" not in rec
            assert "followups" not in rec
        if fault.fault_id == "finish_pending_row_credit_release_shortfall_exhausts_retries":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert rec["authorization"]["settled"] is False and rec["reservation"]["settled"] is False
            ob = rec["outbox_row"]
            assert ob["status"] == "dead" and ob["attempts"] == 8
            assert ob["last_error"] == "apply_frozen_settle error" and ob["next_attempt_at"] is None
            assert ob["updated_at"] == "2026-10-06T00:02:08Z"
            assert isinstance(ob["settle_body"], dict)
            assert "generation" not in rec and "followups" not in rec
        if fault.fault_id == "finish_credit_overrun_marks_debt":
            assert rec["status"] == 200 and rec["handoff"] == "sync" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            res = rec["reservation"]
            assert res["credit_total_credits"] == 74 and res["credit_total_usage"] == 75
            assert res["credit_reserved"] == 0 and res["credit_in_debt"] is True
            assert res["credit_updated_at_set"] is True
        if fault.fault_id == "finish_credit_overrun_debt_read_unavailable":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert rec["authorization"]["settled"] is False and rec["reservation"]["settled"] is False
            res = rec["reservation"]
            assert res["credit_total_credits"] == 74 and res["credit_total_usage"] == 0
            assert res["credit_reserved"] == 74 and res["credit_in_debt"] is False
            assert res["credit_updated_at_set"] is False
            assert "generation" not in rec and "followups" not in rec
        if fault.fault_id == "finish_credit_overrun_two_shard_covers_from_donor":
            assert rec["status"] == 200 and rec["handoff"] == "sync" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            res = rec["reservation"]
            assert res["credit_shard"] == 0
            assert res["credit_total_credits"] == 75 and res["credit_total_usage"] == 75
            assert res["credit_reserved"] == 0 and res["credit_in_debt"] is False
            assert res["credit_updated_at_set"] is True
            assert res["credit_shards"] == [
                {"shard": 0, "total_credits": 75, "total_usage": 75, "reserved": 0, "in_debt": False, "updated_at_set": True},
                {"shard": 1, "total_credits": 73, "total_usage": 0, "reserved": 0, "in_debt": False, "updated_at_set": True},
            ]
        if fault.fault_id == "finish_credit_overrun_three_shard_unequal_holds":
            assert rec["status"] == 200 and rec["handoff"] == "sync" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            res = rec["reservation"]
            assert res["credit_shard"] == 1 and res["credit_reserved_micro"] == 74
            assert res["key_shard"] == 2 and res["key_reserved_micro"] == 75
            assert res["credit_total_credits"] == 75 and res["credit_total_usage"] == 75
            assert res["credit_reserved"] == 0 and res["credit_in_debt"] is False
            assert res["credit_updated_at_set"] is True
            assert res["key_usage"] == 75 and res["key_reserved"] == 0
            assert res["credit_shards"] == [
                {"shard": 0, "total_credits": 73, "total_usage": 0, "reserved": 0, "in_debt": False, "updated_at_set": True},
                {"shard": 1, "total_credits": 75, "total_usage": 75, "reserved": 0, "in_debt": False, "updated_at_set": True},
            ]
        if fault.fault_id == "finish_credit_under_hold_clears_debt":
            assert rec["status"] == 200 and rec["handoff"] == "sync" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            res = rec["reservation"]
            assert res["credit_total_credits"] == 76 and res["credit_total_usage"] == 76
            assert res["credit_reserved"] == 0 and res["credit_in_debt"] is False
            assert res["credit_updated_at_set"] is True
        if fault.fault_id in (
            "finish_credit_under_hold_payment_claim_recovery",
            "finish_credit_under_hold_payment_claim_recovery_prior_clock_ahead",
        ):
            assert rec["status"] == 200 and rec["handoff"] == "sync" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            res = rec["reservation"]
            assert res["credit_total_credits"] == 75 and res["credit_total_usage"] == 75
            assert res["credit_reserved"] == 0 and res["credit_in_debt"] is False
            assert res["credit_updated_at_set"] is True
            assert res["payment_claims"] == [
                {
                    "event_id": "evt_payment_corpus_v1",
                    "recovery_target": 1,
                    "recovered_micro": 1,
                    "unrecovered_micro": 0,
                    "debit_status": "debited",
                },
            ]
            assert res["billing_pause_causes"] == [] and res["pause_epoch"] == 2
            assert res["workspace_billing_paused"] is False
            assert res["workspace_updated_at_set"] is True
            assert res["workspace_billing_pause_causes"] == []
            assert res["workspace_billing_pause_reason"] == ""
        if fault.fault_id in (
            "finish_credit_under_hold_payment_claim_partial_recovery",
            "finish_credit_under_hold_payment_claim_recovery_keeps_abuse_pause",
            "finish_credit_under_hold_payment_claim_recovery_abuse_during_lookup",
            "finish_credit_under_hold_payment_claim_recovery_keeps_doc_pause",
        ):
            assert rec["status"] == 200 and rec["handoff"] == "sync" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            res = rec["reservation"]
            assert res["credit_total_credits"] == 75 and res["credit_total_usage"] == 75 and res["credit_reserved"] == 0
            assert res["workspace_billing_paused"] is True
            assert res["workspace_updated_at_set"] is True
            if fault.fault_id.endswith("partial_recovery"):
                assert res["payment_claims"][0]["unrecovered_micro"] == 1
                assert res["payment_claims"][0]["debit_status"] == "partial"
                assert res["billing_pause_causes"] == ["principal_recovery"] and res["pause_epoch"] == 1
                assert res["workspace_billing_pause_causes"] == ["principal_recovery"]
            elif fault.fault_id.endswith(("keeps_abuse_pause", "abuse_during_lookup")):
                assert res["payment_claims"][0]["unrecovered_micro"] == 0
                assert res["billing_pause_causes"] == ["abuse"] and res["pause_epoch"] == 3
                assert res["workspace_billing_pause_causes"] == ["abuse"]
            else:
                assert res["payment_claims"][0]["unrecovered_micro"] == 0
                assert res["billing_pause_causes"] == [] and res["pause_epoch"] == 2
                assert res["workspace_billing_pause_causes"] == ["migration"]
        if fault.fault_id == "finish_sync_decide_zero_credit_hold_positive_charge":
            assert rec["status"] == 200 and rec["booked_by"] == "request" and rec["charge"] == 2
            res = rec["reservation"]
            assert res["credit_reserved_micro"] == 0 and res["key_reserved_micro"] == 0
            assert res["actual_micro"] == 2 and res["key_usage"] == 2 and res["credit_total_usage"] == 0
        if fault.fault_id in (
            "finish_ordinary_reaper_snapshot_during_lookup",
            "finish_ordinary_reaper_started_before_request",
        ):
            assert rec["status"] == 200 and rec["booked_by"] == "worker" and rec["charge"] == 70
            assert rec["authorization"]["finalization_outcome"] == "reaped_snapshot"
            assert rec["authorization"]["finalized_cost_microdollars"] == 70
            assert rec["reservation"]["actual_micro"] == 70 and rec["reservation"]["credit_total_usage"] == 70
            assert rec["generation"]["tokens_prompt"] == 100 and rec["generation"]["tokens_completion"] == 40
            assert rec["generation"]["total_cost_microdollars"] == 70
            assert "outbox_row" not in rec
        if fault.fault_id in (
            "finish_ordinary_reaper_unheartbeated_during_lookup",
            "finish_ordinary_reaper_unheartbeated_leased_during_lookup",
            "finish_ordinary_reaper_unheartbeated_leased_credit_release_unavailable",
        ):
            assert rec["status"] == 200 and rec["booked_by"] == "worker" and rec["charge"] == 0
            assert rec["authorization"]["finalization_outcome"] == "refunded"
            assert rec["authorization"]["finalized_cost_microdollars"] == 0
            assert rec["reservation"]["actual_micro"] == 0 and rec["reservation"]["credit_total_usage"] == 0
            assert rec["reservation"]["key_day_start"] == "2026-10-06T00:00:00Z"
            assert rec["reservation"]["key_week_start"] == "2026-10-05T00:00:00Z"
            assert rec["reservation"]["key_month_start"] == "2026-10-01T00:00:00Z"
            assert "generation" not in rec and "outbox_row" not in rec
        if fault.fault_id == "finish_ordinary_reaper_retry_reuses_generation":
            assert rec["status"] == 200 and rec["booked_by"] == "preexisting" and rec["charge"] == 70
            assert rec["generation"]["terminal_at_set"] is True
        if fault.fault_id == "finish_worker_books_across_midnight_during_lookup":
            assert rec["status"] == 200 and rec["booked_by"] == "worker" and rec["charge"] == 75
            assert rec["reservation"]["key_day_start"] == "2026-10-06T00:00:00Z"
            assert rec["reservation"]["key_usage"] == 75
        if fault.fault_id == "finish_sibling_retention_armed_by_earlier_clock_second_committer":
            assert rec["status"] == 200 and rec["booked_by"] == "worker" and rec["charge"] == 75
            assert rec["outbox_row"]["terminal_at"] == "2026-10-06T00:01:01Z"
            assert rec["authorization"]["terminal_at_set"] is True and rec["reservation"]["terminal_at_set"] is True
        if fault.fault_id == "finish_credit_overrun_three_shard_exact_zero_sum":
            assert rec["status"] == 200 and rec["charge"] == 75 and rec["reservation"]["credit_in_debt"] is False
            assert rec["reservation"]["key_day_usage"] == rec["reservation"]["key_usage"]
        if fault.fault_id == "finish_credit_refund_multi_shard_partial_repay":
            assert rec["status"] == 200 and rec["charge"] == 0 and rec["reservation"]["credit_in_debt"] is True
            assert [s["total_credits"] - s["total_usage"] - s["reserved"] for s in rec["reservation"]["credit_shards"]] == [0, -15]
        if fault.fault_id == "finish_credit_under_hold_multi_shard_stays_in_debt":
            assert rec["status"] == 200 and rec["charge"] == 75 and rec["reservation"]["credit_in_debt"] is True
            assert [s["total_credits"] - s["total_usage"] - s["reserved"] for s in rec["reservation"]["credit_shards"]] == [-25, 0]
        if fault.fault_id == "finish_credit_under_hold_multi_shard_exact_repay_payment_read_unavailable":
            assert rec["status"] == 200 and rec["charge"] == 75 and rec["reservation"]["credit_in_debt"] is False
            assert [s["total_credits"] - s["total_usage"] - s["reserved"] for s in rec["reservation"]["credit_shards"]] == [0, 0, 0]
        if fault.fault_id == "finish_credit_under_hold_payment_claim_after_dispute_won_restore":
            assert rec["status"] == 200 and rec["charge"] == 75
            assert [c["unrecovered_micro"] for c in rec["reservation"]["payment_claims"] if c["event_id"] == "evt_pay_dw_1"] == [4]
        if fault.fault_id == "finish_credit_under_hold_multi_shard_exits_debt_and_absorbs_claims":
            assert rec["status"] == 200 and rec["charge"] == 75 and rec["reservation"]["credit_in_debt"] is False
            assert [s["total_credits"] - s["total_usage"] - s["reserved"] for s in rec["reservation"]["credit_shards"]] == [0, 0, 3]
            assert rec["reservation"]["billing_pause_causes"] == [] and rec["reservation"]["workspace_billing_paused"] is False
        if fault.fault_id == "finish_credit_under_hold_multi_shard_exits_debt_partial_claims":
            assert rec["status"] == 200 and rec["charge"] == 75 and rec["reservation"]["credit_in_debt"] is False
            assert [c["unrecovered_micro"] for c in rec["reservation"]["payment_claims"]] == [0, 3, 7]
            assert rec["reservation"]["billing_pause_causes"] == ["principal_recovery"]
        if fault.fault_id == "finish_leased_settle_missing_shard_falls_back_to_shard_zero":
            assert rec["status"] == 200 and rec["charge"] == 75 and rec["reservation"]["key_usage"] == 75
        if fault.fault_id in (
            "finish_ordinary_settle_skip_key_limit_missing_shard",
            "finish_ordinary_settle_skip_key_limit_missing_shard_payment_read_unavailable",
        ):
            res = rec["reservation"]
            assert rec["status"] == 200 and rec["charge"] == 75 and res["key_usage_shard"] == 0
            assert res["key_usage"] == 75 and res["key_day_start"] == "2026-10-06T00:00:00Z"
        if fault.fault_id == "finish_ordinary_refund_skip_key_limit_missing_shard":
            assert rec["status"] == 200 and rec["charge"] == 0 and "key_usage" not in rec["reservation"]
        if fault.fault_id == "finish_ordinary_refund_skip_key_limit_missing_shard_exists_read_unavailable":
            assert rec["status"] == 503 and rec["booked_by"] == "none" and rec["reservation"]["settled"] is False
        if fault.fault_id in (
            "finish_ordinary_reaper_heartbeated_leased_skips_reap",
            "finish_ordinary_reaper_outbox_guarded_after_stale_scan",
        ):
            assert rec["status"] == 200 and rec["booked_by"] == "request" and rec["charge"] == 75
        if fault.fault_id == "finish_sync_settle_preserves_gateway_request_id":
            want_rid = "rlog_" + "1" * 32
            assert rec["status"] == 200 and rec["booked_by"] == "request" and rec["charge"] == 75
            assert rec["authorization"]["gateway_request_id"] == want_rid
        if fault.fault_id in (
            "finish_sync_refund_sequential_with_pending_settle_sibling",
            "finish_sync_settle_overrun_with_pending_refund_sibling",
            "finish_sync_settle_overrun_with_pending_refund_sibling_debt_read_unavailable",
        ):
            assert rec["status"] == 200 and rec["authorization"]["terminal_at_set"] is False
            assert rec["reservation"]["terminal_at_set"] is False
        if fault.fault_id == "finish_ordinary_reaper_snapshot_cache_and_reasoning":
            assert rec["status"] == 200 and rec["booked_by"] == "worker" and rec["charge"] == 70
            assert rec["generation"]["cached_input_tokens"] == 10 and rec["generation"]["reasoning_tokens"] == 5
        if fault.fault_id == "finish_ordinary_reaper_snapshot_fallback_model_cache_convention":
            assert rec["status"] == 200 and rec["booked_by"] == "worker" and rec["charge"] == 75
            assert rec["authorization"]["model_id"] == "a-lab/billing-v1"
            assert rec["authorization"]["finalized_model_id"] == "anthropic/billing-v1"
            assert rec["authorization"]["finalized_input_tokens"] == 110
            assert rec["generation"]["model"] == "anthropic/billing-v1"
            assert rec["generation"]["tokens_prompt"] == 110
            assert rec["generation"]["cached_input_tokens"] == 10
            assert rec["activity_events"][0]["payload"]["model"] == "anthropic/billing-v1"
            assert rec["activity_events"][0]["payload"]["tokens_prompt"] == 110
        if fault.fault_id == "finish_paid_settle_preserves_later_midnight_key_window":
            assert rec["status"] == 200 and rec["handoff"] == "sync" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            res = rec["reservation"]
            assert res["settled"] is True and res["key_reserved"] == 0
            assert res["key_day_start"] == "2026-10-06T00:00:00Z"
            assert res["key_day_usage"] == 76 and res["key_usage"] == 76
        if fault.fault_id == "finish_retry_first_completed_sibling_preserves_retention":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "preexisting"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["terminal_at"] == "2026-10-06T00:00:01Z"
            assert rec["authorization"]["terminal_at_set"] is True and rec["reservation"]["terminal_at_set"] is True
        if fault.fault_id == "finish_sync_settle_after_sync_refund_no_row_sibling_lookup_unavailable":
            assert rec["status"] == 200 and rec["handoff"] == "sync" and rec["booked_by"] == "preexisting"
            assert rec["settlement_status"] == "refunded" and rec["charge"] == 0
            assert "outbox_row" not in rec and "followups" not in rec
        if fault.fault_id in ("finish_post_booking_mark_unavailable", "finish_post_booking_readback_unavailable"):
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "request"
            assert rec["headers"] == [["retry-after", "1"]]
            assert rec["reservation"]["settled"] is True and rec["reservation"]["actual_micro"] == 75
            assert rec["reservation"]["credit_total_usage"] == 75
            assert rec["authorization"]["settled"] is True and rec["authorization"]["finalized_cost_microdollars"] == 75
            assert rec["outbox_row"]["status"] == "pending" and isinstance(rec["outbox_row"]["settle_body"], dict)
            assert len(rec["activity_events"]) == 1 and len(rec["benchmark_events"]) == 1
            assert rec["followups"] == {"refill": [{"workspace_id": async_v1.WORKSPACE_ID, "authorization_id": async_v1.AUTH_ID}]}
        if fault.fault_id == "finish_post_booking_activity_pending":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 0
            assert ob["last_error"] == f"{settle_outbox_apply._ACTIVITY_PARK_NOTE} since=2026-10-06T00:00:01Z"
            assert ob["next_attempt_at"] == "2026-10-06T00:01:01Z"
            assert isinstance(ob["settle_body"], dict)
        if fault.fault_id in ("finish_typed_finalize_unavailable", "finish_typed_finalize_unavailable_second_retry"):
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert rec["headers"] == [["retry-after", "1"]]
            assert rec["reservation"]["settled"] is False and rec["reservation"]["actual_micro"] is None
            assert rec["authorization"]["settled"] is False
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 0
            assert ob["last_error"] == "typed store unavailable"
            assert ob["next_attempt_at"] == "2026-10-06T00:01:01Z"
            assert isinstance(ob["settle_body"], dict)
            assert "generation" not in rec and "activity_events" not in rec and "followups" not in rec
        if fault.fault_id == "finish_activity_repair_succeeds_resolves_pending":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "preexisting"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
        if fault.fault_id == "finish_activity_repair_at_6h_boundary":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "preexisting"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 0
            assert ob["last_error"] == f"{settle_outbox_apply._ACTIVITY_PARK_NOTE} since=2026-10-06T00:00:01Z"
            assert ob["next_attempt_at"] == "2026-10-06T06:01:01Z"
            assert isinstance(ob["settle_body"], dict)
        if fault.fault_id in (
            "finish_activity_repair_past_6h_expired",
            "finish_activity_repair_typed_outage_preserves_since_to_expiry",
        ):
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "preexisting"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 75
            ob = rec["outbox_row"]
            assert ob["status"] == "dead" and ob["attempts"] == 1
            assert ob["last_error"] == "activity_repair_expired"
            assert ob["next_attempt_at"] is None
            assert isinstance(ob["settle_body"], dict)
        if fault.fault_id == "finish_leased_undecided_at_60s_parks":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert rec["authorization"]["settled"] is False and rec["reservation"]["settled"] is False
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 0
            assert ob["last_error"] == "fast path undecided"
            assert ob["next_attempt_at"] == "2026-10-06T00:02:01Z"
            assert isinstance(ob["settle_body"], dict)
        if fault.fault_id == "finish_leased_undecided_at_3h_boundary":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert rec["authorization"]["fastpath_envelope"] == "sealed-overlap" and rec["authorization"]["settled"] is False
            assert rec["reservation"]["settled"] is False and rec["reservation"]["credit_reserved_micro"] == 0
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 0
            assert ob["last_error"] == "fast path undecided"
            assert ob["next_attempt_at"] == "2026-10-06T03:05:01Z"
            assert isinstance(ob["settle_body"], dict)
        if fault.fault_id == "finish_leased_undecided_past_3h_errors":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 1
            assert ob["last_error"] == "apply_frozen_settle error"
            assert ob["next_attempt_at"] == "2026-10-06T03:00:03Z"
        if fault.fault_id == "finish_leased_frontdoor_failed_parks_pending_row":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert rec["authorization"]["settled"] is False
            assert rec["authorization"]["stage_d_boot_kid"] == "boot-corpus-v1"
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 0
            assert ob["last_error"] == "fast path undecided" and isinstance(ob["settle_body"], dict)
            (fd_req,) = rec["front_door_requests"]
            assert fd_req["method"] == "POST" and fd_req["path"] == "/v1/settle"
            assert fd_req["envelope"] == "sealed-overlap" and fd_req["charge"] == 75
            assert fd_req["full"]["charge"] == 75 and fd_req["money"] == {"charge": 75, "estimate": 75}
            assert base64.b64decode(fd_req["full"]["boot"]) == b"boot-corpus-v1"
            (fd_dec,) = rec["front_door_decisions"]
            assert fd_dec["kind"] == "undecided" and fd_dec["frontdoor_failed"] is True
            assert "frontdoor_recorded" not in fd_dec
            assert fd_dec["owner_responses"][0]["body"]["Status"] == "failed"
        if fault.fault_id == "finish_leased_frontdoor_recorded_parks_pending_row":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert rec["authorization"]["settled"] is False
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 0
            assert ob["last_error"] == "fast path undecided" and isinstance(ob["settle_body"], dict)
            (fd_dec,) = rec["front_door_decisions"]
            assert fd_dec["kind"] == "undecided" and fd_dec["frontdoor_failed"] is False
            assert fd_dec["frontdoor_recorded"] is True
            assert fd_dec["owner_responses"][0]["body"]["Status"] == "recorded"
        if fault.fault_id == "finish_leased_frontdoor_recorded_past_3h_errors":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 1
            assert ob["last_error"] == "apply_frozen_settle error"
            (fd_dec,) = rec["front_door_decisions"]
            assert fd_dec["frontdoor_recorded"] is True
        if fault.fault_id == "finish_leased_frontdoor_recorded_no_outbox_row":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert "outbox_row" not in rec and rec["authorization"]["settled"] is False
            (fd_dec,) = rec["front_door_decisions"]
            assert fd_dec["frontdoor_recorded"] is True
        if fault.fault_id == "finish_leased_typed_finalize_unavailable":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "none"
            assert rec["authorization"]["settled"] is False
            assert rec["authorization"]["stage_d_boot_kid"] == "boot-corpus-v1"
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 0
            assert ob["last_error"] == "typed store unavailable"
            assert ob["next_attempt_at"] == "2026-10-06T00:01:01Z" and isinstance(ob["settle_body"], dict)
            (fd_req,) = rec["front_door_requests"]
            assert fd_req["method"] == "POST" and fd_req["path"] == "/v1/settle"
            assert fd_req["envelope"] == "sealed-overlap" and fd_req["charge"] == 75
            assert fd_req["full"]["charge"] == 75 and fd_req["money"] == {"charge": 75, "estimate": 75}
            assert base64.b64decode(fd_req["full"]["boot"]) == b"boot-corpus-v1"
            (fd_dec,) = rec["front_door_decisions"]
            assert fd_dec["kind"] == "decided" and fd_dec["success"] is True and fd_dec["charge"] == 75
            assert fd_dec["owner_responses"][0]["body"]["Status"] == "won"
        if fault.fault_id in (
            "finish_leased_paid_settle_finalizes",
            "finish_leased_paid_settle_sharded_finalizes",
            "finish_leased_paid_settle_cache_refresh_uses_booking_shard",
        ):
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled"
            assert rec["charge"] == 75 and rec["leased_charge"] == 75 and rec["scope_reservation_charge"] == 0
            assert rec["authorization"]["settled"] is True and rec["authorization"]["finalized_cost_microdollars"] == 75
            assert rec["reservation"]["settled"] is True and rec["reservation"]["actual_micro"] == 0
            assert rec["reservation"]["key_shard"] == 0
            if fault.fault_id == "finish_leased_paid_settle_sharded_finalizes":
                assert rec["reservation"]["key_usage_shard"] == 6
            else:
                assert "key_usage_shard" not in rec["reservation"]
            assert rec["reservation"]["key_usage"] == 75 and rec["reservation"]["credit_total_usage"] == 0
            assert rec["reservation"]["key_day_start"] == "2026-10-06T00:00:00Z"
            assert rec["reservation"]["terminal_at_set"] is True and rec["authorization"]["terminal_at_set"] is True
            ob = rec["outbox_row"]
            assert ob["status"] == "done" and ob["last_error"] is None and ob["settle_body"] is None
            assert len(rec["followups"]["refill"]) == 2
            (fd_req,) = rec["front_door_requests"]
            assert fd_req["charge"] == 75 and fd_req["envelope"] == "sealed-overlap"
            (fd_dec,) = rec["front_door_decisions"]
            assert fd_dec["kind"] == "decided" and fd_dec["charge"] == 75
        if fault.fault_id in (
            "finish_leased_settle_closed_different_charge_finalizes",
            "finish_leased_settle_won_different_charge_finalizes",
        ):
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled" and rec["scope_reservation_charge"] == 0
            (fd_req,) = rec["front_door_requests"]
            assert fd_req["path"] == "/v1/settle" and fd_req["charge"] == 75
            (fd_dec,) = rec["front_door_decisions"]
            want_closed = fault.fault_id == "finish_leased_settle_closed_different_charge_finalizes"
            assert fd_dec["kind"] == "decided" and fd_dec["success"] is True and fd_dec["closed"] is want_closed
            assert (
                rec["charge"]
                == rec["leased_charge"]
                == rec["authorization"]["finalized_cost_microdollars"]
                == rec["generation"]["total_cost_microdollars"]
                == rec["reservation"]["key_usage"]
                == fd_dec["charge"]
                == fd_dec["generation_cost"]
                == rec["body"]["data"]["trusted_router_settlement"]["cost_microdollars"]
                == 70
            )
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
        if fault.fault_id == "finish_leased_settle_closed_released_finalizes":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "refunded" and rec["charge"] == 0
            assert rec["authorization"]["settled"] is True and rec["authorization"]["finalized_cost_microdollars"] == 0
            assert rec["reservation"]["key_usage"] == 0 and "generation" not in rec
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
        if fault.fault_id == "finish_leased_settle_closed_reaped_snapshot_no_snapshot_finalizes":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "settled" and rec["charge"] == 0
            assert rec["authorization"]["settled"] is True and rec["authorization"]["finalization_outcome"] == "settled"
            assert rec["generation"]["tokens_prompt"] == 100 and rec["generation"]["tokens_completion"] == 50
            assert rec["generation"]["total_cost_microdollars"] == 0
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
        if fault.fault_id in (
            "finish_leased_settle_won_refund_parks",
            "finish_leased_refund_closed_settled_parks",
            "finish_leased_settle_closed_pending_unknown_cost_parks",
        ):
            assert rec["status"] == 503 and rec["booked_by"] == "none"
            assert rec["authorization"]["settled"] is False
            assert rec["reservation"]["settled"] is False and rec["reservation"]["key_usage"] == 0
            assert "generation" not in rec
            ob = rec["outbox_row"]
            assert ob["status"] == "pending" and ob["attempts"] == 0 and ob["last_error"] == "fast path undecided"
            (fd_dec,) = rec["front_door_decisions"]
            assert fd_dec["kind"] == "undecided"
        if fault.fault_id == "finish_leased_stream_closed_reaped_snapshot_finalizes":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "request"
            assert rec["charge"] == 70 and rec["leased_charge"] == 70 and rec["scope_reservation_charge"] == 0
            assert rec["authorization"]["settled"] is True
            assert rec["authorization"]["finalization_outcome"] == "reaped_snapshot"
            assert rec["generation"]["tokens_prompt"] == 100 and rec["generation"]["tokens_completion"] == 40
            assert rec["generation"]["total_cost_microdollars"] == 70
            assert "benchmark_events" not in rec
            assert rec["reservation"]["key_usage"] == 70
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
        if fault.fault_id in (
            "finish_leased_reaped_snapshot_retry",
            "finish_leased_reaped_snapshot_retry_sibling_lookup_unavailable",
        ):
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "preexisting"
            assert rec["charge"] == 70 and rec["leased_charge"] == 70 and rec["scope_reservation_charge"] == 0
            assert rec["authorization"]["finalization_outcome"] == "reaped_snapshot"
            assert rec["generation"]["tokens_completion"] == 40
            assert rec["reservation"]["key_usage"] == 70 and rec["reservation"]["actual_micro"] == 0
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
            assert len(rec["followups"]["refill"]) == 1
            assert "front_door_requests" not in rec and "front_door_decisions" not in rec
        if fault.fault_id in (
            "finish_leased_refund_won_finalizes",
            "finish_leased_refund_won_preserves_prior_day_windows",
            "finish_leased_settle_closed_refund_finalizes",
        ):
            is_refund_req = fault.fault_id in (
                "finish_leased_refund_won_finalizes",
                "finish_leased_refund_won_preserves_prior_day_windows",
            )
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "refunded"
            assert rec["charge"] == 0 and rec["leased_charge"] == 0 and rec["scope_reservation_charge"] == 0
            assert rec["authorization"]["settled"] is True and rec["authorization"]["finalization_outcome"] == "refunded"
            res = rec["reservation"]
            assert res["settled"] is True and res["actual_micro"] == 0 and res["key_usage"] == 0
            if fault.fault_id == "finish_leased_refund_won_preserves_prior_day_windows":
                assert res["key_day_start"] == "2026-10-05T00:00:00Z"
                assert res["key_week_start"] == "2026-10-05T00:00:00Z"
                assert res["key_month_start"] == "2026-10-01T00:00:00Z"
            else:
                assert res["key_day_start"] is None and res["key_week_start"] is None and res["key_month_start"] is None
            assert "generation" not in rec
            ob = rec["outbox_row"]
            assert ob["status"] == "done" and ob["last_error"] is None and ob["settle_body"] is None
            (fd_req,) = rec["front_door_requests"]
            assert fd_req["path"] == ("/v1/refund" if is_refund_req else "/v1/settle")
            (fd_dec,) = rec["front_door_decisions"]
            assert fd_dec["kind"] == "decided" and fd_dec["success"] is False and fd_dec["charge"] == 0
            assert fd_dec["closed"] is (not is_refund_req)
        if fault.fault_id in (
            "finish_leased_settle_after_zero_settled_marks_done",
            "finish_leased_refund_after_zero_settled_marks_done",
        ):
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "preexisting"
            assert rec["settlement_status"] == "refunded"
            assert rec["charge"] == 0 and rec["leased_charge"] == 0 and rec["scope_reservation_charge"] == 0
            ob = rec["outbox_row"]
            assert ob["status"] == "done" and ob["settle_body"] is None and ob["last_error"] is None
        if fault.fault_id == "lookup_interleave_sync_after_3_matching_worker_settled":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "worker" and rec["charge"] == 75
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
            assert len(rec["followups"]["refill"]) == 2 and len(rec["followups"]["settle"]) == 1
        if fault.fault_id in (
            "outbox_admission_health_refresh_clock_advances_during_read",
            "outbox_admission_health_refresh_clock_zero_accepted",
            "outbox_admission_health_refresh_exact_4096_bytes_accepted",
            "memory_admission_cached_only_skips_health_read",
            "outbox_admission_cache_full_prunes_stale_entry",
            "outbox_admission_full_cache_refresh_keeps_peer_demand",
            "outbox_admission_stale_workspace_refreshes_at_5s",
        ):
            assert rec["status"] == 202 and rec["body"]["data"]["acceptance"]["status"] == "accepted", fault.fault_id
        if fault.fault_id in (
            "outbox_reservation_not_open_worker_settled",
            "outbox_enqueue_uncertain_commit_worker_settled",
        ):
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "worker" and rec["settlement_status"] == "settled" and rec["charge"] == 75
            assert rec["reservation"]["settled"] is True and rec["reservation"]["actual_micro"] == 75
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
            assert len(rec["activity_events"]) == 1 and len(rec["benchmark_events"]) == 1
            assert len(rec["followups"]["refill"]) == 1 and len(rec["followups"]["settle"]) == 1
        if fault.fault_id in (
            "outbox_enqueue_uncertain_commit_retry_succeeds",
            "outbox_enqueue_uncertain_commit_lost_reply",
        ):
            enqueue_attempts = [c for c in measure_calls if c.args == ("enqueue_ms",)]
            assert len(enqueue_attempts) == 2, (fault.fault_id, enqueue_attempts)
            assert rec["status"] == 202 and rec["handoff"] == "outbox", (fault.fault_id, rec)
            assert rec["body"]["data"]["acceptance"]["status"] == "duplicate", fault.fault_id
            assert rec["outbox_row"]["status"] == "pending" and rec["outbox_row"]["actual_cost_micro"] == 75
            assert rec["outbox_row"]["payload_hash"] == rec["body"]["data"]["acceptance"]["payload_hash"]
        if fault.fault_id == "handler_deadline_exceeded_during_followups":
            assert rec["status"] == 503 and rec["handoff"] is None and rec["booked_by"] == "request" and rec["headers"] == [["retry-after", "1"]]
            assert rec["reservation"]["settled"] is True and rec["reservation"]["actual_micro"] == 75
            assert rec["authorization"]["settled"] is True and rec["authorization"]["finalized_cost_microdollars"] == 75
            assert rec["generation"]["total_cost_microdollars"] == 75
            assert len(rec["activity_events"]) == 1 and len(rec["benchmark_events"]) == 1
            assert len(rec["followups"]["refill"]) == 2 and len(rec["followups"]["settle"]) == 1
        outbox_admission_sync_reasons = {
            "outbox_admission_refresh_health_expires_during_read": "admission_stale",
            "outbox_admission_health_refresh_at_1s_boundary_unhealthy": "drain_unhealthy",
            "outbox_admission_refresh_workspace_expires_during_health_read": "admission_stale",
            "outbox_admission_health_refresh_subsecond_suppressed_after_failure": "drain_unhealthy",
            "outbox_admission_health_refresh_at_0s_suppressed": "drain_unhealthy",
            "outbox_admission_negative_pending_rejected": "admission_stale",
            "outbox_admission_bool_tier_rejected": "not_eligible",
            "outbox_admission_bool_pending_rejected": "admission_stale",
            **{fid: "drain_unhealthy" for fid, _site, _detail in async_v1_refused.INVALID_HEALTH_REFRESH_SPECS},
            "outbox_admission_cache_full_entry_missing": "admission_stale",
            "outbox_admission_workspace_read_unavailable": "admission_stale",
            "outbox_admission_health_refresh_incomplete_record": "drain_unhealthy",
            "outbox_admission_ignores_installed_memory_queue": "admission_stale",
            "outbox_admission_lock_contended": "admission_stale",
        }
        if fault.fault_id in outbox_admission_sync_reasons:
            assert rec["status"] == 200 and rec["handoff"] is None, (fault.fault_id, rec)
            assert rec["body"]["data"]["acceptance"]["status"] == "sync_required", (fault.fault_id, rec)
            assert rec["body"]["data"]["reason"] == outbox_admission_sync_reasons[fault.fault_id], (fault.fault_id, rec)
            assert "outbox_row" not in rec, (fault.fault_id, rec)
        if fault.fault_id == "outbox_enqueue_uncertain_commit_deadline_competing_conflict":
            assert len([c for c in measure_calls if c.args == ("enqueue_ms",)]) == 1, measure_calls
            assert rec["status"] == 409 and rec["handoff"] is None
            assert rec["reservation"]["settled"] is False and rec["authorization"]["settled"] is False
            assert rec["outbox_row"]["status"] == "pending" and rec["outbox_row"]["actual_cost_micro"] == 125
            assert isinstance(rec["outbox_row"]["settle_body"], dict)
        if fault.fault_id == "outbox_enqueue_uncertain_commit_deadline_during_auth_read":
            assert len([c for c in measure_calls if c.args == ("enqueue_ms",)]) == 2, measure_calls
            assert rec["status"] == 503 and rec["handoff"] == "outbox" and rec["headers"] == [["retry-after", "1"]]
            assert rec["reservation"]["settled"] is False and rec["authorization"]["settled"] is False
            assert rec["outbox_row"]["status"] == "pending" and rec["outbox_row"]["actual_cost_micro"] == 75
            assert isinstance(rec["outbox_row"]["settle_body"], dict)
            assert "followups" not in rec
        if fault.fault_id in (
            "outbox_enqueue_commit_elapsed_499ms",
            "outbox_enqueue_commit_elapsed_500ms",
            "outbox_enqueue_commit_elapsed_501ms",
        ):
            assert [c for c in measure_calls if c.args == ("enqueue_ms",)] and len(
                [c for c in measure_calls if c.args == ("enqueue_ms",)]
            ) == 1, (fault.fault_id, measure_calls)
            assert rec["outbox_row"]["status"] == "pending" and rec["outbox_row"]["actual_cost_micro"] == 75
            assert isinstance(rec["outbox_row"]["settle_body"], dict)
            if fault.fault_id == "outbox_enqueue_commit_elapsed_499ms":
                assert rec["status"] == 202 and rec["handoff"] == "outbox"
                assert rec["body"]["data"]["acceptance"]["status"] == "accepted"
                assert rec.get("headers", []) == []
                assert rec["followups"]["refill"] == [{"workspace_id": async_v1.WORKSPACE_ID, "authorization_id": async_v1.AUTH_ID}]
                assert rec["followups"]["settle"] == [{
                    "key_hash": async_v1.KEY_ID, "workspace_id": async_v1.WORKSPACE_ID,
                    "authorization_id": async_v1.AUTH_ID, "milestone": ["fixture-lab/billing-v1", "fixture-provider"],
                }]
            else:
                assert rec["status"] == 503 and rec["handoff"] == "outbox"
                assert rec["headers"] == [["retry-after", "1"]]
                assert "followups" not in rec

    # Independently establish the call order for finish_post_apply_conflicting_readback:
    # initial outbox lookup misses, competing 125-microdollar enqueue runs right before apply_frozen_settle
    # on the 75-microdollar row, and the post-apply outbox readback observes the competing pending row.
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    trace: list[tuple[str, Any]] = []
    orig_get = SpannerSettleOutbox.get
    orig_apply = settle_outbox_apply.apply_frozen_settle
    orig_enqueue = handler.enqueue

    def _trace_get(self: Any, auth_id: str, kind: str) -> Any:
        row = orig_get(self, auth_id, kind)
        trace.append(("outbox_get", None if row is None else (row.actual_cost_micro, row.status)))
        return row

    def _trace_enqueue(outbox: Any, row: Any, deadline: float) -> None:
        trace.append(("enqueue", row.actual_cost_micro))
        orig_enqueue(outbox, row, deadline)

    def _trace_apply(row: Any) -> Any:
        trace.append(("apply", row.actual_cost_micro))
        return orig_apply(row)

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "get", _trace_get)
        mp.setattr(handler, "enqueue", _trace_enqueue)
        mp.setattr(settle_outbox_apply, "apply_frozen_settle", _trace_apply)
        conflict_rec = async_v1_answers.record_storage_fault("finish_post_apply_conflicting_readback")
    assert conflict_rec["status"] == 409
    assert conflict_rec["outbox_row"]["status"] == "pending"
    assert conflict_rec["outbox_row"]["actual_cost_micro"] == 125
    assert isinstance(conflict_rec["outbox_row"]["settle_body"], dict)
    assert conflict_rec["reservation"]["settled"] is False and conflict_rec["reservation"]["actual_micro"] is None
    assert conflict_rec["authorization"]["settled"] is False
    assert trace == [
        ("outbox_get", None),
        ("outbox_get", None),
        ("outbox_get", None),
        ("enqueue", 125),
        ("apply", 75),
        ("outbox_get", (125, "pending")),
    ], trace

    # Verify every lookup-interleaving fault outside any production exception handler:
    # (lookup_count, insertion_point, apply_ran, status, booked_charge, intent_status, intent_cost, has_repair_body).
    expected_interleavings: dict[str, tuple[int, int, bool, int, int | None, str, int, bool]] = {
        "lookup_interleave_sync_after_1_matching": (4, 1, True, 200, 75, "done", 75, False),
        "lookup_interleave_sync_after_1_competing": (2, 1, False, 409, None, "pending", 125, True),
        "lookup_interleave_sync_after_1_competing_equal_cost": (2, 1, False, 409, None, "pending", 75, True),
        "lookup_interleave_sync_after_2_matching": (4, 2, True, 200, 75, "done", 75, False),
        "lookup_interleave_sync_after_2_competing": (3, 2, False, 409, None, "pending", 125, True),
        "lookup_interleave_sync_after_2_competing_equal_cost": (3, 2, False, 409, None, "pending", 75, True),
        "lookup_interleave_sync_after_3_matching": (4, 3, True, 200, 75, "done", 75, False),
        "lookup_interleave_sync_after_3_competing": (4, 3, True, 409, None, "pending", 125, True),
        "lookup_interleave_sync_after_3_competing_equal_cost": (4, 3, True, 409, None, "pending", 75, True),
        "lookup_interleave_sync_price_disagreement_after_1_matching": (4, 1, True, 200, 75, "done", 75, False),
        "lookup_interleave_sync_price_disagreement_after_1_competing": (2, 1, False, 409, None, "pending", 125, True),
        "lookup_interleave_sync_price_disagreement_after_1_competing_equal_cost": (2, 1, False, 409, None, "pending", 75, True),
        "lookup_interleave_sync_price_disagreement_after_2_matching": (2, 2, False, 409, None, "pending", 75, True),
        "lookup_interleave_sync_price_disagreement_after_2_competing": (2, 2, False, 409, None, "pending", 125, True),
        "lookup_interleave_sync_price_disagreement_after_2_competing_equal_cost": (2, 2, False, 409, None, "pending", 75, True),
        "lookup_interleave_async_after_0_matching": (1, 0, False, 202, None, "pending", 75, True),
        "lookup_interleave_async_after_0_competing": (1, 0, False, 409, None, "pending", 125, True),
        "lookup_interleave_async_after_0_competing_equal_cost": (1, 0, False, 409, None, "pending", 75, True),
    }
    assert set(expected_interleavings) == set(async_v1_refused.LOOKUP_INTERLEAVING_BY_ID)
    for fid, (exp_lk, exp_ins, exp_apply, exp_status, exp_booked, exp_ob_status, exp_ob_cost, exp_body) in expected_interleavings.items():
        irec, itrace = async_v1_answers.run_lookup_interleaving_fault(fid)
        assert itrace.lookup_count == exp_lk, (fid, itrace)
        assert itrace.inserted_after_lookup == exp_ins, (fid, itrace)
        assert (itrace.apply_calls > 0) is exp_apply, (fid, itrace)
        assert irec["status"] == exp_status, (fid, irec["status"])
        assert irec["reservation"]["settled"] is (exp_booked is not None), (fid, irec["reservation"])
        assert irec["reservation"]["actual_micro"] == exp_booked, (fid, irec["reservation"])
        assert irec["authorization"]["settled"] is (exp_booked is not None), (fid, irec["authorization"])
        if exp_booked is not None:
            assert irec["charge"] == exp_booked and irec["settlement_status"] == "settled", (fid, irec)
        ob = irec["outbox_row"]
        assert ob["status"] == exp_ob_status and ob["actual_cost_micro"] == exp_ob_cost, (fid, ob)
        assert (isinstance(ob.get("settle_body"), dict)) is exp_body, (fid, ob)
        if fid.endswith("_competing_equal_cost"):
            assert ob["settle_body"]["reasoning_tokens"] == 1, (fid, ob)

    # Probe clean runs of all three request kinds to confirm every pre-settlement lookup index is covered
    # (sync miss 4 is post-apply with reservation already settled, so real enqueue raises ReservationNotOpen).
    base_ob = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag="probe:ob")
    pd_raw = async_v1_refused._mutate_retry_bytes(base_ob, "price")
    for req_kind, req_raw, req_sync, exp_open_misses, exp_closed_misses in (
        ("sync", base_ob.wire_bytes(), True, 3, 1),
        ("sync_price_disagreement", pd_raw, True, 2, 0),
        ("async", base_ob.wire_bytes(), False, 0, 0),
    ):
        rt, stg = base_ob.handler_runtime(), base_ob.handler_settings()
        store, db, _ = seed_open_reservation_for_case(base_ob, runtime=rt, settings=stg)
        miss_states: list[bool] = []

        def _probe_get(self: Any, aid: str, k: str, _db: Any = db, _st: list[bool] = miss_states) -> Any:
            r = orig_get(self, aid, k)
            if r is None:
                _st.append(bool(_db.reservations[async_v1.RESERVATION_ID]["settled"]))
            return r

        with monkeypatch.context() as mp:
            mp.setattr(SpannerSettleOutbox, "get", _probe_get)
            async_v1_answers._record_handle_call(
                case_id=f"probe:{req_kind}", group="fault", raw=req_raw, kind="settle",
                runtime=rt, settings=stg, synchronous=req_sync, now=async_v1.NOW, store=store, db=db,
            )
        assert miss_states.count(False) == exp_open_misses, (req_kind, miss_states)
        assert miss_states.count(True) == exp_closed_misses, (req_kind, miss_states)
        covered_indices = sorted({
            s.after_miss for s in async_v1_refused.LOOKUP_INTERLEAVING_SPECS if s.request_kind == req_kind
        })
        expected_indices = list(range(1, exp_open_misses + 1)) if exp_open_misses > 0 else [0]
        assert covered_indices == expected_indices, (req_kind, covered_indices, expected_indices)
        if exp_closed_misses:
            bp = handler.parse(base_ob.wire_bytes())
            brow = handler.intent(bp, handler.verify(bp, rt, "settle", async_v1.NOW), handler.price(bp))
            with async_v1_answers._swap_store(store):
                with pytest.raises(storage_gcp_async_settle.ReservationNotOpen):
                    real_enqueue(handler.spanner_settle_outbox(), brow, time.monotonic() + 2.0)


def test_answers_diff_reports_case_id_and_fields_and_hashes_large_bodies(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    tmp_path: Path,
) -> None:
    """Verify exact reporting of differing case ids/fields, strict type comparison, and body hashing."""
    small = {"ok": True}
    assert async_v1_answers._encode_body_fields(small) == {"body": small}
    large = {"blob": "x" * (async_v1_answers.BODY_HASH_THRESHOLD + 20)}
    encoded_large = async_v1_answers._encode_body_fields(large)
    assert set(encoded_large) == {"body_sha256"} and len(encoded_large["body_sha256"]) == 64

    # Strict type comparison distinguishes int 1 from bool True.
    exp_map: dict[str, dict[str, Any]] = {
        "c1": {"id": "c1", "status": 200, "charge": 1, "headers": {}},
        "c2": {"id": "c2", "status": 200, "charge": 0, "headers": {}},
    }
    act_map: dict[str, dict[str, Any]] = {
        "c1": {"id": "c1", "status": 200, "charge": True, "headers": {"Retry-After": "1"}},
        "c3": {"id": "c3", "status": 202, "charge": 5, "headers": {}},
    }
    added, removed, changed = async_v1_answers.diff_answers(exp_map, act_map)
    assert added == ["c3"]
    assert removed == ["c2"]
    assert changed == [("c1", ["charge", "headers"])]

    # Recursive diff formatter reports dotted paths, missing/null/type distinctions, and bounds large diffs.
    nested_exp: dict[str, dict[str, Any]] = {
        "pair:3": {"id": "pair:3", "authorization": {"finalized_reasoning_tokens": 2}, "charge": 1},
    }
    nested_act: dict[str, dict[str, Any]] = {
        "pair:3": {"id": "pair:3", "authorization": {"finalized_reasoning_tokens": 0}, "charge": True},
    }
    _a, _r, nested_chg = async_v1_answers.diff_answers(nested_exp, nested_act)
    formatted = "\n".join(async_v1_answers._format_diff(nested_exp, nested_act, [], [], nested_chg))
    assert "pair:3  authorization.finalized_reasoning_tokens  2 -> 0" in formatted
    assert "pair:3  charge  1 (int) -> true (bool)" in formatted

    wide_exp = {f"case:{i:03d}": {"id": f"case:{i:03d}", "snapshot_hash": "a" * 64} for i in range(400)}
    wide_act = {f"case:{i:03d}": {"id": f"case:{i:03d}", "snapshot_hash": "0" * 64} for i in range(400)}
    _wa, _wr, wide_chg = async_v1_answers.diff_answers(wide_exp, wide_act)
    wide_lines = async_v1_answers._format_diff(wide_exp, wide_act, [], [], wide_chg)
    assert len(wide_lines) <= async_v1_answers.MAX_DIFF_LINES + 5
    assert any("truncated" in ln for ln in wide_lines)
    assert len("\n".join(wide_lines)) < 10_000

    # End-to-end mismatch assertion reports differing case id and field names.
    subset = [next(c for c in corpus if c.tag == "word:route:decide")]
    records = _collect(subset)
    record_file = tmp_path / "answers.jsonl"
    async_v1_answers.write_answers([{**records[0], "status": 200, "handoff": None}], record_file)
    with pytest.raises(AssertionError) as exc_info:
        _assert_match(record_file, subset)
    msg = str(exc_info.value)
    assert "0 added, 0 removed, 1 changed" in msg
    assert "word:route:decide  handoff  null -> \"memory\"" in msg
    assert "word:route:decide  status  200 -> 202" in msg


def test_answers_replay_restores_previous_store_and_pins_budget_clock(
    corpus: tuple[async_v1.AsyncV1Case, ...], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Collecting answers restores any previously installed store and pins the handoff budget clock."""
    sentinel_store = InMemoryStore()
    previous = _STORE_PROXY.target
    configure_store(sentinel_store)
    try:
        subset_counted = [
            next(c for c in corpus if c.tag == tag)
            for tag in ("word:route:decide", "word:mode:sync", "boundary:memory_cap:over:outbox")
        ]
        subset_refused = async_v1.generate_refused_cases()[:3]
        first = _collect(subset_counted, subset_refused, states=True, faults=True)
        assert _STORE_PROXY.target is sentinel_store
        second = _collect(subset_counted, subset_refused, states=True, faults=True)
        assert _STORE_PROXY.target is sentinel_store
        assert async_v1_answers.serialize_answers(first) == async_v1_answers.serialize_answers(second)
        with _fake_typed_store(monkeypatch):
            assert _STORE_PROXY.target is not sentinel_store
        assert _STORE_PROXY.target is sentinel_store
        _replay_counted_case(subset_counted[0], monkeypatch)
        assert _STORE_PROXY.target is sentinel_store
        spec = next(o for o in async_v1.REPLAY_STATE_OUTCOMES if o.outcome_id == "outbox_pending_duplicate_identical")
        sc = async_v1_refused.prepare_replay_state_scenario(
            spec.outcome_id, seed_reservation=seed_open_reservation_for_case, invoke=async_v1_answers._setup_invoke,
        )
        assert _STORE_PROXY.target is sentinel_store
        async_v1_refused.verify_replay_scenario_precondition(spec, sc)
        assert _STORE_PROXY.target is sentinel_store
        async_v1_answers.record_storage_fault("handler_transient_store_error")
        assert _STORE_PROXY.target is sentinel_store
    finally:
        configure_store(previous)

    # Subset collection (successful + refused), standalone exception rendering, and standalone deadline fault preserve a caller event loop.
    policy = asyncio.get_event_loop_policy()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        try:
            previous_loop: asyncio.AbstractEventLoop | None = policy.get_event_loop()
        except RuntimeError:
            previous_loop = None
    caller_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(caller_loop)
    try:
        loop_recs = _collect(subset_counted, subset_refused)
        assert len(loop_recs) == len(subset_counted) + len(subset_refused)
        assert any(r["status"] in (200, 202) for r in loop_recs)
        assert any(r["status"] >= 400 for r in loop_recs)
        assert asyncio.get_event_loop() is caller_loop and not caller_loop.is_closed()
        rendered_exc = async_v1_answers._render_http_exception(
            handler.api_error(400, "caller loop probe", "bad_request")
        )
        assert rendered_exc.status_code == 400
        assert asyncio.get_event_loop() is caller_loop and not caller_loop.is_closed()
        deadline_rec = async_v1_answers.record_storage_fault("handler_deadline_exceeded")
        assert deadline_rec["status"] == 503
        assert asyncio.get_event_loop() is caller_loop and not caller_loop.is_closed()
    finally:
        asyncio.set_event_loop(previous_loop)
        caller_loop.close()

    # Verify HandoffBudgetClock and standalone budget pinning under a 550 ms enqueue delay.
    with monkeypatch.context() as mp:
        mp.setattr(time, "monotonic", lambda: 42.75)
        clock = HandoffBudgetClock()
        assert clock.monotonic() == 0.0
        mp.setattr(time, "monotonic", lambda: 123.75)
        assert clock.monotonic() == 123.75

    outbox_case = next(c for c in corpus if c.tag == "boundary:memory_cap:over:outbox")
    delayed = [False]

    def _delayed_enqueue(outbox: Any, row: Any, deadline: float) -> None:
        if not delayed[0]:
            delayed[0] = True
            time.sleep(0.55)
        real_enqueue(outbox, row, deadline)

    with monkeypatch.context() as mp:
        for mod in (handler, storage_gcp_async_settle, storage_gcp_io):
            mp.setattr(mod, "time", time)
        mp.setattr(handler, "enqueue", _delayed_enqueue)
        t0 = time.perf_counter()
        recs = _collect([outbox_case])
        elapsed = time.perf_counter() - t0
    assert delayed[0] and elapsed >= 0.50
    assert len(recs) == 1 and recs[0]["status"] == 202 and recs[0]["handoff"] == "outbox"


def test_answers_detect_storage_and_followup_regressions(
    corpus: tuple[async_v1.AsyncV1Case, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Verify mutations to stored intents, outbox resolution, and follow-up notes fail the answers check."""
    by_tag = {c.tag: c for c in corpus}
    subset = [by_tag[t] for t in ("baseline", "single:raw:reasoning_tokens:1", "pair:3", "boundary:memory_cap:over:outbox")]
    record_file = async_v1_answers.write_answers(_collect(subset), tmp_path / "subset_answers.jsonl")
    state_file = async_v1_answers.write_answers(_collect(states=True), tmp_path / "state_answers.jsonl")

    # 1. reasoning_tokens=0 in intent() alters memory_intent and sync authorization/generation/activity_events.
    real_intent = handler.intent

    def _zero_reasoning_intent(*args: Any, **kwargs: Any) -> Any:
        row = real_intent(*args, **kwargs)
        assert row.settle_body is not None
        row.settle_body = json.dumps({**json.loads(row.settle_body), "reasoning_tokens": 0}, separators=(",", ":"))
        return row

    msg = _expect_patched_mismatch(monkeypatch, [(handler, "intent", _zero_reasoning_intent)], record_file, cases=subset)
    assert "single:raw:reasoning_tokens:1" in msg and "memory_intent" in msg
    assert "pair:3" in msg and "authorization" in msg and "generation" in msg

    # 2. Zeroed snapshot_hash in intent() alters memory_intent and outbox_row.
    def _zero_snapshot_hash_intent(*args: Any, **kwargs: Any) -> Any:
        row = real_intent(*args, **kwargs)
        row.snapshot_hash = "0" * 64
        return row

    msg = _expect_patched_mismatch(monkeypatch, [(handler, "intent", _zero_snapshot_hash_intent)], record_file, cases=subset)
    assert "baseline" in msg and "memory_intent" in msg and "boundary:memory_cap:over:outbox" in msg and "outbox_row" in msg

    # 3. Removing _resolve_row() leaves outbox_sync_retry_resolves_pending_intent pending.
    with monkeypatch.context() as mp:
        mp.setattr(settle_outbox_drain, "_resolve_row", lambda *_a, **_kw: None)
        no_resolve_actual = {str(r["id"]): r for r in _collect(states=True)}
        with pytest.raises(AssertionError) as exc_info:
            _assert_match(state_file, states=True)
    _, _, no_resolve_changed = async_v1_answers.diff_answers(
        async_v1_answers.load_answers(state_file), no_resolve_actual,
    )
    assert "outbox_row" in dict(no_resolve_changed)["outbox_sync_retry_resolves_pending_intent"]
    assert "outbox_row" in str(exc_info.value)

    # 4. Removing note_followups() drops settle follow-up notes on accepted settles.
    msg = _expect_patched_mismatch(monkeypatch, [(handler, "note_followups", lambda *_a, **_kw: None)], record_file, cases=subset)
    assert "baseline" in msg and "pair:3" in msg and "followups" in msg

    # 5. Dropping record_benchmark() loses benchmark_events on synchronous settles.
    msg = _expect_patched_mismatch(monkeypatch, [(SpannerGenerations, "record_benchmark", lambda _s, _x: None)], record_file, cases=subset)
    assert "pair:3" in msg and "benchmark_events" in msg

    # 6. Contradictory typed generation columns (workspace_id, key_hash, wrong-type and wrong-instant created_at) fail extraction.
    real_gen_stmt = storage_gcp_generation_records.generation_insert_statement
    for col_name, bad_val in (
        ("workspace_id", "wrong-ws"),
        ("key_hash", "wrong-key"),
        ("created_at", "2026-10-06T00:00:01Z"),
        ("created_at", dt.datetime.fromtimestamp(async_v1.NOW + 1, dt.UTC)),
    ):
        def _bad_gen_stmt(*args: Any, _col: str = col_name, _val: Any = bad_val, **kwargs: Any) -> Any:
            sql, params, types = real_gen_stmt(*args, **kwargs)
            return sql, {**params, _col: _val}, types

        msg = _expect_patched_mismatch(
            monkeypatch,
            [(storage_gcp_generation_records, "generation_insert_statement", _bad_gen_stmt),
             (storage_gcp_authorize, "generation_insert_statement", _bad_gen_stmt)],
            record_file, cases=subset,
        )
        assert col_name in msg

    # 7. Altered typed gateway_request_id on authorization finalization fails extraction.
    real_auth_stmt = storage_gcp_request_records.gateway_authorization_settled_statement

    def _bad_auth_stmt(*args: Any, **kwargs: Any) -> Any:
        sql, params, types = real_auth_stmt(*args, **kwargs)
        return sql, {**params, "gateway_request_id": "wrong-request"}, types

    msg = _expect_patched_mismatch(
        monkeypatch,
        [(storage_gcp_request_records, "gateway_authorization_settled_statement", _bad_auth_stmt),
         (storage_gcp_authorize, "gateway_authorization_settled_statement", _bad_auth_stmt)],
        record_file, cases=subset,
    )
    assert "gateway_request_id" in msg

    # 8. Using generation created_at as retention terminal_at fails commit-time validation.
    def _created_at_retention(*args: Any, **kwargs: Any) -> Any:
        sql, params, types = real_gen_stmt(*args, **kwargs)
        return sql, {**params, "terminal_at": params["created_at"]}, types

    msg = _expect_patched_mismatch(
        monkeypatch,
        [(storage_gcp_generation_records, "generation_insert_statement", _created_at_retention),
         (storage_gcp_authorize, "generation_insert_statement", _created_at_retention)],
        record_file, cases=subset,
    )
    assert "terminal_at" in msg

    # 9. Dropping the oldest pending queue entry on queue-full fails state replay preservation.
    real_mem_accept = MemoryHandoff.accept

    def _evicting_accept(self: MemoryHandoff, row: Any) -> Any:
        resp = real_mem_accept(self, row)
        if resp.status_code == 200 and self.index:
            del self.index[next(iter(self.index))]
        return resp

    _expect_patched_mismatch(
        monkeypatch, [(MemoryHandoff, "accept", _evicting_accept)], state_file, states=True,
        match="pre-existing MemoryHandoff entries altered or dropped",
    )

    # 9b. Delaying a newly accepted memory entry until retry expiry fails on counted, state, and deadline fault.
    def _delayed_accept(self: MemoryHandoff, row: Any) -> Any:
        resp = real_mem_accept(self, row)
        key = (row.authorization_id, row.intent_kind)
        if resp.status_code == 202 and key in self.index:
            self.index[key].next_at = self.index[key].accepted_at + RETRY_SECONDS
        return resp

    _expect_patched_mismatch(
        monkeypatch, [(MemoryHandoff, "accept", _delayed_accept)], record_file, cases=subset,
        match="new memory entry not immediately due",
    )
    _expect_patched_mismatch(
        monkeypatch, [(MemoryHandoff, "accept", _delayed_accept)], state_file, states=True,
        match="new memory entry not immediately due",
    )
    with monkeypatch.context() as mp:
        mp.setattr(MemoryHandoff, "accept", _delayed_accept)
        with pytest.raises(AssertionError, match="new memory entry not immediately due"):
            async_v1_answers.record_storage_fault("handler_deadline_exceeded")

    # 10. Zeroing daily/weekly/monthly key window increments fails on settled credit reservations.
    real_release_key = storage_gcp_counter_dml.release_key_statement

    def _zero_window_release(*args: Any, **kwargs: Any) -> Any:
        sql, params, types = real_release_key(*args, **kwargs)
        head, sep, tail = sql.partition(", day_usage =")
        assert sep
        return head + sep + tail.replace("@actual", "0"), params, types

    msg = _expect_patched_mismatch(
        monkeypatch, [(storage_gcp_counter_dml, "release_key_statement", _zero_window_release)],
        record_file, cases=subset,
    )
    assert "pair:3" in msg and "reservation.key_day_usage" in msg
    assert "reservation.key_week_usage" in msg and "reservation.key_month_usage" in msg

    # Reading from the reservation's actual shards and validating UTC window floors directly.
    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE

    floors = spend_windows.window_floors(dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC))
    sharded_db = SimpleNamespace(
        reservations={"r1": {
            "reservation_id": "r1", "workspace_id": "w1", "key_hash": "k1",
            "credit_shard": 2, "key_shard": 3, "settled": True, "actual_micro": 7,
        }},
        typed={
            CREDIT_BALANCE_TABLE: {("w1", 2): {"total_credits": 100, "total_usage": 7, "reserved": 0, "in_debt": False}},
            KEY_LIMIT_TABLE: {("k1", 3): {
                "usage": 7, "byok_usage": 1, "reserved": 0,
                "day_usage": 7, "week_usage": 7, "month_usage": 7,
                "day_start": floors["daily"], "week_start": floors["weekly"], "month_start": floors["monthly"],
            }},
        },
    )
    sharded = async_v1_answers._extract_reservation(sharded_db, "r1", now=async_v1.NOW, pre_res_settled=False)
    assert sharded is not None and sharded["credit_shard"] == 2 and sharded["key_shard"] == 3
    assert sharded["credit_total_credits"] == 100 and sharded["credit_in_debt"] is False
    assert sharded["credit_updated_at_set"] is False
    # Credit balance updated_at validation rejects year-2000, naive, and missing post-toggle timestamps.
    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    t1 = t0 + dt.timedelta(seconds=1)
    pre_credit = async_v1_answers._snapshot_credit_rows(sharded_db, "r1")
    assert pre_credit is not None
    for bad_ts, pat in (
        (t0.replace(year=2000), "credit_balance"),
        (t0.replace(tzinfo=None), "credit_balance"),
        (None, "missing updated_at after in_debt change"),
    ):
        post_bad = {**pre_credit[2], "in_debt": True, "updated_at": bad_ts}
        sharded_db.typed[CREDIT_BALANCE_TABLE][("w1", 2)].update(in_debt=True, updated_at=bad_ts)
        debt_commit = async_v1_answers._ObservedCommit(
            seq=1, owner="typed_finalize",
            credit_pre={("w1", 2): dict(pre_credit[2])},
            credit_post={("w1", 2): post_bad},
            credit_updated_at_written={("w1", 2): (bad_ts,)} if bad_ts is not None else {},
            release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 2, 0, 0, (t0, t1)),),
        )
        with pytest.raises(AssertionError, match=pat):
            async_v1_answers._verify_credit_updated_at(
                sharded_db, res_id="r1", pre_credit_rows=pre_credit,
                case_id="ctrl_credit_ts", commits=[debt_commit],
            )
    sharded_db.typed[CREDIT_BALANCE_TABLE][("w1", 2)].update(in_debt=True, updated_at=t0)
    ok_debt_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="typed_finalize",
        credit_pre={("w1", 2): dict(pre_credit[2])},
        credit_post={("w1", 2): {**pre_credit[2], "in_debt": True, "updated_at": t0}},
        credit_updated_at_written={("w1", 2): (t0,)},
        release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 2, 0, 0, (t0, t1)),),
    )
    async_v1_answers._verify_credit_updated_at(
        sharded_db, res_id="r1", pre_credit_rows=pre_credit,
        case_id="ctrl_credit_ts", commits=[ok_debt_commit],
    )
    sharded_db.typed[CREDIT_BALANCE_TABLE][("w1", 2)].update(in_debt=None, updated_at=None)
    sharded_null = async_v1_answers._extract_reservation(sharded_db, "r1", now=async_v1.NOW, pre_res_settled=False)
    assert sharded_null is not None and sharded_null["credit_in_debt"] is None
    null_debt_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="typed_finalize",
        credit_pre={("w1", 2): dict(pre_credit[2])},
        credit_post={("w1", 2): {**pre_credit[2], "in_debt": None, "updated_at": None}},
        credit_updated_at_written={},
        release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 2, 0, 0, (t0, t1)),),
    )
    with pytest.raises(AssertionError, match="missing updated_at after in_debt change"):
        async_v1_answers._verify_credit_updated_at(
            sharded_db, res_id="r1", pre_credit_rows=pre_credit,
            case_id="ctrl_credit_null", commits=[null_debt_commit],
        )
    sharded_db.typed[CREDIT_BALANCE_TABLE][("w1", 2)].update(in_debt=True, updated_at=t0)
    assert sharded["key_day_usage"] == 7 and sharded["key_byok_usage"] == 1
    sharded_db.typed[KEY_LIMIT_TABLE][("k1", 3)]["day_start"] = floors["daily"] - dt.timedelta(days=1)
    with pytest.raises(AssertionError):
        async_v1_answers._extract_reservation(sharded_db, "r1", now=async_v1.NOW, pre_res_settled=False)
    pre_prior = async_v1_answers._snapshot_key_windows(sharded_db, "r1")
    later_day = floors["daily"] + dt.timedelta(days=1)
    sharded_db.typed[KEY_LIMIT_TABLE][("k1", 3)]["day_start"] = later_day
    pre_later = async_v1_answers._snapshot_key_windows(sharded_db, "r1")
    kept = async_v1_answers._extract_reservation(
        sharded_db, "r1", now=async_v1.NOW, pre_res_settled=False, pre_key_windows=pre_later,
    )
    assert kept is not None and kept["key_day_start"] == later_day.isoformat().replace("+00:00", "Z")
    sharded_db.typed[KEY_LIMIT_TABLE][("k1", 3)]["day_start"] = floors["daily"]
    with pytest.raises(AssertionError, match="booked window did not preserve later prior start"):
        async_v1_answers._extract_reservation(
            sharded_db, "r1", now=async_v1.NOW, pre_res_settled=False, pre_key_windows=pre_later,
        )
    sharded_db.typed[KEY_LIMIT_TABLE][("k1", 3)]["day_start"] = floors["daily"] - dt.timedelta(days=1)
    # Retention verification rejects extending a preexisting armed terminal_at, clearing it without an outstanding
    # sibling, or arming it to a timestamp that differs from the resolving sibling.
    ret_db = SimpleNamespace(
        gateway_authorizations={"a1": {"settled": True, "terminal_at": "2026-10-06T00:01:01Z"}},
        reservations={"r1": {"settled": True, "terminal_at": "2026-10-06T00:01:01Z"}},
        settle_outbox={
            ("a1", "settle"): {"status": "done", "terminal_at": "2026-10-06T00:00:01Z"},
            ("a1", "refund"): {"status": "done", "terminal_at": "2026-10-06T00:01:01Z"},
        },
        generation_records={},
    )
    pre_shared, _pre_ob = async_v1_answers._snapshot_shared_retention(ret_db, "a1", "r1")
    async_v1_answers._verify_retention_timestamps(
        ret_db, auth_id="a1", res_id="r1",
        commit_before=t0, commit_after=t1,
        case_id="ctrl_ret_keep", pre_shared_terminal_at=pre_shared, commits=[],
    )
    ret_db.gateway_authorizations["a1"]["terminal_at"] = "2026-10-06T00:01:02Z"
    ext_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="outbox_mark",
        auth_changes={"a1": ("2026-10-06T00:01:01Z", "2026-10-06T00:01:02Z", True, False)},
    )
    with pytest.raises(AssertionError, match="preexisting terminal_at changed"):
        async_v1_answers._verify_retention_timestamps(
            ret_db, auth_id="a1", res_id="r1",
            commit_before=t0, commit_after=t1,
            case_id="ctrl_ret_ext", pre_shared_terminal_at=pre_shared, commits=[ext_commit],
        )
    ret_db.gateway_authorizations["a1"]["terminal_at"] = None
    clr_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="outbox_enqueue",
        auth_changes={"a1": ("2026-10-06T00:01:01Z", None, True, False)},
    )
    with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
        async_v1_answers._verify_retention_timestamps(
            ret_db, auth_id="a1", res_id="r1",
            commit_before=t0, commit_after=t1,
            case_id="ctrl_ret_clr", pre_shared_terminal_at=pre_shared, commits=[clr_commit],
        )
    ret_db.gateway_authorizations["a1"]["terminal_at"] = "2026-10-06T00:00:01Z"
    bad_arm_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="outbox_mark",
        done_outbox={("a1", "refund"): "2026-10-06T00:01:01Z"},
        done_iso_window=("2026-10-06T00:01:01Z", "2026-10-06T00:01:01Z"),
        auth_changes={"a1": (None, "2026-10-06T00:00:01Z", True, False)},
    )
    with pytest.raises(AssertionError, match="newly armed terminal_at does not match resolving sibling"):
        async_v1_answers._verify_retention_timestamps(
            ret_db, auth_id="a1", res_id="r1",
            commit_before=t0, commit_after=t1,
            case_id="ctrl_ret_arm",
            pre_shared_terminal_at={"authorization": None, "reservation": None},
            commits=[bad_arm_commit],
        )
    # Arming while a sibling is still guarded fails loudly.
    early_arm_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="outbox_mark",
        done_outbox={("a1", "settle"): "2026-10-06T00:01:02Z"},
        done_iso_window=("2026-10-06T00:01:02Z", "2026-10-06T00:01:02Z"),
        auth_changes={"a1": (None, "2026-10-06T00:01:02Z", True, True)},
    )
    with pytest.raises(AssertionError, match="terminal_at armed while sibling outstanding"):
        async_v1_answers._verify_retention_timestamps(
            ret_db, auth_id="a1", res_id="r1",
            commit_before=t0, commit_after=t1,
            case_id="ctrl_ret_early_arm",
            pre_shared_terminal_at={"authorization": None, "reservation": None},
            commits=[early_arm_commit],
        )
    # Reused generation retention must stay unchanged when no commit wrote tr_generation.
    ret_db.gateway_authorizations["a1"]["terminal_at"] = "2026-10-06T00:01:01Z"
    ret_db.generation_records = {"g1": {"terminal_at": t0}}
    async_v1_answers._verify_retention_timestamps(
        ret_db, auth_id="a1", res_id="r1",
        commit_before=t1, commit_after=t1,
        case_id="ctrl_gen_keep", pre_shared_terminal_at=pre_shared,
        pre_generation_terminal_at={"g1": t0}, commits=[],
    )
    with pytest.raises(AssertionError, match="preexisting terminal_at changed"):
        async_v1_answers._verify_retention_timestamps(
            ret_db, auth_id="a1", res_id="r1",
            commit_before=t1, commit_after=t1,
            case_id="ctrl_gen_chg", pre_shared_terminal_at=pre_shared,
            pre_generation_terminal_at={"g1": t1}, commits=[],
        )
    # Payment claim counter snapshot rejects False and 0.0 before null normalization.
    bad_pay_val: Any
    for bad_pay_val in (False, 0.0):
        bad_pay_db = SimpleNamespace(
            reservations={"r1": {"workspace_id": "w1"}},
            typed={"tr_trust_event": {("w1", "p1"): {
                "kind": "payment", "recovered_micro": bad_pay_val, "unrecovered_micro": 0, "recovery_target": 0,
            }}},
        )
        with pytest.raises(AssertionError, match="recovered_micro"):
            async_v1_answers._snapshot_payment_claims(bad_pay_db, "r1")
    # Workspace pause causes must be a list of strings (dicts and non-strings fail); workspace updated_at must match credit pause update.
    bad_causes: Any
    for bad_causes in ({}, [1], "migration"):
        bad_ws_db = SimpleNamespace(
            reservations={"r1": {"workspace_id": "w1", "key_hash": "k1", "credit_shard": 0, "key_shard": 0, "settled": True}},
            typed={CREDIT_BALANCE_TABLE: {("w1", 0): {"total_credits": 10, "total_usage": 10, "reserved": 0}}},
            rows={("workspace", "w1"): SimpleNamespace(
                body=json.dumps({"billing_paused": False, "billing_pause_causes": bad_causes}),
                version=1, updated_at=t0,
            )},
        )
        pre_ws_cr = async_v1_answers._snapshot_credit_rows(bad_ws_db, "r1")
        with pytest.raises(AssertionError, match="workspace.billing_pause_causes"):
            async_v1_answers._extract_reservation(bad_ws_db, "r1", now=async_v1.NOW, pre_credit_rows=pre_ws_cr)
    ws_ts_db = SimpleNamespace(
        reservations={"r1": {"workspace_id": "w1"}},
        typed={CREDIT_BALANCE_TABLE: {("w1", 0): {
            "total_credits": 10, "total_usage": 10, "reserved": 0,
            "billing_pause_causes": [], "pause_epoch": 2, "updated_at": t1,
        }}},
        rows={("workspace", "w1"): SimpleNamespace(body="{}", version=2, updated_at=t1.replace(year=2000))},
    )
    pre_ws_cr2 = {0: {
        "total_credits": 10, "total_usage": 0, "reserved": 10,
        "in_debt": False, "billing_pause_causes": ["principal_recovery"], "pause_epoch": 1, "updated_at": t0,
    }}
    ws_post_row = dict(ws_ts_db.typed[CREDIT_BALANCE_TABLE][("w1", 0)])
    bad_ws_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="typed_finalize",
        credit_pre={("w1", 0): dict(pre_ws_cr2[0])},
        credit_post={("w1", 0): ws_post_row},
        credit_updated_at_written={("w1", 0): (t1,)},
        ws_pre={"w1": (1, t0)},
        ws_post={"w1": (2, t1.replace(year=2000))},
        ws_entity_written=frozenset({"w1"}),
        ws_updated_at_written={"w1": (t1.replace(year=2000),)},
        release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 0, 10, 9, (t0, t1)),),
    )
    with pytest.raises(AssertionError, match="workspace pause updated_at mismatch"):
        async_v1_answers._verify_credit_updated_at(
            ws_ts_db, res_id="r1", pre_credit_rows=pre_ws_cr2,
            case_id="ctrl_ws_ts", pre_workspace_row=(1, t0), commits=[bad_ws_commit],
        )
    # Prior credit updated_at ahead of the settlement writer's clock is accepted without cross-operation monotonicity.
    ws_ts_db.typed[CREDIT_BALANCE_TABLE][("w1", 0)]["updated_at"] = t0
    ws_ts_db.rows[("workspace", "w1")].updated_at = t0
    pre_ws_cr2[0]["updated_at"] = t1 + dt.timedelta(seconds=2)
    back_ws_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="typed_finalize",
        credit_pre={("w1", 0): dict(pre_ws_cr2[0])},
        credit_post={("w1", 0): dict(ws_ts_db.typed[CREDIT_BALANCE_TABLE][("w1", 0)])},
        credit_updated_at_written={("w1", 0): (t0,)},
        ws_pre={"w1": (1, t1 + dt.timedelta(seconds=2))},
        ws_post={"w1": (2, t0)},
        ws_entity_written=frozenset({"w1"}),
        ws_updated_at_written={"w1": (t0,)},
        release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 0, 10, 9, (t0, t0)),),
    )
    async_v1_answers._verify_credit_updated_at(
        ws_ts_db, res_id="r1", pre_credit_rows=pre_ws_cr2,
        case_id="ctrl_ws_ts_back", pre_workspace_row=(1, t1 + dt.timedelta(seconds=2)),
        commits=[back_ws_commit],
    )
    # Even when the written timestamp equals the prior value, unexpected credit/workspace writes and missing writes fail.
    partial_pre = {
        "total_credits": 76, "total_usage": 0, "reserved": 76,
        "in_debt": False, "billing_pause_causes": ["principal_recovery"], "pause_epoch": 1, "updated_at": t0,
    }
    partial_post = {**partial_pre, "total_credits": 75, "total_usage": 75, "reserved": 0}
    partial_db = SimpleNamespace(
        reservations={"r1": {"workspace_id": "w1"}},
        typed={CREDIT_BALANCE_TABLE: {("w1", 0): dict(partial_post)}},
        rows={("workspace", "w1"): SimpleNamespace(body="{}", version=1, updated_at=t0)},
    )
    hidden_cr_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="typed_finalize",
        credit_pre={("w1", 0): partial_pre},
        credit_post={("w1", 0): partial_post},
        credit_updated_at_written={("w1", 0): (t0,)},
        ws_pre={"w1": (1, t0)},
        ws_post={"w1": (1, t0)},
        release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 0, 76, 75, (t0, t0)),),
    )
    with pytest.raises(AssertionError, match="unexpected updated_at write"):
        async_v1_answers._verify_credit_updated_at(
            partial_db, res_id="r1", pre_credit_rows={0: partial_pre},
            case_id="ctrl_hidden_cr_ts", pre_workspace_row=(1, t0), commits=[hidden_cr_commit],
        )
    partial_db.rows[("workspace", "w1")].version = 2
    hidden_ws_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="typed_finalize",
        credit_pre={("w1", 0): partial_pre},
        credit_post={("w1", 0): partial_post},
        ws_pre={"w1": (1, t0)},
        ws_post={"w1": (2, t0)},
        ws_entity_written=frozenset({"w1"}),
        ws_updated_at_written={"w1": (t0,)},
        release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 0, 76, 75, (t0, t0)),),
    )
    with pytest.raises(AssertionError, match="workspace row updated without pause change"):
        async_v1_answers._verify_credit_updated_at(
            partial_db, res_id="r1", pre_credit_rows={0: partial_pre},
            case_id="ctrl_hidden_ws_ts", pre_workspace_row=(1, t0), commits=[hidden_ws_commit],
        )
    # An unowned writer commit (owner=None) updates tracked state without triggering settlement timestamp checks.
    ext_post = {**partial_pre, "billing_pause_causes": ["abuse", "principal_recovery"], "pause_epoch": 2, "updated_at": t1}
    final_post = {**partial_post, "billing_pause_causes": ["abuse", "principal_recovery"], "pause_epoch": 2, "updated_at": t1}
    partial_db.typed[CREDIT_BALANCE_TABLE][("w1", 0)] = dict(final_post)
    partial_db.rows[("workspace", "w1")] = SimpleNamespace(body="{}", version=2, updated_at=t1)
    async_v1_answers._verify_credit_updated_at(
        partial_db, res_id="r1", pre_credit_rows={0: partial_pre},
        case_id="ctrl_ext_owner", pre_workspace_row=(1, t0),
        commits=[
            async_v1_answers._ObservedCommit(
                seq=1, owner=None,
                credit_pre={("w1", 0): partial_pre},
                credit_post={("w1", 0): ext_post},
                credit_updated_at_written={("w1", 0): (t1,)},
                ws_pre={"w1": (1, t0)},
                ws_post={"w1": (2, t1)},
                ws_entity_written=frozenset({"w1"}),
                ws_updated_at_written={"w1": (t1,)},
            ),
            async_v1_answers._ObservedCommit(
                seq=2, owner="typed_finalize",
                credit_pre={("w1", 0): ext_post},
                credit_post={("w1", 0): final_post},
                ws_pre={"w1": (2, t1)},
                ws_post={"w1": (2, t1)},
                release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 0, 76, 75, (t1, t1)),),
            ),
        ],
    )
    assert pre_prior is not None
    # With no key booking, prior-day window starts stay unchanged and are recorded verbatim.
    preserved = async_v1_answers._extract_reservation(
        sharded_db, "r1", now=async_v1.NOW, pre_res_settled=False,
        pre_key_windows=pre_prior, expect_key_booking=False,
    )
    assert preserved is not None and preserved["key_day_start"] == "2026-10-05T00:00:00Z"
    # Even with pre_key_windows matching yesterday, a real booking must roll to today's floor.
    with pytest.raises(AssertionError):
        async_v1_answers._extract_reservation(
            sharded_db, "r1", now=async_v1.NOW, pre_res_settled=False,
            pre_key_windows=pre_prior, expect_key_booking=True,
        )
    # Without a key booking, silently rolling to today's floor fails loudly.
    sharded_db.typed[KEY_LIMIT_TABLE][("k1", 3)]["day_start"] = floors["daily"]
    with pytest.raises(AssertionError, match="without key booking altered key window start"):
        async_v1_answers._extract_reservation(
            sharded_db, "r1", now=async_v1.NOW, pre_res_settled=False,
            pre_key_windows=pre_prior, expect_key_booking=False,
        )

    # 11. Non-string (UTF-16/UTF-8 bytes) or mismatched activity outbox columns fail extraction.
    real_act_stmt = SpannerOperationalAnalyticsOutbox._insert_statement
    for mut_label, mutate_params, pat in (
        ("utf16", lambda p: {**p, "payload": p["payload"].encode("utf-16")}, "outbox payload must be str"),
        ("utf8", lambda p: {**p, "payload": p["payload"].encode("utf-8")}, "outbox payload must be str"),
        ("bad_id", lambda p: {**p, "event_id": "wrong-event"}, "generation_id"),
        ("bad_kind", lambda p: {**p, "event_kind": "synthetic"}, "activity"),
        ("bad_shard", lambda p: {**p, "shard": int(p["shard"]) + 1}, "activity"),
    ):
        def _bad_act_stmt(self: Any, *args: Any, _mut: Any = mutate_params, **kwargs: Any) -> Any:
            sql, params, types = real_act_stmt(self, *args, **kwargs)
            return sql, _mut(params), types

        _expect_patched_mismatch(
            monkeypatch, [(SpannerOperationalAnalyticsOutbox, "_insert_statement", _bad_act_stmt)],
            record_file, cases=subset, match=pat,
        )
        assert mut_label


def test_answers_exact_storage_extraction_regressions(
    corpus: tuple[async_v1.AsyncV1Case, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Verify mistyped, null, missing, and unbacked stored charges are never normalized or inferred."""
    by_tag = {c.tag: c for c in corpus}
    charge_one, sync_case = by_tag["word:charge:1:exact"], by_tag["word:mode:sync"]
    subset = [charge_one, sync_case]
    record_file = async_v1_answers.write_answers(_collect(subset), tmp_path / "exact_answers.jsonl")

    # 1. Stored charge of True or 1.0 on a real accepted case fails with unchanged response.
    real_accept = MemoryHandoff.accept
    for bad_charge in (True, 1.0):
        def _mistyped_accept(self: MemoryHandoff, row: Any, *, _val: Any = bad_charge) -> Any:
            resp = real_accept(self, row)
            key = (row.authorization_id, row.intent_kind)
            if key in self.index:
                self.index[key].row.actual_cost_micro = _val
            return resp

        msg = _expect_patched_mismatch(monkeypatch, [(MemoryHandoff, "accept", _mistyped_accept)], record_file, cases=subset)
        assert "0 added, 0 removed, 1 changed" in msg
        assert "word:charge:1:exact  charge" in msg and "memory_intent.actual_cost_micro" in msg

    # 2. Missing, null, and zero stored reservation charges stay strictly distinct.
    real_handle = handler.handle
    observed_variants: dict[str, dict[str, Any]] = {}
    for label, action in (("null", "set_none"), ("missing", "delete"), ("zero", "set_zero")):
        def _mutate_res(*args: Any, _action: str = action, **kwargs: Any) -> Any:
            resp = real_handle(*args, **kwargs)
            store: Any = _STORE_PROXY.target
            if async_v1.RESERVATION_ID in store._database.reservations:
                res = store._database.reservations[async_v1.RESERVATION_ID]
                if _action == "delete":
                    del res["actual_micro"]
                else:
                    res["actual_micro"] = None if _action == "set_none" else 0
            return resp

        with monkeypatch.context() as mp:
            mp.setattr(handler, "handle", _mutate_res)
            observed_variants[label] = next(r for r in _collect(subset) if r["id"] == sync_case.tag)
            with pytest.raises(AssertionError, match="0 added, 0 removed, 1 changed"):
                _assert_match(record_file, subset)

    assert "charge" not in observed_variants["missing"] and "actual_micro" not in observed_variants["missing"]["reservation"]
    assert observed_variants["null"]["charge"] is None and observed_variants["null"]["reservation"]["actual_micro"] is None
    assert observed_variants["zero"]["charge"] == 0 and type(observed_variants["zero"]["charge"]) is int
    assert observed_variants["zero"]["reservation"]["actual_micro"] == 0
    assert async_v1_answers.diff_answers({"c": observed_variants["missing"]}, {"c": observed_variants["null"]})[2] == [("c", ["charge", "reservation"])]
    assert async_v1_answers.diff_answers({"c": observed_variants["null"]}, {"c": observed_variants["zero"]})[2] == [("c", ["charge", "reservation"])]

    # 3. A synchronous response with no settled storage neither infers handoff="sync" nor substitutes settlement_view.
    # Capture a genuine 200 synchronous response on an isolated run and replay it without
    # executing any commit, rather than mutating fake tables in place after typed_finalize.
    captured_sync_resp: list[Any] = []

    def _capture_sync_response(*args: Any, **kwargs: Any) -> Any:
        resp = real_handle(*args, **kwargs)
        captured_sync_resp.append(resp)
        return resp

    with monkeypatch.context() as mp:
        mp.setattr(handler, "handle", _capture_sync_response)
        _collect([sync_case])
    assert len(captured_sync_resp) == 1 and captured_sync_resp[0].status_code == 200

    with monkeypatch.context() as mp:
        mp.setattr(handler, "handle", lambda *_args, **_kwargs: captured_sync_resp[0])
        unsettled = _collect([sync_case])[0]
    assert unsettled["status"] == 200
    assert isinstance(unsettled["body"]["data"].get("trusted_router_settlement"), dict)
    assert unsettled["handoff"] is None and "charge" not in unsettled and unsettled["booked_by"] == "none"

    # 4. Present non-null settle_body must be exact str before decoding, unresolved intents must
    # decode to a dict, missing and null stay distinct on resolved rows, and raw bytes are hashed.
    def _mutate_body_accept(transform: Any) -> Any:
        def _wrapped(self: MemoryHandoff, row: Any) -> Any:
            resp = real_accept(self, row)
            key = (row.authorization_id, row.intent_kind)
            if key in self.index and isinstance(self.index[key].row.settle_body, str):
                self.index[key].row.settle_body = transform(self.index[key].row.settle_body)
            return resp
        return _wrapped

    _expect_patched_mismatch(
        monkeypatch, [(MemoryHandoff, "accept", _mutate_body_accept(json.loads))],
        record_file, cases=subset, match="settle_body must be str",
    )
    msg = _expect_patched_mismatch(
        monkeypatch, [(MemoryHandoff, "accept", _mutate_body_accept(lambda s: json.dumps(json.loads(s), sort_keys=True, indent=2)))],
        record_file, cases=subset,
    )
    assert "word:charge:1:exact" in msg and "memory_intent" in msg

    # Direct extraction checks on outbox rows: missing vs null, dict rejection, non-object JSON.
    done_missing = async_v1_answers._extract_outbox_row({"authorization_id": "a", "status": "done"})
    done_null = async_v1_answers._extract_outbox_row({"authorization_id": "a", "status": "done", "settle_body": None})
    assert done_missing is not None and "settle_body" not in done_missing
    assert done_null is not None and "settle_body" in done_null and done_null["settle_body"] is None
    for bad_row, pat in (
        ({"authorization_id": "a", "status": "pending"}, "missing settle_body"),
        ({"authorization_id": "a", "status": "pending", "settle_body": None}, "null settle_body"),
        ({"authorization_id": "a", "status": "pending", "settle_body": {"ok": 1}}, "settle_body must be str"),
        ({"authorization_id": "a", "status": "pending", "settle_body": "[1,2]"}, "must decode to dict"),
    ):
        with pytest.raises(AssertionError, match=pat):
            async_v1_answers._extract_outbox_row(bad_row)


def test_answers_observer_isolation_headers_and_layout_regressions(
    corpus: tuple[async_v1.AsyncV1Case, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Verify SETTLES isolation, content type/length/raw-bytes/repeated headers, and lead key ordering."""
    base = next(c for c in corpus if c.tag == "baseline")
    seeded_sig = async_v1.signature_of(base)

    # Nit 1: pre-existing pending counts in shape_counts.SETTLES survive collection and observation.
    shape_counts.SETTLES.clear()
    shape_counts.SETTLES.add(seeded_sig)
    try:
        recs = _collect([base])
        assert shape_counts.SETTLES.pending() == {seeded_sig: 1}
        with observe_count_point() as observed:
            shape_counts.SETTLES.add(seeded_sig)
            assert observed == []
        assert shape_counts.SETTLES.pending() == {seeded_sig: 1}
    finally:
        shape_counts.SETTLES.clear()

    # Nit 3: lead keys appear first and tally_delta is omitted after verification.
    rec_file = async_v1_answers.write_answers(recs, tmp_path / "nit_answers.jsonl")
    line = rec_file.read_text(encoding="utf-8").splitlines()[0]
    assert line.startswith('{"id":"baseline","group":"counted","status":202,"handoff":"memory","booked_by":"none",')
    assert '"tally_delta"' not in line

    # Nit 2a/2b/2c: Content-Type, raw JSON key order, mismatched Content-Length, repeated header order.
    real_resp = handler.response

    def _wrap_resp(mutate: Any) -> Any:
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            resp = real_resp(*args, **kwargs)
            mutate(resp)
            return resp
        return _wrapped

    def _reorder_json(resp: Any) -> None:
        obj = json.loads(bytes(resp.body))
        new_bytes = json.dumps({"data": dict(reversed(list(obj["data"].items())))}, separators=(",", ":")).encode("utf-8")
        assert new_bytes != bytes(resp.body)
        resp.body = new_bytes
        resp.headers["content-length"] = str(len(new_bytes))

    assert "content_type" in _expect_patched_mismatch(
        monkeypatch, [(handler, "response", _wrap_resp(lambda r: r.headers.__setitem__("content-type", "text/plain")))],
        rec_file, cases=[base],
    )
    assert "body_raw_sha256" in _expect_patched_mismatch(
        monkeypatch, [(handler, "response", _wrap_resp(_reorder_json))], rec_file, cases=[base],
    )
    with monkeypatch.context() as mp:
        mp.setattr(handler, "response", _wrap_resp(lambda r: r.headers.__setitem__("content-length", "999999")))
        with pytest.raises(AssertionError):
            _collect([base])
    with monkeypatch.context() as mp:
        mp.setattr(handler, "response", _wrap_resp(lambda r: (r.headers.append("X-Dup", "second"), r.headers.append("X-Dup", "first"))))
        dup_rec = _collect([base])[0]
    assert dup_rec["headers"] == [["x-dup", "second"], ["x-dup", "first"]]
    for mut in (
        lambda r: setattr(r, "raw_headers", [(k, v.decode("latin-1")) for k, v in r.raw_headers]),
        lambda r: setattr(r, "raw_headers", [(k.decode("latin-1"), v) for k, v in r.raw_headers]),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(handler, "response", _wrap_resp(mut))
            with pytest.raises(AssertionError, match="raw_headers entries must be"):
                _collect([base])
    for mut in (
        lambda r: setattr(r, "body", list(r.body)),
        lambda r: setattr(r, "body", bytearray(r.body)),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(handler, "response", _wrap_resp(mut))
            with pytest.raises(AssertionError, match="response body must be bytes"):
                _collect([base])
    for mut in (
        lambda r: setattr(r, "raw_headers", [(b"Content-Type" if k == b"content-type" else k, v) for k, v in r.raw_headers]),
        lambda r: setattr(r, "raw_headers", [(b"Content-Length" if k == b"content-length" else k, v) for k, v in r.raw_headers]),
        lambda r: setattr(r, "raw_headers", [*r.raw_headers, (b"X-Custom", b"1")]),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(handler, "response", _wrap_resp(mut))
            with pytest.raises(AssertionError, match="raw_headers names must be lowercase bytes"):
                _collect([base])

    # Nit: real application exception renderer produces HTTP error metadata and catches renderer mutations.
    refused_one = [async_v1.generate_refused_cases()[0]]
    refused_recs = _collect(refused=refused_one)
    assert refused_recs[0]["content_type"] == "application/json"
    err_file = async_v1_answers.write_answers(refused_recs, tmp_path / "err_answers.jsonl")
    orig_exc_handler: Any = app_main.app.exception_handlers[StarletteHTTPException]

    async def _altered_err_renderer(request: Any, exc: Any) -> Any:
        resp = await orig_exc_handler(request, exc)
        resp.headers["content-type"] = "text/plain"
        return resp

    with monkeypatch.context() as mp:
        mp.setitem(app_main.app.exception_handlers, StarletteHTTPException, _altered_err_renderer)
        with pytest.raises(AssertionError) as exc_info:
            _assert_match(err_file, refused=refused_one)
    assert "0 added, 0 removed, 1 changed" in str(exc_info.value) and "content_type" in str(exc_info.value)

    # Nit: suspending exception handler coroutine executes exactly once per rendered response.
    suspend_calls = [0]

    async def _suspending_err_renderer(request: Any, exc: Any) -> Any:
        suspend_calls[0] += 1
        await asyncio.sleep(0)
        return await orig_exc_handler(request, exc)

    with monkeypatch.context() as mp:
        mp.setitem(app_main.app.exception_handlers, StarletteHTTPException, _suspending_err_renderer)
        rendered_twice = _collect(refused=async_v1.generate_refused_cases()[:2])
    assert len(rendered_twice) == 2 and suspend_calls[0] == 2

    # Nit: isolated follow-up collectors leave fresh enabled globals untouched and free of instance attrs.
    fresh_refill, fresh_settle = refill_followups.RefillFollowUps(), settle_followups.SettleFollowUps()
    fresh_refill.enabled = fresh_settle.enabled = True
    with monkeypatch.context() as mp:
        mp.setattr(refill_followups, "FOLLOW_UPS", fresh_refill)
        mp.setattr(settle_followups, "SETTLE_FOLLOW_UPS", fresh_settle)
        _collect([base], states=True, faults=True)
        assert refill_followups.FOLLOW_UPS is fresh_refill and settle_followups.SETTLE_FOLLOW_UPS is fresh_settle
        assert fresh_refill.pending() == 0 and fresh_settle.pending() == 0
        assert "note" not in fresh_refill.__dict__ and "note_unplaced" not in fresh_refill.__dict__
        assert "note" not in fresh_settle.__dict__

    # Negative controls: invalid milestone representations (including iter(...) inside the best-effort boundary) fail outside note_followups.
    unconsumed_iter: Any = iter(("fixture-lab/billing-v1", "fixture-provider"))
    swallowed: list[Exception] = []
    for bad_milestone in (
        unconsumed_iter,
        ["fixture-lab/billing-v1", "fixture-provider"],
        ("fixture-lab/billing-v1",),
        ("fixture-lab/billing-v1", "fixture-provider", "extra"),
        (1, "fixture-provider"),
        ("fixture-lab/billing-v1", None),
    ):
        def _bad_note_followups(
            result: Any, seen: dict[str, Any], *, _bad: Any = bad_milestone,
        ) -> None:
            try:
                settle_followups.SETTLE_FOLLOW_UPS.note(
                    seen["claims"].key_id, result.row.workspace_id, result.row.authorization_id,
                    milestone=_bad,
                )
            except Exception as exc:
                swallowed.append(exc)

        with monkeypatch.context() as mp:
            mp.setattr(handler, "note_followups", _bad_note_followups)
            with pytest.raises(AssertionError, match="milestone must be a 2-tuple of str"):
                _collect([base])
    assert swallowed == []
    assert list(unconsumed_iter) == ["fixture-lab/billing-v1", "fixture-provider"]

    # Booking attribution control: ACTIVITY_PENDING after a request SETTLED commit (P:652) still attributes booked_by="request".
    sync_case = next(c for c in corpus if c.tag == "word:mode:sync")
    orig_typed_finalize = storage_gcp_authorize.typed_finalize_atomic
    seen_outcomes: list[str] = []
    orig_apply = settle_outbox_apply.apply_frozen_settle

    def _non_durable_activity_finalize(*args: Any, **kwargs: Any) -> dict[str, Any]:
        res = orig_typed_finalize(*args, **kwargs)
        return {**res, "activity_durable": False}

    def _capture_outcome(row: Any) -> Any:
        out = orig_apply(row)
        seen_outcomes.append(str(out))
        return out

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_authorize, "typed_finalize_atomic", _non_durable_activity_finalize)
        mp.setattr(SpannerGenerations, "_repair_durable_delivery", lambda _s, _g: False)
        mp.setattr(settle_outbox_apply, "apply_frozen_settle", _capture_outcome)
        p652_rec = _collect([sync_case])[0]
    assert seen_outcomes == [settle_outbox_apply.ApplyOutcome.ACTIVITY_PENDING]
    assert p652_rec["status"] == 200 and p652_rec["handoff"] == "sync" and p652_rec["booked_by"] == "request"

    # Leased terminal boot-binding control: no empty-boot error logged when replaying leased faults.
    fp_logger = logging.getLogger("trusted_router.fastpath")
    fp_errors: list[str] = []

    class _ErrHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno >= logging.ERROR:
                fp_errors.append(record.getMessage())

    err_handler = _ErrHandler()
    fp_logger.addHandler(err_handler)
    try:
        for fid in (
            "finish_leased_frontdoor_failed_parks_pending_row",
            "finish_leased_frontdoor_recorded_parks_pending_row",
            "finish_leased_frontdoor_recorded_no_outbox_row",
            "finish_leased_typed_finalize_unavailable",
        ):
            async_v1_answers.record_storage_fault(fid)
    finally:
        fp_logger.removeHandler(err_handler)
    assert fp_errors == [], fp_errors

    # Explicit booking-actor controls: unknown context fails loudly even if caught, unrelated store is ignored,
    # nested request/worker restores cleanly, and removing _apply_claimed wrapper still records worker when the
    # scripted interleaving enters _booking_actor("worker") explicitly.
    from tests.fakes.spanner import make_fake_store
    from trusted_router.services import settle_outbox_worker

    s1, db1 = make_fake_store(request_record_write_mode="typed")
    s2, db2 = make_fake_store(request_record_write_mode="typed")
    with monkeypatch.context() as mp:
        mp.setattr(
            storage_gcp_authorize, "typed_finalize_atomic",
            lambda _db, *_a, **_kw: {"outcome": storage_gcp_authorize.SettleOutcome.SETTLED},
        )
        with async_v1_answers._observe_money_bookings(target_store=s1, target_db=db1) as observed_other:
            storage_gcp_authorize.typed_finalize_atomic(db2, None, authorization_id="a", reservation_id="r")  # type: ignore[call-arg]
        assert observed_other == []
        swallowed_unknown: list[Exception] = []
        with pytest.raises(AssertionError, match="outside request or worker context"):
            with async_v1_answers._observe_money_bookings(target_store=s1, target_db=db1):
                try:
                    storage_gcp_authorize.typed_finalize_atomic(db1, None, authorization_id="a", reservation_id="r")  # type: ignore[call-arg]
                except Exception as exc:
                    swallowed_unknown.append(exc)
        assert len(swallowed_unknown) == 1
        with async_v1_answers._observe_money_bookings(target_store=s1, target_db=db1) as observed_nested:
            with async_v1_answers._booking_actor("request"):
                assert async_v1_answers._BOOKING_ACTOR.get() == "request"
                with pytest.raises(RuntimeError):
                    with async_v1_answers._booking_actor("worker"):
                        assert async_v1_answers._BOOKING_ACTOR.get() == "worker"
                        raise RuntimeError("boom")
                assert async_v1_answers._BOOKING_ACTOR.get() == "request"
                storage_gcp_authorize.typed_finalize_atomic(db1, None, authorization_id="a", reservation_id="r")  # type: ignore[call-arg]
        assert [b.actor for b in observed_nested] == ["request"]
        assert async_v1_answers._BOOKING_ACTOR.get() is None
        seen_drain_actors: list[str | None] = []
        mp.setattr(
            settle_outbox_drain, "drain_settle_outbox",
            lambda *_a, **_kw: seen_drain_actors.append(async_v1_answers._BOOKING_ACTOR.get()),
        )
        with async_v1_answers._booking_actor("request"):
            with async_v1_answers._observe_money_bookings(target_store=s1, target_db=db1):
                settle_outbox_drain.drain_settle_outbox(1)
            assert async_v1_answers._BOOKING_ACTOR.get() == "request"
        assert seen_drain_actors == ["worker"]

    # Removing _apply_claimed's module wrapper still attributes to worker because the scripted
    # interleaving in lookup_interleave_sync_refund_worker_apply_claimed enters _booking_actor("worker").
    without_worker = tuple(
        ep for ep in async_v1_answers._WORKER_ENTRY_POINTS if ep != (settle_outbox_worker, "_apply_claimed")
    )
    with monkeypatch.context() as mp:
        mp.setattr(async_v1_answers, "_WORKER_ENTRY_POINTS", without_worker)
        unwrapped_rec = async_v1_answers.record_storage_fault("lookup_interleave_sync_refund_worker_apply_claimed")
    assert unwrapped_rec["booked_by"] == "worker"

    # Pre-bound worker reference captured before observation cannot silently inherit "request":
    # neither inside _interleave_outbox_lookup nor from a raw lookup hook outside it is any
    # blanket request actor set, so the shared apply boundary rejects the claimed worker row
    # unless _booking_actor("worker") is entered (and still rejects explicit "request").
    bound_apply_claimed = settle_outbox_worker._apply_claimed
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    def _invoke_bound_refund_worker(
        *, explicit_actor: str | None, use_interleave: bool,
    ) -> dict[str, Any]:
        sc = async_v1_refused.prepare_replay_state_scenario(
            "outbox_sync_retry_resolves_pending_refund_intent",
            seed_reservation=seed_open_reservation_for_case,
            invoke=async_v1_answers._setup_invoke,
        )

        def _run_bound(row: Any) -> None:
            outbox = handler.spanner_settle_outbox()
            persisted = outbox.get(row.authorization_id, row.intent_kind)
            assert persisted is not None and persisted.status == "pending", persisted
            owner, lease_until = "drain-worker", "2099-01-01T00:00:00Z"
            assert outbox._claim_one(persisted, owner=owner, lease_until=lease_until) is True
            claimed = replace(persisted, lease_owner=owner, leased_until=lease_until)
            assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1) is True
            try:
                actor_ctx: Any = (
                    async_v1_answers._booking_actor(explicit_actor)
                    if explicit_actor is not None
                    else nullcontext()
                )
                with actor_ctx, async_v1_answers._observe_followups():
                    bound_apply_claimed(
                        outbox, claimed, (None, None), float("inf"), None, 0.0, sc.settings.service_surface,
                    )
            finally:
                settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

        if use_interleave:
            with async_v1_answers._interleave_outbox_lookup(after_hit=2, on_hit=_run_bound):
                return async_v1_answers._record_handle_call(
                    case_id="ctrl_bound_worker", group="fault", raw=sc.raw, kind=sc.kind, runtime=sc.runtime,
                    settings=sc.settings, synchronous=True, now=sc.now, store=sc.store, db=sc.db,
                )
        orig_get = SpannerSettleOutbox.get
        hits, busy = [0], [False]

        def _raw_get(self: Any, auth_id: str, kind: str) -> Any:
            row = orig_get(self, auth_id, kind)
            if not busy[0] and row is not None:
                hits[0] += 1
                if hits[0] == 2:
                    busy[0] = True
                    try:
                        _run_bound(row)
                    finally:
                        busy[0] = False
            return row

        with monkeypatch.context() as mp:
            mp.setattr(SpannerSettleOutbox, "get", _raw_get)
            return async_v1_answers._record_handle_call(
                case_id="ctrl_bound_worker", group="fault", raw=sc.raw, kind=sc.kind, runtime=sc.runtime,
                settings=sc.settings, synchronous=True, now=sc.now, store=sc.store, db=sc.db,
            )

    with pytest.raises(AssertionError, match="claimed worker row executed outside worker context"):
        _invoke_bound_refund_worker(explicit_actor=None, use_interleave=True)
    with pytest.raises(AssertionError, match="claimed worker row executed outside worker context"):
        _invoke_bound_refund_worker(explicit_actor=None, use_interleave=False)
    with pytest.raises(AssertionError, match="claimed worker row executed under request actor"):
        _invoke_bound_refund_worker(explicit_actor="request", use_interleave=False)
    assert _invoke_bound_refund_worker(explicit_actor="worker", use_interleave=True)["booked_by"] == "worker"

    # Leased mock front-door dispatch runs inline without spawning a fastpath-front-door worker thread.
    import threading

    orig_thread = threading.Thread

    def _no_frontdoor_thread(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("name") == "fastpath-front-door":
            raise AssertionError("fastpath-front-door thread spawned during deterministic corpus replay")
        return orig_thread(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(threading, "Thread", _no_frontdoor_thread)
        for fid in (
            "finish_leased_undecided_at_60s_parks",
            "finish_leased_frontdoor_failed_parks_pending_row",
            "finish_leased_frontdoor_recorded_parks_pending_row",
            "finish_leased_frontdoor_recorded_past_3h_errors",
            "finish_leased_frontdoor_recorded_no_outbox_row",
            "finish_leased_typed_finalize_unavailable",
            "finish_leased_paid_settle_finalizes",
            "finish_leased_paid_settle_sharded_finalizes",
            "finish_leased_paid_settle_cache_refresh_uses_booking_shard",
            "finish_leased_settle_closed_different_charge_finalizes",
            "finish_leased_settle_won_different_charge_finalizes",
            "finish_leased_settle_closed_released_finalizes",
            "finish_leased_settle_closed_pending_unknown_cost_parks",
            "finish_leased_settle_closed_reaped_snapshot_no_snapshot_finalizes",
            "finish_leased_refund_won_finalizes",
            "finish_leased_refund_won_preserves_prior_day_windows",
            "finish_leased_settle_won_refund_parks",
            "finish_leased_refund_closed_settled_parks",
            "finish_leased_settle_closed_refund_finalizes",
            "finish_leased_stream_closed_reaped_snapshot_finalizes",
            "finish_leased_reaped_snapshot_retry",
            "finish_leased_reaped_snapshot_retry_sibling_lookup_unavailable",
        ):
            async_v1_answers.record_storage_fault(fid)


def test_captured_drain_leased_reconciliation_booking_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Captured drain_settle_outbox and unattributed hook bookings never inherit request actor."""
    from trusted_router import config as tr_config
    from trusted_router import stage_d
    from trusted_router.routes.internal import gateway as internal_gateway
    from trusted_router.services import async_settle as async_settle_service
    from trusted_router.services import fastpath_settle
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
    from trusted_router.types import UsageType

    bound_drain = settle_outbox_drain.drain_settle_outbox
    bound_reconcile = fastpath_settle.reconcile_reaped

    def _prepare_streamed_leased() -> tuple[Any, Any, Any, Any, bytes, Any]:
        leased_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={"streamed": True},
            fixture="outbox",
            tag="ctrl:captured_drain_leased_reap",
        )
        raw_case = leased_case.wire_bytes()
        rt = leased_case.handler_runtime()
        stg = async_v1_refused.make_settings(
            async_settle_handoff_mode="outbox",
            fastpath_pilot_workspaces=async_v1.WORKSPACE_ID,
            async_settle_fastpath_overlap_workspaces=async_v1.WORKSPACE_ID,
        )
        parsed = handler.parse(raw_case)
        cand = parsed.snapshot.candidates[0]
        ep = async_v1.make_endpoint(
            prompt_convention=cand.prompt_convention,
            prompt_price=cand.rates.input_micro_per_million,
            completion_price=cand.rates.output_micro_per_million,
            endpoint_id=cand.endpoint_id,
            model_id=cand.model_id,
        )
        store, db, _ = seed_open_reservation_for_case(
            leased_case, runtime=rt, settings=stg,
            fastpath_envelope="sealed-overlap", fastpath_end_of_life="2099-01-01T00:00:00Z",
            stage_d_boot_kid="boot-corpus-v1",
            pricing_snapshot=stage_d.canonical_pricing_snapshot(stage_d.endpoint_pricing_document((ep,))),
            stage_d_reason="ok",
            stage_d_prompt_tokens=100,
            stage_d_max_output_tokens=100,
        )
        auth = store.get_gateway_authorization(async_v1.AUTH_ID)
        assert auth is not None
        projection = async_settle_service.snapshot_projection(
            authorization=auth, snapshot=parsed.snapshot, requested=parsed.observed,
            runtime=rt, settings=stg, now=async_v1.NOW,
        )
        assert projection.get("async_eligible") is True
        leased_raw = json.dumps(
            {**leased_case.body, "settlement_ticket": projection["settlement_ticket"]},
            separators=(",", ":"),
        ).encode("utf-8")
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        hb = store.heartbeat_gateway_typed(
            authorization_id=auth.id, seq=1, started_at=now_dt, selected_endpoint_id=cand.endpoint_id,
            usage={
                "input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0, "price_tier_input_tokens": 0, "reasoning_tokens": 0,
            },
            heartbeat_hash="hb-corpus-v1-seq1", stream=True, grace_seconds=60, now=now_dt,
        )
        assert hb.accepted is True and hb.running_micro == 70, hb
        db.reservations[async_v1.RESERVATION_ID]["expires_at"] = now_dt + dt.timedelta(seconds=60)
        db.gateway_authorizations[async_v1.AUTH_ID]["expires_at"] = now_dt + dt.timedelta(seconds=60)
        refreshed = store.get_gateway_authorization(async_v1.AUTH_ID)
        assert refreshed is not None
        assert db.settle_outbox == {}
        return store, db, rt, stg, leased_raw, refreshed

    def _run_with_first_miss(
        mode: str,
        *,
        strip_reconcile_wrappers: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        store, db, rt, stg, leased_raw, auth = _prepare_streamed_leased()
        fd_client = async_v1_answers._make_front_door_client(
            {"Status": "settled", "Outcome": "reaped_snapshot", "CostKnown": True, "Cost": 70},
        )
        orig_get = SpannerSettleOutbox.get
        orig_claim = SpannerSettleOutbox.claim
        misses, busy = [0], [False]
        info: dict[str, Any] = {"claimed": 0, "ran": False}

        def _counting_claim(self: Any, *args: Any, **kwargs: Any) -> Any:
            rows = orig_claim(self, *args, **kwargs)
            info["claimed"] += len(rows)
            return rows

        def _raw_get(self: Any, auth_id: str, kind: str) -> Any:
            row = orig_get(self, auth_id, kind)
            if not busy[0] and row is None:
                misses[0] += 1
                if misses[0] == 1:
                    busy[0] = True
                    try:
                        info["ran"] = True
                        if mode == "bound_drain":
                            bound_drain(10, settings=stg)
                        elif mode == "bound_reconcile":
                            bound_reconcile(
                                fd_client, store, auth.id,
                                now=dt.datetime.fromtimestamp(async_v1.NOW + 61, dt.UTC),
                                grace_seconds=stg.heartbeat_grace_seconds,
                            )
                        elif mode == "raw_finalize":
                            store.typed_finalize_leased_result(
                                auth.id, success=True, actual_microdollars=70,
                                selected_usage_type=UsageType.CREDITS, generation=None,
                                authorization_snapshot=auth, outcome="reaped_snapshot",
                            )
                        elif mode == "raw_apply_unclaimed":
                            parsed_req = handler.parse(leased_raw)
                            claims = handler.verify(parsed_req, rt, "settle", async_v1.NOW + 61)
                            unclaimed = handler.intent(parsed_req, claims, handler.price(parsed_req))
                            settle_outbox_apply.apply_frozen_settle(unclaimed)
                        after_auth = store.get_gateway_authorization(auth.id)
                        info["settled_before_return"] = bool(after_auth is not None and after_auth.settled)
                        info["outcome_before_return"] = getattr(after_auth, "finalization_outcome", None)
                        info["cost_before_return"] = getattr(after_auth, "finalized_cost_microdollars", None)
                    finally:
                        busy[0] = False
            return row

        with monkeypatch.context() as mp:
            if strip_reconcile_wrappers:
                reconcile_eps = {
                    (settle_outbox_drain, "_reconcile_leased"),
                    (fastpath_settle, "reconcile_reaped_leases"),
                    (fastpath_settle, "reconcile_reaped"),
                }
                mp.setattr(
                    async_v1_answers,
                    "_WORKER_ENTRY_POINTS",
                    tuple(ep for ep in async_v1_answers._WORKER_ENTRY_POINTS if ep not in reconcile_eps),
                )
            mp.setattr(tr_config, "get_settings", lambda: stg)
            mp.setattr(internal_gateway, "_fastpath_front_door", lambda _settings: fd_client)
            mp.setattr(SpannerSettleOutbox, "claim", _counting_claim)
            mp.setattr(SpannerSettleOutbox, "get", _raw_get)
            rec = async_v1_answers._record_handle_call(
                case_id=f"ctrl_{mode}", group="fault", raw=leased_raw, kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW + 61,
                store=store, db=db,
            )
        return rec, info

    # Captured drain invoked outside _interleave_outbox_lookup establishes worker at leased reconciliation.
    rec, info = _run_with_first_miss("bound_drain")
    assert info == {
        "claimed": 0,
        "ran": True,
        "settled_before_return": True,
        "outcome_before_return": "reaped_snapshot",
        "cost_before_return": 70,
    }, info
    assert rec["status"] == 200
    assert rec["booked_by"] == "worker"
    assert len(rec["count_calls"]) == 1
    assert rec["authorization"]["finalization_outcome"] == "reaped_snapshot"
    assert rec["reservation"]["key_usage"] == 70

    # Even with all reconciliation worker wrappers removed, or when calling a captured reconcile_reaped,
    # direct typed_finalize_leased_result, or apply_frozen_settle(unclaimed) from a raw hook, the
    # observer refuses to attribute the booking to the enclosing request.
    with pytest.raises(AssertionError, match="outside request or worker context"):
        _run_with_first_miss("bound_drain", strip_reconcile_wrappers=True)
    for bad_mode in ("bound_reconcile", "raw_finalize", "raw_apply_unclaimed"):
        with pytest.raises(AssertionError, match="outside request or worker context"):
            _run_with_first_miss(bad_mode)

    # A hook invoked inside forward_terminal (while handler.finish is on the stack) cannot inherit request.
    store, db, rt, stg, leased_raw, auth = _prepare_streamed_leased()
    fd_client = async_v1_answers._make_front_door_client(
        {"Status": "settled", "Outcome": "reaped_snapshot", "CostKnown": True, "Cost": 70},
    )
    orig_forward = fastpath_settle.forward_terminal

    def _forward_with_raw_finalize(*args: Any, **kwargs: Any) -> Any:
        bound_reconcile(
            fd_client, store, auth.id,
            now=dt.datetime.fromtimestamp(async_v1.NOW + 61, dt.UTC),
            grace_seconds=stg.heartbeat_grace_seconds,
        )
        return orig_forward(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(tr_config, "get_settings", lambda: stg)
        mp.setattr(internal_gateway, "_fastpath_front_door", lambda _settings: fd_client)
        mp.setattr(fastpath_settle, "forward_terminal", _forward_with_raw_finalize)
        with pytest.raises(AssertionError, match="outside request or worker context"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_forward_hook", group="fault", raw=leased_raw, kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW + 61,
                store=store, db=db,
            )


def test_ordinary_reaper_booking_attribution_and_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ordinary reservation reaper books as worker and validates terminal_at against the reap clock."""
    from trusted_router import config as tr_config
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    bound_drain = settle_outbox_drain.drain_settle_outbox
    target_now = async_v1.NOW + 61
    expected_ts = dt.datetime.fromtimestamp(target_now, dt.UTC)

    def _run_reap(
        *,
        with_heartbeat: bool,
        mode: str,
        bad_reap_now: dt.datetime | None = None,
    ) -> tuple[dict[str, Any], Any, dict[str, Any]]:
        store, db, rt, stg, raw = async_v1_answers._prepare_ordinary_stream_reap_fixture(
            with_heartbeat=with_heartbeat, tag=f"ctrl:ordinary_reap:{mode}:{with_heartbeat}",
        )
        orig_get = SpannerSettleOutbox.get
        orig_reap_result = storage_gcp_authorize.reap_expired_reservations_result
        misses, busy = [0], [False]
        info: dict[str, Any] = {}

        def _raw_get(self: Any, auth_id: str, kind: str) -> Any:
            row = orig_get(self, auth_id, kind)
            if not busy[0] and row is None:
                misses[0] += 1
                if misses[0] == 1:
                    busy[0] = True
                    try:
                        if mode == "bound_drain":
                            info["drain"] = bound_drain(10, reap_snapshot_booking_enabled=True, settings=stg)
                        elif mode == "raw_finalize":
                            storage_gcp_authorize._finalize_reaped_reservation_atomic(
                                store._database, store._param_types,
                                reservation_id=async_v1.RESERVATION_ID,
                                reap_now=expected_ts,
                                guard_outbox=True,
                                snapshot_booking_enabled=True,
                                operational_analytics_outbox=None,
                            )
                    finally:
                        busy[0] = False
            return row

        with monkeypatch.context() as mp:
            if bad_reap_now is not None:
                mp.setattr(
                    storage_gcp_authorize,
                    "reap_expired_reservations_result",
                    lambda db_arg, pt_arg, **kw: orig_reap_result(db_arg, pt_arg, **{**kw, "now": bad_reap_now}),
                )
            mp.setattr(tr_config, "get_settings", lambda: stg)
            mp.setattr(SpannerSettleOutbox, "get", _raw_get)
            rec = async_v1_answers._record_handle_call(
                case_id=f"ctrl_ord_reap_{mode}", group="fault", raw=raw, kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=target_now, store=store, db=db,
            )
        return rec, db, info

    rec_paid, db_paid, info_paid = _run_reap(with_heartbeat=True, mode="bound_drain")
    assert info_paid["drain"]["claimed"] == 0 and info_paid["drain"]["reaped"] == 1
    assert rec_paid["status"] == 200 and rec_paid["booked_by"] == "worker" and rec_paid["charge"] == 70
    assert rec_paid["authorization"]["finalization_outcome"] == "reaped_snapshot"
    assert db_paid.gateway_authorizations[async_v1.AUTH_ID]["terminal_at"] == expected_ts
    assert db_paid.reservations[async_v1.RESERVATION_ID]["terminal_at"] == expected_ts
    gen_row = next(iter(db_paid.generation_records.values()))
    assert gen_row["terminal_at"] == expected_ts

    rec_zero, db_zero, info_zero = _run_reap(with_heartbeat=False, mode="bound_drain")
    assert info_zero["drain"]["claimed"] == 0 and info_zero["drain"]["reaped"] == 1
    assert rec_zero["status"] == 200 and rec_zero["booked_by"] == "worker" and rec_zero["charge"] == 0
    assert rec_zero["authorization"]["finalization_outcome"] == "refunded"
    assert "generation" not in rec_zero
    assert db_zero.gateway_authorizations[async_v1.AUTH_ID]["terminal_at"] == expected_ts
    assert db_zero.reservations[async_v1.RESERVATION_ID]["terminal_at"] == expected_ts

    # Direct _finalize_reaped_reservation_atomic inside a handler hook never inherits request actor.
    with pytest.raises(AssertionError, match="outside request or worker context"):
        _run_reap(with_heartbeat=True, mode="raw_finalize")

    # A reap timestamp outside the drain clock window is rejected.
    with pytest.raises(AssertionError, match="reap_timestamp"):
        _run_reap(with_heartbeat=True, mode="bound_drain", bad_reap_now=expected_ts.replace(year=2027))


def test_leased_sharded_key_fallback_and_window_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leased key extraction follows the selected shard, falls back to shard 0 if missing, and rejects cross-shard writes."""
    import threading

    from trusted_router import config as tr_config
    from trusted_router.routes.internal import gateway as internal_gateway
    from trusted_router.services import async_settle as async_settle_service
    from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE, leased_key_usage_shard

    def _run_sharded(*, drop_shard_6: bool = False, init_shard_0: bool = False, init_shard_6: bool = False) -> tuple[dict[str, Any], Any, str]:
        leased_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            fixture="outbox",
            tag="ctrl:leased_sharded",
        )
        rt = leased_case.handler_runtime()
        stg = async_v1_refused.make_settings(
            async_settle_handoff_mode="outbox",
            fastpath_pilot_workspaces=async_v1.WORKSPACE_ID,
            async_settle_fastpath_overlap_workspaces=async_v1.WORKSPACE_ID,
        )
        parsed = handler.parse(leased_case.wire_bytes())
        store, db, _ = seed_open_reservation_for_case(
            leased_case, runtime=rt, settings=stg,
            fastpath_envelope="sealed-overlap", fastpath_end_of_life="2099-01-01T00:00:00Z",
            stage_d_boot_kid="boot-corpus-v1",
        )
        auth = store.get_gateway_authorization(async_v1.AUTH_ID)
        assert auth is not None and leased_key_usage_shard(auth.id, 16) == 6
        async_v1_answers._configure_sharded_leased_key(store, db, auth.key_hash, 16)
        floors = spend_windows.window_floors(dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC))
        for flag, shard in ((init_shard_0, 0), (init_shard_6, 6)):
            if flag:
                db.typed[KEY_LIMIT_TABLE][(auth.key_hash, shard)].update(
                    day_start=floors["daily"], week_start=floors["weekly"], month_start=floors["monthly"],
                )
        if drop_shard_6:
            del db.typed[KEY_LIMIT_TABLE][(auth.key_hash, 6)]
        projection = async_settle_service.snapshot_projection(
            authorization=auth, snapshot=parsed.snapshot, requested=parsed.observed,
            runtime=rt, settings=stg, now=async_v1.NOW,
        )
        leased_raw = json.dumps(
            {**leased_case.body, "settlement_ticket": projection["settlement_ticket"]},
            separators=(",", ":"),
        ).encode("utf-8")
        with async_v1_answers._swap_store(store):
            r_acc, e_acc = async_v1_answers._setup_invoke(leased_raw, kind="settle", runtime=rt, settings=stg, now=async_v1.NOW)
        assert e_acc is None and r_acc is not None and r_acc.status_code == 202
        fd_client = async_v1_answers._make_front_door_client(
            {"Status": "won", "Kind": "settle", "Charge": 75, "Outcome": "", "Cost": 0, "CostKnown": False},
        )
        orig_thread = threading.Thread

        def _no_cache_or_fd_thread(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("name") in ("fastpath-front-door", "leased-key-usage"):
                raise AssertionError(f"unexpected thread {kwargs.get('name')!r} during warmed leased settle")
            return orig_thread(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(threading, "Thread", _no_cache_or_fd_thread)
            mp.setattr(tr_config, "get_settings", lambda: stg)
            mp.setattr(internal_gateway, "_fastpath_front_door", lambda _settings: fd_client)
            rec = async_v1_answers._record_handle_call(
                case_id="ctrl_leased_sharded", group="fault", raw=leased_raw, kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store, db=db,
            )
        return rec, db, auth.key_hash

    # Pre-initialized shard 0 must not hide shard 6 usage.
    rec_init0, db_init0, kh = _run_sharded(init_shard_0=True)
    assert rec_init0["reservation"]["key_shard"] == 0
    assert rec_init0["reservation"]["key_usage_shard"] == 6
    assert rec_init0["reservation"]["key_usage"] == 75
    assert db_init0.typed[KEY_LIMIT_TABLE][(kh, 0)]["usage"] == 0
    assert db_init0.typed[KEY_LIMIT_TABLE][(kh, 6)]["usage"] == 75

    # Missing shard 6 falls back to shard 0, where strict window checks apply.
    rec_fb, db_fb, kh_fb = _run_sharded(drop_shard_6=True)
    assert rec_fb["reservation"]["key_shard"] == 0
    assert "key_usage_shard" not in rec_fb["reservation"]
    assert rec_fb["reservation"]["key_usage"] == 75
    assert rec_fb["reservation"]["key_day_start"] == "2026-10-06T00:00:00Z"
    assert db_fb.typed[KEY_LIMIT_TABLE][(kh_fb, 0)]["usage"] == 75

    # Dropping shard 6's release fails loudly when uninitialized and changes key_usage to 0 when initialized.
    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_authorize, "_release_key_or_skip_deleted", lambda *_a, **_kw: (0, None))
        with pytest.raises(AssertionError, match="missing window start"):
            _run_sharded()
        rec_zero, _, _ = _run_sharded(init_shard_6=True)
        assert rec_zero["reservation"]["key_usage"] == 0


def test_commit_observer_captures_money_commit_before_post_lock_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Worker completion right after _try_commit releases _commit_lock cannot taint the money commit."""
    import contextvars

    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={},
        fixture="outbox",
        tag="ctrl:post_lock_worker_completion",
    )
    raw = case.wire_bytes()
    rt, stg = case.handler_runtime(), case.handler_settings()
    store, db, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    with async_v1_answers._swap_store(store):
        r_acc, e_acc = async_v1_answers._setup_invoke(raw, runtime=rt, settings=stg, now=async_v1.NOW)
    assert e_acc is None and r_acc is not None and r_acc.status_code == 202

    orig_try_commit = db._try_commit
    fired = [False]
    worker_runs = [0]
    seen_events: list[Any] = []

    def _run_worker_completion() -> None:
        outbox = SpannerSettleOutbox(db, store._param_types)
        pending = outbox.get(async_v1.AUTH_ID, "settle")
        assert pending is not None and pending.status == "pending", pending
        async_v1_answers._drain_complete_outbox_row(outbox, pending)
        worker_runs[0] += 1

    def _wrapped_try_commit(txn: Any) -> bool:
        committed = orig_try_commit(txn)
        if (
            committed
            and not fired[0]
            and db.reservations[async_v1.RESERVATION_ID]["settled"] is True
            and db.settle_outbox[(async_v1.AUTH_ID, "settle")]["status"] == "pending"
            and db.gateway_authorizations[async_v1.AUTH_ID]["terminal_at"] is None
            and db.reservations[async_v1.RESERVATION_ID]["terminal_at"] is None
        ):
            fired[0] = True
            contextvars.Context().run(_run_worker_completion)
        return committed

    with monkeypatch.context() as mp, db.observe_commits(seen_events.append):
        mp.setattr(db, "_try_commit", _wrapped_try_commit)
        rec = async_v1_answers._record_handle_call(
            case_id="ctrl_post_lock_worker", group="fault", raw=raw, kind="settle",
            runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store, db=db,
        )

    assert worker_runs[0] == 1
    assert rec["status"] == 200 and rec["charge"] == 75
    assert len(rec["count_calls"]) == 1
    assert rec["booked_by"] == "request"
    assert db.settle_outbox[(async_v1.AUTH_ID, "settle")]["status"] == "done"
    seqs = [ev.seq for ev in seen_events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs) and len(seqs) >= 2
    typed_ev = next(ev for ev in seen_events if ev.owner == "typed_finalize")
    mark_ev = next(ev for ev in seen_events if ev.owner == "outbox_mark")
    assert typed_ev.seq < mark_ev.seq
    assert typed_ev.post_state["gateway_authorizations"][async_v1.AUTH_ID]["terminal_at"] is None
    assert typed_ev.post_state["reservations"][async_v1.RESERVATION_ID]["terminal_at"] is None
    assert mark_ev.post_state["settle_outbox"][(async_v1.AUTH_ID, "settle")]["status"] == "done"
    assert isinstance(mark_ev.post_state["gateway_authorizations"][async_v1.AUTH_ID]["terminal_at"], str)


def test_zero_estimate_clamp_and_gateway_request_id_preservation() -> None:
    """Zero-estimate helper clamps to 1 unless allow_zero_estimate=True; gateway_request_id must be preserved."""
    case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={},
        mode="sync",
        tag="ctrl:zero_estimate_and_rlog",
    )
    rt, stg = case.handler_runtime(), case.handler_settings()
    _st1, db1, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg, estimate_override=0)
    assert db1.reservations[async_v1.RESERVATION_ID]["credit_reserved_micro"] == 1
    assert db1.reservations[async_v1.RESERVATION_ID]["key_reserved_micro"] == 1
    _st2, db2, _ = seed_open_reservation_for_case(
        case, runtime=rt, settings=stg, estimate_override=0, allow_zero_estimate=True,
    )
    assert db2.reservations[async_v1.RESERVATION_ID]["credit_reserved_micro"] == 0
    assert db2.reservations[async_v1.RESERVATION_ID]["key_reserved_micro"] == 0
    with pytest.raises(AssertionError, match="allow_zero_estimate requires estimate_override=0"):
        seed_open_reservation_for_case(case, runtime=rt, settings=stg, estimate_override=5, allow_zero_estimate=True)

    rid = "rlog_" + "1" * 32
    other_rid = "rlog_" + "2" * 32
    base_payload = {
        "id": "a1", "workspace_id": "w1", "key_hash": "k1", "credit_reservation_id": "r1",
        "settled": True, "finalization_outcome": "settled", "finalized_cost_microdollars": 75,
        "gateway_request_id": rid,
    }
    row = {
        "authorization_id": "a1", "workspace_id": "w1", "key_hash": "k1", "reservation_id": "r1",
        "settled": True, "finalization_outcome": "settled", "finalized_cost_microdollars": 75,
        "gateway_request_id": rid, "payload": json.dumps(base_payload), "terminal_at": None,
    }
    fake_db = SimpleNamespace(gateway_authorizations={"a1": dict(row)})
    extracted = async_v1_answers._extract_authorization(fake_db, "a1", expected_gateway_request_id=rid)
    assert extracted is not None and extracted["gateway_request_id"] == rid
    for mutated, expected_pre in ((None, rid), (other_rid, rid), (rid, None)):
        mut_payload = {**base_payload, "gateway_request_id": mutated}
        fake_db.gateway_authorizations["a1"] = {**row, "gateway_request_id": mutated, "payload": json.dumps(mut_payload)}
        with pytest.raises(AssertionError, match="gateway_request_id changed"):
            async_v1_answers._extract_authorization(fake_db, "a1", expected_gateway_request_id=expected_pre)


def test_handler_enqueue_owned_and_rejects_credit_timestamp_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Handler enqueues (including retries) carry distinct tags and fail on hidden credit writes."""
    from tests.terminal_corpus import _async_v1_test_helpers
    from trusted_router import storage_gcp_async_settle, storage_gcp_credit_debt, storage_models
    from trusted_router.storage_gcp_counters import (
        CREDIT_BALANCE_COLUMNS,
        CREDIT_BALANCE_TABLE,
        credit_balance_seed_rows,
    )

    def _collect_enqueue_owners(fault_id: str) -> list[str | None]:
        owners: list[str | None] = []
        orig_observe = async_v1_answers.make_fake_store

        def _tracking_store(*args: Any, **kwargs: Any) -> Any:
            store, db = orig_observe(*args, **kwargs)
            db._commit_observers.append(
                lambda ev: owners.append(ev.owner)
                if any(op[0] == "insert_settle_outbox" for op in ev.writes)
                else None
            )
            return store, db

        with monkeypatch.context() as mp:
            mp.setattr(async_v1_answers, "make_fake_store", _tracking_store)
            mp.setattr(_async_v1_test_helpers, "make_fake_store", _tracking_store)
            async_v1_answers.record_storage_fault(fault_id)
        return owners

    # J:609 and retry path must both commit as owned handler enqueues.
    assert _collect_enqueue_owners("outbox_enqueue_commit_elapsed_499ms") == ["tr_async_settle_enqueue"]
    assert _collect_enqueue_owners("outbox_enqueue_uncertain_commit_retry_succeeds") == ["tr_async_settle_enqueue"]
    assert _collect_enqueue_owners("outbox_enqueue_uncertain_commit_lost_reply") == ["tr_async_settle_enqueue"]
    # Competing interleaved enqueue must stay unowned.
    assert _collect_enqueue_owners("outbox_already_exists_duplicate_race") == [None]

    # Refund enqueue gets its distinct tag.
    refund_case = async_v1.build_case(
        raw_usage={"input_tokens": 0, "output_tokens": 0}, observed={}, kind="refund", fixture="outbox",
        tag="ctrl:refund_enqueue_owner",
    )
    r_rt, r_stg = refund_case.handler_runtime(), refund_case.handler_settings()
    r_store, r_db, _ = seed_open_reservation_for_case(refund_case, runtime=r_rt, settings=r_stg)
    r_events: list[Any] = []
    with r_db.observe_commits(r_events.append):
        r_rec = async_v1_answers._record_handle_call(
            case_id="ctrl_refund_enqueue_owner", group="fault", raw=refund_case.wire_bytes(), kind="refund",
            runtime=r_rt, settings=r_stg, synchronous=False, now=async_v1.NOW, store=r_store, db=r_db,
        )
    assert r_rec["status"] == 202
    assert [ev.owner for ev in r_events] == ["tr_async_refund_enqueue"]

    # Zero-delta _MOVE_SQL with a year-2000 updated_at inside handler enqueue fails loudly.
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox",
        tag="ctrl:enqueue_move_sql_2000",
    )
    rt, stg = case.handler_runtime(), case.handler_settings()

    def _seed_stamped_credit(st: Any, d: Any, ws: str) -> None:
        st._write_entity("workspace", ws, storage_models.Workspace(id=ws, name="corpus", owner_user_id="owner-corpus-v1"))
        with d.batch() as batch:
            batch.insert_or_update(
                table=CREDIT_BALANCE_TABLE, columns=CREDIT_BALANCE_COLUMNS,
                values=credit_balance_seed_rows(ws, 0, None, shard_count=1),
            )
        assert st.credit_workspace_typed_direct(
            ws, 150, "evt_stamp_ctrl_v1",
            provenance=storage_models.CreditProvenance("checkout", "stripe", "pi_stamp_ctrl_v1", now_dt),
            payment_amount_microdollars=150, currency="usd",
        ) is True

    store, db, _ = seed_open_reservation_for_case(
        case, runtime=rt, settings=stg, initial_credits=0, before_authorize=_seed_stamped_credit,
    )
    orig_batch_dml = storage_gcp_async_settle.execute_batch_dml

    def _batch_plus_move(tx: Any, statements: Any, counts: Any, **kwargs: Any) -> Any:
        res = orig_batch_dml(tx, statements, counts, **kwargs)
        pt = store._param_types
        updated = tx.execute_update(
            storage_gcp_credit_debt._MOVE_SQL,
            params={
                "delta": 0, "now": dt.datetime(2000, 1, 1, tzinfo=dt.UTC),
                "ws": async_v1.WORKSPACE_ID, "shard": 0, "before": 75,
            },
            param_types={
                "delta": pt.INT64, "now": pt.TIMESTAMP, "ws": pt.STRING, "shard": pt.INT64, "before": pt.INT64,
            },
        )
        assert updated == 1
        return res

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_async_settle, "execute_batch_dml", _batch_plus_move)
        with pytest.raises(AssertionError, match="credit updated_at written outside release_credit"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_enqueue_move_sql", group="fault", raw=case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=False, now=async_v1.NOW, store=store, db=db,
            )


def test_copied_context_abuse_demotion_before_first_money_commit_stays_unowned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An independent writer launched via copy_context().run on another thread must not inherit typed_finalize."""
    import contextvars
    import threading

    from trusted_router import storage_models
    from trusted_router.storage_gcp_counters import (
        CREDIT_BALANCE_COLUMNS,
        CREDIT_BALANCE_TABLE,
        credit_balance_seed_rows,
    )

    def _run(use_copied_context: bool) -> tuple[dict[str, Any], list[Any], int]:
        case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync",
            authorization_requirement=async_v1.AuthorizationRequirement(hold_relation="under"),
            tag=f"ctrl:abuse_before_commit_{use_copied_context}",
        )
        rt, stg = case.handler_runtime(), case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)

        def _seed(st: Any, d: Any, ws: str) -> None:
            st._write_entity("workspace", ws, storage_models.Workspace(id=ws, name="corpus", owner_user_id="owner-corpus-v1"))
            with d.batch() as batch:
                batch.insert_or_update(
                    table=CREDIT_BALANCE_TABLE, columns=CREDIT_BALANCE_COLUMNS,
                    values=credit_balance_seed_rows(ws, 0, None, shard_count=1),
                )
            with monkeypatch.context() as mp:
                mp.setattr(type(st), "_alert_unrecovered_principal", lambda *_a, **_kw: None)
                assert st.credit_workspace_typed_direct(
                    ws, 76, "evt_payment_corpus_v1",
                    provenance=storage_models.CreditProvenance("checkout", "stripe", "pi_corpus_v1", now_dt),
                    payment_amount_microdollars=76, currency="usd",
                ) is True

        store, db, _ = seed_open_reservation_for_case(
            case, runtime=rt, settings=stg, initial_credits=0, before_authorize=_seed,
        )
        with monkeypatch.context() as mp:
            mp.setattr(type(store), "_alert_unrecovered_principal", lambda *_a, **_kw: None)
            adv = store.record_adverse_trust_event(storage_models.AdverseTrustEvent(
                event_id="evt_refund_corpus_v1", provider="stripe", kind="refund",
                adverse_ref="re_corpus_v1", original_payment_ref="pi_corpus_v1",
                amount_micro=1, provider_subtype="charge.refund.updated", lifecycle_status="succeeded",
                occurred_at=now_dt, provider_ordering_watermark="00000000000000000001:evt_refund_corpus_v1",
                payload="{}",
            ))
        assert adv.outcome == "applied" and adv.unrecovered_micro == 1

        orig_try_commit = db._try_commit
        fired = [False]
        errors: list[BaseException] = []
        seen: list[Any] = []

        def _demote() -> None:
            try:
                assert store.record_workspace_abuse_and_demote(
                    async_v1.WORKSPACE_ID, abuse_ref="abuse-corpus-v1",
                    operator_identity="operator-corpus-v1", reason="policy_abuse",
                ) is True
            except BaseException as exc:
                errors.append(exc)

        def _wrapped_try_commit(txn: Any) -> bool:
            if not fired[0] and txn.owner == "typed_finalize":
                fired[0] = True
                ctx = contextvars.copy_context() if use_copied_context else contextvars.Context()
                t = threading.Thread(target=ctx.run, args=(_demote,))
                t.start()
                t.join(timeout=10)
                assert not t.is_alive() and not errors, errors
            return orig_try_commit(txn)

        aborts_before = db.aborts
        with monkeypatch.context() as mp, db.observe_commits(seen.append):
            mp.setattr(db, "_try_commit", _wrapped_try_commit)
            rec = async_v1_answers._record_handle_call(
                case_id="ctrl_abuse_ctx", group="fault", raw=case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store, db=db,
            )
        assert fired[0] is True
        return rec, seen, db.aborts - aborts_before

    for copied in (True, False):
        rec, seen, aborts = _run(copied)
        assert aborts >= 1, copied
        assert rec["status"] == 200 and rec["charge"] == 75 and len(rec["count_calls"]) == 1
        assert rec["reservation"]["billing_pause_causes"] == ["abuse"]
        assert rec["reservation"]["pause_epoch"] == 3
        credit_events = [
            ev for ev in seen
            if any(op[0] in ("update_typed", "insert_typed_dml") and op[1] == CREDIT_BALANCE_TABLE for op in ev.writes)
        ]
        assert [ev.owner for ev in credit_events] == [None, "typed_finalize"], (copied, [ev.owner for ev in seen])


def test_conservation_checked_per_owned_commit_and_detects_unexplained_changes() -> None:
    """Independent top-up and grant interleavings pass; non-conserving owned commits and direct DB edits fail."""
    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE

    topup_rec = async_v1_answers.record_storage_fault("finish_credit_independent_checkout_topup_during_lookup")
    grant_rec = async_v1_answers.record_storage_fault("finish_credit_independent_operator_grant_during_lookup")
    for rec in (topup_rec, grant_rec):
        assert rec["status"] == 200 and rec["charge"] == 75 and len(rec["count_calls"]) == 1
        assert rec["reservation"]["credit_total_credits"] == 160
        assert rec["reservation"]["credit_total_usage"] == 75
        assert rec["reservation"]["credit_reserved"] == 0
        assert rec["reservation"]["actual_micro"] == 75
    assert [c["event_id"] for c in topup_rec["reservation"]["payment_claims"]] == ["evt_topup_lookup_corpus_v1"]
    assert "payment_claims" not in grant_rec["reservation"]

    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    pre_cr = {0: {
        "total_credits": 150, "total_usage": 0, "reserved": 75,
        "in_debt": False, "billing_pause_causes": [], "pause_epoch": 0, "updated_at": None,
    }}
    post_cr_bad = {**pre_cr[0], "total_credits": 155, "total_usage": 75, "reserved": 0}
    bad_db = SimpleNamespace(
        reservations={"r1": {"workspace_id": "w1", "credit_shard": 0}},
        typed={CREDIT_BALANCE_TABLE: {("w1", 0): dict(post_cr_bad)}, "tr_trust_event": {}},
    )
    bad_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="typed_finalize",
        credit_pre={("w1", 0): dict(pre_cr[0])},
        credit_post={("w1", 0): dict(post_cr_bad)},
        release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 0, 75, 75, (t0, t0)),),
    )
    with pytest.raises(AssertionError, match="credit total not conserved"):
        async_v1_answers._verify_credit_updated_at(
            bad_db, res_id="r1", pre_credit_rows=pre_cr, pre_payment_claims={},
            case_id="ctrl_bad_conserve", commits=[bad_commit],
        )
    # Unexplained payment claim inserted without an observed commit must fail final-state consistency.
    claim_db = SimpleNamespace(
        reservations={"r1": {"workspace_id": "w1", "credit_shard": 0}},
        typed={
            CREDIT_BALANCE_TABLE: {("w1", 0): dict(pre_cr[0])},
            "tr_trust_event": {("w1", "evt_ghost"): {
                "kind": "payment", "recovered_micro": 0, "unrecovered_micro": 0, "recovery_target": 0, "debit_status": None,
            }},
        },
    )
    with pytest.raises(AssertionError, match="payment claim set changed without commit"):
        async_v1_answers._verify_credit_updated_at(
            claim_db, res_id="r1", pre_credit_rows=pre_cr, pre_payment_claims={},
            case_id="ctrl_ghost_claim", commits=[],
        )


def test_overwritten_pending_outbox_enqueue_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """When a worker resolves a handler-owned pending intent, the inserted due time and body hash stay recorded."""
    from trusted_router import storage_gcp_async_settle

    base_617 = async_v1_answers.record_storage_fault("outbox_enqueue_uncertain_commit_worker_settled")
    assert base_617["status"] == 200 and base_617["outbox_row"]["status"] == "done"
    assert base_617["outbox_row"]["settle_body"] is None
    assert base_617["outbox_row"]["next_attempt_at"] is None
    enq = base_617["enqueued_outbox_row"]
    assert enq["status"] == "pending"
    assert enq["next_attempt_at"] == "2026-10-06T00:00:01Z"
    assert isinstance(enq["settle_body_raw_sha256"], str) and len(enq["settle_body_raw_sha256"]) == 64

    base_635 = async_v1_answers.record_storage_fault("outbox_reservation_not_open_worker_settled")
    assert "enqueued_outbox_row" in base_635 and base_635["enqueued_outbox_row"]["status"] == "pending"

    # Unmodified pending enqueue and unowned competing enqueue do not emit enqueued_outbox_row.
    base_609 = async_v1_answers.record_storage_fault("outbox_enqueue_commit_elapsed_499ms")
    assert "enqueued_outbox_row" not in base_609
    raced = async_v1_answers.record_storage_fault("outbox_already_exists_duplicate_race")
    assert "enqueued_outbox_row" not in raced

    orig_insert_stmts = storage_gcp_async_settle.intent_insert_statements

    # Control 1: change only the pending INSERT's next_attempt_at binding to 2099.
    def _due_2099(*args: Any, **kwargs: Any) -> Any:
        stmts = orig_insert_stmts(*args, **kwargs)
        sql, params, ptypes = stmts[0]
        return [(sql, {**params, "next_attempt_at": "2099-01-01T00:00:00Z"}, ptypes), *stmts[1:]]

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_async_settle, "intent_insert_statements", _due_2099)
        mut_due = async_v1_answers.record_storage_fault("outbox_enqueue_uncertain_commit_worker_settled")
    assert mut_due["enqueued_outbox_row"]["next_attempt_at"] == "2099-01-01T00:00:00Z"
    assert async_v1_answers._serialize_record(mut_due) != async_v1_answers._serialize_record(base_617)

    # Control 2: append one trailing space to settle_body (same JSON meaning, different raw bytes).
    def _body_space(*args: Any, **kwargs: Any) -> Any:
        stmts = orig_insert_stmts(*args, **kwargs)
        sql, params, ptypes = stmts[0]
        return [(sql, {**params, "settle_body": str(params["settle_body"]) + " "}, ptypes), *stmts[1:]]

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_async_settle, "intent_insert_statements", _body_space)
        mut_body = async_v1_answers.record_storage_fault("outbox_enqueue_uncertain_commit_worker_settled")
    assert mut_body["enqueued_outbox_row"]["settle_body"] == enq["settle_body"]
    assert mut_body["enqueued_outbox_row"]["settle_body_raw_sha256"] != enq["settle_body_raw_sha256"]
    assert async_v1_answers._serialize_record(mut_body) != async_v1_answers._serialize_record(base_617)


def test_refund_availability_witness_separating_controls_and_param_matcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each of the two unavailable operations on the unmarked refund witness is separately observable."""
    from trusted_router import storage_gcp_counter_dml, storage_gcp_credit_debt
    from trusted_router.storage_errors import StoreUnavailable

    # Separating controls: each single fault leaves the unchanged refund at 200/0.
    base_refund = async_v1_answers.record_storage_fault(
        "finish_credit_refund_unmarked_debt_read_and_debit_unavailable",
    )
    assert base_refund["status"] == 200 and base_refund["charge"] == 0 and len(base_refund["count_calls"]) == 1

    # When release_credit takes take_inflow (headroom - free -> actual - free), only the all-shard read fault fires.
    # When release_credit forces `if absorbed:` true, only the principal debit fault fires with amount=0.
    orig_release = storage_gcp_counter_dml.release_credit
    orig_read_rows = storage_gcp_credit_debt.read_credit_rows
    def _make_mut_release(mode: str, faults_seen: list[tuple[str, dict[str, Any]]]) -> Any:
        def _mut_release(tx: Any, pt: Any, ws: str, hold: int, actual: int, **kwargs: Any) -> int:
            shard = int(kwargs.get("shard", storage_gcp_counter_dml.UNSHARDED))
            try:
                if mode == "take_inflow":
                    orig_read_rows(tx, pt, ws)
                else:
                    debit_params = {"amount": 0, "ws": ws, "shard": shard}
                    try:
                        tx.execute_update(
                            "UPDATE tr_credit_balance SET total_credits=total_credits-@amount "
                            "WHERE workspace_id=@ws AND shard=@shard "
                            "AND (total_credits-total_usage-reserved)>=@amount",
                            params=debit_params,
                            param_types={"amount": pt.INT64, "ws": pt.STRING, "shard": pt.INT64},
                        )
                    except StoreUnavailable as exc:
                        faults_seen.append((str(exc), debit_params))
                        raise
            except StoreUnavailable as exc:
                if mode == "take_inflow":
                    faults_seen.append((str(exc), {}))
                raise
            return orig_release(tx, pt, ws, hold, actual, **kwargs)

        return _mut_release

    for mode, expected_msg in (
        ("take_inflow", "all-credit-shards read unavailable"),
        ("zero_debit", "principal recovery debit unavailable"),
    ):
        faults_seen: list[tuple[str, dict[str, Any]]] = []
        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp_counter_dml, "release_credit", _make_mut_release(mode, faults_seen))
            rec = async_v1_answers.record_storage_fault(
                "finish_credit_refund_unmarked_debt_read_and_debit_unavailable",
            )
        assert rec["status"] == 503, (mode, rec["status"])
        assert faults_seen and all(msg == expected_msg for msg, _p in faults_seen), (mode, faults_seen)
        if mode == "zero_debit":
            assert all(params.get("amount") == 0 for _m, params in faults_seen), faults_seen

    # J:452 stays 503 for shard 6 and flips to 200/0 when key_limit_exists queries shard 0 instead.
    base_452 = async_v1_answers.record_storage_fault(
        "finish_ordinary_refund_skip_key_limit_missing_shard_exists_read_unavailable",
    )
    assert base_452["status"] == 503
    orig_exists = storage_gcp_counter_dml.key_limit_exists

    def _exists_shard_zero(tx: Any, pt: Any, kh: str, *, shard: int = 0) -> bool:
        _ = shard
        return orig_exists(tx, pt, kh, shard=0)

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_counter_dml, "key_limit_exists", _exists_shard_zero)
        mut_452 = async_v1_answers.record_storage_fault(
            "finish_ordinary_refund_skip_key_limit_missing_shard_exists_read_unavailable",
        )
    assert mut_452["status"] == 200 and mut_452["charge"] == 0

    spec_rec = async_v1_answers.record_storage_fault(
        "finish_sync_settle_speculative_zero_key_hold_current_windows_sequential_unavailable",
    )
    assert spec_rec["status"] == 200 and spec_rec["charge"] == 75 and spec_rec["reservation"]["key_usage"] == 76
