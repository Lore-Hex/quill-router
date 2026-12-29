"""Tests for recorded real-handler answers of the async-v1 terminal corpus."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import logging
import sys
import time
import warnings
from collections import Counter
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Literal

import pytest
from starlette.exceptions import HTTPException as StarletteHTTPException

from tests.patience import HANG
from tests.settle_budget_clock import HandoffBudgetClock
from tests.terminal_corpus import async_v1, async_v1_answers, async_v1_refused
from tests.terminal_corpus._async_v1_test_helpers import (
    _cached_corpus,
    _fake_typed_store,
    _instrument_calls,
    _patch_attr,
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
        "reservation.post_booking_credit_shards.updated_at",
        "generation.terminal_at",
        "replaced_generations.terminal_at",
        "independent_records.generations.terminal_at",
        "replaced_outbox_rows.settle_body",
        "sibling_outbox_changes.settle_body",
        "legacy_records.body",
        "legacy_records.updated_at",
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
        "finish_credit_independent_other_auth_refund_during_lookup": None,
        "finish_credit_independent_other_auth_paid_settle_during_lookup": None,
        "finish_credit_independent_other_auth_paid_settle_after_async_enqueue": None,
        "finish_credit_independent_other_auth_app_markup_zero_during_lookup": None,
        "finish_credit_independent_other_auth_app_markup_500bps_during_lookup": None,
        "finish_credit_under_hold_payment_claim_recovery_keeps_doc_pause": None,
        "finish_credit_under_hold_payment_claim_recovery_prior_clock_ahead": None,
        "finish_sync_decide_zero_credit_hold_positive_charge": None,
        "finish_ordinary_reaper_snapshot_during_lookup": None,
        "finish_ordinary_reaper_snapshot_cache_and_reasoning": None,
        "finish_ordinary_reaper_snapshot_fallback_model_cache_convention": None,
        "finish_ordinary_reaper_unheartbeated_during_lookup": None,
        "finish_ordinary_reaper_unheartbeated_leased_during_lookup": "finish_unconfirmed",
        "finish_ordinary_reaper_unheartbeated_leased_credit_release_unavailable": "finish_unconfirmed",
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
        "finish_sync_settle_speculative_under_hold_sequential_unavailable": None,
        "finish_sync_settle_speculative_zero_charge_sequential_unavailable": None,
        "finish_sync_settle_speculative_midnight_cross_sequential_unavailable": "finish_unconfirmed",
        "finish_sync_settle_speculative_midnight_cross_retries_sequential": None,
        "finish_sync_refund_sequential_credit_release_unavailable": "finish_unconfirmed",
        "finish_sync_decide_zero_credit_hold_zero_charge_lock_unavailable": None,
        "finish_sync_settle_speculative_fold_retention_second_batch_unavailable": None,
        "finish_sync_settle_activity_outbox_disabled_leaves_retention_unarmed": None,
        "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback": None,
        "finish_pending_row_key_release_shortfall_errors": "finish_unconfirmed",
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
        "finish_typed_finalize_lost_reply_sync": None,
        "finish_typed_finalize_lost_reply_pending": None,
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
        "finish_leased_settle_won_refund_parks": None,
        "finish_leased_refund_closed_settled_parks": "finish_unconfirmed",
        "finish_leased_settle_closed_refund_finalizes": None,
        "finish_leased_frontdoor_failed_parks_pending_row": "finish_unconfirmed",
        "finish_leased_frontdoor_recorded_parks_pending_row": "lease_recorded",
        "finish_leased_frontdoor_recorded_then_worker_refunded": None,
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
        "zero_reap_sync_settle_records_once": None,
        "zero_reap_sync_settle_pending_intent_marks_done": None,
        "zero_reap_sync_settle_leased_pending_intent_leaves_pending": None,
        "zero_reap_sync_settle_dead_intent_records_and_keeps_dead": None,
        "zero_reap_sync_settle_duplicate_already_recorded": None,
        "zero_reap_sync_settle_duplicate_after_generation_deleted": None,
        "zero_reap_sync_settle_conflict_different_payload": None,
        "zero_reap_sync_settle_conflict_abandoned_intent": None,
        "zero_reap_sync_settle_conflict_legacy_async_version": None,
        "zero_reap_sync_settle_conflict_raced_pending_insert": None,
        "zero_reap_async_duplicate_reconciles_outstanding": None,
        "zero_reap_async_duplicate_on_excluded_reconciles": None,
        "zero_reap_async_duplicate_on_price_error_reconciles": None,
        "zero_reap_async_duplicate_on_admission_disabled_reconciles": None,
        "zero_reap_async_duplicate_already_recorded": None,
        "zero_reap_async_fresh_settle_reservation_not_open": None,
        "zero_reap_sync_done_intent_outstanding_returns_503": "done_row_unreadable",
        "zero_reap_sync_refund_no_generation": None,
        "zero_reap_sync_missing_generation_capability_503": "finish_unconfirmed",
        "zero_reap_sync_settle_race_loser_rereads_winner": None,
        "zero_reap_sync_competing_zero_reap_after_initial_read": None,
        "zero_reap_sync_leased_finalize_race_recovers": None,
        "zero_reap_sync_leased_undecided_recovers": None,
        "zero_reap_sync_leased_undecided_expired_recovers": None,
        "zero_reap_sync_leased_undecided_expired_guarded_mark_recovers": None,
        "zero_reap_memory_fresh_accept_does_not_resolve": None,
        "zero_reap_memory_duplicate_does_not_reconcile": None,
        "zero_reap_uncertain_sdk_unknown_maps_503": "transient_store_error",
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
        if fault.fault_id.startswith("zero_reap_"):
            fid = fault.fault_id
            exp_gid = async_v1.generation_id_for_authorization(async_v1.AUTH_ID)
            if fid in (
                "zero_reap_sync_settle_records_once",
                "zero_reap_sync_settle_pending_intent_marks_done",
                "zero_reap_sync_settle_leased_pending_intent_leaves_pending",
                "zero_reap_sync_settle_dead_intent_records_and_keeps_dead",
                "zero_reap_async_duplicate_reconciles_outstanding",
                "zero_reap_async_duplicate_on_excluded_reconciles",
                "zero_reap_async_duplicate_on_price_error_reconciles",
                "zero_reap_async_duplicate_on_admission_disabled_reconciles",
                "zero_reap_sync_settle_race_loser_rereads_winner",
                "zero_reap_sync_competing_zero_reap_after_initial_read",
                "zero_reap_sync_leased_finalize_race_recovers",
                "zero_reap_sync_leased_undecided_recovers",
                "zero_reap_sync_leased_undecided_expired_recovers",
                "zero_reap_sync_leased_undecided_expired_guarded_mark_recovers",
            ):
                assert rec["status"] == 200 and rec["settlement_status"] == "refunded" and rec["charge"] == 0, (fid, rec)
                assert rec["authorization"]["finalized_generation_id"] == exp_gid, (fid, rec["authorization"])
                assert "zero_reap_at" in rec["authorization"], (fid, rec["authorization"])
                assert rec["generation"]["id"] == exp_gid and rec["generation"]["total_cost_microdollars"] == 0, fid
                assert len(rec["activity_events"]) == 1 and len(rec["benchmark_events"]) == 1, fid
                want_actor = "worker" if fid in (
                    "zero_reap_sync_competing_zero_reap_after_initial_read",
                    "zero_reap_sync_leased_finalize_race_recovers",
                    "zero_reap_sync_leased_undecided_recovers",
                    "zero_reap_sync_leased_undecided_expired_recovers",
                    "zero_reap_sync_leased_undecided_expired_guarded_mark_recovers",
                ) else "preexisting"
                assert rec["booked_by"] == want_actor, (fid, rec["booked_by"])
                if fid in (
                    "zero_reap_sync_settle_pending_intent_marks_done",
                    "zero_reap_async_duplicate_reconciles_outstanding",
                    "zero_reap_async_duplicate_on_excluded_reconciles",
                    "zero_reap_async_duplicate_on_price_error_reconciles",
                    "zero_reap_async_duplicate_on_admission_disabled_reconciles",
                    "zero_reap_sync_leased_undecided_expired_recovers",
                    "zero_reap_sync_leased_undecided_expired_guarded_mark_recovers",
                ):
                    assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None, fid
                elif fid == "zero_reap_sync_settle_leased_pending_intent_leaves_pending":
                    assert rec["outbox_row"]["status"] == "pending" and rec["outbox_row"]["lease_owner"] == "drain", fid
                elif fid == "zero_reap_sync_settle_dead_intent_records_and_keeps_dead":
                    assert rec["outbox_row"]["status"] == "dead", fid
            elif fid in (
                "zero_reap_sync_settle_duplicate_already_recorded",
                "zero_reap_sync_settle_duplicate_after_generation_deleted",
                "zero_reap_async_duplicate_already_recorded",
            ):
                assert rec["status"] == 200 and rec["settlement_status"] == "refunded" and rec["charge"] == 0, fid
                assert rec["authorization"]["finalized_generation_id"] == exp_gid, fid
                assert len(rec["activity_events"]) == 1 and len(rec["benchmark_events"]) == 1, fid
                if fid == "zero_reap_sync_settle_duplicate_after_generation_deleted":
                    assert "generation" not in rec, fid
            elif fid in (
                "zero_reap_sync_settle_conflict_different_payload",
                "zero_reap_sync_settle_conflict_abandoned_intent",
                "zero_reap_sync_settle_conflict_legacy_async_version",
                "zero_reap_sync_settle_conflict_raced_pending_insert",
            ):
                assert rec["status"] == 409, (fid, rec)
                assert rec["authorization"].get("finalized_generation_id") is None, fid
                assert "generation" not in rec and "activity_events" not in rec and "benchmark_events" not in rec, fid
            elif fid == "zero_reap_async_fresh_settle_reservation_not_open":
                assert rec["status"] == 200 and rec["body"]["data"]["reason"] == "reservation_not_open", fid
                assert "outbox_row" not in rec and "generation" not in rec, fid
            elif fid == "zero_reap_sync_refund_no_generation":
                assert rec["status"] == 200 and rec["settlement_status"] == "refunded" and rec["charge"] == 0, fid
                assert "generation" not in rec and "activity_events" not in rec and "benchmark_events" not in rec, fid
            elif fid in (
                "zero_reap_memory_fresh_accept_does_not_resolve",
                "zero_reap_memory_duplicate_does_not_reconcile",
            ):
                want_acc = "accepted" if fid.endswith("does_not_resolve") else "duplicate"
                assert rec["status"] == 202 and rec["handoff"] == "memory", fid
                assert rec["body"]["data"]["acceptance"]["status"] == want_acc, fid
                assert "outbox_row" not in rec and "generation" not in rec, fid
            else:
                assert rec["status"] == 503, fid
                assert rec["authorization"].get("finalized_generation_id") is None, fid
                assert "generation" not in rec and "activity_events" not in rec and "benchmark_events" not in rec, fid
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
            assert res["actual_micro"] == 2 and res["key_usage"] == 2 and res["credit_total_usage"] == 2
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
        if fault.fault_id == "finish_ordinary_reaper_unheartbeated_during_lookup":
            assert rec["status"] == 200 and rec["booked_by"] == "worker" and rec["charge"] == 0
            assert rec["authorization"]["finalization_outcome"] == "refunded"
            assert rec["authorization"]["finalized_cost_microdollars"] == 0
            assert rec["reservation"]["actual_micro"] == 0 and rec["reservation"]["credit_total_usage"] == 0
            assert rec["reservation"]["key_day_start"] == "2026-10-06T00:00:00Z"
            assert rec["reservation"]["key_week_start"] == "2026-10-05T00:00:00Z"
            assert rec["reservation"]["key_month_start"] == "2026-10-01T00:00:00Z"
            assert "generation" not in rec and "outbox_row" not in rec
        if fault.fault_id in (
            "finish_ordinary_reaper_unheartbeated_leased_during_lookup",
            "finish_ordinary_reaper_unheartbeated_leased_credit_release_unavailable",
        ):
            assert rec["status"] == 503 and rec["booked_by"] == "none"
            assert rec["authorization"]["settled"] is False and rec["reservation"]["settled"] is False
            assert rec["reservation"]["credit_total_usage"] == 0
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
            # Paused once and never lifted: the other payment's dispute being
            # won does not end this payment's claim.
            assert rec["reservation"]["billing_pause_causes"] == ["principal_recovery"]
            assert rec["reservation"]["pause_epoch"] == 1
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
            assert rec["status"] == 200 and rec["booked_by"] == "worker" and rec["charge"] == 70
            assert rec["authorization"]["model_id"] == "a-lab/billing-v1"
            assert rec["authorization"]["finalized_model_id"] == "anthropic/billing-v1"
            assert rec["authorization"]["finalized_input_tokens"] == 100
            assert rec["generation"]["model"] == "anthropic/billing-v1"
            assert rec["generation"]["tokens_prompt"] == 100
            assert rec["generation"]["cached_input_tokens"] == 10
            assert rec["activity_events"][0]["payload"]["model"] == "anthropic/billing-v1"
            assert rec["activity_events"][0]["payload"]["tokens_prompt"] == 100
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
            assert ob["status"] == "pending" and ob["attempts"] == 0
            assert ob["last_error"] == "fast path undecided for over three hours"
            assert ob["next_attempt_at"] == "2026-10-06T03:05:02Z"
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
        if fault.fault_id == "finish_leased_frontdoor_recorded_then_worker_refunded":
            assert rec["status"] == 200 and rec["booked_by"] == "worker"
            assert rec["settlement_status"] == "refunded" and rec["charge"] == 0
            assert rec.get("leased_charge") == 0
            assert rec["authorization"]["settled"] is True
            assert rec["authorization"]["finalization_outcome"] == "refunded"
            assert rec["authorization"]["finalized_cost_microdollars"] == 0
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
            assert ob["status"] == "pending" and ob["attempts"] == 0
            assert ob["last_error"] == "fast path undecided for over three hours"
            assert ob["next_attempt_at"] == "2026-10-06T03:05:02Z"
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
            assert rec["settlement_status"] == "refunded" and rec["charge"] == 0
            assert rec["authorization"]["settled"] is True and rec["authorization"]["finalization_outcome"] == "refunded"
            assert "zero_reap_at" in rec["authorization"]
            assert rec["authorization"]["finalized_generation_id"] == rec["generation"]["id"]
            assert rec["generation"]["tokens_prompt"] == 100 and rec["generation"]["tokens_completion"] == 50
            assert rec["generation"]["total_cost_microdollars"] == 0
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
        if fault.fault_id == "finish_leased_settle_won_refund_parks":
            assert rec["status"] == 200 and rec["handoff"] == "outbox" and rec["booked_by"] == "request"
            assert rec["settlement_status"] == "refunded" and rec["charge"] == 0
            assert rec["authorization"]["settled"] is True and rec["authorization"]["finalization_outcome"] == "refunded"
            assert "zero_reap_at" not in rec["authorization"]
            assert rec["reservation"]["key_usage"] == 0 and "generation" not in rec
            assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["settle_body"] is None
        if fault.fault_id in (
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
            assert len(rec["followups"]["refill"]) == 2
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
    delayed = [0.0]
    real_monotonic = time.monotonic

    def _delayed_enqueue(outbox: Any, row: Any, deadline: float) -> None:
        delayed[0] = 0.55
        real_enqueue(outbox, row, deadline)

    with monkeypatch.context() as mp:
        for mod in (handler, storage_gcp_async_settle, storage_gcp_io):
            mp.setattr(mod, "time", time)
        mp.setattr(handler, "enqueue", _delayed_enqueue)
        mp.setattr(time, "monotonic", lambda: real_monotonic() + delayed[0])
        recs = _collect([outbox_case])
    assert delayed[0]
    assert len(recs) == 1 and recs[0]["status"] == 202 and recs[0]["handoff"] == "outbox"


def test_answers_detect_storage_and_followup_regressions(
    corpus: tuple[async_v1.AsyncV1Case, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Verify mutations to stored intents, outbox resolution, and follow-up notes fail the answers check."""
    by_tag = {c.tag: c for c in corpus}
    # A pair that is settled at once and bills reasoning tokens. Which number has
    # one follows from the values that the pairs are made of.
    paired = next(
        tag for tag, answer in async_v1_answers.load_answers().items()
        if tag.startswith("pair:") and answer["handoff"] == "sync"
        and (answer.get("generation") or {}).get("reasoning_tokens")
    )
    subset = [by_tag[t] for t in ("baseline", "single:raw:reasoning_tokens:1", paired, "boundary:memory_cap:over:outbox")]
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
    assert paired in msg and "authorization" in msg and "generation" in msg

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
    assert "baseline" in msg and paired in msg and "followups" in msg

    # 5. Dropping record_benchmark() loses benchmark_events on synchronous settles.
    msg = _expect_patched_mismatch(monkeypatch, [(SpannerGenerations, "record_benchmark", lambda _s, _x: None)], record_file, cases=subset)
    assert paired in msg and "benchmark_events" in msg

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
    assert paired in msg and "reservation.key_day_usage" in msg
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
            "total_credits": 10, "total_usage": 9, "reserved": 0,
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
    # An explicitly declared independent commit (owner=None, independent=True) updates tracked state without
    # triggering settlement timestamp checks; an unrecognized commit (independent=False) fails loudly.
    ext_post = {**partial_pre, "billing_pause_causes": ["abuse", "principal_recovery"], "pause_epoch": 2, "updated_at": t1}
    final_post = {**partial_post, "billing_pause_causes": ["abuse", "principal_recovery"], "pause_epoch": 2, "updated_at": t1}
    partial_db.typed[CREDIT_BALANCE_TABLE][("w1", 0)] = dict(final_post)
    partial_db.rows[("workspace", "w1")] = SimpleNamespace(body="{}", version=2, updated_at=t1)
    unrec_commit = async_v1_answers._ObservedCommit(
        seq=1, owner=None, independent=False,
        credit_pre={("w1", 0): partial_pre},
        credit_post={("w1", 0): ext_post},
        credit_updated_at_written={("w1", 0): (t1,)},
        ws_pre={"w1": (1, t0)},
        ws_post={"w1": (2, t1)},
        ws_entity_written=frozenset({"w1"}),
        ws_updated_at_written={"w1": (t1,)},
    )
    with pytest.raises(AssertionError, match="unrecognized transaction wrote target credit or workspace rows"):
        async_v1_answers._verify_credit_updated_at(
            partial_db, res_id="r1", pre_credit_rows={0: partial_pre},
            case_id="ctrl_unrec_owner", pre_workspace_row=(1, t0),
            commits=[unrec_commit],
        )
    async_v1_answers._verify_credit_updated_at(
        partial_db, res_id="r1", pre_credit_rows={0: partial_pre},
        case_id="ctrl_ext_owner", pre_workspace_row=(1, t0),
        commits=[
            replace(unrec_commit, independent=True),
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

    # 2. Missing, null, and zero stored reservation charges stay strictly distinct,
    # while an uncommitted in-memory edit after typed_finalize is rejected.
    real_handle = handler.handle

    def _silent_mutate_res(*args: Any, **kwargs: Any) -> Any:
        resp = real_handle(*args, **kwargs)
        store: Any = _STORE_PROXY.target
        if async_v1.RESERVATION_ID in store._database.reservations:
            store._database.reservations[async_v1.RESERVATION_ID]["actual_micro"] = 0
        return resp

    with monkeypatch.context() as mp:
        mp.setattr(handler, "handle", _silent_mutate_res)
        with pytest.raises(AssertionError, match="changed without commit"):
            _collect(subset)

    observed_variants: dict[str, dict[str, Any]] = {}
    for label, action in (("null", "set_none"), ("missing", "delete"), ("zero", "set_zero")):
        def _mutate_res(*args: Any, _action: str = action, **kwargs: Any) -> Any:
            resp = real_handle(*args, **kwargs)
            store: Any = _STORE_PROXY.target
            db = store._database
            if async_v1.RESERVATION_ID in db.reservations:
                updated = dict(db.reservations[async_v1.RESERVATION_ID])
                if _action == "delete":
                    del updated["actual_micro"]
                else:
                    updated["actual_micro"] = None if _action == "set_none" else 0
                with async_v1_answers._independent_transaction():
                    db.run_in_transaction(
                        lambda tx, _row=updated: tx.pending_writes.append(
                            ("update_reservation", async_v1.RESERVATION_ID, _row)
                        )
                    )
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
            "finish_leased_frontdoor_recorded_then_worker_refunded",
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
        # A return-only stub that reports SETTLED without committing on target_db is rejected.
        mp.setattr(
            storage_gcp_authorize, "typed_finalize_atomic",
            lambda _db, *_a, **_kw: {"outcome": storage_gcp_authorize.SettleOutcome.SETTLED},
        )
        with async_v1_answers._observe_money_bookings(target_store=s1, target_db=db1) as observed_other:
            storage_gcp_authorize.typed_finalize_atomic(db2, None, authorization_id="a", reservation_id="r")  # type: ignore[call-arg]
        assert observed_other == []
        with pytest.raises(AssertionError, match="reported settled without committed settlement transition"):
            with async_v1_answers._observe_money_bookings(target_store=s1, target_db=db1):
                with async_v1_answers._booking_actor("request"):
                    storage_gcp_authorize.typed_finalize_atomic(db1, None, authorization_id="a", reservation_id="r")  # type: ignore[call-arg]

        def _commit_finalize(db: Any, *_a: Any, authorization_id: str, reservation_id: str, **_kw: Any) -> dict[str, Any]:
            db.reservations[reservation_id] = {
                "reservation_id": reservation_id, "authorization_id": authorization_id, "settled": False,
            }

            def _txn(txn: Any) -> None:
                txn.pending_writes.append((
                    "update_reservation", reservation_id,
                    {"reservation_id": reservation_id, "authorization_id": authorization_id, "settled": True},
                ))

            with db.transaction_owners(lambda *_args: "typed_finalize"):
                db.run_in_transaction(_txn)
            return {"outcome": storage_gcp_authorize.SettleOutcome.SETTLED}

        mp.setattr(storage_gcp_authorize, "typed_finalize_atomic", _commit_finalize)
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
            "finish_leased_frontdoor_recorded_then_worker_refunded",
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
    bound_leased_pass = settle_outbox_drain.reconcile_expired_leases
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
        db.gateway_authorizations[async_v1.AUTH_ID]["lease_id"] = "AbCdEfGhIjKlMnOpQrSt0_"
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
        stream_counts = {
            "input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0, "price_tier_input_tokens": 0, "reasoning_tokens": 0,
        }
        stream_snap = {"counts": stream_counts, "endpoint": auth.endpoint_id, "charge": 70}
        fd_client = async_v1_answers._make_front_door_client({
            "Status": "settled", "Outcome": "reaped_snapshot", "CostKnown": True, "Cost": 70,
            "SnapshotSeq": 1, "Snapshot": stream_snap,
        })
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
                            bound_leased_pass(stg)
                        elif mode == "bound_reconcile":
                            bound_reconcile(
                                fd_client, store, auth.id,
                                now=dt.datetime.fromtimestamp(async_v1.NOW + 61, dt.UTC),
                                grace_seconds=stg.heartbeat_grace_seconds,
                            )
                        elif mode == "raw_finalize":
                            from trusted_router.services.fastpath_frontdoor import ReapSnapshot

                            store.typed_finalize_leased_result(
                                auth.id, success=True, actual_microdollars=70,
                                selected_usage_type=UsageType.CREDITS, generation=None,
                                authorization_snapshot=auth, outcome="reaped_snapshot",
                                reap_snapshot=ReapSnapshot(counts=stream_counts, endpoint=auth.endpoint_id, charge=70),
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
                    (settle_outbox_drain, "reconcile_expired_leases"),
                    (internal_gateway, "reconcile_expired_leases"),
                    (fastpath_settle, "reconcile_each"),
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
    fd_client = async_v1_answers._make_front_door_client({
        "Status": "settled", "Outcome": "reaped_snapshot", "CostKnown": True, "Cost": 70, "SnapshotSeq": 1,
        "Snapshot": {
            "counts": {
                "input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0, "price_tier_input_tokens": 0, "reasoning_tokens": 0,
            },
            "endpoint": auth.endpoint_id,
            "charge": 70,
        },
    })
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
        from contextlib import ExitStack

        owners: list[str | None] = []
        orig_observe = async_v1_answers.make_fake_store

        with ExitStack() as stack, monkeypatch.context() as mp:
            def _tracking_store(*args: Any, **kwargs: Any) -> Any:
                store, db = orig_observe(*args, **kwargs)
                stack.enter_context(db.observe_commits(
                    lambda ev: owners.append(ev.owner)
                    if any(op[0] == "insert_settle_outbox" for op in ev.writes)
                    else None
                ))
                return store, db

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
                with async_v1_answers._independent_transaction():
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
                t.join(timeout=HANG)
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


def test_booking_evidence_from_committed_transitions_and_target_scoping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lost-reply commits, unrelated auth refunds, return reconciliation, and identity-scoped dedup."""
    from dataclasses import asdict, replace

    from google.api_core.exceptions import ServiceUnavailable

    from tests.fakes.spanner import make_fake_store
    from trusted_router import storage_gcp, storage_gcp_counter_dml
    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
    from trusted_router.types import UsageType

    # Finding 1: lost-reply tr_finalize (direct sync and pending retry).
    for fid, expect_outbox in (
        ("finish_typed_finalize_lost_reply_sync", False),
        ("finish_typed_finalize_lost_reply_pending", True),
    ):
        rec = async_v1_answers.record_storage_fault(fid)
        assert rec["status"] == 200 and rec["charge"] == 75 and len(rec["count_calls"]) == 1, (fid, rec)
        assert rec["booked_by"] == "request" and rec["reservation"]["actual_micro"] == 75, (fid, rec)
        if expect_outbox:
            assert rec["outbox_row"]["status"] == "pending"
            assert rec["outbox_row"]["last_error"] == "typed store unavailable"
        else:
            assert "outbox_row" not in rec

    # Finding 2: independent worker refund of another authorization on the same workspace and key.
    other_rec = async_v1_answers.record_storage_fault(
        "finish_credit_independent_other_auth_refund_during_lookup",
    )
    assert other_rec["status"] == 200 and other_rec["charge"] == 75 and len(other_rec["count_calls"]) == 1
    assert other_rec["booked_by"] == "request"
    assert other_rec["reservation"]["credit_total_credits"] == 150
    assert other_rec["reservation"]["credit_total_usage"] == 75
    assert other_rec["reservation"]["credit_reserved"] == 0
    assert other_rec["reservation"]["key_usage"] == 75
    assert other_rec["reservation"]["key_reserved"] == 0

    # Unrelated worker refund on a different credit shard and key shard updates shared baselines cleanly.
    case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync",
        tag="ctrl:other_auth_diff_shard",
    )
    rt, stg = case.handler_runtime(), case.handler_settings()
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    store, db, claims = seed_open_reservation_for_case(
        case, runtime=rt, settings=stg, initial_credits=300,
        credit_shard_count=2, credit_shard_order=(0, 1),
        key_shard_count=2, key_shard_order=(0, 1),
    )
    cand = handler.parse(case.wire_bytes()).snapshot.candidates[0]
    with (
        async_v1_answers._swap_store(store),
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        monkeypatch.context() as mp,
    ):
        mp.setattr(type(store), "_credit_shard_candidates", lambda _s, _w: (1, 0))
        mp.setattr(storage_gcp, "randomized_credit_shards", lambda _n: (1, 0))
        out_o, other_auth = store.authorize_gateway_typed(
            workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
            authorization_id="auth-other-shard1", estimate=10, has_credit_candidate=True,
            reservation_usage_type="Credits", model_id=cand.model_id, provider=cand.provider,
            requested_model_id=cand.model_id, candidate_model_ids=[cand.model_id],
            region=claims.journal_region, endpoint_id=cand.endpoint_id,
            candidate_endpoint_ids=[cand.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
            app_id=None, tags=None, expires_at="2099-01-01T00:00:00Z", created_at=now_dt,
        )
    assert out_o == "accepted" and other_auth is not None and other_auth.credit_reservation_id is not None
    other_res_id = other_auth.credit_reservation_id
    assert db.reservations[other_res_id]["credit_shard"] == 1
    assert db.reservations[other_res_id]["key_shard"] == 1

    def _refund_other_shard() -> None:
        refunded = replace(other_auth)
        refunded.record_finalization(
            success=False, actual_microdollars=0, selected_usage_type=UsageType.CREDITS, generation=None,
        )
        with async_v1_answers._booking_actor("worker"):
            fin = store.typed_finalize_gateway(
                reservation_id=other_res_id, authorization_id=other_auth.id,
                success=False, actual_micro=0, settled_usage_type="Credits", now=now_dt,
                authorization=refunded,
                auth_body_settled=json.dumps(asdict(refunded), sort_keys=True, default=str),
                generation_writes=[], generation=None,
            )
        assert fin["outcome"] == storage_gcp_authorize.SettleOutcome.SETTLED

    with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_refund_other_shard):
        shard_rec = async_v1_answers._record_handle_call(
            case_id="ctrl_other_shard", group="fault", raw=case.wire_bytes(), kind="settle",
            runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store, db=db,
        )
    assert shard_rec["status"] == 200 and shard_rec["charge"] == 75
    assert db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 1)]["reserved"] == 0
    assert db.typed[KEY_LIMIT_TABLE][(claims.key_id, 1)]["reserved"] == 0

    # Aborted commit attempt does not produce a booking, and committed-but-non-settled return is rejected.
    s_rec, db_rec = make_fake_store(request_record_write_mode="typed")
    orig_tfa = storage_gcp_authorize.typed_finalize_atomic
    with monkeypatch.context() as mp:
        def _commit_then_abort(*_a: Any, **_kw: Any) -> dict[str, Any]:
            db_rec.reservations["r-ab"] = {"reservation_id": "r-ab", "authorization_id": "a-ab", "settled": False}

            def _txn(txn: Any) -> None:
                txn.pending_writes.append((
                    "update_reservation", "r-ab",
                    {"reservation_id": "r-ab", "authorization_id": "a-ab", "settled": True},
                ))
                raise ServiceUnavailable("aborted before commit")

            with pytest.raises(ServiceUnavailable):
                db_rec.run_in_transaction(_txn)
            return {"outcome": storage_gcp_authorize.SettleOutcome.ERROR}

        mp.setattr(storage_gcp_authorize, "typed_finalize_atomic", _commit_then_abort)
        with async_v1_answers._observe_money_bookings(target_store=s_rec, target_db=db_rec) as ab_bookings:
            with async_v1_answers._booking_actor("worker"):
                storage_gcp_authorize.typed_finalize_atomic(db_rec, None, authorization_id="a-ab", reservation_id="r-ab")  # type: ignore[call-arg]
        assert ab_bookings == []

        def _commit_then_lie(*_a: Any, **_kw: Any) -> dict[str, Any]:
            db_rec.reservations["r-lie"] = {"reservation_id": "r-lie", "authorization_id": "a-lie", "settled": False}

            def _txn(txn: Any) -> None:
                txn.pending_writes.append((
                    "update_reservation", "r-lie",
                    {"reservation_id": "r-lie", "authorization_id": "a-lie", "settled": True},
                ))

            with db_rec.transaction_owners(lambda *_args: "typed_finalize"):
                db_rec.run_in_transaction(_txn)
            return {"outcome": storage_gcp_authorize.SettleOutcome.ALREADY_SETTLED}

        mp.setattr(storage_gcp_authorize, "typed_finalize_atomic", _commit_then_lie)
        with pytest.raises(AssertionError, match="committed settlement transition but reported"):
            with async_v1_answers._observe_money_bookings(target_store=s_rec, target_db=db_rec):
                with async_v1_answers._booking_actor("worker"):
                    storage_gcp_authorize.typed_finalize_atomic(db_rec, None, authorization_id="a-lie", reservation_id="r-lie")  # type: ignore[call-arg]

        # release_credit reporting 1 without staging a credit write is rejected.
        mp.setattr(storage_gcp_authorize, "typed_finalize_atomic", orig_tfa)
        mp.setattr(storage_gcp_counter_dml, "release_credit", lambda *_a, **_kw: 1)
        fake_tx = SimpleNamespace(db=db_rec, pending_writes=[])
        with pytest.raises(AssertionError, match="returned 1 without staging credit write"):
            with async_v1_answers._observe_money_bookings(target_store=s_rec, target_db=db_rec):
                storage_gcp_counter_dml.release_credit(fake_tx, None, "w1", 10, 10)

    # Duplicate booking of the same identity (even if auth resets settled in-memory) and request booking other auth fail.
    dup_case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync",
        tag="ctrl:dup_booking_identity",
    )
    d_rt, d_stg = dup_case.handler_runtime(), dup_case.handler_settings()
    d_store, d_db, _ = seed_open_reservation_for_case(dup_case, runtime=d_rt, settings=d_stg)
    orig_commit_fn = d_db._try_commit
    reopened = [False]

    def _reopen_after_first_settle(txn: Any) -> bool:
        ok = orig_commit_fn(txn)
        if ok and not reopened[0] and d_db.reservations[async_v1.RESERVATION_ID]["settled"] is True:
            reopened[0] = True
            d_db.reservations[async_v1.RESERVATION_ID]["settled"] = False
            d_db.gateway_authorizations[async_v1.AUTH_ID]["settled"] = False
            with async_v1_answers._booking_actor("worker"), d_db.transaction_owners(lambda *_a: "typed_finalize"):
                d_db.run_in_transaction(
                    lambda tx: tx.pending_writes.append((
                        "update_reservation", async_v1.RESERVATION_ID,
                        {**d_db.reservations[async_v1.RESERVATION_ID], "settled": True},
                    )),
                )
        return ok

    with monkeypatch.context() as mp:
        mp.setattr(d_db, "_try_commit", _reopen_after_first_settle)
        with pytest.raises(AssertionError, match="duplicate booking transaction observed"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_dup_booking", group="fault", raw=dup_case.wire_bytes(), kind="settle",
                runtime=d_rt, settings=d_stg, synchronous=True, now=async_v1.NOW, store=d_store, db=d_db,
            )

    # Request actor booking an unrelated authorization is rejected.
    req_case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync",
        tag="ctrl:req_books_other",
    )
    r_rt, r_stg = req_case.handler_runtime(), req_case.handler_settings()
    r_store, r_db, _ = seed_open_reservation_for_case(req_case, runtime=r_rt, settings=r_stg)
    r_db.reservations["r-stranger"] = {
        "reservation_id": "r-stranger", "authorization_id": "a-stranger", "settled": False,
    }

    def _req_books_stranger() -> None:
        with async_v1_answers._booking_actor("request"), r_db.transaction_owners(lambda *_a: "typed_finalize"):
            r_db.run_in_transaction(
                lambda tx: tx.pending_writes.append((
                    "update_reservation", "r-stranger",
                    {"reservation_id": "r-stranger", "authorization_id": "a-stranger", "settled": True},
                )),
            )

    with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_req_books_stranger):
        with pytest.raises(AssertionError, match="request booked unexpected authorization"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_req_stranger", group="fault", raw=req_case.wire_bytes(), kind="settle",
                runtime=r_rt, settings=r_stg, synchronous=True, now=async_v1.NOW, store=r_store, db=r_db,
            )


def test_overwritten_committed_rows_are_captured_or_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    """Overwritten generation rows (and every other multi-write row class) are captured or verified per commit."""
    from trusted_router import storage_gcp_generation_records
    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE

    orig_gen_insert = storage_gcp_authorize.generation_insert_statement

    for fid in (
        "lookup_interleave_sync_after_3_matching_worker_settled",
        "lookup_interleave_sync_pending_to_done_after_pre_apply_readback",
        "finish_post_booking_activity_repair_succeeds",
    ):
        base = async_v1_answers.record_storage_fault(fid)
        assert "replaced_generations" not in base, fid
        assert base["generation"]["total_cost_microdollars"] == 75, fid

        def _insert_cost_one(pt: Any, gen: Any, *, terminal_at: Any, _orig: Any = orig_gen_insert) -> Any:
            sql, params, ptypes = _orig(pt, gen, terminal_at=terminal_at)
            payload = json.loads(params["payload"])
            payload["total_cost_microdollars"] = 1
            return sql, {**params, "payload": json.dumps(payload, separators=(",", ":"), sort_keys=True)}, ptypes

        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp_authorize, "generation_insert_statement", _insert_cost_one)
            mut = async_v1_answers.record_storage_fault(fid)
        assert mut["generation"]["total_cost_microdollars"] == 75
        assert len(mut["replaced_generations"]) == 1
        assert mut["replaced_generations"][0]["total_cost_microdollars"] == 1
        assert "payload_raw_sha256" in mut["replaced_generations"][0]
        assert async_v1_answers._serialize_record(mut) != async_v1_answers._serialize_record(base)

    # Round 26 step 4: omitting the initial generation write at typed finalization while delivery repair
    # fills it in changes J:474, J:526, and J:527 (and marks J:528 too); same for leased and reaper finalizers.
    orig_tfa = storage_gcp_authorize.typed_finalize_atomic

    def _no_persist_tfa(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return orig_tfa(*args, **{**kwargs, "persist_generation_record": False})

    for fid in (
        "finish_post_booking_activity_repair_succeeds",
        "lookup_interleave_sync_after_3_matching_worker_settled",
        "lookup_interleave_sync_pending_to_done_after_pre_apply_readback",
    ):
        base = async_v1_answers.record_storage_fault(fid)
        assert "generation_persisted_at_finalization" not in base, fid
        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp_authorize, "typed_finalize_atomic", _no_persist_tfa)
            mut_absent = async_v1_answers.record_storage_fault(fid)
        assert mut_absent["generation"]["total_cost_microdollars"] == 75
        assert mut_absent["generation_persisted_at_finalization"] is False
        assert "replaced_generations" not in mut_absent
        assert async_v1_answers._serialize_record(mut_absent) != async_v1_answers._serialize_record(base)

    # Leased and reaper finalizers omitting generation insert are also caught, and a store configured
    # with generation records disabled throughout (no repair write either) is not flagged.
    from tests.fakes.spanner import FakeSpannerDatabase

    orig_try_l = FakeSpannerDatabase._try_commit

    def _strip_gen_write(self: Any, txn: Any) -> bool:
        if txn.owner in ("leased_finalize", "reap_finalize"):
            txn.pending_writes = [op for op in txn.pending_writes if op[0] != "insert_generation"]
        return orig_try_l(self, txn)

    for lf_id in ("finish_leased_paid_settle_finalizes", "finish_ordinary_reaper_snapshot_during_lookup"):
        lf_base = async_v1_answers.record_storage_fault(lf_id)
        assert "generation_persisted_at_finalization" not in lf_base
        with monkeypatch.context() as mp:
            mp.setattr(FakeSpannerDatabase, "_try_commit", _strip_gen_write)
            lf_mut = async_v1_answers.record_storage_fault(lf_id)
        assert lf_mut["generation_persisted_at_finalization"] is False
        assert async_v1_answers._serialize_record(lf_mut) != async_v1_answers._serialize_record(lf_base)

    # Even if store._generation_records_enabled is False (so persist_generation_record is False) while
    # generation_store._generation_records_enabled stays True, a later repair filling it in is flagged.
    rep_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag="ctrl:rep_only")
    rep_rt, rep_stg = rep_case.handler_runtime(), rep_case.handler_settings()
    rep_store, rep_db, _ = seed_open_reservation_for_case(rep_case, runtime=rep_rt, settings=rep_stg)
    with async_v1_answers._swap_store(rep_store):
        r_acc, e_acc = async_v1_answers._setup_invoke(rep_case.wire_bytes(), runtime=rep_rt, settings=rep_stg, now=async_v1.NOW)
    assert e_acc is None and r_acc is not None and r_acc.status_code == 202
    rep_store._operational_analytics_outbox = None
    rep_store._generation_records_enabled = False
    rep_only = async_v1_answers._record_handle_call(
        case_id="ctrl_rep_only", group="fault", raw=rep_case.wire_bytes(), kind="settle",
        runtime=rep_rt, settings=rep_stg, synchronous=True, now=async_v1.NOW, store=rep_store, db=rep_db,
    )
    assert rep_only["generation"]["total_cost_microdollars"] == 75
    assert rep_only["generation_persisted_at_finalization"] is False

    off_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:gen_off")
    off_rt, off_stg = off_case.handler_runtime(), off_case.handler_settings()
    off_store, off_db, _ = seed_open_reservation_for_case(off_case, runtime=off_rt, settings=off_stg)
    off_store._generation_records_enabled = False
    off_store.generation_store._generation_records_enabled = False
    off_rec = async_v1_answers._record_handle_call(
        case_id="ctrl_gen_off", group="fault", raw=off_case.wire_bytes(), kind="settle",
        runtime=off_rt, settings=off_stg, synchronous=True, now=async_v1.NOW, store=off_store, db=off_db,
    )
    assert "generation" not in off_rec and "generation_persisted_at_finalization" not in off_rec

    # Whitespace-only difference in inserted generation payload is also captured; bad typed column fails.
    def _insert_trailing_space(pt: Any, gen: Any, *, terminal_at: Any) -> Any:
        sql, params, ptypes = orig_gen_insert(pt, gen, terminal_at=terminal_at)
        return sql, {**params, "payload": str(params["payload"]) + " "}, ptypes

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_authorize, "generation_insert_statement", _insert_trailing_space)
        ws_mut = async_v1_answers.record_storage_fault("lookup_interleave_sync_after_3_matching_worker_settled")
    assert len(ws_mut["replaced_generations"]) == 1
    assert ws_mut["replaced_generations"][0]["total_cost_microdollars"] == 75
    assert "payload_raw_sha256" in ws_mut["replaced_generations"][0]

    def _insert_bad_ws(pt: Any, gen: Any, *, terminal_at: Any) -> Any:
        sql, params, ptypes = orig_gen_insert(pt, gen, terminal_at=terminal_at)
        return sql, {**params, "workspace_id": "ws-wrong"}, ptypes

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_authorize, "generation_insert_statement", _insert_bad_ws)
        with pytest.raises(AssertionError, match="workspace_id"):
            async_v1_answers.record_storage_fault("lookup_interleave_sync_after_3_matching_worker_settled")
    assert storage_gcp_generation_records.generation_insert_statement is orig_gen_insert

    # Outbox claim clobbering settle_body fails; outbox park overwritten by done is captured.
    ob_base = {"authorization_id": "a1", "intent_kind": "settle", "status": "pending", "attempts": 0, "settle_body": "{}"}
    bad_claim = async_v1_answers._ObservedCommit(
        seq=1, owner="outbox_claim",
        outbox_pre={("a1", "settle"): dict(ob_base)},
        outbox_post={("a1", "settle"): {**ob_base, "lease_owner": "w", "leased_until": "2099-01-01T00:00:00Z", "settle_body": "{\"x\":1}"}},
    )
    with pytest.raises(AssertionError, match="settle_body"):
        async_v1_answers._verify_outbox_transitions(
            [bad_claim], auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None, case_id="ctrl_ob_claim",
        )
    park_row = {**ob_base, "last_error": "transient", "next_attempt_at": "2026-10-06T00:01:01Z", "updated_at": "2026-10-06T00:00:01Z"}
    done_row = {**ob_base, "status": "done", "attempts": 1, "settle_body": None, "last_error": None, "next_attempt_at": None, "updated_at": "2026-10-06T00:00:02Z", "terminal_at": "2026-10-06T00:00:02Z"}
    enq_r, rep_r, sib_r = async_v1_answers._verify_outbox_transitions(
        [
            async_v1_answers._ObservedCommit(seq=1, owner="outbox_park", outbox_pre={("a1", "settle"): dict(ob_base)}, outbox_post={("a1", "settle"): dict(park_row)}),
            async_v1_answers._ObservedCommit(seq=2, owner="outbox_mark", outbox_pre={("a1", "settle"): dict(park_row)}, outbox_post={("a1", "settle"): dict(done_row)}),
        ],
        auth_id="a1", res_id="r1", kind="settle",
        extracted_outbox=async_v1_answers._extract_outbox_row(done_row),
        case_id="ctrl_ob_park_rep",
    )
    assert enq_r is None and len(rep_r) == 1 and rep_r[0]["last_error"] == "transient" and sib_r == []

    # Non-finalizer modifying authorization or reservation columns other than terminal_at fails.
    auth_payload = {
        "id": "a1", "workspace_id": "w1", "key_hash": "k1", "credit_reservation_id": "r1",
        "settled": True, "finalization_outcome": "settled", "finalized_cost_microdollars": 75,
        "gateway_request_id": None,
    }
    auth_row = {
        "authorization_id": "a1", "workspace_id": "w1", "key_hash": "k1", "reservation_id": "r1",
        "settled": True, "finalization_outcome": "settled", "finalized_cost_microdollars": 75,
        "gateway_request_id": None, "payload": json.dumps(auth_payload), "terminal_at": None,
    }
    auth_row_bad = {**auth_row, "finalized_cost_microdollars": 1, "payload": json.dumps({**auth_payload, "finalized_cost_microdollars": 1})}
    with pytest.raises(AssertionError, match="finalized_cost_microdollars"):
        async_v1_answers._verify_auth_res_transitions(
            [async_v1_answers._ObservedCommit(seq=1, owner="outbox_mark", auth_pre={"a1": auth_row}, auth_post={"a1": auth_row_bad})],
            db=SimpleNamespace(), auth_id="a1", res_id="r1", pre_gateway_request_id=None, case_id="ctrl_auth_mut",
        )
    res_row = {"reservation_id": "r1", "settled": True, "actual_micro": 75, "terminal_at": None}
    with pytest.raises(AssertionError, match="actual_micro"):
        async_v1_answers._verify_auth_res_transitions(
            [async_v1_answers._ObservedCommit(seq=1, owner="outbox_mark", res_pre={"r1": res_row}, res_post={"r1": {**res_row, "actual_micro": 1}})],
            db=SimpleNamespace(), auth_id="a1", res_id="r1", pre_gateway_request_id=None, case_id="ctrl_res_mut",
        )

    # Activity outbox silently mutated after commit fails.
    act_row = {"event_id": "g1", "event_kind": "activity", "payload": "{}", "shard": 0}
    with pytest.raises(AssertionError, match="row altered or overwritten"):
        async_v1_answers._verify_append_only_outboxes(
            [async_v1_answers._ObservedCommit(seq=1, owner="typed_finalize", activity_inserts=(dict(act_row),))],
            db=SimpleNamespace(operational_analytics_outbox=[{**act_row, "payload": "{\"a\":1}"}], analytics_outbox=[]),
            pre_activity=[], pre_benchmark=[], case_id="ctrl_act_mut",
        )

    # Multiple owned commits modifying credit or key rows fail, as does non-booking key counter mutation.
    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    cr_pre = {"total_credits": 100, "total_usage": 0, "reserved": 20, "in_debt": False, "billing_pause_causes": [], "pause_epoch": 0, "updated_at": None}
    cr_mid = {**cr_pre, "total_usage": 10, "reserved": 10}
    cr_end = {**cr_pre, "total_usage": 20, "reserved": 0}
    cr_db = SimpleNamespace(reservations={"r1": {"workspace_id": "w1", "credit_shard": 0}}, typed={CREDIT_BALANCE_TABLE: {("w1", 0): dict(cr_end)}, "tr_trust_event": {}})
    with pytest.raises(AssertionError, match="multiple owned commits modified target credit"):
        async_v1_answers._verify_credit_updated_at(
            cr_db, res_id="r1", pre_credit_rows={0: dict(cr_pre)}, pre_payment_claims={}, case_id="ctrl_two_cr",
            commits=[
                async_v1_answers._ObservedCommit(seq=1, owner="typed_finalize", credit_pre={("w1", 0): dict(cr_pre)}, credit_post={("w1", 0): dict(cr_mid)}, release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 0, 10, 10, (t0, t0)),)),
                async_v1_answers._ObservedCommit(seq=2, owner="typed_finalize", credit_pre={("w1", 0): dict(cr_mid)}, credit_post={("w1", 0): dict(cr_end)}, release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 0, 10, 10, (t0, t0)),)),
            ],
        )
    floors = spend_windows.window_floors(t0)
    kr_pre = {"usage": 0, "byok_usage": 0, "reserved": 10, "day_usage": 0, "week_usage": 0, "month_usage": 0, "day_start": floors["daily"], "week_start": floors["weekly"], "month_start": floors["monthly"]}
    kr_mid = {**kr_pre, "usage": 5, "reserved": 5}
    kr_end = {**kr_pre, "usage": 10, "reserved": 0}
    kr_db = SimpleNamespace(
        reservations={"r1": {"reservation_id": "r1", "workspace_id": "w1", "key_hash": "k1", "credit_shard": 0, "key_shard": 0, "settled": True}},
        typed={KEY_LIMIT_TABLE: {("k1", 0): dict(kr_end)}, CREDIT_BALANCE_TABLE: {}},
    )
    with pytest.raises(AssertionError, match="multiple owned commits modified target key"):
        async_v1_answers._extract_reservation(
            kr_db, "r1", now=async_v1.NOW, pre_res_settled=False, pre_key_windows={0: dict(kr_pre)}, expect_key_booking=True,
            commits=[
                async_v1_answers._ObservedCommit(seq=1, owner="typed_finalize", key_pre={("k1", 0): dict(kr_pre)}, key_post={("k1", 0): dict(kr_mid)}),
                async_v1_answers._ObservedCommit(seq=2, owner="typed_finalize", key_pre={("k1", 0): dict(kr_mid)}, key_post={("k1", 0): dict(kr_end)}),
            ],
        )
    with pytest.raises(AssertionError, match="operation without key booking altered key counter"):
        async_v1_answers._extract_reservation(
            kr_db, "r1", now=async_v1.NOW, pre_res_settled=True, pre_key_windows={0: dict(kr_pre)}, expect_key_booking=False,
            commits=[
                async_v1_answers._ObservedCommit(seq=1, owner="typed_finalize", key_pre={("k1", 0): dict(kr_pre)}, key_post={("k1", 0): dict(kr_end)}),
            ],
        )


def test_unrecognized_callbacks_fail_loudly_while_declared_independent_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 4: adapted/unrecognized callbacks and undeclared batches fail; _independent_transaction does not leak."""
    import contextvars
    import threading
    from dataclasses import asdict

    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router import storage_gcp_generations
    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
    from trusted_router.types import UsageType

    orig_run_in_tx = FakeSpannerDatabase.run_in_transaction
    orig_upsert_gen = storage_gcp_generations.upsert_generation_record
    y2k = dt.datetime(2000, 1, 1, tzinfo=dt.UTC)

    # J:392 with lambda-adapted repair callback (no __wrapped__) fails both with year-2000 and valid terminal_at.
    for inject_y2k in (True, False):
        def _adapt_run(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
            if getattr(fn, "__name__", None) == "txn" and "repair_durable_delivery" in getattr(fn, "__qualname__", ""):
                return orig_run_in_tx(self, lambda tx: fn(tx), *args, **kwargs)
            return orig_run_in_tx(self, fn, *args, **kwargs)

        def _y2k_upsert(tx: Any, pt: Any, gen: Any, *, terminal_at: Any, _flag: bool = inject_y2k) -> Any:
            return orig_upsert_gen(tx, pt, gen, terminal_at=y2k if _flag else terminal_at)

        with monkeypatch.context() as mp:
            mp.setattr(FakeSpannerDatabase, "run_in_transaction", _adapt_run)
            mp.setattr(storage_gcp_generations, "upsert_generation_record", _y2k_upsert)
            with pytest.raises(AssertionError, match="unrecognized transaction wrote target managed rows"):
                async_v1_answers.record_storage_fault("finish_activity_repair_succeeds_resolves_pending")

    # Direct callback (not adapted) with year-2000 terminal_at still fails on the repair clock window.
    with monkeypatch.context() as mp:
        mp.setattr(
            storage_gcp_generations, "upsert_generation_record",
            lambda tx, pt, gen, *, terminal_at: orig_upsert_gen(tx, pt, gen, terminal_at=y2k),
        )
        with pytest.raises(AssertionError, match="terminal_at"):
            async_v1_answers.record_storage_fault("finish_activity_repair_succeeds_resolves_pending")

    # Lambda-adapted worker mark inside _interleave_outbox_lookup (J:512) is NOT exempted by _interleaved().
    def _adapt_mark(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if "SpannerSettleOutbox.mark" in getattr(fn, "__qualname__", ""):
            return orig_run_in_tx(self, lambda tx: fn(tx), *args, **kwargs)
        return orig_run_in_tx(self, fn, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(FakeSpannerDatabase, "run_in_transaction", _adapt_mark)
        with pytest.raises(AssertionError, match="unrecognized transaction wrote target managed rows"):
            async_v1_answers.record_storage_fault("lookup_interleave_sync_pending_to_done_after_pre_apply_readback")

    # Undeclared db.batch() writing tr_credit_balance fails; non-done outbox lambda write fails.
    case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox",
        tag="ctrl:unrec_batch_and_outbox",
    )
    rt, stg = case.handler_runtime(), case.handler_settings()
    store, db, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)

    def _undeclared_batch() -> None:
        cr = dict(db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)])
        with db.batch() as batch:
            batch.insert_or_update(
                table=CREDIT_BALANCE_TABLE,
                columns=("workspace_id", "shard", "total_credits", "total_usage", "reserved"),
                values=[(async_v1.WORKSPACE_ID, 0, cr["total_credits"], cr["total_usage"], cr["reserved"])],
            )

    with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_undeclared_batch):
        with pytest.raises(AssertionError, match="unrecognized transaction wrote target managed rows"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_unrec_batch", group="fault", raw=case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store, db=db,
            )

    store2, db2, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    with async_v1_answers._swap_store(store2):
        r_acc, e_acc = async_v1_answers._setup_invoke(case.wire_bytes(), runtime=rt, settings=stg)
    assert e_acc is None and r_acc is not None and r_acc.status_code == 202

    def _undeclared_outbox_touch(_row: Any) -> None:
        key = (async_v1.AUTH_ID, "settle")
        db2.run_in_transaction(
            lambda tx: tx.pending_writes.append((
                "update_settle_outbox", key, {**db2.settle_outbox[key], "next_attempt_at": "2099-01-01T00:00:00Z"},
            )),
        )

    with async_v1_answers._interleave_outbox_lookup(after_hit=1, on_hit=_undeclared_outbox_touch):
        with pytest.raises(AssertionError, match="unrecognized transaction wrote target managed rows"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_unrec_outbox", group="fault", raw=case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store2, db=db2,
            )

    # _independent_transaction does not leak via copy_context() across threads or Context().run() on same thread.
    same_thread_empty: list[bool] = []
    other_thread_copied: list[bool] = []
    with async_v1_answers._independent_transaction():
        assert async_v1_answers._is_independent_transaction() is True
        contextvars.Context().run(lambda: same_thread_empty.append(async_v1_answers._is_independent_transaction()))
        copied_ctx = contextvars.copy_context()
        t = threading.Thread(target=copied_ctx.run, args=(lambda: other_thread_copied.append(async_v1_answers._is_independent_transaction()),))
        t.start()
        t.join(timeout=HANG)
        assert not t.is_alive()
    assert same_thread_empty == [False] and other_thread_copied == [False]
    assert async_v1_answers._is_independent_transaction() is False

    # Post-booking independent write overwriting credit and key captures post_booking_credit_shards and post_booking_key;
    # independent other-auth refund without _booking_actor("worker") also passes, while targeting target fails.
    store3, db3, claims3 = seed_open_reservation_for_case(case, runtime=rt, settings=stg, initial_credits=150)
    with async_v1_answers._swap_store(store3):
        r3, e3 = async_v1_answers._setup_invoke(case.wire_bytes(), runtime=rt, settings=stg)
    assert e3 is None and r3 is not None and r3.status_code == 202
    cand3 = handler.parse(case.wire_bytes()).snapshot.candidates[0]
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    with async_v1_answers._swap_store(store3), async_v1_answers._pinned_wall_time(async_v1.NOW):
        out_o, other_auth = store3.authorize_gateway_typed(
            workspace_id=async_v1.WORKSPACE_ID, key_hash=claims3.key_id,
            authorization_id="auth-post-ind-v1", estimate=10, has_credit_candidate=True,
            reservation_usage_type="Credits", model_id=cand3.model_id, provider=cand3.provider,
            requested_model_id=cand3.model_id, candidate_model_ids=[cand3.model_id],
            region=claims3.journal_region, endpoint_id=cand3.endpoint_id,
            candidate_endpoint_ids=[cand3.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
            app_id=None, tags=None, expires_at="2099-01-01T00:00:00Z", created_at=now_dt,
        )
    assert out_o == "accepted" and other_auth is not None and other_auth.credit_reservation_id is not None
    orig_mark = SpannerSettleOutbox.mark
    post_ran = [0]

    def _refund_after_mark(self: Any, *args: Any, **kwargs: Any) -> Any:
        out = orig_mark(self, *args, **kwargs)
        if post_ran[0] == 0:
            post_ran[0] += 1
            refunded = replace(other_auth)
            refunded.record_finalization(
                success=False, actual_microdollars=0, selected_usage_type=UsageType.CREDITS, generation=None,
            )
            with async_v1_answers._independent_transaction():
                fin = store3.typed_finalize_gateway(
                    reservation_id=other_auth.credit_reservation_id, authorization_id=other_auth.id,
                    success=False, actual_micro=0, settled_usage_type="Credits", now=now_dt,
                    authorization=refunded,
                    auth_body_settled=json.dumps(asdict(refunded), sort_keys=True, default=str),
                    generation_writes=[], generation=None,
                )
            assert fin["outcome"] == storage_gcp_authorize.SettleOutcome.SETTLED
        return out

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "mark", _refund_after_mark)
        post_rec = async_v1_answers._record_handle_call(
            case_id="ctrl_post_booking_ind", group="fault", raw=case.wire_bytes(), kind="settle",
            runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store3, db=db3,
        )
    assert post_rec["status"] == 200 and post_ran[0] == 1
    assert post_rec["reservation"]["credit_reserved"] == 0
    assert post_rec["reservation"]["post_booking_credit_shards"][0]["reserved"] == 10
    assert post_rec["reservation"]["post_booking_key"]["key_reserved"] == 10
    assert db3.typed[KEY_LIMIT_TABLE][(claims3.key_id, 0)]["reserved"] == 0

    # Booking the target itself inside _independent_transaction without request/worker actor fails.
    store4, db4, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)

    def _ind_book_target() -> None:
        t_auth = store4.get_gateway_authorization(async_v1.AUTH_ID)
        assert t_auth is not None and t_auth.credit_reservation_id is not None
        t_ref = replace(t_auth)
        t_ref.record_finalization(
            success=False, actual_microdollars=0, selected_usage_type=UsageType.CREDITS, generation=None,
        )
        with async_v1_answers._independent_transaction():
            store4.typed_finalize_gateway(
                reservation_id=t_auth.credit_reservation_id, authorization_id=t_auth.id,
                success=False, actual_micro=0, settled_usage_type="Credits", now=now_dt,
                authorization=t_ref, auth_body_settled=json.dumps(asdict(t_ref), sort_keys=True, default=str),
                generation_writes=[], generation=None,
            )

    with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_ind_book_target):
        with pytest.raises(AssertionError, match="independent transaction booked target"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_ind_book_target", group="fault", raw=case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store4, db=db4,
            )


def test_reentrant_queued_delivery_preserves_commit_metadata_and_rejects_reused_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5: commit-boundary metadata survives reentrant queued delivery and catches reused timestamps."""
    import contextvars
    from contextlib import contextmanager

    from trusted_router import storage_gcp_generations, storage_gcp_settle_outbox
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={},
        fixture="outbox",
        tag="ctrl:reentrant_metadata",
    )
    raw = case.wire_bytes()
    gen_id = async_v1.generation_id_for_authorization(async_v1.AUTH_ID)
    later_iso = "2026-10-06T00:00:06Z"

    def _run_schedule(*, isolated_context: bool, reuse_gen_ts: bool) -> tuple[dict[str, Any], list[Any]]:
        rt, stg = case.handler_runtime(), case.handler_settings()
        store, db, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
        with async_v1_answers._swap_store(store):
            r_acc, e_acc = async_v1_answers._setup_invoke(raw, runtime=rt, settings=stg, now=async_v1.NOW)
        assert e_acc is None and r_acc is not None and r_acc.status_code == 202

        fired = [False]
        earlier_gen_ta: list[Any] = []
        observed_commits: list[Any] = []
        orig_observe = async_v1_answers._observe_money_bookings
        orig_upsert_gen = storage_gcp_generations.upsert_generation_record

        @contextmanager
        def _tap_observe(**kwargs: Any) -> Any:
            with orig_observe(**kwargs) as bookings:
                yield bookings
            if kwargs.get("commits") is not None:
                observed_commits.extend(kwargs["commits"])

        def _run_worker_completion() -> None:
            outbox = SpannerSettleOutbox(db, store._param_types)
            pending = outbox.get(async_v1.AUTH_ID, "settle")
            assert pending is not None and pending.status == "pending", pending
            base_ta = earlier_gen_ta[0]
            assert isinstance(base_ta, dt.datetime), base_ta
            repair_dt = async_v1_answers._pinned_dt_module(base_ta + dt.timedelta(seconds=1))
            orig_gen_dt = storage_gcp_generations.dt
            storage_gcp_generations.dt = repair_dt
            try:
                if reuse_gen_ts:
                    def _reuse(tx: Any, pt: Any, gen: Any, *, terminal_at: Any) -> Any:
                        _ = terminal_at
                        return orig_upsert_gen(tx, pt, gen, terminal_at=base_ta)

                    with async_v1_answers._patch_attr(storage_gcp_generations, "upsert_generation_record", _reuse):
                        async_v1_answers._drain_complete_outbox_row(outbox, pending)
                else:
                    async_v1_answers._drain_complete_outbox_row(outbox, pending)
            finally:
                storage_gcp_generations.dt = orig_gen_dt
            # Advance _iso_now right after mark returns (still before queued delivery of the mark commit).
            storage_gcp_settle_outbox._iso_now = lambda: later_iso

        def _pre_observer(event: Any) -> None:
            if not fired[0] and event.owner == "typed_finalize" and gen_id in event.post_state["generation_records"]:
                fired[0] = True
                earlier_gen_ta.append(event.post_state["generation_records"][gen_id]["terminal_at"])
                if isolated_context:
                    contextvars.Context().run(_run_worker_completion)
                else:
                    _run_worker_completion()

        # Register the triggering observer BEFORE _record_handle_call installs the recorder.
        with monkeypatch.context() as mp, db.observe_commits(_pre_observer):
            mp.setattr(async_v1_answers, "_observe_money_bookings", _tap_observe)
            rec = async_v1_answers._record_handle_call(
                case_id="ctrl_reentrant_metadata", group="fault", raw=raw, kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store, db=db,
            )
        assert fired[0] is True
        return rec, observed_commits

    for isolated in (True, False):
        rec, commits = _run_schedule(isolated_context=isolated, reuse_gen_ts=False)
        assert rec["status"] == 200 and rec["charge"] == 75
        assert len(rec["count_calls"]) == 1 and rec["booked_by"] == "request"
        assert rec["outbox_row"]["status"] == "done"
        seqs = [c.seq for c in commits]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
        repair_commits = [c for c in commits if c.owner == "repair_delivery"]
        mark_commits = [c for c in commits if c.owner == "outbox_mark"]
        assert len(repair_commits) == 1 and repair_commits[0].op_kind == "repair"
        assert repair_commits[0].op_clock_window is not None
        assert len(mark_commits) == 1 and mark_commits[0].done_iso_window is not None
        assert mark_commits[0].done_iso_window[1] < later_iso
        with pytest.raises(AssertionError, match="terminal_at"):
            _run_schedule(isolated_context=isolated, reuse_gen_ts=True)

    # outbox_mark updated_at (done and backoff) and outbox_attach_refill timestamps are bounded by commit windows.
    base_ob = {"authorization_id": "a1", "intent_kind": "settle", "status": "pending", "attempts": 0, "settle_body": "{}"}
    win = ("2026-10-06T00:00:01Z", "2026-10-06T00:00:01Z")
    done_bad_ua = {
        **base_ob, "status": "done", "attempts": 1, "settle_body": None,
        "updated_at": "2000-01-01T00:00:00Z", "terminal_at": "2026-10-06T00:00:01Z",
    }
    with pytest.raises(AssertionError, match="updated_at"):
        async_v1_answers._verify_outbox_transitions(
            [async_v1_answers._ObservedCommit(
                seq=1, owner="outbox_mark", outbox_pre={("a1", "settle"): base_ob},
                outbox_post={("a1", "settle"): done_bad_ua}, done_iso_window=win,
            )],
            auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None, case_id="ctrl_mark_ua",
        )
    attach_bad = {**base_ob, "auto_refill_status": "pending", "auto_refill_updated_at": "2000-01-01T00:00:00Z"}
    with pytest.raises(AssertionError, match="auto_refill_updated_at"):
        async_v1_answers._verify_outbox_transitions(
            [async_v1_answers._ObservedCommit(
                seq=1, owner="outbox_attach_refill", outbox_pre={("a1", "settle"): base_ob},
                outbox_post={("a1", "settle"): attach_bad}, outbox_iso_window=win,
            )],
            auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None, case_id="ctrl_attach_ua",
        )


def test_independent_transaction_does_not_leak_to_nested_observer_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 26 step 3: _independent_transaction binds only to the declared transaction, not observer-started ones."""
    import contextvars
    from contextlib import contextmanager

    from trusted_router import storage_gcp_async_settle
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={},
        fixture="outbox",
        mode="sync",
        tag="ctrl:ind_reentrant",
    )
    raw = case.wire_bytes()
    y2k = dt.datetime(2000, 1, 1, tzinfo=dt.UTC)
    orig_gen_insert = storage_gcp_authorize.generation_insert_statement

    def _run_reentrant(*, isolated_context: bool, y2k_gen: bool) -> tuple[dict[str, Any], list[Any]]:
        rt, stg = case.handler_runtime(), case.handler_settings()
        store, db, claims = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
        parsed = handler.parse(raw)
        competing_row = handler.intent(parsed, claims, 75)
        fired = [False]
        observed: list[Any] = []
        orig_observe = async_v1_answers._observe_money_bookings

        @contextmanager
        def _tap(**kwargs: Any) -> Any:
            with orig_observe(**kwargs) as bookings:
                yield bookings
            if kwargs.get("commits") is not None:
                observed.extend(kwargs["commits"])

        def _pre_observer(event: Any) -> None:
            if (
                not fired[0]
                and event.owner is None
                and (async_v1.AUTH_ID, "settle") in event.post_state["settle_outbox"]
                and (async_v1.AUTH_ID, "settle") not in event.pre_state["settle_outbox"]
            ):
                fired[0] = True
                assert async_v1_answers._is_independent_transaction() is False

                def _complete() -> None:
                    outbox = SpannerSettleOutbox(db, store._param_types)
                    if y2k_gen:
                        def _bad_gen(pt: Any, gen: Any, *, terminal_at: Any) -> Any:
                            _ = terminal_at
                            return orig_gen_insert(pt, gen, terminal_at=y2k)

                        with async_v1_answers._patch_attr(storage_gcp_authorize, "generation_insert_statement", _bad_gen):
                            async_v1_answers._drain_complete_outbox_row(outbox, competing_row)
                    else:
                        async_v1_answers._drain_complete_outbox_row(outbox, competing_row)

                if isolated_context:
                    contextvars.Context().run(_complete)
                else:
                    _complete()

        with (
            monkeypatch.context() as mp,
            db.observe_commits(_pre_observer),
            async_v1_answers._interleave_outbox_lookup(insert_row=competing_row, after_miss=1),
        ):
            mp.setattr(async_v1_answers, "_observe_money_bookings", _tap)
            rec = async_v1_answers._record_handle_call(
                case_id="ctrl_ind_reentrant", group="fault", raw=raw, kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store, db=db,
            )
        assert fired[0] is True
        return rec, observed

    for isolated in (False, True):
        rec, commits = _run_reentrant(isolated_context=isolated, y2k_gen=False)
        assert rec["status"] == 200 and rec["charge"] == 75 and rec["booked_by"] == "worker"
        by_owner = [(c.owner, c.independent) for c in commits]
        assert by_owner[0] == (None, True), by_owner
        assert ("outbox_claim", False) in by_owner, by_owner
        assert ("typed_finalize", False) in by_owner, by_owner
        assert ("post_commit_analytics", False) in by_owner, by_owner
        assert ("outbox_mark", False) in by_owner, by_owner
        assert all(ind is False for owner, ind in by_owner[1:]), by_owner
        with pytest.raises(AssertionError, match="terminal_at"):
            _run_reentrant(isolated_context=isolated, y2k_gen=True)

    # Sequential second commit, nested fn commit, and batch-observer commit do not inherit independent;
    # nested enqueue from an enqueue observer does not inherit handler enqueue scope.
    rt, stg = case.handler_runtime(), case.handler_settings()
    store2, db2, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    commits2: list[Any] = []
    batch_nested_fired = [False]

    def _batch_obs(event: Any) -> None:
        if not batch_nested_fired[0] and ("note", "b1") in event.post_state["rows"]:
            batch_nested_fired[0] = True
            db2.run_in_transaction(lambda tx: tx.pending_writes.append(("insert_entity_dml", "note", "b2", "{}", None)))

    with (
        db2.observe_commits(_batch_obs),
        async_v1_answers._observe_money_bookings(target_store=store2, target_db=db2, commits=commits2),
    ):
        with async_v1_answers._independent_transaction():
            def _outer_tx(tx: Any) -> None:
                tx.pending_writes.append(("insert_entity_dml", "note", "t1", "{}", None))
                db2.run_in_transaction(lambda inner: inner.pending_writes.append(("insert_entity_dml", "note", "t_inner", "{}", None)))

            db2.run_in_transaction(_outer_tx)
            db2.run_in_transaction(lambda tx: tx.pending_writes.append(("insert_entity_dml", "note", "t2", "{}", None)))
        with async_v1_answers._independent_transaction():
            with db2.batch() as batch:
                batch.insert_or_update(table="tr_entities", columns=("kind", "id", "body"), values=[("note", "b1", "{}")])
    note_flags = {
        eid: c.independent
        for c in commits2
        for ek, eid in c.entity_keys
        if ek == "note"
    }
    assert note_flags == {"t1": True, "t_inner": False, "t2": False, "b1": True, "b2": False}, note_flags

    # Handler enqueue scope does not leak into a nested competing enqueue started by a commit observer.
    async_case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={},
        fixture="outbox",
        mode="async",
        tag="ctrl:enq_reentrant",
    )
    rt3, stg3 = async_case.handler_runtime(), async_case.handler_settings()
    store3, db3, claims3 = seed_open_reservation_for_case(async_case, runtime=rt3, settings=stg3)
    refund_case = async_v1.build_case(
        raw_usage={"input_tokens": 0, "output_tokens": 0},
        observed={},
        kind="refund",
        fixture="outbox",
        mode="async",
        tag="ctrl:enq_reentrant_ref",
    )
    ref_parsed = handler.parse(refund_case.wire_bytes())
    ref_row = handler.intent(ref_parsed, claims3, 0)
    enq_fired = [False]

    def _enq_obs(event: Any) -> None:
        if not enq_fired[0] and event.owner == "tr_async_settle_enqueue":
            enq_fired[0] = True
            assert async_v1_answers._is_enqueue_scope_active() is False
            storage_gcp_async_settle.enqueue(
                SpannerSettleOutbox(db3, store3._param_types), ref_row, handler.time.monotonic() + 2.0,
            )

    with db3.observe_commits(_enq_obs):
        with pytest.raises(AssertionError, match="unrecognized transaction wrote target managed rows"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_enq_reentrant", group="fault", raw=async_case.wire_bytes(), kind="settle",
                runtime=rt3, settings=stg3, synchronous=False, now=async_v1.NOW, store=store3, db=db3,
            )


def test_recorded_lease_winner_and_speculative_witnesses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Findings 6 and 7: recorded-lease winner and speculative/guard witnesses react to exact substitutions."""
    import inspect
    from contextlib import contextmanager

    from google.api_core.exceptions import FailedPrecondition

    # Finding 6: H:387 substitution flips recorded-then-worker-refund from 200/refunded/0 to 503/lease_recorded.
    lease_fid = "finish_leased_frontdoor_recorded_then_worker_refunded"
    lease_base = async_v1_answers.record_storage_fault(lease_fid)
    assert lease_base["status"] == 200 and lease_base["settlement_status"] == "refunded"
    assert lease_base["charge"] == 0 and lease_base["leased_charge"] == 0
    assert lease_base["booked_by"] == "worker" and len(lease_base["count_calls"]) == 1
    assert lease_base["outbox_row"]["status"] == "pending" and lease_base["outbox_row"]["attempts"] == 0
    assert lease_base["outbox_row"]["last_error"] == "fast path undecided"
    orig_finish = handler._finish
    finish_src = inspect.getsource(orig_finish)
    old_h = "    if result.status_code != 200:\n"
    new_h = "    if result.status_code != 200 or isinstance(outcome, LeaseRecordedOutcome):\n"
    assert finish_src.count(old_h) == 1
    reasons: list[str] = []
    orig_unavail = handler.unavailable

    def _rec_unavail(reason: Any, *args: Any, **kwargs: Any) -> Any:
        reasons.append(str(reason))
        return orig_unavail(reason, *args, **kwargs)

    try:
        with monkeypatch.context() as mp:
            mp.setattr(handler, "unavailable", _rec_unavail)
            exec(  # noqa: S102 - in-memory mutation control of local source
                compile(finish_src.replace(old_h, new_h, 1), str(inspect.getsourcefile(orig_finish)), "exec"),
                handler.__dict__,
            )
            lease_mut = async_v1_answers.record_storage_fault(lease_fid)
    finally:
        handler.__dict__["_finish"] = orig_finish
    assert lease_mut["status"] == 503 and reasons == ["lease_recorded"], (lease_mut["status"], reasons)

    # Finding 7 + remaining unwitnessed speculative-batch and typed-finalize-guard branches.
    @contextmanager
    def _mutate_typed_finalize(old: str, new: str) -> Any:
        orig_fn = storage_gcp_authorize.typed_finalize_atomic
        src = inspect.getsource(orig_fn)
        assert src.count(old) == 1, (old, src.count(old))
        exec(  # noqa: S102 - in-memory mutation control of local source
            compile(src.replace(old, new, 1), str(inspect.getsourcefile(orig_fn)), "exec"),
            storage_gcp_authorize.__dict__,
        )
        new_fn = storage_gcp_authorize.typed_finalize_atomic
        txn_code = async_v1_answers._nested_code(new_fn, "txn")
        tracked_code = async_v1_answers._nested_code(new_fn, "run", "tracked")
        async_v1_answers._CALLBACK_OWNERS[txn_code] = "typed_finalize"
        async_v1_answers._CALLBACK_OWNERS[tracked_code] = "typed_finalize"
        try:
            yield
        finally:
            async_v1_answers._CALLBACK_OWNERS.pop(txn_code, None)
            async_v1_answers._CALLBACK_OWNERS.pop(tracked_code, None)
            storage_gcp_authorize.__dict__["typed_finalize_atomic"] = orig_fn

    under = async_v1_answers.record_storage_fault("finish_sync_settle_speculative_under_hold_sequential_unavailable")
    assert under["status"] == 200 and under["charge"] == 75 and len(under["count_calls"]) == 1
    with _mutate_typed_finalize(
        '0 <= book_actual <= res["credit_reserved_micro"]',
        '0 <= book_actual == res["credit_reserved_micro"]',
    ):
        assert async_v1_answers.record_storage_fault(
            "finish_sync_settle_speculative_under_hold_sequential_unavailable",
        )["status"] == 503

    zero_c = async_v1_answers.record_storage_fault("finish_sync_settle_speculative_zero_charge_sequential_unavailable")
    assert zero_c["status"] == 200 and zero_c["charge"] == 0 and len(zero_c["count_calls"]) == 1
    for old_s, new_s in (
        ('0 <= book_actual <= res["credit_reserved_micro"]', '0 < book_actual <= res["credit_reserved_micro"]'),
        ('            and res["credit_reserved_micro"] > 0\n', '            and res["credit_reserved_micro"] > 1\n'),
    ):
        with _mutate_typed_finalize(old_s, new_s):
            assert async_v1_answers.record_storage_fault(
                "finish_sync_settle_speculative_zero_charge_sequential_unavailable",
            )["status"] == 503

    mid_out = async_v1_answers.record_storage_fault("finish_sync_settle_speculative_midnight_cross_sequential_unavailable")
    mid_ok = async_v1_answers.record_storage_fault("finish_sync_settle_speculative_midnight_cross_retries_sequential")
    assert mid_out["status"] == 503 and len(mid_out["count_calls"]) == 1
    assert mid_ok["status"] == 200 and mid_ok["charge"] == 75 and len(mid_ok["count_calls"]) == 1
    assert mid_ok["reservation"]["key_day_start"] == "2026-10-06T00:00:00Z"
    assert mid_ok["reservation"]["key_day_usage"] == 75 and mid_ok["reservation"]["key_usage"] == 76
    for old_s, new_s in (
        ("any(current_floors[window] > floor for window, floor in sampled_floors.items())", "False"),
        (
            "any(current_floors[window] > floor for window, floor in sampled_floors.items())",
            "all(current_floors[window] > floor for window, floor in sampled_floors.items())",
        ),
    ):
        with _mutate_typed_finalize(old_s, new_s):
            m_out = async_v1_answers.record_storage_fault(
                "finish_sync_settle_speculative_midnight_cross_sequential_unavailable",
            )
            m_ok = async_v1_answers.record_storage_fault(
                "finish_sync_settle_speculative_midnight_cross_retries_sequential",
            )
        assert m_out["status"] == 200 and m_out["charge"] == 75
        assert m_ok["status"] == 200 and m_ok["reservation"]["key_day_start"] == "2026-10-05T00:00:00Z"
        assert m_ok["reservation"]["key_day_usage"] == 76

    ref_seq = async_v1_answers.record_storage_fault("finish_sync_refund_sequential_credit_release_unavailable")
    assert ref_seq["status"] == 503 and len(ref_seq["count_calls"]) == 1
    with _mutate_typed_finalize('speculate and success and not res["settled"]', 'speculate and not res["settled"]'):
        ref_mut = async_v1_answers.record_storage_fault("finish_sync_refund_sequential_credit_release_unavailable")
    assert ref_mut["status"] == 200 and ref_mut["charge"] == 0

    dec0 = async_v1_answers.record_storage_fault("finish_sync_decide_zero_credit_hold_zero_charge_lock_unavailable")
    assert dec0["status"] == 200 and dec0["charge"] == 0 and len(dec0["count_calls"]) == 1
    with _mutate_typed_finalize('            and res["credit_reserved_micro"] > 0\n', ""):
        dec0_mut = async_v1_answers.record_storage_fault(
            "finish_sync_decide_zero_credit_hold_zero_charge_lock_unavailable",
        )
    assert dec0_mut["status"] == 503

    fold_r = async_v1_answers.record_storage_fault("finish_sync_settle_speculative_fold_retention_second_batch_unavailable")
    assert fold_r["status"] == 200 and fold_r["charge"] == 75 and len(fold_r["count_calls"]) == 1
    with _mutate_typed_finalize("fold_retention = fold_tail and fence_retention", "fold_retention = False"):
        assert async_v1_answers.record_storage_fault(
            "finish_sync_settle_speculative_fold_retention_second_batch_unavailable",
        )["status"] == 503

    no_act = async_v1_answers.record_storage_fault("finish_sync_settle_activity_outbox_disabled_leaves_retention_unarmed")
    assert no_act["status"] == 200 and no_act["charge"] == 75
    assert no_act["authorization"]["terminal_at_set"] is False and no_act["reservation"]["terminal_at_set"] is False
    for old_s, new_s in (
        ("async_fence and activity_durable and resolved_outbox_available", "async_fence and resolved_outbox_available"),
        ("fold_retention = fold_tail and fence_retention", "fold_retention = fold_tail"),
    ):
        with _mutate_typed_finalize(old_s, new_s):
            na_mut = async_v1_answers.record_storage_fault(
                "finish_sync_settle_activity_outbox_disabled_leaves_retention_unarmed",
            )
        assert na_mut["authorization"]["terminal_at_set"] is True and na_mut["reservation"]["terminal_at_set"] is True

    leg = async_v1_answers.record_storage_fault("finish_sync_settle_legacy_entity_authorization_typed_zero_fallback")
    assert leg["status"] == 200 and leg["charge"] == 75 and len(leg["count_calls"]) == 1
    with _mutate_typed_finalize('reasons.append("typed_zero")', "reasons.append(None)"):
        with pytest.raises(FailedPrecondition):
            async_v1_answers.record_storage_fault("finish_sync_settle_legacy_entity_authorization_typed_zero_fallback")

    k_short = async_v1_answers.record_storage_fault("finish_pending_row_key_release_shortfall_errors")
    assert k_short["status"] == 503 and k_short["outbox_row"]["attempts"] == 1
    with _mutate_typed_finalize('if res["key_reserved_micro"] > 0 and key_count != 1:', "if False:"):
        try:
            k_mut = async_v1_answers.record_storage_fault("finish_pending_row_key_release_shortfall_errors")
        except AssertionError:
            pass
        else:
            assert k_mut["status"] == 200


def test_legacy_fallback_sibling_intents_and_uncaptured_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 26 step 1: legacy fallback records, sibling intent changes, and uncaptured tables are guarded."""
    import inspect

    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router import storage_gcp_counter_dml
    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE

    fid = "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback"
    base = async_v1_answers.record_storage_fault(fid)
    gen_id = async_v1.generation_id_for_authorization(async_v1.AUTH_ID)
    assert base["status"] == 200 and base["handoff"] == "sync" and "authorization" not in base
    lr = base["legacy_records"]
    assert set(lr) == {"authorization", "generation", "generation_by_workspace"}
    assert lr["authorization"]["id"] == async_v1.AUTH_ID
    assert lr["authorization"]["body"]["settled"] is True and lr["authorization"]["body"].get("gateway_request_id") is None
    assert lr["authorization"]["updated_at_set"] is True
    assert lr["generation"]["id"] == gen_id and lr["generation"]["body"]["total_cost_microdollars"] == 75
    assert len(lr["generation_by_workspace"]) == 1
    assert lr["generation_by_workspace"][0]["body"] == {"generation_id": gen_id}
    assert lr["generation_by_workspace"][0]["id"].endswith(f"#{gen_id}")

    # 1a. Legacy authorization gateway_request_id mutated from None -> "rlog_mut" is rejected.
    orig_update_ent = storage_gcp_counter_dml.update_entity_body_dml

    def _mut_leg_auth_grid(tx: Any, pt: Any, kind: str, eid: str, body_json: str, now: Any) -> int:
        if kind == "gateway_authorization":
            doc = json.loads(body_json)
            doc["gateway_request_id"] = "rlog_mut"
            body_json = json.dumps(doc, separators=(",", ":"), sort_keys=True)
        return orig_update_ent(tx, pt, kind, eid, body_json, now)

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_counter_dml, "update_entity_body_dml", _mut_leg_auth_grid)
        with pytest.raises(AssertionError, match="gateway_request_id payload changed"):
            async_v1_answers.record_storage_fault(fid)

    # 1b. Legacy authorization payload change (e.g. finalized_cost_microdollars) changes the record.
    def _mut_leg_auth_cost(tx: Any, pt: Any, kind: str, eid: str, body_json: str, now: Any) -> int:
        if kind == "gateway_authorization":
            doc = json.loads(body_json)
            doc["finalized_cost_microdollars"] = 1
            body_json = json.dumps(doc, separators=(",", ":"), sort_keys=True)
        return orig_update_ent(tx, pt, kind, eid, body_json, now)

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_counter_dml, "update_entity_body_dml", _mut_leg_auth_cost)
        mut_ac = async_v1_answers.record_storage_fault(fid)
    assert mut_ac["legacy_records"]["authorization"]["body"]["finalized_cost_microdollars"] == 1
    assert mut_ac["legacy_records"]["authorization"]["body_raw_sha256"] != lr["authorization"]["body_raw_sha256"]
    assert async_v1_answers._serialize_record(mut_ac) != async_v1_answers._serialize_record(base)

    # 1c. Legacy generation cost changed 75 -> 1 changes legacy_records while typed generation stays 75.
    orig_insert_ent = storage_gcp_counter_dml.insert_entity_dml_at

    def _mut_leg_gen_cost(tx: Any, pt: Any, kind: str, eid: str, body_json: str, now: Any) -> None:
        if kind == "generation":
            doc = json.loads(body_json)
            doc["total_cost_microdollars"] = 1
            body_json = json.dumps(doc, separators=(",", ":"), sort_keys=True)
        orig_insert_ent(tx, pt, kind, eid, body_json, now)

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_counter_dml, "insert_entity_dml_at", _mut_leg_gen_cost)
        mut_gc = async_v1_answers.record_storage_fault(fid)
    assert mut_gc["generation"]["total_cost_microdollars"] == 75
    assert mut_gc["legacy_records"]["generation"]["body"]["total_cost_microdollars"] == 1
    assert async_v1_answers._serialize_record(mut_gc) != async_v1_answers._serialize_record(base)

    # 1d. Removing legacy generation and workspace-index inserts changes the record.
    def _skip_leg_inserts(tx: Any, pt: Any, kind: str, eid: str, body_json: str, now: Any) -> None:
        if kind in ("generation", "generation_by_workspace"):
            return
        orig_insert_ent(tx, pt, kind, eid, body_json, now)

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_counter_dml, "insert_entity_dml_at", _skip_leg_inserts)
        mut_drop = async_v1_answers.record_storage_fault(fid)
    assert set(mut_drop["legacy_records"]) == {"authorization"}
    assert async_v1_answers._serialize_record(mut_drop) != async_v1_answers._serialize_record(base)

    # 1e. Mutating generation_by_workspace key changes record; wrong generation_id in body is rejected.
    def _mut_gbw_key(tx: Any, pt: Any, kind: str, eid: str, body_json: str, now: Any) -> None:
        if kind == "generation_by_workspace":
            eid = eid.replace("2026-10-06", "2026-10-05", 1)
        orig_insert_ent(tx, pt, kind, eid, body_json, now)

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_counter_dml, "insert_entity_dml_at", _mut_gbw_key)
        mut_gbw = async_v1_answers.record_storage_fault(fid)
    assert mut_gbw["legacy_records"]["generation_by_workspace"][0]["id"] != lr["generation_by_workspace"][0]["id"]

    def _mut_gbw_body(tx: Any, pt: Any, kind: str, eid: str, body_json: str, now: Any) -> None:
        if kind == "generation_by_workspace":
            body_json = json.dumps({"generation_id": "gen-wrong"})
        orig_insert_ent(tx, pt, kind, eid, body_json, now)

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_counter_dml, "insert_entity_dml_at", _mut_gbw_body)
        with pytest.raises(AssertionError, match="generation_id"):
            async_v1_answers.record_storage_fault(fid)

    # 2. Parking the opposite sibling intent after _resolve_row changes both J:490 and J:491.
    orig_finish = handler._finish
    finish_src = inspect.getsource(orig_finish)
    anchor = "        _resolve_finish_row(outcome)\n"
    assert finish_src.count(anchor) == 1
    planted = anchor + (
        '        if existing is None and row.intent_kind == "settle" and outcome == "settled_now":\n'
        '            outbox.park(row.authorization_id, "refund", lease_owner=None, '
        'retry_after_seconds=3600, note="fast path undecided")\n'
    )
    for sib_fid in (
        "finish_sync_settle_overrun_with_pending_refund_sibling",
        "finish_sync_settle_overrun_with_pending_refund_sibling_debt_read_unavailable",
    ):
        sib_base = async_v1_answers.record_storage_fault(sib_fid)
        assert "sibling_outbox_changes" not in sib_base
        try:
            exec(  # noqa: S102 - in-memory mutation control of local source
                compile(finish_src.replace(anchor, planted, 1), str(inspect.getsourcefile(orig_finish)), "exec"),
                handler.__dict__,
            )
            sib_mut = async_v1_answers.record_storage_fault(sib_fid)
        finally:
            handler.__dict__["_finish"] = orig_finish
        assert len(sib_mut["sibling_outbox_changes"]) == 1
        chg = sib_mut["sibling_outbox_changes"][0]
        assert chg["intent_kind"] == "refund" and chg["owner"] == "outbox_park"
        assert chg["before"]["next_attempt_at"] == "2026-10-06T00:00:01Z" and chg["before"]["last_error"] is None
        assert chg["after"]["next_attempt_at"] == "2026-10-06T01:00:01Z"
        assert chg["after"]["last_error"] == "fast path undecided"
        assert async_v1_answers._serialize_record(sib_mut) != async_v1_answers._serialize_record(sib_base)

    # Silent out-of-commit edit to an untouched sibling intent fails continuity.
    ob_ref = {"authorization_id": "a1", "intent_kind": "refund", "status": "pending", "attempts": 0, "settle_body": "{}"}
    with pytest.raises(AssertionError, match="changed without commit"):
        async_v1_answers._verify_outbox_transitions(
            [], auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None, case_id="ctrl_sib_silent",
            pre_outbox_rows={("a1", "refund"): dict(ob_ref)},
            db=SimpleNamespace(settle_outbox={("a1", "refund"): {**ob_ref, "last_error": "silent"}}),
        )

    # 3. Class: owned commit writing uncaptured tables or extra tracked-row columns fails loudly.
    sync_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:uncaptured")
    for label, extra_op, match_re in (
        ("earnings", ("insert_typed_dml", "tr_earnings_balance", ("u1", 0), {"user_id": "u1", "shard": 0, "total_earned": 1, "total_transferred": 0}), "uncaptured table"),
        ("movement", ("insert_typed_dml", "tr_credit_movement", ("user:u1", "m1"), {"account_id": "user:u1", "movement_id": "m1"}), "uncaptured table"),
        ("stage_d", ("insert_stage_d_policy_watermark", "us", {"plane": "us", "version": 1}), "uncaptured table"),
        ("api_key", ("insert_entity_dml", "api_key", "k-extra", "{}", None), "uncaptured table"),
        ("credit_entity", ("insert_entity_dml", "credit", async_v1.WORKSPACE_ID, "{}", None), "uncaptured table"),
        ("trust_abuse", ("insert_typed_dml", "tr_trust_event", (async_v1.WORKSPACE_ID, "ev-1"), {"kind": "abuse"}), "non-payment trust event"),
    ):
        rt, stg = sync_case.handler_runtime(), sync_case.handler_settings()
        store, db, _ = seed_open_reservation_for_case(sync_case, runtime=rt, settings=stg)
        orig_try = FakeSpannerDatabase._try_commit
        injected = [False]

        def _inject(self: Any, txn: Any, _op: Any = extra_op, _db: Any = db, _inj: list[bool] = injected, _orig: Any = orig_try) -> bool:
            if self is _db and txn.owner == "typed_finalize" and not _inj[0]:
                _inj[0] = True
                txn.pending_writes.append(_op)
            return _orig(self, txn)

        with monkeypatch.context() as mp:
            mp.setattr(FakeSpannerDatabase, "_try_commit", _inject)
            with pytest.raises(AssertionError, match=match_re):
                async_v1_answers._record_handle_call(
                    case_id=f"ctrl_uncap_{label}", group="fault", raw=sync_case.wire_bytes(), kind="settle",
                    runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store, db=db,
                )

    # Extra non-tracked column change on tr_credit_balance (trust_tier) fails.
    rt, stg = sync_case.handler_runtime(), sync_case.handler_settings()
    store, db, _ = seed_open_reservation_for_case(sync_case, runtime=rt, settings=stg)
    orig_try = FakeSpannerDatabase._try_commit
    injected_cr = [False]

    def _inject_cr_col(self: Any, txn: Any) -> bool:
        if self is db and txn.owner == "typed_finalize" and not injected_cr[0]:
            for idx, op in enumerate(txn.pending_writes):
                if op[0] == "update_typed" and op[1] == CREDIT_BALANCE_TABLE:
                    injected_cr[0] = True
                    txn.pending_writes[idx] = ("update_typed", op[1], op[2], {**op[3], "trust_tier": 99})
                    break
        return orig_try(self, txn)

    with monkeypatch.context() as mp:
        mp.setattr(FakeSpannerDatabase, "_try_commit", _inject_cr_col)
        with pytest.raises(AssertionError, match="non-tracked column change"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_cr_extra_col", group="fault", raw=sync_case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store, db=db,
            )


def test_paid_independent_settlement_and_target_identity_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 26 step 2: booking, generation, activity, and benchmark share one target identity scope."""
    from tests.fakes.spanner import FakeSpannerDatabase

    target_gen = async_v1.generation_id_for_authorization(async_v1.AUTH_ID)
    target_bench = async_v1_answers._benchmark_id_for_generation(target_gen)

    # 1. Target 200 sync settle while unrelated worker settles another authorization for 10.
    sync_rec = async_v1_answers.record_storage_fault(
        "finish_credit_independent_other_auth_paid_settle_during_lookup",
    )
    other_sync_gen = async_v1.generation_id_for_authorization("auth-independent-paid-v1")
    other_sync_bench = async_v1_answers._benchmark_id_for_generation(other_sync_gen)
    assert sync_rec["status"] == 200 and sync_rec["charge"] == 75 and sync_rec["booked_by"] == "request"
    assert len(sync_rec["count_calls"]) == 1
    assert sync_rec["reservation"]["credit_total_usage"] == 85 and sync_rec["reservation"]["credit_reserved"] == 0
    assert sync_rec["generation"]["id"] == target_gen and sync_rec["generation"]["total_cost_microdollars"] == 75
    assert [e["event_id"] for e in sync_rec["activity_events"]] == [target_gen]
    assert [e["event_id"] for e in sync_rec["benchmark_events"]] == [target_bench]
    ind_sync = sync_rec["independent_records"]
    assert [g["id"] for g in ind_sync["generations"]] == [other_sync_gen]
    assert ind_sync["generations"][0]["total_cost_microdollars"] == 10
    assert [e["event_id"] for e in ind_sync["activity_events"]] == [other_sync_gen]
    assert [e["event_id"] for e in ind_sync["benchmark_events"]] == [other_sync_bench]
    assert async_v1_answers._serialize_record(sync_rec) == async_v1_answers._serialize_record(
        async_v1_answers.record_storage_fault("finish_credit_independent_other_auth_paid_settle_during_lookup"),
    )

    # 2. Target 202 async pending while unrelated worker settles another authorization for 10 after enqueue.
    async_rec = async_v1_answers.record_storage_fault(
        "finish_credit_independent_other_auth_paid_settle_after_async_enqueue",
    )
    other_async_gen = async_v1.generation_id_for_authorization("auth-independent-paid-async-v1")
    other_async_bench = async_v1_answers._benchmark_id_for_generation(other_async_gen)
    assert async_rec["status"] == 202 and async_rec["handoff"] == "outbox" and async_rec["booked_by"] == "none"
    assert async_rec["reservation"]["settled"] is False and async_rec["reservation"]["credit_reserved_micro"] == 75
    assert async_rec["reservation"]["credit_total_usage"] == 10 and async_rec["reservation"]["credit_reserved"] == 75
    assert "generation" not in async_rec and "activity_events" not in async_rec and "benchmark_events" not in async_rec
    ind_async = async_rec["independent_records"]
    assert [g["id"] for g in ind_async["generations"]] == [other_async_gen]
    assert ind_async["generations"][0]["total_cost_microdollars"] == 10
    assert [e["event_id"] for e in ind_async["activity_events"]] == [other_async_gen]
    assert [e["event_id"] for e in ind_async["benchmark_events"]] == [other_async_bench]

    # 3. Request actor writing a non-target generation, activity, or benchmark is rejected even if another auth exists.
    case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:req_scope")
    rt, stg = case.handler_runtime(), case.handler_settings()
    store, db, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    bogus_gen = async_v1.generation_id_for_authorization("auth-stranger-scope")
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    bogus_row = {
        "generation_id": bogus_gen, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID,
        "created_at": now_dt, "terminal_at": now_dt,
        "payload": json.dumps({"id": bogus_gen, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID, "created_at": "2026-10-06T00:00:01Z"}),
    }
    for label, owner_want, op, match_re in (
        ("gen", "typed_finalize", ("insert_generation", bogus_gen, bogus_row), "unexpected generation"),
        ("act", "typed_finalize", ("insert_operational_analytics_outbox", {"shard": 0, "event_kind": "activity", "event_id": bogus_gen, "payload": json.dumps({"generation_id": bogus_gen})}), "unexpected activity"),
        ("bench", "post_commit_analytics", ("insert_analytics_outbox", {"shard": 0, "event_id": "bench-stranger", "payload": json.dumps({"id": "bench-stranger"})}), "unexpected benchmark"),
    ):
        st2, db2, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
        orig_try = FakeSpannerDatabase._try_commit
        fired = [False]

        def _inj(self: Any, txn: Any, _db: Any = db2, _ow: str = owner_want, _op: Any = op, _f: list[bool] = fired, _orig: Any = orig_try) -> bool:
            if self is _db and txn.owner == _ow and not _f[0]:
                _f[0] = True
                txn.pending_writes.append(_op)
            return _orig(self, txn)

        with monkeypatch.context() as mp:
            mp.setattr(FakeSpannerDatabase, "_try_commit", _inj)
            with pytest.raises(AssertionError, match=match_re):
                async_v1_answers._record_handle_call(
                    case_id=f"ctrl_req_scope_{label}", group="fault", raw=case.wire_bytes(), kind="settle",
                    runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st2, db=db2,
                )
    # Worker commit writing an unknown benchmark ID (not tied to any other authorization) is rejected.
    st_w, db_w, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)

    def _worker_bogus_bench() -> None:
        with async_v1_answers._booking_actor("worker"), db_w.transaction_owners(lambda *_a: "post_commit_analytics"):
            db_w.run_in_transaction(
                lambda tx: tx.pending_writes.append((
                    "insert_analytics_outbox",
                    {"shard": 0, "event_id": "bench-unknown-worker", "payload": json.dumps({"id": "bench-unknown-worker"})},
                )),
            )

    with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_worker_bogus_bench):
        with pytest.raises(AssertionError, match="unexpected benchmark"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_worker_bogus_bench", group="fault", raw=case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st_w, db=db_w,
            )


def test_leased_return_and_mark_done_reconciliation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 26 step 6: successful leased returns check key_hash and shard-count reads; mark-done is two-way."""
    import inspect

    from google.api_core.exceptions import ServiceUnavailable

    from trusted_router import storage_gcp, storage_gcp_settle_outbox
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    # Nit 1: both post-commit substitutions on J:429 and J:430 are rejected.
    orig_leased = storage_gcp.SpannerStore.typed_finalize_leased_result
    leased_src = inspect.getsource(orig_leased)
    ret_anchor = "        return (\n            TypedFinalizeResult(finalized=True, activity_indexed=True, request_record_typed=True),\n            authorization,\n        )\n"
    assert leased_src.count(ret_anchor) == 1
    dedented = "\n".join(line[4:] if line.startswith("    ") else line for line in leased_src.splitlines()) + "\n"
    dedented_anchor = "\n".join(line[4:] for line in ret_anchor.splitlines()) + "\n"
    for _label, prefix, match_re in (
        ("other_key", '    authorization = copy.deepcopy(authorization); authorization.key_hash = "other-key"\n', "other-key"),
        ("second_lookup", "    self._leased_key_usage_shard_count(authorization.key_hash)\n", "multiple shard-count reads"),
        ("other_id", '    authorization = copy.deepcopy(authorization); authorization.id = "auth-wrong"\n', "authorization id mismatch"),
    ):
        ns = dict(storage_gcp.__dict__)
        exec(  # noqa: S102 - in-memory mutation control of local source
            compile(dedented.replace(dedented_anchor, prefix + dedented_anchor, 1), str(inspect.getsourcefile(orig_leased)), "exec"),
            ns,
        )
        mut_fn = ns["typed_finalize_leased_result"]
        txn_code = async_v1_answers._nested_code(mut_fn, "txn")
        async_v1_answers._CALLBACK_OWNERS[txn_code] = "leased_finalize"
        try:
            for fid in ("finish_leased_paid_settle_finalizes", "finish_leased_paid_settle_sharded_finalizes"):
                with monkeypatch.context() as mp:
                    mp.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", mut_fn)
                    with pytest.raises(AssertionError, match=match_re):
                        async_v1_answers.record_storage_fault(fid)
        finally:
            async_v1_answers._CALLBACK_OWNERS.pop(txn_code, None)

    # Lost reply on typed_finalize_leased_result still uses commit evidence alone.
    lost_ns = dict(storage_gcp.__dict__)
    lost_ns["ServiceUnavailable"] = ServiceUnavailable
    exec(  # noqa: S102 - in-memory mutation control of local source
        compile(
            dedented.replace(dedented_anchor, '    raise ServiceUnavailable("lost leased reply")\n', 1),
            str(inspect.getsourcefile(orig_leased)),
            "exec",
        ),
        lost_ns,
    )
    lost_fn = lost_ns["typed_finalize_leased_result"]
    lost_code = async_v1_answers._nested_code(lost_fn, "txn")
    async_v1_answers._CALLBACK_OWNERS[lost_code] = "leased_finalize"
    try:
        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", lost_fn)
            lost_rec = async_v1_answers.record_storage_fault("finish_leased_paid_settle_finalizes")
        assert lost_rec["status"] == 200 and lost_rec["booked_by"] == "request" and lost_rec["charge"] == 75
    finally:
        async_v1_answers._CALLBACK_OWNERS.pop(lost_code, None)

    # Nit 2: _mark_done_tx returning False after a real done write (even inside outbox.mark) or True without one fails.
    orig_md = storage_gcp_settle_outbox._mark_done_tx

    def _md_false_after_write(*args: Any, **kwargs: Any) -> bool:
        orig_md(*args, **kwargs)
        return False

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_settle_outbox, "_mark_done_tx", _md_false_after_write)
        with pytest.raises(AssertionError, match="disagreed with staged done write"):
            async_v1_answers.record_storage_fault("finish_activity_repair_succeeds_resolves_pending")

    case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag="ctrl:md_two_way")
    rt, stg = case.handler_runtime(), case.handler_settings()
    store, db, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    with async_v1_answers._swap_store(store):
        r_acc, e_acc = async_v1_answers._setup_invoke(case.wire_bytes(), runtime=rt, settings=stg)
    assert e_acc is None and r_acc is not None and r_acc.status_code == 202
    outbox = SpannerSettleOutbox(db, store._param_types)

    def _md_true_without_write(*_args: Any, **_kwargs: Any) -> bool:
        return True

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_settle_outbox, "_mark_done_tx", _md_true_without_write)
        with pytest.raises(AssertionError, match="disagreed with staged done write"):
            with async_v1_answers._observe_money_bookings(target_store=store, target_db=db):
                outbox.mark(async_v1.AUTH_ID, "settle", done=True, lease_owner=None)

    orig_park = SpannerSettleOutbox.park

    def _park_false_after_write(self: Any, *args: Any, **kwargs: Any) -> bool:
        assert orig_park(self, *args, **kwargs) is True
        return False

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "park", _park_false_after_write)
        with pytest.raises(AssertionError, match="outbox_park return disagreed"):
            with async_v1_answers._observe_money_bookings(target_store=store, target_db=db):
                outbox.park(async_v1.AUTH_ID, "settle", lease_owner=None, retry_after_seconds=60, note="x")


def test_counter_writes_checked_when_reservation_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 27 step 1: credit, key, claim, and workspace checks still run when the reservation is absent."""
    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router import storage_gcp_counter_dml
    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    fid = "finish_pending_row_missing_reservation_marks_dead"
    base = async_v1_answers.record_storage_fault(fid)
    assert base["status"] == 503 and "reservation" not in base and base["outbox_row"]["status"] == "dead"

    orig_defer = SpannerSettleOutbox._defer_retention
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    floors = spend_windows.window_floors(now_dt)

    # 1. Reviewer control: real release_credit inside the owned outbox-mark txn when reservation is missing.
    for hold in (0, 75):
        def _defer_with_credit(
            self: Any, transaction: Any, authorization_id: str, reservation_id: Any, _hold: int = hold,
        ) -> None:
            orig_defer(self, transaction, authorization_id, reservation_id)
            if reservation_id not in transaction.db.reservations:
                storage_gcp_counter_dml.release_credit(
                    transaction, self._pt, async_v1.WORKSPACE_ID, _hold, 75, shard=0,
                )

        with monkeypatch.context() as mp:
            mp.setattr(SpannerSettleOutbox, "_defer_retention", _defer_with_credit)
            with pytest.raises(AssertionError, match="release_credit"):
                async_v1_answers.record_storage_fault(fid)

    # 2. Raw credit-balance DML bypassing release_credit, and release_key on the target key, when reservation is missing.
    def _defer_with_raw_credit(
        self: Any, transaction: Any, authorization_id: str, reservation_id: Any,
    ) -> None:
        orig_defer(self, transaction, authorization_id, reservation_id)
        if reservation_id not in transaction.db.reservations:
            cur = dict(transaction.db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)])
            cur["total_usage"] += 75
            transaction.pending_writes.append(("update_typed", CREDIT_BALANCE_TABLE, (async_v1.WORKSPACE_ID, 0), cur))

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "_defer_retention", _defer_with_raw_credit)
        with pytest.raises(AssertionError, match="credit"):
            async_v1_answers.record_storage_fault(fid)

    def _defer_with_key(
        self: Any, transaction: Any, authorization_id: str, reservation_id: Any,
    ) -> None:
        orig_defer(self, transaction, authorization_id, reservation_id)
        if reservation_id not in transaction.db.reservations:
            storage_gcp_counter_dml.release_key(
                transaction, self._pt, async_v1.KEY_ID, 0, 75, book_to_byok=False, window_floors=floors,
            )

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "_defer_retention", _defer_with_key)
        with pytest.raises(AssertionError, match="key"):
            async_v1_answers.record_storage_fault(fid)

    # 3. release_credit under a credit-balance owner when reservation is absent, or when both auth and res are absent.
    cr_pre = {"total_credits": 100, "total_usage": 0, "reserved": 0, "in_debt": False, "billing_pause_causes": [], "pause_epoch": 0, "updated_at": None}
    cr_post = {**cr_pre, "total_usage": 75}
    auth_only_db = SimpleNamespace(
        reservations={},
        gateway_authorizations={"a1": {"workspace_id": "w1", "key_hash": "k1"}},
        typed={CREDIT_BALANCE_TABLE: {("w1", 0): dict(cr_post)}, "tr_trust_event": {}},
    )
    rc_commit = async_v1_answers._ObservedCommit(
        seq=1, owner="typed_finalize",
        credit_pre={("w1", 0): dict(cr_pre)},
        credit_post={("w1", 0): dict(cr_post)},
        release_credit_calls=(async_v1_answers._ReleaseCreditCall("w1", 0, 0, 75, (now_dt, now_dt)),),
    )
    with pytest.raises(AssertionError, match="release_credit called without target reservation"):
        async_v1_answers._verify_credit_updated_at(
            auth_only_db, res_id="r1", auth_id="a1", pre_credit_rows={0: dict(cr_pre)},
            pre_payment_claims={}, case_id="ctrl_rc_no_res", commits=[rc_commit],
        )
    no_id_db = SimpleNamespace(
        reservations={}, gateway_authorizations={}, typed={CREDIT_BALANCE_TABLE: {("w1", 0): dict(cr_post)}},
    )
    with pytest.raises(AssertionError, match="without target workspace"):
        async_v1_answers._verify_credit_updated_at(
            no_id_db, res_id="r1", auth_id="a1", pre_credit_rows=None, case_id="ctrl_rc_no_id", commits=[rc_commit],
        )
    with pytest.raises(AssertionError, match="changed without commit"):
        async_v1_answers._verify_credit_updated_at(
            auth_only_db, res_id="r1", auth_id="a1", pre_credit_rows={0: dict(cr_pre)},
            pre_payment_claims={}, case_id="ctrl_cr_silent_no_res", commits=[],
        )

    # 4. Silent out-of-commit key mutation when reservation is absent, and release_credit inside outbox_mark when reservation is present.
    kr_pre = {"usage": 0, "byok_usage": 0, "reserved": 0, "day_usage": 0, "week_usage": 0, "month_usage": 0, "day_start": None, "week_start": None, "month_start": None}
    key_db = SimpleNamespace(
        reservations={},
        gateway_authorizations={"a1": {"workspace_id": "w1", "key_hash": "k1"}},
        typed={KEY_LIMIT_TABLE: {("k1", 0): {**kr_pre, "usage": 75}}},
    )
    with pytest.raises(AssertionError, match="key shard changed without commit"):
        async_v1_answers._extract_reservation(
            key_db, "r1", now=async_v1.NOW, auth_id="a1", pre_key_windows={0: dict(kr_pre)}, commits=[],
        )
    with pytest.raises(AssertionError, match="unexpected owner called release_credit"):
        async_v1_answers._verify_credit_updated_at(
            SimpleNamespace(
                reservations={"r1": {"workspace_id": "w1", "credit_shard": 0}},
                typed={CREDIT_BALANCE_TABLE: {("w1", 0): dict(cr_post)}, "tr_trust_event": {}},
            ),
            res_id="r1", auth_id="a1", pre_credit_rows={0: dict(cr_pre)}, pre_payment_claims={},
            case_id="ctrl_rc_wrong_owner", commits=[replace(rc_commit, owner="outbox_mark")],
        )
    # 5. Deleting target usage_shard on an owned commit is rejected even when reservation is present.
    del_key_db = SimpleNamespace(
        reservations={"r1": {"reservation_id": "r1", "workspace_id": "w1", "key_hash": "k1", "credit_shard": 0, "key_shard": 0, "settled": True}},
        typed={KEY_LIMIT_TABLE: {}, CREDIT_BALANCE_TABLE: {}},
    )
    with pytest.raises(AssertionError, match="unexpected insert or delete of target key shard"):
        async_v1_answers._extract_reservation(
            del_key_db, "r1", now=async_v1.NOW, pre_res_settled=False, pre_key_windows={0: dict(kr_pre)},
            expect_key_booking=True,
            commits=[async_v1_answers._ObservedCommit(seq=1, owner="typed_finalize", key_pre={("k1", 0): dict(kr_pre)}, key_post={})],
        )
    # 6. Both auth and res deleted still refuses a credit write staged inside outbox_mark.
    case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", mode="sync", tag="ctrl:no_auth_no_res")
    rt, stg = case.handler_runtime(), case.handler_settings()
    st_b, db_b, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    with async_v1_answers._swap_store(st_b):
        r_acc, e_acc = async_v1_answers._setup_invoke(case.wire_bytes(), runtime=rt, settings=stg)
    assert e_acc is None and r_acc is not None
    del db_b.reservations[async_v1.RESERVATION_ID]
    del db_b.gateway_authorizations[async_v1.AUTH_ID]
    db_b.settle_outbox[(async_v1.AUTH_ID, "settle")]["workspace_id"] = None
    orig_try = FakeSpannerDatabase._try_commit
    fired = [False]

    def _inj_no_id(self: Any, txn: Any) -> bool:
        if self is db_b and txn.owner == "outbox_mark" and not fired[0]:
            fired[0] = True
            cur = dict(self.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)])
            cur["total_usage"] += 75
            txn.pending_writes.append(("update_typed", CREDIT_BALANCE_TABLE, (async_v1.WORKSPACE_ID, 0), cur))
        return orig_try(self, txn)

    with monkeypatch.context() as mp:
        mp.setattr(FakeSpannerDatabase, "_try_commit", _inj_no_id)
        with pytest.raises(AssertionError, match="without target workspace"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_no_auth_no_res", group="fault", raw=case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st_b, db=db_b,
            )


def test_owned_commit_validates_every_written_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 27 step 2: every counter, key, workspace, and trust row identity in an owned commit is validated."""
    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router import storage_gcp_counter_dml, storage_gcp_federated_settlement
    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE

    fid = "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback"
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    floors = spend_windows.window_floors(now_dt)
    orig_release_key = storage_gcp_counter_dml.release_key
    orig_insert_ent = storage_gcp_counter_dml.insert_entity_dml_at

    # 1. Reviewer control: real release_key against the second key inside J:490's target finalization
    # (hooked after the target's release_key so credit-before-key lock order stays valid).
    injected_key = [False]

    def _extra_second_key(
        transaction: Any, pt: Any, key_hash: str, hold: int, actual: int, **kwargs: Any,
    ) -> int:
        res = orig_release_key(transaction, pt, key_hash, hold, actual, **kwargs)
        if key_hash == async_v1.KEY_ID and not injected_key[0]:
            other_keys = sorted(
                kh for (kh, shard) in transaction.db.typed.get(KEY_LIMIT_TABLE, {})
                if kh != async_v1.KEY_ID and shard == 0
            )
            assert other_keys, "fixture should contain a second key"
            injected_key[0] = True
            orig_release_key(
                transaction, pt, other_keys[0], 0, 75, book_to_byok=False, window_floors=floors,
            )
        return res

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_counter_dml, "release_key", _extra_second_key)
        with pytest.raises(AssertionError, match="owned commit wrote unexpected key"):
            async_v1_answers.record_storage_fault(fid)
    assert injected_key[0] is True

    # 2. Reviewer control: real federated settlement _book_usage against another workspace (recreated and existing).
    other_ws = "ws-other-federated-v1"
    for seed_other in (False, True):
        def _extra_federated_ws(
            transaction: Any, pt: Any, kind: str, eid: str, body_json: str, now: Any,
            _seed: bool = seed_other,
        ) -> None:
            orig_insert_ent(transaction, pt, kind, eid, body_json, now)
            if kind == "generation":
                if _seed:
                    transaction.db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(other_ws, 0)] = {
                        "workspace_id": other_ws, "shard": 0, "total_credits": 0,
                        "total_usage": 0, "reserved": 0, "in_debt": False, "updated_at": None,
                    }
                storage_gcp_federated_settlement._book_usage(transaction, pt, other_ws, 75, now)

        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp_counter_dml, "insert_entity_dml_at", _extra_federated_ws)
            with pytest.raises(AssertionError, match="owned commit wrote unexpected credit workspace"):
                async_v1_answers.record_storage_fault(fid)

    # 3. Sibling identities: other workspace entity, other workspace trust event (payment/abuse), wrong gbw prefix/suffix.
    case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:id_scope")
    gen_id = async_v1.generation_id_for_authorization(async_v1.AUTH_ID)
    for label, extra_op, match_re in (
        ("other_ws_ent", ("insert_entity_dml", "workspace", other_ws, "{}", now_dt), "unexpected workspace"),
        ("other_trust_pay", ("insert_typed_dml", "tr_trust_event", (other_ws, "ev-pay"), {"kind": "payment"}), "unexpected trust workspace"),
        ("other_trust_abuse", ("insert_typed_dml", "tr_trust_event", (other_ws, "ev-ab"), {"kind": "abuse"}), "unexpected trust workspace"),
        ("gbw_other_ws", ("insert_entity_dml", "generation_by_workspace", f"{other_ws}#2026-10-06#{gen_id}", json.dumps({"generation_id": gen_id}), now_dt), "unexpected legacy generation index"),
        ("gbw_suffix", ("insert_entity_dml", "generation_by_workspace", f"{async_v1.WORKSPACE_ID}#2026-10-06#{gen_id}-extra", json.dumps({"generation_id": gen_id}), now_dt), "unexpected legacy generation index"),
    ):
        rt, stg = case.handler_runtime(), case.handler_settings()
        st, db, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
        orig_try = FakeSpannerDatabase._try_commit
        fired = [False]

        def _inj(self: Any, txn: Any, _db: Any = db, _op: Any = extra_op, _f: list[bool] = fired, _orig: Any = orig_try) -> bool:
            if self is _db and txn.owner == "typed_finalize" and not _f[0]:
                _f[0] = True
                txn.pending_writes.append(_op)
            return _orig(self, txn)

        with monkeypatch.context() as mp:
            mp.setattr(FakeSpannerDatabase, "_try_commit", _inj)
            with pytest.raises(AssertionError, match=match_re):
                async_v1_answers._record_handle_call(
                    case_id=f"ctrl_id_{label}", group="fault", raw=case.wire_bytes(), kind="settle",
                    runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
                )

    # 4. Missing target key identity rejects any key write on an owned commit.
    with pytest.raises(AssertionError, match="without target key identity"):
        async_v1_answers._verify_commit_scope(
            [async_v1_answers._ObservedCommit(seq=1, owner="typed_finalize", key_hashes=frozenset({"k-any"}))],
            scope=async_v1_answers._TargetScope(auth_id="a1", res_id="r1", ws_id="w1", key_hash=None),
            case_id="ctrl_no_key_id",
        )

    # 5. Legitimate competing worker settlement on a shared workspace stays accepted, while a stray key inside it fails.
    ok_paid = async_v1_answers.record_storage_fault("finish_credit_independent_other_auth_paid_settle_during_lookup")
    assert ok_paid["status"] == 200 and ok_paid["charge"] == 75
    orig_try_paid = FakeSpannerDatabase._try_commit
    stray_fired = [False]

    def _stray_key_in_other(self: Any, txn: Any) -> bool:
        if (
            txn.owner == "typed_finalize"
            and not stray_fired[0]
            and any(op[0] == "update_gateway_authorization" and op[1] == "auth-independent-paid-v1" for op in txn.pending_writes)
        ):
            other_keys = sorted(
                kh for (kh, s) in self.typed.get(KEY_LIMIT_TABLE, {})
                if kh != async_v1.KEY_ID and s == 0
            )
            assert other_keys
            stray_fired[0] = True
            cur = dict(self.typed[KEY_LIMIT_TABLE][(other_keys[0], 0)])
            cur["usage"] += 10
            txn.pending_writes.append(("update_typed", KEY_LIMIT_TABLE, (other_keys[0], 0), cur))
        return orig_try_paid(self, txn)

    with monkeypatch.context() as mp:
        mp.setattr(FakeSpannerDatabase, "_try_commit", _stray_key_in_other)
        with pytest.raises(AssertionError, match="unrelated commit wrote unexpected key"):
            async_v1_answers.record_storage_fault("finish_credit_independent_other_auth_paid_settle_during_lookup")
    assert stray_fired[0] is True


def test_retention_clock_checks_stay_on_for_unrelated_worker_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 27 step 3: partitioning by identity keeps operation-clock validation on for recognized worker writes."""
    from dataclasses import asdict

    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router import storage_gcp_generations
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
    from trusted_router.types import UsageType

    y2k = dt.datetime(2000, 1, 1, tzinfo=dt.UTC)
    y2k_iso = "2000-01-01T00:00:00Z"
    orig_gen_insert = storage_gcp_authorize.generation_insert_statement

    # 1. Reviewer control 1: year-2000 terminal_at on the independent paid generation is refused on both J:400 and J:401.
    for fid, other_auth_id in (
        ("finish_credit_independent_other_auth_paid_settle_after_async_enqueue", "auth-independent-paid-async-v1"),
        ("finish_credit_independent_other_auth_paid_settle_during_lookup", "auth-independent-paid-v1"),
    ):
        other_gen_id = async_v1.generation_id_for_authorization(other_auth_id)
        mutated = [False]

        def _bad_ind_gen(
            pt: Any, gen: Any, *, terminal_at: Any, _gid: str = other_gen_id, _m: list[bool] = mutated,
        ) -> Any:
            if gen.id == _gid:
                _m[0] = True
                return orig_gen_insert(pt, gen, terminal_at=y2k)
            return orig_gen_insert(pt, gen, terminal_at=terminal_at)

        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp_authorize, "generation_insert_statement", _bad_ind_gen)
            with pytest.raises(AssertionError, match="terminal_at"):
                async_v1_answers.record_storage_fault(fid)
        assert mutated[0] is True

    # 2. Reviewer control 2: already-paid unrelated authorization with a pending outbox row drained after target async enqueue.
    orig_upsert_gen = storage_gcp_generations.upsert_generation_record

    def _run_unrelated_repair(*, bad_repair_ts: bool = False, bad_done_ts: bool = False) -> dict[str, Any]:
        target_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", mode="async",
            tag="ctrl:unrel_repair",
        )
        rt, stg = target_case.handler_runtime(), target_case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        store, db, claims = seed_open_reservation_for_case(target_case, runtime=rt, settings=stg, initial_credits=150)
        cand = handler.parse(target_case.wire_bytes()).snapshot.candidates[0]
        other_aid = "auth-unrel-repair-v1"
        other_nonce = "nonce-unrel-repair-v1"
        with async_v1_answers._swap_store(store), async_v1_answers._pinned_wall_time(async_v1.NOW):
            out_o, other_auth = store.authorize_gateway_typed(
                workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
                authorization_id=other_aid, estimate=10, has_credit_candidate=True,
                reservation_usage_type="Credits", model_id=cand.model_id, provider=cand.provider,
                requested_model_id=cand.model_id, candidate_model_ids=[cand.model_id],
                region=claims.journal_region, endpoint_id=cand.endpoint_id,
                candidate_endpoint_ids=[cand.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
                app_id="", tags=None, expires_at="2099-01-01T00:00:00Z",
                invocation_nonce=other_nonce, created_at=now_dt,
            )
            assert out_o == "accepted" and other_auth is not None and other_auth.credit_reservation_id is not None
            other_case = async_v1.build_case(
                raw_usage={"input_tokens": 10, "output_tokens": 10}, observed={}, mode="sync",
                authorization_id=other_aid, reservation_id=other_auth.credit_reservation_id,
                invocation_nonce=other_nonce, tag="ctrl:unrel_repair_other",
            )
            op = handler.parse(other_case.wire_bytes())
            oc = handler.verify(op, rt, "settle", async_v1.NOW)
            other_row = handler.intent(op, oc, handler.price(op))
            # Enqueue the pending row, settle money with generation/activity persistence disabled, then re-enable.
            outbox = SpannerSettleOutbox(db, store._param_types)
            outbox.enqueue(other_row)
            settled_other = replace(other_auth)
            settled_other.record_finalization(
                success=True, actual_microdollars=10, selected_usage_type=UsageType.CREDITS, generation=None,
            )
            orig_act_ob = store._operational_analytics_outbox
            store._operational_analytics_outbox = None
            try:
                fin = store.typed_finalize_gateway(
                    reservation_id=other_auth.credit_reservation_id, authorization_id=other_aid,
                    success=True, actual_micro=10, settled_usage_type="Credits", now=now_dt,
                    authorization=settled_other,
                    auth_body_settled=json.dumps(asdict(settled_other), sort_keys=True, default=str),
                    generation_writes=[], generation=None,
                )
            finally:
                store._operational_analytics_outbox = orig_act_ob
            assert fin["outcome"] == storage_gcp_authorize.SettleOutcome.SETTLED
        other_gid = async_v1.generation_id_for_authorization(other_aid)
        assert other_gid not in db.generation_records
        repair_ran = [False]
        orig_try = FakeSpannerDatabase._try_commit

        def _wrap_upsert(tx: Any, pt: Any, gen: Any, *, terminal_at: Any) -> Any:
            if gen.id == other_gid:
                repair_ran[0] = True
                if bad_repair_ts:
                    return orig_upsert_gen(tx, pt, gen, terminal_at=y2k)
            return orig_upsert_gen(tx, pt, gen, terminal_at=terminal_at)

        def _wrap_try(self: Any, txn: Any) -> bool:
            if self is db and bad_done_ts and txn.owner == "outbox_mark":
                for idx, wop in enumerate(txn.pending_writes):
                    if wop[0] == "update_settle_outbox" and wop[1] == (other_aid, "settle") and wop[2].get("status") == "done":
                        txn.pending_writes[idx] = (wop[0], wop[1], {**wop[2], "terminal_at": y2k_iso})
            return orig_try(self, txn)

        with (
            monkeypatch.context() as mp,
            async_v1_answers._interleave_outbox_lookup(
                after_enqueue=lambda _ob, _row, _dl: async_v1_answers._drain_complete_outbox_row(outbox, other_row),
            ),
        ):
            mp.setattr(storage_gcp_generations, "upsert_generation_record", _wrap_upsert)
            mp.setattr(FakeSpannerDatabase, "_try_commit", _wrap_try)
            rec = async_v1_answers._record_handle_call(
                case_id="ctrl_unrel_repair", group="fault", raw=target_case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=False, now=async_v1.NOW, store=store, db=db,
            )
        assert repair_ran[0] is True
        assert db.settle_outbox[(other_aid, "settle")]["status"] == "done"
        return rec

    ok_rep = _run_unrelated_repair()
    assert ok_rep["status"] == 202 and ok_rep["booked_by"] == "none"
    assert [g["id"] for g in ok_rep["independent_records"]["generations"]] == [
        async_v1.generation_id_for_authorization("auth-unrel-repair-v1"),
    ]
    with pytest.raises(AssertionError, match="terminal_at"):
        _run_unrelated_repair(bad_repair_ts=True)
    with pytest.raises(AssertionError, match="outbox terminal_at"):
        _run_unrelated_repair(bad_done_ts=True)

    # 3. Siblings: year-2000 authorization terminal_at, unrelated outbox updated_at, and unrelated legacy updated_at.
    orig_try_ref = FakeSpannerDatabase._try_commit
    mut_ref = [False]

    def _bad_other_auth_ta(self: Any, txn: Any) -> bool:
        if txn.owner == "typed_finalize" and not mut_ref[0]:
            for idx, wop in enumerate(txn.pending_writes):
                if wop[0] == "update_gateway_authorization" and wop[1] == "auth-independent-refund-v1":
                    mut_ref[0] = True
                    txn.pending_writes[idx] = (wop[0], wop[1], {**wop[2], "terminal_at": y2k})
        return orig_try_ref(self, txn)

    with monkeypatch.context() as mp:
        mp.setattr(FakeSpannerDatabase, "_try_commit", _bad_other_auth_ta)
        with pytest.raises(AssertionError, match="terminal_at"):
            async_v1_answers.record_storage_fault("finish_credit_independent_other_auth_refund_during_lookup")
    assert mut_ref[0] is True

    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    scope = async_v1_answers._TargetScope(auth_id="a1", res_id="r1", gen_id="g1")
    with pytest.raises(AssertionError, match="updated_at"):
        async_v1_answers._verify_outbox_transitions(
            [async_v1_answers._ObservedCommit(
                seq=1, owner="outbox_claim", call_actor="worker",
                outbox_written=frozenset({("a2", "settle")}),
                outbox_pre={("a2", "settle"): {"status": "pending", "updated_at": "2026-10-06T00:00:01Z"}},
                outbox_post={("a2", "settle"): {"status": "pending", "updated_at": y2k_iso}},
                outbox_iso_window=("2026-10-06T00:00:01Z", "2026-10-06T00:00:01Z"),
            )],
            auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None, case_id="ctrl_unrel_ob_ua", scope=scope,
        )
    with pytest.raises(AssertionError, match="updated_at"):
        async_v1_answers._verify_legacy_records(
            [async_v1_answers._ObservedCommit(
                seq=1, owner="typed_finalize", call_actor="worker",
                entity_keys=frozenset({("gateway_authorization", "a2")}),
                entity_post={("gateway_authorization", "a2"): (2, y2k, '{"id":"a2","settled":true}')},
                op_kind="typed", op_now=t0,
            )],
            db=SimpleNamespace(rows={}), auth_id="a1", res_id="r1", ws_id="w1", key_hash="k1",
            pre_legacy={}, pre_gateway_request_id=None, commit_before=t0, commit_after=t0,
            case_id="ctrl_unrel_leg_ua", scope=scope,
        )


def test_independent_app_markup_payout_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 27 step 4: proven non-target settlement payouts are recognized and validated; target payouts stay refused."""
    from tests import test_settle_outbox_apply as apply_tests
    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    # 1. Corpus fault witnesses: zero markup and 500 basis points markup (both deterministic and accepted).
    for fid, bps, exp_markup in (
        ("finish_credit_independent_other_auth_app_markup_zero_during_lookup", 0, 0),
        ("finish_credit_independent_other_auth_app_markup_500bps_during_lookup", 500, 38_095),
    ):
        rec = async_v1_answers.record_storage_fault(fid)
        assert rec["status"] == 200 and rec["charge"] == 75 and rec["booked_by"] == "request"
        assert rec["reservation"]["credit_total_usage"] == 800_075
        assert rec["reservation"]["credit_reserved"] == 0
        other_gid = async_v1.generation_id_for_authorization(f"auth-independent-app-markup-{bps}bps-v1")
        assert [g["id"] for g in rec["independent_records"]["generations"]] == [other_gid]
        assert rec["independent_records"]["generations"][0]["app_markup_microdollars"] == exp_markup
        assert async_v1_answers._serialize_record(rec) == async_v1_answers._serialize_record(
            async_v1_answers.record_storage_fault(fid),
        )

    # 2. Reviewer control using test_settle_outbox_apply helpers (0 bps, 500 bps, and 500 bps onto existing earnings balance).
    for bps, pre_earned, exp_earned in ((0, 0, 0), (500, 0, 26_666), (500, 1_000, 27_666)):
        target_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync",
            tag=f"ctrl:app_markup_{bps}_{pre_earned}",
        )
        rt, stg = target_case.handler_runtime(), target_case.handler_settings()
        store, db, claims = seed_open_reservation_for_case(
            target_case, runtime=rt, settings=stg, initial_credits=apply_tests.TOTAL_CREDIT,
        )
        if pre_earned:
            db.typed.setdefault("tr_earnings_balance", {})[("owner-app-markup", 0)] = {
                "user_id": "owner-app-markup", "shard": 0,
                "total_earned": pre_earned, "total_transferred": 50, "updated_at": None,
            }
        with async_v1_answers._swap_store(store), async_v1_answers._pinned_wall_time(async_v1.NOW):
            other_auth = apply_tests._typed_app_authorization(
                store, workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id, markup_basis_points=bps,
            )
            other_row = apply_tests._row(other_auth, cost=800_000)
            outbox = SpannerSettleOutbox(db, store._param_types)
            outbox.enqueue(other_row)
        def _drain_app(_ob: Any = outbox, _r: Any = other_row) -> None:
            async_v1_answers._drain_complete_outbox_row(_ob, _r)

        with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_drain_app):
            rec = async_v1_answers._record_handle_call(
                case_id=f"ctrl_app_markup_{bps}", group="fault", raw=target_case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=store, db=db,
            )
        assert rec["status"] == 200 and rec["charge"] == 75 and rec["booked_by"] == "request"
        assert db.gateway_authorizations[other_auth.id]["settled"] is True
        assert db.settle_outbox[(other_auth.id, "settle")]["status"] == "done"
        assert store.earnings_summary("owner-app-markup")["total_earned"] == exp_earned

    # 3. Malformed payout writes on an unrelated settlement are rejected.
    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    y2k = dt.datetime(2000, 1, 1, tzinfo=dt.UTC)
    other_aid = "auth-other-payout"
    scope = async_v1_answers._TargetScope(
        auth_id="auth-target", res_id="res-target", ws_id="ws-1", key_hash="key-1",
        other_gen_ids=frozenset({async_v1.generation_id_for_authorization(other_aid)}),
    )

    def _base_payout_commit(
        *,
        owner: str = "typed_finalize",
        kind: str = "app_markup_payout",
        mid: str | None = None,
        m_aid: str = other_aid,
        user_id: str = "owner-1",
        amount: int = 26_666,
        cost: int = 800_000,
        bps: int = 500,
        cm_id: str = "app-1",
        created_at: dt.datetime = t0,
        earn_shard: int = 0,
        earn_delta: int = 26_666,
        pre_earned: int = 0,
        post_transferred: int = 0,
        earn_ua: dt.datetime = t0,
        include_movement: bool = True,
        include_earnings: bool = True,
        extra_auth: dict[str, Any] | None = None,
        payout_ops: tuple[tuple[str, str, Any], ...] | None = None,
    ) -> async_v1_answers._ObservedCommit:
        actual_mid = mid if mid is not None else f"{kind}:{m_aid}"
        mpk = (f"user:{user_id}", actual_mid)
        epk = (user_id, earn_shard)
        auth_doc: dict[str, Any] = {
            "id": other_aid, "workspace_id": "ws-1", "key_hash": "key-1",
            "settled": True, "finalized_cost_microdollars": cost,
            "app_id": "app-1", "app_owner_user_id": "owner-1", "app_markup_basis_points": bps,
            **(dict(extra_auth) if extra_auth is not None else {}),
        }
        other_writes: list[tuple[Any, ...]] = []
        mov_post: dict[tuple[str, str], dict[str, Any]] = {}
        earn_pre: dict[tuple[str, int], dict[str, Any]] = {}
        earn_post: dict[tuple[str, int], dict[str, Any]] = {}
        earn_ua_map: dict[tuple[str, int], tuple[Any, ...]] = {}
        ops: list[tuple[str, str, Any]] = []
        if include_movement:
            other_writes.append(("tr_credit_movement", mpk))
            ops.append(("insert_typed_dml", "tr_credit_movement", mpk))
            mov_post[mpk] = {
                "account_id": mpk[0], "movement_id": mpk[1], "kind": kind,
                "amount_microdollars": amount, "counterparty_account_id": "ws-1",
                "custom_model_id": cm_id, "authorization_id": m_aid, "created_at": created_at,
            }
        if include_earnings:
            other_writes.append(("tr_earnings_balance", epk))
            ops.append(("update_typed" if pre_earned else "insert_typed_dml", "tr_earnings_balance", epk))
            if pre_earned:
                earn_pre[epk] = {"user_id": user_id, "shard": earn_shard, "total_earned": pre_earned, "total_transferred": 0, "updated_at": None}
            earn_post[epk] = {"user_id": user_id, "shard": earn_shard, "total_earned": pre_earned + earn_delta, "total_transferred": post_transferred, "updated_at": earn_ua}
            earn_ua_map[epk] = (earn_ua,)
        return async_v1_answers._ObservedCommit(
            seq=1, owner=owner, call_actor="worker",
            auth_written=frozenset({other_aid}),
            auth_post={other_aid: {"authorization_id": other_aid, "workspace_id": "ws-1", "key_hash": "key-1", "payload": json.dumps(auth_doc)}},
            transitions=(async_v1_answers._SettlementTransition(other_aid, "res-other"),),
            other_writes=tuple(other_writes),
            payout_ops=tuple(ops) if payout_ops is None else payout_ops,
            movement_post=mov_post,
            earnings_pre=earn_pre, earnings_post=earn_post, earnings_updated_at_written=earn_ua_map,
            op_kind="typed" if owner == "typed_finalize" else "reap", op_now=t0,
        )

    # Valid app, custom-model, and custom-model-markup payouts pass (and reap_finalize app markup passes).
    async_v1_answers._verify_commit_scope([_base_payout_commit()], scope=scope, case_id="ok_app", commit_before=t0, commit_after=t0)
    async_v1_answers._verify_commit_scope(
        [_base_payout_commit(owner="reap_finalize", extra_auth={"finalization_outcome": "reaped_snapshot"})],
        scope=scope, case_id="ok_reap_app", commit_before=t0, commit_after=t0,
    )
    async_v1_answers._verify_commit_scope(
        [replace(
            _base_payout_commit(kind="custom_model_payout", cm_id="m-user", amount=100, earn_delta=100, bps=0, extra_auth={"user_provided_model_id": "m-user", "user_model_owner_user_id": "owner-1"}),
            frozen_payout_input=async_v1_answers._FrozenPayoutInput(authorization_id=other_aid, intent_kind="settle", actual_cost_micro=800_000, user_model=(100, "owner-1", "m-user")),
        )],
        scope=scope, case_id="ok_um", commit_before=t0, commit_after=t0,
    )
    async_v1_answers._verify_commit_scope(
        [replace(
            _base_payout_commit(kind="custom_model_markup_payout", cm_id="m-wrap", amount=100, earn_delta=100, bps=0, extra_auth={"custom_model_id": "m-wrap", "custom_model_owner_user_id": "owner-1", "custom_model_markup_basis_points": 500}),
            frozen_payout_input=async_v1_answers._FrozenPayoutInput(authorization_id=other_aid, intent_kind="settle", actual_cost_micro=800_000, custom_model_markup=(143, 100, "owner-1", "m-wrap")),
        )],
        scope=scope, case_id="ok_cmm", commit_before=t0, commit_after=t0,
    )

    for label, bad_commit, pat in (
        ("wrong_owner", _base_payout_commit(owner="outbox_mark"), "uncaptured table"),
        ("reap_custom", _base_payout_commit(owner="reap_finalize", kind="custom_model_payout", cm_id="m-1", amount=10, earn_delta=10), "unsupported payout kind"),
        ("no_movement", _base_payout_commit(include_movement=False), "do not match payout movements"),
        ("no_earnings", _base_payout_commit(include_earnings=False), "do not match payout movements"),
        ("target_auth", _base_payout_commit(m_aid="auth-target"), "not settled in commit"),
        ("wrong_mid", _base_payout_commit(mid="app_markup_payout:other"), "movement_id mismatch"),
        ("wrong_amt", _base_payout_commit(amount=26_667, earn_delta=26_667), "amount mismatch"),
        ("delta_mismatch", _base_payout_commit(earn_delta=26_667), "delta mismatch"),
        ("wrong_owner_uid", _base_payout_commit(user_id="attacker"), "app owner mismatch"),
        ("transferred", _base_payout_commit(post_transferred=1), "total_transferred changed"),
        ("bad_shard", _base_payout_commit(earn_shard=1), "do not match payout movements"),
        ("y2k_created", _base_payout_commit(created_at=y2k), "created_at"),
        ("y2k_updated", _base_payout_commit(earn_ua=y2k), "updated_at"),
        ("delete_mov", _base_payout_commit(payout_ops=(("delete_typed", "tr_credit_movement", ("user:owner-1", f"app_markup_payout:{other_aid}")),)), "unsupported credit movement write operation"),
        ("delete_earn", _base_payout_commit(payout_ops=(("delete_typed", "tr_earnings_balance", ("owner-1", 0)),)), "unsupported earnings balance write operation"),
        ("extra_table", replace(_base_payout_commit(), other_writes=(*_base_payout_commit().other_writes, ("tr_stage_d_policy_watermark", "us"))), "uncaptured table"),
    ):
        with pytest.raises(AssertionError, match=pat):
            async_v1_answers._verify_commit_scope(
                [bad_commit], scope=scope, case_id=f"bad_{label}", commit_before=t0, commit_after=t0,
            )

    # 4. Target's own commit still rejects valid-looking payout rows for another authorization.
    orig_try = FakeSpannerDatabase._try_commit
    fired = [False]

    def _inject_payout_on_target(self: Any, txn: Any) -> bool:
        if txn.owner == "typed_finalize" and not fired[0]:
            fired[0] = True
            txn.pending_writes.append((
                "insert_typed_dml", "tr_credit_movement", ("user:owner-1", f"app_markup_payout:{async_v1.AUTH_ID}"),
                {"account_id": "user:owner-1", "movement_id": f"app_markup_payout:{async_v1.AUTH_ID}", "kind": "app_markup_payout", "amount_microdollars": 1, "counterparty_account_id": async_v1.WORKSPACE_ID, "custom_model_id": "app-1", "authorization_id": async_v1.AUTH_ID, "created_at": t0},
            ))
        return orig_try(self, txn)

    t_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:target_payout")
    rt_t, stg_t = t_case.handler_runtime(), t_case.handler_settings()
    st_t, db_t, _ = seed_open_reservation_for_case(t_case, runtime=rt_t, settings=stg_t)
    with monkeypatch.context() as mp:
        mp.setattr(FakeSpannerDatabase, "_try_commit", _inject_payout_on_target)
        with pytest.raises(AssertionError, match="owned commit wrote uncaptured table"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_target_payout", group="fault", raw=t_case.wire_bytes(), kind="settle",
                runtime=rt_t, settings=stg_t, synchronous=True, now=async_v1.NOW, store=st_t, db=db_t,
            )
    assert fired[0] is True


def test_independent_declaration_consumed_at_run_entry() -> None:
    """Round 27 step 5: all seven run-entry boundaries consume the claim before callbacks and keep it across retries."""
    from contextlib import ExitStack

    from tests.fakes.spanner import FakeAborted, make_fake_store

    def _write_note(tx: Any, note_id: str) -> None:
        tx.pending_writes.append(("insert_entity_dml", "note", note_id, "{}", None))

    def _run_case(body: Any, *, earlier_hook: Any = None, owner_resolver: Any = None) -> dict[str, bool]:
        store, db = make_fake_store(request_record_write_mode="typed")
        commits: list[Any] = []
        with ExitStack() as stack:
            if earlier_hook is not None:
                stack.enter_context(db.on_transaction_run(lambda rid, fn, tag: earlier_hook(db, rid, fn, tag)))
            if owner_resolver is not None:
                stack.enter_context(db.transaction_owners(lambda fn, tag: owner_resolver(db, fn, tag)))
            stack.enter_context(
                async_v1_answers._observe_money_bookings(target_store=store, target_db=db, commits=commits),
            )
            with async_v1_answers._independent_transaction():
                body(db)
        return {
            eid: c.independent
            for c in commits
            for ek, eid in c.entity_keys
            if ek == "note"
        }

    # 1. Ordinary intended transaction, then another.
    assert _run_case(lambda db: (
        db.run_in_transaction(lambda tx: _write_note(tx, "intended")),
        db.run_in_transaction(lambda tx: _write_note(tx, "second")),
    )) == {"intended": True, "second": False}

    # 2. Intended transaction retried after FakeAborted (nested and subsequent runs stay False).
    def _retry_body(db: Any) -> None:
        attempts = [0]

        def _tx(tx: Any) -> None:
            attempts[0] += 1
            if attempts[0] == 1:
                db.run_in_transaction(lambda inner: _write_note(inner, "nested_attempt1"))
                raise FakeAborted()
            _write_note(tx, "intended")

        db.run_in_transaction(_tx)
        db.run_in_transaction(lambda tx: _write_note(tx, "second"))

    assert _run_case(_retry_body) == {"nested_attempt1": False, "intended": True, "second": False}

    # 3. Empty transaction, then another.
    assert _run_case(lambda db: (
        db.run_in_transaction(lambda _tx: None),
        db.run_in_transaction(lambda tx: _write_note(tx, "second")),
    )) == {"second": False}

    # 4. Empty batch, then another (transaction and batch).
    def _empty_batch_then_tx(db: Any) -> None:
        with db.batch():
            pass
        db.run_in_transaction(lambda tx: _write_note(tx, "second"))

    assert _run_case(_empty_batch_then_tx) == {"second": False}

    def _empty_batch_then_batch(db: Any) -> None:
        with db.batch():
            pass
        with db.batch() as batch:
            batch.insert_or_update(table="tr_entities", columns=("kind", "id", "body"), values=[("note", "second", "{}")])

    assert _run_case(_empty_batch_then_batch) == {"second": False}

    # 5. Failed transaction caught by caller, then another (and failed batch, then another).
    def _failed_tx_body(db: Any) -> None:
        def _boom(_tx: Any) -> None:
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            db.run_in_transaction(_boom)
        db.run_in_transaction(lambda tx: _write_note(tx, "second"))

    assert _run_case(_failed_tx_body) == {"second": False}

    def _failed_batch_body(db: Any) -> None:
        with pytest.raises(RuntimeError, match="boom"):
            with db.batch():
                raise RuntimeError("boom")
        db.run_in_transaction(lambda tx: _write_note(tx, "second"))

    assert _run_case(_failed_batch_body) == {"second": False}

    # 6. Nested write started by an earlier run hook (for both run_in_transaction and batch).
    hook_fired = [False]

    def _earlier_hook(db: Any, _rid: object, _fn: Any, _tag: str | None) -> None:
        if not hook_fired[0]:
            hook_fired[0] = True
            assert async_v1_answers._is_independent_transaction() is False
            db.run_in_transaction(lambda tx: _write_note(tx, "nested_hook"))

    assert _run_case(
        lambda db: db.run_in_transaction(lambda tx: _write_note(tx, "intended")),
        earlier_hook=_earlier_hook,
    ) == {"nested_hook": False, "intended": True}

    hook_fired_b = [False]

    def _earlier_hook_batch(db: Any, _rid: object, _fn: Any, _tag: str | None) -> None:
        if not hook_fired_b[0]:
            hook_fired_b[0] = True
            assert async_v1_answers._is_independent_transaction() is False
            db.run_in_transaction(lambda tx: _write_note(tx, "nested_hook"))

    def _batch_intended(db: Any) -> None:
        with db.batch() as batch:
            batch.insert_or_update(table="tr_entities", columns=("kind", "id", "body"), values=[("note", "intended", "{}")])

    assert _run_case(_batch_intended, earlier_hook=_earlier_hook_batch) == {"nested_hook": False, "intended": True}

    # 7. Nested write started by an owner resolver.
    res_fired = [False]

    def _owner_resolver(db: Any, _fn: Any, _tag: str | None) -> None:
        if not res_fired[0]:
            res_fired[0] = True
            assert async_v1_answers._is_independent_transaction() is False
            db.run_in_transaction(lambda tx: _write_note(tx, "nested_resolver"))
        return None

    assert _run_case(
        lambda db: db.run_in_transaction(lambda tx: _write_note(tx, "intended")),
        owner_resolver=_owner_resolver,
    ) == {"nested_resolver": False, "intended": True}

    # Sibling: handler enqueue scope is also consumed at run entry before an earlier hook or owner resolver,
    # and stays bound across FakeAborted retries while an empty or failed enqueue run does not leak to a second run.
    store_e, db_e = make_fake_store(request_record_write_mode="typed")
    enq_commits: list[Any] = []
    enq_hook_fired = [False]
    enq_res_fired = [False]

    def _enq_hook(_rid: object, _fn: Any, tag: str | None) -> None:
        if tag == "tr_async_settle_enqueue" and not enq_hook_fired[0]:
            enq_hook_fired[0] = True
            assert async_v1_answers._is_enqueue_scope_active() is False
            db_e.run_in_transaction(lambda tx: _write_note(tx, "enq_hook"), transaction_tag="tr_async_settle_enqueue")

    def _enq_res(_fn: Any, tag: str | None) -> None:
        if tag == "tr_async_settle_enqueue" and not enq_res_fired[0]:
            enq_res_fired[0] = True
            db_e.run_in_transaction(lambda tx: _write_note(tx, "enq_res"), transaction_tag="tr_async_settle_enqueue")
        return None

    with (
        db_e.on_transaction_run(_enq_hook),
        db_e.transaction_owners(_enq_res),
        async_v1_answers._observe_money_bookings(target_store=store_e, target_db=db_e, commits=enq_commits),
    ):
        with async_v1_answers._ENQUEUE_SCOPE.bind(async_v1_answers._ScopedClaim()):
            tries = [0]

            def _enq_retry(tx: Any) -> None:
                tries[0] += 1
                if tries[0] == 1:
                    raise FakeAborted()
                _write_note(tx, "enq_intended")

            db_e.run_in_transaction(_enq_retry, transaction_tag="tr_async_settle_enqueue")
            db_e.run_in_transaction(lambda tx: _write_note(tx, "enq_second"), transaction_tag="tr_async_settle_enqueue")
        with async_v1_answers._ENQUEUE_SCOPE.bind(async_v1_answers._ScopedClaim()):
            db_e.run_in_transaction(lambda _tx: None, transaction_tag="tr_async_settle_enqueue")
            db_e.run_in_transaction(lambda tx: _write_note(tx, "enq_after_empty"), transaction_tag="tr_async_settle_enqueue")
    enq_owners = {eid: c.owner for c in enq_commits for ek, eid in c.entity_keys if ek == "note"}
    assert enq_owners == {
        "enq_hook": None,
        "enq_res": None,
        "enq_intended": "tr_async_settle_enqueue",
        "enq_second": None,
        "enq_after_empty": None,
    }, enq_owners


def test_nits_legacy_retry_return_contract_and_wrapper_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 27 step 6: preexisting legacy retries, strict return contracts, and wrapper-safe request attribution."""
    import contextvars
    import threading

    from trusted_router import storage_gcp, storage_gcp_settle_outbox
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
    from trusted_router.storage_models import TypedFinalizeResult

    # Nit 1: repeating J:490 against its already-settled fake database keeps legacy_records and reacts to cost edits.
    leg_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:leg_retry")
    rt_l, stg_l = leg_case.handler_runtime(), leg_case.handler_settings()
    st_l, db_l, _ = seed_open_reservation_for_case(
        leg_case, runtime=rt_l, settings=stg_l,
        before_authorize=lambda s, _d, _w: setattr(s, "request_record_write_mode", "legacy"),
    )
    st_l.request_record_write_mode = "typed"
    first_leg = async_v1_answers._record_handle_call(
        case_id="ctrl_leg_first", group="fault", raw=leg_case.wire_bytes(), kind="settle",
        runtime=rt_l, settings=stg_l, synchronous=True, now=async_v1.NOW, store=st_l, db=db_l,
    )
    assert first_leg["status"] == 200 and first_leg["booked_by"] == "request" and first_leg["handoff"] == "sync"
    retry_leg = async_v1_answers._record_handle_call(
        case_id="ctrl_leg_retry", group="fault", raw=leg_case.wire_bytes(), kind="settle",
        runtime=rt_l, settings=stg_l, synchronous=True, now=async_v1.NOW, store=st_l, db=db_l,
    )
    assert retry_leg["status"] == 200 and retry_leg["charge"] == 75 and retry_leg["booked_by"] == "preexisting"
    assert retry_leg["handoff"] == "sync"
    assert set(retry_leg["legacy_records"]) == {"authorization", "generation", "generation_by_workspace"}
    assert retry_leg["legacy_records"]["generation"]["body"]["total_cost_microdollars"] == 75
    gen_id = async_v1.generation_id_for_authorization(async_v1.AUTH_ID)
    old_row = db_l.rows[("generation", gen_id)]
    mut_doc = json.loads(old_row.body)
    mut_doc["total_cost_microdollars"] = 1
    db_l.rows[("generation", gen_id)] = replace(old_row, body=json.dumps(mut_doc, sort_keys=True, separators=(",", ":")))
    retry_mut = async_v1_answers._record_handle_call(
        case_id="ctrl_leg_retry", group="fault", raw=leg_case.wire_bytes(), kind="settle",
        runtime=rt_l, settings=stg_l, synchronous=True, now=async_v1.NOW, store=st_l, db=db_l,
    )
    assert retry_mut["legacy_records"]["generation"]["body"]["total_cost_microdollars"] == 1
    assert async_v1_answers._serialize_record(retry_mut) != async_v1_answers._serialize_record(retry_leg)

    # Nit 2a: malformed successful leased finalize returns (None auth, wrong tuple length, finalized=False) are refused.
    orig_leased = storage_gcp.SpannerStore.typed_finalize_leased_result
    for bad_ret, pat in (
        (lambda r: (r[0], None), "missing or invalid authorization"),
        (lambda r: (r[0],), "malformed leased finalize return"),
        (lambda r: [r[0], r[1]], "malformed leased finalize return"),
        (lambda r: (TypedFinalizeResult(finalized=False, activity_indexed=True, request_record_typed=True), r[1]), "malformed leased finalize result"),
    ):
        def _mut_leased(self: Any, *args: Any, _mk: Any = bad_ret, **kwargs: Any) -> Any:
            return _mk(orig_leased(self, *args, **kwargs))

        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", _mut_leased)
            with pytest.raises(AssertionError, match=pat):
                async_v1_answers.record_storage_fault("finish_leased_paid_settle_finalizes")

    # Nit 2b: outbox.mark returning "pending" after a "done" write (or wrong non-None/non-bool return) is refused.
    orig_mark = SpannerSettleOutbox.mark

    def _mark_wrong_status(self: Any, *args: Any, **kwargs: Any) -> Any:
        assert orig_mark(self, *args, **kwargs) == "done"
        return "pending"

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "mark", _mark_wrong_status)
        with pytest.raises(AssertionError, match="outbox_mark return disagreed"):
            async_v1_answers.record_storage_fault("finish_activity_repair_succeeds_resolves_pending")

    def _mark_noop_false(self: Any, *args: Any, **kwargs: Any) -> Any:
        assert orig_mark(self, *args, **kwargs) is None
        return False

    ob_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag="ctrl:ob_ret")
    rt_o, stg_o = ob_case.handler_runtime(), ob_case.handler_settings()
    st_o, db_o, _ = seed_open_reservation_for_case(ob_case, runtime=rt_o, settings=stg_o)
    outbox_o = SpannerSettleOutbox(db_o, st_o._param_types)
    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "mark", _mark_noop_false)
        with pytest.raises(AssertionError, match="outbox_mark return disagreed"):
            with async_v1_answers._observe_money_bookings(target_store=st_o, target_db=db_o):
                outbox_o.mark(async_v1.AUTH_ID, "settle", done=True, lease_owner=None)

    orig_claim = SpannerSettleOutbox._claim_one
    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "_claim_one", lambda self, *a, **kw: (orig_claim(self, *a, **kw), "yes")[1])
        with pytest.raises(AssertionError, match="outbox_claim return disagreed"):
            with async_v1_answers._observe_money_bookings(target_store=st_o, target_db=db_o):
                outbox_o._claim_one(
                    SimpleNamespace(authorization_id=async_v1.AUTH_ID, intent_kind="settle"),  # type: ignore[arg-type]
                    owner="w", lease_until="2099-01-01T00:00:00Z",
                )

    orig_md = storage_gcp_settle_outbox._mark_done_tx
    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_settle_outbox, "_mark_done_tx", lambda *a, **kw: (orig_md(*a, **kw), 0)[1])
        with pytest.raises(AssertionError, match="disagreed with staged done write"):
            with async_v1_answers._observe_money_bookings(target_store=st_o, target_db=db_o):
                outbox_o.mark(async_v1.AUTH_ID, "settle", done=True, lease_owner=None)

    # Nit 2c: malformed typed_finalize_atomic return is refused.
    for bad_outcome in (None, {}, {"outcome": None}, {"outcome": "bogus"}):
        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp_authorize, "typed_finalize_atomic", lambda *_a, _r=bad_outcome, **_kw: _r)
            with pytest.raises(AssertionError, match="malformed outcome"):
                with async_v1_answers._observe_money_bookings(target_store=st_o, target_db=db_o):
                    storage_gcp_authorize.typed_finalize_atomic(db_o, None, authorization_id="a", reservation_id="r")  # type: ignore[call-arg]

    # Nit 3: transparent delegating wrappers around _record_handle_call or handler.handle (even without wraps)
    # preserve request attribution, while copied-context threads and Context().run do not inherit it.
    orig_rec = async_v1_answers._record_handle_call
    orig_handle = handler.handle
    wrapped_calls = [0]

    def _delegate_rec(*args: Any, **kwargs: Any) -> dict[str, Any]:
        wrapped_calls[0] += 1
        return orig_rec(*args, **kwargs)

    def _delegate_handle(*args: Any, **kwargs: Any) -> Any:
        return orig_handle(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(async_v1_answers, "_record_handle_call", _delegate_rec)
        mp.setattr(handler, "handle", _delegate_handle)
        rec_typed = async_v1_answers.record_storage_fault("finish_sync_settle_legacy_entity_authorization_typed_zero_fallback")
        rec_leased = async_v1_answers.record_storage_fault("finish_leased_paid_settle_finalizes")
    assert wrapped_calls[0] == 2
    assert rec_typed["status"] == 200 and rec_typed["booked_by"] == "request"
    assert rec_leased["status"] == 200 and rec_leased["booked_by"] == "request"

    with async_v1_answers._request_handler_scope():
        assert async_v1_answers._REQUEST_HANDLER.get() is True
        assert contextvars.Context().run(async_v1_answers._REQUEST_HANDLER.get) is False
        child_seen: list[bool] = []
        ctx_copy = contextvars.copy_context()
        t = threading.Thread(target=lambda: child_seen.append(ctx_copy.run(async_v1_answers._REQUEST_HANDLER.get)))
        t.start()
        t.join(timeout=HANG)
        assert child_seen == [False]


def test_separate_request_accounting_transaction_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 28 step 1: unrecognized separate transactions cannot escape via non-target identities or dropped provenance."""
    import contextvars
    import functools
    import threading

    from tests.fakes.spanner import make_fake_store
    from trusted_router import storage_gcp_counter_dml, storage_gcp_federated_settlement
    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE

    fid = "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback"
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    floors = spend_windows.window_floors(now_dt)
    orig_finish = handler.finish
    other_ws = "ws-other-separate-r28"

    def _run_extra_after_finish(mode: str, *, seed_other_ws: bool = False) -> None:
        fired = [False]

        def _do_accounting(st: Any, db: Any) -> None:
            if seed_other_ws:
                db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(other_ws, 0)] = {
                    "workspace_id": other_ws, "shard": 0, "total_credits": 0,
                    "total_usage": 0, "reserved": 0, "in_debt": False, "updated_at": None,
                }
            other_keys = sorted(
                kh for (kh, shard) in db.typed.get(KEY_LIMIT_TABLE, {})
                if kh != async_v1.KEY_ID and shard == 0
            )
            assert other_keys, "fixture should contain a second key"

            def _tx(tx: Any) -> None:
                if mode in ("both", "ws_only", "empty_ctx", "thread", "worker_actor"):
                    storage_gcp_federated_settlement._book_usage(tx, st._param_types, other_ws, 75, now_dt)
                if mode in ("both", "key_only", "empty_ctx", "thread", "worker_actor"):
                    storage_gcp_counter_dml.release_key(
                        tx, st._param_types, other_keys[0], 0, 75, book_to_byok=False, window_floors=floors,
                    )

            if mode == "empty_ctx":
                contextvars.Context().run(lambda: db.run_in_transaction(_tx))
            elif mode == "thread":
                err: list[BaseException] = []

                def _runner() -> None:
                    try:
                        db.run_in_transaction(_tx)
                    except BaseException as exc:  # noqa: BLE001
                        err.append(exc)

                t = threading.Thread(target=_runner)
                t.start()
                t.join(timeout=HANG)
                assert not err, err[0]
            elif mode == "worker_actor":
                with async_v1_answers._booking_actor("worker"):
                    db.run_in_transaction(_tx)
            elif mode == "batch_credit":
                with db.batch() as batch:
                    batch.insert_or_update(
                        table=CREDIT_BALANCE_TABLE,
                        columns=("workspace_id", "shard", "total_credits", "total_usage", "reserved"),
                        values=[(other_ws, 0, 0, 75, 0)],
                    )
            elif mode == "batch_entity":
                with db.batch() as batch:
                    batch.insert_or_update(
                        table="tr_entities",
                        columns=("kind", "id", "body"),
                        values=[("workspace", other_ws, "{}")],
                    )
            else:
                db.run_in_transaction(_tx)
            fired[0] = True

        @functools.wraps(orig_finish)
        def _wrapped_finish(*args: Any, **kwargs: Any) -> Any:
            resp = orig_finish(*args, **kwargs)
            if not fired[0]:
                st: Any = _STORE_PROXY.target
                _do_accounting(st, st._database)
            return resp

        want_pat = (
            "unrecognized request transaction wrote non-target managed rows"
            if mode in ("both", "key_only", "ws_only", "batch_credit", "batch_entity")
            else "unrecognized transaction wrote non-target managed rows"
        )
        with monkeypatch.context() as mp:
            mp.setattr(handler, "finish", _wrapped_finish)
            with pytest.raises(AssertionError, match=want_pat):
                async_v1_answers.record_storage_fault(fid)
        assert fired[0] is True

    # 1. Reviewer reproduction (both real release_key and _book_usage in one extra transaction) plus single-table cases.
    _run_extra_after_finish("both", seed_other_ws=False)
    _run_extra_after_finish("both", seed_other_ws=True)
    _run_extra_after_finish("key_only")
    _run_extra_after_finish("ws_only", seed_other_ws=False)
    _run_extra_after_finish("ws_only", seed_other_ws=True)

    # 2. Whole class: Context().run, spawned thread, worker-actor unlabeled txn, and unlabeled db.batch writes.
    for mode in ("empty_ctx", "thread", "worker_actor", "batch_credit", "batch_entity"):
        _run_extra_after_finish(mode)

    # 3. Unrecognized non-target write inside _interleave_outbox_lookup (after _clear_booking_actor) is also rejected.
    case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:r28_s1")
    rt, stg = case.handler_runtime(), case.handler_settings()
    st_i, db_i, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)

    def _undeclared_interleaved_other_ws() -> None:
        db_i.run_in_transaction(
            lambda tx: storage_gcp_federated_settlement._book_usage(tx, st_i._param_types, other_ws, 75, now_dt),
        )

    with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_undeclared_interleaved_other_ws):
        with pytest.raises(AssertionError, match="unrecognized transaction wrote non-target managed rows"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r28_s1_interleaved", group="fault", raw=case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st_i, db=db_i,
            )

    # 4. Request provenance is preserved on unrecognized commits when executed inside _request_handler_scope.
    st_p, db_p = make_fake_store(request_record_write_mode="typed")
    commits_p: list[Any] = []
    with async_v1_answers._observe_money_bookings(target_store=st_p, target_db=db_p, commits=commits_p):
        with async_v1_answers._request_handler_scope():
            db_p.run_in_transaction(lambda tx: tx.pending_writes.append(("insert_entity_dml", "workspace", "w-req", "{}", now_dt)))
            with async_v1_answers._clear_booking_actor():
                db_p.run_in_transaction(lambda tx: tx.pending_writes.append(("insert_entity_dml", "workspace", "w-clr", "{}", now_dt)))
            with async_v1_answers._booking_actor("worker"):
                db_p.run_in_transaction(lambda tx: tx.pending_writes.append(("insert_entity_dml", "workspace", "w-wrk", "{}", now_dt)))
    by_ws = {eid: (c.owner, c.call_actor, c.in_request_handler) for c in commits_p for ek, eid in c.entity_keys if ek == "workspace"}
    assert by_ws == {
        "w-req": (None, "request", True),
        "w-clr": (None, None, False),
        "w-wrk": (None, "worker", True),
    }, by_ws

    # 5. Direct _verify_commit_scope also rejects unrecognized request-attributed non-target writes across tables.
    base_scope = async_v1_answers._TargetScope(auth_id="a1", res_id="r1", ws_id="w1", key_hash="k1", gen_id="g1", benchmark_id="b1")
    for extra_kwargs in (
        {"key_hashes": frozenset({"other-k"})},
        {"credit_workspaces": frozenset({"other-w"})},
        {"trust_workspaces": frozenset({"other-w"})},
        {"auth_written": frozenset({"other-a"})},
        {"res_written": frozenset({"other-r"})},
        {"outbox_written": frozenset({("other-a", "settle")})},
        {"gen_written": frozenset({"other-g"})},
        {"activity_inserts": ({"event_id": "other-g", "payload": "{}"},)},
        {"benchmark_inserts": ({"event_id": "other-b", "payload": "{}"},)},
        {"entity_keys": frozenset({("api_key", "other-k")})},
        {"entity_keys": frozenset({("generation_by_workspace", "other-w#2026-10-06#other-g")})},
    ):
        with pytest.raises(AssertionError, match="unrecognized request transaction wrote non-target managed rows"):
            async_v1_answers._verify_commit_scope(
                [async_v1_answers._ObservedCommit(seq=1, owner=None, call_actor="request", **extra_kwargs)],
                scope=base_scope,
                case_id="ctrl_r28_s1_scope",
            )

    # 6. Target-identity unrecognized writes keep their exact error, and declared independent non-target writes stay allowed.
    st_ok, db_ok, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)

    def _declared_other_ws() -> None:
        with async_v1_answers._independent_transaction():
            db_ok.run_in_transaction(
                lambda tx: storage_gcp_federated_settlement._book_usage(tx, st_ok._param_types, other_ws, 75, now_dt),
            )

    with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_declared_other_ws):
        ok_rec = async_v1_answers._record_handle_call(
            case_id="ctrl_r28_s1_ind_ok", group="fault", raw=case.wire_bytes(), kind="settle",
            runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st_ok, db=db_ok,
        )
    assert ok_rec["status"] == 200 and ok_rec["charge"] == 75
    assert db_ok.typed[CREDIT_BALANCE_TABLE][(other_ws, 0)]["total_usage"] == 75


def test_payout_validator_enforces_exact_expected_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 28 step 2: unrelated payouts must match the exact expected set from auth, frozen input, and preexisting rows."""
    from tests import test_settle_outbox_apply as apply_tests
    from trusted_router.app_markup_billing import app_markup_payout_event_id
    from trusted_router.custom_model_markup_billing import (
        CUSTOM_MODEL_MARKUP_CHARGE_SETTLE_FIELD,
        CUSTOM_MODEL_MARKUP_ID_SETTLE_FIELD,
        CUSTOM_MODEL_MARKUP_OWNER_SETTLE_FIELD,
        CUSTOM_MODEL_MARKUP_PAYOUT_SETTLE_FIELD,
        custom_model_markup_microdollars,
        custom_model_markup_owner_share_microdollars,
        custom_model_markup_payout_event_id,
    )
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
    from trusted_router.storage_models import (
        AppMarkupPayout,
        CustomModelMarkupPayout,
        UserModelPayout,
    )

    fid_500 = "finish_credit_independent_other_auth_app_markup_500bps_during_lookup"
    orig_app_tx = storage_gcp_authorize._apply_app_markup_payout_tx
    orig_um_tx = storage_gcp_authorize._apply_user_model_payout_tx
    orig_cmm_tx = storage_gcp_authorize._apply_custom_model_markup_payout_tx

    # 1. Reviewer reproduction: retain ordinary app payout on J:400 and inject two extra real _apply_user_model_payout_tx calls.
    injected_two = [0]

    def _app_plus_two_user_models(tx: Any, pt: Any, *, authorization_id: str, payout: Any, now: Any) -> None:
        orig_app_tx(tx, pt, authorization_id=authorization_id, payout=payout, now=now)
        for extra_owner in ("synth-owner-1", "synth-owner-2"):
            orig_um_tx(
                tx, pt, authorization_id=authorization_id,
                payout=UserModelPayout(
                    owner_user_id=extra_owner,
                    model_id="tr-user-model/synth",
                    amount_microdollars=500_000,
                    payer_workspace_id=payout.payer_workspace_id,
                ),
                now=now,
            )
            injected_two[0] += 1

    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_authorize, "_apply_app_markup_payout_tx", _app_plus_two_user_models)
        with pytest.raises(AssertionError, match="user model|unexpected payout|expected payout"):
            async_v1_answers.record_storage_fault(fid_500)
    assert injected_two[0] == 2

    # 2. Extra app payout to a second owner, extra custom-model markup payout, and silently dropped app payout on J:400.
    def _app_plus_dup_owner(tx: Any, pt: Any, *, authorization_id: str, payout: Any, now: Any) -> None:
        orig_app_tx(tx, pt, authorization_id=authorization_id, payout=payout, now=now)
        orig_app_tx(
            tx, pt, authorization_id=authorization_id,
            payout=AppMarkupPayout("synth-owner-dup", payout.app_id, payout.amount_microdollars, payout.payer_workspace_id),
            now=now,
        )

    def _app_plus_extra_cmm(tx: Any, pt: Any, *, authorization_id: str, payout: Any, now: Any) -> None:
        orig_app_tx(tx, pt, authorization_id=authorization_id, payout=payout, now=now)
        orig_cmm_tx(
            tx, pt, authorization_id=authorization_id,
            payout=CustomModelMarkupPayout("synth-owner-cmm", "tr-custom-model/x", 1_000, payout.payer_workspace_id),
            now=now,
        )

    def _drop_app(*_a: Any, **_kw: Any) -> None:
        return None

    for hook_fn, pat in (
        (_app_plus_dup_owner, "app owner mismatch|expected payout"),
        (_app_plus_extra_cmm, "missing custom model markup bps|expected payout"),
        (_drop_app, "payout movements do not match expected"),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp_authorize, "_apply_app_markup_payout_tx", hook_fn)
            with pytest.raises(AssertionError, match=pat):
                async_v1_answers.record_storage_fault(fid_500)

    # 3. Preexisting app-markup movement suppresses insert via INSERT OR IGNORE and is accepted; stray earnings update fails.
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    for add_stray_earnings in (False, True):
        t_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag=f"ctrl:r28_pre_mov_{add_stray_earnings}")
        rt, stg = t_case.handler_runtime(), t_case.handler_settings()
        st, db, claims = seed_open_reservation_for_case(t_case, runtime=rt, settings=stg, initial_credits=apply_tests.TOTAL_CREDIT)
        with async_v1_answers._swap_store(st), async_v1_answers._pinned_wall_time(async_v1.NOW):
            other_auth = apply_tests._typed_app_authorization(st, workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id, markup_basis_points=500)
            other_row = apply_tests._row(other_auth, cost=800_000)
            outbox = SpannerSettleOutbox(db, st._param_types)
            outbox.enqueue(other_row)
        mid = app_markup_payout_event_id(other_auth.id)
        db.typed.setdefault("tr_credit_movement", {})[("user:owner-app-markup", mid)] = {
            "account_id": "user:owner-app-markup", "movement_id": mid, "kind": "app_markup_payout",
            "amount_microdollars": 26_666, "counterparty_account_id": async_v1.WORKSPACE_ID,
            "custom_model_id": "app-markup", "authorization_id": other_auth.id, "created_at": now_dt,
        }

        def _stray_earn(tx: Any, pt: Any, *, authorization_id: str, payout: Any, now: Any) -> None:
            orig_app_tx(tx, pt, authorization_id=authorization_id, payout=payout, now=now)
            tx.execute_update(
                "INSERT INTO tr_earnings_balance (user_id, shard, total_earned, total_transferred, updated_at) "
                "VALUES (@user_id, 0, @amount, 0, PENDING_COMMIT_TIMESTAMP())",
                params={"user_id": payout.owner_user_id, "amount": 26_666},
                param_types={"user_id": pt.STRING, "amount": pt.INT64},
            )

        def _drain_pre(_ob: Any = outbox, _r: Any = other_row) -> None:
            async_v1_answers._drain_complete_outbox_row(_ob, _r)

        with (
            monkeypatch.context() as mp,
            async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_drain_pre),
        ):
            if add_stray_earnings:
                mp.setattr(storage_gcp_authorize, "_apply_app_markup_payout_tx", _stray_earn)
                with pytest.raises(AssertionError, match="do not match payout movements"):
                    async_v1_answers._record_handle_call(
                        case_id="ctrl_r28_pre_mov_bad", group="fault", raw=t_case.wire_bytes(), kind="settle",
                        runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
                    )
            else:
                rec = async_v1_answers._record_handle_call(
                    case_id="ctrl_r28_pre_mov_ok", group="fault", raw=t_case.wire_bytes(), kind="settle",
                    runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
                )
                assert rec["status"] == 200 and st.earnings_summary("owner-app-markup")["total_earned"] == 0

    # 4. Real custom-model markup drain: exact match and preexisting movement pass; wrong amount, duplicate, or drop fail.
    for variant in ("ok", "preexisting", "wrong_amt", "dup_owner", "drop"):
        t_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag=f"ctrl:r28_cmm_{variant}")
        rt, stg = t_case.handler_runtime(), t_case.handler_settings()
        st, db, claims = seed_open_reservation_for_case(t_case, runtime=rt, settings=stg, initial_credits=apply_tests.TOTAL_CREDIT)
        with async_v1_answers._swap_store(st), async_v1_answers._pinned_wall_time(async_v1.NOW):
            other_auth = apply_tests._typed_custom_markup_authorization(st, workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id)
            markup = custom_model_markup_microdollars(800_000, other_auth.custom_model_markup_basis_points)
            payout_amt = custom_model_markup_owner_share_microdollars(markup)
            assert payout_amt == 84_000
            body = json.loads(apply_tests._settle_body(other_auth.id))
            body.update({
                CUSTOM_MODEL_MARKUP_CHARGE_SETTLE_FIELD: markup,
                CUSTOM_MODEL_MARKUP_PAYOUT_SETTLE_FIELD: payout_amt,
                CUSTOM_MODEL_MARKUP_OWNER_SETTLE_FIELD: other_auth.custom_model_owner_user_id,
                CUSTOM_MODEL_MARKUP_ID_SETTLE_FIELD: other_auth.custom_model_id,
            })
            other_row = apply_tests._row(other_auth, cost=800_000 + markup, settle_body=json.dumps(body))
            outbox = SpannerSettleOutbox(db, st._param_types)
            outbox.enqueue(other_row)
        if variant == "preexisting":
            cmid = custom_model_markup_payout_event_id(other_auth.id)
            db.typed.setdefault("tr_credit_movement", {})[(f"user:{other_auth.custom_model_owner_user_id}", cmid)] = {
                "account_id": f"user:{other_auth.custom_model_owner_user_id}", "movement_id": cmid,
                "kind": "custom_model_markup_payout", "amount_microdollars": payout_amt,
                "counterparty_account_id": async_v1.WORKSPACE_ID, "custom_model_id": other_auth.custom_model_id,
                "authorization_id": other_auth.id, "created_at": now_dt,
            }

        def _mut_cmm(tx: Any, pt: Any, *, authorization_id: str, payout: Any, now: Any, _v: str = variant) -> None:
            if _v == "drop":
                return
            if _v == "wrong_amt":
                orig_cmm_tx(
                    tx, pt, authorization_id=authorization_id,
                    payout=CustomModelMarkupPayout(payout.owner_user_id, payout.model_id, payout.amount_microdollars + 1, payout.payer_workspace_id),
                    now=now,
                )
                return
            orig_cmm_tx(tx, pt, authorization_id=authorization_id, payout=payout, now=now)
            if _v == "dup_owner":
                orig_cmm_tx(
                    tx, pt, authorization_id=authorization_id,
                    payout=CustomModelMarkupPayout("synth-cmm-2", payout.model_id, payout.amount_microdollars, payout.payer_workspace_id),
                    now=now,
                )

        def _drain_pre(_ob: Any = outbox, _r: Any = other_row) -> None:
            async_v1_answers._drain_complete_outbox_row(_ob, _r)

        with (
            monkeypatch.context() as mp,
            async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_drain_pre),
        ):
            if variant in ("ok", "preexisting"):
                rec = async_v1_answers._record_handle_call(
                    case_id=f"ctrl_r28_cmm_{variant}", group="fault", raw=t_case.wire_bytes(), kind="settle",
                    runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
                )
                assert rec["status"] == 200
                want_earned = 0 if variant == "preexisting" else 84_000
                assert st.earnings_summary(other_auth.custom_model_owner_user_id)["total_earned"] == want_earned
            else:
                mp.setattr(storage_gcp_authorize, "_apply_custom_model_markup_payout_tx", _mut_cmm)
                with pytest.raises(AssertionError):
                    async_v1_answers._record_handle_call(
                        case_id=f"ctrl_r28_cmm_{variant}", group="fault", raw=t_case.wire_bytes(), kind="settle",
                        runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
                    )

    # 5. Forged user_model_payout returned by _frozen_user_model_payout on J:401 (no frozen fields) fails.
    orig_frozen_um = settle_outbox_apply._frozen_user_model_payout

    def _forge_frozen_um(auth: Any, **kwargs: Any) -> Any:
        if getattr(auth, "id", None) == "auth-independent-app-markup-0bps-v1":
            return UserModelPayout("synth-1", "tr-user-model/synth", 1_000, async_v1.WORKSPACE_ID)
        return orig_frozen_um(auth, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(settle_outbox_apply, "_frozen_user_model_payout", _forge_frozen_um)
        with pytest.raises(AssertionError, match="missing user model owner|expected set"):
            async_v1_answers.record_storage_fault("finish_credit_independent_other_auth_app_markup_zero_during_lookup")

    # 6. Synthetic checks: missing user-model auth identity, refund with payout, non-snapshot reap with payout, forged auth_post config.
    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    other_aid = "auth-other-r28"
    scope = async_v1_answers._TargetScope(
        auth_id="auth-target", res_id="res-target", ws_id="ws-1", key_hash="key-1",
        other_gen_ids=frozenset({async_v1.generation_id_for_authorization(other_aid)}),
    )

    def _mk_commit(kind: str, owner: str, auth_doc: dict[str, Any], *, pre_auth_doc: dict[str, Any] | None = None, amount: int = 100, user_id: str = "owner-1", cm_id: str = "app-1") -> async_v1_answers._ObservedCommit:
        mid = f"{kind}:{other_aid}"
        mpk = (f"user:{user_id}", mid)
        epk = (user_id, 0)
        return async_v1_answers._ObservedCommit(
            seq=1, owner=owner, call_actor="worker",
            auth_written=frozenset({other_aid}),
            auth_pre=({other_aid: {"authorization_id": other_aid, "workspace_id": "ws-1", "key_hash": "key-1", "payload": json.dumps(pre_auth_doc)}} if pre_auth_doc is not None else {}),
            auth_post={other_aid: {"authorization_id": other_aid, "workspace_id": "ws-1", "key_hash": "key-1", "payload": json.dumps(auth_doc)}},
            transitions=(async_v1_answers._SettlementTransition(other_aid, "res-other"),),
            other_writes=(("tr_credit_movement", mpk), ("tr_earnings_balance", epk)),
            payout_ops=(("insert_typed_dml", "tr_credit_movement", mpk), ("insert_typed_dml", "tr_earnings_balance", epk)),
            movement_post={mpk: {"account_id": mpk[0], "movement_id": mpk[1], "kind": kind, "amount_microdollars": amount, "counterparty_account_id": "ws-1", "custom_model_id": cm_id, "authorization_id": other_aid, "created_at": t0}},
            earnings_post={epk: {"user_id": user_id, "shard": 0, "total_earned": amount, "total_transferred": 0, "updated_at": t0}},
            earnings_updated_at_written={epk: (t0,)},
            op_kind="typed" if owner == "typed_finalize" else "reap", op_now=t0,
        )

    base_doc = {"id": other_aid, "workspace_id": "ws-1", "key_hash": "key-1", "settled": True, "finalized_cost_microdollars": 800_000, "finalization_outcome": "settled"}
    for label, bad_c, match_re in (
        ("um_missing_auth_fields", _mk_commit("custom_model_payout", "typed_finalize", base_doc, cm_id="tr-user-model/x"), "missing user model owner"),
        ("um_missing_owner", _mk_commit("custom_model_payout", "typed_finalize", {**base_doc, "user_provided_model_id": "tr-user-model/x"}, cm_id="tr-user-model/x"), "missing user model owner"),
        ("refund_with_app_payout", _mk_commit("app_markup_payout", "typed_finalize", {**base_doc, "finalization_outcome": "refunded", "app_id": "app-1", "app_owner_user_id": "owner-1", "app_markup_basis_points": 500}, amount=26_666), "payout movements do not match expected set"),
        ("reap_refund_with_app_payout", _mk_commit("app_markup_payout", "reap_finalize", {**base_doc, "finalization_outcome": "refunded", "app_id": "app-1", "app_owner_user_id": "owner-1", "app_markup_basis_points": 500}, amount=26_666), "payout movements do not match expected set"),
        ("forged_auth_post_bps", _mk_commit("app_markup_payout", "typed_finalize", {**base_doc, "app_id": "app-1", "app_owner_user_id": "owner-1", "app_markup_basis_points": 500}, pre_auth_doc={**base_doc, "settled": False, "app_id": "app-1", "app_owner_user_id": "owner-1", "app_markup_basis_points": 0}, amount=26_666), "authorization payout config changed during settle.*app_markup_basis_points"),
        ("forged_auth_post_bps_from_omitted", _mk_commit("app_markup_payout", "typed_finalize", {**base_doc, "app_id": "app-1", "app_owner_user_id": "owner-1", "app_markup_basis_points": 500}, pre_auth_doc={**base_doc, "settled": False, "app_id": "app-1", "app_owner_user_id": "owner-1"}, amount=26_666), "authorization payout config changed during settle.*app_markup_basis_points"),
    ):
        with pytest.raises(AssertionError, match=match_re):
            async_v1_answers._verify_commit_scope([bad_c], scope=scope, case_id=f"r28_s2_{label}", commit_before=t0, commit_after=t0)


def test_user_model_worker_settlement_and_slot_release(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 28 step 3: real end-to-end user-model worker drain and slot release pass; forged or request slot writes fail."""
    import functools

    from tests import test_settle_outbox_apply as apply_tests
    from trusted_router.custom_model_billing import (
        USER_MODEL_ID_SETTLE_FIELD,
        USER_MODEL_OWNER_SETTLE_FIELD,
        USER_MODEL_PAYOUT_SETTLE_FIELD,
        user_model_payout_event_id,
    )
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
    from trusted_router.storage_models import UserModelPayout

    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    orig_um_tx = storage_gcp_authorize._apply_user_model_payout_tx

    def _setup_user_model_case(
        *, tag: str, separate_ws: bool = False, acquire_slot: bool = False,
        pre_settled: bool = False, pre_movement: bool = False,
    ) -> tuple[Any, Any, Any, Any, Any, Any, Any, SpannerSettleOutbox, str]:
        t_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag=tag)
        rt, stg = t_case.handler_runtime(), t_case.handler_settings()
        st, db, claims = seed_open_reservation_for_case(t_case, runtime=rt, settings=stg, initial_credits=apply_tests.TOTAL_CREDIT)
        if separate_ws:
            other_ws = "ws-user-model-separate-r28"
            apply_tests._seed_credit(st, other_ws)
            other_kh = apply_tests._make_key(st, other_ws).hash
        else:
            other_ws = async_v1.WORKSPACE_ID
            other_kh = claims.key_id
        with async_v1_answers._swap_store(st), async_v1_answers._pinned_wall_time(async_v1.NOW):
            other_auth = apply_tests._typed_user_model_authorization(st, workspace_id=other_ws, key_hash=other_kh)
            body = {
                "authorization_id": other_auth.id,
                "actual_input_tokens": 1_000,
                "actual_output_tokens": 2_000,
                "request_id": f"req-{other_auth.id}",
                "finish_reason": "stop",
                "status": "success",
                "elapsed_seconds": 0.2,
                "selected_model": apply_tests.USER_MODEL_ID,
                "selected_endpoint": apply_tests.USER_MODEL_ENDPOINT_ID,
                USER_MODEL_PAYOUT_SETTLE_FIELD: 5_600,
                USER_MODEL_OWNER_SETTLE_FIELD: "owner-user-model-payout",
                USER_MODEL_ID_SETTLE_FIELD: apply_tests.USER_MODEL_ID,
            }
            other_row = apply_tests._row(
                other_auth, cost=8_000,
                endpoint_id=apply_tests.USER_MODEL_ENDPOINT_ID,
                model_id=apply_tests.USER_MODEL_ID,
                settle_body=json.dumps(body),
            )
            outbox = SpannerSettleOutbox(db, st._param_types)
            outbox.enqueue(other_row)
            if acquire_slot:
                assert st.acquire_user_model_slot(apply_tests.USER_MODEL_ID, other_auth.id, limit=2, ttl_seconds=300) is True
            if pre_movement:
                mid = user_model_payout_event_id(other_auth.id)
                db.typed.setdefault("tr_credit_movement", {})[("user:owner-user-model-payout", mid)] = {
                    "account_id": "user:owner-user-model-payout", "movement_id": mid,
                    "kind": "custom_model_payout", "amount_microdollars": 5_600,
                    "counterparty_account_id": other_ws, "custom_model_id": apply_tests.USER_MODEL_ID,
                    "authorization_id": other_auth.id, "created_at": now_dt,
                }
            if pre_settled:
                assert settle_outbox_apply.apply_frozen_settle(other_row) == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
                if acquire_slot:
                    assert st.acquire_user_model_slot(apply_tests.USER_MODEL_ID, other_auth.id, limit=2, ttl_seconds=300) is True
        slot_id = f"{apply_tests.USER_MODEL_ID}#{other_auth.id}"
        return t_case, rt, stg, st, db, other_auth, other_row, outbox, slot_id

    # 1. Reviewer reproduction: shared and separate workspaces, with and without a preexisting acquired slot.
    for separate_ws in (False, True):
        for acquire_slot in (False, True):
            t_case, rt, stg, st, db, other_auth, other_row, outbox, slot_id = _setup_user_model_case(
                tag=f"ctrl:r28_s3_{separate_ws}_{acquire_slot}", separate_ws=separate_ws, acquire_slot=acquire_slot,
            )
            assert (("user_model_slot", slot_id) in db.rows) is acquire_slot
            def _drain_loop(_ob: Any = outbox, _r: Any = other_row) -> None:
                async_v1_answers._drain_complete_outbox_row(_ob, _r)

            with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_drain_loop):
                rec = async_v1_answers._record_handle_call(
                    case_id=f"ctrl_r28_s3_{separate_ws}_{acquire_slot}", group="fault",
                    raw=t_case.wire_bytes(), kind="settle", runtime=rt, settings=stg,
                    synchronous=True, now=async_v1.NOW, store=st, db=db,
                )
            assert rec["status"] == 200 and rec["charge"] == 75 and rec["booked_by"] == "request"
            assert db.settle_outbox[(other_auth.id, "settle")]["status"] == "done"
            assert st.earnings_summary("owner-user-model-payout")["total_earned"] == 5_600
            assert ("user_model_slot", slot_id) not in db.rows

    # 2. Already-settled replay and preexisting movement still pass and release the slot cleanly.
    for pre_settled, pre_movement, want_earned in ((True, False, 5_600), (False, True, 0)):
        t_case, rt, stg, st, db, other_auth, other_row, outbox, slot_id = _setup_user_model_case(
            tag=f"ctrl:r28_s3_pre_{pre_settled}_{pre_movement}", acquire_slot=True,
            pre_settled=pre_settled, pre_movement=pre_movement,
        )
        def _drain_um(_ob: Any = outbox, _r: Any = other_row) -> None:
            async_v1_answers._drain_complete_outbox_row(_ob, _r)

        with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_drain_um):
            rec = async_v1_answers._record_handle_call(
                case_id=f"ctrl_r28_s3_pre_{pre_settled}_{pre_movement}", group="fault",
                raw=t_case.wire_bytes(), kind="settle", runtime=rt, settings=stg,
                synchronous=True, now=async_v1.NOW, store=st, db=db,
            )
        assert rec["status"] == 200 and st.earnings_summary("owner-user-model-payout")["total_earned"] == want_earned
        assert ("user_model_slot", slot_id) not in db.rows

    # 3. User-model payout tampering (wrong amount, extra owner, drop) fails even on a real user-model authorization.
    for variant in ("wrong_amt", "dup_owner", "drop"):
        t_case, rt, stg, st, db, other_auth, other_row, outbox, _slot_id = _setup_user_model_case(
            tag=f"ctrl:r28_s3_pay_{variant}",
        )

        def _mut_um(tx: Any, pt: Any, *, authorization_id: str, payout: Any, now: Any, _v: str = variant) -> None:
            if _v == "drop":
                return
            if _v == "wrong_amt":
                orig_um_tx(tx, pt, authorization_id=authorization_id, payout=UserModelPayout(payout.owner_user_id, payout.model_id, payout.amount_microdollars + 1, payout.payer_workspace_id), now=now)
                return
            orig_um_tx(tx, pt, authorization_id=authorization_id, payout=payout, now=now)
            orig_um_tx(tx, pt, authorization_id=authorization_id, payout=UserModelPayout("synth-um-2", payout.model_id, payout.amount_microdollars, payout.payer_workspace_id), now=now)

        def _drain_pre(_ob: Any = outbox, _r: Any = other_row) -> None:
            async_v1_answers._drain_complete_outbox_row(_ob, _r)

        with (
            monkeypatch.context() as mp,
            async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_drain_pre),
        ):
            mp.setattr(storage_gcp_authorize, "_apply_user_model_payout_tx", _mut_um)
            with pytest.raises(AssertionError):
                async_v1_answers._record_handle_call(
                    case_id=f"ctrl_r28_s3_pay_{variant}", group="fault",
                    raw=t_case.wire_bytes(), kind="settle", runtime=rt, settings=stg,
                    synchronous=True, now=async_v1.NOW, store=st, db=db,
                )

    # 4. Negative controls: wrong slot, extra slot, upsert instead of delete, target auth, direct bypass, request context.
    orig_del = SpannerStore._delete_entities
    orig_release_safely = settle_outbox_apply._release_user_model_slot_safely
    for bad_mode in ("wrong_slot", "two_slots", "upsert_slot", "wrong_model_arg", "target_auth", "forged_auth_arg"):
        t_case, rt, stg, st, db, other_auth, other_row, outbox, slot_id = _setup_user_model_case(
            tag=f"ctrl:r28_s3_bad_{bad_mode}", acquire_slot=True,
        )

        bad_fired = [False]

        def _bad_del(self: Any, kind: str, entity_ids: list[str], _m: str = bad_mode, _sid: str = slot_id, _f: list[bool] = bad_fired) -> None:
            if kind == "user_model_slot" and _m == "wrong_slot":
                _f[0] = True
                return orig_del(self, kind, [f"{apply_tests.USER_MODEL_ID}#auth-someone-else"])
            if kind == "user_model_slot" and _m == "two_slots":
                _f[0] = True
                return orig_del(self, kind, [*entity_ids, f"{apply_tests.USER_MODEL_ID}#{async_v1.AUTH_ID}"])
            if kind == "user_model_slot" and _m == "upsert_slot":
                _f[0] = True
                with self._database.batch() as batch:
                    batch.insert_or_update(table=self.entity_table, columns=("kind", "id", "body"), values=[(kind, _sid, "{}")])
                return None
            return orig_del(self, kind, entity_ids)

        def _bad_release_safely(auth: Any, _m: str = bad_mode) -> None:
            if _m == "wrong_model_arg":
                orig_release_safely(replace(auth, user_provided_model_id="tr-user-model/other"))
                return
            if _m == "target_auth":
                orig_release_safely(replace(auth, id=async_v1.AUTH_ID))
                return
            if _m == "forged_auth_arg":
                return
            orig_release_safely(auth)

        def _post_insert_bad(_ob: Any = outbox, _r: Any = other_row, _m: str = bad_mode, _st: Any = st, _oa: Any = other_auth) -> None:
            async_v1_answers._drain_complete_outbox_row(_ob, _r)
            if _m == "forged_auth_arg":
                with async_v1_answers._booking_actor("worker"):
                    _st.release_user_model_slot(apply_tests.USER_MODEL_ID, _oa.id)

        with (
            monkeypatch.context() as mp,
            async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_post_insert_bad),
        ):
            mp.setattr(
                st.user_model_store, "_io",
                replace(st.user_model_store._io, delete_entities=lambda kind, ids, _st=st: _bad_del(_st, kind, ids)),
            )
            if bad_mode in ("wrong_model_arg", "target_auth", "forged_auth_arg"):
                mp.setattr(settle_outbox_apply, "_release_user_model_slot_safely", _bad_release_safely)
            with pytest.raises(AssertionError):
                async_v1_answers._record_handle_call(
                    case_id=f"ctrl_r28_s3_bad_{bad_mode}", group="fault",
                    raw=t_case.wire_bytes(), kind="settle", runtime=rt, settings=stg,
                    synchronous=True, now=async_v1.NOW, store=st, db=db,
                )
        if bad_mode in ("wrong_slot", "two_slots", "upsert_slot"):
            assert bad_fired[0] is True, bad_mode

    # Request context calling _release_user_model_slot_safely directly is rejected.
    t_case, rt, stg, st, db, other_auth, _other_row, _outbox, _slot_id = _setup_user_model_case(tag="ctrl:r28_s3_req")
    orig_finish = handler.finish

    @functools.wraps(orig_finish)
    def _finish_releases_slot(*args: Any, **kwargs: Any) -> Any:
        resp = orig_finish(*args, **kwargs)
        settle_outbox_apply._release_user_model_slot_safely(other_auth)
        return resp

    with monkeypatch.context() as mp:
        mp.setattr(handler, "finish", _finish_releases_slot)
        with pytest.raises(AssertionError, match="uncaptured table|user_model_slot"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r28_s3_req", group="fault",
                raw=t_case.wire_bytes(), kind="settle", runtime=rt, settings=stg,
                synchronous=True, now=async_v1.NOW, store=st, db=db,
            )


def test_foreign_reservation_retention_clock_and_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 28 step 4: retention resolves timestamp by outbox reservation_id while keeping owner and sibling guards."""
    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    expected_iso = "2026-10-06T00:00:01Z"
    prior_iso = "2026-10-05T00:00:00Z"
    y2k_iso = "2000-01-01T00:00:00Z"
    auth_a = "auth-foreign-a-r28"
    auth_b = "auth-foreign-b-r28"
    res_b = "res-foreign-b-r28"

    def _run_foreign(
        *,
        res_owner: str = auth_b,
        outbox_res_id: str | None = res_b,
        guard_owner: bool = False,
        sibling_on_a: bool = False,
        pre_res_ta: str | None = None,
        mutate_res_ta: Any = async_v1_answers._MISSING,
        via_drain: bool = False,
    ) -> tuple[dict[str, Any], Any]:
        t_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:r28_s4")
        rt, stg = t_case.handler_runtime(), t_case.handler_settings()
        st, db, _claims = seed_open_reservation_for_case(t_case, runtime=rt, settings=stg)
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        db.gateway_authorizations[auth_a] = {
            "authorization_id": auth_a, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID,
            "reservation_id": res_b, "settled": True, "finalization_outcome": "settled",
            "finalized_cost_microdollars": 0, "terminal_at": None, "created_at": now_dt,
            "payload": json.dumps({
                "id": auth_a, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID,
                "credit_reservation_id": res_b, "settled": True, "finalization_outcome": "settled",
                "finalized_cost_microdollars": 0, "model_id": "test-provider/test-model",
                "provider": "test-provider", "usage_type": "Credits", "estimated_microdollars": 0,
            }),
        }
        if res_owner != auth_a:
            db.gateway_authorizations[res_owner] = {
                "authorization_id": res_owner, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID,
                "reservation_id": res_b, "settled": True, "finalization_outcome": "settled",
                "finalized_cost_microdollars": 0, "terminal_at": None, "created_at": now_dt,
            }
        db.reservations[res_b] = {
            "reservation_id": res_b, "authorization_id": res_owner, "workspace_id": async_v1.WORKSPACE_ID,
            "key_hash": async_v1.KEY_ID, "settled": True, "actual_micro": 0,
            "credit_reserved_micro": 0, "key_reserved_micro": 0, "terminal_at": pre_res_ta,
        }
        ob_body = json.dumps({
            "authorization_id": auth_a, "actual_input_tokens": 1, "actual_output_tokens": 1,
            "request_id": f"req-{auth_a}", "finish_reason": "stop", "status": "success",
            "elapsed_seconds": 0.1, "selected_model": "test-provider/test-model",
            "selected_endpoint": "test-provider/test-model@test-provider/prepaid",
        })
        db.settle_outbox[(auth_a, "settle")] = {
            "authorization_id": auth_a, "intent_kind": "settle", "settle_origin": "typed",
            "reservation_id": outbox_res_id, "actual_cost_micro": 0, "selected_endpoint_id": "test-provider/test-model@test-provider/prepaid",
            "model_id": "test-provider/test-model", "selected_usage_type": "Credits", "settle_body": ob_body,
            "status": "pending", "attempts": 0, "last_error": None, "lease_owner": None, "leased_until": None,
            "created_at": prior_iso, "next_attempt_at": prior_iso, "updated_at": prior_iso,
            "terminal_at": None, "async_version": None, "workspace_id": async_v1.WORKSPACE_ID,
        }
        if guard_owner:
            db.settle_outbox[(res_owner, "settle")] = {
                **db.settle_outbox[(auth_a, "settle")], "authorization_id": res_owner,
            }
        if sibling_on_a:
            db.settle_outbox[(auth_a, "refund")] = {
                **db.settle_outbox[(auth_a, "settle")], "intent_kind": "refund",
            }
        outbox = SpannerSettleOutbox(db, st._param_types)
        orig_try = FakeSpannerDatabase._try_commit
        mutated = [False]

        def _wrap_try(self: Any, txn: Any) -> bool:
            if self is db and txn.owner == "outbox_mark" and mutate_res_ta is not async_v1_answers._MISSING and not mutated[0]:
                mutated[0] = True
                replaced = False
                for idx, wop in enumerate(txn.pending_writes):
                    if wop[0] == "update_reservation" and wop[1] == res_b:
                        txn.pending_writes[idx] = (wop[0], wop[1], {**wop[2], "terminal_at": mutate_res_ta})
                        replaced = True
                if not replaced:
                    txn.pending_writes.append(("update_reservation", res_b, {**db.reservations[res_b], "terminal_at": mutate_res_ta}))
            return orig_try(self, txn)

        def _resolve_foreign() -> None:
            if via_drain:
                row_obj = outbox.get(auth_a, "settle")
                assert row_obj is not None
                async_v1_answers._drain_complete_outbox_row(outbox, row_obj)
            else:
                with async_v1_answers._booking_actor("worker"):
                    assert outbox.mark(auth_a, "settle", done=True, lease_owner=None) == "done"

        with (
            monkeypatch.context() as mp,
            async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_resolve_foreign),
        ):
            mp.setattr(FakeSpannerDatabase, "_try_commit", _wrap_try)
            rec = async_v1_answers._record_handle_call(
                case_id="ctrl_r28_s4", group="fault", raw=t_case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
            )
        if mutate_res_ta is not async_v1_answers._MISSING:
            assert mutated[0] is True
        return rec, db

    # 1. Reviewer reproduction: foreign unguarded reservation gets armed with the resolving outbox's timestamp.
    rec_u, db_u = _run_foreign(guard_owner=False)
    assert rec_u["status"] == 200 and db_u.reservations[res_b]["terminal_at"] == expected_iso
    assert db_u.gateway_authorizations[auth_a]["terminal_at"] == expected_iso

    # 2. Foreign guarded (by reservation's own auth), matching reservation, and sibling clear of armed foreign reservation.
    rec_g, db_g = _run_foreign(guard_owner=True)
    assert rec_g["status"] == 200 and db_g.reservations[res_b]["terminal_at"] is None
    rec_m, db_m = _run_foreign(res_owner=auth_a, guard_owner=False)
    assert rec_m["status"] == 200 and db_m.reservations[res_b]["terminal_at"] == expected_iso
    rec_c, db_c = _run_foreign(guard_owner=False, sibling_on_a=True, pre_res_ta=prior_iso)
    assert rec_c["status"] == 200 and db_c.reservations[res_b]["terminal_at"] is None

    # 3. Full drain path (apply_frozen_settle + _resolve_row) for foreign unguarded reservation.
    rec_d, db_d = _run_foreign(guard_owner=False, via_drain=True)
    assert rec_d["status"] == 200 and db_d.reservations[res_b]["terminal_at"] == expected_iso

    # 4. Negative controls: wrong timestamp, arming while owner guarded, arming while outbox sibling guarded,
    # clearing armed foreign reservation without an outbox sibling, and arming an unreferenced reservation.
    with pytest.raises(AssertionError, match="does not match resolving sibling"):
        _run_foreign(guard_owner=False, mutate_res_ta=y2k_iso)
    with pytest.raises(AssertionError, match="terminal_at armed while sibling outstanding"):
        _run_foreign(guard_owner=True, mutate_res_ta=expected_iso)
    with pytest.raises(AssertionError, match="terminal_at armed while sibling outstanding"):
        _run_foreign(guard_owner=False, sibling_on_a=True, mutate_res_ta=expected_iso)
    with pytest.raises(AssertionError, match="preexisting terminal_at cleared without outstanding sibling"):
        _run_foreign(guard_owner=True, sibling_on_a=False, pre_res_ta=prior_iso, mutate_res_ta=None)
    with pytest.raises(AssertionError, match="terminal_at"):
        _run_foreign(outbox_res_id=None, guard_owner=False, mutate_res_ta=expected_iso)

    # 5. Target branch also resolves reservation timestamp from pre-update outbox reservation_id for standalone marks.
    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    tgt_db = SimpleNamespace(
        gateway_authorizations={"a1": {"settled": True, "terminal_at": expected_iso}},
        reservations={"r1": {"authorization_id": "a1", "settled": True, "terminal_at": expected_iso}},
        generation_records={},
    )
    async_v1_answers._verify_retention_timestamps(
        tgt_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0, case_id="r28_s4_tgt_ok",
        pre_shared_terminal_at={"authorization": None, "reservation": None},
        commits=[async_v1_answers._ObservedCommit(
            seq=1, owner="outbox_mark",
            done_outbox={("a1", "settle"): expected_iso},
            outbox_pre={("a1", "settle"): {"authorization_id": "a1", "reservation_id": "r1", "status": "pending", "terminal_at": None}},
            outbox_post={("a1", "settle"): {"authorization_id": "a1", "reservation_id": "r1", "status": "done", "terminal_at": expected_iso}},
            done_iso_window=(expected_iso, expected_iso),
            auth_changes={"a1": (None, expected_iso, True, False)},
            res_changes={"r1": (None, expected_iso, True, False)},
        )],
    )
    with pytest.raises(AssertionError, match="terminal_at"):
        async_v1_answers._verify_retention_timestamps(
            tgt_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0, case_id="r28_s4_tgt_other_res",
            pre_shared_terminal_at={"authorization": None, "reservation": None},
            commits=[async_v1_answers._ObservedCommit(
                seq=1, owner="outbox_mark",
                done_outbox={("a1", "settle"): expected_iso},
                outbox_pre={("a1", "settle"): {"authorization_id": "a1", "reservation_id": "r-different", "status": "pending", "terminal_at": None}},
                outbox_post={("a1", "settle"): {"authorization_id": "a1", "reservation_id": "r-different", "status": "done", "terminal_at": expected_iso}},
                done_iso_window=(expected_iso, expected_iso),
                auth_changes={"a1": (None, expected_iso, True, False)},
                res_changes={"r1": (None, expected_iso, True, False)},
            )],
        )


def test_scoped_claims_preserved_across_outer_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 28 step 5: outer run_in_transaction_with_retry keeps scoped claims on genuine retries without leaking."""
    from contextlib import nullcontext

    from google.api_core.exceptions import Aborted

    from tests.fakes.spanner import FakeSpannerDatabase, make_fake_store
    from trusted_router import storage_gcp_io
    from trusted_router.storage_gcp_io import run_in_transaction_with_retry

    monkeypatch.setattr(storage_gcp_io.time, "sleep", lambda _s: None)
    orig_try = FakeSpannerDatabase._try_commit

    # 1. Reviewer reproductions: J:399 (independent operator grant) and J:456 (stale-scan competing enqueue),
    # plus checkout topup sibling.
    for fid, predicate in (
        (
            "finish_credit_independent_operator_grant_during_lookup",
            lambda txn: any(op[0] in ("insert_entity_dml", "upsert") and op[-3] == "stripe_event" for op in txn.pending_writes)
            or any(op[0] == "insert_entity_dml" and op[1] == "stripe_event" for op in txn.pending_writes),
        ),
        (
            "finish_credit_independent_checkout_topup_during_lookup",
            lambda txn: any(op[0] == "insert_entity_dml" and op[1] == "stripe_event" for op in txn.pending_writes),
        ),
        (
            "finish_ordinary_reaper_outbox_guarded_after_stale_scan",
            lambda txn: txn.transaction_tag == "tr_async_settle_enqueue",
        ),
    ):
        aborted = [0]

        def _abort_once(self: Any, txn: Any, _pred: Any = predicate, _cnt: list[int] = aborted) -> bool:
            if _cnt[0] == 0 and _pred(txn):
                _cnt[0] += 1
                raise Aborted("simulated inner retry exhaustion")
            return orig_try(self, txn)

        with monkeypatch.context() as mp:
            mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_once)
            rec = async_v1_answers.record_storage_fault(fid)
        assert aborted[0] == 1, (fid, aborted)
        assert rec["status"] == 200 and rec["charge"] == 75 and rec["booked_by"] == "request"

    # 2. Sibling: handler enqueue scope (_ENQUEUE_SCOPE) also survives an outer Aborted retry.
    async_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", mode="async", tag="ctrl:r28_s5_enq")
    rt_a, stg_a = async_case.handler_runtime(), async_case.handler_settings()
    st_a, db_a, _ = seed_open_reservation_for_case(async_case, runtime=rt_a, settings=stg_a)
    enq_aborted = [0]

    def _abort_enq_once(self: Any, txn: Any) -> bool:
        if self is db_a and txn.transaction_tag == "tr_async_settle_enqueue" and enq_aborted[0] == 0:
            enq_aborted[0] += 1
            raise Aborted("simulated inner retry exhaustion on enqueue")
        return orig_try(self, txn)

    with monkeypatch.context() as mp:
        mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_enq_once)
        rec_a = async_v1_answers._record_handle_call(
            case_id="ctrl_r28_s5_enq", group="fault", raw=async_case.wire_bytes(), kind="settle",
            runtime=rt_a, settings=stg_a, synchronous=False, now=async_v1.NOW, store=st_a, db=db_a,
        )
    assert enq_aborted[0] == 1 and rec_a["status"] == 202 and rec_a["handoff"] == "outbox"

    # 3. Direct isolation controls on run_in_transaction_with_retry.
    def _write_note(tx: Any, note_id: str) -> None:
        tx.pending_writes.append(("insert_entity_dml", "note", note_id, "{}", None))

    def _run_ind(body: Any, *, on_sleep: Any = None, capture_fn: list[Any] | None = None) -> dict[str, bool]:
        store, db = make_fake_store(request_record_write_mode="typed")
        commits: list[Any] = []
        hook_ctx: Any = nullcontext()
        if capture_fn is not None:
            def _cap_hook(_rid: object, fn: Any, _tag: str | None) -> None:
                if not capture_fn and fn is not None:
                    capture_fn.append(fn)
            hook_ctx = db.on_transaction_run(_cap_hook)
        with (
            monkeypatch.context() as mp,
            hook_ctx,
            async_v1_answers._observe_money_bookings(target_store=store, target_db=db, commits=commits),
        ):
            if on_sleep is not None:
                mp.setattr(storage_gcp_io.time, "sleep", lambda _s: on_sleep(db))
            with async_v1_answers._independent_transaction():
                body(db)
        return {eid: c.independent for c in commits for ek, eid in c.entity_keys if ek == "note"}

    # Retry succeeds on attempt 2; nested attempt-1 write and subsequent run stay False.
    def _retry_ok(db: Any) -> None:
        tries = [0]

        def _abort_first(self: Any, txn: Any) -> bool:
            if self is db and tries[0] == 1 and any(op[2] == "intended" for op in txn.pending_writes):
                tries[0] += 1
                raise Aborted("outer retry")
            return orig_try(self, txn)

        def _tx(tx: Any) -> None:
            if tries[0] == 0:
                tries[0] = 1
                assert async_v1_answers._is_independent_transaction() is False
                db.run_in_transaction(lambda inner: _write_note(inner, "nested"))
                run_in_transaction_with_retry(db, lambda inner: _write_note(inner, "nested_retry"))
            _write_note(tx, "intended")

        with monkeypatch.context() as mp:
            mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_first)
            run_in_transaction_with_retry(db, _tx)
        run_in_transaction_with_retry(db, lambda tx: _write_note(tx, "second"))

    assert _run_ind(_retry_ok) == {"nested": False, "nested_retry": False, "intended": True, "second": False}

    # Stray write during backoff sleep (and replaying captured rolled_back_func during sleep or after return) stay False.
    saved_fns: list[Any] = []
    sleep_ran = [0]

    def _retry_with_sleep_replay(db: Any) -> None:
        tries = [0]

        def _abort_first(self: Any, txn: Any) -> bool:
            if self is db and tries[0] == 0 and any(op[2] == "intended" for op in txn.pending_writes):
                tries[0] += 1
                raise Aborted("outer retry")
            return orig_try(self, txn)

        with monkeypatch.context() as mp:
            mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_first)
            run_in_transaction_with_retry(db, lambda tx: _write_note(tx, "intended"))

    def _replay_during_sleep_txn(db: Any) -> None:
        sleep_ran[0] += 1
        db.run_in_transaction(lambda tx: _write_note(tx, "stray_sleep"))

    assert _run_ind(_retry_with_sleep_replay, on_sleep=_replay_during_sleep_txn, capture_fn=saved_fns) == {
        "stray_sleep": False, "intended": True,
    }
    assert sleep_ran[0] == 1 and len(saved_fns) == 1

    # Re-calling a saved rolled_back_func from an aborted attempt during sleep or after exhaustion gets False.
    saved2: list[Any] = []

    def _replay_saved_in_sleep(db: Any) -> None:
        if saved2:
            db.run_in_transaction(saved2[0])

    def _retry_saved_body(db: Any) -> None:
        tries = [0]

        def _abort_first(self: Any, txn: Any) -> bool:
            if self is db and tries[0] == 0 and any(op[2] == "attempt" for op in txn.pending_writes):
                tries[0] += 1
                raise Aborted("outer retry")
            return orig_try(self, txn)

        idx = [0]

        def _tx(tx: Any) -> None:
            idx[0] += 1
            _write_note(tx, "attempt" if idx[0] == 1 else f"attempt_{idx[0]}")

        with monkeypatch.context() as mp:
            mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_first)
            run_in_transaction_with_retry(db, _tx)

    assert _run_ind(_retry_saved_body, on_sleep=_replay_saved_in_sleep, capture_fn=saved2) == {
        "attempt_2": False, "attempt_3": True,
    }

    # Empty retry run, non-retryable failure, and exhausted Aborted never transfer the claim to a later run.
    assert _run_ind(lambda db: (
        run_in_transaction_with_retry(db, lambda _tx: None),
        run_in_transaction_with_retry(db, lambda tx: _write_note(tx, "after_empty")),
    )) == {"after_empty": False}

    def _fail_non_retryable(db: Any) -> None:
        def _boom(_tx: Any) -> None:
            raise RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            run_in_transaction_with_retry(db, _boom)
        run_in_transaction_with_retry(db, lambda tx: _write_note(tx, "after_fail"))

    assert _run_ind(_fail_non_retryable) == {"after_fail": False}

    def _exhaust_aborted(db: Any) -> None:
        def _always_abort(self: Any, txn: Any) -> bool:
            if self is db and any(op[2] == "first" for op in txn.pending_writes):
                raise Aborted("exhausted")
            return orig_try(self, txn)
        with monkeypatch.context() as mp:
            mp.setattr(FakeSpannerDatabase, "_try_commit", _always_abort)
            with pytest.raises(Aborted):
                run_in_transaction_with_retry(db, lambda tx: _write_note(tx, "first"), attempts=1)
        run_in_transaction_with_retry(db, lambda tx: _write_note(tx, "after_exhaust"))

    assert _run_ind(_exhaust_aborted) == {"after_exhaust": False}

    # Custom also_retry error also preserves the claim across genuine attempts.
    class _CustomConflict(Exception):
        pass

    def _also_retry_body(db: Any) -> None:
        tries = [0]

        def _tx(tx: Any) -> None:
            tries[0] += 1
            if tries[0] == 1:
                raise _CustomConflict()
            _write_note(tx, "custom_ok")

        run_in_transaction_with_retry(db, _tx, also_retry=(_CustomConflict,))
        run_in_transaction_with_retry(db, lambda tx: _write_note(tx, "after_custom"))

    assert _run_ind(_also_retry_body) == {"custom_ok": True, "after_custom": False}

    # Exhausted _ENQUEUE_SCOPE never transfers, and genuine outer retry through _ENQUEUE_SCOPE succeeds.
    store_e, db_e = make_fake_store(request_record_write_mode="typed")
    enq_commits: list[Any] = []
    with async_v1_answers._observe_money_bookings(target_store=store_e, target_db=db_e, commits=enq_commits):
        with async_v1_answers._ENQUEUE_SCOPE.bind(async_v1_answers._ScopedClaim()):
            def _abort_e1(self: Any, txn: Any) -> bool:
                if self is db_e and any(op[2] == "e1" for op in txn.pending_writes):
                    raise Aborted("exhausted")
                return orig_try(self, txn)
            with monkeypatch.context() as mp:
                mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_e1)
                with pytest.raises(Aborted):
                    run_in_transaction_with_retry(
                        db_e, lambda tx: _write_note(tx, "e1"), attempts=1, transaction_tag="tr_async_settle_enqueue",
                    )
            run_in_transaction_with_retry(
                db_e, lambda tx: _write_note(tx, "e_after"), transaction_tag="tr_async_settle_enqueue",
            )
    assert {eid: c.owner for c in enq_commits for ek, eid in c.entity_keys if ek == "note"} == {"e_after": None}


def test_nit1_capture_phase_blocks_prepended_hook() -> None:
    """Round 28 nit 1: reserved capture phase blocks later prepended hooks from stealing scoped claims."""
    from tests.fakes.spanner import make_fake_store

    def _write_note(tx: Any, note_id: str) -> None:
        tx.pending_writes.append(("insert_entity_dml", "note", note_id, "{}", None))

    # Nit 1: a later prepended hook registered after entering _observe_money_bookings cannot steal independent or enqueue scope.
    for use_batch in (False, True):
        store, db = make_fake_store(request_record_write_mode="typed")
        commits: list[Any] = []
        fired = [False]
        saw_ind: list[bool] = []

        def _later_prepended(_rid: object, _fn: Any, _tag: str | None, _db: Any = db, _f: list[bool] = fired, _s: list[bool] = saw_ind) -> None:
            if not _f[0]:
                _f[0] = True
                _s.append(async_v1_answers._is_independent_transaction())
                _db.run_in_transaction(lambda tx: _write_note(tx, "nested_stealer"))

        with (
            async_v1_answers._observe_money_bookings(target_store=store, target_db=db, commits=commits),
            db.on_transaction_run(_later_prepended, prepend=True),
            async_v1_answers._independent_transaction(),
        ):
            if use_batch:
                with db.batch() as batch:
                    batch.insert_or_update(table="tr_entities", columns=("kind", "id", "body"), values=[("note", "intended", "{}")])
            else:
                db.run_in_transaction(lambda tx: _write_note(tx, "intended"))
        assert saw_ind == [False]
        assert {eid: c.independent for c in commits for ek, eid in c.entity_keys if ek == "note"} == {
            "nested_stealer": False, "intended": True,
        }

    # A later phase="capture" hook also runs after the observer (FIFO), and prepend=True with phase="capture" is refused.
    store_c, db_c = make_fake_store(request_record_write_mode="typed")
    commits_c: list[Any] = []
    fired_c = [False]

    def _later_capture(_rid: object, _fn: Any, _tag: str | None) -> None:
        if not fired_c[0]:
            fired_c[0] = True
            db_c.run_in_transaction(lambda tx: _write_note(tx, "later_cap"))

    with async_v1_answers._observe_money_bookings(target_store=store_c, target_db=db_c, commits=commits_c):
        with pytest.raises(ValueError, match="capture"):
            with db_c.on_transaction_run(_later_capture, phase="capture", prepend=True):
                pass
        with db_c.on_transaction_run(_later_capture, phase="capture"), async_v1_answers._independent_transaction():
            db_c.run_in_transaction(lambda tx: _write_note(tx, "intended"))
    assert {eid: c.independent for c in commits_c for ek, eid in c.entity_keys if ek == "note"} == {
        "later_cap": False, "intended": True,
    }

    # Sibling: later prepended hook cannot steal _ENQUEUE_SCOPE either.
    store_e, db_e = make_fake_store(request_record_write_mode="typed")
    commits_e: list[Any] = []
    fired_e = [False]

    def _steal_enq(_rid: object, _fn: Any, tag: str | None) -> None:
        if tag == "tr_async_settle_enqueue" and not fired_e[0]:
            fired_e[0] = True
            db_e.run_in_transaction(lambda tx: _write_note(tx, "enq_stealer"), transaction_tag="tr_async_settle_enqueue")

    with (
        async_v1_answers._observe_money_bookings(target_store=store_e, target_db=db_e, commits=commits_e),
        db_e.on_transaction_run(_steal_enq, prepend=True),
        async_v1_answers._ENQUEUE_SCOPE.bind(async_v1_answers._ScopedClaim()),
    ):
        db_e.run_in_transaction(lambda tx: _write_note(tx, "enq_intended"), transaction_tag="tr_async_settle_enqueue")
    assert {eid: c.owner for c in commits_e for ek, eid in c.entity_keys if ek == "note"} == {
        "enq_stealer": None, "enq_intended": "tr_async_settle_enqueue",
    }


def test_nit2_transparent_wrappers_preserve_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 28 nit 2: transparent wrappers across typed, leased, and enqueue request chains preserve attribution."""
    import functools

    from trusted_router.storage_gcp import SpannerStore
    def _wrap_fn(fn: Any, *, layers: int = 1, use_wraps: bool = True) -> Any:
        cur = fn
        for _ in range(layers):
            def _make(inner: Any) -> Any:
                if use_wraps:
                    @functools.wraps(inner)
                    def _w(*args: Any, **kwargs: Any) -> Any:
                        return inner(*args, **kwargs)
                    return _w

                def _plain(*args: Any, **kwargs: Any) -> Any:
                    return inner(*args, **kwargs)
                return _plain
            cur = _make(cur)
        return cur

    typed_fid = "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback"
    leased_fid = "finish_leased_paid_settle_finalizes"
    for target_obj, attr, fid, layers, use_wraps in (
        (settle_outbox_apply, "_apply_typed", typed_fid, 1, True),
        (SpannerStore, "typed_finalize_gateway", typed_fid, 1, True),
        (settle_outbox_apply, "_apply_typed", typed_fid, 2, True),
        (SpannerStore, "typed_finalize_gateway", typed_fid, 2, True),
        (settle_outbox_apply, "_apply_typed", typed_fid, 1, False),
        (SpannerStore, "typed_finalize_gateway", typed_fid, 1, False),
        (settle_outbox_apply, "apply_frozen_settle", typed_fid, 2, True),
        (storage_gcp_authorize, "typed_finalize_atomic", typed_fid, 2, True),
        (handler, "finish", typed_fid, 2, True),
        (handler, "_handle", typed_fid, 2, True),
        (settle_outbox_apply, "_apply_leased", leased_fid, 2, True),
        (SpannerStore, "typed_finalize_leased_result", leased_fid, 2, True),
    ):
        orig = getattr(target_obj, attr)
        with monkeypatch.context() as mp:
            mp.setattr(target_obj, attr, _wrap_fn(orig, layers=layers, use_wraps=use_wraps))
            rec = async_v1_answers.record_storage_fault(fid)
        assert rec["status"] == 200 and rec["booked_by"] == "request", (attr, layers, use_wraps, rec["booked_by"])

    # Simultaneous wrapping of _apply_typed and SpannerStore.typed_finalize_gateway, plus instance-level wrapper.
    case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:r28_n2_inst")
    rt, stg = case.handler_runtime(), case.handler_settings()
    st_w, db_w, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    with monkeypatch.context() as mp:
        mp.setattr(settle_outbox_apply, "_apply_typed", _wrap_fn(settle_outbox_apply._apply_typed, layers=2))
        mp.setattr(st_w, "typed_finalize_gateway", _wrap_fn(st_w.typed_finalize_gateway, layers=2))
        rec_i = async_v1_answers._record_handle_call(
            case_id="ctrl_r28_n2_inst", group="fault", raw=case.wire_bytes(), kind="settle",
            runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st_w, db=db_w,
        )
    assert rec_i["status"] == 200 and rec_i["booked_by"] == "request"

    # Dynamic wrapper installed on _apply_typed and typed_finalize_gateway after entering _observe_money_bookings.
    st_d, db_d, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    orig_finish = handler.finish

    @functools.wraps(orig_finish)
    def _finish_dyn_wrap(*args: Any, **kwargs: Any) -> Any:
        with monkeypatch.context() as mp_in:
            mp_in.setattr(settle_outbox_apply, "_apply_typed", _wrap_fn(settle_outbox_apply._apply_typed, layers=1))
            mp_in.setattr(SpannerStore, "typed_finalize_gateway", _wrap_fn(SpannerStore.typed_finalize_gateway, layers=1))
            return orig_finish(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(handler, "finish", _finish_dyn_wrap)
        rec_d = async_v1_answers._record_handle_call(
            case_id="ctrl_r28_n2_dyn", group="fault", raw=case.wire_bytes(), kind="settle",
            runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st_d, db=db_d,
        )
    assert rec_d["status"] == 200 and rec_d["booked_by"] == "request"

    # Wrapped handler.enqueue keeps enqueue owner recognition.
    a_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", mode="async", tag="ctrl:r28_n2_enq")
    rt_e, stg_e = a_case.handler_runtime(), a_case.handler_settings()
    st_e, db_e2, _ = seed_open_reservation_for_case(a_case, runtime=rt_e, settings=stg_e)
    with monkeypatch.context() as mp:
        mp.setattr(handler, "enqueue", _wrap_fn(handler.enqueue, layers=2))
        rec_e = async_v1_answers._record_handle_call(
            case_id="ctrl_r28_n2_enq", group="fault", raw=a_case.wire_bytes(), kind="settle",
            runtime=rt_e, settings=stg_e, synchronous=False, now=async_v1.NOW, store=st_e, db=db_e2,
        )
    assert rec_e["status"] == 202 and rec_e["handoff"] == "outbox"


def test_lease_claim_and_non_deferring_ops_cannot_clear_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 29 should-fix 1: only operations that defer retention may clear already-armed referenced rows."""
    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    prior_iso = "2026-10-05T00:00:00Z"
    expected_iso = "2026-10-06T00:00:01Z"
    auth_a = "auth-claim-clr-a-r29"
    auth_b = "auth-claim-clr-b-r29"
    res_b = "res-claim-clr-b-r29"
    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)

    def _run_drain_with_clear(
        *,
        res_owner: str = auth_b,
        pre_auth_ta: str | None = None,
        clear_owner: str | None = "outbox_claim",
        clear_target: str = "res",
        action: str = "drain",
    ) -> tuple[dict[str, Any], Any]:
        t_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:r29_s1")
        rt, stg = t_case.handler_runtime(), t_case.handler_settings()
        st, db, _ = seed_open_reservation_for_case(t_case, runtime=rt, settings=stg)
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        db.gateway_authorizations[auth_a] = {
            "authorization_id": auth_a, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID,
            "reservation_id": res_b, "settled": True, "finalization_outcome": "settled",
            "finalized_cost_microdollars": 0, "terminal_at": pre_auth_ta, "created_at": now_dt,
            "payload": json.dumps({
                "id": auth_a, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID,
                "credit_reservation_id": res_b, "settled": True, "finalization_outcome": "settled",
                "finalized_cost_microdollars": 0, "model_id": "test-provider/test-model",
                "provider": "test-provider", "usage_type": "Credits", "estimated_microdollars": 0,
            }),
        }
        if res_owner != auth_a:
            db.gateway_authorizations[res_owner] = {
                "authorization_id": res_owner, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID,
                "reservation_id": res_b, "settled": True, "finalization_outcome": "settled",
                "finalized_cost_microdollars": 0, "terminal_at": None, "created_at": now_dt,
            }
        db.reservations[res_b] = {
            "reservation_id": res_b, "authorization_id": res_owner, "workspace_id": async_v1.WORKSPACE_ID,
            "key_hash": async_v1.KEY_ID, "settled": True, "actual_micro": 0,
            "credit_reserved_micro": 0, "key_reserved_micro": 0, "terminal_at": prior_iso,
        }
        ob_body = json.dumps({
            "authorization_id": auth_a, "actual_input_tokens": 1, "actual_output_tokens": 1,
            "request_id": f"req-{auth_a}", "finish_reason": "stop", "status": "success",
            "elapsed_seconds": 0.1, "selected_model": "test-provider/test-model",
            "selected_endpoint": "test-provider/test-model@test-provider/prepaid",
        })
        db.settle_outbox[(auth_a, "settle")] = {
            "authorization_id": auth_a, "intent_kind": "settle", "settle_origin": "typed",
            "reservation_id": res_b, "actual_cost_micro": 0,
            "selected_endpoint_id": "test-provider/test-model@test-provider/prepaid",
            "model_id": "test-provider/test-model", "selected_usage_type": "Credits", "settle_body": ob_body,
            "status": "pending", "attempts": 0, "last_error": None, "lease_owner": None, "leased_until": None,
            "created_at": prior_iso, "next_attempt_at": prior_iso, "updated_at": prior_iso,
            "terminal_at": None, "async_version": None, "workspace_id": async_v1.WORKSPACE_ID,
        }
        outbox = SpannerSettleOutbox(db, st._param_types)
        orig_try = FakeSpannerDatabase._try_commit
        injected = [False]

        def _wrap_try(self: Any, txn: Any) -> bool:
            if self is db and clear_owner is not None and txn.owner == clear_owner and not injected[0]:
                injected[0] = True
                if clear_target == "res":
                    txn.pending_writes.append(("update_reservation", res_b, {**db.reservations[res_b], "terminal_at": None}))
                else:
                    txn.pending_writes.append(("update_gateway_authorization", auth_a, {**db.gateway_authorizations[auth_a], "terminal_at": None}))
            return orig_try(self, txn)

        def _interleave() -> None:
            row_obj = outbox.get(auth_a, "settle")
            assert row_obj is not None
            if action == "drain":
                async_v1_answers._drain_complete_outbox_row(outbox, row_obj)
            elif action == "release_claim":
                with async_v1_answers._booking_actor("worker"):
                    assert outbox._claim_one(row_obj, owner="w1", lease_until="2099-01-01T00:00:00Z") is True
                    row_obj.lease_owner = "w1"
                    assert outbox.release_claim(row_obj) is True
            elif action == "park":
                with async_v1_answers._booking_actor("worker"):
                    assert outbox.park(auth_a, "settle", lease_owner=None) is True
            elif action in ("mark_backoff", "mark_dead"):
                with async_v1_answers._booking_actor("worker"):
                    want = "dead" if action == "mark_dead" else "pending"
                    assert outbox.mark(auth_a, "settle", done=False, lease_owner=None, force_dead=(action == "mark_dead")) == want

        with (
            monkeypatch.context() as mp,
            async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_interleave),
        ):
            mp.setattr(FakeSpannerDatabase, "_try_commit", _wrap_try)
            rec = async_v1_answers._record_handle_call(
                case_id="ctrl_r29_s1", group="fault", raw=t_case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
            )
        if clear_owner is not None:
            assert injected[0] is True
        return rec, db

    # Baseline drain preserves October 5 terminal_at on the armed foreign reservation.
    rec_ok, db_ok = _run_drain_with_clear(clear_owner=None)
    assert rec_ok["status"] == 200 and db_ok.reservations[res_b]["terminal_at"] == prior_iso

    # Reviewer reproduction: injecting a clear of the armed foreign reservation into outbox_claim must fail.
    with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
        _run_drain_with_clear(res_owner=auth_b, clear_owner="outbox_claim", clear_target="res")

    # Whole class on real transactions: same-auth reservation clear and auth clear in outbox_claim, and release_claim clear.
    with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
        _run_drain_with_clear(res_owner=auth_a, clear_owner="outbox_claim", clear_target="res")
    with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
        _run_drain_with_clear(pre_auth_ta=prior_iso, clear_owner="outbox_claim", clear_target="auth")
    with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
        _run_drain_with_clear(clear_owner="outbox_release_claim", clear_target="res", action="release_claim")

    # Real deferring operations (park, mark backoff, mark dead) legitimately clear the referenced armed foreign reservation.
    for defer_action in ("park", "mark_backoff", "mark_dead"):
        rec_d, db_d = _run_drain_with_clear(clear_owner=None, action=defer_action)
        assert rec_d["status"] == 200 and db_d.reservations[res_b]["terminal_at"] is None, defer_action

    # Non-deferring owners may not clear preexisting terminal_at on either reservations or authorizations.
    pending_row = {"authorization_id": "a2", "intent_kind": "settle", "reservation_id": "r2", "status": "pending"}
    scope = async_v1_answers._TargetScope(auth_id="a1", res_id="r1", gen_id="g1")
    empty_db = SimpleNamespace(gateway_authorizations={}, reservations={}, generation_records={})
    for owner in (
        "outbox_claim", "outbox_release_claim", "outbox_attach_refill",
        "outbox_claim_refill", "outbox_resolve_refill", "extend_reservation_expiry",
        "generation_add", "generation_record_prepaid", "post_commit_analytics",
        "repair_delivery", "reap_finalize", "settle_atomic",
    ):
        with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
            async_v1_answers._verify_retention_timestamps(
                empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
                case_id=f"r29_s1_{owner}_res", scope=scope,
                commits=[async_v1_answers._ObservedCommit(
                    seq=1, owner=owner, call_actor="worker",
                    outbox_written=frozenset({("a2", "settle")}),
                    outbox_pre={("a2", "settle"): dict(pending_row)},
                    outbox_post={("a2", "settle"): dict(pending_row)},
                    res_written=frozenset({"r2"}),
                    res_changes={"r2": (prior_iso, None, True, True)},
                )],
            )
        with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
            async_v1_answers._verify_retention_timestamps(
                empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
                case_id=f"r29_s1_{owner}_auth", scope=scope,
                commits=[async_v1_answers._ObservedCommit(
                    seq=1, owner=owner, call_actor="worker",
                    outbox_written=frozenset({("a2", "settle")}),
                    outbox_pre={("a2", "settle"): dict(pending_row)},
                    outbox_post={("a2", "settle"): dict(pending_row)},
                    auth_written=frozenset({"a2"}),
                    auth_changes={"a2": (prior_iso, None, True, True)},
                )],
            )

    # Even deferring owners and outbox_mark may not clear an unreferenced reservation (even with guarded_after=True).
    for owner, pre_map, post_map, done_map, guarded_auths in (
        ("outbox_park", {("a2", "settle"): dict(pending_row)}, {("a2", "settle"): dict(pending_row)}, {}, frozenset()),
        ("outbox_mark", {("a2", "settle"): dict(pending_row)}, {("a2", "settle"): {**pending_row, "status": "dead"}}, {}, frozenset()),
        ("outbox_enqueue", {}, {("a2", "settle"): dict(pending_row)}, {}, frozenset()),
        (
            "outbox_mark",
            {("a2", "settle"): dict(pending_row)},
            {("a2", "settle"): {**pending_row, "status": "done", "terminal_at": expected_iso}},
            {("a2", "settle"): expected_iso},
            frozenset({"a2"}),
        ),
    ):
        with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
            async_v1_answers._verify_retention_timestamps(
                empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
                case_id=f"r29_s1_{owner}_unref", scope=scope,
                commits=[async_v1_answers._ObservedCommit(
                    seq=1, owner=owner, call_actor="worker",
                    outbox_written=frozenset({("a2", "settle")}),
                    outbox_pre=pre_map, outbox_post=post_map,
                    done_outbox=done_map, done_outbox_guarded_auths=guarded_auths,
                    res_written=frozenset({"r-other"}),
                    res_changes={"r-other": (prior_iso, None, True, True)},
                )],
            )

    # outbox_enqueue (insert and refresh) clears its referenced foreign reservation; handler enqueue rejects settled reservation clear.
    enq_post = {**pending_row, "settle_origin": "typed"}
    for pre_enq in (
        {},
        {("a2", "settle"): {**pending_row, "reservation_id": "r-old", "settle_origin": "legacy"}},
    ):
        enq_commit = async_v1_answers._ObservedCommit(
            seq=1, owner="outbox_enqueue", call_actor="worker",
            outbox_written=frozenset({("a2", "settle")}),
            outbox_pre=pre_enq, outbox_post={("a2", "settle"): dict(enq_post)},
            res_written=frozenset({"r2"}),
            res_changes={"r2": (prior_iso, None, True, False)},
        )
        async_v1_answers._verify_retention_timestamps(
            empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
            case_id="r29_s1_enq_ok", scope=scope, commits=[enq_commit],
        )
        async_v1_answers._verify_outbox_transitions(
            [enq_commit], auth_id="a1", res_id="r1", kind="settle",
            extracted_outbox=None, case_id="r29_s1_enq_ok", scope=scope,
        )
    with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
        async_v1_answers._verify_retention_timestamps(
            empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
            case_id="r29_s1_henq_res", scope=scope,
            commits=[async_v1_answers._ObservedCommit(
                seq=1, owner="tr_async_settle_enqueue", call_actor="worker",
                outbox_written=frozenset({("a2", "settle")}),
                outbox_pre={}, outbox_post={("a2", "settle"): dict(pending_row)},
                res_written=frozenset({"r2"}),
                res_changes={"r2": (prior_iso, None, True, True)},
            )],
        )

    # Folded typed_finalize and leased_finalize follow done_outbox sibling guard for referenced foreign reservations.
    for fin_owner in ("typed_finalize", "leased_finalize"):
        done_post = {("a2", "settle"): {**pending_row, "status": "done", "terminal_at": expected_iso}}
        async_v1_answers._verify_retention_timestamps(
            empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
            case_id=f"r29_s1_{fin_owner}_sib_ok", scope=scope,
            commits=[async_v1_answers._ObservedCommit(
                seq=1, owner=fin_owner, call_actor="worker",
                outbox_written=frozenset({("a2", "settle")}),
                outbox_pre={("a2", "settle"): dict(pending_row)}, outbox_post=done_post,
                done_outbox={("a2", "settle"): expected_iso},
                done_outbox_guarded_auths=frozenset({"a2"}),
                res_written=frozenset({"r2"}),
                res_changes={"r2": (prior_iso, None, True, False)},
            )],
        )
        with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
            async_v1_answers._verify_retention_timestamps(
                empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
                case_id=f"r29_s1_{fin_owner}_nosib", scope=scope,
                commits=[async_v1_answers._ObservedCommit(
                    seq=1, owner=fin_owner, call_actor="worker",
                    outbox_written=frozenset({("a2", "settle")}),
                    outbox_pre={("a2", "settle"): dict(pending_row)}, outbox_post=done_post,
                    done_outbox={("a2", "settle"): expected_iso},
                    done_outbox_guarded_auths=frozenset(),
                    res_written=frozenset({"r2"}),
                    res_changes={"r2": (prior_iso, None, True, True)},
                )],
            )


def test_outbox_mark_and_non_arming_ops_reject_unreferenced_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 29 should-fix 2: outbox marks validate pre-update reservation_id and reject unreferenced or redirected retention."""
    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    prior_iso = "2026-10-05T00:00:00Z"
    expected_iso = "2026-10-06T00:00:01Z"
    auth_a = "auth-unref-a-r29"
    auth_b = "auth-unref-b-r29"
    res_b = "res-unref-b-r29"
    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)

    def _run_mark_case(
        *,
        res_owner: str = auth_a,
        outbox_res_id: str | None = None,
        inject_mode: str,
        via_drain: bool = False,
    ) -> tuple[dict[str, Any], Any]:
        t_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:r29_s2")
        rt, stg = t_case.handler_runtime(), t_case.handler_settings()
        st, db, _ = seed_open_reservation_for_case(t_case, runtime=rt, settings=stg)
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        db.gateway_authorizations[auth_a] = {
            "authorization_id": auth_a, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID,
            "reservation_id": res_b, "settled": True, "finalization_outcome": "settled",
            "finalized_cost_microdollars": 0, "terminal_at": None, "created_at": now_dt,
            "payload": json.dumps({
                "id": auth_a, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID,
                "credit_reservation_id": res_b, "settled": True, "finalization_outcome": "settled",
                "finalized_cost_microdollars": 0, "model_id": "test-provider/test-model",
                "provider": "test-provider", "usage_type": "Credits", "estimated_microdollars": 0,
            }),
        }
        if res_owner != auth_a:
            db.gateway_authorizations[res_owner] = {
                "authorization_id": res_owner, "workspace_id": async_v1.WORKSPACE_ID, "key_hash": async_v1.KEY_ID,
                "reservation_id": res_b, "settled": True, "finalization_outcome": "settled",
                "finalized_cost_microdollars": 0, "terminal_at": None, "created_at": now_dt,
            }
        db.reservations[res_b] = {
            "reservation_id": res_b, "authorization_id": res_owner, "workspace_id": async_v1.WORKSPACE_ID,
            "key_hash": async_v1.KEY_ID, "settled": True, "actual_micro": 0,
            "credit_reserved_micro": 0, "key_reserved_micro": 0, "terminal_at": None,
        }
        ob_body = json.dumps({
            "authorization_id": auth_a, "actual_input_tokens": 1, "actual_output_tokens": 1,
            "request_id": f"req-{auth_a}", "finish_reason": "stop", "status": "success",
            "elapsed_seconds": 0.1, "selected_model": "test-provider/test-model",
            "selected_endpoint": "test-provider/test-model@test-provider/prepaid",
        })
        db.settle_outbox[(auth_a, "settle")] = {
            "authorization_id": auth_a, "intent_kind": "settle", "settle_origin": "typed",
            "reservation_id": outbox_res_id, "actual_cost_micro": 0,
            "selected_endpoint_id": "test-provider/test-model@test-provider/prepaid",
            "model_id": "test-provider/test-model", "selected_usage_type": "Credits", "settle_body": ob_body,
            "status": "pending", "attempts": 0, "last_error": None, "lease_owner": None, "leased_until": None,
            "created_at": prior_iso, "next_attempt_at": prior_iso, "updated_at": prior_iso,
            "terminal_at": None, "async_version": None, "workspace_id": async_v1.WORKSPACE_ID,
        }
        outbox = SpannerSettleOutbox(db, st._param_types)
        orig_try = FakeSpannerDatabase._try_commit
        fired = [False]

        def _wrap_try(self: Any, txn: Any) -> bool:
            if self is db and not fired[0]:
                if inject_mode == "arm_utc_dt" and txn.owner == "outbox_mark":
                    fired[0] = True
                    txn.pending_writes.append(("update_reservation", res_b, {**db.reservations[res_b], "terminal_at": dt.datetime.now(dt.UTC)}))
                elif inject_mode == "arm_iso" and txn.owner == "outbox_mark":
                    fired[0] = True
                    txn.pending_writes.append(("update_reservation", res_b, {**db.reservations[res_b], "terminal_at": expected_iso}))
                elif inject_mode == "redirect_claim" and txn.owner == "outbox_claim":
                    for idx, wop in enumerate(txn.pending_writes):
                        if wop[0] == "update_settle_outbox" and wop[1] == (auth_a, "settle"):
                            fired[0] = True
                            txn.pending_writes[idx] = (wop[0], wop[1], {**wop[2], "reservation_id": res_b})
                elif inject_mode == "redirect_mark" and txn.owner == "outbox_mark":
                    for idx, wop in enumerate(txn.pending_writes):
                        if wop[0] == "update_settle_outbox" and wop[1] == (auth_a, "settle"):
                            fired[0] = True
                            txn.pending_writes[idx] = (wop[0], wop[1], {**wop[2], "reservation_id": res_b})
                    if fired[0]:
                        txn.pending_writes.append(("update_reservation", res_b, {**db.reservations[res_b], "terminal_at": expected_iso}))
            return orig_try(self, txn)

        def _interleave() -> None:
            if via_drain:
                row_obj = outbox.get(auth_a, "settle")
                assert row_obj is not None
                async_v1_answers._drain_complete_outbox_row(outbox, row_obj)
            else:
                with async_v1_answers._booking_actor("worker"):
                    assert outbox.mark(auth_a, "settle", done=True, lease_owner=None) == "done"

        with (
            monkeypatch.context() as mp,
            async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_interleave),
        ):
            mp.setattr(FakeSpannerDatabase, "_try_commit", _wrap_try)
            rec = async_v1_answers._record_handle_call(
                case_id=f"ctrl_r29_s2_{inject_mode}", group="fault", raw=t_case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
            )
        if inject_mode != "none":
            assert fired[0] is True, inject_mode
        return rec, db

    # Baseline with absent reservation_id leaves res_b unarmed.
    rec_ok, db_ok = _run_mark_case(outbox_res_id=None, inject_mode="none")
    assert rec_ok["status"] == 200 and db_ok.reservations[res_b]["terminal_at"] is None

    # Reviewer reproduction 1: injecting a current UTC datetime into an unreferenced reservation (absent, empty, or different).
    for stored_rid in (None, "", "res-other-r29"):
        for owner_aid in (auth_a, auth_b):
            with pytest.raises(AssertionError, match="unreferenced|terminal_at"):
                _run_mark_case(res_owner=owner_aid, outbox_res_id=stored_rid, inject_mode="arm_utc_dt")
        with pytest.raises(AssertionError, match="unreferenced|terminal_at"):
            _run_mark_case(res_owner=auth_a, outbox_res_id=stored_rid, inject_mode="arm_iso")

    # Reviewer reproduction 2: redirecting reservation_id in the claim or in the mark itself.
    for stored_rid in (None, "res-other-r29"):
        with pytest.raises(AssertionError, match="reservation_id"):
            _run_mark_case(res_owner=auth_a, outbox_res_id=stored_rid, inject_mode="redirect_claim", via_drain=True)
        with pytest.raises(AssertionError, match="reservation_id"):
            _run_mark_case(res_owner=auth_a, outbox_res_id=stored_rid, inject_mode="redirect_mark", via_drain=False)

    # Whole class: synthetic checks across target/unrelated, missing outbox_pre, unreferenced auth, non-arming owners, and redirect owners.
    scope = async_v1_answers._TargetScope(auth_id="a1", res_id="r1", gen_id="g1")
    empty_db = SimpleNamespace(gateway_authorizations={}, reservations={}, generation_records={})
    pending_r2 = {"authorization_id": "a2", "intent_kind": "settle", "reservation_id": "r2", "status": "pending", "attempts": 0}
    done_r2 = {**pending_r2, "status": "done", "attempts": 1, "terminal_at": expected_iso}

    # Target-branch outbox_mark arming r1 with a UTC datetime when reservation_id is None, empty, or different.
    tgt_db = SimpleNamespace(
        gateway_authorizations={"a1": {"settled": True, "terminal_at": expected_iso}},
        reservations={"r1": {"authorization_id": "a1", "settled": True, "terminal_at": t0}},
        generation_records={},
    )
    for bad_rid in (None, "", "r-different"):
        pre_tgt = {"authorization_id": "a1", "intent_kind": "settle", "reservation_id": bad_rid, "status": "pending"}
        post_tgt = {**pre_tgt, "status": "done", "terminal_at": expected_iso}
        with pytest.raises(AssertionError, match="unreferenced"):
            async_v1_answers._verify_retention_timestamps(
                tgt_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
                case_id="r29_s2_tgt_dt",
                pre_shared_terminal_at={"authorization": None, "reservation": None},
                commits=[async_v1_answers._ObservedCommit(
                    seq=1, owner="outbox_mark",
                    done_outbox={("a1", "settle"): expected_iso},
                    outbox_pre={("a1", "settle"): pre_tgt},
                    outbox_post={("a1", "settle"): post_tgt},
                    done_iso_window=(expected_iso, expected_iso),
                    auth_changes={"a1": (None, expected_iso, True, False)},
                    res_changes={"r1": (None, t0, True, False)},
                )],
            )

    # Standalone outbox_mark and leased_finalize require outbox_pre (inserted done row cannot arm r2).
    for upd_owner in ("outbox_mark", "leased_finalize"):
        with pytest.raises(AssertionError, match="unreferenced"):
            async_v1_answers._verify_retention_timestamps(
                empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
                case_id=f"r29_s2_{upd_owner}_nopre", scope=scope,
                commits=[async_v1_answers._ObservedCommit(
                    seq=1, owner=upd_owner, call_actor="worker",
                    done_outbox={("a2", "settle"): expected_iso},
                    outbox_pre={}, outbox_post={("a2", "settle"): dict(done_r2)},
                    done_iso_window=(expected_iso, expected_iso),
                    outbox_written=frozenset({("a2", "settle")}),
                    res_written=frozenset({"r2"}),
                    res_changes={"r2": (None, expected_iso, True, False)},
                )],
            )
        # With matching outbox_pre, both accept arming r2 with expected_iso.
        async_v1_answers._verify_retention_timestamps(
            empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
            case_id=f"r29_s2_{upd_owner}_ok", scope=scope,
            commits=[async_v1_answers._ObservedCommit(
                seq=1, owner=upd_owner, call_actor="worker",
                done_outbox={("a2", "settle"): expected_iso},
                outbox_pre={("a2", "settle"): dict(pending_r2)}, outbox_post={("a2", "settle"): dict(done_r2)},
                done_iso_window=(expected_iso, expected_iso),
                outbox_written=frozenset({("a2", "settle")}),
                res_written=frozenset({"r2"}),
                res_changes={"r2": (None, expected_iso, True, False)},
            )],
        )

    # One-commit typed_finalize insert (outbox_pre absent) and legacy typed_finalize (entity auth) remain accepted.
    async_v1_answers._verify_retention_timestamps(
        empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
        case_id="r29_s2_typed_onecommit", scope=scope,
        commits=[async_v1_answers._ObservedCommit(
            seq=1, owner="typed_finalize", call_actor="worker",
            done_outbox={("a2", "settle"): expected_iso},
            outbox_pre={}, outbox_post={("a2", "settle"): dict(done_r2)},
            done_iso_window=(expected_iso, expected_iso),
            outbox_written=frozenset({("a2", "settle")}),
            res_written=frozenset({"r2"}),
            res_changes={"r2": (None, expected_iso, True, False)},
        )],
    )
    async_v1_answers._verify_retention_timestamps(
        empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
        case_id="r29_s2_typed_legacy_ok", scope=scope,
        commits=[async_v1_answers._ObservedCommit(
            seq=1, owner="typed_finalize", call_actor="worker", op_kind="typed", op_now=t0,
            done_outbox={("a2", "settle"): expected_iso},
            outbox_pre={("a2", "settle"): {**pending_r2, "reservation_id": None}},
            outbox_post={("a2", "settle"): {**done_r2, "reservation_id": None}},
            done_iso_window=(expected_iso, expected_iso),
            entity_keys=frozenset({("gateway_authorization", "a2")}),
            entity_post={("gateway_authorization", "a2"): (1, t0, '{"id":"a2","settled":true}')},
            outbox_written=frozenset({("a2", "settle")}),
            res_written=frozenset({"r2"}),
            res_changes={"r2": (None, t0, True, False)},
        )],
    )
    # Typed (non-legacy) typed_finalize with done_outbox rejects arming an unreferenced reservation even with op_now.
    with pytest.raises(AssertionError, match="unreferenced"):
        async_v1_answers._verify_retention_timestamps(
            empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
            case_id="r29_s2_typed_folded_unref", scope=scope,
            commits=[async_v1_answers._ObservedCommit(
                seq=1, owner="typed_finalize", call_actor="worker", op_kind="typed", op_now=t0,
                done_outbox={("a2", "settle"): expected_iso},
                outbox_pre={("a2", "settle"): {**pending_r2, "reservation_id": None}},
                outbox_post={("a2", "settle"): {**done_r2, "reservation_id": None}},
                done_iso_window=(expected_iso, expected_iso),
                outbox_written=frozenset({("a2", "settle")}),
                res_written=frozenset({"r2"}),
                res_changes={"r2": (None, t0, True, False)},
            )],
        )

    # outbox_mark may not arm an unreferenced authorization with a UTC datetime.
    with pytest.raises(AssertionError, match="unreferenced"):
        async_v1_answers._verify_retention_timestamps(
            empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
            case_id="r29_s2_mark_unref_auth", scope=scope,
            commits=[async_v1_answers._ObservedCommit(
                seq=1, owner="outbox_mark", call_actor="worker",
                done_outbox={("a2", "settle"): expected_iso},
                outbox_pre={("a2", "settle"): dict(pending_r2)}, outbox_post={("a2", "settle"): dict(done_r2)},
                done_iso_window=(expected_iso, expected_iso),
                outbox_written=frozenset({("a2", "settle")}),
                auth_written=frozenset({"a3"}),
                auth_changes={"a3": (None, t0, True, False)},
            )],
        )

    # Non-arming owners (and outbox_mark without done_outbox, and leased_finalize without done_outbox) reject UTC datetime arming.
    for owner in (
        "outbox_claim", "outbox_release_claim", "outbox_park", "outbox_enqueue",
        "tr_async_settle_enqueue", "outbox_attach_refill", "outbox_claim_refill",
        "outbox_resolve_refill", "outbox_mark", "extend_reservation_expiry",
        "generation_add", "generation_record_prepaid", "post_commit_analytics",
        "repair_delivery", "leased_finalize",
    ):
        with pytest.raises(AssertionError, match="unreferenced|non-arming"):
            async_v1_answers._verify_retention_timestamps(
                empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
                case_id=f"r29_s2_{owner}_arm_res", scope=scope,
                commits=[async_v1_answers._ObservedCommit(
                    seq=1, owner=owner, call_actor="worker",
                    res_written=frozenset({"r2"}),
                    res_changes={"r2": (None, t0, True, False)},
                )],
            )

    # Redirecting reservation_id is rejected across all update-only outbox owners (including unrelated and auth_id=None),
    # and unexpected inserts are rejected on update-only outbox owners.
    for owner in (
        "outbox_claim", "outbox_release_claim", "outbox_park", "outbox_mark",
        "outbox_attach_refill", "outbox_claim_refill", "outbox_resolve_refill", "leased_finalize",
    ):
        redirected = async_v1_answers._ObservedCommit(
            seq=1, owner=owner, call_actor="worker",
            outbox_written=frozenset({("a2", "settle")}),
            outbox_pre={("a2", "settle"): dict(pending_r2)},
            outbox_post={("a2", "settle"): {**pending_r2, "reservation_id": "r-redirected"}},
        )
        with pytest.raises(AssertionError, match="reservation_id"):
            async_v1_answers._verify_retention_timestamps(
                empty_db, auth_id=None, res_id=None, commit_before=t0, commit_after=t0,
                case_id=f"r29_s2_{owner}_redir_ret", scope=async_v1_answers._TargetScope(auth_id=None, res_id=None),
                commits=[redirected],
            )
        with pytest.raises(AssertionError, match="reservation_id|unexpected owner"):
            async_v1_answers._verify_outbox_transitions(
                [redirected], auth_id=None, res_id=None, kind="settle", extracted_outbox=None,
                case_id=f"r29_s2_{owner}_redir_ob", scope=async_v1_answers._TargetScope(auth_id=None, res_id=None),
            )
        with pytest.raises(AssertionError, match="unexpected insert"):
            async_v1_answers._verify_outbox_transitions(
                [async_v1_answers._ObservedCommit(
                    seq=1, owner=owner, call_actor="worker",
                    outbox_written=frozenset({("a2", "settle")}),
                    outbox_pre={}, outbox_post={("a2", "settle"): dict(done_r2)},
                )],
                auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None,
                case_id=f"r29_s2_{owner}_ins_ob", scope=scope,
            )

    # done_outbox on a non-done owner and mutating reservation.authorization_id are both rejected.
    with pytest.raises(AssertionError, match="done_outbox"):
        async_v1_answers._verify_retention_timestamps(
            empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
            case_id="r29_s2_claim_done_ob", scope=scope,
            commits=[async_v1_answers._ObservedCommit(
                seq=1, owner="outbox_claim", call_actor="worker",
                done_outbox={("a2", "settle"): expected_iso},
                outbox_pre={("a2", "settle"): dict(pending_r2)}, outbox_post={("a2", "settle"): dict(done_r2)},
                outbox_written=frozenset({("a2", "settle")}),
            )],
        )
    with pytest.raises(AssertionError, match="authorization_id changed"):
        async_v1_answers._verify_retention_timestamps(
            empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0,
            case_id="r29_s2_res_aid_mut", scope=scope,
            commits=[async_v1_answers._ObservedCommit(
                seq=1, owner="outbox_mark", call_actor="worker",
                res_written=frozenset({"r2"}),
                res_pre={"r2": {"reservation_id": "r2", "authorization_id": "a2", "settled": True}},
                res_post={"r2": {"reservation_id": "r2", "authorization_id": "a3", "settled": True}},
            )],
        )


def test_earlier_capture_hook_cannot_steal_declaration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 29 nit 1: an earlier capture-phase hook starting nested work cannot steal scoped claims or TLS."""
    from contextlib import contextmanager

    from google.api_core.exceptions import Aborted

    from tests.fakes.spanner import FakeSpannerDatabase, make_fake_store
    from trusted_router import storage_gcp_io
    from trusted_router.storage_gcp_io import run_in_transaction_with_retry

    def _write_note(tx: Any, note_id: str) -> None:
        tx.pending_writes.append(("insert_entity_dml", "note", note_id, "{}", None))

    def _write_batch_note(db: Any, note_id: str) -> None:
        with db.batch() as batch:
            batch.insert_or_update(table="tr_entities", columns=("kind", "id", "body"), values=[("note", note_id, "{}")])

    # 1. Reviewer reproduction: earlier phase="capture" hook starts a nested transaction before the observer runs.
    store, db = make_fake_store(request_record_write_mode="typed")
    commits: list[Any] = []
    fired = [False]

    def _earlier_capture(_rid: object, _fn: Any, _tag: str | None) -> None:
        if not fired[0]:
            fired[0] = True
            db.run_in_transaction(lambda tx: _write_note(tx, "nested"))

    with (
        db.on_transaction_run(_earlier_capture, phase="capture"),
        async_v1_answers._observe_money_bookings(target_store=store, target_db=db, commits=commits),
        async_v1_answers._independent_transaction(),
    ):
        db.run_in_transaction(lambda tx: _write_note(tx, "intended"))
    assert {eid: c.independent for c in commits for ek, eid in c.entity_keys if ek == "note"} == {
        "nested": False, "intended": True,
    }

    # 2. Context-manager __enter__, batch outer/nested combinations, and both earlier and later capture hooks together.
    for via_cm, outer_batch, nested_batch in (
        (True, False, False),
        (False, True, False),
        (False, False, True),
        (True, True, True),
    ):
        st2, db2 = make_fake_store(request_record_write_mode="typed")
        c2: list[Any] = []
        f_early = [False]
        f_late = [False]

        def _spawn(label: str, _db: Any = db2, _nb: bool = nested_batch) -> None:
            if _nb:
                _write_batch_note(_db, label)
            else:
                _db.run_in_transaction(lambda tx: _write_note(tx, label))

        def _early_fn(_rid: object, _fn: Any, _tag: str | None, _f: list[bool] = f_early, _sp: Any = _spawn) -> Any:
            if not _f[0]:
                _f[0] = True
                _sp("early")

        @contextmanager
        def _early_cm(_rid: object, _fn: Any, _tag: str | None, _f: list[bool] = f_early, _sp: Any = _spawn) -> Any:
            if not _f[0]:
                _f[0] = True
                _sp("early")
            yield

        def _late_fn(_rid: object, _fn: Any, _tag: str | None, _f: list[bool] = f_late, _sp: Any = _spawn) -> None:
            if not _f[0]:
                _f[0] = True
                _sp("late")

        with (
            db2.on_transaction_run(_early_cm if via_cm else _early_fn, phase="capture"),
            async_v1_answers._observe_money_bookings(target_store=st2, target_db=db2, commits=c2),
            db2.on_transaction_run(_late_fn, phase="capture"),
            async_v1_answers._independent_transaction(),
        ):
            if outer_batch:
                _write_batch_note(db2, "intended")
            else:
                db2.run_in_transaction(lambda tx: _write_note(tx, "intended"))
        got = {eid: c.independent for c in c2 for ek, eid in c.entity_keys if ek == "note"}
        assert got == {"early": False, "late": False, "intended": True}, (via_cm, outer_batch, nested_batch, got)

    # 3. _ENQUEUE_SCOPE, _SLOT_RELEASE_SCOPE, and actor/request TLS are also shielded from earlier capture hooks.
    st_e, db_e = make_fake_store(request_record_write_mode="typed")
    c_e: list[Any] = []
    f_e = [False]

    def _steal_enq(_rid: object, _fn: Any, tag: str | None) -> None:
        if tag == "tr_async_settle_enqueue" and not f_e[0]:
            f_e[0] = True
            db_e.run_in_transaction(lambda tx: _write_note(tx, "nested_enq"), transaction_tag="tr_async_settle_enqueue")

    with (
        db_e.on_transaction_run(_steal_enq, phase="capture"),
        async_v1_answers._observe_money_bookings(target_store=st_e, target_db=db_e, commits=c_e),
        async_v1_answers._request_handler_scope(),
        async_v1_answers._ENQUEUE_SCOPE.bind(async_v1_answers._ScopedClaim()),
    ):
        db_e.run_in_transaction(lambda tx: _write_note(tx, "intended_enq"), transaction_tag="tr_async_settle_enqueue")
    by_note_e = {eid: (c.owner, c.in_request_handler, c.call_actor) for c in c_e for ek, eid in c.entity_keys if ek == "note"}
    assert by_note_e == {
        "nested_enq": (None, False, None),
        "intended_enq": ("tr_async_settle_enqueue", True, "request"),
    }

    st_s, db_s = make_fake_store(request_record_write_mode="typed")
    c_s: list[Any] = []
    f_s = [False]

    def _steal_slot(_rid: object, _fn: Any, _tag: str | None) -> None:
        if not f_s[0]:
            f_s[0] = True
            _write_batch_note(db_s, "nested_slot")

    with (
        db_s.on_transaction_run(_steal_slot, phase="capture"),
        async_v1_answers._observe_money_bookings(target_store=st_s, target_db=db_s, commits=c_s),
        async_v1_answers._booking_actor("worker"),
        async_v1_answers._SLOT_RELEASE_SCOPE.bind(async_v1_answers._ScopedClaim(payload=("a1", "m1", "s1"))),
    ):
        _write_batch_note(db_s, "intended_slot")
    by_note_s = {eid: (c.owner, c.call_actor) for c in c_s for ek, eid in c.entity_keys if ek == "note"}
    assert by_note_s == {
        "nested_slot": (None, None),
        "intended_slot": (async_v1_answers._USER_MODEL_SLOT_RELEASE_OWNER, "worker"),
    }

    # 4. Outer retry with an earlier capture hook firing on both attempt 1 and attempt 2.
    monkeypatch.setattr(storage_gcp_io.time, "sleep", lambda _s: None)
    st_r, db_r = make_fake_store(request_record_write_mode="typed")
    c_r: list[Any] = []
    cap_count = [0]
    in_cap = [False]

    def _early_retry(_rid: object, _fn: Any, _tag: str | None) -> None:
        if not in_cap[0]:
            in_cap[0] = True
            try:
                cap_count[0] += 1
                label = f"nested_{cap_count[0]}"
                db_r.run_in_transaction(lambda tx, _lbl=label: _write_note(tx, _lbl))
            finally:
                in_cap[0] = False

    orig_try = FakeSpannerDatabase._try_commit
    aborted = [False]

    def _abort_once(self: Any, txn: Any) -> bool:
        if self is db_r and not aborted[0] and any(op[2] == "intended" for op in txn.pending_writes):
            aborted[0] = True
            raise Aborted("outer retry")
        return orig_try(self, txn)

    with (
        monkeypatch.context() as mp,
        db_r.on_transaction_run(_early_retry, phase="capture"),
        async_v1_answers._observe_money_bookings(target_store=st_r, target_db=db_r, commits=c_r),
        async_v1_answers._independent_transaction(),
    ):
        mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_once)
        run_in_transaction_with_retry(db_r, lambda tx: _write_note(tx, "intended"))
    assert {eid: c.independent for c in c_r for ek, eid in c.entity_keys if ek == "note"} == {
        "nested_1": False, "nested_2": False, "intended": True,
    }


def test_retry_instrumentation_through_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 29 nit 2: outer retry keeps scoped claims through plain db wrappers and wrapped callbacks without leaking."""
    import functools
    from unittest.mock import Mock

    from google.api_core.exceptions import Aborted

    from tests.fakes.spanner import FakeSpannerDatabase, make_fake_store
    from trusted_router import storage_gcp_io
    from trusted_router.storage_gcp_io import run_in_transaction_with_retry

    monkeypatch.setattr(storage_gcp_io.time, "sleep", lambda _s: None)
    orig_try = FakeSpannerDatabase._try_commit
    orig_run = FakeSpannerDatabase.run_in_transaction
    orig_retry = storage_gcp_io.run_in_transaction_with_retry

    def _shared_dec(fn: Any) -> Any:
        @functools.wraps(fn)
        def _w(*args: Any, **kwargs: Any) -> Any:
            return fn(*args, **kwargs)
        return _w

    def _make_run_wrapper(mode: str) -> Any:
        if mode == "plain_method":
            def _plain(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
                return orig_run(self, fn, *args, **kwargs)
            return _plain
        if mode == "wraps_cb":
            @functools.wraps(orig_run)
            def _w_cb(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
                @functools.wraps(fn)
                def _cb(tx: Any) -> Any:
                    return fn(tx)
                return orig_run(self, _cb, *args, **kwargs)
            return _w_cb
        if mode == "plain_method_and_plain_cb":
            def _pp(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
                # Wrap retried callbacks without functools.wraps while leaving owner-keyed finalize callbacks intact.
                code = getattr(async_v1_answers._unwrap_callable(fn), "__code__", None)
                wrapped_fn = fn if code in async_v1_answers._CALLBACK_OWNERS else (lambda tx: fn(tx))
                return orig_run(self, wrapped_fn, *args, **kwargs)
            return _pp
        if mode == "mock_cb":
            def _mc(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
                return orig_run(self, Mock(wraps=fn), *args, **kwargs)
            return _mc
        if mode == "partial_cb":
            def _pc(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
                return orig_run(self, functools.partial(fn), *args, **kwargs)
            return _pc
        if mode == "shared_decorator":
            def _base(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
                return orig_run(self, _shared_dec(fn), *args, **kwargs)
            return _shared_dec(_base)
        raise AssertionError(mode)

    # 1. Reviewer reproductions: both original fault cases across plain db wrapper and callback wrapper modes.
    fault_specs = (
        (
            "finish_credit_independent_operator_grant_during_lookup",
            lambda txn: any(op[0] in ("insert_entity_dml", "upsert") and op[-3] == "stripe_event" for op in txn.pending_writes)
            or any(op[0] == "insert_entity_dml" and op[1] == "stripe_event" for op in txn.pending_writes),
        ),
        (
            "finish_ordinary_reaper_outbox_guarded_after_stale_scan",
            lambda txn: txn.transaction_tag == "tr_async_settle_enqueue",
        ),
    )
    for mode in ("plain_method", "wraps_cb", "plain_method_and_plain_cb", "mock_cb", "partial_cb", "shared_decorator"):
        for fid, pred in fault_specs:
            aborted = [0]

            def _abort_once(self: Any, txn: Any, _p: Any = pred, _c: list[int] = aborted) -> bool:
                if _c[0] == 0 and _p(txn):
                    _c[0] += 1
                    raise Aborted("simulated inner retry exhaustion")
                return orig_try(self, txn)

            with monkeypatch.context() as mp:
                mp.setattr(FakeSpannerDatabase, "run_in_transaction", _make_run_wrapper(mode))
                mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_once)
                rec = async_v1_answers.record_storage_fault(fid)
            assert aborted[0] == 1 and rec["status"] == 200 and rec["charge"] == 75 and rec["booked_by"] == "request", (mode, fid)

    # 2. Instance-level plain wrapper on db.run_in_transaction (with _ENQUEUE_SCOPE) and plain wrapper on run_in_transaction_with_retry.
    async_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", mode="async", tag="ctrl:r29_n2_inst")
    rt_a, stg_a = async_case.handler_runtime(), async_case.handler_settings()
    st_a, db_a, _ = seed_open_reservation_for_case(async_case, runtime=rt_a, settings=stg_a)
    orig_inst_run = db_a.run_in_transaction
    enq_aborted = [0]

    def _inst_plain(fn: Any, *args: Any, **kwargs: Any) -> Any:
        @functools.wraps(fn)
        def _cb(tx: Any) -> Any:
            return fn(tx)
        return orig_inst_run(_cb, *args, **kwargs)

    def _abort_enq(self: Any, txn: Any) -> bool:
        if self is db_a and txn.transaction_tag == "tr_async_settle_enqueue" and enq_aborted[0] == 0:
            enq_aborted[0] += 1
            raise Aborted("retry")
        return orig_try(self, txn)

    def _plain_retry(*args: Any, **kwargs: Any) -> Any:
        return orig_retry(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(db_a, "run_in_transaction", _inst_plain)
        mp.setattr(storage_gcp_io, "run_in_transaction_with_retry", _plain_retry)
        mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_enq)
        rec_a = async_v1_answers._record_handle_call(
            case_id="ctrl_r29_n2_inst", group="fault", raw=async_case.wire_bytes(), kind="settle",
            runtime=rt_a, settings=stg_a, synchronous=False, now=async_v1.NOW, store=st_a, db=db_a,
        )
    assert enq_aborted[0] == 1 and rec_a["status"] == 202 and rec_a["handoff"] == "outbox"

    # 3. Mock(wraps=db) passed to run_in_transaction_with_retry preserves retry claim, and Mock(wraps=txn) keeps owner.
    def _write_note(tx: Any, note_id: str) -> None:
        tx.pending_writes.append(("insert_entity_dml", "note", note_id, "{}", None))

    st_m, db_m = make_fake_store(request_record_write_mode="typed")
    c_m: list[Any] = []
    ab_m = [False]

    def _abort_m(self: Any, txn: Any) -> bool:
        if self is db_m and not ab_m[0] and any(op[2] == "mock_db" for op in txn.pending_writes):
            ab_m[0] = True
            raise Aborted("retry")
        return orig_try(self, txn)

    with (
        monkeypatch.context() as mp,
        async_v1_answers._observe_money_bookings(target_store=st_m, target_db=db_m, commits=c_m),
        async_v1_answers._independent_transaction(),
    ):
        mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_m)
        run_in_transaction_with_retry(Mock(wraps=db_m), lambda tx: _write_note(tx, "mock_db"))
    assert ab_m[0] is True
    assert {eid: c.independent for c in c_m for ek, eid in c.entity_keys if ek == "note"} == {"mock_db": True}

    # 4. Negative controls under plain db wrapper: nested write, stray attempt-2 call, duplicate same-attempt call, and sleep replay.
    st_n, db_n = make_fake_store(request_record_write_mode="typed")
    c_n: list[Any] = []
    saved_rb: list[Any] = []
    dup_done = [False]
    ab_n = [False]

    def _cap_hook(_rid: object, fn: Any, _tag: str | None) -> None:
        if not saved_rb and fn is not None:
            saved_rb.append(fn)

    def _plain_with_strays(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if self is db_n and ab_n[0] and not dup_done[0]:
            dup_done[0] = True
            orig_run(self, lambda tx: _write_note(tx, "stray_a2"))
            res = orig_run(self, fn, *args, **kwargs)
            orig_run(self, fn, *args, **kwargs)
            return res
        return orig_run(self, fn, *args, **kwargs)

    def _abort_n(self: Any, txn: Any) -> bool:
        if self is db_n and not ab_n[0] and any(op[2] == "intended_1" for op in txn.pending_writes):
            ab_n[0] = True
            raise Aborted("retry")
        return orig_try(self, txn)

    def _sleep_replay(_s: float) -> None:
        if saved_rb:
            orig_run(db_n, _shared_dec(saved_rb[0]))
            orig_run(db_n, lambda tx: saved_rb[0](tx))

    step = [0]

    def _tx_n(tx: Any) -> None:
        step[0] += 1
        cur = step[0]
        if cur == 1:
            db_n.run_in_transaction(lambda inner: _write_note(inner, "nested"))
        _write_note(tx, f"intended_{cur}")

    with (
        monkeypatch.context() as mp,
        db_n.on_transaction_run(_cap_hook),
        async_v1_answers._observe_money_bookings(target_store=st_n, target_db=db_n, commits=c_n),
        async_v1_answers._independent_transaction(),
    ):
        mp.setattr(FakeSpannerDatabase, "run_in_transaction", _plain_with_strays)
        mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_n)
        mp.setattr(storage_gcp_io.time, "sleep", _sleep_replay)
        run_in_transaction_with_retry(db_n, _tx_n)
    got_n = {eid: c.independent for c in c_n for ek, eid in c.entity_keys if ek == "note"}
    assert got_n == {
        "nested": False,
        "intended_2": False,
        "intended_3": False,
        "stray_a2": False,
        "intended_4": True,
        "intended_5": False,
    }, got_n


def test_wrapper_attribution_mock_and_delegating_decorator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 29 nit 3: Mock(wraps=...) and delegating decorators preserve request attribution while hooks stay rejected."""
    import functools
    from contextlib import ContextDecorator
    from unittest.mock import MagicMock, Mock, create_autospec

    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    typed_fid = "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback"
    leased_fid = "finish_leased_paid_settle_finalizes"

    def _dispatch_leaf(fn: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        return fn(*args, **kwargs)

    def _dispatch_mid(fn: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        return _dispatch_leaf(fn, args, kwargs)

    def _delegating_dec(fn: Any, *, use_wraps: bool = True) -> Any:
        def _w(*args: Any, **kwargs: Any) -> Any:
            return _dispatch_mid(fn, args, kwargs)
        return functools.wraps(fn)(_w) if use_wraps else _w

    class _SpyCallable:
        def __init__(self, fn: Any) -> None:
            self._fn = fn

        def _invoke(self, *args: Any, **kwargs: Any) -> Any:
            return self._fn(*args, **kwargs)

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            return self._invoke(*args, **kwargs)

    class _CtxDec(ContextDecorator):
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_exc: Any) -> None:
            return None

    # 1. Reviewer reproductions: Mock(wraps=...) around _apply_typed, and transparent decorator delegating through a helper.
    with monkeypatch.context() as mp:
        mp.setattr(settle_outbox_apply, "_apply_typed", Mock(wraps=settle_outbox_apply._apply_typed))
        rec_mock = async_v1_answers.record_storage_fault(typed_fid)
    assert rec_mock["status"] == 200 and rec_mock["booked_by"] == "request"

    with monkeypatch.context() as mp:
        mp.setattr(settle_outbox_apply, "_apply_typed", _delegating_dec(settle_outbox_apply._apply_typed))
        rec_del = async_v1_answers.record_storage_fault(typed_fid)
    assert rec_del["status"] == 200 and rec_del["booked_by"] == "request"

    # 2. Whole class: Mock, MagicMock, create_autospec, plain delegating decorator, callable class, ContextDecorator across chain links.
    for make_wrap in (
        lambda fn: MagicMock(wraps=fn),
        lambda fn: create_autospec(fn, wraps=fn),
        lambda fn: _delegating_dec(fn, use_wraps=False),
        lambda fn: _SpyCallable(fn),
        lambda fn: _CtxDec()(fn),
        lambda fn: functools.partial(fn),
    ):
        for target_obj, attr, fid in (
            (settle_outbox_apply, "_apply_typed", typed_fid),
            (settle_outbox_apply, "_apply_typed", leased_fid),
            (settle_outbox_apply, "apply_frozen_settle", typed_fid),
            (settle_outbox_apply, "_apply_leased", leased_fid),
            (storage_gcp_authorize, "typed_finalize_atomic", typed_fid),
            (handler, "finish", typed_fid),
            (handler, "_handle", typed_fid),
            (handler, "handle", typed_fid),
        ):
            orig = getattr(target_obj, attr)
            with monkeypatch.context() as mp:
                mp.setattr(target_obj, attr, make_wrap(orig))
                rec = async_v1_answers.record_storage_fault(fid)
            assert rec["status"] == 200 and rec["booked_by"] == "request", (attr, fid, rec["booked_by"])

    # Class-level delegating decorator on SpannerStore methods, plus dynamic Mock(wraps=...) installed after observer entry.
    for attr, fid in (
        ("typed_finalize_gateway", typed_fid),
        ("typed_finalize_leased_result", leased_fid),
    ):
        orig_m = getattr(SpannerStore, attr)
        with monkeypatch.context() as mp:
            mp.setattr(SpannerStore, attr, _delegating_dec(orig_m))
            rec = async_v1_answers.record_storage_fault(fid)
        assert rec["status"] == 200 and rec["booked_by"] == "request", (attr, fid)

    case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:r29_n3_dyn")
    rt, stg = case.handler_runtime(), case.handler_settings()
    st_d, db_d, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    orig_finish = handler.finish

    def _finish_dyn(*args: Any, **kwargs: Any) -> Any:
        with monkeypatch.context() as mp_in:
            mp_in.setattr(settle_outbox_apply, "_apply_typed", Mock(wraps=settle_outbox_apply._apply_typed))
            mp_in.setattr(st_d, "typed_finalize_gateway", Mock(wraps=st_d.typed_finalize_gateway))
            mp_in.setattr(storage_gcp_authorize, "typed_finalize_atomic", Mock(wraps=storage_gcp_authorize.typed_finalize_atomic))
            return orig_finish(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(handler, "finish", _finish_dyn)
        rec_d = async_v1_answers._record_handle_call(
            case_id="ctrl_r29_n3_dyn", group="fault", raw=case.wire_bytes(), kind="settle",
            runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st_d, db=db_d,
        )
    assert rec_d["status"] == 200 and rec_d["booked_by"] == "request"

    # Mock(wraps=...) and delegating decorator on handler.enqueue (both pre-installed and dynamic).
    a_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", mode="async", tag="ctrl:r29_n3_enq")
    rt_e, stg_e = a_case.handler_runtime(), a_case.handler_settings()
    for wrap_enq in (lambda fn: Mock(wraps=fn), _delegating_dec):
        st_e, db_e, _ = seed_open_reservation_for_case(a_case, runtime=rt_e, settings=stg_e)
        with monkeypatch.context() as mp:
            mp.setattr(handler, "enqueue", wrap_enq(handler.enqueue))
            rec_e = async_v1_answers._record_handle_call(
                case_id="ctrl_r29_n3_enq", group="fault", raw=a_case.wire_bytes(), kind="settle",
                runtime=rt_e, settings=stg_e, synchronous=False, now=async_v1.NOW, store=st_e, db=db_e,
            )
        assert rec_e["status"] == 202 and rec_e["handoff"] == "outbox"
    st_e2, db_e2, _ = seed_open_reservation_for_case(a_case, runtime=rt_e, settings=stg_e)
    orig_inner = handler._handle

    def _inner_dyn(*args: Any, **kwargs: Any) -> Any:
        with monkeypatch.context() as mp_in:
            mp_in.setattr(handler, "enqueue", Mock(wraps=handler.enqueue))
            return orig_inner(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(handler, "_handle", _inner_dyn)
        rec_e2 = async_v1_answers._record_handle_call(
            case_id="ctrl_r29_n3_enq_dyn", group="fault", raw=a_case.wire_bytes(), kind="settle",
            runtime=rt_e, settings=stg_e, synchronous=False, now=async_v1.NOW, store=st_e2, db=db_e2,
        )
    assert rec_e2["status"] == 202 and rec_e2["handoff"] == "outbox"

    # 3. Negative controls: bypassing _apply_typed, calling apply_frozen_settle from outbox.get, swapping row authorization_id,
    # and calling handler.enqueue from outbox.get all stay refused.
    from trusted_router.storage import STORE as _STORE_PROXY

    def _bypass_apply_typed(row: Any, auth: Any, success: bool, usage_type: Any, generation: Any, *rest: Any) -> str:
        from dataclasses import asdict

        settled = replace(auth)
        settled.record_finalization(
            success=success, actual_microdollars=row.actual_cost_micro,
            selected_usage_type=usage_type, generation=generation, outcome="settled",
        )
        _STORE_PROXY.typed_finalize_gateway(
            reservation_id=row.reservation_id, authorization_id=row.authorization_id,
            success=success, actual_micro=row.actual_cost_micro, settled_usage_type=str(usage_type),
            now=dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC), authorization=settled,
            auth_body_settled=json.dumps(asdict(settled), sort_keys=True, default=str),
            generation_writes=[], generation=generation,
        )
        return settle_outbox_apply.ApplyOutcome.SETTLED

    with monkeypatch.context() as mp:
        mp.setattr(settle_outbox_apply, "_apply_typed", _bypass_apply_typed)
        with pytest.raises(AssertionError, match="outside request or worker context"):
            async_v1_answers.record_storage_fault(typed_fid)

    # Swapping row to a different unclaimed authorization inside an apply_frozen_settle wrapper is refused.
    st_s, db_s, claims_s = seed_open_reservation_for_case(case, runtime=rt, settings=stg, initial_credits=300)
    cand_s = handler.parse(case.wire_bytes()).snapshot.candidates[0]
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    with async_v1_answers._swap_store(st_s), async_v1_answers._pinned_wall_time(async_v1.NOW):
        out_o, other_auth = st_s.authorize_gateway_typed(
            workspace_id=async_v1.WORKSPACE_ID, key_hash=claims_s.key_id,
            authorization_id="auth-swap-other-r29", estimate=10, has_credit_candidate=True,
            reservation_usage_type="Credits", model_id=cand_s.model_id, provider=cand_s.provider,
            requested_model_id=cand_s.model_id, candidate_model_ids=[cand_s.model_id],
            region=claims_s.journal_region, endpoint_id=cand_s.endpoint_id,
            candidate_endpoint_ids=[cand_s.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
            app_id="", tags=None, expires_at="2099-01-01T00:00:00Z",
            invocation_nonce="nonce-swap-other-r29", created_at=now_dt,
        )
    assert out_o == "accepted" and other_auth is not None and other_auth.credit_reservation_id is not None
    other_case = async_v1.build_case(
        raw_usage={"input_tokens": 10, "output_tokens": 10}, observed={}, mode="sync",
        authorization_id="auth-swap-other-r29", reservation_id=other_auth.credit_reservation_id,
        invocation_nonce="nonce-swap-other-r29", tag="ctrl:r29_n3_swap",
    )
    op_o = handler.parse(other_case.wire_bytes())
    other_row = handler.intent(op_o, handler.verify(op_o, rt, "settle", async_v1.NOW), handler.price(op_o))
    orig_apply = settle_outbox_apply.apply_frozen_settle
    swapped = [False]

    def _swap_apply(row: Any) -> Any:
        if not swapped[0]:
            swapped[0] = True
            return orig_apply(other_row)
        return orig_apply(row)

    with monkeypatch.context() as mp:
        mp.setattr(settle_outbox_apply, "apply_frozen_settle", _swap_apply)
        with pytest.raises(AssertionError, match="outside request or worker context"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r29_n3_swap", group="fault", raw=case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st_s, db=db_s,
            )
    assert swapped[0] is True

    # Calling handler.enqueue from inside SpannerSettleOutbox.get (wrong call site) is refused as unrecognized.
    st_g, db_g, _ = seed_open_reservation_for_case(a_case, runtime=rt_e, settings=stg_e)
    orig_get = SpannerSettleOutbox.get
    sneaked = [False]
    parsed_a = handler.parse(a_case.wire_bytes())
    row_a = handler.intent(parsed_a, handler.verify(parsed_a, rt_e, "settle", async_v1.NOW), handler.price(parsed_a))

    def _sneak_enqueue(self: Any, auth_id: str, kind: str) -> Any:
        res = orig_get(self, auth_id, kind)
        if not sneaked[0]:
            sneaked[0] = True
            handler.enqueue(self, row_a, float("inf"))
        return res

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "get", _sneak_enqueue)
        with pytest.raises(AssertionError, match="unrecognized"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r29_n3_sneak_enq", group="fault", raw=a_case.wire_bytes(), kind="settle",
                runtime=rt_e, settings=stg_e, synchronous=True, now=async_v1.NOW, store=st_g, db=db_g,
            )
    assert sneaked[0] is True


def test_payout_config_default_materialization_accepted() -> None:
    """Round 30a should-fix 1: omitted authorization payout config compares against production reader defaults."""
    import dataclasses

    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
    from trusted_router.storage_models import GatewayAuthorization, SettleOutboxRow

    all_keys = async_v1_answers._AUTH_PAYOUT_CONFIG_KEYS
    field_defaults = {
        f.name: f.default for f in dataclasses.fields(GatewayAuthorization) if f.name in all_keys
    }
    assert set(field_defaults) == set(all_keys)
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)

    # 1. End-to-end reviewer reproduction: older payload omitting payout config passes on both settle and refund.
    for intent_kind, strip_mode in (
        ("refund", "custom_bps_only"),
        ("settle", "custom_bps_only"),
        ("refund", "all_payout_keys"),
        ("settle", "all_payout_keys"),
    ):
        t_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync",
            tag=f"ctrl:r30_s1_{intent_kind}_{strip_mode}",
        )
        rt, stg = t_case.handler_runtime(), t_case.handler_settings()
        st, db, claims = seed_open_reservation_for_case(t_case, runtime=rt, settings=stg, initial_credits=1_000)
        cand = handler.parse(t_case.wire_bytes()).snapshot.candidates[0]
        other_aid = f"auth-legacy-defaults-{intent_kind}-{strip_mode}"
        with async_v1_answers._swap_store(st), async_v1_answers._pinned_wall_time(async_v1.NOW):
            out, other_auth = st.authorize_gateway_typed(
                workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
                authorization_id=other_aid, estimate=100, has_credit_candidate=True,
                reservation_usage_type="Credits", model_id=cand.model_id, provider=cand.provider,
                requested_model_id=cand.model_id, candidate_model_ids=[cand.model_id],
                region=claims.journal_region, endpoint_id=cand.endpoint_id,
                candidate_endpoint_ids=[cand.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
                app_id="", tags=None, expires_at="2099-01-01T00:00:00Z",
                invocation_nonce=f"nonce-{other_aid}", created_at=now_dt,
            )
            assert out == "accepted" and other_auth is not None and other_auth.credit_reservation_id is not None
            stored_payload = json.loads(db.gateway_authorizations[other_aid]["payload"])
            keys_to_strip = ("custom_model_markup_basis_points",) if strip_mode == "custom_bps_only" else all_keys
            for key in keys_to_strip:
                stored_payload.pop(key, None)
            db.gateway_authorizations[other_aid]["payload"] = json.dumps(stored_payload, sort_keys=True)
            other_row = SettleOutboxRow(
                authorization_id=other_aid, intent_kind=intent_kind, settle_origin="typed",
                actual_cost_micro=50 if intent_kind == "settle" else 0,
                reservation_id=other_auth.credit_reservation_id,
                selected_endpoint_id=cand.endpoint_id, model_id=cand.model_id,
                selected_usage_type="Credits",
                settle_body=json.dumps({
                    "authorization_id": other_aid, "actual_input_tokens": 10, "actual_output_tokens": 10,
                    "request_id": f"req-{other_aid}", "finish_reason": "stop",
                    "status": "success" if intent_kind == "settle" else "error",
                    "elapsed_seconds": 0.1, "selected_model": cand.model_id,
                    "selected_endpoint": cand.endpoint_id,
                }),
                workspace_id=async_v1.WORKSPACE_ID,
            )
            outbox = SpannerSettleOutbox(db, st._param_types)
            outbox.enqueue(other_row)

        def _drain(_ob: Any = outbox, _r: Any = other_row) -> None:
            async_v1_answers._drain_complete_outbox_row(_ob, _r)

        with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_drain):
            rec = async_v1_answers._record_handle_call(
                case_id=f"ctrl_r30_s1_{intent_kind}_{strip_mode}", group="fault",
                raw=t_case.wire_bytes(), kind="settle", runtime=rt, settings=stg,
                synchronous=True, now=async_v1.NOW, store=st, db=db,
            )
        assert rec["status"] == 200 and db.settle_outbox[(other_aid, intent_kind)]["status"] == "done"
        final_payload = json.loads(db.gateway_authorizations[other_aid]["payload"])
        assert final_payload["custom_model_markup_basis_points"] == 0

    # 2. Whole class: synthetic typed (with and without pre payload), reap, and legacy default materialization.
    other_aid = "auth-other-r30-s1"
    scope = async_v1_answers._TargetScope(
        auth_id="auth-target", res_id="res-target", ws_id="ws-1", key_hash="key-1",
        other_gen_ids=frozenset({async_v1.generation_id_for_authorization(other_aid)}),
    )
    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    base_doc = {
        "id": other_aid, "workspace_id": "ws-1", "key_hash": "key-1",
        "settled": True, "finalized_cost_microdollars": 0, "finalization_outcome": "refunded",
    }
    defaults_doc = {**base_doc, **field_defaults}

    def _typed_commit(
        pre_doc: dict[str, Any] | None, post_doc: dict[str, Any], *, owner: str = "typed_finalize",
    ) -> async_v1_answers._ObservedCommit:
        pre_row: dict[str, Any] = {"authorization_id": other_aid, "workspace_id": "ws-1", "key_hash": "key-1"}
        if pre_doc is not None:
            pre_row["payload"] = json.dumps(pre_doc)
        return async_v1_answers._ObservedCommit(
            seq=1, owner=owner, call_actor="worker",
            auth_written=frozenset({other_aid}),
            auth_pre={other_aid: pre_row},
            auth_post={other_aid: {
                "authorization_id": other_aid, "workspace_id": "ws-1", "key_hash": "key-1",
                "payload": json.dumps(post_doc),
            }},
            transitions=(async_v1_answers._SettlementTransition(other_aid, "res-other"),),
            op_kind="typed" if owner == "typed_finalize" else "reap", op_now=t0,
        )

    for owner, outcome in (("typed_finalize", "refunded"), ("typed_finalize", "settled"), ("reap_finalize", "refunded"), ("reap_finalize", "reaped_snapshot")):
        post_d = {**defaults_doc, "finalization_outcome": outcome}
        pre_omitted = {**base_doc, "settled": False, "finalization_outcome": None}
        pre_single = {k: v for k, v in post_d.items() if k != "custom_model_markup_basis_points"}
        pre_single["settled"] = False
        for pre_d in (pre_omitted, pre_single, None):
            async_v1_answers._verify_commit_scope(
                [_typed_commit(pre_d, post_d, owner=owner)],
                scope=scope, case_id=f"r30_s1_ok_{owner}_{outcome}", commit_before=t0, commit_after=t0,
            )
    # Explicit defaults in pre and omitted in post are also equivalent.
    async_v1_answers._verify_commit_scope(
        [_typed_commit({**defaults_doc, "settled": False}, base_doc)],
        scope=scope, case_id="r30_s1_ok_reverse", commit_before=t0, commit_after=t0,
    )
    # Legacy entity authorization omitting payout config and serializing defaults.
    legacy_c = async_v1_answers._ObservedCommit(
        seq=1, owner="typed_finalize", call_actor="worker",
        entity_keys=frozenset({("gateway_authorization", other_aid)}),
        entity_pre={("gateway_authorization", other_aid): (1, t0, json.dumps({**base_doc, "settled": False}))},
        entity_post={("gateway_authorization", other_aid): (2, t0, json.dumps(defaults_doc))},
        transitions=(async_v1_answers._SettlementTransition(other_aid, "res-other"),),
        op_kind="typed", op_now=t0,
    )
    async_v1_answers._verify_commit_scope([legacy_c], scope=scope, case_id="r30_s1_ok_legacy", commit_before=t0, commit_after=t0)

    # 3. Genuine changes on any single payout config key (and null/bool mismatches) stay rejected.
    non_defaults: dict[str, Any] = {
        "app_id": "app-1",
        "app_owner_user_id": "owner-1",
        "app_markup_basis_points": 500,
        "custom_model_id": "cm-1",
        "custom_model_owner_user_id": "cm-owner-1",
        "custom_model_markup_basis_points": 250,
        "user_provided_model_id": "tr-user-model/x",
        "user_model_owner_user_id": "um-owner-1",
    }
    for cfg_key, changed_val in non_defaults.items():
        with pytest.raises(AssertionError, match=f"authorization payout config changed during settle.*{cfg_key}"):
            async_v1_answers._verify_commit_scope(
                [_typed_commit({**base_doc, "settled": False}, {**defaults_doc, cfg_key: changed_val})],
                scope=scope, case_id=f"r30_s1_add_{cfg_key}", commit_before=t0, commit_after=t0,
            )
        with pytest.raises(AssertionError, match=f"authorization payout config changed during settle.*{cfg_key}"):
            async_v1_answers._verify_commit_scope(
                [_typed_commit({**defaults_doc, "settled": False, cfg_key: changed_val}, base_doc)],
                scope=scope, case_id=f"r30_s1_drop_{cfg_key}", commit_before=t0, commit_after=t0,
            )
        if field_defaults[cfg_key] is not None:
            with pytest.raises(AssertionError, match=f"authorization payout config changed during settle.*{cfg_key}"):
                async_v1_answers._verify_commit_scope(
                    [_typed_commit({**defaults_doc, "settled": False, cfg_key: None}, defaults_doc)],
                    scope=scope, case_id=f"r30_s1_null_to_def_{cfg_key}", commit_before=t0, commit_after=t0,
                )
            with pytest.raises(AssertionError, match=f"authorization payout config changed during settle.*{cfg_key}"):
                async_v1_answers._verify_commit_scope(
                    [_typed_commit({**base_doc, "settled": False}, {**defaults_doc, cfg_key: None})],
                    scope=scope, case_id=f"r30_s1_omit_to_null_{cfg_key}", commit_before=t0, commit_after=t0,
                )
    for bps_key in ("app_markup_basis_points", "custom_model_markup_basis_points"):
        with pytest.raises(AssertionError, match=f"authorization payout config changed during settle.*{bps_key}"):
            async_v1_answers._verify_commit_scope(
                [_typed_commit({**base_doc, "settled": False}, {**defaults_doc, bps_key: False})],
                scope=scope, case_id=f"r30_s1_bool_{bps_key}", commit_before=t0, commit_after=t0,
            )


def test_slot_release_bound_to_active_apply_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 30a should-fix 2: user-model slot release is bound to the authorization entering apply_frozen_settle."""
    import functools
    from unittest.mock import Mock

    from tests import test_settle_outbox_apply as apply_tests
    from trusted_router.custom_model_billing import (
        USER_MODEL_ID_SETTLE_FIELD,
        USER_MODEL_OWNER_SETTLE_FIELD,
        USER_MODEL_PAYOUT_SETTLE_FIELD,
    )
    from trusted_router.services import settle_outbox_drain
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
    from trusted_router.storage_gcp_user_models import _USER_MODEL_SLOT_KIND

    def _setup_two(*, tag: str, a_reaped: bool = False) -> tuple[Any, Any, Any, Any, Any, Any, Any, Any, SpannerSettleOutbox, str, str]:
        t_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag=tag)
        rt, stg = t_case.handler_runtime(), t_case.handler_settings()
        st, db, claims = seed_open_reservation_for_case(t_case, runtime=rt, settings=stg, initial_credits=apply_tests.TOTAL_CREDIT * 2)
        with async_v1_answers._swap_store(st), async_v1_answers._pinned_wall_time(async_v1.NOW):
            auth_a = apply_tests._typed_user_model_authorization(st, workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id)
            out_b, auth_b = st.authorize_gateway_typed(
                workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
                authorization_id="auth-um-b-r30",
                estimate=apply_tests.ESTIMATE, has_credit_candidate=True, reservation_usage_type="Credits",
                model_id=apply_tests.USER_MODEL_ID, provider="trustedrouter",
                requested_model_id=apply_tests.USER_MODEL_ID, candidate_model_ids=[apply_tests.USER_MODEL_ID],
                region="us", endpoint_id=apply_tests.USER_MODEL_ENDPOINT_ID,
                candidate_endpoint_ids=[apply_tests.USER_MODEL_ENDPOINT_ID],
                idempotency_key="typed-user-model-payout-b", idempotency_fingerprint="typed-user-model-payout-b-fp",
                user_provided_model_id=apply_tests.USER_MODEL_ID, user_provided_model_revision=3,
                user_model_prompt_price_microdollars_per_m=2_000_000,
                user_model_completion_price_microdollars_per_m=3_000_000,
                user_model_owner_user_id="owner-user-model-payout",
                expires_at="2099-01-01T00:00:00Z",
            )
            assert out_b == "accepted" and auth_b is not None and auth_a.id != auth_b.id
            body_a = {
                "authorization_id": auth_a.id, "actual_input_tokens": 1_000, "actual_output_tokens": 2_000,
                "request_id": f"req-{auth_a.id}", "finish_reason": "stop", "status": "success",
                "elapsed_seconds": 0.2, "selected_model": apply_tests.USER_MODEL_ID,
                "selected_endpoint": apply_tests.USER_MODEL_ENDPOINT_ID,
                USER_MODEL_PAYOUT_SETTLE_FIELD: 5_600,
                USER_MODEL_OWNER_SETTLE_FIELD: "owner-user-model-payout",
                USER_MODEL_ID_SETTLE_FIELD: apply_tests.USER_MODEL_ID,
            }
            row_a = apply_tests._row(
                auth_a, cost=8_000,
                endpoint_id=apply_tests.USER_MODEL_ENDPOINT_ID,
                model_id=apply_tests.USER_MODEL_ID,
                settle_body=json.dumps(body_a),
            )
            outbox = SpannerSettleOutbox(db, st._param_types)
            outbox.enqueue(row_a)
            assert st.acquire_user_model_slot(apply_tests.USER_MODEL_ID, auth_a.id, limit=4, ttl_seconds=300) is True
            assert st.acquire_user_model_slot(apply_tests.USER_MODEL_ID, auth_b.id, limit=4, ttl_seconds=300) is True
        if a_reaped:
            arow = db.gateway_authorizations[auth_a.id]
            arow["settled"] = True
            arow["finalization_outcome"] = "reaped_snapshot"
            apay = json.loads(arow["payload"])
            apay["settled"] = True
            apay["finalization_outcome"] = "reaped_snapshot"
            arow["payload"] = json.dumps(apay)
        slot_a = f"{apply_tests.USER_MODEL_ID}#{auth_a.id}"
        slot_b = f"{apply_tests.USER_MODEL_ID}#{auth_b.id}"
        assert auth_b.id in db.gateway_authorizations
        return t_case, rt, stg, st, db, auth_a, auth_b, row_a, outbox, slot_a, slot_b

    # 1. Reviewer reproduction and whole-class negative controls: worker on A cannot release B's slot or release outside line 298.
    orig_apply_typed = settle_outbox_apply._apply_typed
    orig_rel_safely = settle_outbox_apply._release_user_model_slot_safely
    orig_get_auth = SpannerStore.get_gateway_authorization
    for bad_mode in (
        "release_b_via_helper_wrapper",
        "release_b_after_apply",
        "release_b_inside_apply_typed",
        "release_b_direct_no_apply",
        "release_a_from_apply_typed",
        "release_a_after_apply",
        "release_a_on_reaped_early_return",
        "get_auth_returns_b",
        "double_release_slot",
        "double_release_safely",
    ):
        t_case, rt, stg, st, db, auth_a, auth_b, row_a, outbox, _slot_a, slot_b = _setup_two(
            tag=f"ctrl:r30_s2_bad_{bad_mode}", a_reaped=(bad_mode == "release_a_on_reaped_early_return"),
        )
        fired = [False]

        def _wrap_apply_typed(row: Any, auth: Any, *args: Any, _m: str = bad_mode, _aa: Any = auth_a, _ab: Any = auth_b, _f: list[bool] = fired, **kwargs: Any) -> str:
            res = orig_apply_typed(row, auth, *args, **kwargs)
            if getattr(row, "authorization_id", None) == _aa.id:
                if _m == "release_b_inside_apply_typed":
                    _f[0] = True
                    settle_outbox_apply._release_user_model_slot_safely(_ab)
                elif _m == "release_a_from_apply_typed":
                    _f[0] = True
                    settle_outbox_apply._release_user_model_slot_safely(_aa)
            return res

        def _wrap_rel_safely(auth: Any, _m: str = bad_mode, _aa: Any = auth_a, _ab: Any = auth_b, _f: list[bool] = fired) -> None:
            if getattr(auth, "id", None) == _aa.id and not _f[0]:
                if _m == "release_b_via_helper_wrapper":
                    _f[0] = True
                    settle_outbox_apply._release_user_model_slot_safely(_ab)
                elif _m == "double_release_slot":
                    _f[0] = True
                    orig_rel_safely(auth)
                    orig_rel_safely(auth)
                    return
                elif _m == "double_release_safely":
                    _f[0] = True
                    orig_rel_safely(auth)
                    settle_outbox_apply._release_user_model_slot_safely(auth)
                    return
            orig_rel_safely(auth)

        def _wrap_get_auth(self: Any, authorization_id: str, _st: Any = st, _m: str = bad_mode, _aa: Any = auth_a, _ab: Any = auth_b, _f: list[bool] = fired) -> Any:
            res = orig_get_auth(self, authorization_id)
            if self is _st and authorization_id == _aa.id:
                if _m == "release_a_on_reaped_early_return" and res is not None:
                    _f[0] = True
                    settle_outbox_apply._release_user_model_slot_safely(res)
                elif _m == "get_auth_returns_b":
                    _f[0] = True
                    return _ab
            return res

        def _post_insert(_ob: Any = outbox, _ra: Any = row_a, _aa: Any = auth_a, _ab: Any = auth_b, _m: str = bad_mode, _f: list[bool] = fired) -> None:
            if _m == "release_b_direct_no_apply":
                _f[0] = True
                with async_v1_answers._booking_actor("worker"):
                    settle_outbox_apply._release_user_model_slot_safely(_ab)
                return
            if _m in ("release_a_on_reaped_early_return", "get_auth_returns_b"):
                with async_v1_answers._booking_actor("worker"):
                    persisted = _ob.get(_ra.authorization_id, _ra.intent_kind)
                    assert persisted is not None
                    settle_outbox_apply.apply_frozen_settle(persisted)
                return
            async_v1_answers._drain_complete_outbox_row(_ob, _ra)
            if _m == "release_b_after_apply":
                _f[0] = True
                with async_v1_answers._booking_actor("worker"):
                    settle_outbox_apply._release_user_model_slot_safely(_ab)
            elif _m == "release_a_after_apply":
                _f[0] = True
                with async_v1_answers._booking_actor("worker"):
                    settle_outbox_apply._release_user_model_slot_safely(_aa)

        with (
            monkeypatch.context() as mp,
            async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_post_insert),
        ):
            if bad_mode in ("release_b_inside_apply_typed", "release_a_from_apply_typed"):
                mp.setattr(settle_outbox_apply, "_apply_typed", functools.wraps(orig_apply_typed)(_wrap_apply_typed))
            if bad_mode in ("release_b_via_helper_wrapper", "double_release_slot", "double_release_safely"):
                mp.setattr(settle_outbox_apply, "_release_user_model_slot_safely", _wrap_rel_safely)
            if bad_mode in ("release_a_on_reaped_early_return", "get_auth_returns_b"):
                mp.setattr(SpannerStore, "get_gateway_authorization", _wrap_get_auth)
            if bad_mode == "get_auth_returns_b":
                # _reconstruct_frozen_settle now rejects auth.id != row.authorization_id before slot release;
                # verify that guard leaves slot_b intact, then bypass reconstruction so the checker's own
                # slot-release binding guard is still exercised on apply_frozen_settle's mismatched auth local.
                assert settle_outbox_apply._reconstruct_frozen_settle(auth_b, row_a) is None
                orig_recon = settle_outbox_apply._reconstruct_frozen_settle
                mp.setattr(
                    settle_outbox_apply,
                    "_reconstruct_frozen_settle",
                    lambda auth, row, parsed=None, _aa=auth_a, _or=orig_recon: _or(
                        _aa if row.authorization_id == _aa.id else auth, row, parsed=parsed,
                    ),
                )
                mp.setattr(
                    settle_outbox_apply,
                    "_apply_typed",
                    lambda row, *a, _aa=auth_a, _oa=orig_apply_typed, **kw: (
                        settle_outbox_apply.ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
                        if getattr(row, "authorization_id", None) == _aa.id
                        else _oa(row, *a, **kw)
                    ),
                )
            with pytest.raises(AssertionError, match="user_model_slot"):
                async_v1_answers._record_handle_call(
                    case_id=f"ctrl_r30_s2_bad_{bad_mode}", group="fault",
                    raw=t_case.wire_bytes(), kind="settle", runtime=rt, settings=stg,
                    synchronous=True, now=async_v1.NOW, store=st, db=db,
                )
        assert fired[0] is True, bad_mode
        if bad_mode.startswith("release_b_"):
            assert (_USER_MODEL_SLOT_KIND, slot_b) not in db.rows, bad_mode

    # 2. Positive controls: draining A (direct, via drain alias, or under Mock wrappers) releases only A and keeps B.
    for ok_mode in ("direct", "drain_alias", "wrapped_helpers"):
        t_case, rt, stg, st, db, auth_a, _auth_b, row_a, outbox, slot_a, slot_b = _setup_two(tag=f"ctrl:r30_s2_ok_{ok_mode}")

        def _post_ok(_ob: Any = outbox, _ra: Any = row_a, _m: str = ok_mode) -> None:
            if _m == "drain_alias":
                persisted = _ob.get(_ra.authorization_id, _ra.intent_kind)
                assert persisted is not None
                with async_v1_answers._booking_actor("worker"), async_v1_answers._observe_followups():
                    assert _ob._claim_one(persisted, owner="drain", lease_until="2099-01-01T00:00:00Z") is True
                    claimed = replace(persisted, lease_owner="drain", leased_until="2099-01-01T00:00:00Z")
                    outcome = settle_outbox_drain.apply_frozen_settle(claimed)
                    settle_outbox_drain._resolve_row(_ob, claimed, outcome, error_note=None)
                return
            async_v1_answers._drain_complete_outbox_row(_ob, _ra)

        with (
            monkeypatch.context() as mp,
            async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_post_ok),
        ):
            if ok_mode == "wrapped_helpers":
                mp.setattr(settle_outbox_apply, "apply_frozen_settle", Mock(wraps=settle_outbox_apply.apply_frozen_settle))
                mp.setattr(settle_outbox_apply, "_release_user_model_slot_safely", Mock(wraps=settle_outbox_apply._release_user_model_slot_safely))
            rec = async_v1_answers._record_handle_call(
                case_id=f"ctrl_r30_s2_ok_{ok_mode}", group="fault",
                raw=t_case.wire_bytes(), kind="settle", runtime=rt, settings=stg,
                synchronous=True, now=async_v1.NOW, store=st, db=db,
            )
        assert rec["status"] == 200, ok_mode
        assert (_USER_MODEL_SLOT_KIND, slot_a) not in db.rows, ok_mode
        assert (_USER_MODEL_SLOT_KIND, slot_b) in db.rows, ok_mode

    # 3. Synthetic _SlotReleaseInfo requires apply_authorization_id matching authorization_id.
    syn_slot = f"{apply_tests.USER_MODEL_ID}#auth-b"
    syn_scope = async_v1_answers._TargetScope(
        auth_id="auth-target", res_id="res-target",
        other_gen_ids=frozenset({async_v1.generation_id_for_authorization("auth-b")}),
    )
    for apply_aid, want in ((None, False), ("auth-a", False), ("auth-b", True)):
        syn_c = async_v1_answers._ObservedCommit(
            seq=1, owner=async_v1_answers._USER_MODEL_SLOT_RELEASE_OWNER, call_actor="worker",
            entity_keys=frozenset({(_USER_MODEL_SLOT_KIND, syn_slot)}),
            other_writes=(("tr_entities", _USER_MODEL_SLOT_KIND, syn_slot),),
            slot_release=async_v1_answers._SlotReleaseInfo(
                authorization_id="auth-b", model_id=apply_tests.USER_MODEL_ID, slot_id=syn_slot,
                stored_model_id=apply_tests.USER_MODEL_ID, writes_exact=True,
                apply_authorization_id=apply_aid,
            ),
        )
        assert async_v1_answers._is_valid_unrelated_slot_release(syn_c, syn_scope) is want, apply_aid


def test_outbox_enqueue_refresh_allows_only_reservation_and_origin_on_pending() -> None:
    """Round 30b should-fix 1: outbox_enqueue pending refreshes may update reservation_id and settle_origin only."""
    from trusted_router.storage_gcp_settle_outbox import ENQ_REFRESHED, SpannerSettleOutbox
    from trusted_router.storage_models import SettleOutboxRow

    prior_iso = "2026-10-05T00:00:00Z"
    expired_lease_iso = "2026-10-06T00:00:00Z"
    t0 = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    now_iso = "2026-10-06T00:00:01Z"

    # 1. End-to-end production refresh_txn updating both reservation_id and settle_origin (unleased and expired lease).
    for leased_until in (None, expired_lease_iso):
        t_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:r30_s3")
        rt, stg = t_case.handler_runtime(), t_case.handler_settings()
        st, db, _ = seed_open_reservation_for_case(t_case, runtime=rt, settings=stg)
        other_aid = "auth-refresh-r30"
        old_rid = "res-refresh-old-r30"
        new_rid = "res-refresh-new-r30"
        db.reservations[new_rid] = {
            "reservation_id": new_rid, "authorization_id": other_aid, "workspace_id": async_v1.WORKSPACE_ID,
            "key_hash": async_v1.KEY_ID, "settled": True, "actual_micro": 0,
            "credit_reserved_micro": 0, "key_reserved_micro": 0, "terminal_at": prior_iso,
        }
        db.settle_outbox[(other_aid, "settle")] = {
            "authorization_id": other_aid, "intent_kind": "settle", "settle_origin": "legacy",
            "reservation_id": old_rid, "actual_cost_micro": 10,
            "selected_endpoint_id": "test-provider/test-model@test-provider/prepaid",
            "model_id": "test-provider/test-model", "selected_usage_type": "Credits", "settle_body": "{}",
            "status": "pending", "attempts": 0, "last_error": None,
            "lease_owner": "old-worker" if leased_until else None, "leased_until": leased_until,
            "created_at": prior_iso, "next_attempt_at": prior_iso, "updated_at": prior_iso,
            "terminal_at": None, "async_version": None, "workspace_id": async_v1.WORKSPACE_ID,
            "snapshot_hash": None, "payload_hash": None,
        }
        refreshed_row = SettleOutboxRow(
            authorization_id=other_aid, intent_kind="settle", settle_origin="typed",
            reservation_id=new_rid, actual_cost_micro=25,
            selected_endpoint_id="test-provider/test-model@test-provider/prepaid",
            model_id="test-provider/test-model", selected_usage_type="Credits",
            settle_body='{"updated":true}', workspace_id=async_v1.WORKSPACE_ID,
        )
        outbox = SpannerSettleOutbox(db, st._param_types)
        results: list[str] = []

        def _do_refresh(_ob: Any = outbox, _r: Any = refreshed_row, _res: list[str] = results) -> None:
            with async_v1_answers._booking_actor("worker"):
                _res.append(_ob.enqueue(_r))

        with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=_do_refresh):
            rec = async_v1_answers._record_handle_call(
                case_id="ctrl_r30_s3_e2e", group="fault", raw=t_case.wire_bytes(), kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
            )
        assert rec["status"] == 200 and results == [ENQ_REFRESHED]
        stored = db.settle_outbox[(other_aid, "settle")]
        assert stored["reservation_id"] == new_rid and stored["settle_origin"] == "typed"
        assert db.reservations[new_rid]["terminal_at"] is None

    # 2. Target-row refresh and None <-> str reservation_id changes pass both validators.
    base_row = {
        "authorization_id": "a2", "intent_kind": "settle", "settle_origin": "legacy",
        "reservation_id": "r-old", "status": "pending", "attempts": 0, "actual_cost_micro": 10,
        "lease_owner": None, "leased_until": None, "created_at": prior_iso, "updated_at": prior_iso,
        "async_version": None, "workspace_id": "ws-1",
    }
    scope = async_v1_answers._TargetScope(auth_id="a1", res_id="r1", gen_id="g1")
    empty_db = SimpleNamespace(gateway_authorizations={}, reservations={}, generation_records={})

    for pre_rid, post_rid in ((None, "r-new"), ("r-old", None), ("r-old", "r-new")):
        c_ok = async_v1_answers._ObservedCommit(
            seq=1, owner="outbox_enqueue", call_actor="worker",
            outbox_written=frozenset({("a2", "settle")}),
            outbox_pre={("a2", "settle"): {**base_row, "reservation_id": pre_rid}},
            outbox_post={("a2", "settle"): {**base_row, "reservation_id": post_rid, "settle_origin": "typed", "updated_at": now_iso}},
        )
        async_v1_answers._verify_outbox_transitions([c_ok], auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None, case_id="r30_s3_rid", scope=scope)
        async_v1_answers._verify_retention_timestamps(empty_db, auth_id="a1", res_id="r1", commit_before=t0, commit_after=t0, case_id="r30_s3_rid", scope=scope, commits=[c_ok])

    tgt_pre = {**base_row, "authorization_id": "a1"}
    tgt_post = {**tgt_pre, "reservation_id": "r1-new", "settle_origin": "typed", "updated_at": now_iso}
    c_tgt = async_v1_answers._ObservedCommit(
        seq=1, owner="outbox_enqueue", call_actor="worker",
        outbox_written=frozenset({("a1", "settle")}),
        outbox_pre={("a1", "settle"): tgt_pre},
        outbox_post={("a1", "settle"): tgt_post},
    )
    async_v1_answers._verify_outbox_transitions([c_tgt], auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None, case_id="r30_s3_tgt", scope=scope)

    # 3. Negative controls: non-pending status, status transition, active lease, disallowed columns, and other owners.
    for pre_st, post_st, post_delta in (
        ("done", "done", {"reservation_id": "r-new"}),
        ("dead", "dead", {"settle_origin": "typed"}),
        ("release_approved", "release_approved", {"reservation_id": "r-new"}),
        ("done", "done", {"actual_cost_micro": 20}),
        ("pending", "dead", {"reservation_id": "r-new"}),
        ("pending", "done", {"settle_origin": "typed"}),
        ("pending", "pending", {"lease_owner": "w1"}),
        ("pending", "pending", {"leased_until": "2099-01-01T00:00:00Z"}),
        ("pending", "pending", {"created_at": now_iso}),
        ("pending", "pending", {"async_version": 1}),
        ("pending", "pending", {"workspace_id": "ws-other"}),
        ("pending", "pending", {"authorization_id": "a-other"}),
        ("pending", "pending", {"intent_kind": "refund"}),
    ):
        c_bad = async_v1_answers._ObservedCommit(
            seq=1, owner="outbox_enqueue", call_actor="worker",
            outbox_written=frozenset({("a2", "settle")}),
            outbox_pre={("a2", "settle"): {**base_row, "status": pre_st}},
            outbox_post={("a2", "settle"): {**base_row, "status": post_st, "updated_at": now_iso, **post_delta}},
        )
        with pytest.raises(AssertionError):
            async_v1_answers._verify_outbox_transitions([c_bad], auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None, case_id="r30_s3_bad", scope=scope)

    for active_lease in (now_iso, "2099-01-01T00:00:00Z"):
        c_leased = async_v1_answers._ObservedCommit(
            seq=1, owner="outbox_enqueue", call_actor="worker",
            outbox_written=frozenset({("a2", "settle")}),
            outbox_pre={("a2", "settle"): {**base_row, "leased_until": active_lease}},
            outbox_post={("a2", "settle"): {**base_row, "leased_until": active_lease, "reservation_id": "r-new", "updated_at": now_iso}},
        )
        with pytest.raises(AssertionError, match="leased"):
            async_v1_answers._verify_outbox_transitions([c_leased], auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None, case_id="r30_s3_leased", scope=scope)

    other_owners = (
        "tr_async_settle_enqueue", "tr_async_refund_enqueue", "async_settle_enqueue",
        "outbox_claim", "outbox_release_claim", "outbox_park", "outbox_mark",
        "outbox_attach_refill", "outbox_claim_refill", "outbox_resolve_refill",
        "typed_finalize", "leased_finalize",
    )
    for owner in other_owners:
        for col, new_val in (("reservation_id", "r-new"), ("settle_origin", "typed")):
            extra = {"status": "done", "attempts": 1} if owner in ("outbox_mark", "typed_finalize", "leased_finalize") else {}
            if owner == "outbox_release_claim":
                extra = {"lease_owner": None, "leased_until": None}
            c_other = async_v1_answers._ObservedCommit(
                seq=1, owner=owner, call_actor="worker",
                outbox_written=frozenset({("a2", "settle")}),
                outbox_pre={("a2", "settle"): dict(base_row)},
                outbox_post={("a2", "settle"): {**base_row, **extra, col: new_val}},
            )
            with pytest.raises(AssertionError, match=col):
                async_v1_answers._verify_outbox_transitions([c_other], auth_id="a1", res_id="r1", kind="settle", extracted_outbox=None, case_id=f"r30_s3_{owner}_{col}", scope=scope)


def test_retry_callback_must_actually_execute_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 30b nit 1: retry identity belongs only to the callback that actually invokes the attempt callback on its txn."""
    import functools
    from unittest.mock import Mock

    from google.api_core.exceptions import Aborted

    from tests.fakes.spanner import FakeAborted, FakeSpannerDatabase, make_fake_store
    from trusted_router.storage_gcp_io import run_in_transaction_with_retry

    monkeypatch.setattr(storage_gcp_io.time, "sleep", lambda _s: None)
    orig_run = FakeSpannerDatabase.run_in_transaction
    orig_try = FakeSpannerDatabase._try_commit

    def _write_note(tx: Any, note_id: str) -> None:
        tx.pending_writes.append(("insert_entity_dml", "note", note_id, "{}", None))

    def _notes(commits: list[Any]) -> dict[str, bool]:
        return {eid: c.independent for c in commits for ek, eid in c.entity_keys if ek == "note"}

    # 1. Reviewer reproduction and whole-class stray callbacks before the real attempt-2 callback.
    st, db = make_fake_store(request_record_write_mode="typed")
    commits: list[Any] = []
    aborted = [False]
    strays_ran = [False]
    logged_names: list[str] = []
    seq = [0]

    def _ignore_fn(_f: Any, tx: Any) -> None:
        _write_note(tx, "stray_partial")

    def _wrap_run_a2(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if self is db and aborted[0] and not strays_ran[0]:
            strays_ran[0] = True

            def _stray_name(tx: Any) -> None:
                logged_names.append(getattr(fn, "__name__", ""))
                _write_note(tx, "stray_name")

            @functools.wraps(fn)
            def _stray_wraps(tx: Any) -> None:
                _write_note(tx, "stray_wraps")

            def _stray_dead(tx: Any) -> None:
                if False:
                    fn(tx)
                _write_note(tx, "stray_dead")

            def _stray_fake_tx(tx: Any) -> None:
                fn(SimpleNamespace(db=db, run_id=tx.run_id, pending_writes=[], rolled_back=False, rollback=lambda: None))
                _write_note(tx, "stray_fake_tx")

            def _stray_nested(tx: Any) -> None:
                orig_run(db, lambda inner: fn(inner))
                _write_note(tx, "stray_nested")

            for stray in (
                _stray_name,
                _stray_wraps,
                _stray_dead,
                functools.partial(_ignore_fn, fn),
                Mock(wraps=fn, side_effect=lambda tx: _write_note(tx, "stray_mock_se")),
                _stray_fake_tx,
                _stray_nested,
            ):
                orig_run(self, stray)
            # Real callback wrapped transparently still receives attempt-2 identity.
            return orig_run(self, lambda tx: fn(Mock(wraps=tx)), *args, **kwargs)
        return orig_run(self, fn, *args, **kwargs)

    def _abort_first(self: Any, txn: Any) -> bool:
        if self is db and not aborted[0] and any(op[2] == "intended_1" for op in txn.pending_writes):
            aborted[0] = True
            raise Aborted("retry")
        return orig_try(self, txn)

    def _tx_body(tx: Any) -> None:
        seq[0] += 1
        _write_note(tx, f"intended_{seq[0]}")

    with (
        monkeypatch.context() as mp,
        async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
        async_v1_answers._independent_transaction(),
    ):
        mp.setattr(FakeSpannerDatabase, "run_in_transaction", _wrap_run_a2)
        mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_first)
        run_in_transaction_with_retry(db, _tx_body)
    got = _notes(commits)
    assert logged_names == ["_tx_body"]
    assert got == {
        "stray_name": False,
        "stray_wraps": False,
        "stray_dead": False,
        "stray_partial": False,
        "stray_mock_se": False,
        "stray_fake_tx": False,
        "intended_3": False,
        "stray_nested": False,
        "intended_4": True,
    }, got

    # 2. Attempt-1 stray before fn and nested run before fn inside wrapper cannot steal attempt-1 claim.
    for mode in ("stray_a1", "pre_nested_a1"):
        st2, db2 = make_fake_store(request_record_write_mode="typed")
        c2: list[Any] = []
        done2 = [False]

        def _wrap_a1(self: Any, fn: Any, *args: Any, _db: Any = db2, _m: str = mode, _d: list[bool] = done2, **kwargs: Any) -> Any:
            if self is _db and not _d[0]:
                _d[0] = True
                if _m == "stray_a1":
                    orig_run(self, lambda tx: _write_note(tx, "stray_a1") if getattr(fn, "__name__", None) else None)
                    return orig_run(self, fn, *args, **kwargs)
                return orig_run(self, lambda tx: (_db.run_in_transaction(lambda inner: _write_note(inner, "pre_nested")), fn(tx))[1], *args, **kwargs)
            return orig_run(self, fn, *args, **kwargs)

        with (
            monkeypatch.context() as mp,
            async_v1_answers._observe_money_bookings(target_store=st2, target_db=db2, commits=c2),
            async_v1_answers._independent_transaction(),
        ):
            mp.setattr(FakeSpannerDatabase, "run_in_transaction", _wrap_a1)
            run_in_transaction_with_retry(db2, lambda tx: _write_note(tx, "intended"))
        assert _notes(c2) == {("stray_a1" if mode == "stray_a1" else "pre_nested"): False, "intended": True}, (mode, _notes(c2))

    # 3. Wrapper swallowing an exception from fn, and inner OCC retry skipping fn on the second txn, do not get claim.
    st3, db3 = make_fake_store(request_record_write_mode="typed")
    c3: list[Any] = []
    ab3 = [False]

    def _wrap_swallow(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if self is db3 and ab3[0]:
            def _swallow(tx: Any) -> None:
                try:
                    fn(tx)
                except RuntimeError:
                    pass
                _write_note(tx, "stray_swallow")
            return orig_run(self, _swallow, *args, **kwargs)
        return orig_run(self, fn, *args, **kwargs)

    def _abort_3(self: Any, txn: Any) -> bool:
        if self is db3 and not ab3[0] and any(op[2] == "a1" for op in txn.pending_writes):
            ab3[0] = True
            raise Aborted("retry")
        return orig_try(self, txn)

    def _tx3(tx: Any) -> None:
        if ab3[0]:
            raise RuntimeError("boom")
        _write_note(tx, "a1")

    with (
        monkeypatch.context() as mp,
        async_v1_answers._observe_money_bookings(target_store=st3, target_db=db3, commits=c3),
        async_v1_answers._independent_transaction(),
    ):
        mp.setattr(FakeSpannerDatabase, "run_in_transaction", _wrap_swallow)
        mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_3)
        run_in_transaction_with_retry(db3, _tx3)
    assert _notes(c3) == {"stray_swallow": False}

    st4, db4 = make_fake_store(request_record_write_mode="typed")
    c4: list[Any] = []
    inner_n = [0]

    def _wrap_inner_skip(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if self is db4:
            def _cb(tx: Any) -> None:
                inner_n[0] += 1
                if inner_n[0] == 1:
                    fn(tx)
                    return
                _write_note(tx, "stray_inner2")
            return orig_run(self, _cb, *args, **kwargs)
        return orig_run(self, fn, *args, **kwargs)

    def _occ_once(self: Any, txn: Any) -> bool:
        if self is db4 and inner_n[0] == 1:
            return False
        return orig_try(self, txn)

    with (
        monkeypatch.context() as mp,
        async_v1_answers._observe_money_bookings(target_store=st4, target_db=db4, commits=c4),
        async_v1_answers._independent_transaction(),
    ):
        mp.setattr(FakeSpannerDatabase, "run_in_transaction", _wrap_inner_skip)
        mp.setattr(FakeSpannerDatabase, "_try_commit", _occ_once)
        run_in_transaction_with_retry(db4, lambda tx: _write_note(tx, "inner1"))
    assert _notes(c4) == {"stray_inner2": False}

    # 4. _ENQUEUE_SCOPE rejects stray on attempt 2 (even with transaction_tag), while real callback and inner FakeAborted retry pass.
    st5, db5 = make_fake_store(request_record_write_mode="typed")
    c5: list[Any] = []
    ab5 = [False]
    stray5 = [False]
    inner5 = [0]

    def _wrap_enq(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if self is db5 and ab5[0] and not stray5[0]:
            stray5[0] = True
            orig_run(self, lambda tx: (_write_note(tx, "stray_enq"), getattr(fn, "__name__", ""))[0], transaction_tag="tr_async_settle_enqueue")
        return orig_run(self, fn, *args, **kwargs)

    def _abort5(self: Any, txn: Any) -> bool:
        if self is db5 and not ab5[0] and any(op[2] == "enq_real" for op in txn.pending_writes):
            assert txn.owner == "tr_async_settle_enqueue"
            ab5[0] = True
            raise Aborted("retry")
        return orig_try(self, txn)

    def _tx5(tx: Any) -> None:
        if ab5[0] and inner5[0] == 0:
            inner5[0] += 1
            raise FakeAborted("inner")
        _write_note(tx, "enq_real")

    with (
        monkeypatch.context() as mp,
        async_v1_answers._observe_money_bookings(target_store=st5, target_db=db5, commits=c5),
        async_v1_answers._observe_money_bookings(target_store=st4, target_db=db4, commits=[]),
        async_v1_answers._request_handler_scope(),
        async_v1_answers._ENQUEUE_SCOPE.bind(async_v1_answers._ScopedClaim()),
    ):
        mp.setattr(FakeSpannerDatabase, "run_in_transaction", _wrap_enq)
        mp.setattr(FakeSpannerDatabase, "_try_commit", _abort5)
        run_in_transaction_with_retry(db5, _tx5, transaction_tag="tr_async_settle_enqueue")
    assert {eid: c.owner for c in c5 for ek, eid in c.entity_keys if ek == "note"} == {
        "stray_enq": None,
        "enq_real": "tr_async_settle_enqueue",
    }


def test_call_site_attribution_independent_of_debug_ranges_and_bytecode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 30b nit 2: call-site attribution works under -X no_debug_ranges and in-memory exec without bytecode inspection."""
    import dis
    import inspect
    import os
    import subprocess
    import sys

    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    typed_fid = "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback"

    # 1. Subprocess under -X no_debug_ranges covers unchanged production calls, exec replacements, retry, slot release, and negative controls.
    probe = r"""
import inspect, json, sys, datetime as dt
from unittest.mock import patch
from google.api_core.exceptions import Aborted
from tests import test_settle_outbox_apply as apply_tests
from tests.fakes.spanner import FakeSpannerDatabase, make_fake_store
from tests.settle_budget_clock import pinned_settle_handler_budgets
from tests.terminal_corpus import async_v1, async_v1_answers
from tests.terminal_corpus._async_v1_test_helpers import seed_open_reservation_for_case
from trusted_router import storage_gcp_io
from trusted_router.custom_model_billing import (
    USER_MODEL_ID_SETTLE_FIELD, USER_MODEL_OWNER_SETTLE_FIELD, USER_MODEL_PAYOUT_SETTLE_FIELD,
)
from trusted_router.services import async_settle_handler as handler, settle_outbox_apply
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_gcp_io import run_in_transaction_with_retry
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

# As conftest does for the tests: no handoff budget is spent by a busy machine.
budgets = pinned_settle_handler_budgets()
budgets.__enter__()

typed_fid = "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback"
leased_fid = "finish_leased_paid_settle_finalizes"

# Unchanged production calls (sync typed, sync leased, async enqueue).
assert async_v1_answers.record_storage_fault(typed_fid)["booked_by"] == "request"
assert async_v1_answers.record_storage_fault(leased_fid)["booked_by"] == "request"
enq_rec = async_v1_answers.record_storage_fault("outbox_enqueue_commit_elapsed_499ms")
assert enq_rec["status"] == 202 and enq_rec["handoff"] == "outbox"

# Outer retry + sleep replay negative control.
st, db = make_fake_store(request_record_write_mode="typed")
commits = []
saved = []
aborted = [False]
orig_run = FakeSpannerDatabase.run_in_transaction
orig_try = FakeSpannerDatabase._try_commit
def write_note(tx, nid):
    tx.pending_writes.append(("insert_entity_dml", "note", nid, "{}", None))
def cap(_rid, fn, _tag):
    if not saved and fn is not None:
        saved.append(fn)
def abort_once(self, txn):
    if self is db and not aborted[0] and any(op[2] == "n1" for op in txn.pending_writes):
        aborted[0] = True
        raise Aborted("retry")
    return orig_try(self, txn)
def sleep_replay(_s):
    if saved:
        orig_run(db, saved[0])
step = [0]
def tx_fn(tx):
    step[0] += 1
    write_note(tx, f"n{step[0]}")
with (
    db.on_transaction_run(cap),
    async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
    async_v1_answers._independent_transaction(),
    patch.object(FakeSpannerDatabase, "_try_commit", abort_once),
    patch.object(storage_gcp_io.time, "sleep", sleep_replay),
):
    run_in_transaction_with_retry(db, tx_fn)
got = {eid: c.independent for c in commits for ek, eid in c.entity_keys if ek == "note"}
assert got == {"n2": False, "n3": True}, got

# User-model worker slot release.
t_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:r30_nodbg_slot")
rt, stg = t_case.handler_runtime(), t_case.handler_settings()
st_u, db_u, claims_u = seed_open_reservation_for_case(t_case, runtime=rt, settings=stg, initial_credits=apply_tests.TOTAL_CREDIT)
with async_v1_answers._swap_store(st_u), async_v1_answers._pinned_wall_time(async_v1.NOW):
    oa = apply_tests._typed_user_model_authorization(st_u, workspace_id=async_v1.WORKSPACE_ID, key_hash=claims_u.key_id)
    orow = apply_tests._row(
        oa, cost=8_000, endpoint_id=apply_tests.USER_MODEL_ENDPOINT_ID, model_id=apply_tests.USER_MODEL_ID,
        settle_body=json.dumps({
            "authorization_id": oa.id, "actual_input_tokens": 1_000, "actual_output_tokens": 2_000,
            "request_id": f"req-{oa.id}", "finish_reason": "stop", "status": "success",
            "elapsed_seconds": 0.2, "selected_model": apply_tests.USER_MODEL_ID,
            "selected_endpoint": apply_tests.USER_MODEL_ENDPOINT_ID,
            USER_MODEL_PAYOUT_SETTLE_FIELD: 5_600, USER_MODEL_OWNER_SETTLE_FIELD: "owner-user-model-payout",
            USER_MODEL_ID_SETTLE_FIELD: apply_tests.USER_MODEL_ID,
        }),
    )
    ob = SpannerSettleOutbox(db_u, st_u._param_types)
    ob.enqueue(orow)
    assert st_u.acquire_user_model_slot(apply_tests.USER_MODEL_ID, oa.id, limit=2, ttl_seconds=300) is True
with async_v1_answers._interleave_outbox_lookup(after_miss=1, post_insert=lambda: async_v1_answers._drain_complete_outbox_row(ob, orow)):
    rec_u = async_v1_answers._record_handle_call(
        case_id="ctrl_r30_nodbg_slot", group="fault", raw=t_case.wire_bytes(), kind="settle",
        runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st_u, db=db_u,
    )
assert rec_u["status"] == 200 and ("user_model_slot", f"{apply_tests.USER_MODEL_ID}#{oa.id}") not in db_u.rows

# In-memory exec replacements with an added pass across chain links (including dynamic install mid-call).
def make_pass_copy(fn, ns_base, anchor, *, dedent=False):
    src = inspect.getsource(fn)
    if dedent:
        src = "\n".join(line[4:] if line.startswith("    ") else line for line in src.splitlines()) + "\n"
        anchor = "\n".join(line[4:] if line.startswith("    ") else line for line in anchor.splitlines()) + "\n"
    assert src.count(anchor) == 1, (fn.__name__, anchor)
    ns = dict(ns_base)
    exec(compile(src.replace(anchor, "    pass\n" + anchor, 1), str(inspect.getsourcefile(fn)), "exec"), ns)
    return ns[fn.__name__]

at_mut = make_pass_copy(settle_outbox_apply._apply_typed, settle_outbox_apply.__dict__, "    typed_store = typed_billing_store()\n")
al_mut = make_pass_copy(settle_outbox_apply._apply_leased, settle_outbox_apply.__dict__, "    if auth.settled:\n")
af_mut = make_pass_copy(inspect.unwrap(settle_outbox_apply.apply_frozen_settle), settle_outbox_apply.__dict__, "    parsed = _parse_frozen_settle_row(row)\n")
fin_mut = make_pass_copy(handler.finish, handler.__dict__, "    try:\n")
ifin_mut = make_pass_copy(handler._finish, handler.__dict__, "    assert outbox is not None\n")
azr_mut = make_pass_copy(handler._apply_with_zero_reap, handler.__dict__, "    recorded: list[tuple[Any, Any]] = []\n")
gw_mut = make_pass_copy(SpannerStore.typed_finalize_gateway, inspect.getmodule(SpannerStore).__dict__, "        from trusted_router.storage_gcp_authorize import typed_finalize_atomic\n", dedent=True)

with patch.object(settle_outbox_apply, "_apply_typed", at_mut):
    assert async_v1_answers.record_storage_fault(typed_fid)["booked_by"] == "request"
with patch.object(settle_outbox_apply, "_apply_leased", al_mut):
    assert async_v1_answers.record_storage_fault(leased_fid)["booked_by"] == "request"
with patch.object(settle_outbox_apply, "apply_frozen_settle", af_mut):
    assert async_v1_answers.record_storage_fault(typed_fid)["booked_by"] == "request"
with patch.object(handler, "finish", fin_mut):
    assert async_v1_answers.record_storage_fault(typed_fid)["booked_by"] == "request"
with patch.object(handler, "_finish", ifin_mut):
    assert async_v1_answers.record_storage_fault(typed_fid)["booked_by"] == "request"
with patch.object(handler, "_apply_with_zero_reap", azr_mut):
    assert async_v1_answers.record_storage_fault(typed_fid)["booked_by"] == "request"
with patch.object(SpannerStore, "typed_finalize_gateway", gw_mut):
    assert async_v1_answers.record_storage_fault(typed_fid)["booked_by"] == "request"

orig_fin = handler.finish
def dyn_fin(*a, **kw):
    with patch.object(settle_outbox_apply, "_apply_typed", at_mut):
        return orig_fin(*a, **kw)
with patch.object(handler, "finish", dyn_fin):
    assert async_v1_answers.record_storage_fault(typed_fid)["booked_by"] == "request"
print("NODBG_OK")
"""
    env = dict(os.environ, PYTHONPATH="src")
    proc = subprocess.run(  # noqa: S603 - fixed local probe using sys.executable
        [sys.executable, "-X", "no_debug_ranges", "-c", probe],
        env=env, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0 and "NODBG_OK" in proc.stdout, (proc.returncode, proc.stdout, proc.stderr)

    # 2. In-process: exec-replaced _apply_typed with added pass works without touching dis.get_instructions.
    orig_at = settle_outbox_apply._apply_typed
    at_src = inspect.getsource(orig_at)
    at_anchor = "    typed_store = typed_billing_store()\n"
    assert at_src.count(at_anchor) == 1
    ns = dict(settle_outbox_apply.__dict__)
    exec(  # noqa: S102 - in-memory mutation control of local source
        compile(at_src.replace(at_anchor, "    pass\n" + at_anchor, 1), str(inspect.getsourcefile(orig_at)), "exec"),
        ns,
    )
    with monkeypatch.context() as mp:
        mp.setattr(dis, "get_instructions", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("bytecode inspected")))
        mp.setattr(settle_outbox_apply, "_apply_typed", ns["_apply_typed"])
        rec_nodis = async_v1_answers.record_storage_fault(typed_fid)
    assert rec_nodis["status"] == 200 and rec_nodis["booked_by"] == "request"

    # 3. Negative controls: wrong call site (timing.stop_validation), aliased metric/enqueue dispatcher, and same-line ternary.
    a_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", mode="async", tag="ctrl:r30_n2_alias")
    rt_a, stg_a = a_case.handler_runtime(), a_case.handler_settings()
    parsed_a = handler.parse(a_case.wire_bytes())
    row_a = handler.intent(parsed_a, handler.verify(parsed_a, rt_a, "settle", async_v1.NOW), handler.price(parsed_a))

    st_sv, db_sv, _ = seed_open_reservation_for_case(a_case, runtime=rt_a, settings=stg_a)
    orig_stop = timing.stop_validation
    sv_fired = [False]

    def _sneak_stop() -> None:
        orig_stop()
        if not sv_fired[0]:
            sv_fired[0] = True
            handler.enqueue(SpannerSettleOutbox(db_sv, st_sv._param_types), row_a, float("inf"))

    with monkeypatch.context() as mp:
        mp.setattr(timing, "stop_validation", _sneak_stop)
        with pytest.raises(AssertionError, match="unrecognized"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r30_n2_stop", group="fault", raw=a_case.wire_bytes(), kind="settle",
                runtime=rt_a, settings=stg_a, synchronous=True, now=async_v1.NOW, store=st_sv, db=db_sv,
            )
    assert sv_fired[0] is True

    # Alias handler.metric and handler.enqueue to the same object; enqueue from metric("accepted") line is refused.
    st_al, db_al, _ = seed_open_reservation_for_case(a_case, runtime=rt_a, settings=stg_a)
    orig_metric = handler.metric
    orig_handle = handler._handle
    orig_enq_ref: list[Any] = []
    alias_fired = [False]

    def _shared_first(*args: Any, **kwargs: Any) -> Any:
        if len(args) == 3 and isinstance(args[0], SpannerSettleOutbox):
            return orig_enq_ref[0](*args, **kwargs)
        if args == ("accepted",) and not alias_fired[0]:
            alias_fired[0] = True
            orig_enq_ref[0](SpannerSettleOutbox(db_al, st_al._param_types), replace(row_a, intent_kind="refund"), float("inf"))
        return orig_metric(*args, **kwargs)

    def _install_alias_first(*args: Any, **kwargs: Any) -> Any:
        with monkeypatch.context() as mp_in:
            orig_enq_ref[:] = [handler.enqueue]
            mp_in.setattr(handler, "metric", _shared_first)
            mp_in.setattr(handler, "enqueue", _shared_first)
            return orig_handle(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(handler, "_handle", _install_alias_first)
        with pytest.raises(AssertionError, match="unrecognized"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r30_n2_alias", group="fault", raw=a_case.wire_bytes(), kind="settle",
                runtime=rt_a, settings=stg_a, synchronous=False, now=async_v1.NOW, store=st_al, db=db_al,
            )
    assert alias_fired[0] is True

    # Same-line ternary in handler._handle: response(row) shares a line with finish_here(row); hooking it to call finish is refused.
    st_tern, db_tern, _ = seed_open_reservation_for_case(a_case, runtime=rt_a, settings=stg_a)
    orig_resp = handler.response
    tern_fired = [False]

    def _hook_resp(row: Any, *args: Any, **kwargs: Any) -> Any:
        if not tern_fired[0]:
            tern_fired[0] = True
            handler.finish(row, SpannerSettleOutbox(db_tern, st_tern._param_types), surface="public")
        return orig_resp(row, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(handler, "response", _hook_resp)
        with pytest.raises(AssertionError, match="outside request or worker context"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r30_n2_ternary", group="fault", raw=a_case.wire_bytes(), kind="settle",
                runtime=rt_a, settings=stg_a, synchronous=False, now=async_v1.NOW, store=st_tern, db=db_tern,
            )
    assert tern_fired[0] is True

    # No sys.monitoring tool ID remains claimed by the checker after observation exits.
    if hasattr(sys, "monitoring"):
        assert not any(
            (sys.monitoring.get_tool(tid) or "").startswith("async_v1")
            for tid in range(6)
        )


def _seed_zero_reaped_case(
    *,
    mode: async_v1.Mode = "sync",
    fixture: async_v1.HandoffFixtureName = "outbox",
    kind: Literal["settle", "refund"] = "settle",
    raw_usage: dict[str, int] | None = None,
    observed: dict[str, Any] | None = None,
    marked_at: dt.datetime | None = None,
    mark: bool = True,
    finalized_generation_id: str | None = None,
    typed_generation_id: str | None = None,
    terminal_at: dt.datetime | None = None,
    tag: str = "ctrl:zero_reap",
) -> tuple[async_v1.AsyncV1Case, Any, Any, Any, Any]:
    """Build and seed an async-v1 case whose authorization and reservation are settled as a zero reap."""
    case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50} if raw_usage is None else raw_usage,
        observed={} if observed is None else observed,
        kind=kind,
        fixture=fixture,
        mode=mode,
        ticket_now=async_v1.NOW - 10 if marked_at is None else async_v1.NOW,
        authorization_requirement=async_v1.AuthorizationRequirement(
            created_at_offset_seconds=10 if marked_at is None else 0,
        ),
        tag=tag,
    )
    rt, stg = case.handler_runtime(), case.handler_settings()
    store, db, _ = seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    reap_ts = dt.datetime.fromtimestamp(async_v1.NOW - 5, dt.UTC) if marked_at is None else marked_at
    row = db.gateway_authorizations[async_v1.AUTH_ID]
    payload = json.loads(row["payload"])
    payload.update(
        settled=True,
        finalization_outcome="refunded",
        finalized_cost_microdollars=0,
        finalized_usage_type="Credits",
        finalized_model_id=row["model_id"],
        finalized_provider=row["provider"],
        finalized_region=payload.get("region"),
        finalized_input_tokens=0,
        finalized_output_tokens=0,
        finalized_reasoning_tokens=0,
        finalized_cached_input_tokens=0,
    )
    payload.pop("zero_reap_at", None)
    if finalized_generation_id is not None:
        payload["finalized_generation_id"] = finalized_generation_id
    else:
        payload.pop("finalized_generation_id", None)
    row.update(
        settled=True,
        finalization_outcome="refunded",
        finalized_cost_microdollars=0,
        payload=json.dumps(payload, sort_keys=True, separators=(",", ":")),
        terminal_at=reap_ts if terminal_at is None else terminal_at,
    )
    if mark:
        row["zero_reap_at"] = reap_ts
    else:
        row.pop("zero_reap_at", None)
    if typed_generation_id is not None:
        row["finalized_generation_id"] = typed_generation_id
    else:
        row.pop("finalized_generation_id", None)
    db.reservations[async_v1.RESERVATION_ID].update(
        settled=True,
        actual_micro=0,
        settled_usage_type="Credits",
        terminal_at=reap_ts if terminal_at is None else terminal_at,
    )
    db._global_version += 1
    db.gateway_authorization_versions[async_v1.AUTH_ID] = db._global_version
    return case, rt, stg, store, db


def test_entry_point_attribution_and_zero_reap_writers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Entry-point attribution handles inserted production helpers, zero-reap writers, and refuses unrecognized callers."""
    import inspect
    from unittest.mock import Mock

    from trusted_router import storage_gcp_async_settle, storage_models
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    # 1. Inserting new intermediate helpers in async_settle_handler and settle_outbox_apply keeps request attribution.
    handler_ns: dict[str, Any] = {"_orig": handler._apply_with_zero_reap}
    exec(  # noqa: S102 - synthetic helper compiled against local module path
        compile("def _future_handler_helper(row):\n    return _orig(row)\n", str(inspect.getsourcefile(handler)), "exec"),
        handler_ns,
    )
    apply_ns: dict[str, Any] = {"_orig": settle_outbox_apply._apply_typed}
    exec(  # noqa: S102 - synthetic helper compiled against local module path
        compile(
            "def _future_apply_helper(row, *a, **kw):\n    return _orig(row, *a, **kw)\n",
            str(inspect.getsourcefile(settle_outbox_apply)),
            "exec",
        ),
        apply_ns,
    )
    typed_fid = "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback"
    leased_fid = "finish_leased_paid_settle_finalizes"
    with monkeypatch.context() as mp:
        mp.setattr(handler, "_apply_with_zero_reap", handler_ns["_future_handler_helper"])
        mp.setattr(settle_outbox_apply, "_apply_typed", apply_ns["_future_apply_helper"])
        assert async_v1_answers.record_storage_fault(typed_fid)["booked_by"] == "request"
        assert async_v1_answers.record_storage_fault(leased_fid)["booked_by"] == "request"

    # 2. Request-driven typed_record_zero_reap_settle (including Mock(wraps=...) via local record_zero_reap alias
    # and the async duplicate reconcile path) attributes owner="zero_reap_settle", call_actor="request".
    for use_mock_wrap, use_dup_reconcile in ((False, False), (True, False), (False, True)):
        case, rt, stg, store, db = _seed_zero_reaped_case(
            mode="async" if use_dup_reconcile else "sync",
            fixture="outbox",
            tag=f"ctrl:zr_attr:{use_mock_wrap}:{use_dup_reconcile}",
        )
        raw = case.wire_bytes()
        if use_dup_reconcile:
            parsed = handler.parse(raw)
            claims = handler.verify(parsed, rt, "settle", async_v1.NOW)
            row = handler.intent(parsed, claims, handler.price(parsed))
            with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
                storage_gcp_async_settle.enqueue(SpannerSettleOutbox(db, store._param_types), row, float("inf"))
        commits: list[Any] = []
        alias_with_mock = [0]
        orig_is_at = async_v1_answers._is_at_any_call_site

        def _spy_is_at(
            frame: Any,
            call_names: Any,
            *,
            _counter: list[int] = alias_with_mock,
            _orig: Any = orig_is_at,
            **kw: Any,
        ) -> bool:
            names = tuple(call_names)
            if "record_zero_reap" in names:
                cur = inspect.currentframe()
                while cur is not None:
                    if "unittest" in cur.f_code.co_filename and "mock" in cur.f_code.co_filename:
                        _counter[0] += 1
                        break
                    cur = cur.f_back
            return bool(_orig(frame, names, **kw))

        with monkeypatch.context() as mp:
            mp.setattr(async_v1_answers, "_is_at_any_call_site", _spy_is_at)
            with (
                async_v1_answers._swap_store(store),
                async_v1_answers._pinned_wall_time(async_v1.NOW),
                async_v1_answers._observe_money_bookings(target_store=store, target_db=db, commits=commits),
                async_v1_answers._request_handler_scope(),
            ):
                if use_mock_wrap:
                    # Install inside the observer so the mock frame sits between _apply_zero_reap_settle and the observer.
                    mp.setattr(store, "typed_record_zero_reap_settle", Mock(wraps=store.typed_record_zero_reap_settle))
                resp = handler.handle(
                    raw, kind="settle", runtime=rt, settings=stg, started=handler.time.monotonic(), synchronous=not use_dup_reconcile,
                )
        assert resp.status_code == 200
        if use_mock_wrap:
            assert alias_with_mock[0] == 1, alias_with_mock
        zr_commits = [c for c in commits if c.owner == "zero_reap_settle"]
        assert len(zr_commits) == 1 and zr_commits[0].call_actor == "request", (use_mock_wrap, use_dup_reconcile, zr_commits)

    # 3. Direct typed_record_zero_reap_settle outside request or worker context, or from a raw outbox.get hook, is refused.
    def _make_gen(auth_id: str) -> storage_models.Generation:
        return storage_models.Generation(
            id=storage_models.generation_id_for_authorization(auth_id),
            request_id="req-zr-attr",
            workspace_id=async_v1.WORKSPACE_ID,
            key_hash=async_v1.KEY_ID,
            model="fixture-lab/billing-v1",
            provider_name="Fixture Provider",
            app="",
            tokens_prompt=100,
            tokens_completion=50,
            total_cost_microdollars=75,
            usage_type=storage_models.UsageType.CREDITS,
            speed_tokens_per_second=0.0,
            finish_reason="stop",
            status="success",
            streamed=False,
            provider="fixture-provider",
            region="us-central1",
            created_at="2026-10-06T00:00:01Z",
        )

    _c, _rt, _stg, st_raw, db_raw = _seed_zero_reaped_case(tag="ctrl:zr_raw")
    with pytest.raises(AssertionError, match="zero-reap settle committed outside request or worker context"):
        with async_v1_answers._swap_store(st_raw), async_v1_answers._observe_money_bookings(target_store=st_raw, target_db=db_raw):
            st_raw.typed_record_zero_reap_settle(async_v1.AUTH_ID, generation=_make_gen(async_v1.AUTH_ID))

    c_hk, rt_hk, stg_hk, st_hk, db_hk = _seed_zero_reaped_case(tag="ctrl:zr_hook")
    orig_get = SpannerSettleOutbox.get
    hook_fired = [False]

    def _hook_get_zr(self: Any, auth_id: str, kind: str) -> Any:
        if not hook_fired[0]:
            hook_fired[0] = True
            st_hk.typed_record_zero_reap_settle(auth_id, generation=_make_gen(auth_id))
        return orig_get(self, auth_id, kind)

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "get", _hook_get_zr)
        with pytest.raises(AssertionError, match="zero-reap settle committed outside request or worker context"):
            with (
                async_v1_answers._swap_store(st_hk),
                async_v1_answers._pinned_wall_time(async_v1.NOW),
                async_v1_answers._observe_money_bookings(target_store=st_hk, target_db=db_hk),
                async_v1_answers._request_handler_scope(),
            ):
                handler.handle(
                    c_hk.wire_bytes(), kind="settle", runtime=rt_hk, settings=stg_hk,
                    started=handler.time.monotonic(), synchronous=True,
                )
    assert hook_fired[0] is True

    # 4. Calling handler.finish directly inside _request_handler_scope without handler.handle is refused,
    # and hooking outbox.get inside handler._finish to call apply_frozen_settle(unclaimed) is refused.
    open_case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync", tag="ctrl:zr_no_handle")
    rt_nh, stg_nh = open_case.handler_runtime(), open_case.handler_settings()
    st_nh, db_nh, _ = seed_open_reservation_for_case(open_case, runtime=rt_nh, settings=stg_nh)
    parsed_nh = handler.parse(open_case.wire_bytes())
    row_nh = handler.intent(parsed_nh, handler.verify(parsed_nh, rt_nh, "settle", async_v1.NOW), handler.price(parsed_nh))
    with pytest.raises(AssertionError, match="outside request or worker context"):
        with (
            async_v1_answers._swap_store(st_nh),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st_nh, target_db=db_nh),
            async_v1_answers._request_handler_scope(),
        ):
            handler.finish(row_nh, SpannerSettleOutbox(db_nh, st_nh._param_types), surface="public")

    st_fg, db_fg, _ = seed_open_reservation_for_case(open_case, runtime=rt_nh, settings=stg_nh)
    fg_hits = [0]

    def _finish_get_sneak(self: Any, auth_id: str, kind: str) -> Any:
        fg_hits[0] += 1
        if fg_hits[0] == 2:
            settle_outbox_apply.apply_frozen_settle(row_nh)
        return orig_get(self, auth_id, kind)

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "get", _finish_get_sneak)
        with pytest.raises(AssertionError, match="outside request or worker context"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_finish_get_sneak", group="fault", raw=open_case.wire_bytes(), kind="settle",
                runtime=rt_nh, settings=stg_nh, synchronous=True, now=async_v1.NOW, store=st_fg, db=db_fg,
            )
    assert fg_hits[0] == 2

    # 5. MemoryHandoff.write_once enqueue and dead-duplicate zero-reap finish are attributed to worker.
    c_m, rt_m, stg_m, st_m, db_m = _seed_zero_reaped_case(mode="async", fixture="memory", tag="ctrl:zr_mem_enq")
    assert isinstance(rt_m.memory, MemoryHandoff)
    with async_v1_answers._swap_store(st_m), async_v1_answers._pinned_wall_time(async_v1.NOW):
        acc = handler.handle(
            c_m.wire_bytes(), kind="settle", runtime=rt_m, settings=stg_m,
            started=handler.time.monotonic(), synchronous=False,
        )
    assert acc.status_code == 202
    mem_commits: list[Any] = []
    with (
        async_v1_answers._swap_store(st_m),
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        async_v1_answers._observe_money_bookings(target_store=st_m, target_db=db_m, commits=mem_commits),
    ):
        assert rt_m.memory.write_once() is True
    assert len(mem_commits) == 1
    assert mem_commits[0].owner == "tr_async_settle_enqueue"
    assert mem_commits[0].call_actor == "worker"
    assert mem_commits[0].admit_zero_reap is True
    assert db_m.settle_outbox[(async_v1.AUTH_ID, "settle")]["status"] == "pending"

    # Dead matching duplicate triggers MemoryHandoff._finish_zero_reap under worker attribution.
    c_md, rt_md, stg_md, st_md, db_md = _seed_zero_reaped_case(mode="async", fixture="memory", tag="ctrl:zr_mem_dead")
    assert isinstance(rt_md.memory, MemoryHandoff)
    raw_md = c_md.wire_bytes()
    parsed_md = handler.parse(raw_md)
    row_md = handler.intent(parsed_md, handler.verify(parsed_md, rt_md, "settle", async_v1.NOW), handler.price(parsed_md))
    with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
        storage_gcp_async_settle.enqueue(SpannerSettleOutbox(db_md, st_md._param_types), row_md, float("inf"))
    db_md.settle_outbox[(async_v1.AUTH_ID, "settle")]["status"] = "dead"
    db_md.settle_outbox[(async_v1.AUTH_ID, "settle")]["attempts"] = 8
    with async_v1_answers._swap_store(st_md), async_v1_answers._pinned_wall_time(async_v1.NOW):
        acc_md = handler.handle(
            raw_md, kind="settle", runtime=rt_md, settings=stg_md,
            started=handler.time.monotonic(), synchronous=False,
        )
    assert acc_md.status_code == 202
    md_commits: list[Any] = []
    with (
        async_v1_answers._swap_store(st_md),
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        async_v1_answers._observe_money_bookings(target_store=st_md, target_db=db_md, commits=md_commits),
    ):
        assert rt_md.memory.write_once() is True
    assert not rt_md.memory.index
    assert len(md_commits) == 1
    assert md_commits[0].owner == "zero_reap_settle"
    assert md_commits[0].call_actor == "worker"

    # Direct enqueue_outcome outside MemoryHandoff.write_once and request scope leaves owner=None.
    c_eo, rt_eo, stg_eo, st_eo, db_eo = _seed_zero_reaped_case(mode="async", fixture="outbox", tag="ctrl:zr_raw_eo")
    parsed_eo = handler.parse(c_eo.wire_bytes())
    row_eo = handler.intent(parsed_eo, handler.verify(parsed_eo, rt_eo, "settle", async_v1.NOW), handler.price(parsed_eo))
    eo_commits: list[Any] = []
    with (
        async_v1_answers._swap_store(st_eo),
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        async_v1_answers._observe_money_bookings(target_store=st_eo, target_db=db_eo, commits=eo_commits),
        storage_gcp_async_settle.admit_zero_reap_settle(True),
    ):
        outcome_eo, _ = handler.enqueue_outcome(SpannerSettleOutbox(db_eo, st_eo._param_types), row_eo, float("inf"))
    assert outcome_eo == "committed" and len(eo_commits) == 1 and eo_commits[0].owner is None

    # 6. Return reconciliation rejects a committed typed_record_zero_reap_settle returning None or a non-tuple.
    orig_zr = SpannerStore.typed_record_zero_reap_settle
    for forged_ret, pattern in ((None, "committed writes but returned None"), ("bad", "malformed zero_reap_settle return")):
        _cf, _rtf, _stgf, st_f, db_f = _seed_zero_reaped_case(tag=f"ctrl:zr_ret:{forged_ret}")

        def _forged_zr(self: Any, *a: Any, _ret: Any = forged_ret, **kw: Any) -> Any:
            orig_zr(self, *a, **kw)
            return _ret

        with monkeypatch.context() as mp:
            mp.setattr(SpannerStore, "typed_record_zero_reap_settle", _forged_zr)
            with pytest.raises(AssertionError, match=pattern):
                with (
                    async_v1_answers._swap_store(st_f),
                    async_v1_answers._pinned_wall_time(async_v1.NOW),
                    async_v1_answers._observe_money_bookings(target_store=st_f, target_db=db_f),
                    async_v1_answers._booking_actor("worker"),
                ):
                    st_f.typed_record_zero_reap_settle(async_v1.AUTH_ID, generation=_make_gen(async_v1.AUTH_ID))


def _sample_zero_reap_commit_parts(
    auth_id: str = async_v1.AUTH_ID,
    res_id: str = async_v1.RESERVATION_ID,
) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build valid pre/post authorization, generation, activity, and benchmark rows for a zero-reap commit."""
    from trusted_router import storage_models

    reap_ts = dt.datetime.fromtimestamp(async_v1.NOW - 5, dt.UTC)
    gen_ts = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    gid = storage_models.generation_id_for_authorization(auth_id)
    bid = async_v1_answers._benchmark_id_for_generation(gid)
    pre_payload = {
        "id": auth_id,
        "workspace_id": async_v1.WORKSPACE_ID,
        "key_hash": async_v1.KEY_ID,
        "credit_reservation_id": res_id,
        "settled": True,
        "finalization_outcome": "refunded",
        "finalized_cost_microdollars": 0,
        "finalized_usage_type": "Credits",
        "finalized_model_id": "fixture-lab/billing-v1",
        "finalized_provider": "fixture-provider",
        "finalized_region": "us-central1",
        "finalized_input_tokens": 0,
        "finalized_output_tokens": 0,
        "finalized_reasoning_tokens": 0,
        "finalized_cached_input_tokens": 0,
    }
    post_payload = {
        **pre_payload,
        "finalized_generation_id": gid,
        "finalized_input_tokens": 100,
        "finalized_output_tokens": 50,
    }
    pre_a = {
        "authorization_id": auth_id,
        "workspace_id": async_v1.WORKSPACE_ID,
        "key_hash": async_v1.KEY_ID,
        "reservation_id": res_id,
        "settled": True,
        "finalization_outcome": "refunded",
        "finalized_cost_microdollars": 0,
        "gateway_request_id": None,
        "zero_reap_at": reap_ts,
        "terminal_at": reap_ts,
        "payload": json.dumps(pre_payload, sort_keys=True, separators=(",", ":")),
    }
    post_a = {
        **pre_a,
        "finalized_generation_id": gid,
        "payload": json.dumps(post_payload, sort_keys=True, separators=(",", ":")),
    }
    gen_payload = {
        "id": gid,
        "workspace_id": async_v1.WORKSPACE_ID,
        "key_hash": async_v1.KEY_ID,
        "model": "fixture-lab/billing-v1",
        "total_cost_microdollars": 0,
        "app_markup_microdollars": 0,
        "custom_model_markup_microdollars": 0,
        "created_at": "2026-10-06T00:00:01Z",
    }
    gen_row = {
        "generation_id": gid,
        "workspace_id": async_v1.WORKSPACE_ID,
        "key_hash": async_v1.KEY_ID,
        "created_at": gen_ts,
        "terminal_at": gen_ts,
        "payload": json.dumps(gen_payload, sort_keys=True, separators=(",", ":")),
    }
    act_row = {
        "event_id": gid,
        "event_kind": "activity",
        "shard": 0,
        "payload": json.dumps(
            {
                "generation_id": gid,
                "total_cost_microdollars": 0,
                "app_markup_microdollars": 0,
                "custom_model_markup_microdollars": 0,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    }
    bench_row = {
        "event_id": bid,
        "shard": 0,
        "payload": json.dumps({"id": bid, "total_cost_microdollars": 0}, sort_keys=True, separators=(",", ":")),
    }
    return pre_a, post_a, gid, gen_row, act_row, bench_row


def test_zero_reap_state_model_columns_and_money_rules() -> None:
    """Checker enforces zero-reap authorization columns, writer ownership, zero-cost records, and once-only rules."""
    from types import SimpleNamespace

    pre_a, post_a, gid, gen_row, act_row, bench_row = _sample_zero_reap_commit_parts()
    aid = async_v1.AUTH_ID
    rid = async_v1.RESERVATION_ID
    reap_ts = pre_a["zero_reap_at"]
    gen_ts = gen_row["terminal_at"]
    reap_iso = reap_ts.isoformat().replace("+00:00", "Z")
    OC = async_v1_answers._ObservedCommit

    # 1. _extract_authorization_row enforces typed-only zero_reap_at, typed finalized_generation_id, and lease_id bounds.
    extracted = async_v1_answers._extract_authorization_row(aid, pre_a)
    assert extracted["zero_reap_at"] == reap_iso and "finalized_generation_id" not in extracted
    assert async_v1_answers._extract_authorization_row(aid, post_a)["finalized_generation_id"] == gid

    typed_only_gid = dict(pre_a, finalized_generation_id=gid)
    assert async_v1_answers._extract_authorization_row(aid, typed_only_gid)["finalized_generation_id"] == gid

    leaked_payload = dict(pre_a, payload=json.dumps({**json.loads(pre_a["payload"]), "zero_reap_at": reap_iso}))
    with pytest.raises(AssertionError, match="zero_reap_at"):
        async_v1_answers._extract_authorization_row(aid, leaked_payload)

    unsettled_zr = dict(
        pre_a,
        settled=False,
        payload=json.dumps({**json.loads(pre_a["payload"]), "settled": False}),
    )
    with pytest.raises(AssertionError, match="unsettled"):
        async_v1_answers._extract_authorization_row(aid, unsettled_zr)

    naive_zr = dict(pre_a, zero_reap_at=dt.datetime(2026, 10, 6, 0, 0, 0))
    with pytest.raises(AssertionError):
        async_v1_answers._extract_authorization_row(aid, naive_zr)

    mismatch_gid = dict(post_a, finalized_generation_id="gen-other")
    with pytest.raises(AssertionError, match="disagrees"):
        async_v1_answers._extract_authorization_row(aid, mismatch_gid)

    unsettled_gid = dict(
        unsettled_zr,
        finalized_generation_id=gid,
    )
    unsettled_gid.pop("zero_reap_at")
    with pytest.raises(AssertionError, match="unsettled"):
        async_v1_answers._extract_authorization_row(aid, unsettled_gid)

    for bad_gid in ("", "g" * 129, 123):
        with pytest.raises(AssertionError, match="finalized_generation_id"):
            async_v1_answers._extract_authorization_row(aid, dict(pre_a, finalized_generation_id=bad_gid))

    for bad_lease in ("", "l" * 33, 99):
        with pytest.raises(AssertionError, match="lease_id"):
            async_v1_answers._extract_authorization_row(aid, dict(pre_a, lease_id=bad_lease))

    # 2. Valid standalone zero_reap_settle commit passes; coalesced None -> str gateway_request_id passes.
    valid_commit = OC(
        seq=1,
        owner="zero_reap_settle",
        call_actor="request",
        op_kind="zero_reap_settle",
        op_now=gen_ts,
        auth_pre={aid: pre_a},
        auth_post={aid: post_a},
        gen_rows={gid: gen_row},
        activity_inserts=(act_row,),
        benchmark_inserts=(bench_row,),
    )
    fake_db = SimpleNamespace(gateway_authorizations={aid: dict(post_a)}, reservations={}, generation_records={gid: dict(gen_row)})
    async_v1_answers._verify_auth_res_transitions(
        (valid_commit,), db=fake_db, auth_id=aid, res_id=None, pre_gateway_request_id=None, case_id="zr_ok",
    )
    async_v1_answers._verify_zero_reap_settle_commits((valid_commit,), case_id="zr_ok")

    coalesced_post = dict(
        post_a,
        gateway_request_id="req-coalesced-1",
        payload=json.dumps({**json.loads(post_a["payload"]), "gateway_request_id": "req-coalesced-1"}),
    )
    async_v1_answers._verify_zero_reap_auth_update(
        aid, pre_a, coalesced_post, done_outbox={}, ctx=("zr_ok",),
    )

    # 3. Valid commit marking an unleased pending settle outbox row done passes.
    pre_ob = {
        "authorization_id": aid,
        "intent_kind": "settle",
        "reservation_id": rid,
        "status": "pending",
        "attempts": 0,
        "settle_body": "{}",
        "last_error": None,
        "next_attempt_at": "2026-10-06T00:00:01Z",
        "lease_owner": None,
        "leased_until": None,
        "updated_at": "2026-10-06T00:00:01Z",
        "terminal_at": None,
    }
    post_ob = {
        **pre_ob,
        "status": "done",
        "attempts": 1,
        "settle_body": None,
        "next_attempt_at": None,
        "updated_at": "2026-10-06T00:00:01Z",
        "terminal_at": "2026-10-06T00:00:01Z",
    }
    with_ob = replace(
        valid_commit,
        done_outbox={(aid, "settle"): "2026-10-06T00:00:01Z"},
        outbox_pre={(aid, "settle"): pre_ob},
        outbox_post={(aid, "settle"): post_ob},
    )
    async_v1_answers._verify_zero_reap_settle_commits((with_ob,), case_id="zr_ob_ok")
    async_v1_answers._verify_outbox_row_transition(
        with_ob, (aid, "settle"), pre_ob, post_ob, ctx=("zr_ob_ok",),
    )

    # 4. Non-zero-reap finalizers may not write zero_reap_at, typed finalized_generation_id, or change lease_id.
    open_a = dict(
        pre_a,
        settled=False,
        finalization_outcome=None,
        finalized_cost_microdollars=None,
        lease_id="lease-a",
        terminal_at=None,
        payload=json.dumps({
            **json.loads(pre_a["payload"]),
            "settled": False,
            "finalization_outcome": None,
            "finalized_cost_microdollars": None,
        }),
    )
    open_a.pop("zero_reap_at")
    settled_base = dict(pre_a, lease_id="lease-a")
    settled_base.pop("zero_reap_at")
    for col, bad_val in (("zero_reap_at", reap_ts), ("finalized_generation_id", gid), ("lease_id", "lease-b")):
        bad_settle = dict(settled_base, **{col: bad_val})
        c_settle = OC(seq=1, owner="typed_finalize", auth_pre={aid: open_a}, auth_post={aid: bad_settle})
        db_s = SimpleNamespace(gateway_authorizations={aid: dict(bad_settle)}, reservations={})
        with pytest.raises(AssertionError, match=col):
            async_v1_answers._verify_auth_res_transitions(
                (c_settle,), db=db_s, auth_id=aid, res_id=None, pre_gateway_request_id=None, case_id=f"settle_{col}",
            )
        with pytest.raises(AssertionError, match=col):
            async_v1_answers._verify_zero_reap_settle_commits((c_settle,), case_id=f"settle_all_{col}")

    # 5. Once-only rule and forbidden authorization mutations on zero_reap_settle.
    with pytest.raises(AssertionError, match="more than once"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (valid_commit, replace(valid_commit, seq=2)), case_id="zr_twice",
        )
    with pytest.raises(AssertionError, match="rewrote existing generation"):
        async_v1_answers._verify_zero_reap_settle_commits((valid_commit,), case_id="zr_pregen", pre_gen_ids=frozenset({gid}))
    with pytest.raises(AssertionError, match="outside request or worker context"):
        async_v1_answers._verify_zero_reap_settle_commits((replace(valid_commit, call_actor=None),), case_id="zr_no_actor")

    bad_auth_cases = [
        ("without zero_reap_at", replace(valid_commit, auth_pre={aid: settled_base})),
        ("changed zero_reap_at", replace(valid_commit, auth_post={aid: dict(post_a, zero_reap_at=gen_ts)})),
        ("overwrote typed finalized_generation_id", replace(valid_commit, auth_pre={aid: dict(pre_a, finalized_generation_id=gid)})),
        ("overwrote payload finalized_generation_id", replace(valid_commit, auth_pre={aid: dict(pre_a, payload=json.dumps({**json.loads(pre_a["payload"]), "finalized_generation_id": gid}))})),
        ("finalized_generation_id mismatch", replace(valid_commit, auth_post={aid: dict(post_a, finalized_generation_id="gen-wrong", payload=json.dumps({**json.loads(post_a["payload"]), "finalized_generation_id": "gen-wrong"}))})),
        ("immutable payload key", replace(valid_commit, auth_post={aid: dict(post_a, payload=json.dumps({**json.loads(post_a["payload"]), "finalized_usage_type": "BYOK"}))})),
        ("unexpected column change", replace(valid_commit, auth_post={aid: dict(post_a, finalized_cost_microdollars=75, payload=json.dumps({**json.loads(post_a["payload"]), "finalized_cost_microdollars": 75}))})),
        ("leaked|typed-only", replace(valid_commit, auth_post={aid: dict(post_a, payload=json.dumps({**json.loads(post_a["payload"]), "zero_reap_at": reap_iso}))})),
        ("inserted authorization", replace(valid_commit, auth_pre={})),
        ("overwrote gateway_request_id", replace(
            valid_commit,
            auth_pre={aid: dict(pre_a, gateway_request_id="req-old", payload=json.dumps({**json.loads(pre_a["payload"]), "gateway_request_id": "req-old"}))},
            auth_post={aid: coalesced_post},
        )),
        ("invalid gateway_request_id", replace(
            valid_commit,
            auth_post={aid: dict(post_a, gateway_request_id="r" * 38, payload=json.dumps({**json.loads(post_a["payload"]), "gateway_request_id": "r" * 38}))},
        )),
    ]
    for pattern, bad_c in bad_auth_cases:
        with pytest.raises(AssertionError, match=pattern):
            async_v1_answers._verify_zero_reap_settle_commits((bad_c,), case_id=f"zr_bad_{pattern}")

    # 6. Zero-cost record invariant and forbidden money/counter/outbox/reservation writes.
    for ck in ("total_cost_microdollars", "app_markup_microdollars", "custom_model_markup_microdollars"):
        bad_gen = dict(gen_row, payload=json.dumps({**json.loads(gen_row["payload"]), ck: 1}))
        with pytest.raises(AssertionError, match=ck):
            async_v1_answers._verify_zero_reap_settle_commits((replace(valid_commit, gen_rows={gid: bad_gen}),), case_id=f"gen_{ck}")
        bad_act = dict(act_row, payload=json.dumps({**json.loads(act_row["payload"]), ck: 1}))
        with pytest.raises(AssertionError, match=ck):
            async_v1_answers._verify_zero_reap_settle_commits((replace(valid_commit, activity_inserts=(bad_act,)),), case_id=f"act_{ck}")
    bad_bench = dict(bench_row, payload=json.dumps({"id": bench_row["event_id"], "total_cost_microdollars": 1}))
    with pytest.raises(AssertionError, match="benchmark"):
        async_v1_answers._verify_zero_reap_settle_commits((replace(valid_commit, benchmark_inserts=(bad_bench,)),), case_id="bench_cost")

    for pattern, bad_c in (
        ("settled a reservation", replace(valid_commit, transitions=(async_v1_answers._SettlementTransition(aid, rid),))),
        ("credit", replace(valid_commit, credit_workspaces=frozenset({async_v1.WORKSPACE_ID}))),
        ("key usage", replace(valid_commit, key_hashes=frozenset({async_v1.KEY_ID}))),
        ("payout", replace(valid_commit, payout_ops=(("insert_typed", "tr_credit_movement", ("u", "m")),))),
        ("entity", replace(valid_commit, entity_keys=frozenset({("generation", gid)}))),
        ("without marking settle intent done", replace(
            valid_commit,
            res_pre={rid: {"authorization_id": aid, "settled": True, "terminal_at": reap_ts}},
            res_post={rid: {"authorization_id": aid, "settled": True, "terminal_at": None}},
        )),
        ("unexpected outbox row", replace(
            with_ob,
            outbox_pre={(aid, "refund"): dict(pre_ob, intent_kind="refund")},
            outbox_post={(aid, "refund"): dict(post_ob, intent_kind="refund")},
        )),
        ("non-pending", replace(with_ob, outbox_pre={(aid, "settle"): dict(pre_ob, status="dead")})),
        ("leased outbox row", replace(with_ob, outbox_pre={(aid, "settle"): dict(pre_ob, lease_owner="w1")})),
    ):
        with pytest.raises(AssertionError, match=pattern):
            async_v1_answers._verify_zero_reap_settle_commits((bad_c,), case_id=f"zr_forbid_{pattern}")

    # Non-zero-reap owner cannot write generation/activity/benchmark for an already zero-reaped auth.
    with pytest.raises(AssertionError, match="non-zero-reap owner wrote generation"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (OC(seq=1, owner="typed_finalize", gen_rows={gid: gen_row}),),
            case_id="zr_other_gen",
            pre_zero_reap_auth_ids=frozenset({aid}),
        )
    with pytest.raises(AssertionError, match="non-zero-reap owner wrote activity"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (OC(seq=1, owner="repair_delivery", activity_inserts=(act_row,)),),
            case_id="zr_other_act",
            pre_zero_reap_auth_ids=frozenset({aid}),
        )
    with pytest.raises(AssertionError, match="non-zero-reap owner wrote benchmark"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (OC(seq=1, owner="repair_delivery", benchmark_inserts=(bench_row,)),),
            case_id="zr_other_bench",
            pre_zero_reap_auth_ids=frozenset({aid}),
        )

    # 409 response and release_approved intent must never have recorded zero-reap settle.
    with pytest.raises(AssertionError, match="409"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (valid_commit,), case_id="zr_409", target_auth_id=aid, response_status=409,
        )
    with pytest.raises(AssertionError, match="release_approved"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (valid_commit,),
            case_id="zr_abandoned",
            target_auth_id=aid,
            pre_outbox_rows={(aid, "settle"): dict(pre_ob, status="release_approved")},
        )


def test_zero_reap_retention_mark_guards_and_memory_backend(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Retention, outbox.mark guards, MemoryHandoff, and InMemoryStore obey the zero-reap state model."""
    import logging
    from types import SimpleNamespace

    from trusted_router import storage_gcp_async_settle
    from trusted_router.storage import InMemoryStore
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    pre_a, post_a, gid, gen_row, _act_row, _bench_row = _sample_zero_reap_commit_parts()
    aid = async_v1.AUTH_ID
    rid = async_v1.RESERVATION_ID
    reap_ts = pre_a["zero_reap_at"]
    gen_ts = gen_row["terminal_at"]
    OC = async_v1_answers._ObservedCommit

    # 1. Retention rules: zero_reap_settle exact op_now, guarded clear, and no unreferenced arm.
    assert "zero_reap_settle" in async_v1_answers._RETENTION_DONE_OUTBOX_OWNERS
    assert "zero_reap_settle" not in async_v1_answers._RETENTION_OP_CLOCK_ARM_OWNERS
    ret_db = SimpleNamespace(gateway_authorizations={aid: dict(post_a)}, reservations={}, generation_records={gid: dict(gen_row)})
    c_ret_ok = OC(
        seq=1, owner="zero_reap_settle", call_actor="request", op_kind="zero_reap_settle", op_now=gen_ts,
        gen_rows={gid: gen_row},
    )
    async_v1_answers._verify_retention_timestamps(
        ret_db, auth_id=aid, res_id=None, commit_before=reap_ts, commit_after=gen_ts,
        case_id="ret_ok", commits=(c_ret_ok,),
    )
    c_ret_bad_ts = replace(c_ret_ok, gen_rows={gid: dict(gen_row, terminal_at=reap_ts)})
    with pytest.raises(AssertionError, match="generation"):
        async_v1_answers._verify_retention_timestamps(
            ret_db, auth_id=aid, res_id=None, commit_before=reap_ts, commit_after=gen_ts,
            case_id="ret_bad_ts", commits=(c_ret_bad_ts,),
        )
    c_ret_unguarded_clear = OC(
        seq=1, owner="zero_reap_settle", call_actor="request",
        auth_changes={aid: (reap_ts, None, True, False)},
    )
    with pytest.raises(AssertionError, match="without outstanding sibling"):
        async_v1_answers._verify_retention_timestamps(
            SimpleNamespace(gateway_authorizations={aid: dict(post_a, terminal_at=None)}, reservations={}, generation_records={}),
            auth_id=aid, res_id=None, commit_before=reap_ts, commit_after=gen_ts,
            case_id="ret_clear", commits=(c_ret_unguarded_clear,),
        )
    c_ret_arm = OC(
        seq=1, owner="zero_reap_settle", call_actor="request",
        auth_changes={aid: (None, gen_ts, True, False)},
    )
    with pytest.raises(AssertionError, match="non-arming"):
        async_v1_answers._verify_retention_timestamps(
            SimpleNamespace(gateway_authorizations={aid: dict(post_a, terminal_at=gen_ts)}, reservations={}, generation_records={}),
            auth_id=aid, res_id=None, commit_before=reap_ts, commit_after=gen_ts,
            case_id="ret_arm", commits=(c_ret_arm,),
        )

    # Handler enqueue may clear reservation terminal_at only on worker + admit_zero_reap + unrecorded zero-reap settle.
    enq_ob = {"authorization_id": aid, "intent_kind": "settle", "reservation_id": rid, "status": "pending"}
    res_cleared_db = SimpleNamespace(
        gateway_authorizations={aid: dict(pre_a)},
        reservations={rid: {"authorization_id": aid, "settled": True, "terminal_at": None}},
        generation_records={},
    )
    c_enq_ok = OC(
        seq=1,
        owner="tr_async_settle_enqueue",
        call_actor="worker",
        admit_zero_reap=True,
        zero_reap_admit_auth_states=((aid, True, True, False),),
        outbox_post={(aid, "settle"): enq_ob},
        res_pre={rid: {"authorization_id": aid, "settled": True, "terminal_at": reap_ts}},
        res_post={rid: {"authorization_id": aid, "settled": True, "terminal_at": None}},
        res_changes={rid: (reap_ts, None, True, True)},
    )
    async_v1_answers._verify_retention_timestamps(
        res_cleared_db, auth_id=aid, res_id=rid, commit_before=reap_ts, commit_after=gen_ts,
        case_id="enq_zr_ok", commits=(c_enq_ok,),
    )
    for label, bad_enq in (
        ("flag_false", replace(c_enq_ok, admit_zero_reap=False)),
        ("actor_request", replace(c_enq_ok, call_actor="request")),
        ("unmarked", replace(c_enq_ok, zero_reap_admit_auth_states=((aid, True, False, False),))),
        ("recorded", replace(c_enq_ok, zero_reap_admit_auth_states=((aid, True, True, True),))),
        ("refund", replace(c_enq_ok, outbox_post={(aid, "refund"): dict(enq_ob, intent_kind="refund")})),
        ("wrong_res_auth", replace(
            c_enq_ok,
            res_pre={rid: {"authorization_id": "auth-other", "settled": True, "terminal_at": reap_ts}},
            res_post={rid: {"authorization_id": "auth-other", "settled": True, "terminal_at": None}},
        )),
    ):
        with pytest.raises(AssertionError, match="without outstanding sibling"):
            async_v1_answers._verify_retention_timestamps(
                res_cleared_db, auth_id=aid, res_id=rid, commit_before=reap_ts, commit_after=gen_ts,
                case_id=f"enq_zr_{label}", commits=(bad_enq,),
            )

    # 2. SpannerSettleOutbox.mark guard_zero_reap and expected_intent_inputs against fake Spanner + synthetic guards.
    for variant in ("pending_unrecorded", "done_recorded", "done_refund", "superseded_inputs"):
        case, rt, stg, st, db = _seed_zero_reaped_case(
            kind="refund" if variant == "done_refund" else "settle",
            mode="async",
            finalized_generation_id=gid if variant == "done_recorded" else None,
            typed_generation_id=gid if variant == "done_recorded" else None,
            tag=f"ctrl:mark:{variant}",
        )
        raw = case.wire_bytes()
        parsed = handler.parse(raw)
        row = handler.intent(parsed, handler.verify(parsed, rt, case.kind, async_v1.NOW), handler.price(parsed))
        outbox = SpannerSettleOutbox(db, st._param_types)
        with async_v1_answers._pinned_wall_time(async_v1.NOW):
            if variant == "pending_unrecorded":
                with storage_gcp_async_settle.admit_zero_reap_settle(True):
                    storage_gcp_async_settle.enqueue(outbox, row, float("inf"))
            else:
                outbox.enqueue(row)
        assert outbox._claim_one(row, owner="w1", lease_until="2099-01-01T00:00:00Z") is True
        m_commits: list[Any] = []
        exp_inputs = ("stale",) if variant == "superseded_inputs" else None
        with (
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=m_commits),
        ):
            res_status = outbox.mark(
                aid, case.kind, done=False, error="expired", lease_owner="w1",
                expected_intent_inputs=exp_inputs, guard_zero_reap=(variant != "superseded_inputs"),
            )
        assert len(m_commits) == 1
        ob_k = (aid, case.kind)
        if variant in ("done_recorded", "done_refund"):
            assert res_status == "done" and db.settle_outbox[ob_k]["attempts"] == 1
        elif variant == "pending_unrecorded":
            assert res_status == "pending" and db.settle_outbox[ob_k]["attempts"] == 0
            assert db.settle_outbox[ob_k]["last_error"] == "zero-reap reconciliation pending"
        else:
            assert res_status == "pending" and db.settle_outbox[ob_k]["attempts"] == 0
        async_v1_answers._verify_outbox_row_transition(
            m_commits[0], ob_k, m_commits[0].outbox_pre[ob_k], m_commits[0].outbox_post[ob_k], ctx=(variant,),
        )

    MC = async_v1_answers._OutboxMarkCall
    pre_m = {
        "settle_origin": "typed", "reservation_id": rid, "actual_cost_micro": 75,
        "selected_endpoint_id": "ep", "model_id": "m", "selected_usage_type": "Credits",
        "status": "pending", "attempts": 2, "settle_body": "{}",
        "lease_owner": "w1", "leased_until": "2099-01-01T00:00:00Z",
        "last_error": None, "next_attempt_at": None,
        "updated_at": "2026-10-06T00:00:01Z", "terminal_at": None,
    }
    post_m_done = {**pre_m, "status": "done", "attempts": 3, "settle_body": None, "lease_owner": None, "leased_until": None, "terminal_at": "2026-10-06T00:00:01Z"}
    post_m_same = {**pre_m, "lease_owner": None, "leased_until": None, "next_attempt_at": "2026-10-06T00:00:01Z"}
    post_m_zr_note = {**post_m_same, "last_error": "zero-reap reconciliation pending"}
    for pattern, mark_call, states, post_row in (
        ("superseded or not done/guarded", MC(done=False, guard_zero_reap=False, lease_owner="w1"), (), post_m_done),
        ("superseded or not done/guarded", MC(done=False, guard_zero_reap=True, lease_owner="w1"), ((aid, True, True, False),), post_m_done),
        ("attempts mismatch", MC(done=False, guard_zero_reap=False, lease_owner="w1"), (), post_m_same),
        ("last_error mismatch", MC(done=False, guard_zero_reap=False, expected_intent_inputs=("stale",), lease_owner="w1"), (), post_m_zr_note),
        ("expected status done", MC(done=False, guard_zero_reap=True, lease_owner="w1"), ((aid, True, True, True),), post_m_zr_note),
    ):
        c_m = OC(seq=1, owner="outbox_mark", mark_call=mark_call, mark_zero_reap_auth_states=states)
        with pytest.raises(AssertionError, match=pattern):
            async_v1_answers._verify_outbox_row_transition(c_m, (aid, "settle"), pre_m, post_row, ctx=(pattern,))

    # 3. MemoryHandoff against fake Spanner: fresh enqueue retention, dead-duplicate record, malformed drop, conflict drop.
    c_mem, rt_m, stg_m, st_m, db_m = _seed_zero_reaped_case(mode="async", fixture="memory", tag="ctrl:mem_fresh")
    assert isinstance(rt_m.memory, MemoryHandoff)
    with async_v1_answers._swap_store(st_m), async_v1_answers._pinned_wall_time(async_v1.NOW):
        assert handler.handle(c_mem.wire_bytes(), kind="settle", runtime=rt_m, settings=stg_m, started=handler.time.monotonic(), synchronous=False).status_code == 202
    t0 = dt.datetime.now(dt.UTC)
    mc: list[Any] = []
    with async_v1_answers._swap_store(st_m), async_v1_answers._pinned_wall_time(async_v1.NOW), async_v1_answers._observe_money_bookings(target_store=st_m, target_db=db_m, commits=mc):
        assert rt_m.memory.write_once() is True
    t1 = dt.datetime.now(dt.UTC)
    assert db_m.reservations[rid]["terminal_at"] is None
    async_v1_answers._verify_retention_timestamps(
        db_m, auth_id=aid, res_id=rid, commit_before=t0, commit_after=t1, case_id="mem_fresh", commits=mc,
    )

    # Dead matching duplicate via MemoryHandoff._finish_zero_reap passes zero-reap state model checks once.
    c_md, rt_md, stg_md, st_md, db_md = _seed_zero_reaped_case(mode="async", fixture="memory", tag="ctrl:mem_dead_ok")
    assert isinstance(rt_md.memory, MemoryHandoff)
    raw_md = c_md.wire_bytes()
    p_md = handler.parse(raw_md)
    r_md = handler.intent(p_md, handler.verify(p_md, rt_md, "settle", async_v1.NOW), handler.price(p_md))
    with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
        storage_gcp_async_settle.enqueue(SpannerSettleOutbox(db_md, st_md._param_types), r_md, float("inf"))
    db_md.settle_outbox[(aid, "settle")].update(status="dead", attempts=8)
    with async_v1_answers._swap_store(st_md), async_v1_answers._pinned_wall_time(async_v1.NOW):
        assert handler.handle(raw_md, kind="settle", runtime=rt_md, settings=stg_md, started=handler.time.monotonic(), synchronous=False).status_code == 202
    md_commits: list[Any] = []
    with async_v1_answers._swap_store(st_md), async_v1_answers._pinned_wall_time(async_v1.NOW), async_v1_answers._observe_money_bookings(target_store=st_md, target_db=db_md, commits=md_commits):
        assert rt_md.memory.write_once() is True
    assert not rt_md.memory.index and len(md_commits) == 1
    async_v1_answers._verify_auth_res_transitions(
        md_commits, db=db_md, auth_id=aid, res_id=rid, pre_gateway_request_id=None, case_id="mem_dead_ok",
    )
    assert async_v1_answers._verify_zero_reap_settle_commits(md_commits, case_id="mem_dead_ok") == frozenset({aid})

    # Dead malformed settle duplicate drops with warning and writes nothing.
    c_bad, rt_bad, stg_bad, st_bad, db_bad = _seed_zero_reaped_case(mode="async", fixture="memory", tag="ctrl:mem_bad_dead")
    assert isinstance(rt_bad.memory, MemoryHandoff)
    raw_bad = c_bad.wire_bytes()
    p_bad = handler.parse(raw_bad)
    r_bad = handler.intent(p_bad, handler.verify(p_bad, rt_bad, "settle", async_v1.NOW), handler.price(p_bad))
    with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
        storage_gcp_async_settle.enqueue(SpannerSettleOutbox(db_bad, st_bad._param_types), r_bad, float("inf"))
    db_bad.settle_outbox[(aid, "settle")].update(status="dead", attempts=8, settle_body="{not-json")
    with async_v1_answers._swap_store(st_bad), async_v1_answers._pinned_wall_time(async_v1.NOW):
        assert handler.handle(raw_bad, kind="settle", runtime=rt_bad, settings=stg_bad, started=handler.time.monotonic(), synchronous=False).status_code == 202
    bad_commits: list[Any] = []
    with (
        caplog.at_level(logging.WARNING, logger="trusted_router.services.async_settle_memory"),
        async_v1_answers._swap_store(st_bad),
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        async_v1_answers._observe_money_bookings(target_store=st_bad, target_db=db_bad, commits=bad_commits),
    ):
        assert rt_bad.memory.write_once() is True
    assert not rt_bad.memory.index and not bad_commits
    assert any("dead_malformed_zero_reap_intent" in rec.message for rec in caplog.records)

    # Pending conflicting-payload duplicate drops without writing generation records.
    c_cf, rt_cf, stg_cf, st_cf, db_cf = _seed_zero_reaped_case(mode="async", fixture="memory", tag="ctrl:mem_conflict")
    assert isinstance(rt_cf.memory, MemoryHandoff)
    raw_cf = c_cf.wire_bytes()
    p_cf = handler.parse(raw_cf)
    r_cf = handler.intent(p_cf, handler.verify(p_cf, rt_cf, "settle", async_v1.NOW), handler.price(p_cf))
    with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
        storage_gcp_async_settle.enqueue(SpannerSettleOutbox(db_cf, st_cf._param_types), r_cf, float("inf"))
    db_cf.settle_outbox[(aid, "settle")]["payload_hash"] = "0" * 64
    with async_v1_answers._swap_store(st_cf), async_v1_answers._pinned_wall_time(async_v1.NOW):
        assert handler.handle(raw_cf, kind="settle", runtime=rt_cf, settings=stg_cf, started=handler.time.monotonic(), synchronous=False).status_code == 202
    cf_commits: list[Any] = []
    with async_v1_answers._swap_store(st_cf), async_v1_answers._pinned_wall_time(async_v1.NOW), async_v1_answers._observe_money_bookings(target_store=st_cf, target_db=db_cf, commits=cf_commits):
        assert rt_cf.memory.write_once() is True
    assert not rt_cf.memory.index and not cf_commits and not db_cf.generation_records

    # 4. InMemoryStore: handler returns sync_required(unsupported_cohort) and apply_frozen_settle parks typed unavailable.
    mem_store = InMemoryStore()
    c_im, rt_im, stg_im, st_sp, _db_sp = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:inmemory")
    seeded_auth = st_sp.get_gateway_authorization(aid)
    assert seeded_auth is not None and seeded_auth.zero_reap_at is not None
    mem_store.api_keys.gateway_authorizations[aid] = seeded_auth
    assert not hasattr(mem_store, "typed_record_zero_reap_settle")
    raw_im = c_im.wire_bytes()
    p_im = handler.parse(raw_im)
    r_im = handler.intent(p_im, handler.verify(p_im, rt_im, "settle", async_v1.NOW), handler.price(p_im))
    with async_v1_answers._swap_store(mem_store), async_v1_answers._pinned_wall_time(async_v1.NOW):
        im_resp = handler.handle(raw_im, kind="settle", runtime=rt_im, settings=stg_im, started=handler.time.monotonic(), synchronous=True)
        assert im_resp.status_code == 200
        im_doc = json.loads(im_resp.body)["data"]
        assert im_doc["acceptance"]["status"] == "sync_required" and im_doc["reason"] == "unsupported_cohort"
        applied = settle_outbox_apply.apply_frozen_settle(r_im)
    assert applied == settle_outbox_apply.ApplyOutcome.PARK_TYPED_UNAVAILABLE
    live_mem_auth = mem_store.get_gateway_authorization(aid)
    assert live_mem_auth is not None and live_mem_auth.finalized_generation_id is None


def _make_sample_generation(auth_id: str, *, app: str = "") -> Any:
    from trusted_router import storage_models

    return storage_models.Generation(
        id=storage_models.generation_id_for_authorization(auth_id),
        request_id="req-zr-r33",
        workspace_id=async_v1.WORKSPACE_ID,
        key_hash=async_v1.KEY_ID,
        model="fixture-lab/billing-v1",
        provider_name="Fixture Provider",
        app=app,
        tokens_prompt=100,
        tokens_completion=50,
        total_cost_microdollars=75,
        usage_type=storage_models.UsageType.CREDITS,
        speed_tokens_per_second=0.0,
        finish_reason="stop",
        status="success",
        streamed=False,
        provider="fixture-provider",
        region="us-central1",
        created_at="2026-10-06T00:00:01Z",
    )


def test_r33_attribution_rejects_frameless_partial_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """REVIEW9a 1: call sites are checked even when functools.partial adds no Python frame."""
    import functools

    case, rt, _stg, store, db = _seed_zero_reaped_case(mode="async", fixture="outbox", tag="ctrl:r33_partial")
    stg = async_v1_refused.make_settings(async_settle_handoff_mode="outbox", async_settle_enabled=False)
    raw = case.wire_bytes()
    parsed = handler.parse(raw)
    row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
    with monkeypatch.context() as mp:
        mp.setattr(timing, "stop_validation", functools.partial(handler._apply_with_zero_reap, row))
        with pytest.raises(AssertionError, match="zero-reap settle committed outside request or worker context"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r33_partial_zr", group="fault", raw=raw, kind="settle",
                runtime=rt, settings=stg, synchronous=False, now=async_v1.NOW, store=store, db=db,
            )


def test_r33_attribution_rejects_detached_handle_and_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    """REVIEW9a 2: entry and apply endpoints require code identity, not filename and function name."""
    import inspect

    case, rt, stg, store, db = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r33_det_handle")
    raw = case.wire_bytes()
    parsed = handler.parse(raw)
    row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))

    ns_h: dict[str, Any] = {"apply_frozen_settle": settle_outbox_apply.apply_frozen_settle}
    exec(  # noqa: S102 - synthetic detached entry control compiled against local module path
        compile("def handle(row):\n    return apply_frozen_settle(row)\n", str(inspect.getsourcefile(handler)), "exec"),
        ns_h,
    )
    with pytest.raises(AssertionError, match="outside request or worker context"):
        with (
            async_v1_answers._swap_store(store),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=store, target_db=db),
            async_v1_answers._request_handler_scope(),
        ):
            ns_h["handle"](row)

    # Detached apply_frozen_settle compiled against settle_outbox_apply without installing it is refused.
    case2, rt2, stg2, store2, db2 = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r33_det_apply")
    from trusted_router.types import UsageType

    ns_a: dict[str, Any] = {
        "apply_mod": settle_outbox_apply,
        "_make_gen": _make_sample_generation,
        "UsageType": UsageType,
    }
    exec(  # noqa: S102 - synthetic detached apply control compiled against local module path
        compile(
            "def apply_frozen_settle(row):\n"
            "    auth = apply_mod.STORE.get_gateway_authorization(row.authorization_id)\n"
            "    return apply_mod._apply_typed(row, auth, True, UsageType.CREDITS, _make_gen(row.authorization_id), None, None, None)\n",
            str(inspect.getsourcefile(settle_outbox_apply)),
            "exec",
        ),
        ns_a,
    )

    def _call_detached(r: Any) -> Any:
        return ns_a["apply_frozen_settle"](r)

    with monkeypatch.context() as mp:
        mp.setattr(settle_outbox_apply, "apply_frozen_settle", _call_detached)
        with pytest.raises(AssertionError, match="outside request or worker context"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r33_det_apply", group="fault", raw=case2.wire_bytes(), kind="settle",
                runtime=rt2, settings=stg2, synchronous=True, now=async_v1.NOW, store=store2, db=db2,
            )


def test_r33_attribution_validates_worker_scope_and_explicit_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """REVIEW9a 3: automatic worker scope walks call sites; explicit fixtures opt in via _booking_actor."""
    import functools

    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    aid = async_v1.AUTH_ID
    captured_zr = SpannerStore.typed_record_zero_reap_settle

    def _prep_memory(tag: str) -> tuple[Any, Any, Any, Any]:
        c, rt, stg, st, db = _seed_zero_reaped_case(mode="async", fixture="memory", tag=tag)
        assert isinstance(rt.memory, MemoryHandoff)
        raw = c.wire_bytes()
        parsed = handler.parse(raw)
        row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
        with async_v1_answers._swap_store(st), async_v1_answers._pinned_wall_time(async_v1.NOW):
            assert handler.handle(raw, kind="settle", runtime=rt, settings=stg, started=handler.time.monotonic(), synchronous=False).status_code == 202
        return rt.memory, st, db, row

    for mode in ("direct_hook", "partial_hook", "finish_zero_reap_hook", "captured_writer_hook"):
        ram, st, db, row = _prep_memory(f"ctrl:r33_w_{mode}")
        gen = _make_sample_generation(aid)
        if mode == "direct_hook":
            def _hook(_st: Any = st, _g: Any = gen, _db: Any = db) -> Any:
                _st.typed_record_zero_reap_settle(aid, generation=_g)
                return SpannerSettleOutbox(_db, _st._param_types)
            ram.outbox = _hook
        elif mode == "partial_hook":
            ram.outbox = functools.partial(st.typed_record_zero_reap_settle, aid, generation=gen)
        elif mode == "finish_zero_reap_hook":
            ram.outbox = functools.partial(ram._finish_zero_reap, row)
        else:
            def _cap_hook(_st: Any = st, _g: Any = gen, _db: Any = db) -> Any:
                captured_zr(_st, aid, generation=_g)
                return SpannerSettleOutbox(_db, _st._param_types)
            ram.outbox = _cap_hook
        with pytest.raises(AssertionError, match="zero-reap settle committed outside request or worker context"):
            with (
                async_v1_answers._swap_store(st),
                async_v1_answers._pinned_wall_time(async_v1.NOW),
                async_v1_answers._observe_money_bookings(target_store=st, target_db=db),
            ):
                ram.write_once()

    # An explicit worker actor in the hook still attributes cleanly.
    ram_ok, st_ok, db_ok, _row_ok = _prep_memory("ctrl:r33_w_explicit")
    commits_ok: list[Any] = []

    def _explicit_hook() -> Any:
        with async_v1_answers._booking_actor("worker"):
            st_ok.typed_record_zero_reap_settle(aid, generation=_make_sample_generation(aid))
        raise RuntimeError("stop after explicit hook")

    ram_ok.outbox = _explicit_hook
    with (
        async_v1_answers._swap_store(st_ok),
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        async_v1_answers._observe_money_bookings(target_store=st_ok, target_db=db_ok, commits=commits_ok),
    ):
        assert ram_ok.write_once() is True
    assert len(commits_ok) == 1 and commits_ok[0].owner == "zero_reap_settle" and commits_ok[0].call_actor == "worker"

    # A hook inside drain_settle_outbox.purge_done calling the zero-reap writer directly is refused.
    _cd, _rtd, stgd, std, dbd = _seed_zero_reaped_case(mode="async", fixture="outbox", tag="ctrl:r33_w_drain")
    orig_purge = SpannerSettleOutbox.purge_done

    def _purge_hook(self: Any, *a: Any, **kw: Any) -> Any:
        if getattr(self, "_database", None) is dbd:
            std.typed_record_zero_reap_settle(aid, generation=_make_sample_generation(aid))
        return orig_purge(self, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "purge_done", _purge_hook)
        with pytest.raises(AssertionError, match="zero-reap settle committed outside request or worker context"):
            with (
                async_v1_answers._swap_store(std),
                async_v1_answers._pinned_wall_time(async_v1.NOW),
                async_v1_answers._observe_money_bookings(target_store=std, target_db=dbd),
            ):
                settle_outbox_drain.drain_settle_outbox(1, settings=stgd)


def test_r33_outbox_mark_guard_zero_reap_and_supersession() -> None:
    """REVIEW9b 1: outbox.mark follows storage_gcp_settle_outbox.py:842-944 on zero-reap guard and supersession."""
    from trusted_router import storage_gcp_async_settle, storage_models
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox, frozen_intent_inputs

    aid = async_v1.AUTH_ID
    gid = storage_models.generation_id_for_authorization(aid)

    def _run_mark(
        *,
        recorded: bool = False,
        kind: Literal["settle", "refund"] = "settle",
        pre_last_error: str | None = None,
        guard_zero_reap: bool,
        use_stale_inputs: bool = False,
        use_matching_inputs: bool = False,
        attempts: int = 7,
        tag: str,
    ) -> tuple[Any, str | None]:
        case, rt, _stg, st, db = _seed_zero_reaped_case(
            kind=kind,
            mode="async",
            finalized_generation_id=gid if recorded else None,
            typed_generation_id=gid if recorded else None,
            tag=tag,
        )
        raw = case.wire_bytes()
        parsed = handler.parse(raw)
        row = handler.intent(parsed, handler.verify(parsed, rt, kind, async_v1.NOW), handler.price(parsed))
        outbox = SpannerSettleOutbox(db, st._param_types)
        with async_v1_answers._pinned_wall_time(async_v1.NOW):
            if not recorded and kind == "settle":
                with storage_gcp_async_settle.admit_zero_reap_settle(True):
                    storage_gcp_async_settle.enqueue(outbox, row, float("inf"))
            else:
                outbox.enqueue(row)
        ob_k = (aid, kind)
        db.settle_outbox[ob_k].update(attempts=attempts, last_error=pre_last_error)
        assert outbox._claim_one(row, owner="w1", lease_until="2099-01-01T00:00:00Z") is True
        live = outbox.get(aid, kind)
        assert live is not None
        exp_inputs = ("stale",) if use_stale_inputs else (frozen_intent_inputs(live) if use_matching_inputs else None)
        commits: list[Any] = []
        with (
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
        ):
            status = outbox.mark(
                aid, kind, done=False, error="expired", lease_owner="w1",
                expected_intent_inputs=exp_inputs, guard_zero_reap=guard_zero_reap,
            )
        assert len(commits) == 1
        return commits[0], status

    # 1. Guarded, outstanding zero-reap settle must remain pending with attempts preserved (not dead/incremented).
    c_guard, st_guard = _run_mark(recorded=False, guard_zero_reap=True, use_matching_inputs=True, tag="ctrl:r33_m_guard")
    ob_k = (aid, "settle")
    assert st_guard == "pending"
    async_v1_answers._verify_outbox_row_transition(
        c_guard, ob_k, c_guard.outbox_pre[ob_k], c_guard.outbox_post[ob_k], ctx=("r33_m_guard_ok",),
    )
    bad_dead = {
        **c_guard.outbox_post[ob_k], "status": "dead", "attempts": 8, "last_error": "expired", "next_attempt_at": None,
    }
    with pytest.raises(AssertionError, match="pending|attempts"):
        async_v1_answers._verify_outbox_row_transition(c_guard, ob_k, c_guard.outbox_pre[ob_k], bad_dead, ctx=("r33_m_dead",))
    bad_inc = {**c_guard.outbox_post[ob_k], "attempts": 8}
    with pytest.raises(AssertionError, match="attempts"):
        async_v1_answers._verify_outbox_row_transition(c_guard, ob_k, c_guard.outbox_pre[ob_k], bad_inc, ctx=("r33_m_inc",))

    # 2. Matching expected_intent_inputs (not superseded) with guard_zero_reap=False cannot preserve attempts.
    c_match, st_match = _run_mark(
        recorded=False, guard_zero_reap=False, use_matching_inputs=True, attempts=2, tag="ctrl:r33_m_match",
    )
    assert st_match == "pending" and c_match.outbox_post[ob_k]["attempts"] == 3
    bad_preserve = {
        **c_match.outbox_post[ob_k], "attempts": 2, "next_attempt_at": c_match.outbox_post[ob_k]["updated_at"],
    }
    with pytest.raises(AssertionError, match="attempts"):
        async_v1_answers._verify_outbox_row_transition(
            c_match, ob_k, c_match.outbox_pre[ob_k], bad_preserve, ctx=("r33_m_match_pres",),
        )

    # 3. Supersession beats guard_zero_reap=True even when the zero-reaped auth is already recorded.
    c_prec, st_prec = _run_mark(
        recorded=True, pre_last_error="prior", guard_zero_reap=True, use_stale_inputs=True, attempts=2, tag="ctrl:r33_m_prec",
    )
    assert st_prec == "pending" and c_prec.outbox_post[ob_k]["attempts"] == 2 and c_prec.outbox_post[ob_k]["last_error"] == "prior"
    async_v1_answers._verify_outbox_row_transition(
        c_prec, ob_k, c_prec.outbox_pre[ob_k], c_prec.outbox_post[ob_k], ctx=("r33_m_prec_ok",),
    )
    bad_done = {
        **c_prec.outbox_post[ob_k], "status": "done", "attempts": 3, "settle_body": None,
        "last_error": None, "next_attempt_at": None, "terminal_at": c_prec.outbox_post[ob_k]["updated_at"],
    }
    with pytest.raises(AssertionError, match="pending|superseded"):
        async_v1_answers._verify_outbox_row_transition(c_prec, ob_k, c_prec.outbox_pre[ob_k], bad_done, ctx=("r33_m_prec_done",))

    # 4. Guarded recorded settle (not superseded) must transition to done, not dead or pending.
    c_rec, st_rec = _run_mark(recorded=True, guard_zero_reap=True, attempts=7, tag="ctrl:r33_m_rec")
    assert st_rec == "done"
    bad_rec_dead = {
        **c_rec.outbox_pre[ob_k], "status": "dead", "attempts": 8, "lease_owner": None, "leased_until": None,
        "last_error": "expired", "next_attempt_at": None, "updated_at": c_rec.outbox_post[ob_k]["updated_at"],
    }
    with pytest.raises(AssertionError, match="done"):
        async_v1_answers._verify_outbox_row_transition(c_rec, ob_k, c_rec.outbox_pre[ob_k], bad_rec_dead, ctx=("r33_m_rec_dead",))


def test_r33_outbox_mark_accepts_superseded_zero_reap_note() -> None:
    """REVIEW9b 1: superseded inputs preserve an existing zero-reap reconciliation pending note even when guard_zero_reap=False."""
    from trusted_router import storage_gcp_async_settle
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    aid = async_v1.AUTH_ID
    ob_k = (aid, "settle")
    case, rt, _stg, st, db = _seed_zero_reaped_case(kind="settle", mode="async", tag="ctrl:r33_m_sup_err")
    raw = case.wire_bytes()
    parsed = handler.parse(raw)
    row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
    outbox = SpannerSettleOutbox(db, st._param_types)
    with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
        storage_gcp_async_settle.enqueue(outbox, row, float("inf"))
    db.settle_outbox[ob_k].update(attempts=2, last_error="zero-reap reconciliation pending")
    assert outbox._claim_one(row, owner="w1", lease_until="2099-01-01T00:00:00Z") is True
    commits: list[Any] = []
    with (
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
    ):
        status = outbox.mark(
            aid, "settle", done=False, error="expired", lease_owner="w1",
            expected_intent_inputs=("stale",), guard_zero_reap=False,
        )
    assert status == "pending" and len(commits) == 1
    assert commits[0].outbox_post[ob_k]["last_error"] == "zero-reap reconciliation pending"
    async_v1_answers._verify_outbox_row_transition(
        commits[0], ob_k, commits[0].outbox_pre[ob_k], commits[0].outbox_post[ob_k], ctx=("r33_m_sup_err_ok",),
    )
    bad_sup_err = {**commits[0].outbox_post[ob_k], "last_error": "expired"}
    with pytest.raises(AssertionError, match="last_error"):
        async_v1_answers._verify_outbox_row_transition(
            commits[0], ob_k, commits[0].outbox_pre[ob_k], bad_sup_err, ctx=("r33_m_sup_mut",),
        )


def test_r33_zero_reap_atomic_done_mark_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """REVIEW9b 3: typed_record_zero_reap_settle must mark an eligible unleased pending intent done."""
    from trusted_router import storage_gcp_async_settle, storage_gcp_settle_outbox
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    aid = async_v1.AUTH_ID
    case, rt, stg, st, db = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r33_zr_skip_mark")
    raw = case.wire_bytes()
    parsed = handler.parse(raw)
    row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
    outbox = SpannerSettleOutbox(db, st._param_types)
    with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
        storage_gcp_async_settle.enqueue(outbox, row, float("inf"))

    # Skipping mark_done_unleased_tx and returning outbox_marked=False on an eligible row is rejected.
    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_settle_outbox, "mark_done_unleased_tx", lambda *_a, **_kw: False)
        with pytest.raises(AssertionError, match="outbox_marked|skipped marking"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r33_zr_skip_mark", group="fault", raw=raw, kind="settle",
                runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
            )

    # Observer rejects skipping a legacy (async_version=None) row, and direct _verify_zero_reap_settle_commits rejects it too.
    _cl, _rtl, _stgl, stl, dbl = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r33_zr_leg_skip")
    outbox_l = SpannerSettleOutbox(dbl, stl._param_types)
    with async_v1_answers._pinned_wall_time(async_v1.NOW):
        outbox_l.enqueue(replace(row, async_version=None, payload_hash=None))
    commits_l: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_settle_outbox, "mark_done_unleased_tx", lambda *_a, **_kw: False)
        with pytest.raises(AssertionError, match="outbox_marked|skipped marking"):
            with (
                async_v1_answers._swap_store(stl),
                async_v1_answers._pinned_wall_time(async_v1.NOW),
                async_v1_answers._observe_money_bookings(target_store=stl, target_db=dbl, commits=commits_l),
                async_v1_answers._booking_actor("worker"),
            ):
                stl.typed_record_zero_reap_settle(
                    aid, generation=_make_sample_generation(aid), mark_intent="settle",
                )
    assert len(commits_l) == 1
    with pytest.raises(AssertionError, match="skipped marking eligible settle intent done"):
        async_v1_answers._verify_zero_reap_settle_commits(commits_l, case_id="ctrl_r33_zr_leg_skip")

    # When mark_intent=None, an eligible row is intentionally left unmarked (outbox_marked=None).
    _cn, _rtn, _stgn, stn, dbn = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r33_zr_nomark")
    with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
        storage_gcp_async_settle.enqueue(SpannerSettleOutbox(dbn, stn._param_types), row, float("inf"))
    commits_n: list[Any] = []
    with (
        async_v1_answers._swap_store(stn),
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        async_v1_answers._observe_money_bookings(target_store=stn, target_db=dbn, commits=commits_n),
        async_v1_answers._booking_actor("worker"),
    ):
        res_n = stn.typed_record_zero_reap_settle(
            aid, generation=_make_sample_generation(aid), mark_intent=None, intent_payload_hash=row.payload_hash,
        )
    assert res_n is not None and res_n[0].outbox_marked is None
    assert dbn.settle_outbox[(aid, "settle")]["status"] == "pending"
    async_v1_answers._verify_zero_reap_settle_commits(commits_n, case_id="ctrl_r33_zr_nomark")

    # Non-v1, non-null async_version with intent_payload_hash=None is not marked done (storage_gcp.py:6288).
    _cv2, _rtv2, _stgv2, stv2, dbv2 = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r33_zr_v2")
    with async_v1_answers._pinned_wall_time(async_v1.NOW):
        SpannerSettleOutbox(dbv2, stv2._param_types).enqueue(replace(row, async_version=None, payload_hash=None))
    dbv2.settle_outbox[(aid, "settle")]["async_version"] = 2
    commits_v2: list[Any] = []
    with (
        async_v1_answers._swap_store(stv2),
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        async_v1_answers._observe_money_bookings(target_store=stv2, target_db=dbv2, commits=commits_v2),
        async_v1_answers._booking_actor("worker"),
    ):
        res_v2 = stv2.typed_record_zero_reap_settle(
            aid, generation=_make_sample_generation(aid), mark_intent="settle",
        )
    assert res_v2 is not None and res_v2[0].outbox_marked is False
    assert dbv2.settle_outbox[(aid, "settle")]["status"] == "pending"
    async_v1_answers._verify_zero_reap_settle_commits(commits_v2, case_id="ctrl_r33_zr_v2")


def test_r33_zero_reap_reservation_retention_repair_data() -> None:
    """REVIEW9b 4: zero-reap retention uses the outbox-returned reservation_id and permits a different reservation auth."""
    from trusted_router import storage_gcp_async_settle
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    aid = async_v1.AUTH_ID
    other_aid = "auth-repair-owner-r33"
    repair_rid = "res-repair-r33"
    prior_iso = "2026-10-05T00:00:00Z"

    def _run_repair(
        *,
        res_id_in_outbox: str,
        guard_other_auth: bool = False,
        sibling_refund_on_aid: bool = False,
        pre_res_ta: Any = None,
        tag: str,
    ) -> tuple[Any, Any, list[Any], Any]:
        case, rt, stg, st, db = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag=tag)
        raw = case.wire_bytes()
        parsed = handler.parse(raw)
        row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
        outbox = SpannerSettleOutbox(db, st._param_types)
        with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
            storage_gcp_async_settle.enqueue(outbox, row, float("inf"))
        db.gateway_authorizations[other_aid] = {
            **db.gateway_authorizations[aid], "authorization_id": other_aid, "reservation_id": res_id_in_outbox,
        }
        base_res = dict(db.reservations[async_v1.RESERVATION_ID])
        db.reservations[res_id_in_outbox] = {
            **base_res,
            "reservation_id": res_id_in_outbox,
            "authorization_id": other_aid,
            "settled": True,
            "terminal_at": pre_res_ta,
        }
        db.settle_outbox[(aid, "settle")]["reservation_id"] = res_id_in_outbox
        if guard_other_auth:
            db.settle_outbox[(other_aid, "settle")] = {
                **db.settle_outbox[(aid, "settle")], "authorization_id": other_aid, "status": "pending",
            }
        if sibling_refund_on_aid:
            db.settle_outbox[(aid, "refund")] = {
                **db.settle_outbox[(aid, "settle")], "intent_kind": "refund", "status": "pending",
            }
        commits: list[Any] = []
        with (
            async_v1_answers._swap_store(st),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
            async_v1_answers._request_handler_scope(),
        ):
            resp = handler.handle(
                raw, kind="settle", runtime=rt, settings=stg, started=handler.time.monotonic(), synchronous=True,
            )
        assert resp.status_code == 200
        return st, db, commits, case

    # 1. Same reservation_id as target, owned by other_aid (unguarded): armed with done timestamp.
    _st1, db1, c1, _ = _run_repair(res_id_in_outbox=async_v1.RESERVATION_ID, tag="ctrl:r33_rep_arm_same")
    assert db1.reservations[async_v1.RESERVATION_ID]["terminal_at"] == "2026-10-06T00:00:01Z"
    async_v1_answers._verify_zero_reap_settle_commits(c1, case_id="r33_rep_arm_same")
    async_v1_answers._verify_auth_res_transitions(
        c1, db=db1, auth_id=aid, res_id=async_v1.RESERVATION_ID, pre_gateway_request_id=None, case_id="r33_rep_arm_same",
    )

    # 2. Distinct outbox reservation_id (repair_rid), owned by other_aid (unguarded): armed and accepted.
    _st2, db2, c2, _ = _run_repair(res_id_in_outbox=repair_rid, tag="ctrl:r33_rep_arm_diff")
    assert db2.reservations[repair_rid]["terminal_at"] == "2026-10-06T00:00:01Z"
    async_v1_answers._verify_zero_reap_settle_commits(c2, case_id="r33_rep_arm_diff")
    scope2 = async_v1_answers._build_target_scope(db2, aid, async_v1.RESERVATION_ID, commits=c2)
    async_v1_answers._verify_commit_scope(c2, scope=scope2, case_id="r33_rep_arm_diff")

    # 3. Sibling refund on aid clears pre-armed terminal_at on foreign repair reservation.
    _st3, db3, c3, _ = _run_repair(
        res_id_in_outbox=repair_rid, sibling_refund_on_aid=True, pre_res_ta=prior_iso, tag="ctrl:r33_rep_clear",
    )
    assert db3.reservations[repair_rid]["terminal_at"] is None
    async_v1_answers._verify_zero_reap_settle_commits(c3, case_id="r33_rep_clear")

    # 4. Guarded other_aid stays unarmed; forged arming of guarded other_aid is rejected.
    _st4, db4, c4, _ = _run_repair(res_id_in_outbox=repair_rid, guard_other_auth=True, tag="ctrl:r33_rep_guard")
    assert db4.reservations[repair_rid]["terminal_at"] is None
    async_v1_answers._verify_zero_reap_settle_commits(c4, case_id="r33_rep_guard")
    forged_armed = replace(
        c2[0],
        res_changes={repair_rid: (None, "2026-10-06T00:00:01Z", True, True)},
    )
    with pytest.raises(AssertionError, match="guarded"):
        async_v1_answers._verify_zero_reap_settle_commits((forged_armed,), case_id="r33_rep_forged_guard")

    # 5. Touching a reservation that does not match the outbox-returned reservation_id is rejected even if auth matches aid.
    wrong_rid = "res-wrong-r33"
    forged_wrong_res = replace(
        c1[0],
        res_pre={wrong_rid: {"reservation_id": wrong_rid, "authorization_id": aid, "settled": True, "terminal_at": None}},
        res_post={wrong_rid: {"reservation_id": wrong_rid, "authorization_id": aid, "settled": True, "terminal_at": "2026-10-06T00:00:01Z"}},
    )
    with pytest.raises(AssertionError, match="reservation"):
        async_v1_answers._verify_zero_reap_settle_commits((forged_wrong_res,), case_id="r33_rep_wrong_res")


def test_r33_409_allows_racing_worker_zero_reap_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """REVIEW9b 2: a 409 conflict rejects only the conflicting request's own recording, not a racing worker's."""
    from trusted_router import storage_gcp_async_settle
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    aid = async_v1.AUTH_ID
    pre_a, post_a, gid, gen_row, act_row, bench_row = _sample_zero_reap_commit_parts()
    worker_commit = async_v1_answers._ObservedCommit(
        seq=1,
        owner="zero_reap_settle",
        call_actor="worker",
        op_kind="zero_reap_settle",
        op_now=gen_row["terminal_at"],
        auth_pre={aid: pre_a},
        auth_post={aid: post_a},
        gen_rows={gid: gen_row},
        activity_inserts=(act_row,),
        benchmark_inserts=(bench_row,),
    )
    assert async_v1_answers._verify_zero_reap_settle_commits(
        (worker_commit,), case_id="r33_409_worker", target_auth_id=aid, response_status=409,
    ) == frozenset({aid})
    with pytest.raises(AssertionError, match="conflicting 409 response also recorded zero-reap settle"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (replace(worker_commit, call_actor="request"),),
            case_id="r33_409_request", target_auth_id=aid, response_status=409,
        )

    # End-to-end: worker records accepted payload A while request with conflicting payload B receives 409.
    case_b, rt, stg, st, db = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r33_409_b")
    case_a = async_v1.build_case(
        raw_usage={"input_tokens": 200, "output_tokens": 50}, observed={}, mode="sync", fixture="outbox",
        ticket_now=async_v1.NOW - 10,
        authorization_requirement=async_v1.AuthorizationRequirement(created_at_offset_seconds=10),
        tag="ctrl:r33_409_a",
    )
    parsed_a = handler.parse(case_a.wire_bytes())
    row_a = handler.intent(parsed_a, handler.verify(parsed_a, rt, "settle", async_v1.NOW), handler.price(parsed_a))
    outbox = SpannerSettleOutbox(db, st._param_types)
    with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
        storage_gcp_async_settle.enqueue(outbox, row_a, float("inf"))

    orig_get = SpannerSettleOutbox.get
    raced = [False]

    def _worker_records_a(self: Any, auth_id: str, intent_kind: str) -> Any:
        if not raced[0] and getattr(self, "_database", None) is db:
            raced[0] = True
            with async_v1_answers._clear_booking_actor(), async_v1_answers._booking_actor("worker"):
                settle_outbox_apply.apply_frozen_settle(row_a)
        return orig_get(self, auth_id, intent_kind)

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "get", _worker_records_a)
        rec = async_v1_answers._record_handle_call(
            case_id="ctrl_r33_409_e2e", group="fault", raw=case_b.wire_bytes(), kind="settle",
            runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW, store=st, db=db,
        )
    assert raced[0] is True and rec["status"] == 409
    assert db.gateway_authorizations[aid]["finalized_generation_id"] == gid


def test_r33_benchmark_count_matches_generation_app() -> None:
    """REVIEW9b 5: benchmark count is 0 only for TrustedRouter Synthetic and 1 otherwise."""
    aid = async_v1.AUTH_ID
    pre_a, post_a, gid, gen_row, act_row, bench_row = _sample_zero_reap_commit_parts()
    OC = async_v1_answers._ObservedCommit

    def _gen_with_app(app: str) -> dict[str, Any]:
        return {**gen_row, "payload": json.dumps({**json.loads(gen_row["payload"]), "app": app}, sort_keys=True, separators=(",", ":"))}

    base = OC(
        seq=1,
        owner="zero_reap_settle",
        call_actor="request",
        op_kind="zero_reap_settle",
        op_now=gen_row["terminal_at"],
        auth_pre={aid: pre_a},
        auth_post={aid: post_a},
        gen_rows={gid: _gen_with_app("TrustedRouter Gateway")},
        activity_inserts=(act_row,),
        benchmark_inserts=(bench_row,),
    )
    async_v1_answers._verify_zero_reap_settle_commits((base,), case_id="r33_bench_ord_1")
    with pytest.raises(AssertionError, match="benchmark"):
        async_v1_answers._verify_zero_reap_settle_commits((replace(base, benchmark_inserts=()),), case_id="r33_bench_ord_0")
    with pytest.raises(AssertionError, match="benchmark"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (replace(base, benchmark_inserts=(bench_row, bench_row)),), case_id="r33_bench_ord_2",
        )

    synth_base = replace(base, gen_rows={gid: _gen_with_app("TrustedRouter Synthetic")})
    async_v1_answers._verify_zero_reap_settle_commits((replace(synth_base, benchmark_inserts=()),), case_id="r33_bench_syn_0")
    with pytest.raises(AssertionError, match="benchmark"):
        async_v1_answers._verify_zero_reap_settle_commits((synth_base,), case_id="r33_bench_syn_1")

    # End-to-end against fake Spanner for synthetic and ordinary generations.
    for app_name, want_count in (("TrustedRouter Synthetic", 0), ("TrustedRouter Gateway", 1)):
        _c, _rt, _stg, st, db = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag=f"ctrl:r33_b_{want_count}")
        commits: list[Any] = []
        with (
            async_v1_answers._swap_store(st),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
            async_v1_answers._booking_actor("worker"),
        ):
            res = st.typed_record_zero_reap_settle(aid, generation=_make_sample_generation(aid, app=app_name))
        assert res is not None and len(db.analytics_outbox) == want_count
        async_v1_answers._verify_zero_reap_settle_commits(commits, case_id=f"r33_b_e2e_{want_count}")


def test_r33_sdk_unknown_hits_finish_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """REVIEW9b 6: zero_reap_uncertain_sdk_unknown_maps_503 fails inside _finish and maps in handler.finish."""
    import inspect

    from fastapi import HTTPException
    from google.api_core.exceptions import Unknown

    orig_inner = handler._finish
    orig_finish = handler.finish
    inner_unknown = [0]
    finish_mapped = [0]
    inner_code = inspect.unwrap(orig_inner).__code__

    def _spy_inner(*args: Any, **kwargs: Any) -> Any:
        try:
            return orig_inner(*args, **kwargs)
        except Unknown as exc:
            tb = exc.__traceback__
            frames = []
            while tb is not None:
                frames.append(tb.tb_frame.f_code)
                tb = tb.tb_next
            assert inner_code in frames
            inner_unknown[0] += 1
            raise

    def _spy_finish(*args: Any, **kwargs: Any) -> Any:
        try:
            return orig_finish(*args, **kwargs)
        except HTTPException as exc:
            if exc.status_code == 503 and isinstance(exc.__cause__, Unknown):
                finish_mapped[0] += 1
            raise

    with monkeypatch.context() as mp:
        mp.setattr(handler, "_finish", _spy_inner)
        mp.setattr(handler, "finish", _spy_finish)
        rec = async_v1_answers.record_storage_fault("zero_reap_uncertain_sdk_unknown_maps_503")
    assert rec["status"] == 503
    assert inner_unknown[0] == 1, inner_unknown
    assert finish_mapped[0] == 1, finish_mapped


def test_r33_guarded_mark_reachable_on_expired_leased_race(monkeypatch: pytest.MonkeyPatch) -> None:
    """REVIEW9b remaining: zero reap between expired leased pre-resolution read and outbox.mark triggers guard_zero_reap."""
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    orig_mark = SpannerSettleOutbox.mark
    observed_marks: list[tuple[bool | None, bool, Any]] = []

    def _spy_mark(self: Any, *args: Any, **kwargs: Any) -> Any:
        res = orig_mark(self, *args, **kwargs)
        observed_marks.append((kwargs.get("done"), bool(kwargs.get("guard_zero_reap")), res))
        return res

    with monkeypatch.context() as mp:
        mp.setattr(SpannerSettleOutbox, "mark", _spy_mark)
        rec = async_v1_answers.record_storage_fault("zero_reap_sync_leased_undecided_expired_guarded_mark_recovers")
    assert observed_marks == [(False, True, "pending")], observed_marks
    assert rec["status"] == 200 and rec["settlement_status"] == "refunded" and rec["charge"] == 0
    assert rec["booked_by"] == "worker"
    assert rec["outbox_row"]["status"] == "done" and rec["outbox_row"]["attempts"] == 8


def test_r33_typed_generation_id_precedence_over_json_null() -> None:
    """REVIEW9b nit 1: non-null typed finalized_generation_id wins over explicit JSON null in payload."""
    pre_a, _post_a, gid, _g, _a, _b = _sample_zero_reap_commit_parts()
    aid = async_v1.AUTH_ID
    payload_null = json.dumps({**json.loads(pre_a["payload"]), "finalized_generation_id": None}, sort_keys=True)
    row = dict(pre_a, payload=payload_null, finalized_generation_id=gid)
    assert async_v1_answers._extract_authorization_row(aid, row)["finalized_generation_id"] == gid
    row_both_null = dict(pre_a, payload=payload_null, finalized_generation_id=None)
    assert async_v1_answers._extract_authorization_row(aid, row_both_null)["finalized_generation_id"] is None
    payload_set = json.dumps({**json.loads(pre_a["payload"]), "finalized_generation_id": gid}, sort_keys=True)
    row_payload_only = dict(pre_a, payload=payload_set, finalized_generation_id=None)
    assert async_v1_answers._extract_authorization_row(aid, row_payload_only)["finalized_generation_id"] == gid


def test_r33_leased_finalize_race_description_and_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    """REVIEW9b nit 2: leased finalize race catches ZeroReapAuthorizationSettled directly at settle_outbox_apply.py:736-738."""
    from trusted_router.storage_errors import ZeroReapAuthorizationSettled
    from trusted_router.storage_gcp import SpannerStore

    fid = "zero_reap_sync_leased_finalize_race_recovers"
    fault = next(f for f in async_v1_refused.REPLAY_STORAGE_FAULTS if f.fault_id == fid)
    assert "ZeroReapAuthorizationSettled" in fault.precondition
    assert "typed_finalize_leased_result raises ZeroReapAuthorizationSettled" in fault.precondition
    assert "_apply_leased catches" in fault.precondition
    assert "typed_finalize_leased_result catches" not in fault.precondition
    assert "_apply_zero_reap_settle" in fault.precondition
    assert "_reconcile_zero_reap_after_leased_race" not in fault.precondition

    orig_leased = SpannerStore.typed_finalize_leased_result
    orig_rec = settle_outbox_apply._reconcile_zero_reap_after_leased_race
    raised = [0]
    reconcile_calls = [0]

    def _spy_leased(self: Any, *a: Any, **kw: Any) -> Any:
        try:
            return orig_leased(self, *a, **kw)
        except ZeroReapAuthorizationSettled:
            raised[0] += 1
            raise

    def _spy_rec(*a: Any, **kw: Any) -> Any:
        reconcile_calls[0] += 1
        return orig_rec(*a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(SpannerStore, "typed_finalize_leased_result", _spy_leased)
        mp.setattr(settle_outbox_apply, "_reconcile_zero_reap_after_leased_race", _spy_rec)
        rec = async_v1_answers.record_storage_fault(fid)
    assert rec["status"] == 200 and raised[0] == 1 and reconcile_calls[0] == 0, (raised, reconcile_calls)


def test_r33_zero_reap_seed_chronological() -> None:
    """REVIEW9b nit 3: _seed_zero_reaped_outbox and recorded zero_reap_* answers satisfy created_at <= zero_reap_at."""
    case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag="ctrl:r33_chrono")
    _st, db, _rt, _stg, ts = async_v1_answers._seed_zero_reaped_outbox(case)
    auth_row = db.gateway_authorizations[async_v1.AUTH_ID]
    created_ts = auth_row["created_at"]
    expires_ts = db.reservations[async_v1.RESERVATION_ID]["expires_at"]
    now_ts = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    assert created_ts <= expires_ts < ts < now_ts, (created_ts, expires_ts, ts, now_ts)
    for cid, rec in async_v1_answers.load_answers().items():
        if not cid.startswith("zero_reap_"):
            continue
        auth = rec.get("authorization")
        if isinstance(auth, dict) and auth.get("zero_reap_at") is not None:
            c_dt = async_v1_answers._parse_utc_iso(auth["created_at"], context=(cid, "created_at"))
            z_dt = async_v1_answers._parse_utc_iso(auth["zero_reap_at"], context=(cid, "zero_reap_at"))
            assert c_dt <= z_dt, (cid, auth["created_at"], auth["zero_reap_at"])


def _recompile_equal_code(target: Any) -> Any:
    """Recompile target's source file and return a structurally equal, distinct CodeType."""
    import inspect
    from pathlib import Path
    from types import CodeType

    orig = target if isinstance(target, CodeType) else inspect.unwrap(target).__code__
    mod_code = compile(Path(orig.co_filename).read_text(encoding="utf-8"), orig.co_filename, "exec")
    stack = [mod_code]
    while stack:
        cur = stack.pop()
        if cur == orig and cur is not orig:
            return cur
        for const in cur.co_consts:
            if isinstance(const, CodeType):
                stack.append(const)
    raise AssertionError(f"equal distinct code object not found for {orig!r}")


def _clone_function_equal_code(fn: Any) -> Any:
    """Build a detached function with a recompiled equal-but-distinct code object."""
    import inspect
    from types import FunctionType

    unwrapped = inspect.unwrap(fn)
    copied_code = _recompile_equal_code(unwrapped)
    assert copied_code == unwrapped.__code__ and copied_code is not unwrapped.__code__
    cloned = FunctionType(
        copied_code, unwrapped.__globals__, unwrapped.__name__, unwrapped.__defaults__, unwrapped.__closure__,
    )
    cloned.__kwdefaults__ = unwrapped.__kwdefaults__
    return cloned


def test_r34_code_identity_tables_and_callback_owners_refuse_equal_copies() -> None:
    """REVIEW10a 2: code sets, call-code tables, and _CALLBACK_OWNERS compare with `is`, not `==`."""
    from trusted_router.storage_gcp import SpannerStore

    handle_copy = _recompile_equal_code(handler.handle)
    apply_copy = _recompile_equal_code(settle_outbox_apply.apply_frozen_settle)
    write_once_copy = _recompile_equal_code(MemoryHandoff.write_once)
    orig_txn = async_v1_answers._nested_code(SpannerStore.typed_record_zero_reap_settle, "txn")
    txn_copy = _recompile_equal_code(orig_txn)

    assert async_v1_answers._HANDLE_CODE in async_v1_answers._BASE_CALL_CODES
    assert handle_copy not in async_v1_answers._BASE_CALL_CODES
    assert apply_copy not in async_v1_answers._BASE_CALL_CODES
    assert write_once_copy not in async_v1_answers._BASE_CALL_CODES

    assert handle_copy not in async_v1_answers._prod_code_set(async_v1_answers._HANDLE_CODE)
    assert apply_copy not in async_v1_answers._prod_code_set(async_v1_answers._APPLY_FROZEN_CODE)
    assert write_once_copy not in async_v1_answers._prod_code_set(async_v1_answers._MEMORY_WRITE_ONCE_CODE)

    assert not async_v1_answers._is_installed_prod_code(
        handle_copy, async_v1_answers._HANDLER_FILE, storage_prefixes=async_v1_answers._STORAGE_GCP_FINALIZE_PREFIXES,
    )
    assert not async_v1_answers._is_installed_prod_code(
        apply_copy, async_v1_answers._APPLY_FILE, storage_prefixes=async_v1_answers._STORAGE_GCP_FINALIZE_PREFIXES,
    )
    assert not async_v1_answers._is_installed_prod_code(
        write_once_copy, async_v1_answers._MEMORY_HANDOFF_FILE, storage_prefixes=async_v1_answers._STORAGE_GCP_WORKER_PREFIXES,
    )

    inner_handle_copy = _recompile_equal_code(handler._handle)
    assert inner_handle_copy not in async_v1_answers._ENQUEUE_CALLERS

    assert orig_txn in async_v1_answers._CALLBACK_OWNERS
    assert txn_copy not in async_v1_answers._CALLBACK_OWNERS
    assert async_v1_answers._CALLBACK_OWNERS.get(txn_copy) is None
    assert async_v1_answers._CALLBACK_OWNERS.pop(txn_copy, None) is None
    assert async_v1_answers._CALLBACK_OWNERS.get(orig_txn) == "zero_reap_settle"


def test_r34_code_identity_refuses_detached_equal_handle_apply_and_write_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REVIEW10a 2: detached equal copies of handle, apply_frozen_settle, and write_once are refused; installed copies work."""
    import sys
    from types import FunctionType

    from trusted_router import storage_gcp_async_settle
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    aid = async_v1.AUTH_ID
    handle_copy = _clone_function_equal_code(handler.handle)
    apply_copy = _clone_function_equal_code(settle_outbox_apply.apply_frozen_settle)
    write_once_copy = _clone_function_equal_code(MemoryHandoff.write_once)

    def _local_events(code: Any) -> int:
        tid = async_v1_answers._CALL_SITE_MONITOR._tool_id
        assert tid is not None
        return int(sys.monitoring.get_local_events(tid, code))

    # 1. Detached equal copy of handler.handle is monitored yet refused; installed copy is accepted.
    c_h, rt_h, stg_h, st_h, db_h = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r34_eq_handle")
    monitored_h = [0]
    with pytest.raises(AssertionError, match="outside request or worker context"):
        with (
            async_v1_answers._swap_store(st_h),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st_h, target_db=db_h),
            async_v1_answers._request_handler_scope(),
        ):
            try:
                handle_copy(
                    c_h.wire_bytes(), kind="settle", runtime=rt_h, settings=stg_h,
                    started=handler.time.monotonic(), synchronous=True,
                )
            finally:
                monitored_h[0] = _local_events(handle_copy.__code__)
    assert monitored_h[0] != 0

    c_hi, rt_hi, stg_hi, st_hi, db_hi = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r34_eq_handle_ok")
    with monkeypatch.context() as mp:
        mp.setattr(handler, "handle", handle_copy)
        rec_hi = async_v1_answers._record_handle_call(
            case_id="ctrl_r34_eq_handle_ok", group="fault", raw=c_hi.wire_bytes(), kind="settle",
            runtime=rt_hi, settings=stg_hi, synchronous=True, now=async_v1.NOW, store=st_hi, db=db_hi,
        )
    assert rec_hi["status"] == 200

    # 2. Detached equal copy of apply_frozen_settle (invoked through wrapper) is refused; installed copy is accepted.
    c_a, rt_a, stg_a, st_a, db_a = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r34_eq_apply")
    with monkeypatch.context() as mp:
        mp.setattr(settle_outbox_apply, "apply_frozen_settle", lambda r: apply_copy(r))
        with pytest.raises(AssertionError, match="outside request or worker context"):
            async_v1_answers._record_handle_call(
                case_id="ctrl_r34_eq_apply", group="fault", raw=c_a.wire_bytes(), kind="settle",
                runtime=rt_a, settings=stg_a, synchronous=True, now=async_v1.NOW, store=st_a, db=db_a,
            )

    c_ai, rt_ai, stg_ai, st_ai, db_ai = _seed_zero_reaped_case(mode="sync", fixture="outbox", tag="ctrl:r34_eq_apply_ok")
    with monkeypatch.context() as mp:
        mp.setattr(settle_outbox_apply, "apply_frozen_settle", apply_copy)
        rec_ai = async_v1_answers._record_handle_call(
            case_id="ctrl_r34_eq_apply_ok", group="fault", raw=c_ai.wire_bytes(), kind="settle",
            runtime=rt_ai, settings=stg_ai, synchronous=True, now=async_v1.NOW, store=st_ai, db=db_ai,
        )
    assert rec_ai["status"] == 200

    # 3. Detached equal copy of MemoryHandoff.write_once is refused on worker-entry and enqueue paths; installed copy works.
    c_w, rt_w, stg_w, st_w, db_w = _seed_zero_reaped_case(mode="async", fixture="memory", tag="ctrl:r34_eq_wo_dead")
    assert isinstance(rt_w.memory, MemoryHandoff)
    raw_w = c_w.wire_bytes()
    parsed_w = handler.parse(raw_w)
    row_w = handler.intent(parsed_w, handler.verify(parsed_w, rt_w, "settle", async_v1.NOW), handler.price(parsed_w))
    with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
        storage_gcp_async_settle.enqueue(SpannerSettleOutbox(db_w, st_w._param_types), row_w, float("inf"))
    db_w.settle_outbox[(aid, "settle")].update(status="dead", attempts=8)
    with async_v1_answers._swap_store(st_w), async_v1_answers._pinned_wall_time(async_v1.NOW):
        assert handler.handle(raw_w, kind="settle", runtime=rt_w, settings=stg_w, started=handler.time.monotonic(), synchronous=False).status_code == 202
    with monkeypatch.context() as mp:
        mp.setattr(MemoryHandoff, "write_once", lambda self: write_once_copy(self))
        with pytest.raises(AssertionError, match="outside request or worker context"):
            with (
                async_v1_answers._swap_store(st_w),
                async_v1_answers._pinned_wall_time(async_v1.NOW),
                async_v1_answers._observe_money_bookings(target_store=st_w, target_db=db_w),
            ):
                rt_w.memory.write_once()

    c_we, rt_we, stg_we, st_we, db_we = _seed_zero_reaped_case(mode="async", fixture="memory", tag="ctrl:r34_eq_wo_enq")
    assert isinstance(rt_we.memory, MemoryHandoff)
    with async_v1_answers._swap_store(st_we), async_v1_answers._pinned_wall_time(async_v1.NOW):
        assert handler.handle(c_we.wire_bytes(), kind="settle", runtime=rt_we, settings=stg_we, started=handler.time.monotonic(), synchronous=False).status_code == 202
    commits_we: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(MemoryHandoff, "write_once", lambda self: write_once_copy(self))
        with (
            async_v1_answers._swap_store(st_we),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st_we, target_db=db_we, commits=commits_we),
        ):
            assert rt_we.memory.write_once() is True
    assert len(commits_we) == 1 and commits_we[0].owner is None, commits_we

    c_wi, rt_wi, stg_wi, st_wi, db_wi = _seed_zero_reaped_case(mode="async", fixture="memory", tag="ctrl:r34_eq_wo_ok")
    assert isinstance(rt_wi.memory, MemoryHandoff)
    with async_v1_answers._swap_store(st_wi), async_v1_answers._pinned_wall_time(async_v1.NOW):
        assert handler.handle(c_wi.wire_bytes(), kind="settle", runtime=rt_wi, settings=stg_wi, started=handler.time.monotonic(), synchronous=False).status_code == 202
    commits_wi: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(MemoryHandoff, "write_once", write_once_copy)
        with (
            async_v1_answers._swap_store(st_wi),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st_wi, target_db=db_wi, commits=commits_wi),
        ):
            assert rt_wi.memory.write_once() is True
    assert len(commits_wi) == 1 and commits_wi[0].owner in async_v1_answers._HANDLER_ENQUEUE_OWNERS, commits_wi

    # 4. Transaction callback with an equal-but-distinct code object does not inherit _CALLBACK_OWNERS.
    orig_txn = async_v1_answers._nested_code(SpannerStore.typed_record_zero_reap_settle, "txn")
    txn_copy = _recompile_equal_code(orig_txn)

    def _empty_cell() -> Any:
        val: Any = None
        closure = (lambda: val).__closure__
        assert closure is not None
        return closure[0]

    fake_cells = tuple(_empty_cell() for _ in txn_copy.co_freevars)
    fake_txn_fn = FunctionType(txn_copy, {}, "txn", None, fake_cells)
    seen_owners: list[Any] = []
    with async_v1_answers._observe_money_bookings(target_store=st_wi, target_db=db_wi):
        for _tok, resolver in db_wi._owner_resolvers:
            seen_owners.append(resolver(fake_txn_fn, None))
    assert seen_owners and all(o is None for o in seen_owners), seen_owners


def test_r34_separate_worker_outbox_mark_retention_repair_reservation() -> None:
    """REVIEW10b 1: standalone outbox_mark may arm retention on its outbox-returned repair reservation, not another."""
    from trusted_router import storage_gcp_async_settle
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    aid = async_v1.AUTH_ID
    other_aid = "auth-repair-owner-r34"
    repair_rid = "res-repair-r34"
    prior_iso = "2026-10-05T00:00:00Z"

    def _run_worker_mark(
        *,
        res_id_in_outbox: str = repair_rid,
        guard_other_auth: bool = False,
        sibling_refund_on_aid: bool = False,
        pre_res_ta: Any = None,
        tag: str,
    ) -> tuple[Any, list[Any], Any, dt.datetime, dt.datetime]:
        case, rt, _stg, st, db = _seed_zero_reaped_case(mode="async", fixture="outbox", tag=tag)
        raw = case.wire_bytes()
        parsed = handler.parse(raw)
        row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
        outbox = SpannerSettleOutbox(db, st._param_types)
        with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
            storage_gcp_async_settle.enqueue(outbox, row, float("inf"))
        db.gateway_authorizations[other_aid] = {
            **db.gateway_authorizations[aid], "authorization_id": other_aid, "reservation_id": res_id_in_outbox,
        }
        base_res = dict(db.reservations[async_v1.RESERVATION_ID])
        db.reservations[res_id_in_outbox] = {
            **base_res,
            "reservation_id": res_id_in_outbox,
            "authorization_id": other_aid,
            "settled": True,
            "terminal_at": pre_res_ta,
        }
        db.settle_outbox[(aid, "settle")]["reservation_id"] = res_id_in_outbox
        if guard_other_auth:
            db.settle_outbox[(other_aid, "settle")] = {
                **db.settle_outbox[(aid, "settle")], "authorization_id": other_aid, "status": "pending",
            }
        if sibling_refund_on_aid:
            db.settle_outbox[(aid, "refund")] = {
                **db.settle_outbox[(aid, "settle")], "intent_kind": "refund", "status": "pending",
            }
        persisted = outbox.get(aid, "settle")
        assert persisted is not None
        assert outbox._claim_one(persisted, owner="drain-r34", lease_until="2099-01-01T00:00:00Z") is True
        claimed = replace(persisted, lease_owner="drain-r34", leased_until="2099-01-01T00:00:00Z")
        commits: list[Any] = []
        t_before = dt.datetime.now(dt.UTC)
        with (
            async_v1_answers._swap_store(st),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
            async_v1_answers._booking_actor("worker"),
        ):
            outcome = settle_outbox_apply.apply_frozen_settle(claimed)
            settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
        t_after = dt.datetime.now(dt.UTC)
        assert [c.owner for c in commits] == ["zero_reap_settle", "outbox_mark"], [c.owner for c in commits]
        scope = async_v1_answers._build_target_scope(db, aid, async_v1.RESERVATION_ID, commits=commits)
        return db, commits, scope, t_before, t_after

    # 1. Worker records claimed intent, then separate outbox_mark arms repair_rid owned by other_aid.
    db1, c1, scope1, t0, t1 = _run_worker_mark(tag="ctrl:r34_om_arm")
    assert db1.reservations[repair_rid]["terminal_at"] == "2026-10-06T00:00:01Z"
    assert db1.settle_outbox[(aid, "settle")]["status"] == "done"
    async_v1_answers._verify_commit_scope(c1, scope=scope1, case_id="r34_om_arm")
    async_v1_answers._verify_retention_timestamps(
        db1, auth_id=aid, res_id=async_v1.RESERVATION_ID, commit_before=t0, commit_after=t1,
        case_id="r34_om_arm", commits=c1, scope=scope1,
    )
    async_v1_answers._verify_auth_res_transitions(
        c1, db=db1, auth_id=aid, res_id=async_v1.RESERVATION_ID, pre_gateway_request_id=None,
        case_id="r34_om_arm", scope=scope1,
    )
    async_v1_answers._verify_zero_reap_settle_commits(c1, case_id="r34_om_arm")

    # 2. Sibling refund on aid clears pre-armed repair_rid; guarded other_aid leaves repair_rid unarmed.
    db2, c2, scope2, t2a, t2b = _run_worker_mark(sibling_refund_on_aid=True, pre_res_ta=prior_iso, tag="ctrl:r34_om_clr")
    assert db2.reservations[repair_rid]["terminal_at"] is None
    async_v1_answers._verify_commit_scope(c2, scope=scope2, case_id="r34_om_clr")
    async_v1_answers._verify_retention_timestamps(
        db2, auth_id=aid, res_id=async_v1.RESERVATION_ID, commit_before=t2a, commit_after=t2b,
        case_id="r34_om_clr", commits=c2, scope=scope2,
    )
    async_v1_answers._verify_auth_res_transitions(
        c2, db=db2, auth_id=aid, res_id=async_v1.RESERVATION_ID, pre_gateway_request_id=None,
        case_id="r34_om_clr", scope=scope2,
    )

    db3, c3, scope3, t3a, t3b = _run_worker_mark(guard_other_auth=True, tag="ctrl:r34_om_grd")
    assert db3.reservations[repair_rid]["terminal_at"] is None
    async_v1_answers._verify_commit_scope(c3, scope=scope3, case_id="r34_om_grd")
    async_v1_answers._verify_retention_timestamps(
        db3, auth_id=aid, res_id=async_v1.RESERVATION_ID, commit_before=t3a, commit_after=t3b,
        case_id="r34_om_grd", commits=c3, scope=scope3,
    )

    # 3. Touching a reservation not named by the marked intent is refused (both another foreign ID and scope.res_id).
    mark_c = c1[1]
    for bad_rid in ("res-wrong-r34", async_v1.RESERVATION_ID):
        bad_row = {"reservation_id": bad_rid, "authorization_id": aid, "settled": True, "terminal_at": None}
        forged = replace(
            mark_c,
            res_written=frozenset({bad_rid}),
            res_pre={bad_rid: bad_row},
            res_post={bad_rid: {**bad_row, "terminal_at": "2026-10-06T00:00:01Z"}},
            res_changes={bad_rid: (None, "2026-10-06T00:00:01Z", True, False)},
        )
        with pytest.raises(AssertionError, match="unexpected reservation"):
            async_v1_answers._verify_commit_scope((forged,), scope=scope1, case_id=f"r34_om_bad_{bad_rid}")
        with pytest.raises(AssertionError, match="matching done intent"):
            async_v1_answers._verify_auth_res_transitions(
                (forged,), db=SimpleNamespace(), auth_id=aid, res_id=async_v1.RESERVATION_ID,
                pre_gateway_request_id=None, case_id=f"r34_om_bad_tr_{bad_rid}", scope=scope1,
            )

    # 4. Arming repair_rid while its own authorization is guarded, or with a wrong timestamp or column write, is refused.
    forged_guarded = replace(mark_c, res_changes={repair_rid: (None, "2026-10-06T00:00:01Z", True, True)})
    with pytest.raises(AssertionError, match="sibling outstanding"):
        async_v1_answers._verify_retention_timestamps(
            db1, auth_id=aid, res_id=async_v1.RESERVATION_ID, commit_before=t0, commit_after=t1,
            case_id="r34_om_fg", commits=(forged_guarded,), scope=scope1,
        )
    forged_col = replace(
        mark_c,
        res_post={repair_rid: {**mark_c.res_post[repair_rid], "actual_micro": 1}},
    )
    with pytest.raises(AssertionError, match="actual_micro"):
        async_v1_answers._verify_auth_res_transitions(
            (forged_col,), db=SimpleNamespace(), auth_id=aid, res_id=async_v1.RESERVATION_ID,
            pre_gateway_request_id=None, case_id="r34_om_fcol", scope=scope1,
        )
    forged_ts = replace(
        mark_c,
        res_post={repair_rid: {**mark_c.res_post[repair_rid], "terminal_at": "2000-01-01T00:00:00Z"}},
        res_changes={repair_rid: (None, "2000-01-01T00:00:00Z", True, False)},
    )
    with pytest.raises(AssertionError, match="does not match resolving sibling"):
        async_v1_answers._verify_retention_timestamps(
            db1, auth_id=aid, res_id=async_v1.RESERVATION_ID, commit_before=t0, commit_after=t1,
            case_id="r34_om_fts", commits=(forged_ts,), scope=scope1,
        )


def test_r35_outbox_retention_shared_rule() -> None:
    """REVIEW11b 1: pending/dead outbox_mark, outbox_park, and outbox_enqueue clear only the row's reservation."""
    from trusted_router import storage_gcp_async_settle, storage_gcp_settle_outbox
    from trusted_router.storage_gcp_settle_outbox import (
        ENQ_INSERTED,
        ENQ_REFRESHED,
        SpannerSettleOutbox,
    )

    aid = async_v1.AUTH_ID
    other_aid = "auth-repair-owner-r35"
    repair_rid = "res-repair-r35"
    old_rid = "res-old-r35"
    prior_iso = "2026-10-05T00:00:00Z"
    now_iso = "2026-10-06T00:00:01Z"

    def _seed(
        *,
        seed_intent: bool = True,
        outbox_rid: str = repair_rid,
        claim: bool = True,
        pre_res_ta: Any = prior_iso,
        tag: str,
    ) -> tuple[Any, Any, Any, Any, Any]:
        case, rt, _stg, st, db = _seed_zero_reaped_case(mode="async", fixture="outbox", tag=tag)
        parsed = handler.parse(case.wire_bytes())
        row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
        outbox = SpannerSettleOutbox(db, st._param_types)
        db.gateway_authorizations[other_aid] = {
            **db.gateway_authorizations[aid], "authorization_id": other_aid, "reservation_id": repair_rid,
        }
        base_res = dict(db.reservations[async_v1.RESERVATION_ID])
        for rid_k in (repair_rid, old_rid):
            db.reservations[rid_k] = {
                **base_res,
                "reservation_id": rid_k,
                "authorization_id": other_aid,
                "settled": True,
                "terminal_at": pre_res_ta,
            }
        db.reservations[async_v1.RESERVATION_ID]["terminal_at"] = pre_res_ta
        persisted = None
        if seed_intent:
            with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
                storage_gcp_async_settle.enqueue(outbox, row, float("inf"))
            db.settle_outbox[(aid, "settle")]["reservation_id"] = outbox_rid
            persisted = outbox.get(aid, "settle")
            assert persisted is not None
            if claim:
                assert outbox._claim_one(persisted, owner="drain-r35", lease_until="2099-01-01T00:00:00Z") is True
                persisted = replace(persisted, lease_owner="drain-r35", leased_until="2099-01-01T00:00:00Z")
        return st, db, outbox, row, persisted

    def _check_all(db: Any, commits: Sequence[Any], scope: Any, t0: dt.datetime, t1: dt.datetime, cid: str) -> None:
        async_v1_answers._verify_commit_scope(commits, scope=scope, case_id=cid)
        async_v1_answers._verify_retention_timestamps(
            db, auth_id=aid, res_id=async_v1.RESERVATION_ID, commit_before=t0, commit_after=t1,
            case_id=cid, commits=commits, scope=scope,
        )
        async_v1_answers._verify_auth_res_transitions(
            commits, db=db, auth_id=aid, res_id=async_v1.RESERVATION_ID, pre_gateway_request_id=None,
            case_id=cid, scope=scope,
        )

    def _run_op(st: Any, db: Any, fn: Any) -> tuple[list[Any], Any, dt.datetime, dt.datetime]:
        commits: list[Any] = []
        t0 = dt.datetime.now(dt.UTC)
        with (
            async_v1_answers._swap_store(st),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
            async_v1_answers._booking_actor("worker"),
        ):
            fn()
        t1 = dt.datetime.now(dt.UTC)
        scope = async_v1_answers._build_target_scope(db, aid, async_v1.RESERVATION_ID, commits=commits)
        return commits, scope, t0, t1

    # 1. Pending and dead outbox_mark clear the pre-armed repair reservation named by the row.
    clear_commits: list[tuple[str, Any, Any, Any, dt.datetime, dt.datetime]] = []
    for label, force_dead, want_status in (("pending", False, "pending"), ("dead", True, "dead")):
        st, db, outbox, _row, persisted = _seed(tag=f"ctrl:r35_om_{label}")
        assert persisted is not None
        expected_inputs = storage_gcp_settle_outbox.frozen_intent_inputs(persisted)
        mark_out: list[str | None] = []
        commits, scope, t0, t1 = _run_op(
            st, db,
            lambda _ob=outbox, _fd=force_dead, _ei=expected_inputs, _out=mark_out: _out.append(
                _ob.mark(
                    aid, "settle", done=False, error="retry", lease_owner="drain-r35",
                    force_dead=_fd, expected_intent_inputs=_ei,
                )
            ),
        )
        assert mark_out == [want_status]
        assert [c.owner for c in commits] == ["outbox_mark"]
        assert db.settle_outbox[(aid, "settle")]["status"] == want_status
        assert db.reservations[repair_rid]["terminal_at"] is None
        _check_all(db, commits, scope, t0, t1, f"r35_om_{label}")
        clear_commits.append((f"mark_{label}", db, commits[0], scope, t0, t1))

    # 2. outbox_park clears the pre-armed repair reservation named by the parked row.
    st_p, db_p, ob_p, _row_p, _pers_p = _seed(tag="ctrl:r35_park")
    park_out: list[bool] = []
    c_p, scope_p, t0_p, t1_p = _run_op(
        st_p, db_p, lambda: park_out.append(ob_p.park(aid, "settle", lease_owner="drain-r35")),
    )
    assert park_out == [True]
    assert [c.owner for c in c_p] == ["outbox_park"]
    assert db_p.reservations[repair_rid]["terminal_at"] is None
    _check_all(db_p, c_p, scope_p, t0_p, t1_p, "r35_park")
    clear_commits.append(("park", db_p, c_p[0], scope_p, t0_p, t1_p))

    # 3. outbox_enqueue (insert and refresh) clears the pre-armed repair reservation named by the written row.
    for mode, seed_intent, want_enq in (("insert", False, ENQ_INSERTED), ("refresh", True, ENQ_REFRESHED)):
        st_e, db_e, ob_e, row_e, _pers_e = _seed(
            seed_intent=seed_intent, outbox_rid=old_rid, claim=False, tag=f"ctrl:r35_enq_{mode}",
        )
        if seed_intent:
            db_e.settle_outbox[(aid, "settle")]["async_version"] = None
        enq_row = replace(row_e, reservation_id=repair_rid)
        outcomes: list[str] = []
        c_e, scope_e, t0_e, t1_e = _run_op(st_e, db_e, lambda _ob=ob_e, _r=enq_row, _out=outcomes: _out.append(_ob.enqueue(_r)))
        assert outcomes == [want_enq]
        assert [c.owner for c in c_e] == ["outbox_enqueue"]
        assert db_e.reservations[repair_rid]["terminal_at"] is None
        _check_all(db_e, c_e, scope_e, t0_e, t1_e, f"r35_enq_{mode}")
        clear_commits.append((f"enq_{mode}", db_e, c_e[0], scope_e, t0_e, t1_e))

    # 4. Clearing a reservation the row does not name (another foreign ID, scope.res_id, or old refresh ID) is refused.
    for label, _db_c, commit_c, scope_c, t0_c, t1_c in clear_commits:
        bad_rids = ["res-wrong-r35", async_v1.RESERVATION_ID]
        if label == "enq_refresh":
            bad_rids.append(old_rid)
        for bad_rid in bad_rids:
            bad_row = {"reservation_id": bad_rid, "authorization_id": aid, "settled": True, "terminal_at": prior_iso}
            forged_clr = replace(
                commit_c,
                res_written=frozenset({bad_rid}),
                res_pre={bad_rid: bad_row},
                res_post={bad_rid: {**bad_row, "terminal_at": None}},
                res_changes={bad_rid: (prior_iso, None, True, False)},
            )
            with pytest.raises(AssertionError, match="unexpected reservation"):
                async_v1_answers._verify_commit_scope((forged_clr,), scope=scope_c, case_id=f"r35_bad_clr_s_{label}_{bad_rid}")
            with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
                async_v1_answers._verify_retention_timestamps(
                    SimpleNamespace(gateway_authorizations={}, reservations={}, generation_records={}),
                    auth_id=aid, res_id=async_v1.RESERVATION_ID, commit_before=t0_c, commit_after=t1_c,
                    case_id=f"r35_bad_clr_r_{label}_{bad_rid}", commits=(forged_clr,), scope=scope_c,
                )
            with pytest.raises(AssertionError, match="matching intent"):
                async_v1_answers._verify_auth_res_transitions(
                    (forged_clr,), db=SimpleNamespace(), auth_id=aid, res_id=async_v1.RESERVATION_ID,
                    pre_gateway_request_id=None, case_id=f"r35_bad_clr_t_{label}_{bad_rid}", scope=scope_c,
                )

        # 5. Arming the named reservation on a non-done mark, park, or enqueue is refused.
        arm_row = {"reservation_id": repair_rid, "authorization_id": other_aid, "settled": True, "terminal_at": None}
        forged_arm = replace(
            commit_c,
            res_written=frozenset({repair_rid}),
            res_pre={repair_rid: arm_row},
            res_post={repair_rid: {**arm_row, "terminal_at": now_iso}},
            res_changes={repair_rid: (None, now_iso, True, False)},
        )
        with pytest.raises(AssertionError, match="unreferenced|non-arming"):
            async_v1_answers._verify_retention_timestamps(
                SimpleNamespace(gateway_authorizations={}, reservations={}, generation_records={}),
                auth_id=aid, res_id=async_v1.RESERVATION_ID, commit_before=t0_c, commit_after=t1_c,
                case_id=f"r35_arm_r_{label}", commits=(forged_arm,), scope=scope_c,
            )
        with pytest.raises(AssertionError, match="when ineligible"):
            async_v1_answers._verify_auth_res_transitions(
                (forged_arm,), db=SimpleNamespace(), auth_id=aid, res_id=async_v1.RESERVATION_ID,
                pre_gateway_request_id=None, case_id=f"r35_arm_t_{label}", scope=scope_c,
            )

        # Mutating a column other than terminal_at on the named reservation is refused.
        forged_col = replace(commit_c, res_post={repair_rid: {**commit_c.res_post[repair_rid], "actual_micro": 1}})
        with pytest.raises(AssertionError, match="actual_micro"):
            async_v1_answers._verify_auth_res_transitions(
                (forged_col,), db=SimpleNamespace(), auth_id=aid, res_id=async_v1.RESERVATION_ID,
                pre_gateway_request_id=None, case_id=f"r35_col_t_{label}", scope=scope_c,
            )

    # 6. Clearing on a done mark without a sibling guard is refused (production only clears on a done mark
    # when a pending/dead sibling exists on the same authorization; storage_gcp_settle_outbox.py:153-164).
    st_d, db_d, ob_d, _row_d, _pers_d = _seed(pre_res_ta=None, tag="ctrl:r35_done_clr")
    done_out: list[str | None] = []
    c_d, scope_d, t0_d, t1_d = _run_op(
        st_d, db_d, lambda: done_out.append(ob_d.mark(aid, "settle", done=True, lease_owner="drain-r35")),
    )
    assert done_out == ["done"] and [c.owner for c in c_d] == ["outbox_mark"]
    pre_armed = {"reservation_id": repair_rid, "authorization_id": other_aid, "settled": True, "terminal_at": prior_iso}
    forged_done_clr = replace(
        c_d[0],
        res_written=frozenset({repair_rid}),
        res_pre={repair_rid: pre_armed},
        res_post={repair_rid: {**pre_armed, "terminal_at": None}},
        res_changes={repair_rid: (prior_iso, None, True, False)},
    )
    with pytest.raises(AssertionError, match="preexisting terminal_at cleared"):
        async_v1_answers._verify_retention_timestamps(
            SimpleNamespace(gateway_authorizations={}, reservations={}, generation_records={}),
            auth_id=aid, res_id=async_v1.RESERVATION_ID, commit_before=t0_d, commit_after=t1_d,
            case_id="r35_done_clr_r", commits=(forged_done_clr,), scope=scope_d,
        )
    with pytest.raises(AssertionError, match="without sibling guard"):
        async_v1_answers._verify_auth_res_transitions(
            (forged_done_clr,), db=SimpleNamespace(), auth_id=aid, res_id=async_v1.RESERVATION_ID,
            pre_gateway_request_id=None, case_id="r35_done_clr_t", scope=scope_d,
        )


def test_r34_zero_reap_leased_recording_enforces_lease_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    """REVIEW10b 2: leased zero_reap_settle recording checks inclusive lease expiry at production's check time."""
    from google.api_core.exceptions import Aborted

    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router import storage_gcp_async_settle, storage_gcp_settle_outbox
    from trusted_router.storage_errors import ZeroReapIntentLeaseLost
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    aid = async_v1.AUTH_ID
    pinned_iso = "2026-10-06T00:00:01Z"

    def _seed_claimed(leased_until: Any, *, tag: str) -> tuple[Any, Any, Any]:
        case, rt, _stg, st, db = _seed_zero_reaped_case(mode="async", fixture="outbox", tag=tag)
        raw = case.wire_bytes()
        parsed = handler.parse(raw)
        row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
        outbox = SpannerSettleOutbox(db, st._param_types)
        with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
            storage_gcp_async_settle.enqueue(outbox, row, float("inf"))
        db.settle_outbox[(aid, "settle")].update(lease_owner="w1", leased_until=leased_until)
        return st, db, row

    # Production itself rejects expired and missing leases with ZeroReapIntentLeaseLost.
    for label, lu in (("expired", "2026-10-06T00:00:00Z"), ("missing", None)):
        st0, _db0, row0 = _seed_claimed(lu, tag=f"ctrl:r34_le_prod_{label}")
        with async_v1_answers._swap_store(st0), async_v1_answers._pinned_wall_time(async_v1.NOW):
            with pytest.raises(ZeroReapIntentLeaseLost):
                st0.typed_record_zero_reap_settle(
                    aid, generation=_make_sample_generation(aid),
                    intent_payload_hash=row0.payload_hash, expected_lease_owner="w1",
                )

    # When intent_lease_active is bypassed, both observer and direct verifier reject expired and missing leases.
    for label, lu, match_re in (
        ("expired_sec", "2026-10-06T00:00:00Z", "expired lease"),
        ("expired_us", "2026-10-06T00:00:00.999999Z", "expired lease"),
        ("missing", None, "missing leased_until"),
    ):
        st, db, row = _seed_claimed(lu, tag=f"ctrl:r34_le_{label}")
        commits: list[Any] = []
        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp_settle_outbox, "intent_lease_active", lambda *_a, **_kw: True)
            with pytest.raises(AssertionError, match=match_re):
                with (
                    async_v1_answers._swap_store(st),
                    async_v1_answers._pinned_wall_time(async_v1.NOW),
                    async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
                    async_v1_answers._booking_actor("worker"),
                ):
                    st.typed_record_zero_reap_settle(
                        aid, generation=_make_sample_generation(aid),
                        intent_payload_hash=row.payload_hash, expected_lease_owner="w1",
                    )
        assert len(commits) == 1
        with pytest.raises(AssertionError, match=match_re):
            async_v1_answers._verify_zero_reap_settle_commits(commits, case_id=f"r34_le_{label}")

    # Inclusive boundary (leased_until == check_now) and strictly future lease are accepted via _iso_now.
    for label, lu in (("boundary", pinned_iso), ("valid", "2026-10-06T00:00:02Z")):
        st, db, row = _seed_claimed(lu, tag=f"ctrl:r34_le_{label}")
        commits = []
        with (
            async_v1_answers._swap_store(st),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
            async_v1_answers._booking_actor("worker"),
        ):
            res = st.typed_record_zero_reap_settle(
                aid, generation=_make_sample_generation(aid),
                intent_payload_hash=row.payload_hash, expected_lease_owner="w1",
            )
        assert res is not None and len(commits) == 1
        async_v1_answers._verify_zero_reap_settle_commits(commits, case_id=f"r34_le_{label}")

    # Explicit now (naive UTC and +09:00 offset) overrides _iso_now; 1us past leased_until is rejected.
    tokyo_tz = dt.timezone(dt.timedelta(hours=9))
    for label, explicit_now in (
        ("naive_utc", dt.datetime(2026, 10, 6, 0, 0, 1)),
        ("tokyo_offset", dt.datetime(2026, 10, 6, 9, 0, 1, tzinfo=tokyo_tz)),
    ):
        st, db, row = _seed_claimed(pinned_iso, tag=f"ctrl:r34_le_now_{label}")
        commits = []
        with (
            async_v1_answers._swap_store(st),
            async_v1_answers._pinned_wall_time(async_v1.NOW + 300),
            async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
            async_v1_answers._booking_actor("worker"),
        ):
            res = st.typed_record_zero_reap_settle(
                aid, generation=_make_sample_generation(aid),
                intent_payload_hash=row.payload_hash, expected_lease_owner="w1", now=explicit_now,
            )
        assert res is not None and len(commits) == 1
        async_v1_answers._verify_zero_reap_settle_commits(commits, case_id=f"r34_le_now_{label}")

    st_p, db_p, row_p = _seed_claimed(pinned_iso, tag="ctrl:r34_le_now_past")
    commits_p: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(storage_gcp_settle_outbox, "intent_lease_active", lambda *_a, **_kw: True)
        with pytest.raises(AssertionError, match="expired lease"):
            with (
                async_v1_answers._swap_store(st_p),
                async_v1_answers._pinned_wall_time(async_v1.NOW - 60),
                async_v1_answers._observe_money_bookings(target_store=st_p, target_db=db_p, commits=commits_p),
                async_v1_answers._booking_actor("worker"),
            ):
                st_p.typed_record_zero_reap_settle(
                    aid, generation=_make_sample_generation(aid),
                    intent_payload_hash=row_p.payload_hash, expected_lease_owner="w1",
                    now=dt.datetime(2026, 10, 6, 0, 0, 1, 1, tzinfo=dt.UTC),
                )
    assert len(commits_p) == 1

    # On a transaction retry, abort after the first callback reads its still-valid clock so the
    # earlier timestamp is proved discarded (both inner commit-abort and outer Aborted retries).
    orig_try = FakeSpannerDatabase._try_commit
    for retry_mode in ("inner", "outer"):
        st_r, db_r, row_r = _seed_claimed(pinned_iso, tag=f"ctrl:r34_le_retry_{retry_mode}")
        clock_iso = [pinned_iso]
        clock_reads: list[str] = []
        attempts_seen = [0]

        def _read_clock(_iso: list[str] = clock_iso, _reads: list[str] = clock_reads) -> str:
            val = _iso[0]
            _reads.append(val)
            return val

        def _abort_first(
            self: Any,
            txn: Any,
            *,
            _db: Any = db_r,
            _seen: list[int] = attempts_seen,
            _reads: list[str] = clock_reads,
            _iso: list[str] = clock_iso,
            _mode: str = retry_mode,
        ) -> bool:
            if self is _db:
                _seen[0] += 1
                if _seen[0] == 1:
                    assert _reads == [pinned_iso], _reads
                    _iso[0] = "2026-10-06T00:00:02Z"
                    if _mode == "outer":
                        raise Aborted("retry once")
                    return False
            return orig_try(self, txn)

        with monkeypatch.context() as mp:
            mp.setattr(storage_gcp_settle_outbox, "_iso_now", _read_clock)
            mp.setattr(storage_gcp_settle_outbox, "intent_lease_active", lambda *_a, **_kw: True)
            mp.setattr(FakeSpannerDatabase, "_try_commit", _abort_first)
            with pytest.raises(AssertionError, match="expired lease"):
                with (
                    async_v1_answers._swap_store(st_r),
                    async_v1_answers._observe_money_bookings(target_store=st_r, target_db=db_r),
                    async_v1_answers._booking_actor("worker"),
                ):
                    st_r.typed_record_zero_reap_settle(
                        aid, generation=_make_sample_generation(aid),
                        intent_payload_hash=row_r.payload_hash, expected_lease_owner="w1",
                    )
        assert attempts_seen[0] == 2, retry_mode
        assert clock_reads == [pinned_iso, "2026-10-06T00:00:02Z"], (retry_mode, clock_reads)


def test_r34_neighbouring_guards_zero_reap_and_outbox_mark() -> None:
    """Audit guards in typed_record_zero_reap_settle and SpannerSettleOutbox.mark."""
    from trusted_router import storage_gcp_async_settle
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    aid = async_v1.AUTH_ID
    case, rt, _stg, st, db = _seed_zero_reaped_case(mode="async", fixture="outbox", tag="ctrl:r34_ng")
    raw = case.wire_bytes()
    parsed = handler.parse(raw)
    row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
    outbox = SpannerSettleOutbox(db, st._param_types)
    with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
        storage_gcp_async_settle.enqueue(outbox, row, float("inf"))
    assert outbox._claim_one(row, owner="w1", lease_until="2099-01-01T00:00:00Z") is True
    commits: list[Any] = []
    with (
        async_v1_answers._swap_store(st),
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
        async_v1_answers._booking_actor("worker"),
    ):
        res = st.typed_record_zero_reap_settle(
            aid, generation=_make_sample_generation(aid),
            intent_payload_hash=row.payload_hash, expected_lease_owner="w1",
        )
        assert res is not None
        assert outbox.mark(aid, "settle", done=True, lease_owner="w1") == "done"
    zr_c, mark_c = commits
    assert zr_c.zero_reap_call is not None and zr_c.zero_reap_live_intent is not None
    assert mark_c.mark_call is not None

    # 1. Invalid mark_intent (storage_gcp.py:6186-6189).
    with pytest.raises(AssertionError, match="invalid mark_intent"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (replace(zr_c, zero_reap_call=replace(zr_c.zero_reap_call, mark_intent="refund")),),
            case_id="r34_ng_mark_intent",
        )

    # 2. Corrupt pending intent body (storage_gcp.py:6292-6297).
    bad_intent = {**zr_c.zero_reap_live_intent, "settle_body": "{not-json"}
    with pytest.raises(AssertionError, match="invalid pending intent body"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (replace(zr_c, zero_reap_live_intent=bad_intent),),
            case_id="r34_ng_bad_body",
        )

    # 3. outbox.mark key predicate (storage_gcp_settle_outbox.py:333, 846-847, 866, 941-942).
    ob_k = (aid, "settle")
    with pytest.raises(AssertionError, match="wrong intent key"):
        async_v1_answers._verify_outbox_row_transition(
            mark_c, (aid, "refund"), mark_c.outbox_pre[ob_k], mark_c.outbox_post[ob_k], ctx=("r34_ng_key",),
        )

    # 4. Recording capability flags (storage_gcp.py:6199-6213, 6308-6311).
    for field_name, match_re in (
        ("persist_generation", "without recording capability"),
        ("has_activity_outbox", "without recording capability"),
        ("has_benchmark_outbox", "without benchmark outbox"),
    ):
        with pytest.raises(AssertionError, match=match_re):
            async_v1_answers._verify_zero_reap_settle_commits(
                (replace(zr_c, zero_reap_call=replace(zr_c.zero_reap_call, **{field_name: False})),),
                case_id=f"r34_ng_{field_name}",
            )
    # Forging recorded app to TrustedRouter Synthetic without synthetic frozen inputs is refused.
    gid = next(iter(zr_c.gen_rows))
    synth_payload = json.dumps(
        {**json.loads(zr_c.gen_rows[gid]["payload"]), "app": "TrustedRouter Synthetic"},
        sort_keys=True, separators=(",", ":"),
    )
    with pytest.raises(AssertionError, match="benchmark event count mismatch"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (replace(
                zr_c,
                zero_reap_call=replace(zr_c.zero_reap_call, has_benchmark_outbox=False),
                gen_rows={gid: {**zr_c.gen_rows[gid], "payload": synth_payload}},
                benchmark_inserts=(),
            ),),
            case_id="r34_ng_synth_nobench",
        )


def test_r35_zero_reap_rebuilt_generation_and_benchmark() -> None:
    """REVIEW11b 2: benchmark eligibility and recorded generation fields come from the rebuilt pending intent."""
    from trusted_router import storage_gcp_async_settle
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    aid = async_v1.AUTH_ID

    def _record_pending(
        *,
        body_patch: dict[str, Any] | None = None,
        drop_benchmark_outbox: bool = False,
        tag: str,
    ) -> tuple[Any, Any]:
        case, rt, _stg, st, db = _seed_zero_reaped_case(mode="async", fixture="outbox", tag=tag)
        parsed = handler.parse(case.wire_bytes())
        row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
        outbox = SpannerSettleOutbox(db, st._param_types)
        with async_v1_answers._pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(True):
            storage_gcp_async_settle.enqueue(outbox, row, float("inf"))
        if body_patch:
            body_doc = json.loads(db.settle_outbox[(aid, "settle")]["settle_body"])
            body_doc.update(body_patch)
            db.settle_outbox[(aid, "settle")]["settle_body"] = json.dumps(body_doc, separators=(",", ":"))
        assert outbox._claim_one(row, owner="w1", lease_until="2099-01-01T00:00:00Z") is True
        if drop_benchmark_outbox:
            st.generation_store._analytics_outbox = None
        commits: list[Any] = []
        with (
            async_v1_answers._swap_store(st),
            async_v1_answers._pinned_wall_time(async_v1.NOW),
            async_v1_answers._observe_money_bookings(target_store=st, target_db=db, commits=commits),
            async_v1_answers._booking_actor("worker"),
        ):
            res = st.typed_record_zero_reap_settle(
                aid,
                generation=_make_sample_generation(aid, app="TrustedRouter Gateway"),
                intent_payload_hash=row.payload_hash,
                expected_lease_owner="w1",
            )
        assert res is not None and len(commits) == 1
        return db, commits[0]

    _db_ord, zr_ord = _record_pending(tag="ctrl:r35_zr_ord")
    assert zr_ord.zero_reap_call is not None and zr_ord.zero_reap_live_intent is not None
    gid = next(iter(zr_ord.gen_rows))
    orig_payload = json.loads(zr_ord.gen_rows[gid]["payload"])
    bench_row = zr_ord.benchmark_inserts[0]

    def _with_payload(commit: Any, doc: dict[str, Any]) -> Any:
        raw_doc = json.dumps(doc, sort_keys=True, separators=(",", ":"))
        return replace(commit, gen_rows={gid: {**commit.gen_rows[gid], "payload": raw_doc}})

    # 1. Changing only the recorded app to synthetic and dropping the benchmark is refused.
    for has_bench_ob in (False, True):
        forged_synth = replace(
            _with_payload(zr_ord, {**orig_payload, "app": "TrustedRouter Synthetic"}),
            zero_reap_call=replace(zr_ord.zero_reap_call, has_benchmark_outbox=has_bench_ob),
            benchmark_inserts=(),
        )
        with pytest.raises(AssertionError, match="benchmark event count mismatch"):
            async_v1_answers._verify_zero_reap_settle_commits((forged_synth,), case_id=f"r35_zr_fs_{has_bench_ob}")

    # Missing benchmark outbox is still refused even if the recorded app was forged to synthetic.
    forged_nobench_ob = replace(
        _with_payload(zr_ord, {**orig_payload, "app": "TrustedRouter Synthetic"}),
        zero_reap_call=replace(zr_ord.zero_reap_call, has_benchmark_outbox=False),
    )
    with pytest.raises(AssertionError, match="without benchmark outbox"):
        async_v1_answers._verify_zero_reap_settle_commits((forged_nobench_ob,), case_id="r35_zr_nobench_ob")

    # 2. Genuinely synthetic frozen inputs are accepted without a benchmark (and without a benchmark outbox).
    for label, patch in (
        ("app", {"app": "TrustedRouter Synthetic"}),
        ("metadata", {"metadata": {"trustedrouter_synthetic": True}}),
    ):
        db_syn, zr_syn = _record_pending(body_patch=patch, drop_benchmark_outbox=True, tag=f"ctrl:r35_zr_syn_{label}")
        assert db_syn.analytics_outbox == [] and zr_syn.benchmark_inserts == ()
        assert zr_syn.zero_reap_call is not None and zr_syn.zero_reap_call.has_benchmark_outbox is False
        rec_syn = json.loads(zr_syn.gen_rows[gid]["payload"])
        assert rec_syn["app"] == "TrustedRouter Synthetic" and rec_syn["synthetic"] is True
        async_v1_answers._verify_zero_reap_settle_commits((zr_syn,), case_id=f"r35_zr_syn_{label}")

        # A forged benchmark on genuinely synthetic frozen inputs is refused even if recorded app is changed.
        forged_syn_bench = replace(
            _with_payload(zr_syn, {**rec_syn, "app": "TrustedRouter Gateway"}),
            zero_reap_call=replace(zr_syn.zero_reap_call, has_benchmark_outbox=True),
            benchmark_inserts=(bench_row,),
        )
        with pytest.raises(AssertionError, match="benchmark event count mismatch"):
            async_v1_answers._verify_zero_reap_settle_commits((forged_syn_bench,), case_id=f"r35_zr_sb_{label}")

    # 3. Changing any single recorded generation field, adding a key, or dropping a key is refused.
    for field_name, bad_val in (
        ("tokens_prompt", orig_payload["tokens_prompt"] + 1),
        ("app", "TrustedRouter Synthetic"),
        ("model", "other-lab/other-model"),
        ("request_id", "req-forged-r35"),
        ("finish_reason", "length"),
        ("synthetic", not orig_payload["synthetic"]),
        ("speed_tokens_per_second", 0),
    ):
        with pytest.raises(AssertionError, match="recorded generation field differs"):
            async_v1_answers._verify_zero_reap_settle_commits(
                (_with_payload(zr_ord, {**orig_payload, field_name: bad_val}),),
                case_id=f"r35_zr_fld_{field_name}",
            )
    for extra_key, extra_val in (("tool_calls", []), ("rampart_byok_reference_microdollars", None)):
        with pytest.raises(AssertionError, match="recorded generation keys differ"):
            async_v1_answers._verify_zero_reap_settle_commits(
                (_with_payload(zr_ord, {**orig_payload, extra_key: extra_val}),),
                case_id=f"r35_zr_add_{extra_key}",
            )
    dropped = dict(orig_payload)
    dropped.pop("finish_reason")
    with pytest.raises(AssertionError, match="recorded generation keys differ"):
        async_v1_answers._verify_zero_reap_settle_commits((_with_payload(zr_ord, dropped),), case_id="r35_zr_drop")

    # 4. Omitting settle_body from a pending live intent does not bypass rebuilding.
    no_body = {k: v for k, v in zr_ord.zero_reap_live_intent.items() if k != "settle_body"}
    with pytest.raises(AssertionError, match="invalid pending intent body"):
        async_v1_answers._verify_zero_reap_settle_commits(
            (replace(zr_ord, zero_reap_live_intent=no_body),), case_id="r35_zr_nobody",
        )


def test_patch_attr_puts_back_what_the_object_held() -> None:
    class Base:
        def inherited(self) -> str:
            return "base"

    class Owner(Base):
        plain = 1

        @staticmethod
        def static(value: int) -> int:
            return value

        @classmethod
        def cls_method(cls) -> str:
            return cls.__name__

        @property
        def prop(self) -> int:
            return self._prop

        @prop.setter
        def prop(self, value: int) -> None:
            self._prop = value

    class Slotted:
        __slots__ = ("slot",)

    before = dict(vars(Owner))
    for attr in ("plain", "static", "cls_method", "inherited"):
        with pytest.raises(RuntimeError), _patch_attr(Owner, attr, "replaced"):
            assert getattr(Owner, attr) == "replaced"
            raise RuntimeError
        assert dict(vars(Owner)) == before, attr
    with _patch_attr(Owner, "inherited", "replaced"):
        del Owner.inherited  # the block took its own replacement away
    assert dict(vars(Owner)) == before
    assert Owner().static(3) == 3
    assert Owner.cls_method() == "Owner"

    inst = Owner()
    inst.prop = 5
    held = dict(vars(inst))
    for attr in ("plain", "static", "inherited", "prop"):
        with _patch_attr(inst, attr, "replaced"):
            assert getattr(inst, attr) == "replaced"
        assert dict(vars(inst)) == held, attr

    slotted = Slotted()
    slotted.slot = 7
    with _patch_attr(slotted, "slot", 8):
        assert slotted.slot == 8
    assert slotted.slot == 7

    with pytest.raises(AttributeError), _patch_attr(Owner, "missing", 1):
        pass
    assert not hasattr(Owner, "missing")


def _production_attributes() -> dict[tuple[str, str, str], Any]:
    """Every attribute of every loaded trusted_router module and class."""
    found: dict[tuple[str, str, str], Any] = {}
    for mod_name, module in list(sys.modules.items()):
        if module is None or mod_name.split(".")[0] != "trusted_router":
            continue
        for name, value in list(vars(module).items()):
            found[mod_name, "", name] = value
            if isinstance(value, type) and value.__module__ == mod_name:
                for attr, held in list(vars(value).items()):
                    if attr != "__slotnames__":  # copyreg's own cache, set by copying an instance
                        found[mod_name, name, attr] = held
    return found


def _changed_attributes(
    before: dict[tuple[str, str, str], Any], after: dict[tuple[str, str, str], Any],
) -> list[tuple[str, str, str]]:
    """Attributes of the modules in `before` that were added, removed or replaced.

    Importing a submodule binds it on its package; only that binding is allowed.
    """
    loaded = {mod_name for mod_name, _owner, _attr in before}
    missing = object()
    changed = []
    for key in before.keys() | after.keys():
        mod_name, owner, attr = key
        was, now = before.get(key, missing), after.get(key, missing)
        imported = (
            was is missing and not owner and isinstance(now, ModuleType)
            and now is sys.modules.get(f"{mod_name}.{attr}")
        )
        if mod_name in loaded and was is not now and not imported:
            changed.append(key)
    return sorted(changed)


def test_changed_attributes_reports_everything_but_a_submodule_import(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = "trusted_router.storage_gcp"
    old, new = object(), object()
    before = {(mod, "", "kept"): old, (mod, "", "gone"): None, (mod, "Cls", "swapped"): old}
    assert _changed_attributes(before, dict(before)) == []
    after = {
        (mod, "", "kept"): old,
        (mod, "Cls", "swapped"): new,
        (mod, "Cls", "added_none"): None,
        (mod, "Cls", "added_module"): json,
        (mod, "", "added_alias"): json,
        ("trusted_router.loaded_later", "", "anything"): new,
    }
    assert _changed_attributes(before, after) == [
        (mod, "", "added_alias"),
        (mod, "", "gone"),
        (mod, "Cls", "added_module"),
        (mod, "Cls", "added_none"),
        (mod, "Cls", "swapped"),
    ]
    package = {("trusted_router", "", "name"): old}
    assert _changed_attributes(
        package, {**package, ("trusted_router", "", "storage_gcp"): sys.modules[mod]},
    ) == []
    # None in sys.modules marks an import that must fail; it is not a module.
    monkeypatch.setitem(sys.modules, "trusted_router.optional", None)
    optional = ("trusted_router", "", "optional")
    assert _changed_attributes(package, {**package, optional: None}) == [optional]


def test_recording_every_answer_leaves_production_code_as_it_was() -> None:
    # The corpus replaces production functions while it records. One put back
    # wrong breaks whichever test runs next in the same process.
    before = _production_attributes()
    async_v1_answers.collect_answers()
    assert _changed_attributes(before, _production_attributes()) == []
