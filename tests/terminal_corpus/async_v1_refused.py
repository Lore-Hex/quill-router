"""Pre-count refused cases, replay state outcomes, and declared storage faults for async-v1."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import types
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Union, cast, get_args, get_origin

from annotated_types import Ge, Le, MaxLen, MinLen
from fastapi import HTTPException
from pydantic import BaseModel, ValidationError

from tests.fakes.spanner import make_fake_store
from tests.terminal_corpus.async_v1_cases import (
    _EXCLUDED_INT_OBSERVED_FIELDS,
    RAW_COUNTED_FIELDS,
    baseline_case,
)
from tests.terminal_corpus.async_v1_fixtures import (
    _VALID_PRE_COUNT_STAGES,
    _VALID_REFUSED_OUTCOMES,
    AUTH_ID,
    CORPUS_FIXTURE,
    INCLUDES_CACHE_ENDPOINT_ID,
    INT64_MAX,
    INT64_OVER,
    INVOCATION_NONCE,
    KEY_ID,
    NOW,
    OTHER_KEY_SEED_HEX,
    RESERVATION_ID,
    TICKET_KID,
    WORKSPACE_ID,
    Admission,
    AdmissionState,
    AsyncV1Case,
    HandlerFixture,
    HandoffFixtureName,
    Kind,
    Mode,
    PreCountStage,
    _endpoint_id_of_len,
    _mode_is_synchronous,
    _resolve_fixture,
    _validate_kind,
    _validate_mode,
    build_case,
    cause_label,
    make_settings,
    make_signer,
    require_default_int_max_str_digits,
    sign_ticket,
)
from tests.terminal_corpus.async_v1_fixtures import (
    swap_store as _swap_store,
)
from trusted_router import billing_snapshot as billing
from trusted_router import storage_gcp_settle_outbox
from trusted_router.async_settle_ticket import (
    TYP,
    TicketClaims,
    TicketSigner,
    verify_lookup_ticket,
)
from trusted_router.config import Settings
from trusted_router.detached_jws import b64encode, canonical
from trusted_router.services import async_settle_handler as handler
from trusted_router.services.async_settle import DrainHealth, Runtime
from trusted_router.services.async_settle_memory import MemoryHandoff
from trusted_router.storage import _STORE_PROXY, STORE, InMemoryStore


@dataclass(frozen=True)
class ReplayStateOutcome:
    """One reproducible store-state or queue-state post-count outcome pinned by real replay.

    Each entry describes a single store-state or memory-queue transition
    reproduced against the fake typed store and `MemoryHandoff` through real
    `async_settle_handler.handle`, pinning HTTP status, acceptance status,
    settlement status, and reason or error type. Pending duplicates (202),
    resolved duplicates (200), and conflicts (409) are recorded as separate
    outcomes.
    """

    outcome_id: str
    category: Literal["store_state", "queue_state"]
    handler_site: str
    precondition: str
    status_code: int
    acceptance_status: str | None
    settlement_status: str | None
    reason_or_error: str
    cost_microdollars: int | None = None
    review_required: bool = False


def _pending_dup(
    outcome_id: str,
    handler_site: str,
    precondition: str,
    *,
    category: Literal["store_state", "queue_state"] = "store_state",
) -> ReplayStateOutcome:
    return ReplayStateOutcome(
        outcome_id, category, handler_site, precondition, 202, "duplicate", "pending", "duplicate"
    )


def _resolved_dup(
    outcome_id: str,
    handler_site: str,
    precondition: str,
    *,
    settlement_status: str = "settled",
    cost_microdollars: int | None = None,
    review_required: bool = False,
) -> ReplayStateOutcome:
    return ReplayStateOutcome(
        outcome_id,
        "store_state",
        handler_site,
        precondition,
        200,
        "duplicate",
        settlement_status,
        "duplicate",
        cost_microdollars=cost_microdollars,
        review_required=review_required,
    )


def _conflict_outcome(
    outcome_id: str,
    handler_site: str,
    precondition: str,
    *,
    category: Literal["store_state", "queue_state"] = "store_state",
) -> ReplayStateOutcome:
    return ReplayStateOutcome(
        outcome_id, category, handler_site, precondition, 409, None, None, "conflict"
    )


REPLAY_STATE_OUTCOMES: tuple[ReplayStateOutcome, ...] = (
    ReplayStateOutcome(
        "store_missing_database", "store_state", "async_settle_handler._handle",
        "STORE._database is None after the count point.", 200, "sync_required", None, "unsupported_cohort",
    ),
    _pending_dup(
        "memory_pending_duplicate_identical", "async_settle_memory.MemoryHandoff.accept",
        "Identical async memory retry while matching pending intent is in MemoryHandoff.", category="queue_state",
    ),
    ReplayStateOutcome(
        "memory_pending_duplicate_at_amount_cap", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Identical async memory retry of a 1,000,000-microdollar settle already at MemoryHandoff's exact aggregate amount cap.",
        202, "duplicate", "pending", "duplicate",
        cost_microdollars=1_000_000,
    ),
    ReplayStateOutcome(
        "memory_pending_duplicate_on_expired_head", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Identical async memory retry while matching pending intent is the expired head (age 11s > 10s) in MemoryHandoff.",
        202, "duplicate", "pending", "duplicate",
        cost_microdollars=300_000,
    ),
    _pending_dup(
        "memory_pending_duplicate_on_exclusion", "async_settle_handler._handle",
        "Retry with billing exclusion (tool_cost=True) and identical terminal payload while pending in MemoryHandoff.",
    ),
    _pending_dup(
        "memory_pending_duplicate_on_price_disagreement", "async_settle_handler._handle",
        "Retry with evaluator price disagreement and identical terminal payload while pending in MemoryHandoff.",
    ),
    _pending_dup(
        "memory_pending_duplicate_on_expired_ticket", "async_settle_handler.duplicate_response",
        "Retry after ticket expiry with identical payload while pending in MemoryHandoff.",
    ),
    _pending_dup(
        "memory_pending_duplicate_on_admission_disabled", "async_settle_handler.duplicate_response",
        "Retry with async admission disabled and identical payload while pending in MemoryHandoff.",
    ),
    _pending_dup(
        "memory_pending_duplicate_on_region_not_accepting", "async_settle_handler._handle",
        "Retry in a non-accepting region with identical payload while pending in MemoryHandoff.",
    ),
    _pending_dup(
        "memory_pending_duplicate_on_pilot_not_allowed", "async_settle_handler._handle",
        "Retry outside pilot workspaces with identical payload while pending in MemoryHandoff.",
    ),
    _pending_dup(
        "memory_pending_duplicate_on_missing_admission_cache", "async_settle_handler._handle",
        "Retry with runtime.admission=None (missing admission cache) and identical payload while pending in MemoryHandoff.",
    ),
    _pending_dup(
        "memory_pending_duplicate_on_admission_cache_unhealthy", "async_settle_handler._handle",
        "Retry with unhealthy admission cache (p95_age_seconds > 5s) and identical payload while pending in MemoryHandoff.",
    ),
    _pending_dup(
        "memory_pending_duplicate_on_ticket_async_ineligible", "async_settle_handler._handle",
        "Retry with ticket async_eligible=False and identical terminal payload while pending in MemoryHandoff.",
    ),
    ReplayStateOutcome(
        "memory_fresh_accept_does_not_resolve_settled_store", "queue_state", "async_settle_handler.response",
        "Fresh async memory settle (300,000) accepted into MemoryHandoff after synchronous refund (0) settled in STORE.",
        202, "accepted", "pending", "accepted",
        cost_microdollars=300_000,
    ),
    ReplayStateOutcome(
        "memory_pending_duplicate_ordinary_does_not_resolve_store", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Pending settle (300,000) in MemoryHandoff with synchronous refund (0) settled in STORE, retried async under ordinary admission.",
        202, "duplicate", "pending", "duplicate",
        cost_microdollars=300_000,
    ),
    ReplayStateOutcome(
        "memory_pending_duplicate_pilot_denied_does_not_resolve_store", "queue_state", "async_settle_handler.settlement",
        "Pending settle (300,000) in MemoryHandoff with synchronous refund (0) settled in STORE, retried async outside pilot workspaces.",
        202, "duplicate", "pending", "duplicate",
        cost_microdollars=300_000,
    ),
    ReplayStateOutcome(
        "memory_pending_duplicate_disabled_does_not_resolve_store", "queue_state", "async_settle_handler.duplicate_response",
        "Pending settle (300,000) in MemoryHandoff with synchronous refund (0) settled in STORE, retried async with admission disabled.",
        202, "duplicate", "pending", "duplicate",
        cost_microdollars=300_000,
    ),
    ReplayStateOutcome(
        "memory_pending_duplicate_exclusion_does_not_resolve_store", "queue_state", "async_settle_handler._handle",
        "Pending settle (300,000) in MemoryHandoff with synchronous refund (0) settled in STORE, retried async with billing exclusion (tool_cost=True).",
        202, "duplicate", "pending", "duplicate",
        cost_microdollars=300_000,
    ),
    ReplayStateOutcome(
        "memory_pending_duplicate_price_disagreement_does_not_resolve_store", "queue_state", "async_settle_handler._handle",
        "Pending settle (300,000) in MemoryHandoff with synchronous refund (0) settled in STORE, retried async with evaluator price disagreement.",
        202, "duplicate", "pending", "duplicate",
        cost_microdollars=300_000,
    ),
    ReplayStateOutcome(
        "memory_pending_then_sync_on_same_runtime", "queue_state", "async_settle_handler.finish",
        "Synchronous retry of baseline_case() on the same runtime and open store holding a pending intent in MemoryHandoff.",
        200, "duplicate", "settled", "duplicate",
        cost_microdollars=300_000,
    ),
    _conflict_outcome(
        "memory_pending_conflict_different_payload", "async_settle_memory.MemoryHandoff.accept",
        "Retry with different valid terminal payload for same (authorization_id, kind) while pending in MemoryHandoff.",
        category="queue_state",
    ),
    _conflict_outcome(
        "memory_pending_conflict_on_exclusion", "async_settle_handler._handle",
        "Retry with billing exclusion and different terminal payload while pending in MemoryHandoff.",
    ),
    _conflict_outcome(
        "memory_pending_conflict_on_admission_disabled", "async_settle_handler.duplicate_response",
        "Retry with admission disabled and different valid terminal payload while pending in MemoryHandoff.",
    ),
    _conflict_outcome(
        "memory_pending_conflict_on_pilot_not_allowed", "async_settle_handler._handle",
        "Retry outside pilot workspaces with different valid terminal payload while pending in MemoryHandoff.",
    ),
    ReplayStateOutcome(
        "memory_queue_oldest_age_9", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Pre-populated MemoryHandoff whose oldest entry age is 9 seconds (below 10s limit).",
        202, "accepted", "pending", "accepted",
    ),
    ReplayStateOutcome(
        "memory_queue_oldest_age_10", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Pre-populated MemoryHandoff whose oldest entry age is 10 seconds (at 10s limit).",
        202, "accepted", "pending", "accepted",
    ),
    ReplayStateOutcome(
        "memory_queue_oldest_entry_expired", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Pre-populated MemoryHandoff with two entries accepted at 10s and 15s (at clock 21s, oldest age is 11s > 10s limit while younger entry is 6s old).",
        200, "sync_required", None, "handoff_unhealthy",
    ),
    ReplayStateOutcome(
        "memory_queue_not_accepting", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "MemoryHandoff with accepting=False while its writer thread is still alive.",
        200, "sync_required", None, "handoff_unhealthy",
    ),
    ReplayStateOutcome(
        "memory_queue_unhealthy_and_full", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "MemoryHandoff with accepting=False and 700,001 queued so health check precedes amount cap -> handoff_unhealthy.",
        200, "sync_required", None, "handoff_unhealthy",
    ),
    ReplayStateOutcome(
        "memory_queue_item_cap_below_63", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Pre-populated MemoryHandoff with 63 entries (one below 64-item limit).",
        202, "accepted", "pending", "accepted",
    ),
    ReplayStateOutcome(
        "memory_queue_item_cap_reached", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Pre-populated MemoryHandoff already at 64 entries (at 64-item limit).",
        200, "sync_required", None, "handoff_queue_full",
    ),
    ReplayStateOutcome(
        "memory_queue_amount_cap_exact", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Pre-populated MemoryHandoff with 700,000 queued under healthy tier-2 admission, then 300,000 baseline (aggregate 1,000,000).",
        202, "accepted", "pending", "accepted",
        cost_microdollars=300_000,
    ),
    ReplayStateOutcome(
        "memory_queue_amount_cap_exceeded", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Pre-populated MemoryHandoff with 700,001 queued under healthy tier-2 admission, then 300,000 baseline (aggregate 1,000,001).",
        200, "sync_required", None, "handoff_queue_full",
    ),
    ReplayStateOutcome(
        "memory_queue_amount_cap_exceeded_other_workspace", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "Pre-populated MemoryHandoff with another workspace's 700,001 queued under healthy tier-2 admission, then target 300,000 baseline (aggregate 1,000,001).",
        200, "sync_required", None, "handoff_queue_full",
    ),
    ReplayStateOutcome(
        "memory_queued_cost_tier1_below", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "MemoryHandoff queues 75 microdollars for tier 1 with cached pending 99924 (sum 99999).",
        202, "accepted", "pending", "accepted",
    ),
    ReplayStateOutcome(
        "memory_queued_cost_tier1_exact", "queue_state", "async_settle_memory.MemoryHandoff.accept",
        "MemoryHandoff queues 75 microdollars for tier 1 with cached pending 99925 (sum 100000).",
        202, "accepted", "pending", "accepted",
    ),
    ReplayStateOutcome(
        "memory_queued_cost_tier1_above", "queue_state", "async_settle_handler.admission_reason",
        "MemoryHandoff queues 75 microdollars for tier 1 with cached pending 99926 (sum 100001).",
        200, "sync_required", None, "cap_exceeded",
    ),
    ReplayStateOutcome(
        "memory_queued_cost_other_workspace_tier1", "queue_state", "async_settle_memory.MemoryHandoff.pending",
        "MemoryHandoff queues 75 microdollars for another workspace while target tier-1 durable pending is 99926 (target sum 99926 <= 100000).",
        202, "accepted", "pending", "accepted",
        cost_microdollars=300_000,
    ),
    ReplayStateOutcome(
        "memory_admission_negative_pending_over_queued_cap", "queue_state", "async_settle_handler.admission_reason",
        "MemoryHandoff queues 100,002 microdollars for tier 1 with negative cached pending -1 (admission_stale precedes cap_exceeded).",
        200, "sync_required", None, "admission_stale",
    ),
    ReplayStateOutcome(
        "memory_admission_zero_pending_over_queued_cap", "queue_state", "async_settle_handler.admission_reason",
        "MemoryHandoff queues 100,001 microdollars for tier 1 with cached pending 0 (cap_exceeded, not admission_stale).",
        200, "sync_required", None, "cap_exceeded",
    ),
    ReplayStateOutcome(
        "memory_admission_bool_pending_over_queued_cap", "queue_state", "async_settle_handler.admission_reason",
        "MemoryHandoff queues 100,000 microdollars for tier 1 with bool cached pending True (admission_stale precedes cap_exceeded).",
        200, "sync_required", None, "admission_stale",
    ),
    ReplayStateOutcome(
        "memory_admission_cache_full_entry_missing", "queue_state", "async_settle_handler.admission_reason",
        "Admission cache at 4096 fresh other-workspace entries leaves target workspace missing (entry=None -> admission_stale).",
        200, "sync_required", None, "admission_stale",
    ),
    ReplayStateOutcome(
        "memory_admission_cache_full_entry_missing_no_health", "queue_state", "async_settle_handler.admission_reason",
        "Admission cache at 4096 fresh other-workspace entries with target workspace missing and no health skips read-ahead sentinel insertion (drain_unhealthy).",
        200, "sync_required", None, "drain_unhealthy",
    ),
    ReplayStateOutcome(
        "memory_deferred_acquisition_milestone", "queue_state", "async_settle_handler.note_followups",
        "Fresh memory settle while acquisition usage-check milestone is deferred for the workspace.",
        202, "accepted", "pending", "accepted",
        cost_microdollars=300_000,
    ),
    _pending_dup(
        "outbox_pending_duplicate_identical", "async_settle_handler.enqueue_failure",
        "Identical async outbox retry while matching outbox row is pending and authorization is open.",
    ),
    _pending_dup(
        "outbox_pending_duplicate_null_workspace", "async_settle_handler.note_followups",
        "Identical async outbox retry while matching pending outbox row has async_version=1 and stored workspace_id=None.",
    ),
    _pending_dup(
        "outbox_pending_duplicate_null_model_id", "async_settle_handler.note_followups",
        "Identical async outbox retry while matching pending outbox row has async_version=1 and stored model_id=None.",
    ),
    _pending_dup(
        "outbox_pending_duplicate_missing_authorization", "async_settle_handler.settlement",
        "Identical async outbox retry while matching pending outbox row exists and gateway authorization row is absent.",
    ),
    _pending_dup(
        "outbox_pending_duplicate_on_exclusion", "async_settle_handler._handle",
        "Async outbox retry with billing exclusion and identical terminal payload while outbox row is pending.",
    ),
    _pending_dup(
        "outbox_pending_duplicate_on_price_disagreement", "async_settle_handler._handle",
        "Async outbox retry with evaluator disagreement and identical terminal payload while outbox row is pending.",
    ),
    _pending_dup(
        "outbox_pending_duplicate_on_admission_disabled", "async_settle_handler.duplicate_response",
        "Async outbox retry with admission disabled and identical payload while outbox row is pending.",
    ),
    _pending_dup(
        "outbox_pending_duplicate_on_pilot_not_allowed", "async_settle_handler._handle",
        "Async outbox retry outside pilot with identical payload while outbox row is pending.",
    ),
    _resolved_dup(
        "outbox_sync_retry_resolves_pending_intent", "async_settle_handler.finish",
        "Synchronous retry of an existing pending outbox row finalizes the open reservation.",
    ),
    _resolved_dup(
        "outbox_sync_retry_resolves_pending_refund_intent", "async_settle_handler.finish",
        "Synchronous retry of an existing pending refund outbox row finalizes the refund and marks its own row done.",
        settlement_status="refunded",
        cost_microdollars=0,
    ),
    _resolved_dup(
        "outbox_sync_retry_resolves_claimed_pending_intent", "async_settle_handler.finish",
        "Synchronous retry of an existing pending outbox row claimed by drain finalizes the reservation without clearing the worker lease.",
        settlement_status="settled",
        cost_microdollars=75,
    ),
    _resolved_dup(
        "outbox_sync_retry_resolved_done_intent", "async_settle_handler.finish",
        "Synchronous retry of an already settled done outbox row returns HTTP 200 without re-applying.",
        settlement_status="settled",
        cost_microdollars=75,
    ),
    _resolved_dup(
        "outbox_sync_retry_internal_attaches_refill_pending", "async_settle_handler.finish",
        "Synchronous retry on internal surface attaches durable auto-refill work (60s delay) to a pending outbox row with no refill work and settles it.",
        settlement_status="settled",
        cost_microdollars=75,
    ),
    _resolved_dup(
        "outbox_sync_retry_internal_attaches_refill_done", "async_settle_handler.finish",
        "Synchronous retry on internal surface attaches durable auto-refill work (60s delay) to an already settled done outbox row with no refill work.",
        settlement_status="settled",
        cost_microdollars=75,
    ),
    _resolved_dup(
        "outbox_sync_retry_internal_refund_skips_refill", "settle_outbox_drain.attach_missing_refill",
        "Synchronous refund retry on internal surface skips durable refill attachment for refund outbox rows and resolves to 200 refunded.",
        settlement_status="refunded",
        cost_microdollars=0,
    ),
    _resolved_dup(
        "outbox_sync_retry_internal_null_workspace_skips_refill", "settle_outbox_drain.attach_missing_refill",
        "Synchronous settle retry on internal surface with workspace_id=None skips durable refill attachment and records an unplaced refill follow-up.",
        settlement_status="settled",
        cost_microdollars=75,
    ),
    _resolved_dup(
        "outbox_sync_retry_different_payload_without_outbox_row", "settle_outbox_apply._apply_typed",
        "Direct synchronous settle (75) settles with no outbox row, then synchronous retry with a different valid terminal payload (125) preserves the original charge and generation.",
        settlement_status="settled",
        cost_microdollars=75,
    ),
    _resolved_dup(
        "outbox_sync_settle_after_sync_refund_without_outbox_row", "settle_outbox_apply._apply_typed",
        "Direct synchronous refund (0) settles with no outbox row, then synchronous settle (75) observes zero charge without noting a refill follow-up.",
        settlement_status="refunded",
        cost_microdollars=0,
    ),
    _resolved_dup(
        "outbox_resolved_duplicate_after_settlement", "async_settle_handler.duplicate_response",
        "Async outbox retry with identical payload after the authorization is settled.",
    ),
    _resolved_dup(
        "outbox_resolved_duplicate_null_finalized_cost", "async_settle_handler.settlement",
        "Async outbox retry with identical payload after settled authorization has finalized_cost_microdollars=None.",
        settlement_status="settled",
        cost_microdollars=0,
    ),
    _resolved_dup(
        "outbox_resolved_duplicate_on_exclusion", "async_settle_handler._handle",
        "Async outbox retry with billing exclusion and identical terminal payload after settlement.",
    ),
    _resolved_dup(
        "outbox_resolved_duplicate_on_price_disagreement", "async_settle_handler._handle",
        "Async outbox retry with evaluator disagreement and identical terminal payload after settlement.",
    ),
    _resolved_dup(
        "outbox_resolved_duplicate_on_admission_disabled", "async_settle_handler.duplicate_response",
        "Pending settle (75), synchronous refund (0) wins, then async settle retried with admission disabled.",
        settlement_status="refunded",
        cost_microdollars=0,
        review_required=False,
    ),
    _resolved_dup(
        "outbox_resolved_refund_after_settle_winner", "async_settle_handler.settlement",
        "Pending settle (75) and pending refund (0), synchronous settle wins, then async refund retried.",
        settlement_status="settled",
        cost_microdollars=75,
        review_required=True,
    ),
    _resolved_dup(
        "outbox_sync_refund_after_settle_winner", "settle_outbox_drain._resolve_row",
        "Pending settle (75) and pending refund (0), synchronous settle wins, then synchronous refund retried and marked done.",
        settlement_status="settled",
        cost_microdollars=75,
        review_required=True,
    ),
    _resolved_dup(
        "outbox_resolved_settle_after_refund_winner", "async_settle_handler.settlement",
        "Pending settle (75), synchronous refund (0) wins, then async settle retried.",
        settlement_status="refunded",
        cost_microdollars=0,
        review_required=False,
    ),
    _resolved_dup(
        "outbox_sync_settle_after_refund_winner", "settle_outbox_apply._apply_typed",
        "Pending settle (75), synchronous refund (0) wins, then synchronous settle retried and marked dead with lost-charge error.",
        settlement_status="refunded",
        cost_microdollars=0,
        review_required=False,
    ),
    _resolved_dup(
        "outbox_sync_zero_cost_settle_after_refund_winner", "settle_outbox_apply._apply_typed",
        "Pending zero-cost settle (0), synchronous refund (0) wins, then synchronous zero-cost settle indexes generation and marks row done.",
        settlement_status="refunded",
        cost_microdollars=0,
        review_required=False,
    ),
    _conflict_outcome(
        "outbox_conflict_different_payload", "async_settle_handler.enqueue_failure",
        "Async outbox retry with a different valid terminal payload for an existing outbox row.",
    ),
    _conflict_outcome(
        "outbox_conflict_equal_cost_different_payload", "async_settle_handler.enqueue_failure",
        "Async outbox retry with a different valid equal-cost (75, reasoning_tokens=1) terminal payload for an existing outbox row.",
    ),
    _conflict_outcome(
        "outbox_pending_conflict_on_price_disagreement", "async_settle_handler._handle",
        "Async outbox retry with identical ticket, unchanged raw_usage, and different terminal charge_micro (76 vs 75) causing price disagreement while pending.",
    ),
    _conflict_outcome(
        "outbox_pending_conflict_equal_cost_on_price_disagreement", "async_settle_handler._handle",
        "Async outbox retry with a different equal-cost (75, reasoning_tokens=1) terminal payload and evaluator price disagreement while pending.",
    ),
    _conflict_outcome(
        "outbox_sync_conflict_different_payload", "async_settle_handler._handle",
        "Synchronous retry with a different valid terminal payload for an existing outbox row.",
    ),
    _conflict_outcome(
        "outbox_sync_conflict_equal_cost_different_payload", "async_settle_handler._handle",
        "Synchronous retry with a different valid equal-cost (75, reasoning_tokens=1) terminal payload for an existing outbox row.",
    ),
    _conflict_outcome(
        "outbox_conflict_legacy_async_version", "async_settle_handler.conflicting",
        "Async outbox retry observes a pending outbox row with matching payload_hash and async_version=None.",
    ),
    _conflict_outcome(
        "outbox_sync_conflict_legacy_async_version", "async_settle_handler._handle",
        "Synchronous outbox retry observes a pending outbox row with matching payload_hash and async_version=None.",
    ),
    _conflict_outcome(
        "outbox_excluded_conflict_legacy_async_version", "async_settle_handler._handle",
        "Async outbox retry under exclusion (tool_cost=True) observes a pending outbox row with matching payload_hash and async_version=None.",
    ),
    _conflict_outcome(
        "outbox_price_disagreement_legacy_async_version", "async_settle_handler._handle",
        "Async outbox retry with evaluator price disagreement observes a pending outbox row with matching payload_hash and async_version=None.",
    ),
    _conflict_outcome(
        "finish_abandoned_intent", "async_settle_handler.finish",
        "Synchronous finish() observes an existing matching outbox row with status='release_approved'.",
    ),
    _resolved_dup(
        "outbox_abandoned_intent_async", "async_settle_handler.settlement",
        "Async outbox retry observes an existing matching outbox row with status='release_approved'.",
        settlement_status="failed",
        cost_microdollars=75,
        review_required=False,
    ),
    ReplayStateOutcome(
        "outbox_reservation_not_open", "store_state", "async_settle_handler._handle",
        "enqueue() raises ReservationNotOpen for an already settled matching reservation with no outbox row.",
        200, "sync_required", None, "reservation_not_open",
    ),
    ReplayStateOutcome(
        "outbox_reservation_missing", "store_state", "async_settle_handler._handle",
        "enqueue() raises ReservationNotOpen when the reservation row is absent while the matching authorization exists.",
        200, "sync_required", None, "reservation_not_open",
    ),
    ReplayStateOutcome(
        "outbox_reservation_settled_missing_authorization", "store_state", "async_settle_handler._handle",
        "enqueue() raises ReservationNotOpen when the matching reservation is settled while the gateway authorization row is absent.",
        200, "sync_required", None, "reservation_not_open",
    ),
    ReplayStateOutcome(
        "outbox_reservation_authorization_mismatch", "store_state", "async_settle_handler._handle",
        "ReservationNotOpen where stored reservation winner belongs to a different authorization_id.",
        401, None, None, "unauthorized",
    ),
    ReplayStateOutcome(
        "outbox_reservation_unsettled_authorization_mismatch", "store_state", "async_settle_handler._handle",
        "ReservationNotOpen where stored unsettled reservation belongs to a different authorization_id (401 precedes 503 reservation_unsettled).",
        401, None, None, "unauthorized",
    ),
    ReplayStateOutcome(
        "outbox_authorization_ownership_mismatch", "store_state", "async_settle_handler._handle",
        "ReservationNotOpen where stored authorization workspace_id differs from ticket claims while key_hash matches.",
        401, None, None, "unauthorized",
    ),
    ReplayStateOutcome(
        "outbox_authorization_key_ownership_mismatch", "store_state", "async_settle_handler._handle",
        "ReservationNotOpen where stored authorization workspace_id matches ticket claims while key_hash differs.",
        401, None, None, "unauthorized",
    ),
)


@dataclass(frozen=True)
class ReplayScenarioRequirement:
    """Independent reviewed requirement for one `REPLAY_STATE_OUTCOMES` entry."""

    store_state: str
    same_terminal_hash: bool | None = None
    mutation_kind: Literal["exclusion", "price", "price_charge"] | None = None
    retry_condition: str | None = None
    mode: Mode = "async"
    target_kind: Kind = "settle"
    setup_kinds: tuple[Kind, ...] = ("settle",)
    same_charge: bool | None = None


_R = ReplayScenarioRequirement
REPLAY_STATE_REQUIREMENTS: dict[str, ReplayScenarioRequirement] = {
    "store_missing_database": _R("missing_database", setup_kinds=()),
    "memory_pending_duplicate_identical": _R("memory_pending", True),
    "memory_pending_duplicate_at_amount_cap": _R("memory_pending_amount_cap", True),
    "memory_pending_duplicate_on_expired_head": _R("memory_pending_expired_head", True),
    "memory_pending_duplicate_on_exclusion": _R("memory_pending", True, "exclusion"),
    "memory_pending_duplicate_on_price_disagreement": _R("memory_pending", True, "price"),
    "memory_pending_duplicate_on_expired_ticket": _R("memory_pending", True, None, "expired_ticket"),
    "memory_pending_duplicate_on_admission_disabled": _R("memory_pending", True, None, "admission_disabled"),
    "memory_pending_duplicate_on_region_not_accepting": _R("memory_pending", True, None, "region_not_accepting"),
    "memory_pending_duplicate_on_pilot_not_allowed": _R("memory_pending", True, None, "pilot_not_allowed"),
    "memory_pending_duplicate_on_missing_admission_cache": _R("memory_pending", True, None, "missing_admission_cache"),
    "memory_pending_duplicate_on_admission_cache_unhealthy": _R("memory_pending", True, None, "admission_cache_unhealthy"),
    "memory_pending_duplicate_on_ticket_async_ineligible": _R("memory_pending", True, None, "ticket_async_ineligible"),
    "memory_fresh_accept_does_not_resolve_settled_store": _R("memory_empty_store_settled", setup_kinds=("refund",)),
    "memory_pending_duplicate_ordinary_does_not_resolve_store": _R(
        "memory_pending_store_settled", True, setup_kinds=("settle", "refund"),
    ),
    "memory_pending_duplicate_pilot_denied_does_not_resolve_store": _R(
        "memory_pending_store_settled", True, None, "pilot_not_allowed", setup_kinds=("settle", "refund"),
    ),
    "memory_pending_duplicate_disabled_does_not_resolve_store": _R(
        "memory_pending_store_settled", True, None, "admission_disabled", setup_kinds=("settle", "refund"),
    ),
    "memory_pending_duplicate_exclusion_does_not_resolve_store": _R(
        "memory_pending_store_settled", True, "exclusion", setup_kinds=("settle", "refund"),
    ),
    "memory_pending_duplicate_price_disagreement_does_not_resolve_store": _R(
        "memory_pending_store_settled", True, "price", setup_kinds=("settle", "refund"),
    ),
    "memory_pending_then_sync_on_same_runtime": _R("memory_pending_open_store", True, mode="sync"),
    "memory_pending_conflict_different_payload": _R("memory_pending", False),
    "memory_pending_conflict_on_exclusion": _R("memory_pending", False, "exclusion"),
    "memory_pending_conflict_on_admission_disabled": _R("memory_pending", False, None, "admission_disabled"),
    "memory_pending_conflict_on_pilot_not_allowed": _R("memory_pending", False, None, "pilot_not_allowed"),
    "memory_queue_oldest_age_9": _R("memory_oldest_age_9"),
    "memory_queue_oldest_age_10": _R("memory_oldest_age_10"),
    "memory_queue_oldest_entry_expired": _R("memory_oldest_expired"),
    "memory_queue_not_accepting": _R("memory_not_accepting", setup_kinds=()),
    "memory_queue_unhealthy_and_full": _R("memory_unhealthy_and_full_700001"),
    "memory_queue_item_cap_below_63": _R("memory_item_cap_63"),
    "memory_queue_item_cap_reached": _R("memory_item_cap"),
    "memory_queue_amount_cap_exact": _R("memory_amount_cap_700000"),
    "memory_queue_amount_cap_exceeded": _R("memory_amount_cap_700001"),
    "memory_queue_amount_cap_exceeded_other_workspace": _R("memory_amount_cap_other_ws_700001"),
    "memory_queued_cost_tier1_below": _R("memory_queued_cost_99924"),
    "memory_queued_cost_tier1_exact": _R("memory_queued_cost_99925"),
    "memory_queued_cost_tier1_above": _R("memory_queued_cost_99926"),
    "memory_queued_cost_other_workspace_tier1": _R("memory_queued_cost_other_ws_99926"),
    "memory_admission_negative_pending_over_queued_cap": _R("memory_admission_neg_pending"),
    "memory_admission_zero_pending_over_queued_cap": _R("memory_admission_zero_pending"),
    "memory_admission_bool_pending_over_queued_cap": _R("memory_admission_bool_pending"),
    "memory_admission_cache_full_entry_missing": _R("memory_admission_cache_full", setup_kinds=()),
    "memory_admission_cache_full_entry_missing_no_health": _R("memory_admission_cache_full_no_health", setup_kinds=()),
    "memory_deferred_acquisition_milestone": _R("memory_deferred_milestone", setup_kinds=()),
    "outbox_pending_duplicate_identical": _R("outbox_pending", True),
    "outbox_pending_duplicate_null_workspace": _R("outbox_pending_null_workspace", True),
    "outbox_pending_duplicate_null_model_id": _R("outbox_pending_null_model_id", True),
    "outbox_pending_duplicate_missing_authorization": _R("outbox_pending_missing_auth", True),
    "outbox_pending_duplicate_on_exclusion": _R("outbox_pending", True, "exclusion"),
    "outbox_pending_duplicate_on_price_disagreement": _R("outbox_pending", True, "price"),
    "outbox_pending_duplicate_on_admission_disabled": _R("outbox_pending", True, None, "admission_disabled"),
    "outbox_pending_duplicate_on_pilot_not_allowed": _R("outbox_pending", True, None, "pilot_not_allowed"),
    "outbox_sync_retry_resolves_pending_intent": _R("outbox_pending", True, mode="sync"),
    "outbox_sync_retry_resolves_pending_refund_intent": _R(
        "outbox_pending", True, mode="sync", target_kind="refund", setup_kinds=("refund",),
    ),
    "outbox_sync_retry_resolves_claimed_pending_intent": _R("outbox_pending_claimed", True, mode="sync"),
    "outbox_sync_retry_resolved_done_intent": _R("outbox_resolved", True, mode="sync", setup_kinds=("settle", "settle")),
    "outbox_sync_retry_internal_attaches_refill_pending": _R("outbox_pending", True, mode="sync"),
    "outbox_sync_retry_internal_attaches_refill_done": _R("outbox_resolved", True, mode="sync", setup_kinds=("settle", "settle")),
    "outbox_sync_retry_internal_refund_skips_refill": _R(
        "outbox_pending", True, mode="sync", target_kind="refund", setup_kinds=("refund",),
    ),
    "outbox_sync_retry_internal_null_workspace_skips_refill": _R(
        "outbox_pending_null_workspace", True, mode="sync", setup_kinds=("settle",),
    ),
    "outbox_sync_retry_different_payload_without_outbox_row": _R(
        "outbox_sync_settled_no_outbox", False, mode="sync", setup_kinds=("settle",),
    ),
    "outbox_sync_settle_after_sync_refund_without_outbox_row": _R(
        "outbox_sync_refunded_no_outbox", mode="sync", target_kind="settle", setup_kinds=("refund",),
    ),
    "outbox_resolved_duplicate_after_settlement": _R("outbox_resolved", True, setup_kinds=("settle", "settle")),
    "outbox_resolved_duplicate_null_finalized_cost": _R("outbox_resolved_null_cost", True, setup_kinds=("settle", "settle")),
    "outbox_resolved_duplicate_on_exclusion": _R("outbox_resolved", True, "exclusion", setup_kinds=("settle", "settle")),
    "outbox_resolved_duplicate_on_price_disagreement": _R("outbox_resolved", True, "price", setup_kinds=("settle", "settle")),
    "outbox_resolved_duplicate_on_admission_disabled": _R(
        "outbox_competing_refund_won", True, None, "admission_disabled",
        target_kind="settle", setup_kinds=("settle", "refund"),
    ),
    "outbox_resolved_refund_after_settle_winner": _R(
        "outbox_competing_settle_won", True, target_kind="refund", setup_kinds=("settle", "refund", "settle")
    ),
    "outbox_sync_refund_after_settle_winner": _R(
        "outbox_competing_settle_won", True, mode="sync", target_kind="refund", setup_kinds=("settle", "refund", "settle")
    ),
    "outbox_resolved_settle_after_refund_winner": _R(
        "outbox_competing_refund_won", True, target_kind="settle", setup_kinds=("settle", "refund")
    ),
    "outbox_sync_settle_after_refund_winner": _R(
        "outbox_competing_refund_won", True, mode="sync", target_kind="settle", setup_kinds=("settle", "refund")
    ),
    "outbox_sync_zero_cost_settle_after_refund_winner": _R(
        "outbox_competing_refund_won_zero_settle", True, mode="sync", target_kind="settle", setup_kinds=("settle", "refund")
    ),
    "outbox_conflict_different_payload": _R("outbox_pending", False),
    "outbox_conflict_equal_cost_different_payload": _R("outbox_pending", False, same_charge=True),
    "outbox_pending_conflict_on_price_disagreement": _R("outbox_pending", False, "price_charge"),
    "outbox_pending_conflict_equal_cost_on_price_disagreement": _R("outbox_pending", False, "price", same_charge=True),
    "outbox_sync_conflict_different_payload": _R("outbox_pending", False, mode="sync"),
    "outbox_sync_conflict_equal_cost_different_payload": _R("outbox_pending", False, mode="sync", same_charge=True),
    "outbox_conflict_legacy_async_version": _R("outbox_pending_legacy_version", True),
    "outbox_sync_conflict_legacy_async_version": _R("outbox_pending_legacy_version", True, mode="sync"),
    "outbox_excluded_conflict_legacy_async_version": _R("outbox_pending_legacy_version", True, "exclusion"),
    "outbox_price_disagreement_legacy_async_version": _R("outbox_pending_legacy_version", True, "price"),
    "finish_abandoned_intent": _R("outbox_abandoned", True, mode="sync"),
    "outbox_abandoned_intent_async": _R("outbox_abandoned", True, mode="async"),
    "outbox_reservation_not_open": _R("reservation_settled_same_auth", setup_kinds=()),
    "outbox_reservation_missing": _R("reservation_missing_same_auth", setup_kinds=()),
    "outbox_reservation_settled_missing_authorization": _R("reservation_settled_missing_auth", setup_kinds=()),
    "outbox_reservation_authorization_mismatch": _R("reservation_settled_other_auth", setup_kinds=()),
    "outbox_reservation_unsettled_authorization_mismatch": _R("reservation_unsettled_other_auth", setup_kinds=()),
    "outbox_authorization_ownership_mismatch": _R("authorization_other_owner", setup_kinds=()),
    "outbox_authorization_key_ownership_mismatch": _R("authorization_other_key", setup_kinds=()),
}


@dataclass(frozen=True)
class PreparedReplayScenario:
    """Executable setup for one `REPLAY_STATE_OUTCOMES` entry, ready for target replay."""

    outcome_id: str
    raw: bytes
    runtime: Runtime
    settings: Settings
    kind: Kind = "settle"
    setup_kinds: tuple[Kind, ...] = ("settle",)
    synchronous: bool = False
    now: int = NOW
    original_raw: bytes | None = None
    store: Any = None
    db: Any = None
    defer_milestone_workspaces: tuple[str, ...] = ()


def _mutate_retry_bytes(case: AsyncV1Case, kind: str) -> bytes:
    body = copy.deepcopy(case.body)
    if kind == "exclusion":
        body["observed"]["tool_cost"] = True
    elif kind == "price":
        body["raw_usage"]["input_tokens"] += 100
    elif kind == "price_charge":
        body["terminal"]["charge_micro"] = 76
    else:
        raise ValueError(f"unsupported retry mutation kind: {kind!r}")
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def prepare_replay_state_scenario(
    outcome_id: str,
    *,
    seed_reservation: Callable[..., tuple[Any, Any, Any]],
    invoke: Callable[..., tuple[Any | None, HTTPException | None]],
) -> PreparedReplayScenario:
    """Configure store and queue state for `outcome_id` and return the target replay request."""
    base_mem = baseline_case()
    base_outbox = build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={},
        fixture="outbox",
        tag="state_replay:outbox_base",
    )
    diff_mem = build_case(
        raw_usage={"input_tokens": 200, "output_tokens": 50},
        observed={},
        tag="state_replay:mem_diff",
    )
    diff_outbox = build_case(
        raw_usage={"input_tokens": 200, "output_tokens": 50},
        observed={},
        fixture="outbox",
        tag="state_replay:outbox_diff",
    )
    equal_cost_diff_outbox = build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50, "reasoning_tokens": 1},
        observed={},
        fixture="outbox",
        tag="state_replay:outbox_equal_cost_diff",
    )
    refund_outbox = build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={},
        kind="refund",
        fixture="outbox",
        tag="state_replay:outbox_refund",
    )
    outbox_by_kind: dict[Kind, AsyncV1Case] = {
        "settle": base_outbox,
        "refund": refund_outbox,
    }

    def _accept_mem() -> tuple[Any, Any, Runtime, Settings]:
        store, db = make_fake_store(request_record_write_mode="typed")
        rt, stg = base_mem.handler_runtime(), base_mem.handler_settings()
        with _swap_store(store):
            resp, exc = invoke(
                base_mem.wire_bytes(), kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW
            )
        assert exc is None and resp is not None and resp.status_code == 202
        assert json.loads(bytes(resp.body))["data"]["acceptance"]["status"] == "accepted"
        return store, db, rt, stg

    def _seed_outbox(case: AsyncV1Case) -> tuple[Any, Any, Runtime, Settings]:
        rt, stg = case.handler_runtime(), case.handler_settings()
        store, db, _claims = seed_reservation(case, runtime=rt, settings=stg)
        return store, db, rt, stg

    def _run_outbox_steps(
        steps: tuple[tuple[Kind, bool, int], ...],
    ) -> tuple[Any, Any, Runtime, Settings]:
        store, db, rt, stg = _seed_outbox(base_outbox)
        with _swap_store(store):
            for step_kind, step_sync, expected_status in steps:
                step_case = outbox_by_kind[step_kind]
                resp, exc = invoke(
                    step_case.wire_bytes(),
                    kind=step_kind,
                    runtime=rt,
                    settings=stg,
                    synchronous=step_sync,
                    now=NOW,
                )
                assert exc is None and resp is not None and resp.status_code == expected_status, (
                    step_kind, step_sync, expected_status, resp, exc,
                )
        return store, db, rt, stg

    def _accept_outbox() -> tuple[Any, Any, Runtime, Settings]:
        store, db, rt, stg = _run_outbox_steps((("settle", False, 202),))
        assert db.settle_outbox[(AUTH_ID, "settle")]["status"] == "pending"
        return store, db, rt, stg

    def _resolve_outbox() -> tuple[Any, Any, Runtime, Settings]:
        store, db, rt, stg = _run_outbox_steps((("settle", False, 202), ("settle", True, 200)))
        assert db.reservations[RESERVATION_ID]["settled"] is True
        return store, db, rt, stg

    if outcome_id == "store_missing_database":
        mem_store = InMemoryStore()
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_mem.wire_bytes(),
            runtime=base_mem.handler_runtime(), settings=base_mem.handler_settings(),
            kind="settle", setup_kinds=(),
            store=mem_store,
        )

    if outcome_id == "memory_deferred_acquisition_milestone":
        store, db = make_fake_store(request_record_write_mode="typed")
        rt, stg = base_mem.handler_runtime(), base_mem.handler_settings()
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_mem.wire_bytes(),
            runtime=rt, settings=stg, kind="settle", setup_kinds=(),
            store=store, db=db, defer_milestone_workspaces=(WORKSPACE_ID,),
        )

    mem_retry_specs: dict[str, tuple[AsyncV1Case, str | None, dict[str, Any] | None, str | None, int]] = {
        "memory_pending_duplicate_identical": (base_mem, None, None, None, NOW),
        "memory_pending_duplicate_on_exclusion": (base_mem, "exclusion", None, None, NOW),
        "memory_pending_duplicate_on_price_disagreement": (base_mem, "price", None, None, NOW),
        "memory_pending_duplicate_on_expired_ticket": (base_mem, None, None, None, NOW + 400),
        "memory_pending_duplicate_on_admission_disabled": (base_mem, None, {"async_settle_enabled": False}, None, NOW),
        "memory_pending_duplicate_on_region_not_accepting": (base_mem, None, {"async_settle_accept_regions": "us-west1"}, None, NOW),
        "memory_pending_duplicate_on_pilot_not_allowed": (base_mem, None, {"async_settle_pilot_workspaces": "ws-other"}, None, NOW),
        "memory_pending_duplicate_on_missing_admission_cache": (base_mem, None, None, "clear", NOW),
        "memory_pending_duplicate_on_admission_cache_unhealthy": (base_mem, None, None, "unhealthy", NOW),
        "memory_pending_conflict_different_payload": (diff_mem, None, None, None, NOW),
        "memory_pending_conflict_on_exclusion": (diff_mem, "exclusion", None, None, NOW),
        "memory_pending_conflict_on_admission_disabled": (diff_mem, None, {"async_settle_enabled": False}, None, NOW),
        "memory_pending_conflict_on_pilot_not_allowed": (diff_mem, None, {"async_settle_pilot_workspaces": "ws-other"}, None, NOW),
    }
    if outcome_id in mem_retry_specs:
        case, mut_kind, overrides, adm_mode, now_val = mem_retry_specs[outcome_id]
        store, db, rt, stg = _accept_mem()
        if overrides:
            stg = make_settings(**overrides)
        if adm_mode == "clear":
            rt.admission = None
        elif adm_mode == "unhealthy":
            assert rt.admission is not None
            rt.admission.health = DrainHealth(observed_at=rt.admission.clock(), p95_age_seconds=6.0)
        raw = _mutate_retry_bytes(case, mut_kind) if mut_kind is not None else case.wire_bytes()
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=raw, runtime=rt, settings=stg, now=now_val,
            original_raw=base_mem.wire_bytes(), store=store, db=db,
        )

    if outcome_id == "memory_pending_duplicate_at_amount_cap":
        cap_mem = build_case(
            raw_usage={"input_tokens": 1_000_000, "output_tokens": 0},
            prompt_price=1_000_000,
            completion_price=0,
            tag="state_replay:mem_cap_at",
        )
        store, db = make_fake_store(request_record_write_mode="typed")
        rt, stg = cap_mem.handler_runtime(), cap_mem.handler_settings()
        cap_raw = cap_mem.wire_bytes()
        with _swap_store(store):
            r0, e0 = invoke(cap_raw, kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW)
        assert e0 is None and r0 is not None and r0.status_code == 202
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=cap_raw, runtime=rt, settings=stg,
            original_raw=cap_raw, store=store, db=db,
        )

    if outcome_id == "memory_pending_duplicate_on_expired_head":
        store, db = make_fake_store(request_record_write_mode="typed")
        rt, stg = base_mem.handler_runtime(), base_mem.handler_settings()
        assert isinstance(rt.memory, MemoryHandoff)
        clock_now = [10.0]
        rt.memory.clock = lambda: clock_now[0]
        mem_raw = base_mem.wire_bytes()
        with _swap_store(store):
            r0, e0 = invoke(mem_raw, kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW)
        assert e0 is None and r0 is not None and r0.status_code == 202
        clock_now[0] = 21.0
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=mem_raw, runtime=rt, settings=stg,
            original_raw=mem_raw, store=store, db=db,
        )

    if outcome_id == "memory_pending_duplicate_on_ticket_async_ineligible":
        store, db, rt, stg = _accept_mem()
        inelig_mem = build_case(
            raw_usage=dict(base_mem.body["raw_usage"]),
            observed={},
            fixture=HandlerFixture(admission=AdmissionState(pending_micro=100_001, tier=1)),
            tag="state_replay:mem_ticket_inelig",
        )
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=inelig_mem.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle",),
            original_raw=base_mem.wire_bytes(), store=store, db=db,
        )

    if outcome_id == "memory_pending_then_sync_on_same_runtime":
        rt, stg = base_mem.handler_runtime(), base_mem.handler_settings()
        store, db, _claims = seed_reservation(base_mem, runtime=rt, settings=stg)
        mem_raw = base_mem.wire_bytes()
        with _swap_store(store):
            r_mem, e_mem = invoke(mem_raw, kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW)
        assert e_mem is None and r_mem is not None and r_mem.status_code == 202
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=mem_raw, runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle",), synchronous=True,
            original_raw=mem_raw, store=store, db=db,
        )

    if outcome_id == "memory_fresh_accept_does_not_resolve_settled_store":
        refund_mem = build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            kind="refund",
            tag="state_replay:mem_fresh_sync_refund",
        )
        rt, stg = base_mem.handler_runtime(), base_mem.handler_settings()
        store, db, _claims = seed_reservation(base_mem, runtime=rt, settings=stg)
        with _swap_store(store):
            r_sync, e_sync = invoke(
                refund_mem.wire_bytes(), kind="refund", runtime=rt, settings=stg, synchronous=True, now=NOW
            )
            assert e_sync is None and r_sync is not None and r_sync.status_code == 200
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_mem.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=("refund",),
            store=store, db=db,
        )

    if outcome_id == "memory_queue_not_accepting":
        store, db = make_fake_store(request_record_write_mode="typed")
        rt, stg = base_mem.handler_runtime(), base_mem.handler_settings()
        assert isinstance(rt.memory, MemoryHandoff)
        rt.memory.accepting = False
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_mem.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=(), store=store, db=db,
        )

    if outcome_id in (
        "memory_admission_cache_full_entry_missing",
        "memory_admission_cache_full_entry_missing_no_health",
    ):
        store, db = make_fake_store(request_record_write_mode="typed")
        rt, stg = base_mem.handler_runtime(), base_mem.handler_settings()
        assert rt.admission is not None
        now_c = rt.admission.clock()
        rt.admission.entries.clear()
        for i in range(4096):
            rt.admission.entries[f"ws-fill-{i}"] = (now_c, Admission(0, 2))
        if outcome_id == "memory_admission_cache_full_entry_missing_no_health":
            rt.admission.health = None
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_mem.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=(), store=store, db=db,
        )

    mem_no_resolve_specs: dict[str, tuple[str | None, dict[str, Any] | None]] = {
        "memory_pending_duplicate_ordinary_does_not_resolve_store": (None, None),
        "memory_pending_duplicate_pilot_denied_does_not_resolve_store": (None, {"async_settle_pilot_workspaces": "ws-other"}),
        "memory_pending_duplicate_disabled_does_not_resolve_store": (None, {"async_settle_enabled": False}),
        "memory_pending_duplicate_exclusion_does_not_resolve_store": ("exclusion", None),
        "memory_pending_duplicate_price_disagreement_does_not_resolve_store": ("price", None),
    }
    if outcome_id in mem_no_resolve_specs:
        mut_kind, overrides = mem_no_resolve_specs[outcome_id]
        refund_mem = build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            kind="refund",
            tag="state_replay:mem_sync_refund",
        )
        rt, stg = base_mem.handler_runtime(), base_mem.handler_settings()
        store, db, _claims = seed_reservation(base_mem, runtime=rt, settings=stg)
        with _swap_store(store):
            r_mem, e_mem = invoke(
                base_mem.wire_bytes(), kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW
            )
            assert e_mem is None and r_mem is not None and r_mem.status_code == 202
            r_sync, e_sync = invoke(
                refund_mem.wire_bytes(), kind="refund", runtime=rt, settings=stg, synchronous=True, now=NOW
            )
            assert e_sync is None and r_sync is not None and r_sync.status_code == 200
        if overrides:
            stg = make_settings(**overrides)
        raw = _mutate_retry_bytes(base_mem, mut_kind) if mut_kind is not None else base_mem.wire_bytes()
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=raw, runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle", "refund"),
            original_raw=base_mem.wire_bytes(), store=store, db=db,
        )

    mem_age_targets: dict[str, float] = {
        "memory_queue_oldest_age_9": 19.0,
        "memory_queue_oldest_age_10": 20.0,
        "memory_queue_oldest_entry_expired": 21.0,
    }
    mem_cap_targets: dict[str, int] = {
        "memory_queue_item_cap_below_63": 63,
        "memory_queue_item_cap_reached": 64,
    }
    mem_amount_cap_targets: dict[str, tuple[int, str]] = {
        "memory_queue_amount_cap_exact": (700_000, WORKSPACE_ID),
        "memory_queue_amount_cap_exceeded": (700_001, WORKSPACE_ID),
        "memory_queue_amount_cap_exceeded_other_workspace": (700_001, "ws-other-mem"),
        "memory_queue_unhealthy_and_full": (700_001, WORKSPACE_ID),
    }
    mem_queued_cost_targets: dict[str, tuple[int, str]] = {
        "memory_queued_cost_tier1_below": (99_924, WORKSPACE_ID),
        "memory_queued_cost_tier1_exact": (99_925, WORKSPACE_ID),
        "memory_queued_cost_tier1_above": (99_926, WORKSPACE_ID),
        "memory_queued_cost_other_workspace_tier1": (99_926, "ws-other-mem"),
    }
    mem_adm_pending_targets: dict[str, tuple[int, Any]] = {
        "memory_admission_negative_pending_over_queued_cap": (100_002, -1),
        "memory_admission_zero_pending_over_queued_cap": (100_001, 0),
        "memory_admission_bool_pending_over_queued_cap": (100_000, True),
    }
    if (
        outcome_id in mem_age_targets
        or outcome_id in mem_cap_targets
        or outcome_id in mem_amount_cap_targets
        or outcome_id in mem_queued_cost_targets
        or outcome_id in mem_adm_pending_targets
    ):
        store, db = make_fake_store(request_record_write_mode="typed")
        rt, stg = base_mem.handler_runtime(), base_mem.handler_settings()
        with _swap_store(store):
            if outcome_id in mem_age_targets:
                clock_now = [10.0]
                assert isinstance(rt.memory, MemoryHandoff)
                rt.memory.clock = lambda: clock_now[0]
                first = build_case(
                    raw_usage={"input_tokens": 100, "output_tokens": 50},
                    observed={}, authorization_id="auth-older-mem", tag="state_replay:mem_older",
                )
                r0, e0 = invoke(first.wire_bytes(), kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW)
                assert e0 is None and r0 is not None and r0.status_code == 202
                if outcome_id == "memory_queue_oldest_entry_expired":
                    clock_now[0] = 15.0
                    second = build_case(
                        raw_usage={"input_tokens": 100, "output_tokens": 50},
                        observed={}, authorization_id="auth-younger-mem", tag="state_replay:mem_younger",
                    )
                    r1, e1 = invoke(second.wire_bytes(), kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW)
                    assert e1 is None and r1 is not None and r1.status_code == 202
                clock_now[0] = mem_age_targets[outcome_id]
            elif outcome_id in mem_cap_targets:
                for i in range(mem_cap_targets[outcome_id]):
                    filler = build_case(
                        raw_usage={"input_tokens": 0, "output_tokens": 0},
                        observed={}, authorization_id=f"auth-cap-{i}", tag=f"state_replay:mem_cap_{i}",
                    )
                    r0, e0 = invoke(filler.wire_bytes(), kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW)
                    assert e0 is None and r0 is not None and r0.status_code == 202
            elif outcome_id in mem_amount_cap_targets:
                queued_micro, seed_ws = mem_amount_cap_targets[outcome_id]
                assert rt.admission is not None
                if seed_ws != WORKSPACE_ID:
                    rt.admission.entries[seed_ws] = (rt.admission.clock(), Admission(0, 2))
                seeded = build_case(
                    raw_usage={"input_tokens": queued_micro, "output_tokens": 0},
                    observed={}, prompt_price=1_000_000, completion_price=0,
                    workspace_id=seed_ws,
                    authorization_id=f"auth-amount-cap-{seed_ws}-{queued_micro}",
                    key_id=KEY_ID if seed_ws == WORKSPACE_ID else "key-other-mem",
                    reservation_id=RESERVATION_ID if seed_ws == WORKSPACE_ID else "res-other-mem",
                    fixture=HandlerFixture(admission=AdmissionState(workspace_id=seed_ws)),
                    tag=f"state_replay:mem_amount_cap_{seed_ws}_{queued_micro}",
                )
                r0, e0 = invoke(seeded.wire_bytes(), kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW)
                assert e0 is None and r0 is not None and r0.status_code == 202
                if outcome_id == "memory_queue_unhealthy_and_full":
                    assert isinstance(rt.memory, MemoryHandoff)
                    rt.memory.accepting = False
            elif outcome_id in mem_adm_pending_targets:
                queued_val, pending_val = mem_adm_pending_targets[outcome_id]
                queued_entry = build_case(
                    raw_usage={"input_tokens": queued_val, "output_tokens": 0},
                    observed={}, prompt_price=1_000_000, completion_price=0,
                    authorization_id=f"auth-adm-pending-{queued_val}",
                    tag=f"state_replay:mem_adm_pending_{queued_val}",
                )
                r0, e0 = invoke(queued_entry.wire_bytes(), kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW)
                assert e0 is None and r0 is not None and r0.status_code == 202
                assert rt.admission is not None
                rt.admission.entries[WORKSPACE_ID] = (rt.admission.clock(), Admission(cast(Any, pending_val), 1))

                def _read_adm_pending(_ws: str, _v: Any = pending_val) -> Admission:
                    return Admission(cast(Any, _v), 1)

                rt.admission.read = _read_adm_pending
            else:
                pending_val, seed_ws = mem_queued_cost_targets[outcome_id]
                assert rt.admission is not None
                if seed_ws != WORKSPACE_ID:
                    rt.admission.entries[seed_ws] = (rt.admission.clock(), Admission(0, 2))
                queued_entry = build_case(
                    raw_usage={"input_tokens": 100, "output_tokens": 50},
                    observed={},
                    workspace_id=seed_ws,
                    authorization_id="auth-queued-cost" if seed_ws == WORKSPACE_ID else f"auth-queued-cost-{seed_ws}",
                    key_id=KEY_ID if seed_ws == WORKSPACE_ID else "key-other-mem",
                    reservation_id=RESERVATION_ID if seed_ws == WORKSPACE_ID else "res-other-mem",
                    fixture=HandlerFixture(admission=AdmissionState(workspace_id=seed_ws)),
                    tag=f"state_replay:mem_queued_cost_{seed_ws}",
                )
                r0, e0 = invoke(queued_entry.wire_bytes(), kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW)
                assert e0 is None and r0 is not None and r0.status_code == 202
                rt.admission.entries[WORKSPACE_ID] = (rt.admission.clock(), Admission(pending_val, 1))

                def _read_tier1(_ws: str, _v: int = pending_val) -> Admission:
                    return Admission(_v, 1)

                rt.admission.read = _read_tier1
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_mem.wire_bytes(), runtime=rt, settings=stg,
            store=store, db=db,
        )

    outbox_retry_specs: dict[str, tuple[AsyncV1Case, str | None, dict[str, Any] | None, bool, bool]] = {
        "outbox_pending_duplicate_identical": (base_outbox, None, None, False, False),
        "outbox_pending_duplicate_on_exclusion": (base_outbox, "exclusion", None, False, False),
        "outbox_pending_duplicate_on_price_disagreement": (base_outbox, "price", None, False, False),
        "outbox_pending_duplicate_on_admission_disabled": (base_outbox, None, {"async_settle_enabled": False}, False, False),
        "outbox_pending_duplicate_on_pilot_not_allowed": (base_outbox, None, {"async_settle_pilot_workspaces": "ws-other"}, False, False),
        "outbox_sync_retry_resolves_pending_intent": (base_outbox, None, None, True, False),
        "outbox_sync_retry_resolved_done_intent": (base_outbox, None, None, True, True),
        "outbox_sync_retry_internal_attaches_refill_pending": (base_outbox, None, {"service_surface": "internal"}, True, False),
        "outbox_sync_retry_internal_attaches_refill_done": (base_outbox, None, {"service_surface": "internal"}, True, True),
        "outbox_resolved_duplicate_after_settlement": (base_outbox, None, None, False, True),
        "outbox_resolved_duplicate_on_exclusion": (base_outbox, "exclusion", None, False, True),
        "outbox_resolved_duplicate_on_price_disagreement": (base_outbox, "price", None, False, True),
        "outbox_conflict_different_payload": (diff_outbox, None, None, False, False),
        "outbox_conflict_equal_cost_different_payload": (equal_cost_diff_outbox, None, None, False, False),
        "outbox_pending_conflict_on_price_disagreement": (base_outbox, "price_charge", None, False, False),
        "outbox_pending_conflict_equal_cost_on_price_disagreement": (equal_cost_diff_outbox, "price", None, False, False),
        "outbox_sync_conflict_different_payload": (diff_outbox, None, None, True, False),
        "outbox_sync_conflict_equal_cost_different_payload": (equal_cost_diff_outbox, None, None, True, False),
    }
    if outcome_id in outbox_retry_specs:
        case, mut_kind, overrides, sync_flag, resolved_flag = outbox_retry_specs[outcome_id]
        store, db, rt, stg = _resolve_outbox() if resolved_flag else _accept_outbox()
        if overrides:
            stg = make_settings(async_settle_handoff_mode="outbox", **overrides)
        raw = _mutate_retry_bytes(case, mut_kind) if mut_kind is not None else case.wire_bytes()
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=raw, runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle", "settle") if resolved_flag else ("settle",),
            synchronous=sync_flag, original_raw=base_outbox.wire_bytes(), store=store, db=db,
        )

    if outcome_id == "outbox_sync_retry_different_payload_without_outbox_row":
        store, db, rt, stg = _run_outbox_steps((("settle", True, 200),))
        assert (AUTH_ID, "settle") not in db.settle_outbox
        assert db.reservations[RESERVATION_ID]["settled"] is True
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=diff_outbox.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle",),
            synchronous=True, original_raw=base_outbox.wire_bytes(), store=store, db=db,
        )

    if outcome_id == "outbox_sync_settle_after_sync_refund_without_outbox_row":
        store, db, rt, stg = _run_outbox_steps((("refund", True, 200),))
        assert (AUTH_ID, "settle") not in db.settle_outbox and (AUTH_ID, "refund") not in db.settle_outbox
        assert db.reservations[RESERVATION_ID]["settled"] is True
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_outbox.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=("refund",),
            synchronous=True, original_raw=refund_outbox.wire_bytes(), store=store, db=db,
        )

    if outcome_id in (
        "outbox_sync_retry_resolves_pending_refund_intent",
        "outbox_sync_retry_internal_refund_skips_refill",
    ):
        store, db, rt, stg = _run_outbox_steps((("refund", False, 202),))
        assert db.settle_outbox[(AUTH_ID, "refund")]["status"] == "pending"
        if outcome_id == "outbox_sync_retry_internal_refund_skips_refill":
            stg = make_settings(async_settle_handoff_mode="outbox", service_surface="internal")
        refund_raw = refund_outbox.wire_bytes()
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=refund_raw, runtime=rt, settings=stg,
            kind="refund", setup_kinds=("refund",),
            synchronous=True, original_raw=refund_raw, store=store, db=db,
        )

    if outcome_id == "outbox_sync_zero_cost_settle_after_refund_winner":
        zero_outbox = build_case(
            raw_usage={"input_tokens": 0, "output_tokens": 0},
            observed={},
            fixture="outbox",
            tag="state_replay:outbox_zero_settle",
        )
        store, db, rt, stg = _seed_outbox(zero_outbox)
        zero_raw = zero_outbox.wire_bytes()
        with _swap_store(store):
            r1, e1 = invoke(zero_raw, kind="settle", runtime=rt, settings=stg, synchronous=False, now=NOW)
            assert e1 is None and r1 is not None and r1.status_code == 202
            r2, e2 = invoke(refund_outbox.wire_bytes(), kind="refund", runtime=rt, settings=stg, synchronous=True, now=NOW)
            assert e2 is None and r2 is not None and r2.status_code == 200
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=zero_raw, runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle", "refund"),
            synchronous=True, original_raw=zero_raw, store=store, db=db,
        )

    competing_specs: dict[str, tuple[tuple[tuple[Kind, bool, int], ...], Kind, bool, dict[str, Any] | None]] = {
        "outbox_resolved_refund_after_settle_winner": (
            (("settle", False, 202), ("refund", False, 202), ("settle", True, 200)),
            "refund",
            False,
            None,
        ),
        "outbox_sync_refund_after_settle_winner": (
            (("settle", False, 202), ("refund", False, 202), ("settle", True, 200)),
            "refund",
            True,
            None,
        ),
        "outbox_resolved_settle_after_refund_winner": (
            (("settle", False, 202), ("refund", True, 200)),
            "settle",
            False,
            None,
        ),
        "outbox_sync_settle_after_refund_winner": (
            (("settle", False, 202), ("refund", True, 200)),
            "settle",
            True,
            None,
        ),
        "outbox_resolved_duplicate_on_admission_disabled": (
            (("settle", False, 202), ("refund", True, 200)),
            "settle",
            False,
            {"async_settle_enabled": False},
        ),
    }
    if outcome_id in competing_specs:
        steps, target_kind, target_sync, overrides = competing_specs[outcome_id]
        store, db, rt, stg = _run_outbox_steps(steps)
        if overrides:
            stg = make_settings(async_settle_handoff_mode="outbox", **overrides)
        target_raw = outbox_by_kind[target_kind].wire_bytes()
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=target_raw, runtime=rt, settings=stg,
            kind=target_kind, setup_kinds=tuple(step[0] for step in steps),
            synchronous=target_sync, original_raw=target_raw, store=store, db=db,
        )

    if outcome_id in (
        "outbox_conflict_legacy_async_version",
        "outbox_sync_conflict_legacy_async_version",
        "outbox_excluded_conflict_legacy_async_version",
        "outbox_price_disagreement_legacy_async_version",
    ):
        store, db, rt, stg = _accept_outbox()
        db.settle_outbox[(AUTH_ID, "settle")]["async_version"] = None
        raw = (
            _mutate_retry_bytes(base_outbox, "price")
            if outcome_id == "outbox_price_disagreement_legacy_async_version"
            else (
                _mutate_retry_bytes(base_outbox, "exclusion")
                if outcome_id == "outbox_excluded_conflict_legacy_async_version"
                else base_outbox.wire_bytes()
            )
        )
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=raw, runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle",),
            synchronous=(outcome_id == "outbox_sync_conflict_legacy_async_version"),
            original_raw=base_outbox.wire_bytes(), store=store, db=db,
        )

    if outcome_id in (
        "outbox_pending_duplicate_null_workspace",
        "outbox_sync_retry_internal_null_workspace_skips_refill",
        "outbox_pending_duplicate_null_model_id",
        "outbox_pending_duplicate_missing_authorization",
    ):
        store, db, rt, stg = _accept_outbox()
        sync_flag = False
        if outcome_id in (
            "outbox_pending_duplicate_null_workspace",
            "outbox_sync_retry_internal_null_workspace_skips_refill",
        ):
            # Valid enqueue and protected refresh paths always copy claims.workspace_id
            # into row.workspace_id, so a non-null row.workspace_id never disagrees
            # with claims.workspace_id on valid async-v1 rows; only the null-workspace
            # fallback in async_settle_handler.note_followups is reachable under that invariant.
            db.settle_outbox[(AUTH_ID, "settle")]["workspace_id"] = None
            if outcome_id == "outbox_sync_retry_internal_null_workspace_skips_refill":
                stg = make_settings(async_settle_handoff_mode="outbox", service_surface="internal")
                sync_flag = True
        elif outcome_id == "outbox_pending_duplicate_null_model_id":
            db.settle_outbox[(AUTH_ID, "settle")]["model_id"] = None
        else:
            del db.gateway_authorizations[AUTH_ID]
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_outbox.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle",),
            synchronous=sync_flag, original_raw=base_outbox.wire_bytes(), store=store, db=db,
        )

    if outcome_id == "outbox_resolved_duplicate_null_finalized_cost":
        store, db, rt, stg = _resolve_outbox()
        auth_row = db.gateway_authorizations[AUTH_ID]
        auth_row["finalized_cost_microdollars"] = None
        auth_payload = json.loads(auth_row["payload"])
        auth_payload["finalized_cost_microdollars"] = None
        auth_row["payload"] = json.dumps(auth_payload)
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_outbox.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle", "settle"),
            synchronous=False, original_raw=base_outbox.wire_bytes(), store=store, db=db,
        )

    if outcome_id == "outbox_sync_retry_resolves_claimed_pending_intent":
        store, db, rt, stg = _accept_outbox()
        pinned_iso = dt.datetime.fromtimestamp(NOW, dt.UTC).isoformat().replace("+00:00", "Z")
        orig_iso_now = storage_gcp_settle_outbox._iso_now
        storage_gcp_settle_outbox._iso_now = lambda: pinned_iso
        try:
            with _swap_store(store):
                outbox = handler.spanner_settle_outbox()
                existing_row = outbox.get(AUTH_ID, "settle")
                assert existing_row is not None
                claimed = outbox._claim_one(existing_row, owner="drain", lease_until="2099-01-01T00:00:00Z")
                assert claimed is True
        finally:
            storage_gcp_settle_outbox._iso_now = orig_iso_now
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_outbox.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle",),
            synchronous=True, original_raw=base_outbox.wire_bytes(), store=store, db=db,
        )

    if outcome_id in ("finish_abandoned_intent", "outbox_abandoned_intent_async"):
        store, db, rt, stg = _accept_outbox()
        db.settle_outbox[(AUTH_ID, "settle")]["status"] = "release_approved"
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_outbox.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=("settle",),
            synchronous=(outcome_id == "finish_abandoned_intent"),
            original_raw=base_outbox.wire_bytes(), store=store, db=db,
        )

    if outcome_id in (
        "outbox_reservation_not_open",
        "outbox_reservation_missing",
        "outbox_reservation_settled_missing_authorization",
        "outbox_reservation_authorization_mismatch",
        "outbox_reservation_unsettled_authorization_mismatch",
        "outbox_authorization_ownership_mismatch",
        "outbox_authorization_key_ownership_mismatch",
    ):
        store, db, rt, stg = _seed_outbox(base_outbox)
        if outcome_id == "outbox_reservation_not_open":
            db.reservations[RESERVATION_ID]["settled"] = True
        elif outcome_id == "outbox_reservation_missing":
            del db.reservations[RESERVATION_ID]
        elif outcome_id == "outbox_reservation_settled_missing_authorization":
            db.reservations[RESERVATION_ID]["settled"] = True
            del db.gateway_authorizations[AUTH_ID]
        elif outcome_id == "outbox_reservation_authorization_mismatch":
            # Inconsistent fixture: reservation is settled under another winner
            # while the requested authorization stays open; async_v1_answers
            # classifies this as booked_by="preexisting" because pre_res_settled is True.
            db.reservations[RESERVATION_ID].update(settled=True, authorization_id="auth-other-winner")
        elif outcome_id == "outbox_reservation_unsettled_authorization_mismatch":
            db.reservations[RESERVATION_ID].update(settled=False, authorization_id="auth-other-winner")
        elif outcome_id == "outbox_authorization_ownership_mismatch":
            db.reservations[RESERVATION_ID]["settled"] = True
            auth_row = db.gateway_authorizations[AUTH_ID]
            auth_row["workspace_id"] = "ws-other-owner"
            auth_payload = json.loads(auth_row["payload"])
            auth_payload["workspace_id"] = "ws-other-owner"
            auth_row["payload"] = json.dumps(auth_payload)
        else:
            db.reservations[RESERVATION_ID]["settled"] = True
            auth_row = db.gateway_authorizations[AUTH_ID]
            auth_row["key_hash"] = "key-other-owner"
            auth_payload = json.loads(auth_row["payload"])
            auth_payload["key_hash"] = "key-other-owner"
            auth_row["payload"] = json.dumps(auth_payload)
        return PreparedReplayScenario(
            outcome_id=outcome_id, raw=base_outbox.wire_bytes(), runtime=rt, settings=stg,
            kind="settle", setup_kinds=(),
            store=store, db=db,
        )

    raise KeyError(f"unknown replay state outcome: {outcome_id!r}")


def verify_replay_scenario_precondition(
    outcome: ReplayStateOutcome,
    scenario: PreparedReplayScenario,
) -> None:
    """Assert the independent reviewed requirement, store/queue state, and retry mutation before replay."""
    oid = outcome.outcome_id
    req = REPLAY_STATE_REQUIREMENTS[oid]
    precond = outcome.precondition.lower()
    expected_sync = _mode_is_synchronous(req.mode)
    assert scenario.synchronous is expected_sync, (oid, scenario.synchronous, req.mode)
    assert scenario.kind == req.target_kind, (oid, scenario.kind, req.target_kind)
    assert scenario.setup_kinds == req.setup_kinds, (oid, scenario.setup_kinds, req.setup_kinds)
    assert ("synchronous" in precond) is expected_sync or req.store_state in (
        "outbox_competing_settle_won",
        "outbox_competing_refund_won",
        "memory_pending_store_settled",
        "memory_empty_store_settled",
    ), (oid, outcome.precondition, req.mode)
    parsed = handler.parse(scenario.raw)
    claims = handler.verify(parsed, scenario.runtime, scenario.kind, scenario.now)
    retry_hash = billing.canonical_hash(parsed.terminal)

    orig_hash: str | None = None
    orig_parsed: Any = None
    if req.same_terminal_hash is not None or req.mutation_kind is not None:
        assert scenario.original_raw is not None, (oid, "missing original_raw for retry comparison")
        orig_parsed = handler.parse(scenario.original_raw)
        orig_hash = billing.canonical_hash(orig_parsed.terminal)
        if req.same_terminal_hash is True:
            assert retry_hash == orig_hash, (oid, "expected unchanged terminal hash")
        elif req.same_terminal_hash is False:
            assert retry_hash != orig_hash, (oid, "expected different terminal hash")
            assert "different" in precond, (oid, outcome.precondition)
        if req.same_charge is True:
            assert parsed.terminal.charge_micro == orig_parsed.terminal.charge_micro == 75, (
                oid, parsed.terminal.charge_micro, orig_parsed.terminal.charge_micro,
            )
            assert retry_hash != orig_hash, (oid, "equal-cost competitor must have different terminal hash")
            assert parsed.terminal.usage != orig_parsed.terminal.usage, (
                oid, parsed.terminal.usage, orig_parsed.terminal.usage,
            )
            assert orig_parsed.terminal.usage.reasoning_tokens == 0 and parsed.terminal.usage.reasoning_tokens == 1, (
                oid, orig_parsed.terminal.usage, parsed.terminal.usage,
            )

    if req.mutation_kind == "exclusion":
        assert scenario.raw != scenario.original_raw, (oid, "exclusion mutation produced identical bytes")
        assert billing.exclusion(orig_parsed.observed) is None, oid
        assert billing.exclusion(parsed.observed) == "tool_cost", oid
        assert "exclusion" in precond, (oid, outcome.precondition)
    elif req.mutation_kind == "price":
        assert scenario.raw != scenario.original_raw, (oid, "price mutation produced identical bytes")
        assert billing.exclusion(parsed.observed) is None, oid
        try:
            handler.price(parsed)
        except HTTPException as price_exc:
            assert price_exc.status_code == 409, oid
        else:
            raise AssertionError(f"{oid}: expected price() 409 disagreement before replay")
        assert "disagreement" in precond, (oid, outcome.precondition)
    elif req.mutation_kind == "price_charge":
        assert scenario.raw != scenario.original_raw, (oid, "price_charge mutation produced identical bytes")
        assert parsed.ticket == orig_parsed.ticket, (oid, "expected identical settlement_ticket")
        assert parsed.terminal.authorization_id == orig_parsed.terminal.authorization_id, oid
        assert parsed.raw == orig_parsed.raw, (oid, "expected unchanged raw_usage")
        assert orig_parsed.terminal.charge_micro == 75 and parsed.terminal.charge_micro == 76, (
            oid, orig_parsed.terminal.charge_micro, parsed.terminal.charge_micro,
        )
        assert billing.exclusion(parsed.observed) is None, oid
        try:
            handler.price(parsed)
        except HTTPException as price_exc:
            assert price_exc.status_code == 409, oid
            price_detail: Any = price_exc.detail
            err = price_detail["error"]
            assert err["message"] == "Async settlement amount mismatch", (oid, err)
            assert err["expected_cost_microdollars"] == 75 and err["claimed_cost_microdollars"] == 76, (oid, err)
        else:
            raise AssertionError(f"{oid}: expected price() 409 disagreement before replay")
        assert "disagreement" in precond, (oid, outcome.precondition)
    elif req.mutation_kind is not None:
        raise AssertionError(f"unknown mutation_kind {req.mutation_kind!r}")

    if req.retry_condition == "admission_cache_unhealthy":
        adm = scenario.runtime.admission
        assert adm is not None and isinstance(scenario.runtime.memory, MemoryHandoff), oid
        health = adm.health
        assert health is not None, (oid, "unhealthy cache retry requires a present DrainHealth observation")
        now_clock = adm.clock()
        assert 0 <= now_clock - health.observed_at < 5.0, (oid, now_clock, health.observed_at)
        assert health.p95_age_seconds == 6.0 and health.p95_age_seconds > 5, (oid, health.p95_age_seconds)
        queued = scenario.runtime.memory.pending(claims.workspace_id)
        cap = scenario.settings.async_settle_pilot_cap_micro
        assert not adm.eligible(claims.workspace_id, cap, queued_micro=queued, cached_only=True), oid
        assert handler.admission_reason(scenario.runtime, claims.workspace_id, cap, queued_micro=queued) == "drain_unhealthy", oid
        # Control: changing only p95 > 5 back to 5.0 must restore cached-only eligibility.
        adm.health = DrainHealth(observed_at=health.observed_at, p95_age_seconds=5.0)
        try:
            assert adm.eligible(claims.workspace_id, cap, queued_micro=queued, cached_only=True), (
                oid, "control clearing only p95 > 5 did not restore eligibility"
            )
        finally:
            adm.health = health
        assert "unhealthy" in precond, (oid, outcome.precondition)
    elif req.retry_condition is not None:
        cond_checks = {
            "expired_ticket": (scenario.now >= claims.exp, "expir"),
            "admission_disabled": (not scenario.settings.async_settle_admission_enabled, "disabled"),
            "region_not_accepting": (not scenario.settings.async_settle_accept_region_allowed(), "region"),
            "pilot_not_allowed": (not scenario.settings.async_settle_pilot_allows(claims.workspace_id), "pilot"),
            "missing_admission_cache": (scenario.runtime.admission is None, "missing"),
            "ticket_async_ineligible": (not claims.async_eligible, "async_eligible=false"),
        }
        assert req.retry_condition in cond_checks, f"unknown retry_condition {req.retry_condition!r} for {oid}"
        ok, word = cond_checks[req.retry_condition]
        assert ok and word in precond, (oid, outcome.precondition)

    st = req.store_state
    store_ctx = _swap_store(scenario.store) if scenario.store is not None else _swap_store(_STORE_PROXY.target)
    with store_ctx:
        if st == "missing_database":
            assert getattr(STORE, "_database", None) is None and "_database" in precond and "none" in precond, (oid, outcome.precondition)
        elif st == "memory_pending":
            assert isinstance(scenario.runtime.memory, MemoryHandoff), oid
            row = scenario.runtime.memory.get(AUTH_ID, "settle")
            assert row is not None and row.payload_hash == orig_hash and "memoryhandoff" in precond, (oid, outcome.precondition)
        elif st == "memory_pending_open_store":
            assert isinstance(scenario.runtime.memory, MemoryHandoff) and scenario.db is not None, oid
            row = scenario.runtime.memory.get(AUTH_ID, "settle")
            assert row is not None and row.payload_hash == orig_hash, oid
            assert scenario.db.reservations[RESERVATION_ID]["settled"] is False, oid
            assert not scenario.db.settle_outbox and "memoryhandoff" in precond, (oid, outcome.precondition)
        elif st == "memory_pending_amount_cap":
            assert isinstance(scenario.runtime.memory, MemoryHandoff), oid
            assert len(scenario.runtime.memory.index) == 1, oid
            row = scenario.runtime.memory.get(AUTH_ID, "settle")
            assert (
                row is not None
                and row.payload_hash == orig_hash
                and row.actual_cost_micro == 1_000_000
                and scenario.runtime.memory.pending(WORKSPACE_ID) == 1_000_000
                and parsed.terminal.charge_micro == 1_000_000
                and "memoryhandoff" in precond
            ), (oid, row, outcome.precondition)
        elif st == "memory_pending_expired_head":
            assert isinstance(scenario.runtime.memory, MemoryHandoff), oid
            items = list(scenario.runtime.memory.index.items())
            assert (
                len(items) == 1
                and items[0][0] == (AUTH_ID, "settle")
                and items[0][1].row.payload_hash == orig_hash
                and items[0][1].accepted_at == 10.0
                and scenario.runtime.memory.clock() == 21.0
                and scenario.runtime.memory.clock() - items[0][1].accepted_at == 11.0
                and "memoryhandoff" in precond
            ), (oid, items, outcome.precondition)
        elif st == "memory_pending_store_settled":
            assert isinstance(scenario.runtime.memory, MemoryHandoff), oid
            row = scenario.runtime.memory.get(AUTH_ID, "settle")
            auth = STORE.get_gateway_authorization(AUTH_ID)
            assert (
                row is not None
                and row.payload_hash == orig_hash
                and row.actual_cost_micro == 300_000
                and auth is not None
                and auth.settled is True
                and auth.finalization_outcome == "refunded"
                and auth.finalized_cost_microdollars == 0
                and scenario.db.reservations[RESERVATION_ID]["settled"] is True
                and "memoryhandoff" in precond
            ), (oid, row, auth, outcome.precondition)
        elif st in ("memory_oldest_age_9", "memory_oldest_age_10", "memory_oldest_expired"):
            assert isinstance(scenario.runtime.memory, MemoryHandoff), oid
            items = list(scenario.runtime.memory.index.items())
            if st == "memory_oldest_expired":
                assert [k for k, _ in items] == [("auth-older-mem", "settle"), ("auth-younger-mem", "settle")], (oid, items)
                assert [e.accepted_at for _, e in items] == [10.0, 15.0], (oid, items)
                assert scenario.runtime.memory.clock() == 21.0, oid
                assert scenario.runtime.memory.clock() - items[0][1].accepted_at == 11.0, oid
                assert scenario.runtime.memory.clock() - items[1][1].accepted_at == 6.0, oid
            else:
                expected_age = 9.0 if st == "memory_oldest_age_9" else 10.0
                assert len(items) == 1, oid
                assert scenario.runtime.memory.clock() - items[0][1].accepted_at == expected_age, (oid, expected_age)
        elif st in ("memory_item_cap_63", "memory_item_cap"):
            expected_count = 63 if st == "memory_item_cap_63" else 64
            assert isinstance(scenario.runtime.memory, MemoryHandoff) and len(scenario.runtime.memory.index) == expected_count, oid
        elif st in (
            "memory_amount_cap_700000",
            "memory_amount_cap_700001",
            "memory_amount_cap_other_ws_700001",
            "memory_unhealthy_and_full_700001",
        ):
            expected_queued = int(st.rsplit("_", 1)[1])
            other_ws = st == "memory_amount_cap_other_ws_700001"
            assert isinstance(scenario.runtime.memory, MemoryHandoff) and len(scenario.runtime.memory.index) == 1, oid
            if st == "memory_unhealthy_and_full_700001":
                assert scenario.runtime.memory.accepting is False, oid
            expected_target_pending = 0 if other_ws else expected_queued
            assert scenario.runtime.memory.pending(WORKSPACE_ID) == expected_target_pending, (oid, expected_target_pending)
            if other_ws:
                assert scenario.runtime.memory.pending("ws-other-mem") == expected_queued, (oid, expected_queued)
            assert sum(p.row.actual_cost_micro for p in scenario.runtime.memory.index.values()) == expected_queued, oid
            assert parsed.terminal.charge_micro == 300_000, (oid, parsed.terminal.charge_micro)
            assert scenario.runtime.admission is not None
            entry = scenario.runtime.admission.entries.get(WORKSPACE_ID)
            assert entry is not None and entry[1] == Admission(0, 2), (oid, entry)
            assert scenario.runtime.admission.eligible(
                WORKSPACE_ID,
                scenario.settings.async_settle_pilot_cap_micro,
                queued_micro=expected_target_pending,
                cached_only=True,
            ), (oid, "workspace admission threshold must remain permissive")
        elif st in ("memory_queued_cost_99924", "memory_queued_cost_99925", "memory_queued_cost_99926", "memory_queued_cost_other_ws_99926"):
            expected_pending = int(st.rsplit("_", 1)[1])
            other_ws = st == "memory_queued_cost_other_ws_99926"
            assert isinstance(scenario.runtime.memory, MemoryHandoff)
            assert scenario.runtime.memory.pending(WORKSPACE_ID) == (0 if other_ws else 75), oid
            if other_ws:
                assert scenario.runtime.memory.pending("ws-other-mem") == 75, oid
            assert sum(p.row.actual_cost_micro for p in scenario.runtime.memory.index.values()) == 75, oid
            assert scenario.runtime.admission is not None
            entry = scenario.runtime.admission.entries.get(WORKSPACE_ID)
            assert entry is not None and entry[1] == Admission(expected_pending, 1), (oid, entry, expected_pending)
        elif st == "memory_empty_store_settled":
            assert isinstance(scenario.runtime.memory, MemoryHandoff) and not scenario.runtime.memory.index, oid
            auth = STORE.get_gateway_authorization(AUTH_ID)
            assert (
                auth is not None
                and auth.settled is True
                and auth.finalization_outcome == "refunded"
                and auth.finalized_cost_microdollars == 0
                and scenario.db.reservations[RESERVATION_ID]["settled"] is True
                and "memoryhandoff" in precond
            ), (oid, auth, outcome.precondition)
        elif st == "memory_not_accepting":
            assert isinstance(scenario.runtime.memory, MemoryHandoff), oid
            assert scenario.runtime.memory.accepting is False and scenario.runtime.memory.thread.is_alive() is True, oid
        elif st in ("memory_admission_cache_full", "memory_admission_cache_full_no_health"):
            assert isinstance(scenario.runtime.memory, MemoryHandoff) and not scenario.runtime.memory.index, oid
            assert scenario.runtime.admission is not None and len(scenario.runtime.admission.entries) == 4096, oid
            assert WORKSPACE_ID not in scenario.runtime.admission.entries, oid
            if st == "memory_admission_cache_full_no_health":
                assert scenario.runtime.admission.health is None, oid
        elif st in ("memory_admission_neg_pending", "memory_admission_zero_pending", "memory_admission_bool_pending"):
            expected_queued, expected_pending = (
                (100_002, -1) if st == "memory_admission_neg_pending"
                else ((100_001, 0) if st == "memory_admission_zero_pending" else (100_000, True))
            )
            assert isinstance(scenario.runtime.memory, MemoryHandoff)
            assert scenario.runtime.memory.pending(WORKSPACE_ID) == expected_queued, (oid, expected_queued)
            assert scenario.runtime.admission is not None
            entry = scenario.runtime.admission.entries.get(WORKSPACE_ID)
            assert entry is not None and entry[1] is not None, (oid, entry)
            assert type(entry[1].pending_micro) is type(expected_pending) and entry[1].pending_micro == expected_pending and entry[1].tier == 1, (oid, entry, expected_pending)
            assert expected_pending + expected_queued == 100_001, oid
        elif st == "memory_deferred_milestone":
            assert isinstance(scenario.runtime.memory, MemoryHandoff) and not scenario.runtime.memory.index, oid
            assert scenario.defer_milestone_workspaces == (WORKSPACE_ID,) and "deferred" in precond, (oid, outcome.precondition)
        elif st == "outbox_pending":
            outbox_row = scenario.db.settle_outbox.get((AUTH_ID, scenario.kind))
            assert (
                outbox_row is not None
                and outbox_row["status"] != "done"
                and outbox_row["async_version"] == 1
                and outbox_row["payload_hash"] == orig_hash
                and scenario.db.reservations[RESERVATION_ID]["settled"] is False
                and "outbox" in precond
            ), (oid, outcome.precondition)
            if oid.startswith("outbox_sync_retry_internal_attaches_refill_"):
                assert scenario.settings.service_surface == "internal", oid
                assert outbox_row["auto_refill_workspace_id"] is None and outbox_row["auto_refill_status"] is None, (oid, outbox_row)
            if req.same_charge is True:
                stored_body = json.loads(outbox_row["settle_body"])
                assert outbox_row["actual_cost_micro"] == parsed.terminal.charge_micro == 75, (oid, outbox_row)
                assert outbox_row["payload_hash"] != retry_hash, (oid, outbox_row["payload_hash"], retry_hash)
                assert stored_body["reasoning_tokens"] == 0 and parsed.terminal.usage.reasoning_tokens == 1, (
                    oid, stored_body, parsed.terminal.usage,
                )
        elif st == "outbox_pending_null_workspace":
            outbox_row = scenario.db.settle_outbox.get((AUTH_ID, scenario.kind))
            assert (
                outbox_row is not None
                and outbox_row["status"] == "pending"
                and outbox_row["async_version"] == 1
                and outbox_row["payload_hash"] == orig_hash
                and outbox_row["workspace_id"] is None
                and scenario.db.reservations[RESERVATION_ID]["settled"] is False
                and "workspace_id=none" in precond
            ), (oid, outbox_row, outcome.precondition)
        elif st == "outbox_pending_null_model_id":
            outbox_row = scenario.db.settle_outbox.get((AUTH_ID, scenario.kind))
            assert (
                outbox_row is not None
                and outbox_row["status"] == "pending"
                and outbox_row["async_version"] == 1
                and outbox_row["payload_hash"] == orig_hash
                and outbox_row["model_id"] is None
                and scenario.db.reservations[RESERVATION_ID]["settled"] is False
                and "model_id=none" in precond
            ), (oid, outbox_row, outcome.precondition)
        elif st == "outbox_pending_missing_auth":
            outbox_row = scenario.db.settle_outbox.get((AUTH_ID, scenario.kind))
            assert (
                outbox_row is not None
                and outbox_row["status"] == "pending"
                and outbox_row["async_version"] == 1
                and outbox_row["payload_hash"] == orig_hash
                and AUTH_ID not in scenario.db.gateway_authorizations
                and scenario.db.reservations[RESERVATION_ID]["settled"] is False
            ), (oid, outbox_row, outcome.precondition)
        elif st == "outbox_pending_claimed":
            outbox_row = scenario.db.settle_outbox.get((AUTH_ID, scenario.kind))
            assert (
                outbox_row is not None
                and outbox_row["status"] == "pending"
                and outbox_row["async_version"] == 1
                and outbox_row["payload_hash"] == orig_hash
                and outbox_row["lease_owner"] == "drain"
                and outbox_row["leased_until"] == "2099-01-01T00:00:00Z"
                and isinstance(outbox_row["settle_body"], str)
                and scenario.db.reservations[RESERVATION_ID]["settled"] is False
                and "claimed by drain" in precond
            ), (oid, outbox_row, outcome.precondition)
        elif st == "outbox_pending_legacy_version":
            outbox_row = scenario.db.settle_outbox.get((AUTH_ID, scenario.kind))
            assert (
                outbox_row is not None
                and outbox_row["status"] == "pending"
                and outbox_row["async_version"] is None
                and outbox_row["payload_hash"] == orig_hash
                and scenario.db.reservations[RESERVATION_ID]["settled"] is False
                and "async_version=none" in precond
            ), (oid, outbox_row, outcome.precondition)
        elif st == "outbox_resolved":
            outbox_row = scenario.db.settle_outbox.get((AUTH_ID, "settle"))
            auth = STORE.get_gateway_authorization(AUTH_ID)
            assert (
                outbox_row is not None
                and outbox_row["status"] == "done"
                and outbox_row["payload_hash"] == orig_hash
                and scenario.db.reservations[RESERVATION_ID]["settled"] is True
                and auth is not None
                and auth.settled is True
            ), (oid, outbox_row)
            assert "settled" in precond or "settlement" in precond, (oid, outcome.precondition)
            if oid.startswith("outbox_sync_retry_internal_attaches_refill_"):
                assert scenario.settings.service_surface == "internal", oid
                assert outbox_row["auto_refill_workspace_id"] is None and outbox_row["auto_refill_status"] is None, (oid, outbox_row)
        elif st == "outbox_sync_settled_no_outbox":
            auth = STORE.get_gateway_authorization(AUTH_ID)
            res = scenario.db.reservations[RESERVATION_ID]
            assert (
                (AUTH_ID, "settle") not in scenario.db.settle_outbox
                and res["settled"] is True
                and res["actual_micro"] == 75
                and auth is not None
                and auth.settled is True
                and auth.finalized_cost_microdollars == 75
                and parsed.terminal.charge_micro == 125
                and len(scenario.db.generation_records) == 1
                and len(scenario.db.operational_analytics_outbox) == 1
                and len(scenario.db.analytics_outbox) == 1
                and "no outbox row" in precond
            ), (oid, res, auth, outcome.precondition)
            gen_payload = json.loads(next(iter(scenario.db.generation_records.values()))["payload"])
            assert gen_payload["total_cost_microdollars"] == 75 and gen_payload["tokens_prompt"] == 100, (oid, gen_payload)
        elif st == "outbox_sync_refunded_no_outbox":
            auth = STORE.get_gateway_authorization(AUTH_ID)
            res = scenario.db.reservations[RESERVATION_ID]
            assert (
                (AUTH_ID, "settle") not in scenario.db.settle_outbox
                and (AUTH_ID, "refund") not in scenario.db.settle_outbox
                and res["settled"] is True
                and res["actual_micro"] == 0
                and auth is not None
                and auth.settled is True
                and auth.finalization_outcome == "refunded"
                and auth.finalized_cost_microdollars == 0
                and parsed.terminal.charge_micro == 75
                and not scenario.db.generation_records
                and "no outbox row" in precond
            ), (oid, res, auth, outcome.precondition)
        elif st == "outbox_resolved_null_cost":
            outbox_row = scenario.db.settle_outbox.get((AUTH_ID, "settle"))
            auth = STORE.get_gateway_authorization(AUTH_ID)
            assert (
                outbox_row is not None
                and outbox_row["status"] == "done"
                and outbox_row["payload_hash"] == orig_hash
                and scenario.db.reservations[RESERVATION_ID]["settled"] is True
                and auth is not None
                and auth.settled is True
                and auth.finalized_cost_microdollars is None
            ), (oid, outbox_row, auth)
        elif st == "outbox_competing_settle_won":
            settle_row = scenario.db.settle_outbox.get((AUTH_ID, "settle"))
            refund_row = scenario.db.settle_outbox.get((AUTH_ID, "refund"))
            res = scenario.db.reservations[RESERVATION_ID]
            auth = STORE.get_gateway_authorization(AUTH_ID)
            assert (
                settle_row is not None
                and settle_row["status"] == "done"
                and settle_row["actual_cost_micro"] == 75
                and refund_row is not None
                and refund_row["status"] == "pending"
                and refund_row["actual_cost_micro"] == 0
                and refund_row["payload_hash"] == orig_hash
                and res["settled"] is True
                and res["actual_micro"] == 75
                and auth is not None
                and auth.settled is True
                and auth.finalization_outcome == "settled"
                and auth.finalized_cost_microdollars == 75
            ), (oid, settle_row, refund_row, res, auth)
        elif st in ("outbox_competing_refund_won", "outbox_competing_refund_won_zero_settle"):
            expected_settle_cost = 0 if st == "outbox_competing_refund_won_zero_settle" else 75
            settle_row = scenario.db.settle_outbox.get((AUTH_ID, "settle"))
            res = scenario.db.reservations[RESERVATION_ID]
            auth = STORE.get_gateway_authorization(AUTH_ID)
            assert (
                settle_row is not None
                and settle_row["status"] == "pending"
                and settle_row["actual_cost_micro"] == expected_settle_cost
                and settle_row["payload_hash"] == orig_hash
                and (AUTH_ID, "refund") not in scenario.db.settle_outbox
                and res["settled"] is True
                and res["actual_micro"] == 0
                and auth is not None
                and auth.settled is True
                and auth.finalization_outcome == "refunded"
                and auth.finalized_cost_microdollars == 0
            ), (oid, settle_row, res, auth)
        elif st == "outbox_abandoned":
            outbox_row = scenario.db.settle_outbox.get((AUTH_ID, "settle"))
            assert (
                outbox_row is not None
                and outbox_row["status"] == "release_approved"
                and outbox_row["payload_hash"] == orig_hash
                and "release_approved" in precond
            ), (oid, outcome.precondition)
        elif st == "reservation_settled_same_auth":
            res = scenario.db.reservations[RESERVATION_ID]
            assert (AUTH_ID, "settle") not in scenario.db.settle_outbox and res["settled"] is True and res["authorization_id"] == AUTH_ID and "reservationnotopen" in precond, (oid, outcome.precondition)
        elif st == "reservation_missing_same_auth":
            auth = STORE.get_gateway_authorization(AUTH_ID)
            assert (
                (AUTH_ID, "settle") not in scenario.db.settle_outbox
                and RESERVATION_ID not in scenario.db.reservations
                and auth is not None
                and auth.workspace_id == claims.workspace_id
                and auth.key_hash == claims.key_id
                and "reservationnotopen" in precond
            ), (oid, auth, outcome.precondition)
        elif st == "reservation_settled_missing_auth":
            res = scenario.db.reservations[RESERVATION_ID]
            assert (
                (AUTH_ID, "settle") not in scenario.db.settle_outbox
                and res["settled"] is True
                and res["authorization_id"] == AUTH_ID
                and AUTH_ID not in scenario.db.gateway_authorizations
                and "reservationnotopen" in precond
            ), (oid, res, outcome.precondition)
        elif st == "reservation_settled_other_auth":
            res = scenario.db.reservations[RESERVATION_ID]
            assert res["settled"] is True and res["authorization_id"] != AUTH_ID and "reservationnotopen" in precond and "authorization_id" in precond, (oid, outcome.precondition)
        elif st == "reservation_unsettled_other_auth":
            res = scenario.db.reservations[RESERVATION_ID]
            assert res["settled"] is False and res["authorization_id"] != AUTH_ID and "reservationnotopen" in precond and "authorization_id" in precond, (oid, outcome.precondition)
        elif st == "authorization_other_owner":
            auth = STORE.get_gateway_authorization(AUTH_ID)
            assert (
                scenario.db.reservations[RESERVATION_ID]["settled"] is True
                and auth is not None
                and auth.workspace_id != claims.workspace_id
                and auth.key_hash == claims.key_id
            ), oid
            assert "reservationnotopen" in precond and "workspace_id" in precond, (oid, outcome.precondition)
        elif st == "authorization_other_key":
            auth = STORE.get_gateway_authorization(AUTH_ID)
            assert (
                scenario.db.reservations[RESERVATION_ID]["settled"] is True
                and auth is not None
                and auth.workspace_id == claims.workspace_id
                and auth.key_hash != claims.key_id
            ), oid
            assert "reservationnotopen" in precond and "key_hash" in precond, (oid, outcome.precondition)
        else:
            raise AssertionError(f"unhandled replay store state {st!r} for {oid}")


@dataclass(frozen=True)
class ReplayStorageFault:
    """One storage-fault or concurrent-race post-count situation deferred to the replay step.

    These situations require injected storage RPC failures, concurrent INSERT
    races, inconsistent transaction reads, or monotonic deadline expiry. Only
    the situation and its precondition are recorded here with no claimed
    answer; the replay step pins their exact HTTP status and reason.
    """

    fault_id: str
    handler_site: str
    precondition: str


InterleaveRequestKind = Literal["sync", "sync_price_disagreement", "async"]
InterleaveInsertionKind = Literal["matching", "competing", "competing_equal_cost"]


@dataclass(frozen=True)
class LookupInterleavingSpec:
    """One concurrent outbox-enqueue interleaving after a missed lookup (or before enqueue on async)."""

    fault_id: str
    request_kind: InterleaveRequestKind
    after_miss: int
    insertion: InterleaveInsertionKind
    handler_site: str
    precondition: str


_LOOKUP_INTERLEAVING_POINTS: tuple[tuple[InterleaveRequestKind, tuple[tuple[int, str], ...]], ...] = (
    (
        "sync",
        (
            (1, "async_settle_handler._handle"),
            (2, "async_settle_handler.finish"),
            (3, "async_settle_handler.finish"),
        ),
    ),
    (
        "sync_price_disagreement",
        (
            (1, "async_settle_handler._handle"),
            (2, "async_settle_handler._handle"),
        ),
    ),
    (
        "async",
        (
            (0, "async_settle_handler.enqueue_failure"),
        ),
    ),
)

_INTERLEAVE_INSERTIONS: tuple[InterleaveInsertionKind, ...] = ("matching", "competing", "competing_equal_cost")

_INTERLEAVE_INSERTION_LABELS: dict[InterleaveInsertionKind, str] = {
    "matching": "Matching 75-microdollar",
    "competing": "Competing 125-microdollar",
    "competing_equal_cost": "Competing equal-cost 75-microdollar (reasoning_tokens=1)",
}

LOOKUP_INTERLEAVING_SPECS: tuple[LookupInterleavingSpec, ...] = tuple(
    LookupInterleavingSpec(
        fault_id=f"lookup_interleave_{req_kind}_after_{after_miss}_{ins_kind}",
        request_kind=req_kind,
        after_miss=after_miss,
        insertion=ins_kind,
        handler_site=site,
        precondition=(
            f"{_INTERLEAVE_INSERTION_LABELS[ins_kind]} "
            f"signed outbox intent committed via real enqueue "
            + (
                f"immediately after miss {after_miss} on SpannerSettleOutbox.get"
                if after_miss > 0
                else "immediately before enqueue (after 0 lookups)"
            )
            + f" during {req_kind} settle."
        ),
    )
    for req_kind, points in _LOOKUP_INTERLEAVING_POINTS
    for after_miss, site in points
    for ins_kind in _INTERLEAVE_INSERTIONS
)

LOOKUP_INTERLEAVING_BY_ID: dict[str, LookupInterleavingSpec] = {
    spec.fault_id: spec for spec in LOOKUP_INTERLEAVING_SPECS
}


INVALID_HEALTH_REFRESH_SPECS: tuple[tuple[str, str, str], ...] = (
    ("outbox_admission_health_refresh_invalid_non_dict", "async_settle.valid_health_record", "non-dict health payload"),
    ("outbox_admission_health_refresh_invalid_dict_subclass", "async_settle.valid_health_record", "dict subclass health payload"),
    ("outbox_admission_health_refresh_invalid_missing_key", "async_settle.valid_health_record", "missing required health key"),
    ("outbox_admission_health_refresh_invalid_extra_key", "async_settle.valid_health_record", "unexpected extra health key"),
    ("outbox_admission_health_refresh_invalid_bad_version", "async_settle.valid_health_record", "v != 1"),
    ("outbox_admission_health_refresh_invalid_bad_version_bool", "async_settle.valid_health_record", "bool v"),
    ("outbox_admission_health_refresh_invalid_bad_authority", "async_settle.valid_health_record", "authority != local"),
    ("outbox_admission_health_refresh_invalid_bad_authority_int", "async_settle.valid_health_record", "non-str authority"),
    ("outbox_admission_health_refresh_invalid_bad_complete_bool", "async_settle.valid_health_record", "non-bool complete"),
    ("outbox_admission_health_refresh_invalid_bad_int_bool", "async_settle.valid_health_record", "bool int health field"),
    ("outbox_admission_health_refresh_invalid_bad_int_negative", "async_settle.valid_health_record", "negative int health field"),
    ("outbox_admission_health_refresh_invalid_bad_num_bool", "async_settle.valid_health_record", "bool numeric health field"),
    ("outbox_admission_health_refresh_invalid_bad_num_nan", "async_settle.valid_health_record", "non-finite numeric health field"),
    ("outbox_admission_health_refresh_invalid_bad_num_negative", "async_settle.valid_health_record", "negative numeric health field"),
    ("outbox_admission_health_refresh_invalid_heartbeat_before_observed", "async_settle.valid_health_record", "worker_heartbeat before observed_at"),
    ("outbox_admission_health_refresh_invalid_p50_above_p95", "async_settle.valid_health_record", "p50 above p95"),
    ("outbox_admission_health_refresh_invalid_p95_above_oldest", "async_settle.valid_health_record", "p95 above oldest_unresolved"),
    ("outbox_admission_health_refresh_invalid_dead_above_backlog", "async_settle.valid_health_record", "dead_count above backlog_count"),
    ("outbox_admission_health_refresh_invalid_backlog_ne_sample", "async_settle.valid_health_record", "backlog_count != sample_count"),
    ("outbox_admission_health_refresh_invalid_zero_backlog_nonzero_age", "async_settle.valid_health_record", "zero backlog with nonzero ages"),
    ("outbox_admission_health_refresh_invalid_oversize_json", "async_settle.valid_health_record", "serialized JSON over 4096 bytes"),
    ("outbox_admission_health_refresh_invalid_oversize_json_digits", "async_settle.valid_health_record", "integer over json digit limit"),
    ("outbox_admission_health_refresh_invalid_future_heartbeat", "async_settle.observe_health", "worker_heartbeat after wall clock"),
    ("outbox_admission_health_refresh_invalid_stale_observed_at_5s", "async_settle.observe_health", "observed_at at exact 5s staleness"),
)

REPLAY_STORAGE_FAULTS: tuple[ReplayStorageFault, ...] = (
    ReplayStorageFault("outbox_reservation_unreadable", "async_settle_handler._handle", "ReservationNotOpen when typed_billing_store() is None or row.reservation_id is None."),
    ReplayStorageFault("outbox_reservation_inconsistent_unsettled", "async_settle_handler._handle", "ReservationNotOpen where subsequent read_typed_reservation still reports settled=False."),
    ReplayStorageFault(
        "outbox_reservation_not_open_duplicate_race",
        "async_settle_handler._handle",
        "enqueue() raises ReservationNotOpen after a concurrent matching outbox row is already present while typed_billing_store() returns None, resolving as 202 duplicate without consulting typed_billing_store().",
    ),
    ReplayStorageFault(
        "outbox_reservation_not_open_worker_settled",
        "async_settle_handler._handle",
        "Real outbox enqueue commits, drain worker completes settlement via _claim_one/apply_frozen_settle/_resolve_row, and enqueue() raises ReservationNotOpen before readback, resolving as 200 settled.",
    ),
    ReplayStorageFault("outbox_already_exists_duplicate_race", "async_settle_handler.enqueue_failure", "Concurrent outbox INSERT race raising AlreadyExists whose follow-up outbox read returns a matching row."),
    ReplayStorageFault("outbox_already_exists_conflict_race", "async_settle_handler.enqueue_failure", "Concurrent outbox INSERT race raising AlreadyExists whose follow-up outbox read returns a conflicting row."),
    ReplayStorageFault("outbox_already_exists_unresolved", "async_settle_handler._handle", "Concurrent outbox INSERT race raising AlreadyExists whose follow-up outbox read returns None."),
    ReplayStorageFault("outbox_enqueue_uncertain_commit", "async_settle_handler._handle", "Uncertain commit RPC failure during outbox enqueue that stays unconfirmed after retry."),
    ReplayStorageFault(
        "outbox_enqueue_uncertain_commit_retry_succeeds",
        "async_settle_handler._handle",
        "First outbox enqueue raises before writing while handoff budget remains; second attempt commits via real enqueue and resolves as 202 duplicate.",
    ),
    ReplayStorageFault(
        "outbox_enqueue_uncertain_commit_lost_reply",
        "async_settle_handler._handle",
        "Real outbox enqueue commits the pending row and then loses its reply while handoff budget remains; readback resolves as 202 duplicate.",
    ),
    ReplayStorageFault(
        "outbox_enqueue_uncertain_commit_worker_settled",
        "async_settle_handler._handle",
        "Real outbox enqueue commits, drain worker completes settlement via _claim_one/apply_frozen_settle/_resolve_row, and reply is lost before uncertain-commit readback, resolving as 200 settled.",
    ),
    ReplayStorageFault(
        "outbox_enqueue_commit_elapsed_499ms",
        "async_settle_handler._handle",
        "Real outbox enqueue commits and pinned budget clock advances to 0.499 seconds elapsed (< 0.5 s deadline), answering 202 accepted.",
    ),
    ReplayStorageFault(
        "outbox_enqueue_commit_elapsed_500ms",
        "async_settle_handler._handle",
        "Real outbox enqueue commits and pinned budget clock advances to 0.500 seconds elapsed (at 0.5 s deadline), answering 503 with durable pending intent.",
    ),
    ReplayStorageFault(
        "outbox_enqueue_commit_elapsed_501ms",
        "async_settle_handler._handle",
        "Real outbox enqueue commits and pinned budget clock advances to 0.501 seconds elapsed (> 0.5 s deadline), answering 503 with durable pending intent.",
    ),
    ReplayStorageFault(
        "outbox_enqueue_uncertain_commit_deadline_competing_conflict",
        "async_settle_handler._handle",
        "Competing 125-microdollar outbox intent commits, handoff clock reaches 0.500 seconds (at 0.5 s deadline), and uncertain enqueue outcome reconciles as 409 preserving the competing intent.",
    ),
    ReplayStorageFault(
        "outbox_enqueue_uncertain_commit_deadline_during_auth_read",
        "async_settle_handler._handle",
        "Matching 75-microdollar outbox intent commits and loses its reply at 0.499 seconds, then deadline reaches 0.500 seconds inside settlement() authorization read, answering 503 with Retry-After while keeping the pending intent.",
    ),
    ReplayStorageFault("finish_attach_missing_refill_failed", "async_settle_handler.finish", "Synchronous finish() cannot durably attach missing auto-refill metadata to an existing intent row."),
    ReplayStorageFault(
        "finish_attach_missing_refill_concurrent_race",
        "async_settle_handler.finish",
        "Concurrent real attach_auto_refill commits immediately before finish() attaches missing auto-refill work on internal surface so its conditional update affects 0 rows and get_auto_refill() confirms attachment.",
    ),
    ReplayStorageFault("finish_done_row_unreadable", "async_settle_handler.finish", "Synchronous finish() observes a done outbox row whose resolved response is not HTTP 200."),
    ReplayStorageFault(
        "finish_post_apply_conflicting_readback",
        "async_settle_handler.finish",
        "Competing 125-microdollar outbox intent inserted immediately before apply_frozen_settle during direct synchronous 75-microdollar fallback.",
    ),
    ReplayStorageFault(
        "finish_pre_apply_legacy_async_version_readback",
        "async_settle_handler.finish",
        "Matching 75-microdollar outbox intent with async_version=None committed immediately after miss 2 (before finish lookup) during synchronous settle.",
    ),
    ReplayStorageFault(
        "lookup_interleave_sync_after_1_abandoned",
        "async_settle_handler._handle",
        "Matching 75-microdollar outbox intent marked release_approved committed immediately after miss 1 during synchronous settle, answering 200 failed without calling finish.",
    ),
    ReplayStorageFault(
        "lookup_interleave_sync_pending_to_done_between_reads",
        "async_settle_handler.finish",
        "Pending 75-microdollar outbox row becomes done via real drain worker settlement after initial synchronous lookup hit and before finish() readback, answering 200 settled without re-applying.",
    ),
    ReplayStorageFault(
        "lookup_interleave_sync_pending_to_done_after_pre_apply_readback",
        "async_settle_handler.finish",
        "Pending 75-microdollar outbox row becomes done via real drain worker settlement after finish() pre-apply readback so post-apply readback observes done with cleared settle_body and matching payload_hash, answering 200 settled.",
    ),
    ReplayStorageFault(
        "lookup_interleave_sync_pending_to_done_after_pre_apply_readback_repair_failed",
        "settle_outbox_apply._apply_typed",
        "Pending 75-microdollar outbox row becomes done via real drain worker settlement after finish() pre-apply readback and SpannerGenerations._repair_durable_delivery returns False so apply returns ACTIVITY_PENDING while worker booked and HTTP answers 200 settled.",
    ),
    ReplayStorageFault(
        "lookup_interleave_sync_refund_worker_apply_claimed",
        "settle_outbox_worker._apply_claimed",
        "Pending refund outbox row claimed and completed by real settle_outbox_worker._apply_claimed after the second lookup hit during synchronous retry records booked_by='worker' and HTTP 200 refunded.",
    ),
    ReplayStorageFault(
        "lookup_interleave_sync_after_3_matching_late_claim",
        "async_settle_handler.finish",
        "Matching 75-microdollar outbox intent committed and claimed by drain immediately after miss 3 during synchronous settle stays worker-owned and pending with its repair body.",
    ),
    ReplayStorageFault(
        "lookup_interleave_sync_after_3_competing_equal_cost_worker_settled",
        "settle_outbox_apply._apply_typed",
        "Competing equal-cost 75-microdollar (reasoning_tokens=1) outbox intent committed and completed by drain worker immediately after miss 3 during synchronous settle keeps the winner's generation and returns 409.",
    ),
    ReplayStorageFault(
        "lookup_interleave_sync_after_3_matching_worker_settled",
        "settle_outbox_apply._apply_typed",
        "Matching 75-microdollar outbox intent committed and completed by drain worker immediately after miss 3 during synchronous settle compares payload_hash rather than updated_at and notes both refill follow-ups.",
    ),
    *(
        ReplayStorageFault(spec.fault_id, spec.handler_site, spec.precondition)
        for spec in LOOKUP_INTERLEAVING_SPECS
    ),
    ReplayStorageFault("finish_apply_unconfirmed_or_front_door_failed", "async_settle_handler.finish", "Synchronous finish() does not observe HTTP 200 after apply_frozen_settle or front door failure."),
    ReplayStorageFault(
        "finish_pending_row_missing_reservation_marks_dead",
        "settle_outbox_apply._apply_typed",
        "Pending 75-microdollar outbox row whose reservation is missing fails synchronous finish() with 503 finish_unconfirmed and marks the outbox row dead with reservation_missing.",
    ),
    ReplayStorageFault(
        "finish_get_authorization_unavailable",
        "settle_outbox_apply.apply_frozen_settle",
        "Pending 75-microdollar outbox intent retried synchronously when SpannerStore.get_gateway_authorization raises StoreUnavailable parks the row pending with last_error='typed store unavailable' and returns 503.",
    ),
    ReplayStorageFault(
        "finish_pending_row_missing_authorization_marks_dead",
        "settle_outbox_apply.apply_frozen_settle",
        "Pending 75-microdollar outbox row whose authorization is missing fails synchronous finish() with 503 finish_unconfirmed and marks the row dead with reservation_missing.",
    ),
    ReplayStorageFault(
        "finish_pending_row_damaged_settle_body_marks_dead",
        "settle_outbox_drain._resolve_row",
        "Pending 75-microdollar outbox row whose serialized settle_body lacks authorization_id (key, origin, async_version, and payload_hash intact) fails synchronous retry with 503 finish_unconfirmed and marks the row dead with invalid_row.",
    ),
    ReplayStorageFault(
        "finish_typed_billing_store_none",
        "settle_outbox_apply._apply_typed",
        "Pending 75-microdollar outbox intent retried synchronously when settle_outbox_apply.typed_billing_store returns None parks the row pending with last_error='typed store unavailable' and returns 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_pending_row_credit_release_shortfall_errors",
        "settle_outbox_apply._apply_typed",
        "Pending 75-microdollar outbox intent retried synchronously with the reservation hold kept and the credit balance shard reserved set to zero triggers a real SettleOutcome.ERROR rollback, keeping the open authorization, pending row, retained repair body, attempts=1, last_error='apply_frozen_settle error', +1s next_attempt_at, and 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_pending_row_credit_release_shortfall_exhausts_retries",
        "settle_outbox_drain._resolve_row",
        "Same credit release shortfall after seven synchronous setup retries at each stored backoff next_attempt_at (1, 2, 4, 8, 16, 32, and 64 seconds; total +127s); the counted eighth attempt marks the row dead at attempts=8 with next_attempt_at=None, retained repair body, nothing booked, and 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_credit_overrun_marks_debt",
        "settle_outbox_apply._apply_typed",
        "Synchronous 75-microdollar settle against a 74-microdollar hold with the single credit shard total_credits set to 74 commits usage of 75, leaves total_credits=74, marks in_debt=True via negative-headroom cover_or_mark, and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_credit_overrun_debt_read_unavailable",
        "settle_outbox_apply._apply_typed",
        "Synchronous 75-microdollar settle against a 74-microdollar hold with total_credits set to 74 when storage_gcp_credit_debt.read_credit_rows raises StoreUnavailable rolls back with nothing booked (reserved=74, usage=0, in_debt=False) and answers 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_credit_overrun_two_shard_covers_from_donor",
        "settle_outbox_apply._apply_typed",
        "Synchronous 75-microdollar settle against a 74-microdollar hold on shard 0 of a two-shard workspace seeded with 148 credits (74 and 74) via credit_balance_seed_rows transfers 1 microdollar from donor shard 1 (73 credits) to shard 0 (75 credits, usage 75, reserved 0), conserves total credits at 148, leaves both shards unmarked, and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_credit_overrun_three_shard_unequal_holds",
        "settle_outbox_apply._apply_typed",
        "Synchronous 75-microdollar settle against a three-shard workspace seeded with 222 credits (74 each on shards 0, 1, 2) and a three-shard key, authorized with credit hold 74 on shard 1 and key estimate 75 on shard 2: releases both unequal holds on their selected shards, covers the 1-microdollar overrun from lowest donor shard 0 (73 credits) to shard 1 (75 credits, usage 75) leaving shard 2 untouched at 74, books key_usage=75 on key shard 2, and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_credit_overrun_three_shard_exact_zero_sum",
        "settle_outbox_apply._apply_typed",
        "Three-shard workspace drained by real authorizations/settles to headroom [0, 74, 1] with an include_byok_in_limit=False key: synchronous 75-microdollar settle against a 74-microdollar hold on shard 1 reaches exact zero sum [0, -1, 1], skips zero-headroom shard 0, covers 1 from shard 2 leaving [0, 0, 0] unmarked, and books 75 to key usage and windows.",
    ),
    ReplayStorageFault(
        "finish_credit_refund_multi_shard_partial_repay",
        "settle_outbox_apply._apply_typed",
        "Three-shard workspace driven by real overruns to headroom [2, -10, -80] (in_debt=True) with a 75-microdollar hold on shard 2: synchronous refund frees 75, skips positive shard 0, repays 10 on shard 1 and 65 on shard 2 leaving [2, 0, -15] still marked in_debt=True.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_multi_shard_stays_in_debt",
        "settle_outbox_apply._apply_typed",
        "Three-shard workspace driven by real overruns to headroom [-50, 0, 0] (in_debt=True) with a 100-microdollar hold on shard 2: synchronous 75-microdollar settle frees 25 (distinct from hold 100), repays shard 0 to -25 leaving [-25, 0, 0] still marked in_debt=True.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_multi_shard_exact_repay_payment_read_unavailable",
        "settle_outbox_apply._apply_typed",
        "Same three-shard setup with final prior settlement 135 leaving headroom [-25, 0, 0] (in_debt=True) and unrecovered-payment SELECT unavailable: synchronous 75-microdollar settle against a 100-microdollar hold frees 25, repays shard 0 to exact [0, 0, 0] unmarked with left=0, skips the payment SELECT, and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_payment_claim_after_dispute_won_restore",
        "settle_outbox_apply._apply_typed",
        "Single-shard workspace funded by two payments (76 and 10), holding 76, where a 10-microdollar dispute debits the idle 10, a 5-microdollar refund leaves an unrecovered claim, and winning the dispute restores 10 via take_inflow(absorb=None): synchronous 75-microdollar settle frees 1 with headroom 11 and absorbs only 1 (leaving 4 unrecovered).",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_multi_shard_exits_debt_and_absorbs_claims",
        "settle_outbox_apply._apply_typed",
        "Three-shard workspace funded by three real payments, driven to headroom [-10, 0, -4] (in_debt=True) with a 100-microdollar hold on shard 2 and two adverse refund claims (3 and 5): synchronous 75-microdollar settle frees 25, repays 14 (left 11), absorbs 8 across both claims oldest-first, leaves surplus 3 on landing shard 2, clears in_debt and principal_recovery.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_multi_shard_exits_debt_partial_claims",
        "settle_outbox_apply._apply_typed",
        "Three-shard workspace funded by three real payments, driven to headroom [-3, 0, 0] (in_debt=True) with a 100-microdollar hold on shard 2 and three adverse refund claims (5, 20, 7): synchronous 75-microdollar settle frees 25, repays 3 (left 22), absorbs all 22 across claims 1 (5) and 2 (17, partial) leaving claim 3 untouched at 7, clears in_debt while keeping principal_recovery.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_clears_debt",
        "settle_outbox_apply._apply_typed",
        "Synchronous 75-microdollar settle against a 76-microdollar hold with the single credit shard at total_credits=76, total_usage=1, reserved=76, and in_debt=True releases the unused 1 microdollar via take_inflow, restoring zero headroom with total_usage=76, reserved=0, in_debt=False, updated_at stamped, and answering 200 settled.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_payment_claim_recovery",
        "settle_outbox_apply._apply_typed",
        "Workspace credited with 76 microdollars via credit_workspace_typed_direct, fully reserved by a 76-microdollar hold, and marked paused (principal_recovery, pause_epoch=1) by a 1-microdollar adverse refund via record_adverse_trust_event: synchronous 75-microdollar settle absorbs the unused 1 microdollar into the payment claim (recovered=1, unrecovered=0, total_credits=75, total_usage=75), clears billing_pause_causes to [] at pause_epoch=2, clears workspace billing_paused to False, and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_payment_claim_partial_recovery",
        "settle_outbox_apply._apply_typed",
        "Same payment-claim recovery setup with a 2-microdollar adverse refund: synchronous 75-microdollar settle absorbs the unused 1 microdollar (recovered=1, unrecovered=1, debit_status=partial), keeps principal_recovery at pause_epoch=1 with workspace billing_paused=True, and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_payment_claim_recovery_keeps_abuse_pause",
        "settle_outbox_apply._apply_typed",
        "Same payment-claim recovery setup with a 1-microdollar adverse refund followed by record_workspace_abuse_and_demote: synchronous 75-microdollar settle recovers 1 microdollar, drops principal_recovery while preserving replicated abuse pause at pause_epoch=3 with workspace billing_paused=True, and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_payment_claim_recovery_abuse_during_lookup",
        "settle_outbox_apply._apply_typed",
        "Same payment-claim recovery setup with a 1-microdollar adverse refund where an unrelated record_workspace_abuse_and_demote runs after the first synchronous outbox lookup miss: the unowned demotion commit updates the input state to [abuse, principal_recovery] at epoch 2, then synchronous 75-microdollar settle recovers 1 microdollar, preserves abuse pause at pause_epoch=3 with workspace billing_paused=True, and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_credit_independent_checkout_topup_during_lookup",
        "settle_outbox_apply._apply_typed",
        "Ordinary synchronous 100/50 settle with a 75-microdollar reservation and initial credit balance 150 where an independent credit_workspace_typed_direct checkout top-up of 10 runs after the first synchronous outbox lookup miss: the unowned commit advances balance to 160 and adds its payment claim before settlement, so synchronous settle conserves across its owned commit and answers 200 at charge 75.",
    ),
    ReplayStorageFault(
        "finish_credit_independent_operator_grant_during_lookup",
        "settle_outbox_apply._apply_typed",
        "Ordinary synchronous 100/50 settle with a 75-microdollar reservation and initial credit balance 150 where an independent credit_workspace_typed_direct operator grant of 10 runs after the first synchronous outbox lookup miss: the unowned commit advances balance to 160 with no payment claim before settlement, so synchronous settle conserves across its owned commit and answers 200 at charge 75.",
    ),
    ReplayStorageFault(
        "finish_credit_independent_other_auth_refund_during_lookup",
        "settle_outbox_apply._apply_typed",
        "Ordinary synchronous 100/50 settle with a 75-microdollar reservation and initial credit balance 150 alongside a second open 10-microdollar authorization on the same workspace and key: an independent worker refund of the second authorization at 0 runs after the first synchronous outbox lookup miss, then the target settles at 75 with final reserved 0, one count call, and HTTP 200.",
    ),
    ReplayStorageFault(
        "finish_credit_independent_other_auth_paid_settle_during_lookup",
        "settle_outbox_apply._apply_typed",
        "Ordinary synchronous 100/50 settle with a 75-microdollar reservation and initial credit balance 150 alongside a second open 10-microdollar authorization on the same workspace and key: an independent worker calls apply_frozen_settle on the second authorization at 10 during the first synchronous lookup miss, then the target settles at 75 with final usage 85, final reserved 0, HTTP 200, and the second authorization's generation and analytics stored under independent_records.",
    ),
    ReplayStorageFault(
        "finish_credit_independent_other_auth_paid_settle_after_async_enqueue",
        "settle_outbox_apply._apply_typed",
        "Asynchronous outbox 100/50 settle with a 75-microdollar reservation and initial credit balance 150 alongside a second open 10-microdollar authorization on the same workspace and key: after the target enqueues, an independent worker calls apply_frozen_settle on the second authorization at 10; the target answers HTTP 202 with booked_by none, no target generation or analytics, reserved 75, usage 10, and the second authorization's rows stored under independent_records.",
    ),
    ReplayStorageFault(
        "finish_credit_independent_other_auth_app_markup_zero_during_lookup",
        "settle_outbox_apply._apply_typed",
        "Ordinary synchronous 100/50 settle with a 75-microdollar reservation and initial credit balance 5000000 alongside a second open 1000000-microdollar app authorization at 0 basis points markup on the same workspace and key: its older-wire outbox intent is drained at 800000 during the first synchronous lookup miss with no payout writes, then the target settles at 75 with final usage 800075 and HTTP 200.",
    ),
    ReplayStorageFault(
        "finish_credit_independent_other_auth_app_markup_500bps_during_lookup",
        "settle_outbox_apply._apply_typed",
        "Ordinary synchronous 100/50 settle with a 75-microdollar reservation and initial credit balance 5000000 alongside a second open 1000000-microdollar app authorization at 500 basis points markup on the same workspace and key: its older-wire outbox intent is drained at 800000 during the first synchronous lookup miss, crediting the app owner 26666 via tr_credit_movement and tr_earnings_balance, then the target settles at 75 with final usage 800075 and HTTP 200.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_payment_claim_recovery_keeps_doc_pause",
        "settle_outbox_apply._apply_typed",
        "Same payment-claim recovery setup with a 1-microdollar adverse refund followed by update_workspace(billing_paused=True): synchronous 75-microdollar settle recovers 1 microdollar, clears replicated shard causes to [] at pause_epoch=2 while preserving document-only migration pause with workspace billing_paused=True, and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_credit_under_hold_payment_claim_recovery_prior_clock_ahead",
        "settle_outbox_apply._apply_typed",
        "Same payment-claim recovery setup with record_adverse_trust_event stamped two seconds ahead of release_credit's clock (NOW + 2 vs NOW): synchronous 75-microdollar settle recovers 1 microdollar, stamps both credit and workspace updated_at to NOW, and passes without cross-operation monotonicity.",
    ),
    ReplayStorageFault(
        "finish_sync_decide_zero_credit_hold_positive_charge",
        "settle_outbox_apply._apply_typed",
        "Prepaid decide authorization on decisionmodelsio/s1-fast with prompt_price=20045 and completion_price=0, estimated_input_tokens=0 and max_output_tokens=1 (zero credit and key holds via explicit allow_zero_estimate=True): signed synchronous settle of 100 input and 0 output tokens answers 200 with charge 2, actual_micro=2, key_usage=2, and credit_total_usage=2 (Credits usage is booked although the credit hold was zero).",
    ),
    ReplayStorageFault(
        "finish_ordinary_reaper_snapshot_during_lookup",
        "settle_outbox_drain.drain_settle_outbox",
        "Non-leased streamed Stage D authorization expiring at NOW + 60 with a 100/40 heartbeat (70) and empty outbox: signed synchronous 100/50 settle at NOW + 61 triggers drain_settle_outbox(reap_snapshot_booking_enabled=True) after the first outbox lookup miss, recording a worker booking of 70 with reaped_snapshot, heartbeat generation, drain-clock terminal_at, and 200.",
    ),
    ReplayStorageFault(
        "finish_ordinary_reaper_unheartbeated_during_lookup",
        "settle_outbox_drain.drain_settle_outbox",
        "Non-leased streamed Stage D authorization expiring at NOW + 60 with no heartbeat and empty outbox: signed synchronous 100/50 settle at NOW + 61 triggers drain_settle_outbox(reap_snapshot_booking_enabled=True) after the first outbox lookup miss, recording a worker booking of 0 with refunded outcome, drain-clock terminal_at, no generation, and 200.",
    ),
    ReplayStorageFault(
        "finish_ordinary_reaper_unheartbeated_leased_during_lookup",
        "settle_outbox_drain.drain_settle_outbox",
        "Overlap-authorized leased streamed Stage D authorization expiring at NOW + 60 with no heartbeat and empty outbox: signed synchronous 100/50 settle at NOW + 61 triggers drain_settle_outbox(reap_snapshot_booking_enabled=True) after the first outbox lookup miss with no front door: the reaper renews the row and leaves it to its lease, and the settle, with none to ask either, answers 503 with the row open and nothing charged.",
    ),
    ReplayStorageFault(
        "finish_ordinary_reaper_unheartbeated_leased_credit_release_unavailable",
        "settle_outbox_drain.drain_settle_outbox",
        "Same overlap-authorized unheartbeated leased reap with the release_credit RETURNING credit update unavailable: the reaper releases nothing for a leased row, so the update is never tried, and the settle answers 503 with the row open and nothing charged.",
    ),
    ReplayStorageFault(
        "finish_ordinary_reaper_started_before_request",
        "settle_outbox_drain.drain_settle_outbox",
        "Non-leased streamed Stage D authorization expiring at NOW + 60 with a 100/40 heartbeat (70) and empty outbox: reap time sampled at NOW + 61 before the synchronous settle starts at NOW + 62 runs reap_expired_reservations_result after the first outbox miss, recording a worker booking of 70 with terminal_at matching the pass clock NOW + 61.",
    ),
    ReplayStorageFault(
        "finish_ordinary_reaper_retry_reuses_generation",
        "settle_outbox_drain.drain_settle_outbox",
        "Non-leased streamed Stage D authorization reaped at NOW + 61 in setup (creating generation with terminal_at at NOW + 61): synchronous settle retry at NOW + 62 returns 200 duplicate at charge 70 with booked_by=preexisting and preserves authorization, reservation, and generation terminal_at at NOW + 61.",
    ),
    ReplayStorageFault(
        "finish_ordinary_reaper_snapshot_cache_and_reasoning",
        "settle_outbox_drain.drain_settle_outbox",
        "Non-leased streamed Stage D authorization expiring at NOW + 60 with a heartbeat carrying cache_read_input_tokens=10 and reasoning_tokens=5: reaper snapshot booking during lookup records both nonzero token counts on the persisted generation.",
    ),
    ReplayStorageFault(
        "finish_ordinary_reaper_snapshot_fallback_model_cache_convention",
        "settle_outbox_drain.drain_settle_outbox",
        "Two-candidate non-leased streamed Stage D authorization (primary a-lab/billing-v1 includes_cache, fallback anthropic/billing-v1@amazon-bedrock/prepaid excludes_cache) with both prices frozen and an eligible ticket from snapshot_projection: first heartbeat selects the fallback with 100 input, 40 output, and 10 cache_read_input_tokens, so reaper snapshot booking at NOW + 61 records model anthropic/billing-v1 and prompt count 100 on generation, authorization, and activity at charge 70: a heartbeat's input holds its cached tokens whatever the endpoint's convention.",
    ),
    ReplayStorageFault(
        "finish_ordinary_reaper_heartbeated_leased_skips_reap",
        "settle_outbox_drain.drain_settle_outbox",
        "Overlap-authorized leased streamed Stage D authorization with a heartbeat: ordinary reaper during lookup miss returns LEASED without refunding, and the synchronous request completes at charge 75 via the front door.",
    ),
    ReplayStorageFault(
        "finish_ordinary_reaper_outbox_guarded_after_stale_scan",
        "settle_outbox_drain.drain_settle_outbox",
        "Non-leased streamed Stage D authorization expiring at NOW + 60 with a heartbeat: a pending settle outbox row is inserted between the reaper's advisory snapshot scan and _finalize_reaped_reservation_atomic, so the reaper returns OUTBOX_GUARDED and the synchronous request settles at charge 75.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_preserves_gateway_request_id",
        "settle_outbox_apply._apply_typed",
        "Ordinary typed chat authorization seeded with valid gateway_request_id rlog_ followed by 32 ones: signed synchronous 100-input, 50-output settle omitting gateway_request_id answers 200 at charge 75 and preserves gateway_request_id on both the typed authorization column and JSON payload.",
    ),
    ReplayStorageFault(
        "finish_sync_refund_sequential_with_pending_settle_sibling",
        "settle_outbox_apply._apply_typed",
        "Pending settle outbox row present with no refund row: fresh synchronous refund runs the sequential retention path (fold_tail=False, intent_kind=refund), detects the pending settle sibling, and keeps shared authorization and reservation terminal_at null.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_overrun_with_pending_refund_sibling",
        "settle_outbox_apply._apply_typed",
        "Pending refund outbox row present with a 74-microdollar hold and no settle row: fresh synchronous 75-microdollar settle overrun runs the sequential retention path (fold_tail=False, intent_kind=settle), detects the pending refund sibling, and keeps shared authorization and reservation terminal_at null.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_overrun_with_pending_refund_sibling_debt_read_unavailable",
        "settle_outbox_apply._apply_typed",
        "Same 74-to-75 overrun with pending refund sibling and ample remaining balance when the all-credit-shards SELECT is unavailable: headroom stays positive so cover_or_mark is skipped, answering 200 at charge 75.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_overrun_exact_zero_headroom_debt_read_unavailable",
        "settle_outbox_apply._apply_typed",
        "Synchronous 74-to-75 settle overrun on an unmarked workspace with initial credits 75 (exact-zero remaining headroom) when the all-credit-shards SELECT is unavailable: headroom is 0 so cover_or_mark is skipped, answering 200 at charge 75.",
    ),
    ReplayStorageFault(
        "finish_credit_overrun_already_marked_debt_read_unavailable",
        "settle_outbox_apply._apply_typed",
        "Synchronous 74-to-75 settle overrun with initial credits 174 after a prior typed settlement (hold 100, actual 101) leaves the workspace already marked in_debt=True (total_usage 101, reserved 74) when the all-credit-shards SELECT is unavailable: cover_or_mark is skipped because marked is True, answering 200 at charge 75.",
    ),
    ReplayStorageFault(
        "finish_credit_refund_unmarked_debt_read_and_debit_unavailable",
        "settle_outbox_apply._apply_typed",
        "Ordinary synchronous refund releasing a 1-microdollar hold on an unmarked workspace (initial credits 100, no payment claims) when both the all-credit-shards SELECT and the principal recovery debit UPDATE are unavailable: take_inflow and the zero-amount debit are both skipped, answering 200 at charge 0.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_speculative_zero_key_hold_current_windows_sequential_unavailable",
        "settle_outbox_apply._apply_typed",
        "Uncapped skip_key_limit=True synchronous 75-microdollar settle (credit hold 75, zero key hold) after an earlier 1-microdollar typed settlement established current key windows, with the sequential release_credit RETURNING update unavailable: the speculative batch succeeds and advances key usage from 1 to 76, answering 200 at charge 75.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_speculative_under_hold_sequential_unavailable",
        "settle_outbox_apply._apply_typed",
        "Synchronous 75-microdollar settle against a 76-microdollar hold (hold_relation='under') with the sequential release_credit RETURNING update unavailable: fold_tail permits positive under-hold settlement (book_actual <= credit_reserved_micro), so the speculative batch succeeds and answers 200 at charge 75.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_speculative_zero_charge_sequential_unavailable",
        "settle_outbox_apply._apply_typed",
        "Successful zero-token synchronous settle (charge 0) against a 1-microdollar hold with the sequential release_credit RETURNING update unavailable: fold_tail permits zero-charge settlement (0 <= book_actual) on a 1-microdollar credit hold, so the speculative batch succeeds and answers 200 at charge 0.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_speculative_midnight_cross_sequential_unavailable",
        "settle_outbox_apply._apply_typed",
        "Synchronous 75-microdollar settle after prior-day key usage of 1 whose clock advances from 2026-10-05T23:59:59Z to 2026-10-06T00:00:00Z as the first batch_update returns, with the sequential release_credit RETURNING update unavailable: the daily window boundary check rolls back the speculative batch and sequential retry fails with 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_speculative_midnight_cross_retries_sequential",
        "settle_outbox_apply._apply_typed",
        "Synchronous 75-microdollar settle after prior-day key usage of 1 whose clock advances from 2026-10-05T23:59:59Z to 2026-10-06T00:00:00Z as the first batch_update returns without an outage: the daily window boundary check retries sequentially, answering 200 at charge 75 with key day_start 2026-10-06T00:00:00Z, day_usage 75, and total usage 76.",
    ),
    ReplayStorageFault(
        "finish_sync_refund_sequential_credit_release_unavailable",
        "settle_outbox_apply._apply_typed",
        "Synchronous refund releasing a 1-microdollar hold with the sequential release_credit RETURNING update unavailable: fold_tail requires success=True, so the refund stays on the sequential credit release path and fails with 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_sync_decide_zero_credit_hold_zero_charge_lock_unavailable",
        "settle_outbox_apply._apply_typed",
        "Synchronous decide-route zero-charge settle (0 prompt tokens, 1 completion token, charge 0) against a zero-credit-hold reservation when lock_credit_release_statement returns ServiceUnavailable: fold_tail requires credit_reserved_micro > 0, so the credit lock is skipped and the handler answers 200 at charge 0.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_speculative_fold_retention_second_batch_unavailable",
        "settle_outbox_apply._apply_typed",
        "Synchronous 75-microdollar settle with no pending outbox row when a second batch_update in the same transaction returns UNAVAILABLE: fold_retention folds done_retention_statements into the single speculative batch, answering 200 at charge 75 without a second batch.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_activity_outbox_disabled_leaves_retention_unarmed",
        "settle_outbox_apply._apply_typed",
        "Fresh synchronous 75-microdollar settle with no pending outbox row when operational_analytics_outbox is disabled: activity_durable is False so fence_retention and fold_retention stay False, answering 200 at charge 75 with authorization and reservation terminal_at unarmed.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback",
        "settle_outbox_apply._apply_typed",
        "Fresh synchronous 75-microdollar settle of an authorization written in request_record_write_mode='legacy' (present in tr_entities with no tr_gateway_authorization row) finalized by a typed-mode store: check_prefix retries sequentially on typed_zero and settles via the legacy entity fallback, answering 200 at charge 75.",
    ),
    ReplayStorageFault(
        "finish_pending_row_key_release_shortfall_errors",
        "settle_outbox_apply._apply_typed",
        "Accepted pending 75-microdollar settle intent whose tr_key_limit reserved counter was reduced to 0 below the 75-microdollar key hold: speculative key_release_zero falls back to sequential, where key_count != 1 raises a settle error, increments attempts to 1, and answers 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_leased_settle_missing_shard_falls_back_to_shard_zero",
        "settle_outbox_apply._apply_leased",
        "Paid leased settle whose warmed LeasedKeyUsageShardCache holds stale count 16 (selecting shard 6) after reshard_key_usage shrinks the key to 1 shard (removing shard 6 and keeping shard 0 with current windows): _release_key_or_skip_deleted falls back to shard 0 and books usage 75 once.",
    ),
    ReplayStorageFault(
        "finish_ordinary_settle_skip_key_limit_missing_shard",
        "settle_outbox_apply._apply_typed",
        "Uncapped skip_key_limit=True ordinary authorization using stale key_usage_shards=16 (selecting shard 6, key_reserved_micro=0) after reshard_key_usage shrinks the key to 1 shard on the prior day: synchronous 75-microdollar settle falls back to shard 0, books usage 75, and rolls shard 0's day_start to October 6.",
    ),
    ReplayStorageFault(
        "finish_ordinary_settle_skip_key_limit_missing_shard_payment_read_unavailable",
        "settle_outbox_apply._apply_typed",
        "Same skip_key_limit=True settle with credit hold and charge 75 (free=0) on deleted key shard 6 when the unrecovered-payment SELECT is unavailable: release_credit returns early on free=0 without reading payment claims, answering 200 at charge 75.",
    ),
    ReplayStorageFault(
        "finish_ordinary_refund_skip_key_limit_missing_shard",
        "settle_outbox_apply._apply_typed",
        "Uncapped skip_key_limit=True ordinary authorization using stale key_usage_shards=16 (selecting shard 6, key_reserved_micro=0) after reshard_key_usage shrinks the key to 1 shard on the prior day: synchronous zero-cost refund skips shard-0 fallback (actual_micro == 0) and leaves shard 0's prior-day day_start untouched.",
    ),
    ReplayStorageFault(
        "finish_ordinary_refund_skip_key_limit_missing_shard_exists_read_unavailable",
        "settle_outbox_apply._apply_typed",
        "Same skip_key_limit=True zero-hold refund on deleted key shard 6 when key_limit_exists SELECT is unavailable specifically for bound shard 6: the transaction rolls back with nothing booked and answers 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_worker_books_across_midnight_during_lookup",
        "settle_outbox_apply._apply_typed",
        "Signed 75-microdollar settle issued at NOW - 10, accepted at NOW - 4 with uninitialized key windows, retried synchronously at NOW - 2 (October 5 23:59:59Z) while a worker completes the outbox row at NOW - 1 (October 6 00:00:00Z): records worker booking of 75 with key_day_start 2026-10-06T00:00:00Z validated against the worker's clock.",
    ),
    ReplayStorageFault(
        "finish_sibling_retention_armed_by_earlier_clock_second_committer",
        "settle_outbox_drain._resolve_row",
        "Both paid settle (75) and zero refund accepted at NOW: on the synchronous refund retry at NOW + 60 (00:01:01Z), a worker completes settle first at NOW + 61 (00:01:02Z) while refund stays pending (leaving shared retention null), then the request completes refund second at 00:01:01Z arming shared authorization and reservation terminal_at to 00:01:01Z.",
    ),
    ReplayStorageFault(
        "finish_paid_settle_preserves_later_midnight_key_window",
        "settle_outbox_apply._apply_typed",
        "Signed synchronous 75-microdollar settle issued at NOW - 10 with a real preceding release_key initializing October 6 windows (day_start 2026-10-06T00:00:00Z, usage 1, day_usage 1): when settled two seconds earlier on October 5 (NOW - 2, day_floor 2026-10-05T00:00:00Z), the paid booking preserves day_start at 2026-10-06T00:00:00Z with day_usage=76, usage=76, reserved=0, and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_retry_first_completed_sibling_preserves_retention",
        "settle_outbox_drain._resolve_row",
        "From outbox_sync_refund_after_settle_winner: settle completes at NOW (00:00:01Z) while refund stays pending, refund completes synchronously at NOW + 60 (00:01:01Z) arming shared authorization and reservation terminal_at to 00:01:01Z, and retrying the original settle at NOW + 61 (00:01:02Z) preserves the armed shared terminal_at at 00:01:01Z and answers 200 with the existing 75-microdollar charged settlement.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_after_sync_refund_no_row_sibling_lookup_unavailable",
        "settle_outbox_apply._apply_typed",
        "Synchronous settle retry after a synchronous refund with no durable outbox row while SpannerSettleOutbox.get raises StoreUnavailable on refund lookups (and park and mark(done=False) raise StoreUnavailable) returns 200 refunded without performing a sibling refund lookup, park, or unsuccessful mark.",
    ),
    ReplayStorageFault(
        "finish_sync_settle_after_sync_settle_no_row_park_unavailable",
        "settle_outbox_apply._apply_typed",
        "Synchronous settle retry after a synchronous 75-microdollar settle with no durable outbox row while SpannerSettleOutbox.park raises StoreUnavailable returns 200 settled without calling park.",
    ),
    ReplayStorageFault(
        "finish_post_booking_mark_unavailable",
        "async_settle_handler.finish",
        "Pending 75-microdollar outbox intent retried synchronously raises StoreUnavailable in SpannerSettleOutbox.mark after booking commits, returning 503 with Retry-After while keeping the committed charge, pending row, and refill note.",
    ),
    ReplayStorageFault(
        "finish_post_booking_readback_unavailable",
        "async_settle_handler.finish",
        "Pending 75-microdollar outbox intent retried synchronously raises StoreUnavailable on post-apply SpannerSettleOutbox.get after booking commits, returning 503 with Retry-After while keeping the committed charge, pending row, and refill note.",
    ),
    ReplayStorageFault(
        "finish_post_booking_activity_pending",
        "settle_outbox_apply._apply_typed",
        "Pending 75-microdollar outbox intent retried synchronously on a store without an operational analytics outbox commits the 75-microdollar booking with activity_durable=False and returns ACTIVITY_PENDING, parking the row pending with booked_by='request', +60s next_attempt_at, and 200 settled.",
    ),
    ReplayStorageFault(
        "finish_post_booking_activity_repair_succeeds",
        "settle_outbox_apply._apply_typed",
        "Pending 75-microdollar outbox intent retried synchronously with activity_durable=False and post-commit activity repair succeeding marks the row done with booked_by='request', one activity event, and 200 settled.",
    ),
    ReplayStorageFault(
        "finish_read_typed_reservation_unavailable",
        "settle_outbox_apply._apply_typed",
        "Settled pending 75-microdollar outbox intent retried synchronously when SpannerStore.read_typed_reservation raises StoreUnavailable parks the row pending with last_error='typed store unavailable' and returns 200 settled.",
    ),
    ReplayStorageFault(
        "finish_zero_cost_settle_after_refund_activity_repair_unavailable",
        "settle_outbox_apply._apply_typed",
        "Zero-cost settle intent retried synchronously after a refund winner when activity repair raises StoreUnavailable parks the row pending with ACTIVITY_PENDING and returns 200 refunded.",
    ),
    ReplayStorageFault(
        "finish_zero_cost_settle_after_refund_sibling_lookup_unavailable",
        "settle_outbox_apply._apply_typed",
        "Zero-cost settle intent retried synchronously after a refund winner when SpannerSettleOutbox.get raises StoreUnavailable on refund lookups marks the row done and returns 200 refunded.",
    ),
    ReplayStorageFault(
        "finish_typed_finalize_lost_reply_sync",
        "async_settle_handler.finish",
        "Direct synchronous 100/50 settle whose tr_finalize transaction commits at 75 before run_in_transaction raises ServiceUnavailable: the recorder establishes the request booking from the committed transition and the handler answers 200 at charge 75 with one count call.",
    ),
    ReplayStorageFault(
        "finish_typed_finalize_lost_reply_pending",
        "async_settle_handler.finish",
        "Accepted pending 100/50 outbox intent retried synchronously whose tr_finalize transaction commits at 75 before run_in_transaction raises ServiceUnavailable: the intent parks pending with typed store unavailable, the recorder establishes the request booking from the committed transition, and the handler answers 200 at charge 75 with one count call.",
    ),
    ReplayStorageFault(
        "finish_typed_finalize_unavailable",
        "settle_outbox_apply._apply_typed",
        "Accepted 75-microdollar pending outbox intent retried synchronously raises StoreUnavailable in SpannerStore.typed_finalize_gateway, parking the row at attempts=0 with last_error='typed store unavailable', +60s next_attempt_at, preserved repair body, no booking, and 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_typed_finalize_unavailable_second_retry",
        "settle_outbox_drain._resolve_row",
        "Second synchronous retry of a pending 75-microdollar outbox row already parked with last_error='typed store unavailable' keeps plain 'typed store unavailable' rather than misparsing it as an activity repair timestamp.",
    ),
    ReplayStorageFault(
        "finish_activity_repair_at_6h_boundary",
        "settle_outbox_drain._resolve_row",
        "Accepted 75-microdollar outbox intent settled without resolution, parked by a synchronous retry when activity repair raises StoreUnavailable, and retried synchronously at exactly 6 hours (21600s) stays pending at attempts=0 with preserved activity repair timestamp and 200 settled.",
    ),
    ReplayStorageFault(
        "finish_activity_repair_past_6h_expired",
        "settle_outbox_drain._resolve_row",
        "Accepted 75-microdollar outbox intent settled without resolution, parked by a synchronous retry when activity repair raises StoreUnavailable, and retried synchronously 1 second past 6 hours (21601s) marks the row dead with activity_repair_expired, attempts=1, next_attempt_at=None, preserved repair body, and 200 settled.",
    ),
    ReplayStorageFault(
        "finish_activity_repair_typed_outage_preserves_since_to_expiry",
        "settle_outbox_drain._resolve_row",
        "Accepted 75-microdollar outbox intent settled without resolution, parked on activity repair StoreUnavailable, retried at 5h59m (21540s) when SpannerStore.read_typed_reservation raises StoreUnavailable, and retried at 6h+1s (21601s) preserves the original since timestamp and marks the row dead with activity_repair_expired.",
    ),
    ReplayStorageFault(
        "finish_activity_repair_succeeds_resolves_pending",
        "settle_outbox_apply._apply_typed",
        "Accepted 75-microdollar outbox intent settled without resolution and retried synchronously with activity repair succeeding marks the pending row done with cleared settle_body and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_activity_repair_future_since_clamped",
        "settle_outbox_drain._resolve_row",
        "Accepted 75-microdollar outbox intent parked with a future activity-repair since timestamp (+3600s) and retried synchronously at NOW clamps since to NOW and keeps the row pending at attempts=0.",
    ),
    ReplayStorageFault(
        "finish_leased_undecided_at_60s_parks",
        "settle_outbox_drain._leased_undecided_park_seconds",
        "Overlap-authorized leased async-v1 75-microdollar intent accepted into outbox and retried synchronously 60s later (strictly between floor and cap) when the front door answers failed parks at attempts=0 with last_error='fast path undecided', +60s next_attempt_at, and 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_leased_undecided_at_3h_boundary",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 75-microdollar intent accepted into outbox and retried synchronously with no front door client at exact 10800s undecided-age boundary parks at attempts=0 with last_error='fast path undecided', +300s next_attempt_at, and 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_leased_undecided_past_3h_errors",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 75-microdollar intent accepted into outbox and retried synchronously with no front door client 1 second past 10800s (10801s) stays pending at attempts=0 with last_error='fast path undecided for over three hours', +300s next_attempt_at, and 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_leased_settle_after_zero_settled_marks_done",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent retried synchronously after the leased authorization is already settled at 0 marks the outbox row done with cleared settle_body and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "finish_leased_refund_after_zero_settled_marks_done",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 pending refund intent retried synchronously after the leased authorization is already settled at 0 returns ALREADY_RELEASED_FREE, marks the outbox row done, and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "finish_leased_refund_won_finalizes",
        "settle_outbox_apply._apply_leased",
        "Initially open overlap-authorized leased async-v1 zero-token pending refund intent retried synchronously when the front door answers won/refund/0 runs real typed_finalize_leased_result without key usage work, marks the outbox row done, and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "finish_leased_refund_won_preserves_prior_day_windows",
        "settle_outbox_apply._apply_leased",
        "Same winning leased refund retry with the key row's daily, weekly, and monthly window starts initialized to the preceding day's floors (day_start 2026-10-05T00:00:00Z); leaves all window starts unchanged without rolling to current floors and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "finish_leased_settle_won_refund_parks",
        "fastpath_settle.forward_terminal",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent retried synchronously when the front door answers won/refund/0 records the refund that won with no generation and no zero-reap mark, marks the outbox row done, and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "finish_leased_refund_closed_settled_parks",
        "fastpath_settle.forward_terminal",
        "Overlap-authorized leased async-v1 zero-token pending refund intent retried synchronously when the front door reports a closed paid settled disposition at known cost 70 raises Undecided, leaving the authorization open with key_usage=0, no generation, outbox parked pending, and answering 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_leased_stream_closed_reaped_snapshot_finalizes",
        "fastpath_settle.forward_terminal",
        "Overlap-authorized streamed leased async-v1 75-microdollar settle with a 100/40 heartbeat (70) accepted async with no setup finalization; synchronous retry receives a closed reaped_snapshot disposition at known cost 70, finalizing reaped_snapshot with the 100/40 heartbeat generation, zero benchmark events, and answering 200.",
    ),
    ReplayStorageFault(
        "finish_leased_settle_closed_refund_finalizes",
        "settle_outbox_apply._apply_leased",
        "Initially open overlap-authorized leased async-v1 75-microdollar pending settle intent retried synchronously when the front door reports a closed prior refund at known cost 0 runs real typed_finalize_leased_result with success=False and no key usage work, marks the outbox row done, and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "finish_leased_frontdoor_failed_parks_pending_row",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent retried synchronously when the front door answers failed parks the outbox row pending at attempts=0 with last_error='fast path undecided', no booking, and 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_leased_frontdoor_recorded_parks_pending_row",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent retried synchronously when the front door answers recorded returns LeaseRecordedOutcome, parks the outbox row pending at attempts=0 with last_error='fast path undecided', no booking, and 503 lease_recorded.",
    ),
    ReplayStorageFault(
        "finish_leased_frontdoor_recorded_then_worker_refunded",
        "async_settle_handler.finish",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent retried synchronously when the front door answers recorded parks the outbox row pending at attempts=0 with last_error='fast path undecided', and a worker immediately finalizes a leased refund via typed_finalize_leased_result before handler.finish reads the answer: returns 200 refunded at charge 0 attributed to worker while leaving the parked outbox row pending.",
    ),
    ReplayStorageFault(
        "finish_leased_frontdoor_recorded_past_3h_errors",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent aged 10801 seconds (past the 3-hour leased-undecided limit) when the front door answers recorded returns ApplyOutcome.ERROR instead of LeaseRecordedOutcome, stays pending at attempts=0 with last_error='fast path undecided for over three hours', +300s next_attempt_at, and answers 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_leased_frontdoor_recorded_no_outbox_row",
        "async_settle_handler.finish",
        "Fresh synchronous overlap-authorized leased async-v1 75-microdollar settle with no prior outbox row when the front door answers recorded leaves the outbox empty (park returns false), logs no pending row, and answers 503 lease_recorded.",
    ),
    ReplayStorageFault(
        "finish_leased_typed_finalize_unavailable",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent retried synchronously when the front door answers won and SpannerStore.typed_finalize_leased_result raises StoreUnavailable parks the outbox row pending at attempts=0 with last_error='typed store unavailable', +60s next_attempt_at, no booking, and 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_leased_paid_settle_finalizes",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent retried synchronously when the front door answers won/settle/75 runs real typed_finalize_leased_result, marking the outbox row done with cleared settle_body, leased_charge=75, scope_reservation_charge=0, key_usage=75, two refill notes, and 200 settled.",
    ),
    ReplayStorageFault(
        "finish_leased_paid_settle_sharded_finalizes",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent for an API key configured with 16 partitioned usage shards and a warmed shard-count cache books key_usage=75 on shard 6 (keeping scope reservation key_shard=0 and uninitialized shard 0 untouched) and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_leased_paid_settle_cache_refresh_uses_booking_shard",
        "settle_outbox_apply._apply_leased",
        "Overlap-authorized leased async-v1 75-microdollar settle with the real shard-count cache warmed at 1, the API key then partitioned into 16 shards while keeping the warm cache, and the cache clock advanced past its TTL: the finalizer receives stale count 1 and books key_usage=75 on shard 0 while the deterministic refresh installs count 16 before extraction (leaving shards 1 to 15 untouched, including shard 6 at 0), and the recorder inspects shard 0 from the booking boundary.",
    ),
    ReplayStorageFault(
        "finish_leased_settle_closed_different_charge_finalizes",
        "fastpath_settle.forward_terminal",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent retried synchronously when the front door reports a closed paid disposition at known cost 70 reconciles the authorization, generation, key usage, and owner decision to 70 and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_leased_settle_won_different_charge_finalizes",
        "fastpath_settle.forward_terminal",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent (no heartbeat) retried synchronously when the front door reports won/settle at charge 70 (against local price 75) reconciles the authorization, generation cost, key usage, and owner decision to 70 with closed=False and answers 200 settled.",
    ),
    ReplayStorageFault(
        "finish_leased_settle_closed_released_finalizes",
        "fastpath_settle.forward_terminal",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent (no heartbeat) retried synchronously when the front door reports a closed released disposition at known cost 0 finalizes refunded at 0, marks the outbox row done, and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "finish_leased_settle_closed_pending_unknown_cost_parks",
        "fastpath_settle.forward_terminal",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent (no heartbeat) retried synchronously when the front door reports a closed pending disposition with unknown cost raises Undecided, leaves the authorization open with outbox parked pending, and answers 503 finish_unconfirmed.",
    ),
    ReplayStorageFault(
        "finish_leased_settle_closed_reaped_snapshot_no_snapshot_finalizes",
        "fastpath_settle.forward_terminal",
        "Overlap-authorized leased async-v1 75-microdollar pending settle intent (no heartbeat, no snapshot) retried synchronously when the front door reports a closed reaped_snapshot disposition at known cost 0 records the marked refund, then the request's own 100/50 generation at 0, marks the outbox row done, notes no refill, and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "finish_leased_reaped_snapshot_retry",
        "settle_outbox_apply.apply_frozen_settle",
        "Overlap-authorized streamed leased async-v1 75-microdollar settle with a real accepted 100/40 heartbeat (70), async 202, and interrupted frozen apply after winning reap at 70 returns early on REAPED_SNAPSHOT during synchronous retry with leased_charge=70, scope_reservation_charge=0, outbox done, and the authorization noted for refill.",
    ),
    ReplayStorageFault(
        "finish_leased_reaped_snapshot_retry_sibling_lookup_unavailable",
        "settle_outbox_apply.apply_frozen_settle",
        "Same reaped leased stream synchronous retry with SpannerSettleOutbox.get raising StoreUnavailable on refund lookups during the target request; proves REAPED_SNAPSHOT performs no sibling refund lookup.",
    ),
    ReplayStorageFault("handler_deadline_near_limit", "async_settle_handler.handle", "Monotonic elapsed time reaches 1.999 seconds (< started + 2) after _handle and follow-up notes, answering 202."),
    ReplayStorageFault("handler_deadline_exceeded", "async_settle_handler.handle", "Monotonic elapsed time reaches or exceeds started + 2 seconds after _handle and follow-up notes."),
    ReplayStorageFault(
        "handler_deadline_exceeded_during_followups",
        "async_settle_handler.handle",
        "Synchronous 75-microdollar settle books ledger state and crosses started + 2 seconds inside note_followups(), answering 503 with Retry-After while keeping booked ledger state and follow-ups.",
    ),
    ReplayStorageFault("handler_transient_store_error", "async_settle_handler.handle", "Transient storage RPC error raised during _handle and caught by handle()."),
    ReplayStorageFault(
        "outbox_admission_refresh_health_expires_during_read",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission workspace read advances both clocks from 10.0 to 10.125 while cached healthy evidence observed at 5.125 reaches exact 5s age, answering 200 admission_stale.",
    ),
    ReplayStorageFault(
        "outbox_admission_health_refresh_at_1s_boundary_unhealthy",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission at clock 10.0 with last health read at 9.0 (exact 1s boundary) refreshes cached healthy evidence against a new unhealthy observation (p95=6.0s), answering 200 drain_unhealthy.",
    ),
    ReplayStorageFault(
        "outbox_admission_refresh_workspace_expires_during_health_read",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission health refresh advances both clocks from 10.0 to 10.125 while cached workspace evidence at 5.125 reaches exact 5s age, answering 200 admission_stale.",
    ),
    ReplayStorageFault(
        "outbox_admission_health_refresh_subsecond_suppressed_after_failure",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission at clock 10.0 suppresses health refresh after an unsuccessful read at 9.125 (< 1s) even when a healthy record is available, answering 200 drain_unhealthy.",
    ),
    ReplayStorageFault(
        "outbox_admission_health_refresh_at_0s_suppressed",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission at clock 10.0 suppresses health refresh at exact 0s elapsed since health_read_at=10.0, answering 200 drain_unhealthy.",
    ),
    ReplayStorageFault(
        "outbox_admission_health_refresh_clock_zero_accepted",
        "async_settle.observe_health",
        "Outbox admission at monotonic clock 0.0 with wall_clock=observed_at=worker_heartbeat=NOW accepts the fresh health record and answers 202.",
    ),
    ReplayStorageFault(
        "outbox_admission_negative_pending_rejected",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission receiving Admission(pending_micro=-1, tier=2) rejects the negative pending balance and answers 200 admission_stale.",
    ),
    ReplayStorageFault(
        "outbox_admission_bool_tier_rejected",
        "async_settle.admission_cap",
        "Outbox admission receiving Admission(pending_micro=0, tier=True) rejects the bool tier and answers 200 not_eligible.",
    ),
    ReplayStorageFault(
        "outbox_admission_bool_pending_rejected",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission receiving Admission(pending_micro=True, tier=2) rejects the bool pending balance and answers 200 admission_stale.",
    ),
    *(
        ReplayStorageFault(
            fid,
            site,
            f"Outbox admission health refresh rejects malformed record ({detail}) and answers 200 drain_unhealthy.",
        )
        for fid, site, detail in INVALID_HEALTH_REFRESH_SPECS
    ),
    ReplayStorageFault(
        "outbox_admission_health_refresh_exact_4096_bytes_accepted",
        "async_settle.valid_health_record",
        "Outbox admission health refresh parses a fresh complete health record encoded at exactly 4096 bytes and accepts the outbox intent with 202.",
    ),
    ReplayStorageFault(
        "outbox_admission_cache_full_entry_missing",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission cache holds 4096 fresh other-workspace entries with the target workspace missing and refuses eviction, answering 200 admission_stale.",
    ),
    ReplayStorageFault(
        "outbox_admission_workspace_read_unavailable",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission workspace read raises StoreUnavailable under healthy drain evidence and fails closed, answering 200 admission_stale.",
    ),
    ReplayStorageFault(
        "outbox_admission_health_refresh_incomplete_record",
        "async_settle.observe_health",
        "Outbox admission health refresh parses a valid fresh record with complete=False and rejects it as eligible evidence, answering 200 drain_unhealthy.",
    ),
    ReplayStorageFault(
        "outbox_admission_health_refresh_clock_advances_during_read",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission health refresh advances clock from 10.0 to 10.25 while returning a fresh record (observed_at=NOW-4.8), timestamping health with the post-read clock and admitting 202 accepted.",
    ),
    ReplayStorageFault(
        "memory_admission_cached_only_skips_health_read",
        "async_settle.AdmissionCache.eligible",
        "Memory-mode cached_only admission skips health_read even when health_read would return unhealthy evidence, admitting 202 accepted from fresh cached health.",
    ),
    ReplayStorageFault(
        "outbox_admission_cache_full_prunes_stale_entry",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission cache holds 4095 fresh entries plus 1 stale entry at exact 5s age with target missing, prunes the stale entry, reads the workspace, and admits 202 accepted.",
    ),
    ReplayStorageFault(
        "outbox_admission_full_cache_refresh_keeps_peer_demand",
        "async_settle.AdmissionCache.eligible",
        "Full 4096-entry admission cache populated via AdmissionCache.eligible (workspaces A and B admitted at 10, 4094 peers at 14): A's settle at 15 refreshes A in place without pruning expired peer B, one deterministic AdmissionRefresher.refresh_once() at 15.1 refreshes B's evidence, and at 15.2 with workspace reads unavailable B's counted settle answers 202 accepted with one outbox row.",
    ),
    ReplayStorageFault(
        "outbox_admission_stale_workspace_refreshes_at_5s",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission cache holds target workspace at exact 5s stale boundary, refreshes it from read(), and admits 202 accepted.",
    ),
    ReplayStorageFault(
        "outbox_admission_ignores_installed_memory_queue",
        "async_settle_handler._handle",
        "Outbox-mode admission on a runtime carrying an installed MemoryHandoff with 75 microdollars queued for the workspace (pushing pending 100,000 over tier-1 cap if read) when the admission lock clears between eligible() and admission_reason() ignores runtime.memory and answers 200 admission_stale.",
    ),
    ReplayStorageFault(
        "outbox_admission_lock_contended",
        "async_settle.AdmissionCache.eligible",
        "Outbox admission whose lock double rejects timed (0.2s) and nonblocking acquisition fails closed without sleeping and answers 200 admission_stale with no durable intent.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_records_once",
        "async_settle_handler._apply_with_zero_reap",
        "First synchronous settle with no outbox row after a zero reap records generation, activity, and benchmark at zero cost once and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_pending_intent_marks_done",
        "async_settle_handler._finish",
        "Synchronous settle with a matching unleased pending async-v1 settle intent after a zero reap records zero-cost facts once, marks the intent done, and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_leased_pending_intent_leaves_pending",
        "async_settle_handler._finish",
        "Synchronous settle with a matching leased pending async-v1 settle intent after a zero reap records zero-cost facts once, leaves the leased intent pending, and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_dead_intent_records_and_keeps_dead",
        "async_settle_handler._finish",
        "Synchronous settle with a matching dead async-v1 settle intent after a zero reap records zero-cost facts once, leaves the dead intent unchanged, and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_duplicate_already_recorded",
        "settle_outbox_apply._apply_zero_reap_settle",
        "Duplicate synchronous settle after finalized_generation_id is already set on a zero-reaped authorization writes no new records and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_duplicate_after_generation_deleted",
        "settle_outbox_apply._apply_zero_reap_settle",
        "Duplicate synchronous settle when finalized_generation_id remains set on a zero-reaped authorization after its generation row is deleted writes nothing and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_conflict_different_payload",
        "async_settle_handler._handle",
        "Synchronous settle with a different payload hash against a pending async-v1 settle intent on a zero-reaped authorization returns 409 conflict without recording.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_conflict_abandoned_intent",
        "async_settle_handler._finish",
        "Synchronous settle matching an abandoned release_approved async-v1 settle intent on a zero-reaped authorization returns 409 conflict without recording.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_conflict_legacy_async_version",
        "async_settle_handler._handle",
        "Synchronous settle against a legacy settle intent with async_version=None on a zero-reaped authorization returns 409 conflict without recording.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_conflict_raced_pending_insert",
        "async_settle_handler._apply_with_zero_reap",
        "Synchronous settle on a zero-reaped authorization whose initial outbox lookup misses while a competing commit inserts a conflicting pending async-v1 intent hits ZeroReapIntentConflict and returns 409 conflict.",
    ),
    ReplayStorageFault(
        "zero_reap_async_duplicate_reconciles_outstanding",
        "async_settle_handler._resolve_duplicate",
        "Asynchronous outbox duplicate matching an unleased pending async-v1 settle intent while a zero-reaped authorization still lacks finalized_generation_id reconciles via finish_here and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_async_duplicate_on_excluded_reconciles",
        "async_settle_handler._resolve_duplicate",
        "Asynchronous outbox duplicate with billing exclusion (tool_cost=True) matching a pending async-v1 settle intent on an outstanding zero reap reconciles and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_async_duplicate_on_price_error_reconciles",
        "async_settle_handler._resolve_duplicate",
        "Asynchronous outbox duplicate whose price evaluation disagrees (400) while matching a pending async-v1 settle intent on an outstanding zero reap reconciles and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_async_duplicate_on_admission_disabled_reconciles",
        "async_settle_handler._handle",
        "Asynchronous outbox duplicate with admission disabled matching a pending async-v1 settle intent on an outstanding zero reap reconciles and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_async_duplicate_already_recorded",
        "async_settle_handler._resolve_duplicate",
        "Asynchronous outbox duplicate matching a done settle intent on a zero-reaped authorization with finalized_generation_id already set writes nothing and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_async_fresh_settle_reservation_not_open",
        "async_settle_handler._handle",
        "Fresh asynchronous outbox settle (without MemoryHandoff admission flag) after a zero reap fails reservation admission and answers 200 sync_required reservation_not_open.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_done_intent_outstanding_returns_503",
        "async_settle_handler._finish",
        "Synchronous settle matching a done async-v1 settle intent while a zero-reaped authorization still lacks finalized_generation_id returns 503 done_row_unreadable.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_refund_no_generation",
        "settle_outbox_apply._apply_typed",
        "Synchronous refund on a zero-reaped authorization writes no generation, activity, or benchmark records and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_missing_generation_capability_503",
        "async_settle_handler._finish",
        "Synchronous settle on a zero-reaped authorization when _generation_records_enabled is false fails closed with 503 finish_unconfirmed and leaves finalized_generation_id unset.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_settle_race_loser_rereads_winner",
        "settle_outbox_apply._apply_zero_reap_settle",
        "Synchronous settle on a zero-reaped authorization where a worker records finalized_generation_id before the caller executes typed_record_zero_reap_settle loses the guard, rereads the winner, and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_competing_zero_reap_after_initial_read",
        "async_settle_handler._finish",
        "Synchronous settle on an open authorization where a worker zero reap commits after the initial authorization read reconciles via _reconcile_outstanding_zero_reap and answers 200 refunded at zero cost.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_leased_finalize_race_recovers",
        "settle_outbox_apply._apply_leased",
        "Synchronous settle on an open leased authorization where the front door returns won settle while a competing zero reap settles the row before finalize; typed_finalize_leased_result raises ZeroReapAuthorizationSettled, _apply_leased catches it and recovers via _apply_zero_reap_settle, and the handler answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_leased_undecided_recovers",
        "async_settle_handler._finish",
        "Synchronous settle on an open leased authorization receiving an undecided front-door answer while a competing zero reap commits checks the authorization before resolution and reconciles to 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_leased_undecided_expired_recovers",
        "settle_outbox_apply._apply_leased",
        "Synchronous settle on an aged leased pending intent (10,801s) receiving an undecided front-door answer while a competing zero reap commits reconciles instead of failing as expired and answers 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_sync_leased_undecided_expired_guarded_mark_recovers",
        "settle_outbox_drain._resolve_row",
        "Synchronous settle on an aged leased pending intent (10,801s, 7 attempts) receiving an undecided front-door answer where a competing zero reap commits between the pre-resolution read and outbox.mark (guard_zero_reap=True) keeps the intent pending with attempts preserved and then reconciles to 200 refunded.",
    ),
    ReplayStorageFault(
        "zero_reap_memory_fresh_accept_does_not_resolve",
        "async_settle_memory.MemoryHandoff.accept",
        "Fresh asynchronous memory-mode settle on a zero-reaped authorization queues in MemoryHandoff with 202 accepted and performs no Spanner writes.",
    ),
    ReplayStorageFault(
        "zero_reap_memory_duplicate_does_not_reconcile",
        "async_settle_memory.MemoryHandoff.accept",
        "Duplicate asynchronous memory-mode settle already queued in MemoryHandoff on an outstanding zero reap answers 202 duplicate without reconciling (reconcile_here=None).",
    ),
    ReplayStorageFault(
        "zero_reap_uncertain_sdk_unknown_maps_503",
        "async_settle_handler.finish",
        "Synchronous settle encountering google.api_core.exceptions.Unknown (in uncertain_store_error_types) during finish outbox lookup returns 503 transient_store_error.",
    ),
)


# -- pre-count refused cases (parse / authority / verify) --------------------


@dataclass(frozen=True)
class RefusedCase:
    """One async-v1 request refused before the count (`parse`, `authority`, or `verify`).

    Refused cases have `counted=False` and no shape signature. `mutation`
    records what distinguishes the input or fixture from a valid request, and
    `cause` names the underlying pre-count refusal cause.
    """

    body: dict[str, Any]
    stage: PreCountStage
    expected_status: int
    expected_error_type: str
    expected_error_message: str
    reason: str
    tag: str
    kind: Kind = "settle"
    mode: Mode = "async"
    counted: bool = False
    cause: str = ""
    mutation: str = ""
    raw_body: bytes | None = None
    fixture: HandlerFixture = CORPUS_FIXTURE
    expected_outcome: Literal["error", "sync_required"] = "error"
    expected_sync_required_reason: str | None = None

    def __post_init__(self) -> None:
        if type(self.stage) is not str or self.stage not in _VALID_PRE_COUNT_STAGES:
            raise ValueError(f"unsupported RefusedCase.stage: {self.stage!r}")
        _validate_kind(self.kind)
        _validate_mode(self.mode)
        if type(self.expected_outcome) is not str or self.expected_outcome not in _VALID_REFUSED_OUTCOMES:
            raise ValueError(f"unsupported RefusedCase.expected_outcome: {self.expected_outcome!r}")
        if type(self.fixture) is not HandlerFixture:
            raise ValueError(f"unsupported RefusedCase.fixture: {type(self.fixture).__name__}")

    @property
    def synchronous(self) -> bool:
        return _mode_is_synchronous(self.mode)

    def wire_bytes(self) -> bytes:
        if self.raw_body is not None:
            return self.raw_body
        return json.dumps(self.body, separators=(",", ":")).encode("utf-8")

    def handler_runtime(self) -> Runtime | None:
        """Fresh Runtime rebuilt from `self.fixture` (or `None` when `runtime_present=False`)."""
        return self.fixture.build_optional_runtime()

    def handler_settings(self) -> Settings:
        """Settings rebuilt from `self.fixture` for replaying this refused case."""
        return self.fixture.build_settings()


OLDER_WIRE_OWN_FIELDS: tuple[tuple[str, Any], ...] = (
    ("metadata", {"k": "v"}),
    ("app", "example-app"),
    ("client", {"v": 1, "source": "tr", "sdk": "tr-py", "attempt": 1}),
    ("elapsed_seconds", 1.5),
    ("first_token_seconds", 0.25),
    ("gateway_request_id", "rlog_" + "0" * 32),
)


_COERCE_SENTINEL: str = "__ASYNC_V1_COERCE_SENTINEL__"


def _mutate_single_json_location(
    body: dict[str, Any],
    path: tuple[str | int, ...],
    raw_json_value: str,
) -> bytes:
    """Replace the value at one exact JSON object or array path with a raw JSON token."""
    mutated = copy.deepcopy(body)
    node: Any = mutated
    for key in path[:-1]:
        node = node[key]
    leaf = path[-1]
    if isinstance(leaf, str):
        assert leaf in node, path
    node[leaf] = _COERCE_SENTINEL
    encoded = json.dumps(mutated, separators=(",", ":"))
    quoted_sentinel = json.dumps(_COERCE_SENTINEL)
    assert encoded.count(quoted_sentinel) == 1, (path, encoded.count(quoted_sentinel))
    return encoded.replace(quoted_sentinel, raw_json_value, 1).encode("utf-8")


def _parse_refusal(
    *,
    body: dict[str, Any],
    cause: str,
    mutation: str,
    reason: str,
    tag: str,
    kind: Kind = "settle",
    raw_body: bytes | None = None,
) -> RefusedCase:
    return RefusedCase(
        body=body,
        raw_body=raw_body,
        stage="parse",
        expected_status=400,
        expected_error_type="bad_request",
        expected_error_message="Invalid async settlement snapshot",
        cause=cause,
        mutation=mutation,
        reason=reason,
        tag=tag,
        kind=kind,
    )


def _verify_refusal(
    *,
    body: dict[str, Any],
    cause: str,
    mutation: str,
    reason: str,
    tag: str,
    status: int = 401,
    kind: Kind = "settle",
    raw_body: bytes | None = None,
) -> RefusedCase:
    if status == 401:
        err_type, err_msg = "unauthorized", "Invalid settlement ticket"
    elif status == 400:
        err_type, err_msg = "bad_request", "Invalid async settlement snapshot"
    else:
        raise ValueError(f"unsupported verify refusal status: {status}")
    return RefusedCase(
        body=body,
        raw_body=raw_body,
        stage="verify",
        expected_status=status,
        expected_error_type=err_type,
        expected_error_message=err_msg,
        cause=cause,
        mutation=mutation,
        reason=reason,
        tag=tag,
        kind=kind,
    )


def _authority_refusal(
    *,
    body: dict[str, Any],
    fixture: HandlerFixture,
    cause: str,
    mutation: str,
    reason: str,
    tag: str,
    kind: Kind = "settle",
    mode: Mode = "async",
) -> RefusedCase:
    return RefusedCase(
        body=body,
        stage="authority",
        expected_status=200,
        expected_error_type="",
        expected_error_message="",
        expected_outcome="sync_required",
        expected_sync_required_reason="not_eligible",
        cause=cause,
        mutation=mutation,
        reason=reason,
        tag=tag,
        kind=kind,
        mode=mode,
        fixture=fixture,
    )


def _sign_raw_jws_bytes(
    signer: TicketSigner,
    header_bytes: bytes,
    payload_bytes: bytes,
) -> str:
    """Sign raw header and payload bytes into a compact Ed25519 JWS."""
    material = b64encode(header_bytes) + "." + b64encode(payload_bytes)
    return material + "." + b64encode(signer.private.sign(material.encode("ascii")))


def _sign_raw_jws_claims(signer: TicketSigner, claims: dict[str, Any]) -> str:
    """Sign a compact Ed25519 JWS directly, bypassing `TicketClaims` validation."""
    header = {"alg": "EdDSA", "kid": signer.trusted.kid, "typ": TYP}
    return _sign_raw_jws_bytes(signer, canonical(header), canonical(claims))


def _unwrap_field_schema(info: Any) -> tuple[Any, list[Any]]:
    """Return `(core_annotation, metadata_list)` for a Pydantic `FieldInfo`."""
    ann = info.annotation
    metas = list(info.metadata)
    origin = get_origin(ann)
    if origin is Union or origin is types.UnionType:
        non_none = [arg for arg in get_args(ann) if arg is not type(None)]
        if len(non_none) == 1:
            ann = non_none[0]
            if get_origin(ann) is Annotated:
                ann_args = get_args(ann)
                ann = ann_args[0]
                for meta in ann_args[1:]:
                    if hasattr(meta, "metadata"):
                        metas.extend(meta.metadata)
                    else:
                        metas.append(meta)
    return ann, metas


def _validation_error_key(
    stage: str, exc: HTTPException
) -> tuple[str, str, tuple[str, ...], str] | None:
    cause = exc.__cause__
    if not (isinstance(cause, ValidationError) and cause.errors()):
        return None
    err = cause.errors()[0]
    err_type = str(err["type"])
    if err_type == "value_error":
        return None
    norm_loc = tuple("*" if isinstance(p, int) else str(p) for p in err["loc"])
    if err_type == "extra_forbidden" and norm_loc:
        norm_loc = (*norm_loc[:-1], "*")
    return (stage, cause.title, norm_loc, err_type)


def _structured_schema_cause_key(
    case: RefusedCase,
    *,
    now: int = NOW,
) -> tuple[str, str, tuple[str, ...], str] | None:
    """Extract `(stage, root_model, normalized_loc, err_type)` for a ValidationError refusal."""
    if case.expected_outcome != "error":
        return None
    rt = case.handler_runtime()
    try:
        parsed = handler.parse(case.wire_bytes())
    except HTTPException as exc:
        return _validation_error_key("parse", exc)
    if rt is None or rt.signer is None:
        return None
    try:
        handler.verify(parsed, rt, case.kind, now)
    except HTTPException as exc:
        return _validation_error_key("verify", exc)
    return None


def _set_nested_value(obj: Any, path: tuple[str | int, ...], value: Any) -> None:
    node = obj
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value


def _delete_nested_key(obj: Any, path: tuple[str | int, ...]) -> None:
    node = obj
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]


def _scalar_field_constraint_mutations(
    model_cls: type[BaseModel],
    field_name: str,
    ann: Any,
    metas: list[Any],
    *,
    include_int_bounds: bool = True,
    bad_int_str: str = "0",
) -> list[tuple[str, Any, str]]:
    """Build `(err_type, invalid_value, mutation_desc)` probes for scalar field constraints."""
    origin = get_origin(ann)
    prefix = f"{model_cls.__name__}.{field_name}"
    out: list[tuple[str, Any, str]] = []
    if ann is type(None):
        out.append(("none_required", 1, f"{prefix}=1 (must be null)"))
    elif origin is Literal:
        bad_lit: Any = 2 if any(type(a) is int for a in get_args(ann)) else "__invalid_literal__"
        out.append(("literal_error", bad_lit, f"{prefix}={bad_lit!r}"))
    elif ann is int:
        out.append(("int_type", bad_int_str, f"{prefix}={bad_int_str!r} (string for strict int)"))
        if include_int_bounds:
            if any(isinstance(m, Ge) for m in metas):
                out.append(("greater_than_equal", -1, f"{prefix}=-1"))
            if any(isinstance(m, Le) for m in metas):
                out.append(("less_than_equal", INT64_OVER, f"{prefix}={INT64_OVER}"))
    elif ann is bool:
        out.append(("bool_type", 0, f"{prefix}=0 (int for strict bool)"))
    elif ann is str:
        out.append(("string_type", 123, f"{prefix}=123 (int for str)"))
        if any(isinstance(m, MinLen) for m in metas):
            out.append(("string_too_short", "", f"{prefix}='' (empty string)"))
        max_lens = [m.max_length for m in metas if isinstance(m, MaxLen)]
        if max_lens:
            limit = min(max_lens)
            out.append(("string_too_long", "a" * (limit + 1), f"{prefix} length {limit + 1} (> {limit})"))
        if any(getattr(m, "pattern", None) is not None for m in metas):
            out.append(("string_pattern_mismatch", "bad id!", f"{prefix}='bad id!' (fails pattern)"))
    return out


def _tuple_field_constraint_mutations(
    model_cls: type[BaseModel],
    field_name: str,
    metas: list[Any],
    make_base: Callable[[], dict[str, Any]],
) -> list[tuple[str, Any, str]]:
    """Build `(err_type, invalid_value, mutation_desc)` probes for tuple field constraints."""
    prefix = f"{model_cls.__name__}.{field_name}"
    out: list[tuple[str, Any, str]] = [("tuple_type", "not-a-list", f"{prefix}='not-a-list'")]
    if any(isinstance(m, MinLen) for m in metas):
        out.append(("too_short", [], f"{prefix}=[] (empty)"))
    max_lens = [m.max_length for m in metas if isinstance(m, MaxLen)]
    if max_lens:
        limit = min(max_lens)
        sample_cand = make_base()["billing_snapshot"]["candidates"][0]
        if field_name == "candidates":
            too_long_val: Any = [
                {**copy.deepcopy(sample_cand), "endpoint_id": f"{INCLUDES_CACHE_ENDPOINT_ID}-{i:03d}"}
                for i in range(limit + 1)
            ]
        elif field_name == "tiers":
            too_long_val = [
                {"max_prompt_tokens": i, "rates": copy.deepcopy(sample_cand["rates"])}
                for i in range(limit + 1)
            ]
        else:
            raise AssertionError(f"unhandled tuple max_length field: {field_name}")
        out.append(("too_long", too_long_val, f"{prefix} length {limit + 1} (> {limit})"))
    return out


def _append_schema_constraint_refusals(
    cases: list[RefusedCase],
    *,
    base_body: dict[str, Any],
    base_claims: dict[str, Any],
) -> None:
    """Append one refusal per remaining Pydantic field/container constraint in `parse` and `verify`."""
    local_signer = CORPUS_FIXTURE.build_signer()
    covered: set[tuple[str, str, tuple[str, ...], str]] = {
        key for existing in cases if (key := _structured_schema_cause_key(existing)) is not None
    }

    def _record_key(
        stage: str, root_model: str, loc: tuple[str | int, ...], err_type: str
    ) -> tuple[str, str] | None:
        norm_loc = tuple("*" if isinstance(p, int) else str(p) for p in loc)
        if err_type == "extra_forbidden" and norm_loc:
            norm_loc = (*norm_loc[:-1], "*")
        key = (stage, root_model, norm_loc, err_type)
        if key in covered:
            return None
        covered.add(key)
        loc_dot = ".".join(str(p) for p in loc)
        return (f"{err_type}:{loc_dot}" if loc_dot else err_type), (loc_dot or "root")

    def _emit_parse(
        section_label: str, root_model: str, loc: tuple[str | int, ...],
        err_type: str, body: dict[str, Any], mutation: str,
    ) -> None:
        recorded = _record_key("parse", root_model, loc, err_type)
        if recorded is None:
            return
        cause, tag_loc = recorded
        cases.append(_parse_refusal(
            body=body, cause=cause, mutation=mutation,
            reason=f"async_settle_handler.parse: {root_model} rejects {cause} ({mutation})",
            tag=f"refused:schema:{section_label}:{err_type}:{tag_loc}",
        ))

    def _emit_ticket(
        loc: tuple[str | int, ...], err_type: str, claims: dict[str, Any], mutation: str,
    ) -> None:
        recorded = _record_key("verify", TicketClaims.__name__, loc, err_type)
        if recorded is None:
            return
        cause, tag_loc = recorded
        body = copy.deepcopy(base_body)
        body["settlement_ticket"] = _sign_raw_jws_claims(local_signer, claims)
        cases.append(_verify_refusal(
            body=body, cause=cause, mutation=mutation,
            reason=f"async_settle_handler.verify: TicketClaims rejects {cause} ({mutation})",
            tag=f"refused:schema:ticket:{err_type}:{tag_loc}",
        ))

    def _walk_parse_model(
        section_label: str, outer_key: str, root_model: str,
        model_cls: type[BaseModel], loc_prefix: tuple[str | int, ...],
        make_base: Callable[[], dict[str, Any]],
    ) -> None:
        if not loc_prefix:
            non_obj_body = make_base()
            non_obj_body[outer_key] = []
            _emit_parse(section_label, root_model, (), "model_type", non_obj_body, f"{outer_key}=[] (non-object)")

        extra_body = make_base()
        _set_nested_value(extra_body[outer_key], (*loc_prefix, "extra"), 1)
        _emit_parse(
            section_label, root_model, (*loc_prefix, "extra"), "extra_forbidden",
            extra_body, f"unknown field 'extra' on {model_cls.__name__}",
        )

        for field_name, info in model_cls.model_fields.items():
            field_loc: tuple[str | int, ...] = (*loc_prefix, field_name)
            ann, metas = _unwrap_field_schema(info)
            if info.is_required():
                miss_body = make_base()
                _delete_nested_key(miss_body[outer_key], field_loc)
                _emit_parse(
                    section_label, root_model, field_loc, "missing",
                    miss_body, f"missing required {model_cls.__name__}.{field_name}",
                )

            origin = get_origin(ann)
            scalar_muts = _scalar_field_constraint_mutations(model_cls, field_name, ann, metas)
            if scalar_muts:
                for err_type, bad_val, mut_desc in scalar_muts:
                    mut_body = make_base()
                    _set_nested_value(mut_body[outer_key], field_loc, bad_val)
                    _emit_parse(section_label, root_model, field_loc, err_type, mut_body, mut_desc)
            elif origin is tuple:
                for err_type, bad_val, mut_desc in _tuple_field_constraint_mutations(
                    model_cls, field_name, metas, make_base
                ):
                    mut_body = make_base()
                    _set_nested_value(mut_body[outer_key], field_loc, bad_val)
                    _emit_parse(section_label, root_model, field_loc, err_type, mut_body, mut_desc)
                elem_args = get_args(ann)
                if elem_args and isinstance(elem_args[0], type) and issubclass(elem_args[0], BaseModel):
                    elem_base: Callable[[], dict[str, Any]] = make_base
                    if field_name == "tiers":
                        def _make_tiered_base(parent_make: Callable[[], dict[str, Any]] = make_base) -> dict[str, Any]:
                            tb = parent_make()
                            rates = copy.deepcopy(tb["billing_snapshot"]["candidates"][0]["rates"])
                            tb["billing_snapshot"]["candidates"][0]["tiers"] = [{"max_prompt_tokens": 200_000, "rates": rates}]
                            return tb
                        elem_base = _make_tiered_base
                    bad_elem_body = elem_base()
                    _set_nested_value(bad_elem_body[outer_key], (*field_loc, 0), "not-a-dict")
                    _emit_parse(
                        section_label, root_model, (*field_loc, 0), "model_type",
                        bad_elem_body, f"{model_cls.__name__}.{field_name}[0]='not-a-dict'",
                    )
                    _walk_parse_model(section_label, outer_key, root_model, elem_args[0], (*field_loc, 0), elem_base)
            elif isinstance(ann, type) and issubclass(ann, BaseModel):
                bad_sub_body = make_base()
                _set_nested_value(bad_sub_body[outer_key], field_loc, "not-a-dict")
                _emit_parse(
                    section_label, root_model, field_loc, "model_type",
                    bad_sub_body, f"{model_cls.__name__}.{field_name}='not-a-dict'",
                )
                _walk_parse_model(section_label, outer_key, root_model, ann, field_loc, make_base)

    for section_label, outer_key, root_cls in (
        ("snapshot", "billing_snapshot", billing.BillingSnapshot),
        ("terminal", "terminal", billing.TerminalEnvelope),
        ("raw", "raw_usage", billing.RawUsage),
        ("observed", "observed", billing.Eligibility),
    ):
        _walk_parse_model(section_label, outer_key, root_cls.__name__, root_cls, (), lambda: copy.deepcopy(base_body))

    _emit_ticket(("extra",), "extra_forbidden", {**base_claims, "extra": 1}, "unknown claim 'extra' in TicketClaims")
    for field_name, info in TicketClaims.model_fields.items():
        field_loc: tuple[str | int, ...] = (field_name,)
        ann, metas = _unwrap_field_schema(info)
        if info.is_required():
            miss_claims = dict(base_claims)
            del miss_claims[field_name]
            _emit_ticket(field_loc, "missing", miss_claims, f"missing TicketClaims.{field_name}")
        for err_type, bad_val, mut_desc in _scalar_field_constraint_mutations(
            TicketClaims, field_name, ann, metas, include_int_bounds=False, bad_int_str="1"
        ):
            _emit_ticket(field_loc, err_type, {**base_claims, field_name: bad_val}, mut_desc)


def generate_refused_cases() -> list[RefusedCase]:
    """Deterministic pre-count refused async-v1 cases (`parse`, `authority`, and `verify`, `counted=False`)."""
    require_default_int_max_str_digits()
    corpus_signer = CORPUS_FIXTURE.build_signer()
    other_signer = make_signer(OTHER_KEY_SEED_HEX)
    base = build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={"route_type": "chat.completions", "app_markup": 0, "streamed": False},
        kind="settle",
        mode="async",
        tag="refused_base",
    )
    base_claims = verify_lookup_ticket(
        base.body["settlement_ticket"], [corpus_signer.trusted], NOW
    ).model_dump(mode="json")
    cases: list[RefusedCase] = []

    def _copy() -> dict[str, Any]:
        return copy.deepcopy(base.body)

    def _add_parse(
        tag: str,
        cause: str,
        mutation: str,
        reason: str,
        *,
        body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        kind: Kind = "settle",
    ) -> None:
        cases.append(
            _parse_refusal(
                body=_copy() if body is None else body,
                raw_body=raw_body,
                cause=cause,
                mutation=mutation,
                reason=reason,
                tag=tag,
                kind=kind,
            )
        )

    def _add_verify(
        tag: str,
        cause: str,
        mutation: str,
        reason: str,
        *,
        body: dict[str, Any],
        status: int = 401,
        kind: Kind = "settle",
    ) -> None:
        cases.append(
            _verify_refusal(
                body=body, status=status, cause=cause, mutation=mutation, reason=reason, tag=tag, kind=kind
            )
        )

    def _with_ticket(token: str) -> dict[str, Any]:
        b = _copy()
        b["settlement_ticket"] = token
        return b

    # Outer shape: missing ticket, unknown outer field, and every older-wire field.
    no_ticket = _copy()
    del no_ticket["settlement_ticket"]
    _add_parse("refused:no_ticket", "outer shape", "missing outer key 'settlement_ticket'",
               "async_settle_handler.parse: outer shape rejects missing settlement_ticket", body=no_ticket)
    extra_outer = _copy()
    extra_outer["_extra"] = 1
    _add_parse("refused:unknown_outer_field", "outer shape", "unknown outer key '_extra'",
               "async_settle_handler.parse: outer shape rejects unknown outer key", body=extra_outer)
    for field_name, field_value in OLDER_WIRE_OWN_FIELDS:
        b = _copy()
        b[field_name] = copy.deepcopy(field_value)
        _add_parse(f"refused:older_field:{field_name}", "outer shape",
                   f"older-wire outer key {field_name!r}",
                   f"async_settle_handler.parse: outer shape rejects older-wire field {field_name!r}", body=b)

    # Upper-bound (2^63) and lower-bound (-1) UInt refusals across terminal, usage, raw, and observed.
    for prefix, bad_val, err_type, desc in (("over_limit", INT64_OVER, "less_than_equal", "2^63"),
                                            ("under_limit", -1, "greater_than_equal", "-1")):
        b = _copy()
        b["terminal"]["charge_micro"] = bad_val
        _add_parse(f"refused:{prefix}:charge_micro", f"{err_type}:charge_micro",
                   f"terminal.charge_micro={bad_val}", f"UInt rejects terminal.charge_micro = {desc}", body=b)
        for usage_field in billing.NormalizedUsage.model_fields:
            b = _copy()
            b["terminal"]["usage"][usage_field] = bad_val
            _add_parse(f"refused:{prefix}:usage:{usage_field}", f"{err_type}:usage.{usage_field}",
                       f"terminal.usage.{usage_field}={bad_val}",
                       f"UInt rejects terminal.usage.{usage_field} = {desc}", body=b)
        for raw_field in RAW_COUNTED_FIELDS:
            b = _copy()
            b["raw_usage"][raw_field] = bad_val
            _add_parse(f"refused:{prefix}:{raw_field}", f"{err_type}:{raw_field}",
                       f"raw_usage.{raw_field}={bad_val}",
                       f"UInt rejects raw_usage.{raw_field} = {desc}", body=b)
        for obs_field in _EXCLUDED_INT_OBSERVED_FIELDS:
            b = _copy()
            b["observed"][obs_field] = bad_val
            _add_parse(f"refused:{prefix}:{obs_field}", f"{err_type}:{obs_field}",
                       f"observed.{obs_field}={bad_val}",
                       f"UInt rejects observed.{obs_field} = {desc}", body=b)

    # Version field type refusals (declared and inherited Frozen.integer_versions).
    for label, path, raw_json_value in (
        ("snapshot_v_bool", ("billing_snapshot", "v"), "true"),
        ("snapshot_v_float", ("billing_snapshot", "v"), "1.0"),
        ("terminal_v_bool", ("terminal", "v"), "true"),
        ("terminal_snapshot_version_float", ("terminal", "snapshot_version"), "1.0"),
        ("candidate_price_history_version_bool", ("billing_snapshot", "candidates", 0, "price_history_version"), "true"),
    ):
        dotted = ".".join(str(p) for p in path)
        _add_parse(f"refused:version_type:{label}", "unknown price version",
                   f"raw JSON non-int version field at {dotted} -> {raw_json_value}",
                   f"Frozen.integer_versions rejects non-int {dotted}={raw_json_value}",
                   raw_body=_mutate_single_json_location(base.body, path, raw_json_value))

    base_rates = copy.deepcopy(base.body["billing_snapshot"]["candidates"][0]["rates"])
    inherited_version_targets: list[tuple[str, str, dict[str, Any]]] = []
    inherited_v_specs: tuple[tuple[str, tuple[str | int, ...]], ...] = (
        ("raw_usage_v_bool", ("raw_usage",)),
        ("observed_v_bool", ("observed",)),
        ("terminal_usage_v_bool", ("terminal", "usage")),
        ("candidate_rates_v_bool", ("billing_snapshot", "candidates", 0, "rates")),
    )
    for label, v_path in inherited_v_specs:
        v_body = _copy()
        _set_nested_value(v_body, (*v_path, "v"), False)
        inherited_version_targets.append((label, ".".join((*map(str, v_path), "v")), v_body))
    for label, dotted, tier_entry in (
        ("tier_v_bool", "billing_snapshot.candidates.0.tiers.0.v",
         {"max_prompt_tokens": 200_000, "rates": copy.deepcopy(base_rates), "v": False}),
        ("tier_rates_v_bool", "billing_snapshot.candidates.0.tiers.0.rates.v",
         {"max_prompt_tokens": 200_000, "rates": {**copy.deepcopy(base_rates), "v": False}}),
    ):
        v_body = _copy()
        v_body["billing_snapshot"]["candidates"][0]["tiers"] = [tier_entry]
        inherited_version_targets.append((label, dotted, v_body))
    for label, dotted, v_body in inherited_version_targets:
        _add_parse(f"refused:version_type:{label}", "unknown price version",
                   f"undeclared non-int version key 'v'=false at {dotted}",
                   f"Frozen.integer_versions rejects undeclared {dotted}=false", body=v_body)

    # Wire decoding refusals (deep nesting, int_max_str_digits, duplicate key, BOM, surrogate).
    deep_nesting_json = "[" * 240 + "]" * 240
    for section_key, model_label in (
        ("billing_snapshot", "BillingSnapshot"),
        ("terminal", "TerminalEnvelope"),
        ("observed", "Eligibility"),
    ):
        _add_parse(f"refused:wire:deep_nesting:{section_key}", "json_invalid",
                   f"{section_key} replaced with 240 nested JSON arrays (Pydantic JSON recursion limit)",
                   f"{model_label}.model_validate_json rejects deeply nested JSON array (json_invalid)",
                   raw_body=_mutate_single_json_location(base.body, (section_key,), deep_nesting_json))
    int_digit_limit = require_default_int_max_str_digits()
    _add_parse("refused:wire:int_max_str_digits", "int_max_str_digits",
               f"raw_usage.input_tokens has {int_digit_limit + 1} decimal digits (> {int_digit_limit})",
               "strict_json_loads rejects JSON integer exceeding int_max_str_digits",
               raw_body=_mutate_single_json_location(
                   base.body, ("raw_usage", "input_tokens"), "9" * (int_digit_limit + 1)
               ))
    compact_base = json.dumps(base.body, separators=(",", ":"))
    _add_parse("refused:wire:duplicate_json_key", "duplicate JSON key",
               "duplicate 'input_tokens' key in raw_usage JSON object",
               "strict_json_loads rejects duplicate JSON key",
               raw_body=compact_base.replace('"input_tokens":100', '"input_tokens":100,"input_tokens":100', 1).encode("utf-8"))
    _add_parse("refused:wire:utf8_bom", "invalid_encoding",
               "UTF-8 byte order mark (0xEF 0xBB 0xBF) prefix on wire bytes",
               "strict_json_loads rejects UTF-8 BOM",
               raw_body=b"\xef\xbb\xbf" + compact_base.encode("utf-8"))
    surrogate_body = _copy()
    surrogate_body["observed"]["service_tier"] = _COERCE_SENTINEL
    surrogate_raw = json.dumps(surrogate_body, separators=(",", ":")).replace(
        json.dumps(_COERCE_SENTINEL), '"\\ud800"', 1
    ).encode("utf-8")
    _add_parse("refused:wire:unpaired_surrogate", "invalid_string",
               "unpaired UTF-16 high surrogate (\\ud800) in observed.service_tier",
               "strict_json_loads rejects unpaired surrogate", raw_body=surrogate_raw)

    # NormalizedUsage.consistent and TerminalEnvelope.refund_is_free invariants.
    norm_sum = _copy()
    norm_sum["terminal"]["usage"]["total_prompt_tokens"] += 1
    _add_parse("refused:invalid_normalized_accounting:prompt_sum_mismatch", "malformed_usage",
               "terminal.usage.total_prompt_tokens != uncached + cache_read + cache_creation",
               "NormalizedUsage.consistent rejects prompt total mismatch", body=norm_sum)
    norm_reas = _copy()
    norm_reas["terminal"]["usage"]["reasoning_tokens"] = norm_reas["terminal"]["usage"]["output_tokens"] + 1
    _add_parse("refused:invalid_normalized_accounting:reasoning_exceeds_output", "malformed_usage",
               "terminal.usage.reasoning_tokens > terminal.usage.output_tokens",
               "NormalizedUsage.consistent rejects reasoning > output", body=norm_reas)
    norm_ov = _copy()
    norm_ov["terminal"]["usage"]["uncached_input_tokens"] = INT64_MAX
    norm_ov["terminal"]["usage"]["cache_read_tokens"] = 1
    norm_ov["terminal"]["usage"]["total_prompt_tokens"] = INT64_MAX
    _add_parse("refused:invalid_normalized_accounting:prompt_sum_overflow", "arithmetic_overflow",
               "terminal.usage uncached + cache_read > INT64_MAX",
               "NormalizedUsage.consistent rejects prompt sum overflow", body=norm_ov)
    decide_streamed = _copy()
    decide_streamed["terminal"]["route_type"] = "decide"
    decide_streamed["terminal"]["streamed"] = True
    _add_parse("refused:decide_streamed", "decide must not be streamed",
               "terminal.route_type='decide' with terminal.streamed=True",
               "TerminalEnvelope.refund_is_free rejects decide with streamed=True", body=decide_streamed)
    refund_nonzero = _copy()
    refund_nonzero["terminal"]["terminal_kind"] = "refund"
    refund_nonzero["terminal"]["charge_micro"] = 1
    _add_parse("refused:refund_nonzero_charge", "refund must be zero",
               "terminal.terminal_kind='refund' with terminal.charge_micro=1",
               "TerminalEnvelope.refund_is_free rejects refund with charge_micro=1",
               body=refund_nonzero, kind="refund")

    # Value-type coercion probes (strict Pydantic rejects all alternate JSON value types).
    for label, path, raw_json_value, expected_cause in (
        ("raw_int_str", ("raw_usage", "input_tokens"), '"100"', "int_type:input_tokens"),
        ("raw_int_float", ("raw_usage", "input_tokens"), "100.0", "int_type:input_tokens"),
        ("raw_int_sci", ("raw_usage", "input_tokens"), "1e2", "int_type:input_tokens"),
        ("raw_int_bool_true", ("raw_usage", "input_tokens"), "true", "int_type:input_tokens"),
        ("raw_int_bool_false", ("raw_usage", "input_tokens"), "false", "int_type:input_tokens"),
        ("charge_str", ("terminal", "charge_micro"), '"75"', "int_type:charge_micro"),
        ("charge_float", ("terminal", "charge_micro"), "75.0", "int_type:charge_micro"),
        ("charge_sci", ("terminal", "charge_micro"), "7.5e1", "int_type:charge_micro"),
        ("charge_bool", ("terminal", "charge_micro"), "true", "int_type:charge_micro"),
        ("obs_int_str", ("observed", "app_markup"), '"0"', "int_type:app_markup"),
        ("obs_int_float", ("observed", "app_markup"), "0.0", "int_type:app_markup"),
        ("obs_int_sci", ("observed", "app_markup"), "0e0", "int_type:app_markup"),
        ("obs_int_bool", ("observed", "app_markup"), "false", "int_type:app_markup"),
        ("obs_bool_0", ("observed", "streamed"), "0", "bool_type:streamed"),
        ("obs_bool_0_0", ("observed", "streamed"), "0.0", "bool_type:streamed"),
        ("obs_bool_str_false", ("observed", "streamed"), '"false"', "bool_type:streamed"),
        ("obs_bool_str_0", ("observed", "streamed"), '"0"', "bool_type:streamed"),
        ("obs_bool_str_no", ("observed", "streamed"), '"no"', "bool_type:streamed"),
        ("obs_bool_str_f", ("observed", "streamed"), '"f"', "bool_type:streamed"),
        ("terminal_bool_0", ("terminal", "streamed"), "0", "bool_type:streamed"),
        ("terminal_bool_0_0", ("terminal", "streamed"), "0.0", "bool_type:streamed"),
        ("terminal_bool_str_false", ("terminal", "streamed"), '"false"', "bool_type:streamed"),
        ("terminal_bool_str_0", ("terminal", "streamed"), '"0"', "bool_type:streamed"),
        ("terminal_bool_str_no", ("terminal", "streamed"), '"no"', "bool_type:streamed"),
        ("terminal_bool_str_f", ("terminal", "streamed"), '"f"', "bool_type:streamed"),
        ("padded_route_type", ("terminal", "route_type"), '" chat.completions "', "literal_error:route_type"),
    ):
        dotted = ".".join(path)
        _add_parse(f"refused:coercion:{label}", expected_cause,
                   f"raw JSON value coercion at {dotted} -> {raw_json_value}",
                   f"strict Pydantic rejects coercion {label} at {dotted} ({expected_cause})",
                   raw_body=_mutate_single_json_location(base.body, path, raw_json_value))

    # Verify-stage refusals (401 ticket/binding errors and 400 snapshot hash mismatch).
    _add_verify("refused:wrong_key_ticket", "signature",
                "settlement_ticket signed by untrusted Ed25519 key with same kid",
                "detached_jws.verify rejects untrusted Ed25519 signature",
                body=_with_ticket(other_signer.sign(base_claims, base_claims["iat"])))
    future_claims = {**base_claims, "iat": NOW + 60, "exp": NOW + 360}
    _add_verify("refused:future_ticket", "ticket lookup validity",
                f"settlement_ticket iat={NOW + 60} > NOW ({NOW})",
                "verify_lookup_ticket rejects future-issued ticket",
                body=_with_ticket(corpus_signer.sign(future_claims, future_claims["iat"])))
    _elig, skew_minus_61_ticket, _url = sign_ticket(
        authorization_id=AUTH_ID, workspace_id=WORKSPACE_ID, key_hash=KEY_ID,
        invocation_nonce=INVOCATION_NONCE, reservation_id=RESERVATION_ID,
        requested=billing.Eligibility(route_type="chat.completions", streamed=False),
        digest=base_claims["snapshot_hash"],
        runtime=CORPUS_FIXTURE.build_signing_runtime(),
        settings=CORPUS_FIXTURE.build_settings(),
        now=NOW + 61,
    )
    _add_verify("refused:ticket_clock_offset_minus_61", "ticket lookup validity",
                f"ticket issued at NOW + 61 (issue-relative clock offset -61s, iat={NOW + 1} > NOW)",
                "verify_lookup_ticket rejects ticket issued 61s ahead of verifier clock",
                body=_with_ticket(skew_minus_61_ticket))
    _add_verify("refused:ticket_decide_streamed", "decide must not be streamed",
                "settlement_ticket claims route_type='decide' with streamed=True",
                "TicketClaims.decide_is_not_streamed rejects decide with streamed=True",
                body=_with_ticket(_sign_raw_jws_claims(
                    corpus_signer, {**base_claims, "route_type": "decide", "streamed": True}
                )))
    bad_binding = _copy()
    bad_binding["terminal"]["workspace_id"] = "ws-other"
    _add_verify("refused:terminal_binding_mismatch", "terminal binding",
                "terminal.workspace_id='ws-other' != claims.workspace_id",
                "handler.verify rejects terminal field diverging from ticket claims", body=bad_binding)
    wrong_kind_case = build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, kind="refund", mode="async", tag="wrong_kind_base"
    )
    _add_verify("refused:wrong_terminal_kind", "terminal binding",
                "terminal.terminal_kind='refund' sent to kind='settle'",
                "handler.verify rejects terminal.terminal_kind != kind",
                body=copy.deepcopy(wrong_kind_case.body), kind="settle")
    obs_route = _copy()
    obs_route["observed"]["route_type"] = "responses"
    _add_verify("refused:observed_route_binding_mismatch", "terminal binding",
                "observed.route_type='responses' != claims.route_type ('chat.completions')",
                "handler.verify rejects observed.route_type != claims.route_type", body=obs_route)
    obs_stream = _copy()
    obs_stream["observed"]["streamed"] = True
    _add_verify("refused:observed_stream_binding_mismatch", "terminal binding",
                "observed.streamed=True != claims.streamed (False)",
                "handler.verify rejects observed.streamed != claims.streamed", body=obs_stream)
    bad_hash = _copy()
    bad_hash["billing_snapshot"]["candidates"][0]["rates"]["input_micro_per_million"] += 1
    _add_verify("refused:snapshot_hash_mismatch", "snapshot_hash_mismatch",
                "billing_snapshot candidate input rate mutated (+1) after signing",
                "handler.verify rejects billing_snapshot whose canonical_hash differs from claims.snapshot_hash",
                body=bad_hash, status=400)

    # Pre-count authority unavailability (200 sync_required, not_eligible, 0 count calls).
    for auth_tag, fx, auth_cause, auth_mut in (
        ("refused:authority:no_runtime", HandlerFixture.no_runtime(), "no_runtime",
         "runtime=None before verify (pre-count sync_required not_eligible)"),
        ("refused:authority:no_signer", HandlerFixture.no_signer(), "no_signer",
         "runtime.signer=None before verify (pre-count sync_required not_eligible)"),
    ):
        cases.append(_authority_refusal(
            body=_copy(), fixture=fx, cause=auth_cause, mutation=auth_mut,
            reason=f"async_settle_handler._handle returns 200 sync_required (not_eligible) for {auth_cause}",
            tag=auth_tag,
        ))

    # Additional wire decoding and outer-shape refusals.
    _add_parse("refused:wire:invalid_json", "json_decode_error", "truncated invalid JSON syntax b'{'",
               "strict_json_loads rejects malformed JSON syntax", raw_body=b"{")
    _add_parse("refused:wire:nul_byte", "invalid_encoding", "raw NUL byte (0x00) appended to wire bytes",
               "strict_json_loads rejects raw NUL bytes", raw_body=compact_base.encode("utf-8") + b"\x00")
    _add_parse("refused:wire:invalid_utf8", "invalid_encoding", "invalid UTF-8 lead byte (0xFF) prefix on wire bytes",
               "strict_json_loads rejects invalid UTF-8 bytes", raw_body=b"\xff" + compact_base.encode("utf-8"))
    _add_parse("refused:outer_non_dict", "outer shape", "top-level JSON array [] instead of object",
               "handler.parse rejects non-dict outer JSON value", raw_body=b"[]")
    non_str_ticket = _copy()
    non_str_ticket["settlement_ticket"] = 123
    _add_parse("refused:outer_ticket_non_string", "outer shape", "outer settlement_ticket=123 (non-string)",
               "handler.parse rejects non-string settlement_ticket", body=non_str_ticket)

    # BillingSnapshot and Candidate model-validator refusals.
    cand0 = copy.deepcopy(base.body["billing_snapshot"]["candidates"][0])
    sample_rates = copy.deepcopy(cand0["rates"])
    cand_a = {**copy.deepcopy(cand0), "endpoint_id": f"{INCLUDES_CACHE_ENDPOINT_ID}-a"}
    cand_b = {**copy.deepcopy(cand0), "endpoint_id": f"{INCLUDES_CACHE_ENDPOINT_ID}-b"}
    for tag, cause, mut, mod_fn in (
        ("refused:snapshot:duplicate_candidate", "candidates must be unique and sorted by endpoint_id",
         "billing_snapshot.candidates contains duplicate endpoint_id",
         lambda b: b["billing_snapshot"].__setitem__("candidates", [copy.deepcopy(cand0), copy.deepcopy(cand0)])),
        ("refused:snapshot:unsorted_candidates", "candidates must be unique and sorted by endpoint_id",
         "billing_snapshot.candidates out of ascending endpoint_id order",
         lambda b: b["billing_snapshot"].__setitem__("candidates", [copy.deepcopy(cand_b), copy.deepcopy(cand_a)])),
        ("refused:candidate:request_fee", "request_fee", "billing_snapshot.candidates[0].request_fee_micro=1",
         lambda b: b["billing_snapshot"]["candidates"][0].__setitem__("request_fee_micro", 1)),
        ("refused:candidate:wrong_prompt_convention", "unsupported prompt convention for adapter",
         "billing_snapshot.candidates[0].prompt_convention='excludes_cache' for includes_cache provider",
         lambda b: b["billing_snapshot"]["candidates"][0].__setitem__("prompt_convention", "excludes_cache")),
        ("refused:candidate:unbounded_tier_not_last", "unbounded tier must be last",
         "unbounded tier (max_prompt_tokens=None) followed by bounded tier",
         lambda b: b["billing_snapshot"]["candidates"][0].__setitem__("tiers", [
             {"max_prompt_tokens": None, "rates": copy.deepcopy(sample_rates)},
             {"max_prompt_tokens": 200_000, "rates": copy.deepcopy(sample_rates)},
         ])),
        ("refused:candidate:decreasing_tier_boundaries", "tier boundaries must increase",
         "tier boundaries [200_000, 100_000] decrease",
         lambda b: b["billing_snapshot"]["candidates"][0].__setitem__("tiers", [
             {"max_prompt_tokens": 200_000, "rates": copy.deepcopy(sample_rates)},
             {"max_prompt_tokens": 100_000, "rates": copy.deepcopy(sample_rates)},
         ])),
    ):
        b = _copy()
        mod_fn(b)
        _add_parse(tag, cause, mut, f"BillingSnapshot/Candidate validator rejects {mut}", body=b)

    # JWS structure, header, and payload decoding refusals (all reachable JWSError reasons).
    valid_header_bytes = canonical({"alg": "EdDSA", "kid": TICKET_KID, "typ": TYP})
    valid_payload_bytes = canonical(base_claims)
    b64_payload = b64encode(valid_payload_bytes)
    dummy_sig = b64encode(b"0" * 64)
    dup_key_hdr = f'{{"alg":"EdDSA","alg":"EdDSA","kid":"{TICKET_KID}","typ":"{TYP}"}}'.encode("ascii")
    non_canon_hdr = f'{{"typ":"{TYP}","alg":"EdDSA","kid":"{TICKET_KID}"}}'.encode("ascii")
    for label, token, jws_cause, jws_mut in (
        ("compact", "", "compact", "empty settlement_ticket string"),
        ("base64", f"!!!.{b64_payload}.{dummy_sig}", "base64", "invalid base64url in JWS header"),
        ("json", f"{b64encode(b'{bad')}.{b64_payload}.{dummy_sig}", "json", "malformed JSON in JWS header"),
        ("duplicate_key", f"{b64encode(dup_key_hdr)}.{b64_payload}.{dummy_sig}", "duplicate_key", "duplicate key 'alg' in JWS header"),
        ("fields", f"{b64encode(canonical({'alg': 'EdDSA', 'kid': TICKET_KID}))}.{b64_payload}.{dummy_sig}", "fields", "missing 'typ' field in JWS header"),
        ("string", f"{b64encode(canonical({'alg': '', 'kid': TICKET_KID, 'typ': TYP}))}.{b64_payload}.{dummy_sig}", "string", "empty string 'alg' in JWS header"),
        ("canonical_header", f"{b64encode(non_canon_hdr)}.{b64_payload}.{dummy_sig}", "canonical_header", "non-canonical key order in JWS header"),
        ("algorithm", f"{b64encode(canonical({'alg': 'HS256', 'kid': TICKET_KID, 'typ': TYP}))}.{b64_payload}.{dummy_sig}", "algorithm", "unsupported alg='HS256' in JWS header"),
        ("type", f"{b64encode(canonical({'alg': 'EdDSA', 'kid': TICKET_KID, 'typ': 'wrong-typ'}))}.{b64_payload}.{dummy_sig}", "type", "wrong typ='wrong-typ' in JWS header"),
        ("key", f"{b64encode(canonical({'alg': 'EdDSA', 'kid': 'unknown-kid', 'typ': TYP}))}.{b64_payload}.{dummy_sig}", "key", "unknown kid='unknown-kid' in JWS header"),
        ("integer", _sign_raw_jws_claims(corpus_signer, {**base_claims, "epoch": -1}), "integer", "negative integer epoch=-1 in signed JWS payload"),
    ):
        _add_verify(f"refused:jws:{label}", jws_cause, jws_mut,
                    f"detached_jws.verify rejects {jws_mut} (JWSError({jws_cause!r}))", body=_with_ticket(token))

    # Additional TicketClaims version-type and verify_lookup_ticket validity refusals.
    _add_verify("refused:ticket:snapshot_version_bool", "unknown price version",
                "signed ticket claim snapshot_version=True (bool for int version)",
                "Frozen.integer_versions rejects non-int TicketClaims.snapshot_version",
                body=_with_ticket(_sign_raw_jws_claims(corpus_signer, {**base_claims, "snapshot_version": True})))
    for label, token, mut in (
        ("non_canonical_payload", _sign_raw_jws_bytes(corpus_signer, valid_header_bytes, b" " + valid_payload_bytes),
         "signed JWS payload with leading space (non-canonical JSON bytes)"),
        ("wrong_iss", _sign_raw_jws_claims(corpus_signer, {**base_claims, "iss": "other-issuer"}),
         "signed ticket claim iss='other-issuer' != trusted key iss"),
        ("wrong_aud", _sign_raw_jws_claims(corpus_signer, {**base_claims, "aud": "other-audience"}),
         "signed ticket claim aud='other-audience' != trusted key aud"),
        ("non_positive_ttl", _sign_raw_jws_claims(corpus_signer, {**base_claims, "exp": base_claims["iat"]}),
         "signed ticket claim exp == iat (non-positive TTL)"),
        ("ttl_exceeds_max", _sign_raw_jws_claims(corpus_signer, {**base_claims, "exp": base_claims["iat"] + 301}),
         "signed ticket claim exp - iat = 301 (> 300s max TTL)"),
        ("zero_epoch", _sign_raw_jws_claims(corpus_signer, {**base_claims, "epoch": 0}),
         "signed ticket claim epoch=0 (< 1)"),
        ("generation_id_mismatch", _sign_raw_jws_claims(corpus_signer, {**base_claims, "generation_id": "gen-other"}),
         "signed ticket claim generation_id != generation_id_for_authorization(authorization_id)"),
    ):
        _add_verify(f"refused:ticket:{label}", "ticket lookup validity", mut,
                    f"verify_lookup_ticket rejects {mut}", body=_with_ticket(token))

    # Literal schema maxima refusals that do not move with production (candidates 65, tiers 65,
    # Identity 513, invocation_nonce 65). Each carries a valid signed ticket for its payload so
    # raising the production schema limit changes the real handler outcome as well as parse().
    def _resign_parse_boundary(body_dict: dict[str, Any], *, raw_claims: bool = False) -> dict[str, Any]:
        snap_bytes = json.dumps(
            body_dict["billing_snapshot"], sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode("ascii")
        snap_hash = hashlib.sha256(snap_bytes).hexdigest()
        body_dict["terminal"]["snapshot_hash"] = snap_hash
        claims = {**base_claims, "snapshot_hash": snap_hash, "invocation_nonce": body_dict["terminal"]["invocation_nonce"]}
        body_dict["settlement_ticket"] = (
            _sign_raw_jws_claims(corpus_signer, claims) if raw_claims else corpus_signer.sign(claims, NOW)
        )
        return body_dict

    cands_65 = [{**copy.deepcopy(cand0), "endpoint_id": f"{INCLUDES_CACHE_ENDPOINT_ID}-c{i:02d}"} for i in range(65)]
    b_cands_65 = _copy()
    b_cands_65["billing_snapshot"]["candidates"] = cands_65
    b_cands_65["terminal"]["selected_endpoint"] = cands_65[0]["endpoint_id"]
    _add_parse("refused:boundary:candidates_65", "too_long:candidates",
               "billing_snapshot.candidates has literal 65 elements (> 64 limit)",
               "BillingSnapshot.candidates rejects literal 65 candidates (too_long)", body=_resign_parse_boundary(b_cands_65))

    b_tiers_65 = _copy()
    b_tiers_65["billing_snapshot"]["candidates"][0]["tiers"] = [
        {"max_prompt_tokens": (i + 1) * 1_000, "rates": copy.deepcopy(sample_rates)} for i in range(64)
    ] + [{"max_prompt_tokens": None, "rates": copy.deepcopy(sample_rates)}]
    _add_parse("refused:boundary:tiers_65", "too_long:candidates.0.tiers",
               "billing_snapshot.candidates[0].tiers has literal 65 elements (> 64 limit)",
               "Candidate.tiers rejects literal 65 tiers (too_long)", body=_resign_parse_boundary(b_tiers_65))

    ep_513 = _endpoint_id_of_len(513)
    b_id_513 = _copy()
    b_id_513["billing_snapshot"]["candidates"][0]["endpoint_id"] = b_id_513["terminal"]["selected_endpoint"] = ep_513
    _add_parse("refused:boundary:identity_endpoint_513", "string_too_long:candidates.0.endpoint_id",
               "selected candidate endpoint_id has literal 513 chars (> 512 Identity limit)",
               "Identity rejects literal 513-char endpoint_id at parse (string_too_long)", body=_resign_parse_boundary(b_id_513))

    b_nonce_65 = _copy()
    b_nonce_65["terminal"]["invocation_nonce"] = "nonce-" + "a" * 59
    _add_parse("refused:boundary:nonce_65", "string_too_long:invocation_nonce",
               "terminal.invocation_nonce has literal 65 chars (> 64 limit)",
               "TerminalEnvelope.invocation_nonce rejects literal 65-char nonce at parse (string_too_long)",
               body=_resign_parse_boundary(b_nonce_65, raw_claims=True))

    key_65 = "key-" + "a" * 61
    b_key_65 = _copy()
    b_key_65["terminal"]["key_id"] = key_65
    b_key_65["settlement_ticket"] = _sign_raw_jws_claims(corpus_signer, {**base_claims, "key_id": key_65})
    _add_verify("refused:boundary:ticket_key_id_65", "string_too_long:key_id",
                "ticket claims and terminal key_id have literal 65 chars (> 64 NativeIdentity limit)",
                "TicketClaims.key_id rejects literal 65-char key_id at verify (string_too_long)",
                body=b_key_65)

    # Remaining Pydantic field and container constraints across all parse and verify models.
    _append_schema_constraint_refusals(cases, base_body=base.body, base_claims=base_claims)
    return cases


def _extract_api_error(exc: HTTPException) -> tuple[str, str]:
    detail: Any = exc.detail
    if not isinstance(detail, dict) or not isinstance(detail.get("error"), dict):
        raise AssertionError(f"unexpected HTTPException detail shape: {detail!r}")
    err = detail["error"]
    return str(err["type"]), str(err["message"])


def check_refused_case(
    case: RefusedCase,
    *,
    fixture: HandlerFixture | HandoffFixtureName | None = None,
    now: int = NOW,
) -> tuple[PreCountStage, int, str, str, str]:
    """Run real `parse`, authority check, and `verify` on a pre-count `RefusedCase`.

    Returns `(stage, status_code, error_type_or_status, error_message_or_reason, cause)`.
    Raises `AssertionError` if the case passes all pre-count checks unexpectedly.
    """
    resolved_fixture = case.fixture if fixture is None else _resolve_fixture(fixture)
    resolved_runtime: Runtime | None = resolved_fixture.build_optional_runtime()
    raw = case.wire_bytes()
    try:
        parsed = handler.parse(raw)
    except HTTPException as exc:
        err_type, err_msg = _extract_api_error(exc)
        return "parse", exc.status_code, err_type, err_msg, cause_label(exc.__cause__)
    if resolved_runtime is None or resolved_runtime.signer is None:
        resp = handler.sync_required("not_eligible")
        payload = json.loads(bytes(resp.body))
        return (
            "authority",
            resp.status_code,
            str(payload["data"]["acceptance"]["status"]),
            str(payload["data"]["reason"]),
            "no_runtime" if resolved_runtime is None else "no_signer",
        )
    try:
        handler.verify(parsed, resolved_runtime, case.kind, now)
    except HTTPException as exc:
        err_type, err_msg = _extract_api_error(exc)
        cause = cause_label(exc.__cause__)
        if not cause and exc.status_code == 400:
            cause = "snapshot_hash_mismatch"
        return "verify", exc.status_code, err_type, err_msg, cause
    raise AssertionError(f"pre-count refused case {case.tag!r} unexpectedly passed parse and verify")
