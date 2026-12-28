"""Recorded real-handler answers for the async-v1 terminal corpus.

Boundary:
- Guaranteed: any change (in source, Settings, validators, libraries or
  fixtures) that alters a recorded field for any emitted case, replayed state
  scenario or deferred storage fault fails the test, and the checked-in record
  changes only with a reviewed `--write`.
- Not guaranteed: behaviour on requests no case sends, which is covered by
  adding cases and in production by the shape-signature gap check described in
  docs/design/fast-admission-terminals.md section 8.1 ("The corpus").

Regenerate after an intentional, reviewed change:

    PYTHONPATH=src .venv/bin/python -m tests.terminal_corpus.async_v1_answers --write
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import base64
import datetime as dt
import functools
import hashlib
import inspect
import json
import logging
import os
import sys
import threading
import time
import uuid
import weakref
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import MISSING as _DC_MISSING
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from types import CodeType, FrameType, FunctionType, MethodType, SimpleNamespace
from typing import Any, Generic, Literal, TypeVar
from unittest.mock import NonCallableMock

import httpx
from fastapi import HTTPException
from google.api_core.exceptions import ServiceUnavailable, Unknown
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request

from tests.fakes import spanner as fake_spanner
from tests.fakes.spanner import (
    FakeAlreadyExists,
    FakeCommit,
    FakeSpannerDatabase,
    _FakeBatch,
    _FakeTransaction,
    make_fake_store,
)
from tests.settle_budget_clock import pinned_settle_handler_budgets
from tests.terminal_corpus import _async_v1_test_helpers, async_v1, async_v1_refused
from tests.terminal_corpus._async_v1_test_helpers import (
    _patch_attr,
    _swap_store,
    observe_count_point,
    prepare_store_for_counted_case,
    setup_invoke,
)
from trusted_router import (
    acquisition,
    async_settle_fence,
    spend_windows,
    stage_d,
    storage_gcp,
    storage_gcp_async_settle,
    storage_gcp_authorize,
    storage_gcp_counter_dml,
    storage_gcp_credit_debt,
    storage_gcp_generation_records,
    storage_gcp_generations,
    storage_gcp_io,
    storage_gcp_leased_key_usage,
    storage_gcp_request_records,
    storage_gcp_settle_outbox,
    storage_models,
)
from trusted_router import billing_snapshot as billing
from trusted_router import config as tr_config
from trusted_router.app_markup_billing import (
    APP_MARKUP_APP_ID_SETTLE_FIELD,
    APP_MARKUP_OWNER_SETTLE_FIELD,
    APP_MARKUP_PAYOUT_SETTLE_FIELD,
    app_markup_microdollars_from_charge,
    app_markup_owner_share_microdollars,
    app_markup_payout_event_id,
)
from trusted_router.async_settle_ticket import verify_lookup_ticket
from trusted_router.config import Settings
from trusted_router.custom_model_billing import (
    USER_MODEL_ID_SETTLE_FIELD,
    USER_MODEL_OWNER_SETTLE_FIELD,
    USER_MODEL_PAYOUT_SETTLE_FIELD,
    owner_share_microdollars,
    user_model_payout_event_id,
)
from trusted_router.custom_model_markup_billing import (
    CUSTOM_MODEL_MARKUP_CHARGE_SETTLE_FIELD,
    CUSTOM_MODEL_MARKUP_ID_SETTLE_FIELD,
    CUSTOM_MODEL_MARKUP_OWNER_SETTLE_FIELD,
    CUSTOM_MODEL_MARKUP_PAYOUT_SETTLE_FIELD,
    custom_model_markup_owner_share_microdollars,
    custom_model_markup_payout_event_id,
)
from trusted_router.routes.internal import gateway as internal_gateway
from trusted_router.services import async_settle as async_settle_service
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import (
    async_settle_memory,
    fastpath_frontdoor,
    fastpath_settle,
    refill_followups,
    settle_followups,
    settle_outbox_apply,
    settle_outbox_drain,
    settle_outbox_worker,
    shape_counts,
)
from trusted_router.services.async_settle import Admission, DrainHealth, parse_health_record
from trusted_router.services.async_settle_memory import MemoryHandoff
from trusted_router.storage_custom_models import normalize_user_provided_model_id
from trusted_router.storage_errors import StoreUnavailable
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_gcp_analytics_outbox import (
    SpannerAnalyticsOutbox,
    analytics_outbox_shard,
)
from trusted_router.storage_gcp_async_settle import ReservationNotOpen
from trusted_router.storage_gcp_counters import (
    CREDIT_BALANCE_COLUMNS,
    CREDIT_BALANCE_TABLE,
    KEY_LIMIT_TABLE,
    credit_balance_seed_rows,
    key_usage_shard_count,
    leased_key_usage_shard,
    partition_key_limit,
)
from trusted_router.storage_gcp_generations import SpannerGenerations
from trusted_router.storage_gcp_operational_analytics_outbox import (
    SpannerOperationalAnalyticsOutbox,
    operational_analytics_shard,
)
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
from trusted_router.storage_gcp_user_models import (
    _USER_MODEL_SLOT_KIND,
    SpannerUserProvidedModels,
    _user_model_slot_id,
)
from trusted_router.synthetic import alerts as synthetic_alerts
from trusted_router.types import UsageType

ANSWERS_PATH = Path(__file__).with_name("async_v1_answers.jsonl")
BODY_HASH_THRESHOLD = 512
REGENERATE_COMMAND = (
    "PYTHONPATH=src .venv/bin/python -m tests.terminal_corpus.async_v1_answers --write"
)

# Reviewed table of fields normalized before comparison. Every varying input
# (wall time, storage utcnow/_iso_now, spend-window utcnow, authorization
# created_at, monotonic handoff budget clock, ticket key material,
# authorization/reservation/key ids, admission and memory clocks, and
# acquisition usage-check state) is pinned at its source. Response JSON bodies and settle_body payloads are compared
# canonically as structured JSON while exact raw wire bytes/strings are hashed;
# commit-time retention timestamps stamped via datetime.now(UTC) in
# settle_outbox_apply._apply_typed and credit balance debt-marker updated_at
# timestamps stamped via datetime.now(UTC) in storage_gcp_counter_dml are
# verified for type and commit-time window separately and recorded as presence
# booleans.
NORMALIZED_FIELDS: dict[str, str] = {
    "body": "parsed JSON compared canonically with sorted keys; exact raw bytes hashed in body_raw_sha256",
    "memory_intent.settle_body": (
        "parsed JSON compared canonically with sorted keys; "
        "exact raw string hashed in memory_intent.settle_body_raw_sha256"
    ),
    "outbox_row.settle_body": (
        "parsed JSON compared canonically with sorted keys; "
        "exact raw string hashed in outbox_row.settle_body_raw_sha256"
    ),
    "enqueued_outbox_row.settle_body": (
        "parsed JSON compared canonically with sorted keys when a handler-owned pending intent is overwritten "
        "before extraction; exact raw string hashed in enqueued_outbox_row.settle_body_raw_sha256"
    ),
    "front_door_requests.full": (
        "base64-decoded JSON compared canonically with sorted keys; "
        "exact decoded bytes hashed in full_raw_sha256"
    ),
    "front_door_requests.money": (
        "base64-decoded JSON compared canonically with sorted keys; "
        "exact decoded bytes hashed in money_raw_sha256"
    ),
    "authorization.terminal_at": "commit timestamp recorded as presence boolean terminal_at_set",
    "reservation.terminal_at": "commit timestamp recorded as presence boolean terminal_at_set",
    "reservation.credit_updated_at": (
        "credit balance commit timestamp recorded as presence boolean credit_updated_at_set "
        "and touched credit_shards[*].updated_at_set"
    ),
    "reservation.workspace_updated_at": (
        "workspace billing pause update timestamp recorded as presence boolean workspace_updated_at_set"
    ),
    "generation.terminal_at": "commit timestamp recorded as presence boolean terminal_at_set",
    "replaced_generations.terminal_at": (
        "commit timestamp of an overwritten generation write recorded as presence boolean terminal_at_set"
    ),
    "independent_records.generations.terminal_at": (
        "commit timestamp of an independent or unrelated worker generation recorded as presence boolean terminal_at_set"
    ),
    "replaced_outbox_rows.settle_body": (
        "parsed JSON compared canonically with sorted keys when a non-enqueue owned outbox write is "
        "overwritten before extraction; exact raw string hashed in replaced_outbox_rows.settle_body_raw_sha256"
    ),
    "sibling_outbox_changes.settle_body": (
        "parsed JSON compared canonically with sorted keys for before and after rows of sibling intents "
        "touched on the target authorization; exact raw string hashed in settle_body_raw_sha256"
    ),
    "legacy_records.body": (
        "parsed legacy tr_entities JSON body compared canonically with sorted keys; "
        "exact raw string hashed in body_raw_sha256"
    ),
    "legacy_records.updated_at": (
        "legacy tr_entities commit timestamp recorded as presence boolean updated_at_set"
    ),
    "reservation.post_booking_credit_shards.updated_at": (
        "post-booking credit balance commit timestamp recorded as presence boolean updated_at_set "
        "when a later independent commit overwrites credit shards"
    ),
}

_MISSING: Any = object()
_LEAD_KEYS: tuple[str, ...] = ("id", "group", "status", "handoff", "booked_by")
_RESOLVED_OUTBOX_STATUSES: frozenset[str] = frozenset({"done", "release_approved"})

MAX_DIFF_CASES = 20
MAX_DIFF_FIELDS_PER_CASE = 10
MAX_DIFF_LINES = 80
MAX_DIFF_ADDED_REMOVED = 20
MAX_DIFF_VALUE_CHARS = 120


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _sort_nested(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _sort_nested(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [_sort_nested(item) for item in value]
    return value


def _order_record(rec: Mapping[str, Any]) -> dict[str, Any]:
    """Order record keys with id, group, status, handoff, booked_by first, then sorted keys."""
    ordered: dict[str, Any] = {}
    for key in _LEAD_KEYS:
        if key in rec:
            ordered[key] = _sort_nested(rec[key])
    for key in sorted(rec):
        if key not in ordered:
            ordered[key] = _sort_nested(rec[key])
    return ordered


def _serialize_record(rec: Mapping[str, Any]) -> str:
    return json.dumps(_order_record(rec), sort_keys=False, separators=(",", ":"))


def _pinned_dt_module(pinned_dt: dt.datetime) -> Any:
    """Build a minimal `datetime` module double whose `datetime.now()` returns `pinned_dt`."""
    def _now(tz: dt.tzinfo | None = None) -> dt.datetime:
        return pinned_dt if tz is None else pinned_dt.astimezone(tz)

    return SimpleNamespace(
        datetime=SimpleNamespace(
            now=_now,
            fromisoformat=dt.datetime.fromisoformat,
            fromtimestamp=dt.datetime.fromtimestamp,
        ),
        UTC=dt.UTC,
        timezone=dt.timezone,
        timedelta=dt.timedelta,
    )


@contextmanager
def _pinned_wall_time(now: int) -> Iterator[None]:
    now_f = float(now)
    pinned_dt = dt.datetime.fromtimestamp(now, dt.UTC)
    pinned_iso = pinned_dt.isoformat().replace("+00:00", "Z")
    with (
        _patch_attr(time, "time", lambda: now_f),
        _patch_attr(storage_models, "utcnow", lambda: pinned_dt),
        _patch_attr(spend_windows, "utcnow", lambda: pinned_dt),
        _patch_attr(storage_gcp_authorize, "utcnow", lambda: pinned_dt),
        _patch_attr(storage_gcp_async_settle, "_iso_now", lambda: pinned_iso),
        _patch_attr(storage_gcp_settle_outbox, "_iso_now", lambda: pinned_iso),
        _patch_attr(settle_outbox_drain, "dt", _pinned_dt_module(pinned_dt)),
    ):
        yield


class _RecordingRefillFollowUps(refill_followups.RefillFollowUps):
    """Isolated RefillFollowUps subclass that records note calls without touching globals."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []

    def note(self, workspace_id: str | None, authorization_id: str | None) -> None:
        self.calls.append({"workspace_id": workspace_id, "authorization_id": authorization_id})
        super().note(workspace_id, authorization_id)

    def note_unplaced(self, authorization_id: str | None) -> None:
        self.calls.append({"unplaced_authorization_id": authorization_id})
        super().note_unplaced(authorization_id)


class _RecordingSettleFollowUps(settle_followups.SettleFollowUps):
    """Isolated SettleFollowUps subclass that records note calls without touching globals."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []
        self.invalid_milestones: list[tuple[str, str]] = []

    def note(
        self, key_hash: str | None, workspace_id: str | None, authorization_id: str | None,
        *, milestone: tuple[str, str] | None = None,
    ) -> None:
        recorded_milestone: list[str] | None = None
        if milestone is not None:
            if (
                type(milestone) is tuple
                and len(milestone) == 2
                and type(milestone[0]) is str
                and type(milestone[1]) is str
            ):
                recorded_milestone = [milestone[0], milestone[1]]
            else:
                self.invalid_milestones.append((type(milestone).__name__, repr(milestone)))
        self.calls.append({
            "key_hash": key_hash, "workspace_id": workspace_id, "authorization_id": authorization_id,
            "milestone": recorded_milestone,
        })
        super().note(key_hash, workspace_id, authorization_id, milestone=milestone)


@contextmanager
def _observe_followups(
    *,
    defer_milestone_workspaces: Sequence[str] = (),
) -> Iterator[dict[str, list[dict[str, Any]]]]:
    """Install fresh isolated follow-up collectors, suppress ops alerts, and restore globals on exit."""
    rec_refill, rec_settle = _RecordingRefillFollowUps(), _RecordingSettleFollowUps()

    def _no_ops_alert(*_args: Any, **_kwargs: Any) -> bool:
        return False

    with (
        _patch_attr(acquisition, "_usage_check_after", OrderedDict()),
        _patch_attr(refill_followups, "FOLLOW_UPS", rec_refill),
        _patch_attr(settle_followups, "SETTLE_FOLLOW_UPS", rec_settle),
        _patch_attr(settle_outbox_drain, "ops_alert", _no_ops_alert),
        _patch_attr(synthetic_alerts, "ops_alert", _no_ops_alert),
    ):
        for workspace_id in defer_milestone_workspaces:
            acquisition._defer_usage_check(workspace_id, 3600)
        yield {"refill": rec_refill.calls, "settle": rec_settle.calls}
    assert not rec_settle.invalid_milestones, (
        f"milestone must be a 2-tuple of str, got {rec_settle.invalid_milestones!r}"
    )


def _decode_settle_body(raw_body: Any, *, unresolved: bool, context: tuple[Any, ...]) -> tuple[Any, str | None]:
    """Decode `settle_body`, enforcing `str` before JSON decode and dict for unresolved intents."""
    if raw_body is _MISSING:
        assert not unresolved, (*context, "missing settle_body on unresolved intent")
        return _MISSING, None
    if raw_body is None:
        assert not unresolved, (*context, "null settle_body on unresolved intent")
        return None, None
    assert type(raw_body) is str, (*context, "settle_body must be str", type(raw_body), raw_body)
    raw_sha256 = hashlib.sha256(raw_body.encode("utf-8")).hexdigest()
    decoded = json.loads(raw_body)
    if unresolved:
        assert type(decoded) is dict, (*context, "unresolved settle_body must decode to dict", type(decoded))
    return decoded, raw_sha256


_COMMON_INTENT_FIELDS: tuple[str, ...] = (
    "authorization_id", "intent_kind", "settle_origin", "reservation_id", "actual_cost_micro",
    "selected_endpoint_id", "model_id", "selected_usage_type", "settle_body", "status", "attempts",
    "last_error", "lease_owner", "leased_until", "created_at", "next_attempt_at", "updated_at",
    "terminal_at", "async_version", "workspace_id", "snapshot_hash", "payload_hash",
    "auto_refill_workspace_id",
)
_OUTBOX_ONLY_COLUMNS: tuple[str, ...] = (
    "auto_refill_status", "auto_refill_attempts", "auto_refill_last_error", "auto_refill_lease_owner",
    "auto_refill_leased_until", "auto_refill_enqueued_at", "auto_refill_next_attempt_at",
    "auto_refill_updated_at", "auto_refill_terminal_at", "queue_shard",
)
_MEMORY_INTENT_FIELDS: tuple[str, ...] = _COMMON_INTENT_FIELDS
# The zero-reap readers change added no writable columns to tr_settle_outbox;
# unresolved_at is a stored generated column computed by Spanner and the fake.
_OUTBOX_ROW_COLUMNS: tuple[str, ...] = (*_COMMON_INTENT_FIELDS, *_OUTBOX_ONLY_COLUMNS)


def _extract_intent_fields(
    row: Any, fields: Sequence[str], *, is_mapping: bool, label: str
) -> dict[str, Any] | None:
    if row is None:
        return None
    status = row.get("status") if is_mapping else getattr(row, "status", None)
    auth_id = row.get("authorization_id") if is_mapping else getattr(row, "authorization_id", None)
    unresolved = status not in _RESOLVED_OUTBOX_STATUSES
    result: dict[str, Any] = {}
    for name in fields:
        val = (row[name] if name in row else _MISSING) if is_mapping else getattr(row, name, _MISSING)
        if name == "settle_body":
            decoded, raw_sha256 = _decode_settle_body(val, unresolved=unresolved, context=(label, auth_id, status))
            if decoded is not _MISSING:
                result["settle_body"] = decoded
            if raw_sha256 is not None:
                result["settle_body_raw_sha256"] = raw_sha256
        elif val is not _MISSING:
            result[name] = val
    return result


def _extract_memory_intent(mem_row: Any) -> dict[str, Any] | None:
    return _extract_intent_fields(mem_row, _MEMORY_INTENT_FIELDS, is_mapping=False, label="memory_intent")


def _extract_outbox_row(outbox_row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    return _extract_intent_fields(outbox_row, _OUTBOX_ROW_COLUMNS, is_mapping=True, label="outbox_row")


def _strict_same(left: Any, right: Any) -> bool:
    return type(left) is type(right) and left == right


def _assert_utc_timestamp_matches_iso(col_val: Any, payload_val: Any, *, context: tuple[Any, ...]) -> None:
    """Assert a typed UTC datetime column equals its ISO-8601 UTC payload string."""
    assert type(col_val) is dt.datetime and col_val.tzinfo is not None and col_val.utcoffset() == dt.timedelta(0), (*context, col_val)
    assert type(payload_val) is str and (payload_val.endswith("Z") or payload_val.endswith("+00:00")), (*context, payload_val)
    parsed = dt.datetime.fromisoformat(payload_val.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None and parsed.utcoffset() == dt.timedelta(0) and col_val == parsed, (*context, col_val, payload_val)


def _assert_utc_datetime_in_window(val: Any, low: dt.datetime, high: dt.datetime, *, context: tuple[Any, ...]) -> None:
    assert type(val) is dt.datetime and val.tzinfo is not None and val.utcoffset() == dt.timedelta(0), (*context, val)
    assert low <= val <= high, (*context, low, val, high)


def _snapshot_shared_retention(
    db: Any, auth_id: str | None, res_id: str | None,
) -> tuple[dict[str, Any], dict[tuple[str, str], str | None]]:
    shared = {
        "authorization": (
            db.gateway_authorizations[auth_id].get("terminal_at")
            if db is not None and auth_id is not None and auth_id in db.gateway_authorizations
            else None
        ),
        "reservation": (
            db.reservations[res_id].get("terminal_at")
            if db is not None and res_id is not None and res_id in db.reservations
            else None
        ),
    }
    outbox_statuses = (
        {(aid, ik): row.get("status") for (aid, ik), row in db.settle_outbox.items() if aid == auth_id}
        if db is not None and auth_id is not None
        else {}
    )
    return shared, outbox_statuses


def _snapshot_generation_retention(db: Any) -> dict[str, Any]:
    gens = getattr(db, "generation_records", None) if db is not None else None
    if not isinstance(gens, Mapping):
        return {}
    return {str(gid): row.get("terminal_at") for gid, row in gens.items()}


def _parse_utc_iso(val: Any, *, context: tuple[Any, ...]) -> dt.datetime:
    assert type(val) is str and (val.endswith("Z") or val.endswith("+00:00")), (*context, val)
    parsed = dt.datetime.fromisoformat(val.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None and parsed.utcoffset() == dt.timedelta(0), (*context, val)
    return parsed


def _assert_utc_iso_in_window(val: Any, low_iso: str, high_iso: str, *, context: tuple[Any, ...]) -> None:
    low = _parse_utc_iso(low_iso, context=context)
    cur = _parse_utc_iso(val, context=context)
    high = _parse_utc_iso(high_iso, context=context)
    assert low <= cur <= high, (*context, low_iso, val, high_iso)


def _assert_utc_datetime(val: Any, *, context: tuple[Any, ...]) -> None:
    assert type(val) is dt.datetime and val.tzinfo is not None and val.utcoffset() == dt.timedelta(0), (*context, val)


def _verify_commit_op_timestamp(
    ts_val: Any,
    commit: _ObservedCommit,
    *,
    commit_before: dt.datetime,
    commit_after: dt.datetime,
    context: tuple[Any, ...],
) -> None:
    if commit.op_kind in ("reap", "typed", "zero_reap_settle") and commit.op_now is not None:
        assert type(ts_val) is dt.datetime and ts_val == commit.op_now, (*context, ts_val, commit.op_now)
    elif commit.op_clock_window is not None:
        _assert_utc_datetime_in_window(
            ts_val, commit.op_clock_window[0], commit.op_clock_window[1], context=context,
        )
    else:
        _assert_utc_datetime_in_window(ts_val, commit_before, commit_after, context=context)


def _verify_outbox_row_clocks(
    commit: _ObservedCommit,
    post_row: Mapping[str, Any],
    *,
    ctx: tuple[Any, ...],
) -> None:
    if commit.owner in ("outbox_claim", "outbox_release_claim", "outbox_park"):
        if commit.outbox_iso_window is not None:
            _assert_utc_iso_in_window(
                post_row.get("updated_at"), commit.outbox_iso_window[0], commit.outbox_iso_window[1],
                context=(*ctx, "updated_at"),
            )
    elif commit.owner == "outbox_attach_refill":
        if commit.outbox_iso_window is not None:
            for col in ("auto_refill_enqueued_at", "auto_refill_updated_at"):
                if post_row.get(col) is not None:
                    _assert_utc_iso_in_window(
                        post_row.get(col), commit.outbox_iso_window[0], commit.outbox_iso_window[1],
                        context=(*ctx, col),
                    )
    elif commit.owner in ("outbox_claim_refill", "outbox_resolve_refill"):
        if commit.outbox_iso_window is not None and post_row.get("auto_refill_updated_at") is not None:
            _assert_utc_iso_in_window(
                post_row.get("auto_refill_updated_at"),
                commit.outbox_iso_window[0], commit.outbox_iso_window[1],
                context=(*ctx, "auto_refill_updated_at"),
            )
    elif commit.owner == "outbox_mark" or (
        commit.owner in (_FINALIZER_OWNERS | {"zero_reap_settle"}) and post_row.get("status") == "done"
    ):
        if commit.done_iso_window is not None and post_row.get("updated_at") is not None:
            _assert_utc_iso_in_window(
                post_row.get("updated_at"), commit.done_iso_window[0], commit.done_iso_window[1],
                context=(*ctx, "updated_at"),
            )


def _verify_retention_timestamps(
    db: Any, *, auth_id: str | None, res_id: str | None,
    commit_before: dt.datetime, commit_after: dt.datetime, case_id: str,
    commits: Sequence[_ObservedCommit],
    reap_timestamp: dt.datetime | None = None,
    reap_pass_timestamp: dt.datetime | None = None,
    reap_clock_window: tuple[dt.datetime, dt.datetime] | None = None,
    pre_shared_terminal_at: Mapping[str, Any] | None = None,
    pre_generation_terminal_at: Mapping[str, Any] | None = None,
    scope: _TargetScope | None = None,
) -> None:
    """Check retention `terminal_at` types, nullability, and writing-operation clock bindings.

    Spanner deletes terminal rows 30 days after `terminal_at` on
    tr_gateway_authorization, tr_reservation, and tr_settle_outbox
    (docs/spanner-reliability.md, scripts/deploy/migrate_request_retention.sh);
    pending, dead, and repairable rows keep `terminal_at` NULL so TTL cannot
    select them. Equivalence of the post-ALREADY_SETTLED missing-reservation
    guard in settle_outbox_apply._apply_typed holds within that 30-day retention
    lifetime (not for arbitrarily old retries beyond 30 days after terminal_at);
    dedicated deletion-between-reads controls belong in tests/test_settle_outbox_apply.py.
    """
    if db is None:
        return
    if reap_timestamp is not None:
        _assert_utc_datetime(reap_timestamp, context=(case_id, "reap_timestamp"))
        if reap_pass_timestamp is not None:
            assert _strict_same(reap_timestamp, reap_pass_timestamp), (
                case_id, "reap_timestamp differs from reaper pass now", reap_timestamp, reap_pass_timestamp,
            )
        if reap_clock_window is not None:
            _assert_utc_datetime_in_window(
                reap_timestamp, reap_clock_window[0], reap_clock_window[1], context=(case_id, "reap_timestamp"),
            )
    tracked_auth_ta: Any = pre_shared_terminal_at.get("authorization") if pre_shared_terminal_at is not None else _MISSING
    tracked_res_ta: Any = pre_shared_terminal_at.get("reservation") if pre_shared_terminal_at is not None else _MISSING
    tracked_gen_ta: dict[str, Any] | None = (
        dict(pre_generation_terminal_at) if pre_generation_terminal_at is not None else None
    )
    resolved_scope = _ensure_target_scope(scope, auth_id, res_id)
    prev_seq: int | None = None
    for commit in commits:
        if prev_seq is not None:
            assert commit.seq > prev_seq, (case_id, "commits out of sequence order", prev_seq, commit.seq)
        prev_seq = commit.seq
        if auth_id is not None and auth_id in commit.auth_changes and tracked_auth_ta is not _MISSING:
            assert _strict_same(commit.auth_changes[auth_id][0], tracked_auth_ta), (
                case_id, "authorization", "terminal_at changed between commits",
                tracked_auth_ta, commit.auth_changes[auth_id][0],
            )
        if res_id is not None and res_id in commit.res_changes and tracked_res_ta is not _MISSING:
            assert _strict_same(commit.res_changes[res_id][0], tracked_res_ta), (
                case_id, "reservation", "terminal_at changed between commits",
                tracked_res_ta, commit.res_changes[res_id][0],
            )
        touches_ret = (
            (auth_id is not None and auth_id in commit.auth_changes)
            or (res_id is not None and res_id in commit.res_changes)
            or any(resolved_scope.gen_id is None or gid == resolved_scope.gen_id for gid in commit.gen_rows)
            or any(aid == auth_id for aid, _ik in commit.done_outbox)
        )
        if commit.owner is None and not commit.independent:
            assert not touches_ret, (case_id, "unrecognized transaction wrote target retention rows", commit.seq)
        if not commit.independent and commit.owner is not None:
            is_unrelated = _is_unrelated_commit(commit, resolved_scope)
            if commit.op_kind in ("typed", "reap", "zero_reap_settle") and commit.op_now is not None and commit.op_clock_window is not None:
                _assert_utc_datetime_in_window(
                    commit.op_now, commit.op_clock_window[0], commit.op_clock_window[1],
                    context=(case_id, f"{commit.op_kind}_finalize", "now"),
                )
            if commit.done_outbox and commit.owner not in _RETENTION_DONE_OUTBOX_OWNERS:
                raise AssertionError((case_id, "unexpected owner wrote done_outbox", commit.owner, commit.seq))
            if commit.owner not in _RETENTION_RES_ID_MUTABLE_OWNERS:
                for ob_k, post_r in commit.outbox_post.items():
                    pre_r = commit.outbox_pre.get(ob_k)
                    if pre_r is not None:
                        assert _strict_same(pre_r.get("reservation_id"), post_r.get("reservation_id")), (
                            case_id, "outbox", ob_k, commit.owner, "reservation_id changed",
                            pre_r.get("reservation_id"), post_r.get("reservation_id"),
                        )
            for r_k, post_res in commit.res_post.items():
                pre_res = commit.res_pre.get(r_k)
                if pre_res is not None:
                    assert _strict_same(pre_res.get("authorization_id"), post_res.get("authorization_id")), (
                        case_id, "reservation", r_k, commit.owner, "authorization_id changed",
                        pre_res.get("authorization_id"), post_res.get("authorization_id"),
                    )
            done_ts_by_auth: dict[str, set[str]] = {}
            done_ts_by_res: dict[str, set[str]] = {}
            done_aids_by_res: dict[str, set[str]] = {}
            for (aid, ik), d_ta in commit.done_outbox.items():
                pre_row = commit.outbox_pre.get((aid, ik))
                post_row = commit.outbox_post.get((aid, ik))
                if pre_row is not None:
                    assert pre_row.get("status") == "pending", (
                        case_id, "outbox", (aid, ik), commit.owner, "non-pending row marked done", pre_row.get("status"),
                    )
                    ob_rid = pre_row.get("reservation_id")
                elif commit.owner == "typed_finalize" and post_row is not None:
                    # One-commit typed_finalize inserts a resolved row with no pre-update row.
                    ob_rid = post_row.get("reservation_id")
                else:
                    # Standalone outbox_mark and leased_finalize only update an existing row.
                    ob_rid = None
                if type(ob_rid) is str and ob_rid:
                    done_aids_by_res.setdefault(ob_rid, set()).add(aid)
                if d_ta is None:
                    continue
                ctx_d = (case_id, aid, ik, "outbox terminal_at")
                if commit.done_iso_window is not None:
                    _assert_utc_iso_in_window(d_ta, commit.done_iso_window[0], commit.done_iso_window[1], context=ctx_d)
                else:
                    _parse_utc_iso(d_ta, context=ctx_d)
                done_ts_by_auth.setdefault(aid, set()).add(d_ta)
                if type(ob_rid) is str and ob_rid:
                    done_ts_by_res.setdefault(ob_rid, set()).add(d_ta)
            ret_entries: list[tuple[str, str, tuple[Any, Any, bool, bool], set[str]]] = []
            if is_unrelated:
                for aid_k in sorted(commit.auth_changes):
                    ret_entries.append(("authorization", aid_k, commit.auth_changes[aid_k], done_ts_by_auth.get(aid_k, set())))
                for rid_k in sorted(commit.res_changes):
                    ret_entries.append(("reservation", rid_k, commit.res_changes[rid_k], set(done_ts_by_res.get(rid_k, ()))))
            else:
                target_done_ts = done_ts_by_auth.get(auth_id, set()) if auth_id is not None else set()
                if auth_id is not None and auth_id in commit.auth_changes:
                    ret_entries.append(("authorization", auth_id, commit.auth_changes[auth_id], target_done_ts))
                if res_id is not None and res_id in commit.res_changes:
                    ret_entries.append(("reservation", res_id, commit.res_changes[res_id], set(done_ts_by_res.get(res_id, ()))))
                if commit.owner in _OUTBOX_ROW_RETENTION_OWNERS:
                    for rid_k in sorted(commit.res_changes):
                        if rid_k != res_id:
                            ret_entries.append(("reservation", rid_k, commit.res_changes[rid_k], set(done_ts_by_res.get(rid_k, ()))))
            owner_arm_rids: frozenset[str] = frozenset()
            owner_clear_rids: frozenset[str] = frozenset()
            if commit.owner in _OUTBOX_ROW_RETENTION_OWNERS:
                if is_unrelated:
                    ret_auths = {k[0] for k in commit.done_outbox} | {k[0] for k in commit.outbox_post}
                elif auth_id is not None:
                    ret_auths = {auth_id}
                else:
                    ret_auths = set()
                arm_acc: set[str] = set()
                clear_acc: set[str] = set()
                for r_aid in ret_auths:
                    r_arm, r_clear = _outbox_retention_reservations(commit, r_aid)
                    arm_acc.update(r_arm)
                    clear_acc.update(r_clear)
                owner_arm_rids = frozenset(arm_acc)
                owner_clear_rids = frozenset(clear_acc)
            defer_auths: set[str] = set()
            defer_res: set[str] = set()
            if commit.owner == "outbox_park":
                for ob_k, post_r in commit.outbox_post.items():
                    pre_r = commit.outbox_pre.get(ob_k)
                    if pre_r is not None and pre_r.get("status") == "pending" and post_r.get("status") == "pending":
                        defer_auths.add(ob_k[0])
            elif commit.owner in _HANDLER_ENQUEUE_OWNERS:
                admit_ok = (
                    {
                        aid
                        for aid, settled, has_zr, has_gid in commit.zero_reap_admit_auth_states
                        if settled and has_zr and not has_gid
                    }
                    if commit.admit_zero_reap and commit.call_actor == "worker"
                    else set()
                )
                for ob_k, post_r in commit.outbox_post.items():
                    if ob_k not in commit.outbox_pre and post_r.get("status") in _OUTBOX_GUARD_STATUSES:
                        defer_auths.add(ob_k[0])
                        if ob_k[1] == "settle" and ob_k[0] in admit_ok:
                            post_rid = post_r.get("reservation_id")
                            if type(post_rid) is str and post_rid:
                                pre_res_row = commit.res_pre.get(post_rid)
                                if pre_res_row is None or pre_res_row.get("authorization_id") == ob_k[0]:
                                    defer_res.add(post_rid)
            elif commit.owner == "outbox_enqueue":
                for ob_k, post_r in commit.outbox_post.items():
                    pre_r = commit.outbox_pre.get(ob_k)
                    if (pre_r is None or pre_r.get("status") == "pending") and post_r.get("status") == "pending":
                        defer_auths.add(ob_k[0])
            elif commit.owner == "outbox_mark" and not commit.done_outbox:
                for ob_k, post_r in commit.outbox_post.items():
                    pre_r = commit.outbox_pre.get(ob_k)
                    if (
                        pre_r is not None
                        and pre_r.get("status") == "pending"
                        and post_r.get("status") in _OUTBOX_GUARD_STATUSES
                    ):
                        defer_auths.add(ob_k[0])
            for label, row_id, (pre_ta, post_ta, post_settled, guarded_after), done_ts_set in ret_entries:
                if not post_settled:
                    assert post_ta is None, (case_id, label, "unsettled row has terminal_at", post_ta)
                elif pre_ta is not None:
                    if post_ta is None:
                        ref_done_aids = done_aids_by_res.get(row_id) if label == "reservation" else None
                        done_guarded = (
                            bool(ref_done_aids and any(aid in commit.done_outbox_guarded_auths for aid in ref_done_aids))
                            if label == "reservation"
                            else row_id in commit.done_outbox_guarded_auths
                        )
                        if label == "reservation" and commit.owner in _OUTBOX_ROW_RETENTION_OWNERS:
                            can_clear = row_id in owner_clear_rids
                        elif commit.owner == "outbox_mark":
                            can_clear = done_guarded or (row_id in defer_auths)
                        elif commit.owner in _RETENTION_DEFER_OUTBOX_OWNERS:
                            can_clear = row_id in (defer_res if label == "reservation" else defer_auths)
                        elif commit.owner in ("leased_finalize", "zero_reap_settle"):
                            can_clear = done_guarded
                        elif commit.owner == "typed_finalize":
                            can_clear = done_guarded if commit.done_outbox else guarded_after
                        else:
                            can_clear = False
                        assert can_clear, (
                            case_id, label, "preexisting terminal_at cleared without outstanding sibling",
                            pre_ta, commit.owner,
                        )
                    else:
                        assert _strict_same(post_ta, pre_ta), (
                            case_id, label, "preexisting terminal_at changed", pre_ta, post_ta,
                        )
                elif post_ta is not None:
                    assert not guarded_after, (case_id, label, "terminal_at armed while sibling outstanding", post_ta)
                    if label == "reservation" and done_ts_set:
                        ref_done_aids = done_aids_by_res.get(row_id)
                        assert not (ref_done_aids and all(aid in commit.done_outbox_guarded_auths for aid in ref_done_aids)), (
                            case_id, label, "terminal_at armed while sibling outstanding", post_ta,
                        )
                    if label == "reservation" and commit.owner in _OUTBOX_ROW_RETENTION_OWNERS:
                        assert row_id in owner_arm_rids, (
                            case_id, label, row_id, commit.owner,
                            "armed unreferenced retention terminal_at on non-arming or outbox-bound owner",
                            post_ta,
                        )
                    if done_ts_set:
                        assert len(done_ts_set) == 1 and type(post_ta) is str and post_ta in done_ts_set, (
                            case_id, label, "newly armed terminal_at does not match resolving sibling",
                            post_ta, sorted(done_ts_set),
                        )
                    else:
                        has_legacy_auth = any(ek == "gateway_authorization" for ek, _ in commit.entity_post)
                        can_op_arm = (
                            (
                                commit.owner in _RETENTION_OP_CLOCK_ARM_OWNERS
                                and not (commit.owner == "typed_finalize" and commit.done_outbox and not has_legacy_auth)
                            )
                            or (
                                commit.owner == "leased_finalize"
                                and commit.leased_starts_retention
                                and not commit.done_outbox
                            )
                        )
                        if not can_op_arm:
                            raise AssertionError((
                                case_id, label, row_id, commit.owner,
                                "armed unreferenced retention terminal_at on non-arming or outbox-bound owner",
                                post_ta,
                            ))
                        _verify_commit_op_timestamp(
                            post_ta, commit, commit_before=commit_before, commit_after=commit_after,
                            context=(case_id, label, row_id, "terminal_at"),
                        )
            for gid, gen_row in commit.gen_rows.items():
                _verify_commit_op_timestamp(
                    gen_row.get("terminal_at"), commit, commit_before=commit_before, commit_after=commit_after,
                    context=(case_id, "generation", gid, "terminal_at"),
                )
        if auth_id is not None and auth_id in commit.auth_changes:
            tracked_auth_ta = commit.auth_changes[auth_id][1]
        if res_id is not None and res_id in commit.res_changes:
            tracked_res_ta = commit.res_changes[res_id][1]
        if tracked_gen_ta is not None:
            tracked_gen_ta.update({gid: row.get("terminal_at") for gid, row in commit.gen_rows.items()})
    for label, row, tracked_ta in (
        ("authorization", db.gateway_authorizations.get(auth_id) if auth_id is not None else None, tracked_auth_ta),
        ("reservation", db.reservations.get(res_id) if res_id is not None else None, tracked_res_ta),
    ):
        if row is None:
            continue
        ta = row.get("terminal_at")
        if row.get("settled") is not True:
            assert ta is None, (case_id, label, "unsettled row has terminal_at", ta)
        elif tracked_ta is not _MISSING and not _strict_same(ta, tracked_ta):
            if tracked_ta is not None and ta is None:
                raise AssertionError((case_id, label, "preexisting terminal_at cleared without commit", tracked_ta))
            raise AssertionError((case_id, label, "preexisting terminal_at changed", tracked_ta, ta))
    if db.generation_records and tracked_gen_ta is not None:
        for gen_id, gen_row in db.generation_records.items():
            assert str(gen_id) in tracked_gen_ta, (
                case_id, "generation", gen_id, "created without observed commit",
            )
            pre_gen_ta = tracked_gen_ta[str(gen_id)]
            gen_ta = gen_row.get("terminal_at")
            assert _strict_same(gen_ta, pre_gen_ta), (
                case_id, "generation", gen_id, "preexisting terminal_at changed", pre_gen_ta, gen_ta,
            )


_TRUST_EVENT_TABLE = "tr_trust_event"
_CREDIT_MOVEMENT_TABLE = "tr_credit_movement"
_EARNINGS_BALANCE_TABLE = "tr_earnings_balance"
_PAYOUT_TABLES: frozenset[str] = frozenset({_CREDIT_MOVEMENT_TABLE, _EARNINGS_BALANCE_TABLE})
_PAYOUT_OWNERS: frozenset[str] = frozenset({"typed_finalize", "reap_finalize"})
_PAYOUT_KINDS: dict[str, Callable[[str], str]] = {
    "app_markup_payout": app_markup_payout_event_id,
    "custom_model_payout": user_model_payout_event_id,
    "custom_model_markup_payout": custom_model_markup_payout_event_id,
}
_AUTH_PAYOUT_CONFIG_KEYS: tuple[str, ...] = (
    "app_id",
    "app_owner_user_id",
    "app_markup_basis_points",
    "custom_model_id",
    "custom_model_owner_user_id",
    "custom_model_markup_basis_points",
    "user_provided_model_id",
    "user_model_owner_user_id",
)
_AUTH_PAYOUT_CONFIG_FIELDS = {
    f.name: f for f in fields(storage_models.GatewayAuthorization) if f.name in _AUTH_PAYOUT_CONFIG_KEYS
}
assert set(_AUTH_PAYOUT_CONFIG_FIELDS) == set(_AUTH_PAYOUT_CONFIG_KEYS)


def _auth_payout_config_default(key: str) -> Any:
    field_def = _AUTH_PAYOUT_CONFIG_FIELDS[key]
    if field_def.default is not _DC_MISSING:
        return field_def.default
    if field_def.default_factory is not _DC_MISSING:
        return field_def.default_factory()
    raise AssertionError(f"GatewayAuthorization payout field {key!r} has no default")
_CREDIT_MOVEMENT_COLS: frozenset[str] = frozenset({
    "account_id", "movement_id", "kind", "amount_microdollars",
    "counterparty_account_id", "custom_model_id", "authorization_id", "created_at",
})
_EARNINGS_BALANCE_COLS: frozenset[str] = frozenset({
    "user_id", "shard", "total_earned", "total_transferred", "updated_at",
})
_CREDIT_COUNTER_COLS: tuple[str, ...] = ("total_credits", "total_usage", "reserved")
_CREDIT_SNAPSHOT_COLS: tuple[str, ...] = (*_CREDIT_COUNTER_COLS, "in_debt", "updated_at")
_CLAIM_COLS: tuple[str, ...] = ("recovered_micro", "unrecovered_micro", "recovery_target", "debit_status")
_CREDIT_BALANCE_OWNERS: frozenset[str] = frozenset({"typed_finalize", "reap_finalize", "settle_atomic"})


def _read_credit_in_debt(cr: Mapping[str, Any], *, context: tuple[Any, ...]) -> bool | None:
    raw_in_debt = cr.get("in_debt", False)
    assert raw_in_debt is None or type(raw_in_debt) is bool, (*context, "in_debt", raw_in_debt)
    return raw_in_debt


def _read_credit_pause_state(cr: Mapping[str, Any], *, context: tuple[Any, ...]) -> tuple[list[str], int]:
    raw_causes = cr.get("billing_pause_causes")
    causes = [] if raw_causes is None else raw_causes
    assert isinstance(causes, list) and all(type(item) is str for item in causes), (*context, "billing_pause_causes", raw_causes)
    raw_epoch = cr.get("pause_epoch", 0)
    epoch = 0 if raw_epoch is None else raw_epoch
    assert type(epoch) is int, (*context, "pause_epoch", raw_epoch)
    return list(causes), epoch


def _normalize_payment_claim(row: Mapping[str, Any], *, context: tuple[Any, ...]) -> dict[str, Any]:
    raw_rec = row.get("recovered_micro")
    raw_unrec = row.get("unrecovered_micro")
    raw_target = row.get("recovery_target")
    assert raw_rec is None or type(raw_rec) is int, (*context, "recovered_micro", raw_rec)
    assert raw_unrec is None or type(raw_unrec) is int, (*context, "unrecovered_micro", raw_unrec)
    assert raw_target is None or type(raw_target) is int, (*context, "recovery_target", raw_target)
    return {
        "recovered_micro": 0 if raw_rec is None else raw_rec,
        "unrecovered_micro": 0 if raw_unrec is None else raw_unrec,
        "recovery_target": 0 if raw_target is None else raw_target,
        "debit_status": row.get("debit_status"),
    }


def _claim_same(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    return all(_strict_same(left.get(col), right.get(col)) for col in _CLAIM_COLS)


def _resolve_reservation_field(
    db: Any, res_id: str | None, field_name: str, explicit: str | None = None,
) -> Any:
    if explicit is not None:
        return explicit
    if db is None or res_id is None:
        return None
    reservations = getattr(db, "reservations", None)
    if not isinstance(reservations, Mapping) or res_id not in reservations:
        return None
    return reservations[res_id].get(field_name)


def _snapshot_payment_claims(
    db: Any, res_id: str | None, *, ws_id: str | None = None,
) -> dict[str, dict[str, Any]] | None:
    if db is None:
        return None
    ws = _resolve_reservation_field(db, res_id, "workspace_id", ws_id)
    if ws is None:
        return None
    trust_table = db.typed.get(_TRUST_EVENT_TABLE, {})
    snap: dict[str, dict[str, Any]] = {}
    for (row_ws, event_id), row in trust_table.items():
        if row_ws != ws or row.get("kind") != "payment":
            continue
        snap[str(event_id)] = _normalize_payment_claim(row, context=(res_id or ws, event_id))
    return snap


def _snapshot_credit_rows(
    db: Any, res_id: str | None, *, ws_id: str | None = None,
) -> dict[int, dict[str, Any]] | None:
    if db is None:
        return None
    ws = _resolve_reservation_field(db, res_id, "workspace_id", ws_id)
    if ws is None:
        return None
    credit_table = db.typed.get(CREDIT_BALANCE_TABLE, {})
    snap: dict[int, dict[str, Any]] = {}
    for (row_ws, shard), cr in credit_table.items():
        if row_ws == ws:
            shard_idx = int(shard)
            causes, epoch = _read_credit_pause_state(cr, context=(res_id or ws, shard_idx))
            snap[shard_idx] = {
                **{col: cr[col] for col in _CREDIT_COUNTER_COLS},
                "in_debt": _read_credit_in_debt(cr, context=(res_id or ws, shard_idx)),
                "billing_pause_causes": causes,
                "pause_epoch": epoch,
                "updated_at": cr.get("updated_at"),
            }
    return snap or None


def _snapshot_workspace_row(
    db: Any, res_id: str | None, *, ws_id: str | None = None,
) -> tuple[int, Any] | None:
    if db is None:
        return None
    ws = _resolve_reservation_field(db, res_id, "workspace_id", ws_id)
    ws_rows = getattr(db, "rows", None)
    ws_entity = ws_rows.get(("workspace", ws)) if ws is not None and isinstance(ws_rows, Mapping) else None
    if ws_entity is None or not hasattr(ws_entity, "body"):
        return None
    return int(ws_entity.version), getattr(ws_entity, "updated_at", None)


def _credit_row_same(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    for col in _CREDIT_COUNTER_COLS:
        if not _strict_same(left.get(col), right.get(col)):
            return False
    if not _strict_same(left.get("in_debt", False), right.get("in_debt", False)):
        return False
    if not _strict_same(left.get("updated_at"), right.get("updated_at")):
        return False
    l_causes = [] if left.get("billing_pause_causes") is None else left.get("billing_pause_causes")
    r_causes = [] if right.get("billing_pause_causes") is None else right.get("billing_pause_causes")
    if not _strict_same(l_causes, r_causes):
        return False
    l_epoch = 0 if left.get("pause_epoch") is None else left.get("pause_epoch")
    r_epoch = 0 if right.get("pause_epoch") is None else right.get("pause_epoch")
    return _strict_same(l_epoch, r_epoch)


def _ws_pair_same(left: tuple[int, Any] | None, right: tuple[int, Any] | None) -> bool:
    if left is None or right is None:
        return left is right
    return _strict_same(left[0], right[0]) and _strict_same(left[1], right[1])


def _verify_credit_updated_at(
    db: Any,
    *,
    res_id: str | None,
    pre_credit_rows: Mapping[int, Mapping[str, Any]] | None,
    case_id: str,
    commits: Sequence[_ObservedCommit],
    auth_id: str | None = None,
    pre_workspace_row: Any = _MISSING,
    pre_payment_claims: Mapping[str, Mapping[str, Any]] | None = None,
    scope: _TargetScope | None = None,
) -> list[dict[str, Any]] | None:
    """Validate `tr_credit_balance.updated_at`, workspace writes, and credit conservation over observed commits.

    Returns the post-booking credit shard list only when a later independent or
    unrelated commit overwrites a credit shard after the target's owned write.
    """
    if db is None:
        return None
    resolved_scope = _ensure_target_scope(scope, auth_id, res_id)
    reservations = getattr(db, "reservations", None)
    res_row = reservations.get(res_id) if (res_id is not None and isinstance(reservations, Mapping)) else None
    ws = res_row.get("workspace_id") if res_row is not None else resolved_scope.ws_id
    if ws is None and auth_id is not None:
        ws = _build_target_scope(db, auth_id, res_id).ws_id
    if ws is None:
        for commit in commits:
            if not commit.independent and commit.owner is not None and not _is_unrelated_commit(
                commit, resolved_scope,
            ):
                assert not (
                    commit.credit_pre or commit.credit_post or commit.credit_updated_at_written
                    or commit.payment_claims_pre or commit.payment_claims_post
                    or commit.ws_entity_written or commit.ws_updated_at_written
                    or commit.trust_workspaces or commit.release_credit_calls
                    or commit.credit_extra_changed or commit.trust_nonclaim_writes
                ), (
                    case_id, "owned commit wrote credit, trust, or workspace row without target workspace",
                    commit.owner, commit.seq,
                )
        return None
    ws_str = str(ws)
    if res_row is not None:
        raw_credit_shard = res_row.get("credit_shard")
        credit_shard: int | None = raw_credit_shard if raw_credit_shard is not None else res_row.get("ws_shard", 0)
    else:
        credit_shard = None
    credit_table = db.typed.get(CREDIT_BALANCE_TABLE, {})
    ws_rows = getattr(db, "rows", None)
    ws_ctx = (case_id, "workspace", ws_str, "updated_at")
    tracked_credit: dict[int, dict[str, Any]] | None = (
        {int(s): dict(row) for s, row in pre_credit_rows.items()}
        if pre_credit_rows is not None
        else None
    )
    tracked_claims: dict[str, dict[str, Any]] | None = (
        {str(eid): dict(row) for eid, row in pre_payment_claims.items()}
        if pre_credit_rows is not None and pre_payment_claims is not None
        else None
    )
    has_tracked_ws = pre_workspace_row is not _MISSING
    tracked_ws: tuple[int, Any] | None = None if not has_tracked_ws else pre_workspace_row
    external_shards: set[int] = set()
    saw_owned_credit_change = False
    post_booking_credit: dict[int, dict[str, Any]] | None = None
    overwritten_after_booking = False
    prev_seq: int | None = None
    for commit in commits:
        if prev_seq is not None:
            assert commit.seq > prev_seq, (case_id, "commits out of sequence order", prev_seq, commit.seq)
        prev_seq = commit.seq
        ws_credit_pre = {shard: row for (c_ws, shard), row in commit.credit_pre.items() if c_ws == ws_str}
        ws_credit_post = {shard: row for (c_ws, shard), row in commit.credit_post.items() if c_ws == ws_str}
        ws_claims_pre = {
            eid: _normalize_payment_claim(row, context=(case_id, res_id, eid))
            for (c_ws, eid), row in commit.payment_claims_pre.items()
            if c_ws == ws_str
        }
        ws_claims_post = {
            eid: _normalize_payment_claim(row, context=(case_id, res_id, eid))
            for (c_ws, eid), row in commit.payment_claims_post.items()
            if c_ws == ws_str
        }
        ws_credit_ua = {shard: vals for (c_ws, shard), vals in commit.credit_updated_at_written.items() if c_ws == ws_str}
        ws_written = ws_str in commit.ws_entity_written
        ws_ua = commit.ws_updated_at_written.get(ws_str, ())
        ws_rc_calls = [rc for rc in commit.release_credit_calls if rc.workspace_id == ws_str]
        if tracked_credit is not None:
            for shard, pre_row in ws_credit_pre.items():
                assert shard in tracked_credit, (case_id, "credit_balance", shard, "created without commit")
                assert _credit_row_same(tracked_credit[shard], pre_row), (
                    case_id, "credit_balance", shard, "changed between commits",
                    tracked_credit[shard], pre_row,
                )
            for shard in set(ws_credit_post) - set(ws_credit_pre):
                assert shard not in tracked_credit, (case_id, "credit_balance", shard, "deleted without commit")
        if tracked_claims is not None:
            for eid, pre_claim in ws_claims_pre.items():
                assert eid in tracked_claims, (case_id, "payment_claims", eid, "created without commit")
                assert _claim_same(tracked_claims[eid], pre_claim), (
                    case_id, "payment_claims", eid, "changed between commits",
                    tracked_claims[eid], pre_claim,
                )
            for eid in set(ws_claims_post) - set(ws_claims_pre):
                assert eid not in tracked_claims, (case_id, "payment_claims", eid, "deleted without commit")
        if has_tracked_ws and ws_str in commit.ws_pre:
            assert _ws_pair_same(tracked_ws, commit.ws_pre[ws_str]), (
                *ws_ctx, "workspace row changed between commits", tracked_ws, commit.ws_pre[ws_str],
            )
        touches_credit = bool(
            ws_credit_pre or ws_credit_post or ws_credit_ua
            or ws_claims_pre or ws_claims_post or ws_written or ws_ua
        )
        if commit.owner is None and not commit.independent:
            assert not touches_credit, (case_id, "unrecognized transaction wrote target credit or workspace rows", commit.seq)
        if not commit.independent and commit.owner is not None and not _is_unrelated_commit(
            commit, resolved_scope,
        ):
            all_shards = sorted(set(ws_credit_pre) | set(ws_credit_post) | set(ws_credit_ua))
            debt_changed = False
            pause_changed = False
            moved_shards: set[int] = set()
            for shard in all_shards:
                pre_row_opt = ws_credit_pre.get(shard)
                post_row_opt = ws_credit_post.get(shard)
                assert pre_row_opt is not None and post_row_opt is not None, (
                    case_id, "credit_balance", shard, "unexpected insert or delete in settlement commit",
                    commit.owner,
                )
                pre_debt = _read_credit_in_debt(pre_row_opt, context=(case_id, shard))
                post_debt = _read_credit_in_debt(post_row_opt, context=(case_id, shard))
                pre_causes, pre_epoch = _read_credit_pause_state(pre_row_opt, context=(case_id, shard))
                post_causes, post_epoch = _read_credit_pause_state(post_row_opt, context=(case_id, shard))
                if not _strict_same(post_debt, pre_debt):
                    debt_changed = True
                if not _strict_same(post_causes, pre_causes) or not _strict_same(post_epoch, pre_epoch):
                    pause_changed = True
                if not _strict_same(post_row_opt.get("total_credits"), pre_row_opt.get("total_credits")):
                    moved_shards.add(shard)
            expected_ts_shards: set[int] = set()
            expected_ws_write = False
            rc_window: tuple[dt.datetime, dt.datetime] | None = None
            if ws_rc_calls:
                assert commit.owner in _CREDIT_BALANCE_OWNERS, (
                    case_id, "unexpected owner called release_credit", commit.owner, ws_rc_calls,
                )
                assert res_row is not None, (
                    case_id, "release_credit called without target reservation", commit.owner, ws_rc_calls,
                )
                assert len(ws_rc_calls) == 1, (case_id, "multiple release_credit calls in one commit", ws_rc_calls)
                rc = ws_rc_calls[0]
                rc_window = rc.window
                assert rc.shard in ws_credit_pre, (case_id, "release_credit shard missing from pre_state", rc.shard)
                rc_pre = ws_credit_pre[rc.shard]
                rc_post = ws_credit_post[rc.shard]
                assert int(rc_post["reserved"]) - int(rc_pre["reserved"]) == -rc.hold, (
                    case_id, rc.shard, "release_credit reserved delta mismatch", rc.hold, rc_pre["reserved"], rc_post["reserved"],
                )
                assert int(rc_post["total_usage"]) - int(rc_pre["total_usage"]) == rc.actual, (
                    case_id, rc.shard, "release_credit total_usage delta mismatch", rc.actual, rc_pre["total_usage"], rc_post["total_usage"],
                )
                pre_room = int(rc_pre["total_credits"]) - int(rc_pre["total_usage"]) - int(rc_pre["reserved"])
                pre_marked = bool(_read_credit_in_debt(rc_pre, context=(case_id, rc.shard)))
                free = rc.hold - rc.actual
                headroom = pre_room + free
                # Mirrors storage_gcp_counter_dml.release_credit (lines 401-438): only
                # cover_or_mark and take_inflow invoke write_credit_rows (_MOVE_SQL / _MARK_SQL).
                uses_write_credit_rows = (
                    (free < 0 and headroom < 0 and not pre_marked)
                    or (free > 0 and (pre_marked or headroom - free < 0))
                )
                if debt_changed or pause_changed:
                    expected_ts_shards.update(all_shards)
                if uses_write_credit_rows:
                    expected_ts_shards.update(moved_shards)
                expected_ws_write = pause_changed and commit.ws_pre.get(ws_str) is not None
            else:
                assert not debt_changed, (case_id, "credit_balance in_debt changed outside release_credit", commit.owner)
                assert not pause_changed, (case_id, "credit_balance billing pause changed outside release_credit", commit.owner)
                assert not moved_shards, (case_id, "credit_balance total_credits changed outside release_credit", commit.owner)
                assert not ws_credit_ua, (
                    case_id, "credit_balance", "credit updated_at written outside release_credit",
                    commit.owner, sorted(ws_credit_ua),
                )
                assert not ws_written and not ws_ua, (
                    *ws_ctx, "workspace row updated outside release_credit", commit.owner,
                )
                if res_row is None or commit.owner not in _CREDIT_BALANCE_OWNERS:
                    assert not all_shards, (
                        case_id, "credit_balance",
                        "unexpected credit write without target reservation"
                        if res_row is None
                        else "unexpected owner wrote credit_balance",
                        commit.owner, all_shards,
                    )
            actual_ts_shards = set(ws_credit_ua)
            missing_ts_shards = sorted(expected_ts_shards - actual_ts_shards)
            if missing_ts_shards:
                reason = (
                    "missing updated_at after in_debt change"
                    if debt_changed
                    else "missing updated_at after billing pause change"
                    if pause_changed
                    else "missing updated_at after credit balance move"
                )
                raise AssertionError((case_id, "credit_balance", missing_ts_shards, reason))
            unexpected_ts_shards = sorted(actual_ts_shards - expected_ts_shards)
            if unexpected_ts_shards:
                raise AssertionError((
                    case_id, "credit_balance", unexpected_ts_shards, "unexpected updated_at write",
                    sorted(expected_ts_shards),
                ))
            commit_written_ts: list[dt.datetime] = []
            for shard in sorted(actual_ts_shards):
                ctx = (case_id, "credit_balance", shard, "updated_at")
                for ts_val in ws_credit_ua[shard]:
                    if ts_val is None:
                        reason = (
                            "missing updated_at after in_debt change"
                            if debt_changed
                            else "missing updated_at after billing pause change"
                            if pause_changed
                            else "updated_at cleared"
                        )
                        raise AssertionError((*ctx, reason))
                    assert rc_window is not None
                    _assert_utc_datetime_in_window(ts_val, rc_window[0], rc_window[1], context=ctx)
                    commit_written_ts.append(ts_val)
                post_u = ws_credit_post[shard].get("updated_at")
                assert _strict_same(post_u, ws_credit_ua[shard][-1]), (
                    *ctx, "post updated_at mismatch", post_u, ws_credit_ua[shard][-1],
                )
            if len(commit_written_ts) > 1:
                assert all(_strict_same(ts_val, commit_written_ts[0]) for ts_val in commit_written_ts[1:]), (
                    case_id, "credit_balance updated_at diverged in commit", commit_written_ts,
                )
            for shard in all_shards:
                if shard not in actual_ts_shards:
                    pre_u = ws_credit_pre[shard].get("updated_at")
                    post_u = ws_credit_post[shard].get("updated_at")
                    assert _strict_same(post_u, pre_u), (
                        case_id, "credit_balance", shard, "updated_at", "updated_at changed without write",
                        pre_u, post_u,
                    )
            if expected_ws_write:
                assert ws_written, (*ws_ctx, "workspace row missing recovery pause update")
                assert ws_ua, (*ws_ctx, "workspace pause update missing updated_at write")
                assert rc_window is not None
                for w_ts in ws_ua:
                    if commit_written_ts:
                        assert _strict_same(w_ts, commit_written_ts[0]), (
                            *ws_ctx, "workspace pause updated_at mismatch", w_ts, commit_written_ts[0],
                        )
                    else:
                        _assert_utc_datetime_in_window(w_ts, rc_window[0], rc_window[1], context=ws_ctx)
                post_ws_pair = commit.ws_post.get(ws_str)
                assert post_ws_pair is not None and _strict_same(post_ws_pair[1], ws_ua[-1]), (
                    *ws_ctx, "workspace post updated_at mismatch", post_ws_pair, ws_ua[-1],
                )
                pre_ws_body = commit.ws_body_pre.get(ws_str)
                post_ws_body = commit.ws_body_post.get(ws_str)
                if type(pre_ws_body) is str and type(post_ws_body) is str:
                    pre_ws_doc = json.loads(pre_ws_body)
                    post_ws_doc = json.loads(post_ws_body)
                    if isinstance(pre_ws_doc, dict) and isinstance(post_ws_doc, dict):
                        _assert_only_allowed_row_changes(
                            pre_ws_doc, post_ws_doc, _WS_PAUSE_BODY_KEYS,
                            context=(*ws_ctx, "body", commit.owner, commit.seq),
                        )
            else:
                assert not ws_written and not ws_ua, (
                    *ws_ctx, "workspace row updated without pause change", commit.owner,
                )
                if ws_str in commit.ws_body_pre and ws_str in commit.ws_body_post:
                    assert _strict_same(commit.ws_body_pre[ws_str], commit.ws_body_post[ws_str]), (
                        *ws_ctx, "workspace body changed without write", commit.owner,
                    )
                if ws_str in commit.ws_pre and ws_str in commit.ws_post:
                    assert _ws_pair_same(commit.ws_pre[ws_str], commit.ws_post[ws_str]), (
                        *ws_ctx, "workspace row changed without write", commit.ws_pre[ws_str], commit.ws_post[ws_str],
                    )
            for shard in all_shards:
                pre_r, post_r = ws_credit_pre[shard], ws_credit_post[shard]
                if shard != credit_shard or commit.owner not in _CREDIT_BALANCE_OWNERS:
                    for col in ("total_usage", "reserved"):
                        assert _strict_same(post_r.get(col), pre_r.get(col)), (
                            res_id or ws_str, shard, col, "unexpected write to non-target credit shard",
                            pre_r.get(col), post_r.get(col), commit.owner,
                        )
            assert set(ws_claims_pre) == set(ws_claims_post), (
                res_id or ws_str, "payment claim set changed", sorted(ws_claims_pre), sorted(ws_claims_post),
            )
            if not ws_rc_calls:
                assert all(_claim_same(ws_claims_post[eid], ws_claims_pre[eid]) for eid in ws_claims_post), (
                    res_id or ws_str, "payment claim changed outside release_credit", commit.owner,
                )
            if tracked_claims is not None:
                credit_deltas: dict[int, int] = {}
                for shard in all_shards:
                    pre_r, post_r = ws_credit_pre[shard], ws_credit_post[shard]
                    assert type(post_r.get("total_credits")) is int and type(pre_r.get("total_credits")) is int, (
                        res_id or ws_str, shard,
                    )
                    credit_deltas[shard] = post_r["total_credits"] - pre_r["total_credits"]
                recovered_delta = 0
                for eid in sorted(ws_claims_post):
                    pre_c, post_c = ws_claims_pre[eid], ws_claims_post[eid]
                    assert post_c["recovered_micro"] + post_c["unrecovered_micro"] == post_c["recovery_target"], (
                        res_id or ws_str, eid, "payment claim recovery sum mismatch", post_c,
                    )
                    delta_rec = post_c["recovered_micro"] - pre_c["recovered_micro"]
                    delta_unrec = pre_c["unrecovered_micro"] - post_c["unrecovered_micro"]
                    assert delta_rec == delta_unrec, (res_id or ws_str, eid, delta_rec, delta_unrec)
                    recovered_delta += delta_rec
                assert sum(credit_deltas.values()) + recovered_delta == 0, (
                    res_id or ws_str, "credit total not conserved across shards and payment recovery",
                    credit_deltas, recovered_delta,
                )
            for c_ws, shard, col, pre_v, post_v in commit.credit_extra_changed:
                if c_ws == ws_str:
                    raise AssertionError((
                        case_id, "credit_balance", shard, col, "unexpected non-tracked column change",
                        pre_v, post_v, commit.owner, commit.seq,
                    ))
            for c_ws, eid, reason in commit.trust_nonclaim_writes:
                if c_ws == ws_str:
                    raise AssertionError((
                        case_id, _TRUST_EVENT_TABLE, eid, reason, commit.owner, commit.seq,
                    ))
            external_shards.difference_update(actual_ts_shards)
            owned_changed = (
                any(not _credit_row_same(ws_credit_post[s], ws_credit_pre[s]) for s in all_shards)
                or set(ws_claims_pre) != set(ws_claims_post)
                or any(not _claim_same(ws_claims_post[eid], ws_claims_pre[eid]) for eid in ws_claims_post)
                or ws_written
            )
            if owned_changed:
                assert not saw_owned_credit_change, (
                    case_id, "multiple owned commits modified target credit or workspace state", commit.owner, commit.seq,
                )
                saw_owned_credit_change = True
        else:
            if not commit.independent and commit.owner is not None and _is_unrelated_commit(commit, resolved_scope) and ws_rc_calls:
                rc_win = ws_rc_calls[0].window
                for shard, vals in ws_credit_ua.items():
                    for ts_val in vals:
                        _assert_utc_datetime_in_window(
                            ts_val, rc_win[0], rc_win[1], context=(case_id, "credit_balance", shard, "updated_at"),
                        )
            external_shards.update(ws_credit_post)
            if saw_owned_credit_change and (ws_credit_post or ws_credit_pre):
                overwritten_after_booking = True
        if tracked_credit is not None:
            for shard in set(ws_credit_pre) - set(ws_credit_post):
                tracked_credit.pop(shard, None)
            for shard, post_row in ws_credit_post.items():
                tracked_credit[shard] = dict(post_row)
            if saw_owned_credit_change and post_booking_credit is None and (ws_credit_post or ws_credit_pre):
                post_booking_credit = {s: dict(row) for s, row in tracked_credit.items()}
        if tracked_claims is not None:
            for eid in set(ws_claims_pre) - set(ws_claims_post):
                tracked_claims.pop(eid, None)
            for eid, post_claim in ws_claims_post.items():
                tracked_claims[eid] = dict(post_claim)
        if has_tracked_ws and ws_str in commit.ws_post:
            tracked_ws = commit.ws_post[ws_str]
    if tracked_credit is not None:
        seen_final: set[int] = set()
        for (row_ws, shard), cr in credit_table.items():
            if str(row_ws) != ws_str:
                continue
            shard_idx = int(shard)
            seen_final.add(shard_idx)
            assert shard_idx in tracked_credit, (case_id, "credit_balance", shard_idx, "created without commit")
            assert _credit_row_same(tracked_credit[shard_idx], cr), (
                case_id, "credit_balance", shard_idx, "updated_at", "changed without commit",
                tracked_credit[shard_idx], cr,
            )
            updated_at = cr.get("updated_at")
            if updated_at is not None and shard_idx not in external_shards:
                _assert_utc_datetime(updated_at, context=(case_id, "credit_balance", shard_idx, "updated_at"))
        assert seen_final == set(tracked_credit), (
            case_id, "credit_balance", "shard set changed without commit", sorted(tracked_credit), sorted(seen_final),
        )
    if tracked_claims is not None:
        cur_claims = _snapshot_payment_claims(db, res_id, ws_id=ws_str) or {}
        assert set(cur_claims) == set(tracked_claims), (
            case_id, "payment_claims", "payment claim set changed without commit",
            sorted(tracked_claims), sorted(cur_claims),
        )
        for eid, cur_claim in cur_claims.items():
            assert _claim_same(tracked_claims[eid], cur_claim), (
                case_id, "payment_claims", eid, "changed without commit", tracked_claims[eid], cur_claim,
            )
            assert cur_claim["recovered_micro"] + cur_claim["unrecovered_micro"] == cur_claim["recovery_target"], (
                res_id, eid, "payment claim recovery sum mismatch", cur_claim,
            )
    if has_tracked_ws:
        ws_entity = ws_rows.get(("workspace", ws_str)) if isinstance(ws_rows, Mapping) else None
        cur_ws_pair = (
            (int(ws_entity.version), getattr(ws_entity, "updated_at", None))
            if (ws_entity is not None and hasattr(ws_entity, "body"))
            else None
        )
        assert _ws_pair_same(cur_ws_pair, tracked_ws), (
            *ws_ctx, "workspace row updated without commit", tracked_ws, cur_ws_pair,
        )
    if overwritten_after_booking and post_booking_credit is not None and tracked_credit is not None:
        if set(post_booking_credit) != set(tracked_credit) or any(
            not _credit_row_same(post_booking_credit[s], tracked_credit[s]) for s in post_booking_credit
        ):
            return [
                {
                    "shard": shard,
                    "total_credits": post_booking_credit[shard]["total_credits"],
                    "total_usage": post_booking_credit[shard]["total_usage"],
                    "reserved": post_booking_credit[shard]["reserved"],
                    "in_debt": _read_credit_in_debt(post_booking_credit[shard], context=(case_id, shard)),
                    "updated_at_set": post_booking_credit[shard].get("updated_at") is not None,
                }
                for shard in sorted(post_booking_credit)
            ]
    return None


def _snapshot_gateway_request_id(db: Any, auth_id: str | None) -> Any:
    if db is None or auth_id is None:
        return _MISSING
    if auth_id in db.gateway_authorizations:
        auth_row = db.gateway_authorizations[auth_id]
        col_val = auth_row.get("gateway_request_id")
        raw_payload = auth_row.get("payload")
        if "gateway_request_id" in auth_row and type(raw_payload) is str:
            payload = json.loads(raw_payload)
            if isinstance(payload, dict):
                assert _strict_same(col_val, payload.get("gateway_request_id")), (
                    auth_id, "pre-settlement gateway_request_id mismatch", col_val, payload.get("gateway_request_id"),
                )
        return col_val
    rows = getattr(db, "rows", None)
    legacy = rows.get(("gateway_authorization", auth_id)) if isinstance(rows, Mapping) else None
    if legacy is not None and hasattr(legacy, "body") and type(legacy.body) is str:
        payload = json.loads(legacy.body)
        if isinstance(payload, dict):
            return payload.get("gateway_request_id")
    return _MISSING


_LEGACY_ENTITY_KINDS: frozenset[str] = frozenset({
    "gateway_authorization", "generation", "generation_by_workspace",
})
_MANAGED_ENTITY_KINDS: frozenset[str] = frozenset({
    "workspace", "api_key", *_LEGACY_ENTITY_KINDS,
})
_WS_PAUSE_BODY_KEYS: frozenset[str] = frozenset({
    "billing_paused", "billing_pause_causes", "billing_pause_reason",
})
_CREDIT_HANDLED_COLS: frozenset[str] = frozenset({
    *_CREDIT_SNAPSHOT_COLS, "billing_pause_causes", "pause_epoch",
})
_AUTH_IMMUTABLE_COLS: frozenset[str] = frozenset({
    "authorization_id", "workspace_id", "key_hash", "reservation_id", "gateway_request_id",
})
# lease_id and lease_mark are never mutated by owned Python writers; zero_reap_at is stamped
# only by leased_finalize when zero_reap=True on an open row's zero-cost refund.
_AUTH_TYPED_IMMUTABLE_COLS: frozenset[str] = frozenset({"zero_reap_at", "lease_id", "lease_mark"})
_AUTH_ZERO_REAP_TYPED_COLS: frozenset[str] = frozenset({
    "payload", "finalized_generation_id", "gateway_request_id",
})
_AUTH_ZERO_REAP_PAYLOAD_KEYS: frozenset[str] = frozenset({
    "finalized_generation_id", "finalized_model_id", "finalized_provider", "finalized_region",
    "finalized_input_tokens", "finalized_output_tokens", "finalized_reasoning_tokens",
    "finalized_cached_input_tokens", "gateway_request_id",
})
_ZERO_REAP_COST_KEYS: tuple[str, ...] = (
    "total_cost_microdollars", "app_markup_microdollars", "custom_model_markup_microdollars",
)
_LEGACY_AUTH_IMMUTABLE_KEYS: frozenset[str] = frozenset({
    "id", "workspace_id", "key_hash", "credit_reservation_id", "gateway_request_id",
})
_OUTBOX_ROW_COL_SET: frozenset[str] = frozenset(_OUTBOX_ROW_COLUMNS)
_RES_SETTLE_COLS: frozenset[str] = frozenset({
    "settled", "settled_usage_type", "actual_micro", "terminal_at",
})
_AUTO_REFILL_OUTBOX_COLS: frozenset[str] = frozenset({
    "auto_refill_workspace_id", "auto_refill_status", "auto_refill_attempts", "auto_refill_last_error",
    "auto_refill_lease_owner", "auto_refill_leased_until", "auto_refill_enqueued_at",
    "auto_refill_next_attempt_at", "auto_refill_updated_at", "auto_refill_terminal_at",
})
_OUTBOX_DONE_COLS: frozenset[str] = frozenset({
    "status", "attempts", "settle_body", "last_error", "next_attempt_at",
    "lease_owner", "leased_until", "updated_at", "terminal_at",
})
_OUTBOX_PARK_COLS: frozenset[str] = frozenset({
    "status", "last_error", "next_attempt_at", "lease_owner", "leased_until", "updated_at",
})
_OUTBOX_CLAIM_COLS: frozenset[str] = frozenset({"lease_owner", "leased_until", "updated_at"})
_OUTBOX_ENQUEUE_COLS: frozenset[str] = frozenset({
    "actual_cost_micro", "selected_endpoint_id", "model_id", "selected_usage_type",
    "settle_body", "updated_at", "next_attempt_at", "status", "attempts",
    "last_error", "terminal_at", "snapshot_hash", "payload_hash",
}) | _AUTO_REFILL_OUTBOX_COLS
_OUTBOX_REFRESH_COLS: frozenset[str] = _OUTBOX_ENQUEUE_COLS | frozenset({"reservation_id", "settle_origin"})
_GENERATION_KNOWN_COLS: frozenset[str] = frozenset({
    "generation_id", "workspace_id", "key_hash", "created_at", "terminal_at", "payload",
})
_ACTIVITY_KNOWN_COLS: frozenset[str] = frozenset({"event_id", "event_kind", "payload", "shard"})
_BENCHMARK_KNOWN_COLS: frozenset[str] = frozenset({"event_id", "payload", "shard"})


def _extract_authorization_row(
    auth_id: str, auth_row: Mapping[str, Any], *, expected_gateway_request_id: Any = _MISSING,
) -> dict[str, Any]:
    assert type(auth_row.get("payload")) is str, (auth_id, type(auth_row.get("payload")))
    payload = json.loads(auth_row["payload"])
    assert isinstance(payload, dict), (auth_id, type(payload))
    for col_name, payload_key in (
        ("authorization_id", "id"), ("workspace_id", "workspace_id"), ("key_hash", "key_hash"),
        ("reservation_id", "credit_reservation_id"), ("settled", "settled"),
        ("finalization_outcome", "finalization_outcome"),
        ("finalized_cost_microdollars", "finalized_cost_microdollars"),
        ("gateway_request_id", "gateway_request_id"),
    ):
        assert col_name in auth_row, (auth_id, col_name)
        assert _strict_same(auth_row[col_name], payload.get(payload_key)), (auth_id, col_name, auth_row[col_name], payload.get(payload_key))
    for typed_only in ("zero_reap_at", "lease_id"):
        assert typed_only not in payload, (auth_id, f"{typed_only} must stay typed-only and absent from payload")
    assert payload.get("lease_mark") == auth_row.get("lease_mark"), (auth_id, "lease_mark differs from its payload's")
    lease_id = auth_row.get("lease_id")
    if lease_id is not None:
        assert type(lease_id) is str and 1 <= len(lease_id) <= 32, (auth_id, "invalid lease_id", lease_id)
    zero_reap_at = auth_row.get("zero_reap_at")
    if zero_reap_at is not None:
        _assert_utc_datetime(zero_reap_at, context=(auth_id, "zero_reap_at"))
        assert auth_row.get("settled") is True, (auth_id, "zero_reap_at set on unsettled authorization", zero_reap_at)
    typed_gid = auth_row.get("finalized_generation_id")
    if typed_gid is not None:
        assert type(typed_gid) is str and 1 <= len(typed_gid) <= 128, (
            auth_id, "invalid typed finalized_generation_id", typed_gid,
        )
        assert auth_row.get("settled") is True, (
            auth_id, "typed finalized_generation_id set on unsettled authorization", typed_gid,
        )
        if payload.get("finalized_generation_id") is not None:
            assert _strict_same(typed_gid, payload["finalized_generation_id"]), (
                auth_id, "finalized_generation_id column disagrees with payload",
                typed_gid, payload["finalized_generation_id"],
            )
    # Async-v1 wire omits gateway_request_id; settlement must preserve the authorization's stored value.
    if expected_gateway_request_id is not _MISSING:
        assert _strict_same(auth_row["gateway_request_id"], expected_gateway_request_id), (
            auth_id, "gateway_request_id changed", expected_gateway_request_id, auth_row["gateway_request_id"],
        )
        assert _strict_same(payload.get("gateway_request_id"), expected_gateway_request_id), (
            auth_id, "gateway_request_id payload changed", expected_gateway_request_id, payload.get("gateway_request_id"),
        )
    out = {**payload, "terminal_at_set": auth_row.get("terminal_at") is not None}
    if zero_reap_at is not None:
        out["zero_reap_at"] = zero_reap_at.isoformat().replace("+00:00", "Z")
    # Non-null typed column takes precedence over explicit JSON null (storage_gcp_request_records.py:125-129).
    if typed_gid is not None:
        out["finalized_generation_id"] = typed_gid
    return out


def _extract_authorization(
    db: Any, auth_id: str | None, *, expected_gateway_request_id: Any = _MISSING,
) -> dict[str, Any] | None:
    if db is None or auth_id is None or auth_id not in db.gateway_authorizations:
        return None
    return _extract_authorization_row(
        auth_id, db.gateway_authorizations[auth_id], expected_gateway_request_id=expected_gateway_request_id,
    )


_RESERVATION_COLUMNS: tuple[str, ...] = (
    "reservation_id", "authorization_id", "workspace_id", "key_hash", "credit_shard", "key_shard",
    "hold_usage_type", "credit_reserved_micro", "key_reserved_micro", "settled",
    "settled_usage_type", "actual_micro",
)


_KEY_COUNTER_COLS: tuple[str, ...] = (
    "usage", "byok_usage", "reserved", "day_usage", "week_usage", "month_usage",
)

_KEY_WINDOW_COLS: tuple[tuple[str, str], ...] = (
    ("daily", "day_start"), ("weekly", "week_start"), ("monthly", "month_start"),
)

_KEY_SNAPSHOT_COLS: tuple[str, ...] = (
    *_KEY_COUNTER_COLS, *(col for _name, col in _KEY_WINDOW_COLS),
)
_KEY_META_COLS: tuple[str, ...] = (
    "limit_micro", "include_byok", "day_limit_micro", "week_limit_micro", "month_limit_micro",
)


def _snapshot_key_windows(
    db: Any, res_id: str | None, *, key_hash: str | None = None,
) -> dict[int, dict[str, Any]] | None:
    if db is None:
        return None
    kh = _resolve_reservation_field(db, res_id, "key_hash", key_hash)
    if kh is None:
        return None
    key_table = db.typed.get(KEY_LIMIT_TABLE, {})
    snap: dict[int, dict[str, Any]] = {}
    for (row_kh, shard), kr in key_table.items():
        if row_kh == kh:
            snap[int(shard)] = {col: kr.get(col) for col in _KEY_SNAPSHOT_COLS}
    return snap or None


def _verify_key_commits(
    db: Any,
    *,
    res_id: str | None,
    kh: str,
    usage_shard: int | None,
    pre_key_windows: Mapping[int, Mapping[str, Any]] | None,
    allow_key_booking: bool,
    commits: Sequence[_ObservedCommit],
    scope: _TargetScope,
) -> tuple[Mapping[str, Any] | None, dict[str, Any] | None]:
    """Verify per-commit continuity and ownership for target `tr_key_limit` rows."""
    label = res_id or kh
    key_table = db.typed.get(KEY_LIMIT_TABLE, {})
    target_key_pre_baseline: Mapping[str, Any] | None = (
        pre_key_windows.get(usage_shard)
        if pre_key_windows is not None and usage_shard is not None
        else None
    )
    post_booking_key: dict[str, Any] | None = None
    tracked_keys: dict[int, dict[str, Any]] | None = (
        {int(s): dict(row) for s, row in pre_key_windows.items()}
        if pre_key_windows is not None
        else None
    )
    saw_owned_key_change = False
    for commit in commits:
        kh_pre = {shard: row for (c_kh, shard), row in commit.key_pre.items() if c_kh == kh}
        kh_post = {shard: row for (c_kh, shard), row in commit.key_post.items() if c_kh == kh}
        kh_meta_pre = {shard: row for (c_kh, shard), row in commit.key_meta_pre.items() if c_kh == kh}
        kh_meta_post = {shard: row for (c_kh, shard), row in commit.key_meta_post.items() if c_kh == kh}
        if tracked_keys is not None:
            for shard, pre_row in kh_pre.items():
                assert shard in tracked_keys, (label, shard, "key shard created without commit")
                for col in _KEY_SNAPSHOT_COLS:
                    assert _strict_same(tracked_keys[shard].get(col), pre_row.get(col)), (
                        label, shard, col, "key shard changed between commits",
                        tracked_keys[shard].get(col), pre_row.get(col),
                    )
            for shard in set(kh_post) - set(kh_pre):
                assert shard not in tracked_keys, (label, shard, "key shard deleted without commit")
        if commit.owner is None and not commit.independent:
            assert not (kh_pre or kh_post), (label, "unrecognized transaction wrote target key rows", commit.seq)
        if not commit.independent and commit.owner is not None and not _is_unrelated_commit(commit, scope):
            if usage_shard is None or commit.owner not in _FINALIZER_OWNERS:
                assert not (kh_pre or kh_post or kh_meta_pre or kh_meta_post), (
                    label,
                    "unexpected key write without target reservation"
                    if usage_shard is None
                    else "unexpected owner wrote target key rows",
                    commit.owner, commit.seq,
                )
            for shard in sorted(set(kh_meta_pre) & set(kh_meta_post)):
                for col in _KEY_META_COLS:
                    assert _strict_same(kh_meta_post[shard].get(col), kh_meta_pre[shard].get(col)), (
                        label, shard, col, "owned commit altered key limit metadata",
                        kh_meta_pre[shard].get(col), kh_meta_post[shard].get(col), commit.owner,
                    )
            for shard in sorted(set(kh_pre) | set(kh_post)):
                if shard == usage_shard:
                    assert shard in kh_pre and shard in kh_post, (
                        label, shard, "unexpected insert or delete of target key shard", commit.owner,
                    )
                    continue
                assert shard in kh_pre, (label, shard, "unexpected key shard created")
                assert shard in kh_post, (label, shard, "non-target key shard removed")
                for col in _KEY_SNAPSHOT_COLS:
                    assert _strict_same(kh_post[shard].get(col), kh_pre[shard].get(col)), (
                        label, shard, col, "unexpected write to non-target key shard",
                        kh_pre[shard].get(col), kh_post[shard].get(col),
                    )
            if usage_shard is not None and usage_shard in kh_pre and usage_shard in kh_post:
                if not allow_key_booking:
                    for _wn, col_name in _KEY_WINDOW_COLS:
                        assert _strict_same(kh_post[usage_shard].get(col_name), kh_pre[usage_shard].get(col_name)), (
                            label, usage_shard, col_name,
                            "operation without key booking altered key window start",
                            kh_pre[usage_shard].get(col_name), kh_post[usage_shard].get(col_name),
                        )
                    for col_name in _KEY_COUNTER_COLS:
                        assert _strict_same(kh_post[usage_shard].get(col_name), kh_pre[usage_shard].get(col_name)), (
                            label, usage_shard, col_name,
                            "operation without key booking altered key counter",
                            kh_pre[usage_shard].get(col_name), kh_post[usage_shard].get(col_name),
                        )
                elif any(
                    not _strict_same(kh_post[usage_shard].get(col), kh_pre[usage_shard].get(col))
                    for col in _KEY_SNAPSHOT_COLS
                ):
                    assert not saw_owned_key_change, (
                        label, usage_shard, "multiple owned commits modified target key row",
                        commit.owner, commit.seq,
                    )
                    saw_owned_key_change = True
                    target_key_pre_baseline = dict(kh_pre[usage_shard])
                    post_booking_key = dict(kh_post[usage_shard])
        elif usage_shard is not None and usage_shard in kh_post and not saw_owned_key_change:
            target_key_pre_baseline = dict(kh_post[usage_shard])
        if tracked_keys is not None:
            for shard in set(kh_pre) - set(kh_post):
                tracked_keys.pop(shard, None)
            for shard, post_row in kh_post.items():
                tracked_keys[shard] = dict(post_row)
    if tracked_keys is not None:
        seen_key_shards: set[int] = set()
        for (row_kh, shard), cur_kr in key_table.items():
            if row_kh != kh:
                continue
            shard_idx = int(shard)
            seen_key_shards.add(shard_idx)
            assert shard_idx in tracked_keys, (label, shard_idx, "key shard created without commit")
            for col in _KEY_SNAPSHOT_COLS:
                assert _strict_same(tracked_keys[shard_idx].get(col), cur_kr.get(col)), (
                    label, shard_idx, col, "key shard changed without commit",
                    tracked_keys[shard_idx].get(col), cur_kr.get(col),
                )
        assert seen_key_shards == set(tracked_keys), (
            label, "key shard set changed without commit", sorted(tracked_keys), sorted(seen_key_shards),
        )
    return target_key_pre_baseline, post_booking_key


def _read_leased_key_shard_count(db: Any, store: Any, key_hash: str) -> int:
    cache = getattr(store, "_leased_key_usage_counts", None)
    if cache is not None:
        with cache._lock:
            entry = cache._entries.get(key_hash)
            if entry is not None:
                if entry.count is not None:
                    return int(entry.count)
                if entry.logged:
                    return 1
    rows = getattr(db, "rows", None)
    if isinstance(rows, Mapping):
        raw = rows.get(("api_key", key_hash))
        if raw is not None and hasattr(raw, "body"):
            return key_usage_shard_count(json.loads(raw.body))
    return 1


def _resolve_leased_usage_shard(
    db: Any,
    store: Any,
    *,
    key_hash: str,
    auth_id: str,
    key_table: Mapping[Any, Any],
    shard_count: int | None = None,
) -> int:
    resolved_count = int(shard_count) if shard_count is not None else _read_leased_key_shard_count(db, store, key_hash)
    selected = leased_key_usage_shard(auth_id, resolved_count)
    if (key_hash, selected) in key_table:
        return selected
    # Mirrors _release_key_or_skip_deleted's zero-hold fallback to shard 0.
    if selected != 0 and (key_hash, 0) in key_table:
        return 0
    return selected


def _partition_leased_key_rows(store: Any, db: Any, key_hash: str, shard_count: int) -> None:
    """Update an API key's configured shard count and partition its counter rows without touching its cache."""
    api_key = store._read_entity("api_key", key_hash, storage_models.ApiKey)
    assert api_key is not None, key_hash
    store._write_entity("api_key", key_hash, replace(api_key, usage_shard_count=shard_count))
    orig_row = db.typed[KEY_LIMIT_TABLE][(key_hash, 0)]
    part_limits = partition_key_limit(
        orig_row["limit_micro"],
        usage_parts=(0,) * shard_count,
        byok_usage_parts=(0,) * shard_count,
        reserved_parts=(0,) * shard_count,
        include_byok=bool(orig_row["include_byok"]),
    )
    for shard in range(shard_count):
        db.typed[KEY_LIMIT_TABLE][(key_hash, shard)] = {
            **orig_row, "shard": shard, "limit_micro": part_limits[shard],
        }


def _configure_sharded_leased_key(
    store: Any, db: Any, key_hash: str, shard_count: int, *, clock: Callable[[], float] | None = None,
) -> None:
    """Partition an API key's counter rows and warm its real leased-shard cache deterministically."""
    _partition_leased_key_rows(store, db, key_hash, shard_count)
    store._leased_key_usage_counts = storage_gcp_leased_key_usage.LeasedKeyUsageShardCache(
        clock=(lambda: 0.0) if clock is None else clock,
    )
    with _patch_attr(storage_gcp_leased_key_usage, "WAIT_SECONDS", 120.0):
        assert store._leased_key_usage_shard_count(key_hash) == shard_count
    assert storage_gcp_leased_key_usage._wait_for_idle_reads(120.0) is True


def _extract_reservation(
    db: Any,
    res_id: str | None,
    *,
    now: int,
    store: Any = None,
    auth_id: str | None = None,
    is_leased: bool = False,
    pre_res_settled: bool = False,
    pre_credit_rows: Mapping[int, Mapping[str, Any]] | None = None,
    pre_payment_claims: Mapping[str, Mapping[str, Any]] | None = None,
    pre_key_windows: Mapping[int, Mapping[str, Any]] | None = None,
    expect_key_booking: bool = True,
    leased_shard_count: int | None = None,
    expected_window_floors: tuple[Mapping[str, dt.datetime], Mapping[str, dt.datetime]] | None = None,
    commits: Sequence[_ObservedCommit] | None = None,
    scope: _TargetScope | None = None,
) -> dict[str, Any] | None:
    if db is None:
        return None
    resolved_scope = _ensure_target_scope(scope, auth_id, res_id)
    reservations = getattr(db, "reservations", None)
    if res_id is None or not isinstance(reservations, Mapping) or res_id not in reservations:
        if commits is not None:
            fallback_kh = resolved_scope.key_hash
            if fallback_kh is None and auth_id is not None:
                fallback_kh = _build_target_scope(db, auth_id, res_id).key_hash
            if fallback_kh is not None:
                _verify_key_commits(
                    db, res_id=res_id, kh=fallback_kh, usage_shard=None,
                    pre_key_windows=pre_key_windows, allow_key_booking=False,
                    commits=commits, scope=resolved_scope,
                )
            else:
                for commit in commits:
                    if not commit.independent and commit.owner is not None and not _is_unrelated_commit(
                        commit, resolved_scope,
                    ):
                        assert not (
                            commit.key_pre or commit.key_post or commit.key_meta_pre or commit.key_meta_post
                        ), (
                            res_id or auth_id, "owned commit wrote key row without target key identity",
                            commit.owner, commit.seq,
                        )
        return None
    res_row = reservations[res_id]
    result: dict[str, Any] = {col: res_row[col] for col in _RESERVATION_COLUMNS if col in res_row}
    result["terminal_at_set"] = res_row.get("terminal_at") is not None
    raw_credit_shard = res_row.get("credit_shard")
    credit_shard = raw_credit_shard if raw_credit_shard is not None else res_row.get("ws_shard", 0)
    assert type(credit_shard) is int, (res_id, "credit_shard", credit_shard)
    raw_key_shard = res_row.get("key_shard", 0)
    key_shard = 0 if raw_key_shard is None else raw_key_shard
    assert type(key_shard) is int, (res_id, "key_shard", key_shard)
    ws, kh = res_row.get("workspace_id"), res_row.get("key_hash")
    credit_table = db.typed.get(CREDIT_BALANCE_TABLE, {})
    ws_credit_rows: dict[int, Mapping[str, Any]] = (
        {int(shard): cr for (row_ws, shard), cr in credit_table.items() if row_ws == ws}
        if ws is not None
        else {}
    )
    if credit_shard in ws_credit_rows:
        cr = ws_credit_rows[credit_shard]
        result["credit_total_usage"], result["credit_reserved"] = cr["total_usage"], cr["reserved"]
        result["credit_total_credits"] = cr["total_credits"]
        result["credit_in_debt"] = _read_credit_in_debt(cr, context=(res_id, credit_shard))
        result["credit_updated_at_set"] = cr.get("updated_at") is not None
    if ws is not None and pre_credit_rows is not None:
        # Credit-shard conservation, non-target shard isolation, and payment-claim
        # continuity are verified per commit in _verify_credit_updated_at.
        touched_shards: list[int] = []
        for shard in sorted(ws_credit_rows):
            cr = ws_credit_rows[shard]
            pre_cr = pre_credit_rows.get(shard)
            cur_in_debt = _read_credit_in_debt(cr, context=(res_id, shard))
            if pre_cr is None:
                touched_shards.append(shard)
                continue
            cur_snap = {
                **{col: cr[col] for col in _CREDIT_COUNTER_COLS},
                "in_debt": cur_in_debt,
                "updated_at": cr.get("updated_at"),
            }
            if any(not _strict_same(cur_snap[col], pre_cr[col]) for col in _CREDIT_SNAPSHOT_COLS):
                touched_shards.append(shard)
        cur_payment_claims = _snapshot_payment_claims(db, res_id, ws_id=ws) or {}
        pause_states = {
            (tuple(causes), epoch)
            for shard, cr in ws_credit_rows.items()
            for causes, epoch in (_read_credit_pause_state(cr, context=(res_id, shard)),)
        }
        assert len(pause_states) <= 1, (res_id, "credit shard billing pause state diverged", pause_states)
        pause_causes: list[str] = list(next(iter(pause_states))[0]) if pause_states else []
        pause_epoch: int = next(iter(pause_states))[1] if pause_states else 0
        ws_rows = getattr(db, "rows", None)
        ws_entity = ws_rows.get(("workspace", ws)) if isinstance(ws_rows, Mapping) else None
        if cur_payment_claims or pre_payment_claims or pause_causes or pause_epoch != 0 or ws_entity is not None:
            result["payment_claims"] = [
                {
                    "event_id": event_id,
                    "recovery_target": cur_payment_claims[event_id]["recovery_target"],
                    "recovered_micro": cur_payment_claims[event_id]["recovered_micro"],
                    "unrecovered_micro": cur_payment_claims[event_id]["unrecovered_micro"],
                    "debit_status": cur_payment_claims[event_id]["debit_status"],
                }
                for event_id in sorted(cur_payment_claims)
            ]
            result["billing_pause_causes"] = pause_causes
            result["pause_epoch"] = pause_epoch
            if ws_entity is not None and hasattr(ws_entity, "body"):
                ws_body = json.loads(ws_entity.body)
                assert type(ws_body.get("billing_paused")) is bool, (res_id, "workspace.billing_paused", ws_body.get("billing_paused"))
                result["workspace_billing_paused"] = ws_body["billing_paused"]
                result["workspace_updated_at_set"] = getattr(ws_entity, "updated_at", None) is not None
                if "billing_pause_causes" in ws_body:
                    raw_ws_causes = ws_body["billing_pause_causes"]
                    assert type(raw_ws_causes) is list and all(type(item) is str for item in raw_ws_causes), (
                        res_id, "workspace.billing_pause_causes", raw_ws_causes,
                    )
                    result["workspace_billing_pause_causes"] = list(raw_ws_causes)
                if "billing_pause_reason" in ws_body:
                    result["workspace_billing_pause_reason"] = ws_body["billing_pause_reason"]
        if any(shard != credit_shard for shard in touched_shards):
            result["credit_shards"] = [
                {
                    "shard": shard,
                    "total_credits": ws_credit_rows[shard]["total_credits"],
                    "total_usage": ws_credit_rows[shard]["total_usage"],
                    "reserved": ws_credit_rows[shard]["reserved"],
                    "in_debt": _read_credit_in_debt(ws_credit_rows[shard], context=(res_id, shard)),
                    "updated_at_set": ws_credit_rows[shard].get("updated_at") is not None,
                }
                for shard in touched_shards
            ]
    key_table = db.typed.get(KEY_LIMIT_TABLE, {})
    if is_leased and expect_key_booking and auth_id is not None and kh is not None:
        usage_shard = _resolve_leased_usage_shard(
            db, store, key_hash=kh, auth_id=auth_id, key_table=key_table, shard_count=leased_shard_count,
        )
    elif (
        expect_key_booking
        and kh is not None
        and res_row.get("settled") is True
        and key_shard != 0
        and (kh, key_shard) not in key_table
        and _strict_same(res_row.get("key_reserved_micro"), 0)
        and type(res_row.get("actual_micro")) is int
        and int(res_row["actual_micro"]) > 0
        and (kh, 0) in key_table
    ):
        # Mirrors _release_key_or_skip_deleted's zero-hold paid fallback to shard 0.
        usage_shard = 0
    else:
        usage_shard = key_shard
    target_key_pre_baseline: Mapping[str, Any] | None = (
        pre_key_windows.get(usage_shard) if pre_key_windows is not None else None
    )
    post_booking_key: dict[str, Any] | None = None
    if kh is not None and commits is not None:
        target_key_pre_baseline, post_booking_key = _verify_key_commits(
            db, res_id=res_id, kh=str(kh), usage_shard=usage_shard,
            pre_key_windows=pre_key_windows,
            allow_key_booking=bool(res_row.get("settled") is True and not pre_res_settled and expect_key_booking),
            commits=commits, scope=resolved_scope,
        )
    elif kh is not None and pre_key_windows is not None:
        for (row_kh, shard), other_kr in key_table.items():
            if row_kh != kh or int(shard) == usage_shard:
                continue
            assert int(shard) in pre_key_windows, (res_id, shard, "unexpected key shard created")
            pre_other = pre_key_windows[int(shard)]
            for col in _KEY_SNAPSHOT_COLS:
                assert _strict_same(other_kr.get(col), pre_other.get(col)), (
                    res_id, shard, col, "unexpected write to non-target key shard",
                    pre_other.get(col), other_kr.get(col),
                )
        for shard in pre_key_windows:
            if shard != usage_shard:
                assert (kh, shard) in key_table, (res_id, shard, "non-target key shard removed")
    if kh is not None and (kh, usage_shard) in key_table:
        kr = key_table[(kh, usage_shard)]
        if usage_shard != key_shard:
            result["key_usage_shard"] = usage_shard
        result["key_usage"] = kr["usage"]
        result["key_byok_usage"] = kr["byok_usage"]
        result["key_reserved"] = kr["reserved"]
        result["key_day_usage"] = kr["day_usage"]
        result["key_week_usage"] = kr["week_usage"]
        result["key_month_usage"] = kr["month_usage"]
        if expected_window_floors is None:
            fallback_floors = spend_windows.window_floors(dt.datetime.fromtimestamp(now, dt.UTC))
            floors_low: Mapping[str, dt.datetime] = fallback_floors
            floors_high: Mapping[str, dt.datetime] = fallback_floors
        else:
            floors_low, floors_high = expected_window_floors
        newly_settled = res_row.get("settled") is True and not pre_res_settled
        pre_target = target_key_pre_baseline
        checked_kr = post_booking_key if post_booking_key is not None else kr
        for window_name, col_name in _KEY_WINDOW_COLS:
            start_val = checked_kr.get(col_name)
            final_start_val = kr.get(col_name)
            must_match_floor = newly_settled and expect_key_booking
            if must_match_floor:
                assert start_val is not None, (res_id, usage_shard, col_name, "missing window start on newly settled reservation")
            elif commits is None and pre_target is not None:
                assert _strict_same(start_val, pre_target.get(col_name)), (
                    res_id, usage_shard, col_name, "operation without key booking altered key window start",
                    pre_target.get(col_name), start_val,
                )
            if start_val is not None:
                _assert_utc_datetime(start_val, context=(res_id, usage_shard, col_name))
                if must_match_floor:
                    low_floor = floors_low[window_name]
                    high_floor = floors_high[window_name]
                    pre_start = pre_target.get(col_name) if pre_target is not None else None
                    if pre_start is not None:
                        _assert_utc_datetime(pre_start, context=(res_id, usage_shard, col_name, "prior"))
                    expected_low = pre_start if (pre_start is not None and pre_start >= low_floor) else low_floor
                    expected_high = pre_start if (pre_start is not None and pre_start >= high_floor) else high_floor
                    if expected_low == expected_high:
                        assert start_val == expected_low, (
                            res_id, usage_shard, col_name,
                            "booked window did not preserve later prior start" if expected_low != low_floor else "window floor mismatch",
                            start_val, expected_low, low_floor,
                        )
                    else:
                        assert (
                            expected_low <= start_val <= expected_high
                            and start_val == spend_windows.window_floors(start_val)[window_name]
                        ), (
                            res_id, usage_shard, col_name, "window floor mismatch across booking window",
                            start_val, expected_low, expected_high,
                        )
            if final_start_val is None:
                result[f"key_{col_name}"] = None
            else:
                _assert_utc_datetime(final_start_val, context=(res_id, usage_shard, col_name, "final"))
                result[f"key_{col_name}"] = final_start_val.isoformat().replace("+00:00", "Z")
        if post_booking_key is not None and any(
            not _strict_same(post_booking_key.get(col), kr.get(col)) for col in _KEY_SNAPSHOT_COLS
        ):
            result["post_booking_key"] = {
                **{f"key_{col}": post_booking_key[col] for col in _KEY_COUNTER_COLS},
                **{
                    f"key_{col_name}": (
                        None if post_booking_key.get(col_name) is None
                        else post_booking_key[col_name].isoformat().replace("+00:00", "Z")
                    )
                    for _wn, col_name in _KEY_WINDOW_COLS
                },
            }
    return result


def _extract_generation_row(gen_id: str, gen_row: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    raw_payload = gen_row.get("payload")
    assert type(raw_payload) is str, (gen_id, type(raw_payload))
    payload = json.loads(raw_payload)
    assert isinstance(payload, dict) and _strict_same(gen_id, payload.get("id")), (gen_id, payload)
    for col_name, payload_key in (("generation_id", "id"), ("workspace_id", "workspace_id"), ("key_hash", "key_hash")):
        assert col_name in gen_row, (gen_id, col_name)
        assert _strict_same(gen_row[col_name], payload.get(payload_key)), (gen_id, col_name, gen_row[col_name], payload.get(payload_key))
    assert "created_at" in gen_row, (gen_id, "created_at")
    _assert_utc_timestamp_matches_iso(gen_row["created_at"], payload.get("created_at"), context=(gen_id, "created_at"))
    return {**payload, "terminal_at_set": gen_row.get("terminal_at") is not None}, raw_payload


def _extract_generation(db: Any, *, scope: _TargetScope | None = None) -> dict[str, Any] | None:
    if db is None or not db.generation_records:
        return None
    if scope is not None:
        if scope.gen_id is None:
            return None
        gen_row = db.generation_records.get(scope.gen_id)
        if gen_row is None:
            return None
        extracted, _raw_payload = _extract_generation_row(scope.gen_id, gen_row)
        return extracted
    assert len(db.generation_records) == 1, sorted(db.generation_records)
    gen_id, gen_row = next(iter(db.generation_records.items()))
    extracted, _raw_payload = _extract_generation_row(str(gen_id), gen_row)
    return extracted


def _assert_only_allowed_row_changes(
    pre_row: Mapping[str, Any],
    post_row: Mapping[str, Any],
    allowed: frozenset[str],
    *,
    context: tuple[Any, ...],
) -> None:
    for col in sorted((set(pre_row) | set(post_row)) - allowed):
        assert (col in pre_row) == (col in post_row) and _strict_same(pre_row.get(col), post_row.get(col)), (
            *context, col, "unexpected column change", pre_row.get(col), post_row.get(col),
        )


def _decode_legacy_entity_entry(
    ekind: str,
    eid: str,
    entry: tuple[int, Any, str | None],
    *,
    context: tuple[Any, ...],
) -> tuple[dict[str, Any], str, Any]:
    _version, updated_at, raw_body = entry
    assert type(raw_body) is str, (*context, ekind, eid, "body must be str", type(raw_body))
    payload = json.loads(raw_body)
    assert type(payload) is dict, (*context, ekind, eid, "body must decode to dict", type(payload))
    return (
        {
            "id": eid,
            "body": payload,
            "body_raw_sha256": hashlib.sha256(raw_body.encode("utf-8")).hexdigest(),
            "updated_at_set": updated_at is not None,
        },
        raw_body,
        updated_at,
    )


def _matches_gen_ws_index(eid: str, gen_id: str | None, ws_id: str | None = None) -> bool:
    if gen_id is None or not eid.endswith((f"#{gen_id}", f":{gen_id}")):
        return False
    return ws_id is None or eid.startswith((f"{ws_id}#", f"{ws_id}:"))


def _snapshot_legacy_entities(
    db: Any, auth_id: str | None, gen_id: str | None, *, ws_id: str | None = None,
) -> dict[tuple[str, str], tuple[int, Any, str | None]]:
    rows = getattr(db, "rows", None) if db is not None else None
    if not isinstance(rows, Mapping):
        return {}
    snap: dict[tuple[str, str], tuple[int, Any, str | None]] = {}
    for (ekind, eid), row in rows.items():
        if not hasattr(row, "body"):
            continue
        if (
            (ekind == "gateway_authorization" and auth_id is not None and eid == auth_id)
            or (ekind == "generation" and gen_id is not None and eid == gen_id)
            or (ekind == "generation_by_workspace" and _matches_gen_ws_index(str(eid), gen_id, ws_id))
        ):
            snap[(str(ekind), str(eid))] = (int(row.version), getattr(row, "updated_at", None), getattr(row, "body", None))
    return snap


def _entity_tuple_same(
    left: tuple[int, Any, str | None] | None, right: tuple[int, Any, str | None] | None,
) -> bool:
    if left is None or right is None:
        return left is right
    return _strict_same(left[0], right[0]) and _strict_same(left[1], right[1]) and _strict_same(left[2], right[2])


def _verify_legacy_records(
    commits: Sequence[_ObservedCommit],
    *,
    db: Any,
    auth_id: str | None,
    res_id: str | None,
    ws_id: str | None,
    key_hash: str | None,
    pre_legacy: Mapping[tuple[str, str], tuple[int, Any, str | None]],
    pre_gateway_request_id: Any,
    commit_before: dt.datetime,
    commit_after: dt.datetime,
    case_id: str,
    scope: _TargetScope | None = None,
) -> dict[str, Any] | None:
    """Validate target legacy tr_entities writes and preserve their identity and contents."""
    resolved_scope = _ensure_target_scope(scope, auth_id, res_id)
    gen_id = resolved_scope.gen_id
    tracked = dict(pre_legacy)
    writes_by_key: dict[tuple[str, str], list[tuple[str | None, tuple[int, Any, str | None] | None]]] = {}

    def _is_target_legacy(key: tuple[str, str]) -> bool:
        ekind, eid = key
        if ekind == "gateway_authorization":
            return auth_id is not None and eid == auth_id
        if ekind == "generation":
            return gen_id is not None and eid == gen_id
        if ekind == "generation_by_workspace":
            return _matches_gen_ws_index(eid, gen_id, ws_id)
        return False

    for commit in commits:
        legacy_keys = sorted(
            k for k in (set(commit.entity_pre) | set(commit.entity_post) | set(commit.entity_keys))
            if k[0] in _LEGACY_ENTITY_KINDS
        )
        for key in legacy_keys:
            pre_e = commit.entity_pre.get(key)
            post_e = commit.entity_post.get(key)
            if _is_target_legacy(key):
                if pre_e is not None:
                    assert key in tracked, (case_id, "legacy_entity", key, "created without commit")
                    assert _entity_tuple_same(tracked[key], pre_e), (
                        case_id, "legacy_entity", key, "changed between commits", tracked[key], pre_e,
                    )
                elif post_e is not None:
                    assert key not in tracked, (case_id, "legacy_entity", key, "deleted without commit")
                if post_e is not None:
                    tracked[key] = post_e
                else:
                    tracked.pop(key, None)
            if commit.owner is None and not commit.independent:
                assert not _is_target_legacy(key), (
                    case_id, "unrecognized transaction wrote target legacy entity", key, commit.seq,
                )
                continue
            if commit.independent:
                continue
            if _is_unrelated_commit(commit, resolved_scope):
                if post_e is not None:
                    ekind_u, eid_u = key
                    ua_u = post_e[1]
                    if ua_u is not None or commit.entity_updated_at_written.get(key) or commit.owner in _FINALIZER_OWNERS:
                        _verify_commit_op_timestamp(
                            ua_u, commit, commit_before=commit_before, commit_after=commit_after,
                            context=(case_id, "legacy_entity", commit.owner, commit.seq, ekind_u, eid_u, "updated_at"),
                        )
                continue
            if not _is_target_legacy(key):
                continue
            ekind, eid = key
            ctx = (case_id, "legacy_entity", commit.owner, commit.seq)
            assert post_e is not None, (*ctx, "owned commit deleted legacy entity", key)
            entry_dict, _raw_body, updated_at = _decode_legacy_entity_entry(ekind, eid, post_e, context=ctx)
            payload = entry_dict["body"]
            ua_writes = commit.entity_updated_at_written.get(key, ())
            if updated_at is not None or ua_writes or commit.owner in _FINALIZER_OWNERS:
                assert updated_at is not None, (*ctx, ekind, eid, "missing updated_at")
                _verify_commit_op_timestamp(
                    updated_at, commit, commit_before=commit_before, commit_after=commit_after,
                    context=(*ctx, ekind, eid, "updated_at"),
                )
                if ua_writes:
                    assert _strict_same(updated_at, ua_writes[-1]), (
                        *ctx, ekind, eid, "post updated_at mismatch", updated_at, ua_writes[-1],
                    )
            if ekind == "gateway_authorization":
                assert _strict_same(payload.get("id"), eid), (*ctx, ekind, eid, payload.get("id"))
                if pre_gateway_request_id is not _MISSING:
                    assert _strict_same(payload.get("gateway_request_id"), pre_gateway_request_id), (
                        *ctx, eid, "gateway_request_id payload changed",
                        pre_gateway_request_id, payload.get("gateway_request_id"),
                    )
                if pre_e is not None:
                    pre_dict, _pre_raw, _pre_ua = _decode_legacy_entity_entry(ekind, eid, pre_e, context=ctx)
                    pre_payload = pre_dict["body"]
                    is_settle = (
                        commit.owner in _FINALIZER_OWNERS
                        and pre_payload.get("settled") is not True
                        and payload.get("settled") is True
                    )
                    if is_settle:
                        for col in sorted(_LEGACY_AUTH_IMMUTABLE_KEYS):
                            if col in pre_payload:
                                assert col in payload and _strict_same(pre_payload[col], payload[col]), (
                                    *ctx, ekind, eid, col, pre_payload[col], payload.get(col),
                                )
                    else:
                        assert _row_dict_same(pre_payload, payload), (
                            *ctx, ekind, eid, "unexpected legacy authorization body change",
                        )
            elif ekind == "generation":
                assert _strict_same(payload.get("id"), eid), (*ctx, ekind, eid, payload.get("id"))
                if ws_id is not None:
                    assert _strict_same(payload.get("workspace_id"), ws_id), (
                        *ctx, ekind, eid, "workspace_id", ws_id, payload.get("workspace_id"),
                    )
                if key_hash is not None:
                    assert _strict_same(payload.get("key_hash"), key_hash), (
                        *ctx, ekind, eid, "key_hash", key_hash, payload.get("key_hash"),
                    )
                _parse_utc_iso(payload.get("created_at"), context=(*ctx, ekind, eid, "created_at"))
            elif ekind == "generation_by_workspace":
                if gen_id is not None:
                    assert _strict_same(payload.get("generation_id"), gen_id), (
                        *ctx, ekind, eid, "generation_id", gen_id, payload.get("generation_id"),
                    )
            writes_by_key.setdefault(key, []).append((commit.owner, post_e))
    cur_legacy = _snapshot_legacy_entities(db, auth_id, gen_id, ws_id=ws_id)
    assert set(cur_legacy) == set(tracked), (
        case_id, "legacy_entity", "row set changed without commit", sorted(tracked), sorted(cur_legacy),
    )
    for key, cur_e in cur_legacy.items():
        assert _entity_tuple_same(tracked[key], cur_e), (
            case_id, "legacy_entity", key, "changed without commit", tracked[key], cur_e,
        )
    keys_to_emit = sorted(set(writes_by_key) | set(cur_legacy))
    if not keys_to_emit:
        return None
    result: dict[str, Any] = {}
    ws_indexes: list[dict[str, Any]] = []
    replaced: list[dict[str, Any]] = []
    for ekind, eid in keys_to_emit:
        entries = writes_by_key.get((ekind, eid), ())
        final_e = cur_legacy.get((ekind, eid))
        final_entry = (
            _decode_legacy_entity_entry(ekind, eid, final_e, context=(case_id, "legacy_entity", "final"))[0]
            if final_e is not None
            else None
        )
        final_canon = None if final_entry is None else _canonical_json(final_entry)
        for idx, (_owner, row_e) in enumerate(entries):
            if row_e is None:
                continue
            decoded_entry = _decode_legacy_entity_entry(ekind, eid, row_e, context=(case_id, "legacy_entity"))[0]
            if idx == len(entries) - 1 and final_entry is not None:
                continue
            if _canonical_json(decoded_entry) != final_canon:
                replaced.append({"kind": ekind, **decoded_entry})
        if final_entry is not None:
            if ekind == "gateway_authorization":
                result["authorization"] = final_entry
            elif ekind == "generation":
                result["generation"] = final_entry
            elif ekind == "generation_by_workspace":
                ws_indexes.append(final_entry)
    if ws_indexes:
        result["generation_by_workspace"] = ws_indexes
    if replaced:
        result["replaced"] = replaced
    return result or None


def _benchmark_id_for_generation(gen_id: str) -> str:
    return f"bench-{uuid.uuid5(uuid.NAMESPACE_URL, gen_id).hex}"


@dataclass(frozen=True)
class _TargetScope:
    auth_id: str | None
    res_id: str | None
    ws_id: str | None = None
    key_hash: str | None = None
    gen_id: str | None = None
    benchmark_id: str | None = None
    other_gen_ids: frozenset[str] = frozenset()
    other_benchmark_ids: frozenset[str] = frozenset()


def _ensure_target_scope(
    scope: _TargetScope | None, auth_id: str | None, res_id: str | None,
) -> _TargetScope:
    if scope is not None:
        return scope
    gen_id = async_v1.generation_id_for_authorization(auth_id) if auth_id is not None else None
    bench_id = _benchmark_id_for_generation(gen_id) if gen_id is not None else None
    return _TargetScope(auth_id=auth_id, res_id=res_id, gen_id=gen_id, benchmark_id=bench_id)


def _snapshot_other_auth_ids(db: Any, auth_id: str | None) -> frozenset[str]:
    if db is None:
        return frozenset()
    found: set[str] = set()
    for aid in getattr(db, "gateway_authorizations", {}):
        aid_s = str(aid)
        if aid_s != auth_id:
            found.add(aid_s)
    rows = getattr(db, "rows", None)
    if isinstance(rows, Mapping):
        for ekind, eid in rows:
            if ekind == "gateway_authorization" and str(eid) != auth_id:
                found.add(str(eid))
    return frozenset(found)


def _build_target_scope(
    db: Any,
    auth_id: str | None,
    res_id: str | None,
    *,
    fallback_ws_id: str | None = None,
    fallback_key_hash: str | None = None,
    pre_other_auth_ids: frozenset[str] = frozenset(),
    pre_gen_ids: frozenset[str] = frozenset(),
    commits: Sequence[_ObservedCommit] = (),
) -> _TargetScope:
    ws_id: Any = fallback_ws_id
    key_hash: Any = fallback_key_hash
    if db is not None:
        if res_id is not None and res_id in getattr(db, "reservations", {}):
            res_r = db.reservations[res_id]
            ws_id = ws_id if ws_id is not None else res_r.get("workspace_id")
            key_hash = key_hash if key_hash is not None else res_r.get("key_hash")
        if auth_id is not None and auth_id in getattr(db, "gateway_authorizations", {}):
            auth_r = db.gateway_authorizations[auth_id]
            ws_id = ws_id if ws_id is not None else auth_r.get("workspace_id")
            key_hash = key_hash if key_hash is not None else auth_r.get("key_hash")
        if auth_id is not None and (ws_id is None or key_hash is None):
            rows = getattr(db, "rows", None)
            legacy_a = rows.get(("gateway_authorization", auth_id)) if isinstance(rows, Mapping) else None
            if legacy_a is not None and hasattr(legacy_a, "body") and type(legacy_a.body) is str:
                try:
                    decoded_a = json.loads(legacy_a.body)
                except ValueError:
                    decoded_a = None
                if isinstance(decoded_a, dict):
                    ws_id = ws_id if ws_id is not None else decoded_a.get("workspace_id")
                    key_hash = key_hash if key_hash is not None else decoded_a.get("key_hash")
        if auth_id is not None and ws_id is None:
            for (ob_aid, _ob_ik), ob_r in getattr(db, "settle_outbox", {}).items():
                if ob_aid == auth_id and ob_r.get("workspace_id") is not None:
                    ws_id = ob_r.get("workspace_id")
                    break
    gen_id = async_v1.generation_id_for_authorization(auth_id) if auth_id is not None else None
    bench_id = _benchmark_id_for_generation(gen_id) if gen_id is not None else None
    other_auths: set[str] = set(pre_other_auth_ids)
    other_gens: set[str] = {gid for gid in pre_gen_ids if gid != gen_id}
    for commit in commits:
        actor = commit.call_actor or commit.booking_actor
        if not commit.independent and (commit.owner is None or actor != "worker"):
            continue
        for t in commit.transitions:
            if t.authorization_id is not None and t.authorization_id != auth_id:
                other_auths.add(t.authorization_id)
        for aid in commit.auth_written:
            if aid != auth_id:
                other_auths.add(aid)
        for aid, _ik in commit.outbox_written:
            if aid != auth_id:
                other_auths.add(aid)
        for ekind, eid in commit.entity_keys:
            if ekind == "gateway_authorization" and eid != auth_id:
                other_auths.add(eid)
        if commit.independent:
            for gid in commit.gen_rows:
                if gid != gen_id:
                    other_gens.add(gid)
    for aid in other_auths:
        og = async_v1.generation_id_for_authorization(aid)
        if og != gen_id:
            other_gens.add(og)
    other_benches = {_benchmark_id_for_generation(gid) for gid in other_gens}
    if bench_id is not None:
        other_benches.discard(bench_id)
    return _TargetScope(
        auth_id=auth_id,
        res_id=res_id,
        ws_id=None if ws_id is None else str(ws_id),
        key_hash=None if key_hash is None else str(key_hash),
        gen_id=gen_id,
        benchmark_id=bench_id,
        other_gen_ids=frozenset(other_gens),
        other_benchmark_ids=frozenset(other_benches),
    )


def _commit_counter_identities(commit: _ObservedCommit) -> tuple[set[str], set[str], set[str], set[str]]:
    credit_ws = (
        set(commit.credit_workspaces)
        | {ws for ws, _s in commit.credit_pre}
        | {ws for ws, _s in commit.credit_post}
        | {ws for ws, _s in commit.credit_updated_at_written}
        | {ws for ws, *_rest in commit.credit_extra_changed}
        | {rc.workspace_id for rc in commit.release_credit_calls}
    )
    key_ids = (
        set(commit.key_hashes)
        | {kh for kh, _s in commit.key_pre}
        | {kh for kh, _s in commit.key_post}
        | {kh for kh, _s in commit.key_meta_pre}
        | {kh for kh, _s in commit.key_meta_post}
    )
    trust_ws = (
        set(commit.trust_workspaces)
        | {ws for ws, _eid in commit.payment_claims_pre}
        | {ws for ws, _eid in commit.payment_claims_post}
        | {ws for ws, *_rest in commit.trust_nonclaim_writes}
    )
    ws_ids = (
        set(commit.ws_entity_written)
        | set(commit.ws_updated_at_written)
        | set(commit.ws_pre)
        | set(commit.ws_post)
    )
    return credit_ws, key_ids, trust_ws, ws_ids


def _verify_unrelated_commit_identities(commit: _ObservedCommit, *, ctx: tuple[Any, ...]) -> None:
    """Confirm an unrelated worker commit writes counters only for its own authorization or reservation."""
    credit_ws, key_ids, trust_ws, ws_ids = _commit_counter_identities(commit)
    touched_ws = credit_ws | trust_ws | ws_ids
    if not touched_ws and not key_ids:
        return
    allowed_ws: set[str] = set()
    allowed_keys: set[str] = set()
    for row in (*commit.auth_post.values(), *commit.auth_pre.values(), *commit.res_post.values(), *commit.res_pre.values()):
        ws_val = row.get("workspace_id")
        if ws_val is not None:
            allowed_ws.add(str(ws_val))
        kh_val = row.get("key_hash")
        if kh_val is not None:
            allowed_keys.add(str(kh_val))
    for ob_row in (*commit.outbox_post.values(), *commit.outbox_pre.values()):
        ws_val = ob_row.get("workspace_id")
        if ws_val is not None:
            allowed_ws.add(str(ws_val))
    for (ekind, _eid), entry in (*commit.entity_post.items(), *commit.entity_pre.items()):
        if ekind != "gateway_authorization" or type(entry[2]) is not str:
            continue
        doc = json.loads(entry[2])
        if isinstance(doc, dict):
            if doc.get("workspace_id") is not None:
                allowed_ws.add(str(doc["workspace_id"]))
            if doc.get("key_hash") is not None:
                allowed_keys.add(str(doc["key_hash"]))
    for c_ws in sorted(touched_ws):
        assert c_ws in allowed_ws, (*ctx, "unrelated commit wrote unexpected workspace", sorted(allowed_ws), c_ws)
    for c_kh in sorted(key_ids):
        assert c_kh in allowed_keys, (*ctx, "unrelated commit wrote unexpected key", sorted(allowed_keys), c_kh)


def _unrelated_auth_doc(commit: _ObservedCommit, auth_id: str, *, pre: bool = False) -> dict[str, Any] | None:
    typed_tbl = commit.auth_pre if pre else commit.auth_post
    typed_row = typed_tbl.get(auth_id)
    if typed_row is not None:
        raw_payload = typed_row.get("payload")
        if type(raw_payload) is str:
            decoded = json.loads(raw_payload)
            if isinstance(decoded, dict):
                return decoded
        return dict(typed_row)
    ent_tbl = commit.entity_pre if pre else commit.entity_post
    legacy_ent = ent_tbl.get(("gateway_authorization", auth_id))
    if legacy_ent is not None and type(legacy_ent[2]) is str:
        decoded_l = json.loads(legacy_ent[2])
        if isinstance(decoded_l, dict):
            return decoded_l
    return None


def _expected_unrelated_payouts(
    commit: _ObservedCommit,
    settled_other_auths: set[str],
    *,
    ctx: tuple[Any, ...],
) -> dict[tuple[str, str], tuple[str, str, int, str, str]]:
    """Compute the exact expected payout set from each settled authorization and its frozen/call input."""
    expected: dict[tuple[str, str], tuple[str, str, int, str, str]] = {}
    for m_aid in sorted(settled_other_auths):
        auth_doc = _unrelated_auth_doc(commit, m_aid)
        if auth_doc is None or auth_doc.get("settled") is not True:
            continue
        pre_doc = _unrelated_auth_doc(commit, m_aid, pre=True)
        if pre_doc is not None:
            for cfg_key in _AUTH_PAYOUT_CONFIG_KEYS:
                if cfg_key in pre_doc or cfg_key in auth_doc:
                    default_val = _auth_payout_config_default(cfg_key)
                    pre_val = pre_doc.get(cfg_key, default_val)
                    post_val = auth_doc.get(cfg_key, default_val)
                    assert _strict_same(pre_val, post_val), (
                        *ctx, m_aid, "authorization payout config changed during settle",
                        cfg_key, pre_val, post_val,
                    )
        outcome = auth_doc.get("finalization_outcome")
        is_success = (outcome == "reaped_snapshot") if commit.owner == "reap_finalize" else (outcome != "refunded")
        pcall = (
            commit.payout_call
            if (commit.payout_call is not None and commit.payout_call.authorization_id == m_aid)
            else None
        )
        if commit.owner == "typed_finalize" and pcall is not None and pcall.success is not None:
            assert pcall.success == is_success, (
                *ctx, m_aid, "payout call success disagrees with authorization outcome", pcall.success, outcome,
            )
        if not is_success:
            continue
        finalized_cost = auth_doc.get("finalized_cost_microdollars")
        assert type(finalized_cost) is int and finalized_cost >= 0, (
            *ctx, m_aid, "invalid finalized_cost_microdollars", finalized_cost,
        )
        ws_id = auth_doc.get("workspace_id")
        fpi = (
            commit.frozen_payout_input
            if (commit.frozen_payout_input is not None and commit.frozen_payout_input.authorization_id == m_aid)
            else None
        )
        if commit.owner == "typed_finalize" and fpi is not None:
            assert fpi.intent_kind == "settle", (
                *ctx, m_aid, "frozen intent_kind disagrees with settled outcome", fpi.intent_kind,
            )
            assert fpi.actual_cost_micro == finalized_cost, (
                *ctx, m_aid, "frozen actual_cost_micro disagrees with finalized cost",
                fpi.actual_cost_micro, finalized_cost,
            )

        def _add(kind: str, owner_uid: Any, amount: int, cm_id: Any, _aid: str = m_aid, _ws: Any = ws_id) -> None:
            if amount <= 0:
                return
            assert type(owner_uid) is str and owner_uid.strip(), (*ctx, _aid, kind, "missing payout owner", owner_uid)
            assert type(cm_id) is str and bool(cm_id), (*ctx, _aid, kind, "missing payout model or app id", cm_id)
            assert type(_ws) is str and bool(_ws), (*ctx, _aid, kind, "missing payout workspace", _ws)
            pk = (f"user:{owner_uid}", _PAYOUT_KINDS[kind](_aid))
            assert pk not in expected, (*ctx, _aid, "duplicate expected payout key", pk)
            expected[pk] = (kind, owner_uid, amount, cm_id, _ws)

        raw_app_bps = auth_doc.get("app_markup_basis_points")
        app_bps = 0 if raw_app_bps is None else raw_app_bps
        app_markup = 0
        if type(app_bps) is int and app_bps > 0:
            app_markup = app_markup_microdollars_from_charge(finalized_cost, app_bps)
            derived_app = min(app_markup_owner_share_microdollars(app_markup), app_markup)
            app_owner = auth_doc.get("app_owner_user_id")
            app_id = auth_doc.get("app_id")
            if commit.owner == "typed_finalize" and fpi is not None:
                f_amt, f_owner, f_app = fpi.app_markup
                if f_amt is not None:
                    assert _strict_same(f_amt, derived_app), (*ctx, m_aid, "frozen app markup payout mismatch", derived_app, f_amt)
                if f_owner is not None:
                    assert _strict_same(f_owner, app_owner), (*ctx, m_aid, "frozen app owner mismatch", app_owner, f_owner)
                if f_app is not None:
                    assert _strict_same(f_app, app_id), (*ctx, m_aid, "frozen app id mismatch", app_id, f_app)
            _add("app_markup_payout", app_owner, derived_app, app_id)
        elif commit.owner == "typed_finalize" and fpi is not None:
            assert fpi.app_markup == (None, None, None), (
                *ctx, m_aid, "frozen app markup present without authorization bps", fpi.app_markup,
            )
        if commit.owner == "reap_finalize":
            continue

        auth_um_id = auth_doc.get("user_provided_model_id")
        auth_um_owner = auth_doc.get("user_model_owner_user_id")
        if fpi is not None:
            if fpi.user_model != (None, None, None):
                f_amt, f_owner, f_model = fpi.user_model
                assert type(f_amt) is int and 0 <= f_amt <= max(0, finalized_cost - app_markup), (
                    *ctx, m_aid, "invalid frozen user model payout amount", f_amt, finalized_cost, app_markup,
                )
                assert type(auth_um_owner) is str and auth_um_owner.strip() and _strict_same(f_owner, auth_um_owner), (
                    *ctx, m_aid, "user model owner mismatch", auth_um_owner, f_owner,
                )
                assert type(auth_um_id) is str and auth_um_id.strip() and _strict_same(f_model, auth_um_id), (
                    *ctx, m_aid, "user model id mismatch", auth_um_id, f_model,
                )
                _add("custom_model_payout", auth_um_owner, f_amt, auth_um_id)
        elif pcall is not None and pcall.user_model is not None:
            c_owner, c_model, c_amt, c_ws = pcall.user_model
            assert type(c_amt) is int and c_amt >= 0, (*ctx, m_aid, "invalid user model payout call amount", c_amt)
            if c_amt > 0:
                assert type(auth_um_owner) is str and auth_um_owner.strip() and _strict_same(c_owner, auth_um_owner), (
                    *ctx, m_aid, "user model owner mismatch", auth_um_owner, c_owner,
                )
                assert type(auth_um_id) is str and auth_um_id.strip() and _strict_same(c_model, auth_um_id), (
                    *ctx, m_aid, "user model id mismatch", auth_um_id, c_model,
                )
                assert _strict_same(c_ws, ws_id), (*ctx, m_aid, "user model payout workspace mismatch", ws_id, c_ws)
                want_um = owner_share_microdollars(max(0, finalized_cost - app_markup))
                assert c_amt == want_um, (*ctx, m_aid, "user model payout amount mismatch", want_um, c_amt)
                _add("custom_model_payout", auth_um_owner, c_amt, auth_um_id)

        raw_cm_bps = auth_doc.get("custom_model_markup_basis_points")
        cm_bps = 0 if raw_cm_bps is None else raw_cm_bps
        auth_cm_id = auth_doc.get("custom_model_id")
        auth_cm_owner = auth_doc.get("custom_model_owner_user_id")
        if type(cm_bps) is int and cm_bps > 0:
            if fpi is not None:
                f_markup, f_amt, f_owner, f_model = fpi.custom_model_markup
                assert type(f_markup) is int and 0 <= f_markup <= finalized_cost, (
                    *ctx, m_aid, "invalid frozen custom model markup", f_markup, finalized_cost,
                )
                derived_cm = custom_model_markup_owner_share_microdollars(f_markup)
                assert _strict_same(f_amt, derived_cm), (
                    *ctx, m_aid, "frozen custom model markup payout mismatch", derived_cm, f_amt,
                )
                assert type(auth_cm_owner) is str and auth_cm_owner.strip() and _strict_same(f_owner, auth_cm_owner), (
                    *ctx, m_aid, "custom model markup owner mismatch", auth_cm_owner, f_owner,
                )
                assert type(auth_cm_id) is str and auth_cm_id.strip() and _strict_same(f_model, auth_cm_id), (
                    *ctx, m_aid, "custom model markup id mismatch", auth_cm_id, f_model,
                )
                _add("custom_model_markup_payout", auth_cm_owner, derived_cm, auth_cm_id)
            elif pcall is not None and pcall.custom_model_markup is not None:
                c_owner, c_model, c_amt, c_ws = pcall.custom_model_markup
                assert type(c_amt) is int and c_amt >= 0, (*ctx, m_aid, "invalid custom model markup payout call amount", c_amt)
                if c_amt > 0:
                    assert type(auth_cm_owner) is str and auth_cm_owner.strip() and _strict_same(c_owner, auth_cm_owner), (
                        *ctx, m_aid, "custom model markup owner mismatch", auth_cm_owner, c_owner,
                    )
                    assert type(auth_cm_id) is str and auth_cm_id.strip() and _strict_same(c_model, auth_cm_id), (
                        *ctx, m_aid, "custom model markup id mismatch", auth_cm_id, c_model,
                    )
                    assert _strict_same(c_ws, ws_id), (*ctx, m_aid, "custom model markup payout workspace mismatch", ws_id, c_ws)
                    assert c_amt <= custom_model_markup_owner_share_microdollars(finalized_cost), (
                        *ctx, m_aid, "custom model markup payout exceeds bound", c_amt, finalized_cost,
                    )
                    _add("custom_model_markup_payout", auth_cm_owner, c_amt, auth_cm_id)
        else:
            if fpi is not None:
                assert fpi.custom_model_markup == (None, None, None, None), (
                    *ctx, m_aid, "frozen custom model markup present without authorization bps", fpi.custom_model_markup,
                )
            if pcall is not None and pcall.custom_model_markup is not None:
                assert type(pcall.custom_model_markup[2]) is int and pcall.custom_model_markup[2] == 0, (
                    *ctx, m_aid, "custom model markup payout call without authorization bps", pcall.custom_model_markup,
                )
    return expected


def _verify_unrelated_payouts(
    commit: _ObservedCommit,
    scope: _TargetScope,
    *,
    commit_before: dt.datetime | None,
    commit_after: dt.datetime | None,
    ctx: tuple[Any, ...],
) -> None:
    """Validate supported credit-movement and earnings-balance payout writes on a proven non-target settle."""
    if commit.owner == _USER_MODEL_SLOT_RELEASE_OWNER and _is_valid_unrelated_slot_release(commit, scope):
        return
    has_payout_writes = bool(
        commit.other_writes or commit.payout_ops
        or commit.movement_pre or commit.movement_post
        or commit.earnings_pre or commit.earnings_post
    )
    settled_other_auths = {
        t.authorization_id for t in commit.transitions
        if t.authorization_id is not None and t.authorization_id != scope.auth_id
    }
    if not has_payout_writes:
        if commit.owner in _PAYOUT_OWNERS and settled_other_auths:
            expected_all = _expected_unrelated_payouts(commit, settled_other_auths, ctx=ctx)
            expected_new = {pk: exp for pk, exp in expected_all.items() if pk not in commit.pre_existing_movements}
            assert not expected_new, (
                *ctx, _CREDIT_MOVEMENT_TABLE, "payout movements do not match expected set",
                sorted(expected_new, key=repr), [],
            )
        return
    assert commit.owner in _PAYOUT_OWNERS, (*ctx, "unexpected owner wrote payout tables", commit.other_writes)
    assert settled_other_auths, (*ctx, "payout write without proven non-target settlement", commit.other_writes)
    for tag, tbl, pk in commit.payout_ops:
        if tbl == _CREDIT_MOVEMENT_TABLE:
            assert tag in ("insert_typed_dml", "insert_typed"), (
                *ctx, "unsupported credit movement write operation", tag, pk,
            )
        elif tbl == _EARNINGS_BALANCE_TABLE:
            assert tag in ("insert_typed_dml", "update_typed", "upsert_typed", "insert_typed"), (
                *ctx, "unsupported earnings balance write operation", tag, pk,
            )
    allowed_kinds = frozenset({"app_markup_payout"}) if commit.owner == "reap_finalize" else frozenset(_PAYOUT_KINDS)
    raw_m_keys: set[Any] = (
        set(commit.movement_pre)
        | set(commit.movement_post)
        | {item[1] for item in commit.other_writes if item[0] == _CREDIT_MOVEMENT_TABLE}
    )
    expected_earned: dict[str, int] = {}
    for pk in sorted(raw_m_keys, key=repr):
        assert type(pk) is tuple and len(pk) == 2 and type(pk[0]) is str and type(pk[1]) is str, (
            *ctx, _CREDIT_MOVEMENT_TABLE, "invalid primary key", pk,
        )
        account_id, movement_id = pk
        assert pk not in commit.movement_pre and pk in commit.movement_post, (
            *ctx, _CREDIT_MOVEMENT_TABLE, "movement must be newly inserted", pk,
        )
        row = commit.movement_post[pk]
        extra_cols = sorted(set(row) - _CREDIT_MOVEMENT_COLS)
        assert not extra_cols, (*ctx, _CREDIT_MOVEMENT_TABLE, pk, "unexpected columns", extra_cols)
        assert _strict_same(row.get("account_id"), account_id) and _strict_same(row.get("movement_id"), movement_id), (
            *ctx, _CREDIT_MOVEMENT_TABLE, pk, "key column mismatch",
        )
        kind = row.get("kind")
        assert type(kind) is str and kind in allowed_kinds, (
            *ctx, _CREDIT_MOVEMENT_TABLE, pk, "unsupported payout kind", kind,
        )
        m_aid = row.get("authorization_id")
        assert type(m_aid) is str and m_aid in settled_other_auths, (
            *ctx, _CREDIT_MOVEMENT_TABLE, pk, "payout authorization not settled in commit", m_aid,
        )
        expected_mid = _PAYOUT_KINDS[kind](m_aid)
        assert _strict_same(movement_id, expected_mid), (
            *ctx, _CREDIT_MOVEMENT_TABLE, pk, "movement_id mismatch", expected_mid, movement_id,
        )
        assert account_id.startswith("user:") and len(account_id) > 5, (
            *ctx, _CREDIT_MOVEMENT_TABLE, pk, "invalid payout account_id", account_id,
        )
        user_id = account_id.removeprefix("user:")
        amount = row.get("amount_microdollars")
        assert type(amount) is int and amount > 0, (
            *ctx, _CREDIT_MOVEMENT_TABLE, pk, "invalid payout amount", amount,
        )
        auth_doc = _unrelated_auth_doc(commit, m_aid)
        assert auth_doc is not None and auth_doc.get("settled") is True, (
            *ctx, _CREDIT_MOVEMENT_TABLE, pk, "missing settled authorization for payout", m_aid,
        )
        counterparty = row.get("counterparty_account_id")
        assert type(counterparty) is str and _strict_same(counterparty, auth_doc.get("workspace_id")), (
            *ctx, _CREDIT_MOVEMENT_TABLE, pk, "counterparty workspace mismatch",
            auth_doc.get("workspace_id"), counterparty,
        )
        finalized_cost = auth_doc.get("finalized_cost_microdollars")
        assert type(finalized_cost) is int and amount <= finalized_cost, (
            *ctx, _CREDIT_MOVEMENT_TABLE, pk, "payout exceeds finalized cost", amount, finalized_cost,
        )
        if kind == "app_markup_payout":
            bps = auth_doc.get("app_markup_basis_points")
            assert type(bps) is int and bps > 0, (*ctx, _CREDIT_MOVEMENT_TABLE, pk, "missing app markup bps", bps)
            assert _strict_same(user_id, auth_doc.get("app_owner_user_id")), (
                *ctx, _CREDIT_MOVEMENT_TABLE, pk, "app owner mismatch", auth_doc.get("app_owner_user_id"), user_id,
            )
            assert _strict_same(row.get("custom_model_id"), auth_doc.get("app_id")), (
                *ctx, _CREDIT_MOVEMENT_TABLE, pk, "app id mismatch", auth_doc.get("app_id"), row.get("custom_model_id"),
            )
            markup = app_markup_microdollars_from_charge(finalized_cost, bps)
            expected_amt = min(app_markup_owner_share_microdollars(markup), markup)
            assert amount == expected_amt, (
                *ctx, _CREDIT_MOVEMENT_TABLE, pk, "app markup payout amount mismatch", expected_amt, amount,
            )
        elif kind == "custom_model_markup_payout":
            bps = auth_doc.get("custom_model_markup_basis_points")
            assert type(bps) is int and bps > 0, (
                *ctx, _CREDIT_MOVEMENT_TABLE, pk, "missing custom model markup bps", bps,
            )
            assert _strict_same(user_id, auth_doc.get("custom_model_owner_user_id")), (
                *ctx, _CREDIT_MOVEMENT_TABLE, pk, "custom model markup owner mismatch",
                auth_doc.get("custom_model_owner_user_id"), user_id,
            )
            assert _strict_same(row.get("custom_model_id"), auth_doc.get("custom_model_id")), (
                *ctx, _CREDIT_MOVEMENT_TABLE, pk, "custom model markup id mismatch",
                auth_doc.get("custom_model_id"), row.get("custom_model_id"),
            )
        else:
            cm_id = row.get("custom_model_id")
            assert type(cm_id) is str and bool(cm_id), (*ctx, _CREDIT_MOVEMENT_TABLE, pk, "missing custom_model_id")
            auth_um_owner = auth_doc.get("user_model_owner_user_id")
            auth_um_id = auth_doc.get("user_provided_model_id")
            assert type(auth_um_owner) is str and auth_um_owner.strip(), (
                *ctx, _CREDIT_MOVEMENT_TABLE, pk, "missing user model owner on authorization", auth_um_owner,
            )
            assert _strict_same(user_id, auth_um_owner), (
                *ctx, _CREDIT_MOVEMENT_TABLE, pk, "user model owner mismatch", auth_um_owner, user_id,
            )
            assert type(auth_um_id) is str and auth_um_id.strip(), (
                *ctx, _CREDIT_MOVEMENT_TABLE, pk, "missing user model id on authorization", auth_um_id,
            )
            assert _strict_same(cm_id, auth_um_id), (
                *ctx, _CREDIT_MOVEMENT_TABLE, pk, "user model id mismatch", auth_um_id, cm_id,
            )
        created_at = row.get("created_at")
        if commit_before is not None and commit_after is not None:
            _verify_commit_op_timestamp(
                created_at, commit, commit_before=commit_before, commit_after=commit_after,
                context=(*ctx, _CREDIT_MOVEMENT_TABLE, pk, "created_at"),
            )
        else:
            _assert_utc_datetime(created_at, context=(*ctx, _CREDIT_MOVEMENT_TABLE, pk, "created_at"))
        expected_earned[user_id] = expected_earned.get(user_id, 0) + amount
    raw_e_keys: set[Any] = (
        set(commit.earnings_pre)
        | set(commit.earnings_post)
        | {item[1] for item in commit.other_writes if item[0] == _EARNINGS_BALANCE_TABLE}
    )
    want_e_keys: set[Any] = {(uid, 0) for uid in expected_earned}
    assert raw_e_keys == want_e_keys, (
        *ctx, _EARNINGS_BALANCE_TABLE, "earnings balance keys do not match payout movements",
        sorted(want_e_keys, key=repr), sorted(raw_e_keys, key=repr),
    )
    for uid, delta in sorted(expected_earned.items()):
        epk = (uid, 0)
        pre_e = commit.earnings_pre.get(epk)
        post_e = commit.earnings_post.get(epk)
        assert post_e is not None, (*ctx, _EARNINGS_BALANCE_TABLE, epk, "missing post row")
        extra_e_cols = sorted(set(post_e) - _EARNINGS_BALANCE_COLS)
        assert not extra_e_cols, (*ctx, _EARNINGS_BALANCE_TABLE, epk, "unexpected columns", extra_e_cols)
        assert _strict_same(post_e.get("user_id"), uid) and _strict_same(post_e.get("shard"), 0), (
            *ctx, _EARNINGS_BALANCE_TABLE, epk, "key column mismatch",
        )
        pre_earned = 0 if pre_e is None else pre_e.get("total_earned")
        pre_transferred = 0 if pre_e is None else pre_e.get("total_transferred")
        post_earned = post_e.get("total_earned")
        post_transferred = post_e.get("total_transferred")
        assert type(pre_earned) is int and type(post_earned) is int, (
            *ctx, _EARNINGS_BALANCE_TABLE, epk, "non-int total_earned",
        )
        assert post_earned - pre_earned == delta, (
            *ctx, _EARNINGS_BALANCE_TABLE, epk, "earnings balance delta mismatch", delta, pre_earned, post_earned,
        )
        assert _strict_same(post_transferred, pre_transferred), (
            *ctx, _EARNINGS_BALANCE_TABLE, epk, "total_transferred changed during payout",
            pre_transferred, post_transferred,
        )
        ua_writes = commit.earnings_updated_at_written.get(epk, ())
        ua_val = post_e.get("updated_at")
        assert ua_writes and ua_val is not None and _strict_same(ua_val, ua_writes[-1]), (
            *ctx, _EARNINGS_BALANCE_TABLE, epk, "missing or mismatched updated_at write", ua_val, ua_writes,
        )
        if commit_before is not None and commit_after is not None:
            _assert_utc_datetime_in_window(
                ua_val, commit_before, commit_after, context=(*ctx, _EARNINGS_BALANCE_TABLE, epk, "updated_at"),
            )
        else:
            _assert_utc_datetime(ua_val, context=(*ctx, _EARNINGS_BALANCE_TABLE, epk, "updated_at"))
    expected_all = _expected_unrelated_payouts(commit, settled_other_auths, ctx=ctx)
    expected_new = {pk: exp for pk, exp in expected_all.items() if pk not in commit.pre_existing_movements}
    assert raw_m_keys == set(expected_new), (
        *ctx, _CREDIT_MOVEMENT_TABLE, "payout movements do not match expected set",
        sorted(expected_new, key=repr), sorted(raw_m_keys, key=repr),
    )
    for pk, (exp_kind, exp_uid, exp_amt, exp_cm_id, exp_cp) in sorted(expected_new.items()):
        row = commit.movement_post[pk]
        assert (
            _strict_same(row.get("kind"), exp_kind)
            and _strict_same(row.get("account_id"), f"user:{exp_uid}")
            and _strict_same(row.get("amount_microdollars"), exp_amt)
            and _strict_same(row.get("custom_model_id"), exp_cm_id)
            and _strict_same(row.get("counterparty_account_id"), exp_cp)
        ), (
            *ctx, _CREDIT_MOVEMENT_TABLE, pk, "payout row does not match expected payout",
            (exp_kind, exp_uid, exp_amt, exp_cm_id, exp_cp), row,
        )


def _verify_commit_scope(
    commits: Sequence[_ObservedCommit],
    *,
    scope: _TargetScope,
    case_id: str,
    commit_before: dt.datetime | None = None,
    commit_after: dt.datetime | None = None,
) -> None:
    """Reject owned target commits or unrecognized non-independent commits writing uncaptured tables or non-target identities."""
    for commit in commits:
        if commit.independent:
            continue
        if commit.owner is None:
            _verify_commit_ownership((commit,), scope=scope, case_id=case_id)
            continue
        ctx = (case_id, commit.owner, commit.seq)
        if _is_unrelated_commit(commit, scope):
            _verify_unrelated_commit_identities(commit, ctx=ctx)
            _verify_unrelated_payouts(
                commit, scope, commit_before=commit_before, commit_after=commit_after, ctx=ctx,
            )
            continue
        assert not commit.other_writes, (*ctx, "owned commit wrote uncaptured table", commit.other_writes)
        for a_k in sorted(set(commit.auth_written) | set(commit.auth_pre) | set(commit.auth_post)):
            assert scope.auth_id is not None and a_k == scope.auth_id, (
                *ctx, "owned commit wrote unexpected authorization", scope.auth_id, a_k,
            )
        # Outbox retention owners target the reservation_id named by their own outbox row
        # rather than scope.res_id (storage_gcp_settle_outbox.py:103-109, 142-169, 284-285,
        # 333-336, 430-467, 582-590, 610-663, 834-899, 972-994, 1011-1060).
        use_outbox_res = commit.owner in _OUTBOX_ROW_RETENTION_OWNERS
        if use_outbox_res and scope.auth_id is not None:
            arm_res_ids, clear_res_ids = _outbox_retention_reservations(commit, scope.auth_id)
            outbox_res_ids = arm_res_ids | clear_res_ids
        else:
            outbox_res_ids = frozenset()
        for r_k in sorted(set(commit.res_written) | set(commit.res_pre) | set(commit.res_post)):
            allowed_res = r_k in outbox_res_ids if use_outbox_res else (scope.res_id is not None and r_k == scope.res_id)
            assert allowed_res, (
                *ctx, "owned commit wrote unexpected reservation", scope.res_id, r_k,
            )
        for ob_k in sorted(set(commit.outbox_written) | set(commit.outbox_pre) | set(commit.outbox_post)):
            assert scope.auth_id is not None and ob_k[0] == scope.auth_id, (
                *ctx, "owned commit wrote unexpected outbox row", scope.auth_id, ob_k,
            )
        for gid in sorted(set(commit.gen_written) | set(commit.gen_rows)):
            assert scope.gen_id is not None and gid == scope.gen_id, (
                *ctx, "owned commit wrote unexpected generation", scope.gen_id, gid,
            )
        for row in commit.activity_inserts:
            eid = row.get("event_id")
            assert scope.gen_id is not None and eid == scope.gen_id, (
                *ctx, "owned commit wrote unexpected activity event (expected generation_id)", scope.gen_id, eid,
            )
        for row in commit.benchmark_inserts:
            eid = row.get("event_id")
            assert scope.benchmark_id is not None and eid == scope.benchmark_id, (
                *ctx, "owned commit wrote unexpected benchmark event", scope.benchmark_id, eid,
            )
        credit_ws, key_ids, trust_ws, ws_ids = _commit_counter_identities(commit)
        for label, seen_ws in (("credit", credit_ws), ("trust", trust_ws), ("workspace", ws_ids)):
            for c_ws in sorted(seen_ws):
                assert scope.ws_id is not None, (
                    *ctx, f"owned commit wrote {label} row without target workspace", c_ws,
                )
                assert c_ws == scope.ws_id, (
                    *ctx, f"owned commit wrote unexpected {label} workspace", scope.ws_id, c_ws,
                )
        for c_kh in sorted(key_ids):
            assert scope.key_hash is not None, (
                *ctx, "owned commit wrote key row without target key identity", c_kh,
            )
            assert c_kh == scope.key_hash, (
                *ctx, "owned commit wrote unexpected key", scope.key_hash, c_kh,
            )
        all_entities = (
            set(commit.entity_keys)
            | set(commit.entity_pre)
            | set(commit.entity_post)
            | set(commit.entity_updated_at_written)
        )
        for ekind, eid in sorted(all_entities):
            if ekind == "workspace":
                assert scope.ws_id is not None, (
                    *ctx, "owned commit wrote workspace row without target workspace", eid,
                )
                assert eid == scope.ws_id, (
                    *ctx, "owned commit wrote unexpected workspace", scope.ws_id, eid,
                )
            elif ekind == "gateway_authorization":
                assert scope.auth_id is not None and eid == scope.auth_id, (
                    *ctx, "owned commit wrote unexpected legacy authorization", scope.auth_id, eid,
                )
            elif ekind == "generation":
                assert scope.gen_id is not None and eid == scope.gen_id, (
                    *ctx, "owned commit wrote unexpected legacy generation", scope.gen_id, eid,
                )
            elif ekind == "generation_by_workspace":
                assert _matches_gen_ws_index(eid, scope.gen_id, scope.ws_id), (
                    *ctx, "owned commit wrote unexpected legacy generation index", scope.ws_id, scope.gen_id, eid,
                )
            else:
                raise AssertionError((*ctx, "owned commit wrote unexpected entity", ekind, eid))


def _verify_commit_ownership(
    commits: Sequence[_ObservedCommit],
    *,
    scope: _TargetScope,
    case_id: str,
) -> None:
    """Reject any unrecognized (non-independent, owner=None) commit writing managed or uncaptured rows."""
    auth_id, res_id, ws_id, key_hash = scope.auth_id, scope.res_id, scope.ws_id, scope.key_hash
    gen_id, bench_id = scope.gen_id, scope.benchmark_id
    for commit in commits:
        if commit.owner is not None or commit.independent:
            continue
        touched: list[tuple[Any, ...]] = []
        non_target: list[tuple[Any, ...]] = []
        for a_k in set(commit.auth_written) | set(commit.auth_pre) | set(commit.auth_post):
            if auth_id is None or a_k == auth_id:
                touched.append(("tr_gateway_authorization", a_k))
            else:
                non_target.append(("tr_gateway_authorization", a_k))
        for r_k in set(commit.res_written) | set(commit.res_pre) | set(commit.res_post):
            if res_id is None or r_k == res_id:
                touched.append(("tr_reservation", r_k))
            else:
                non_target.append(("tr_reservation", r_k))
        for ob_k in set(commit.outbox_written) | set(commit.outbox_pre) | set(commit.outbox_post):
            if auth_id is None or ob_k[0] == auth_id:
                touched.append(("tr_settle_outbox", ob_k))
            else:
                non_target.append(("tr_settle_outbox", ob_k))
        for gid in set(commit.gen_written) | set(commit.gen_rows):
            g_row = commit.gen_rows.get(gid, {})
            if gen_id is None or gid == gen_id or (ws_id is not None and g_row.get("workspace_id") == ws_id):
                touched.append(("tr_generation", gid))
            else:
                non_target.append(("tr_generation", gid))
        for row in commit.activity_inserts:
            eid = row.get("event_id")
            if gen_id is None or eid == gen_id:
                touched.append(("tr_operational_analytics_outbox", eid))
            else:
                matched_ws = False
                if ws_id is not None and type(row.get("payload")) is str:
                    try:
                        decoded = json.loads(row["payload"])
                    except ValueError:
                        decoded = None
                    matched_ws = isinstance(decoded, dict) and decoded.get("workspace_id") == ws_id
                (touched if matched_ws else non_target).append(("tr_operational_analytics_outbox", eid))
        for row in commit.benchmark_inserts:
            eid = row.get("event_id")
            if bench_id is None or eid == bench_id:
                touched.append(("tr_analytics_outbox", eid))
            else:
                matched_ws = False
                if ws_id is not None and type(row.get("payload")) is str:
                    try:
                        decoded = json.loads(row["payload"])
                    except ValueError:
                        decoded = None
                    matched_ws = isinstance(decoded, dict) and decoded.get("workspace_id") == ws_id
                (touched if matched_ws else non_target).append(("tr_analytics_outbox", eid))
        for c_ws, shard in set(commit.credit_pre) | set(commit.credit_post) | set(commit.credit_updated_at_written):
            (touched if (ws_id is None or c_ws == ws_id) else non_target).append(("tr_credit_balance", c_ws, shard))
        for c_kh, shard in set(commit.key_pre) | set(commit.key_post):
            (touched if (key_hash is None or c_kh == key_hash) else non_target).append(("tr_key_limit", c_kh, shard))
        credit_ws, key_ids, trust_ws, ws_ids = _commit_counter_identities(commit)
        for c_ws in credit_ws:
            (touched if (ws_id is None or c_ws == ws_id) else non_target).append(("tr_credit_balance", c_ws))
        for c_ws in trust_ws:
            (touched if (ws_id is None or c_ws == ws_id) else non_target).append(("tr_trust_event", c_ws))
        for c_kh in key_ids:
            (touched if (key_hash is None or c_kh == key_hash) else non_target).append(("tr_key_limit", c_kh))
        for c_ws in ws_ids:
            (touched if (ws_id is None or c_ws == ws_id) else non_target).append(("tr_entities", "workspace", c_ws))
        all_entities = (
            set(commit.entity_keys)
            | set(commit.entity_pre)
            | set(commit.entity_post)
            | set(commit.entity_updated_at_written)
        )
        for ekind, eid in all_entities:
            if ekind == "workspace" and (ws_id is None or eid == ws_id):
                touched.append(("tr_entities", ekind, eid))
            elif ekind == "api_key" and (key_hash is None or eid == key_hash):
                touched.append(("tr_entities", ekind, eid))
            elif ekind == "gateway_authorization" and (auth_id is None or eid == auth_id):
                touched.append(("tr_entities", ekind, eid))
            elif ekind == "generation" and (gen_id is None or eid == gen_id):
                touched.append(("tr_entities", ekind, eid))
            elif ekind == "generation_by_workspace" and (
                ws_id is None
                or eid.startswith((f"{ws_id}#", f"{ws_id}:"))
                or (gen_id is not None and gen_id in eid)
            ):
                touched.append(("tr_entities", ekind, eid))
            else:
                non_target.append(("tr_entities", ekind, eid))
        for mpk in set(commit.movement_pre) | set(commit.movement_post):
            touched.append((_CREDIT_MOVEMENT_TABLE, mpk))
        for epk in set(commit.earnings_pre) | set(commit.earnings_post) | set(commit.earnings_updated_at_written):
            touched.append((_EARNINGS_BALANCE_TABLE, epk))
        for op_tag, op_tbl, op_pk in commit.payout_ops:
            touched.append((op_tag, op_tbl, op_pk))
        for item in commit.other_writes:
            touched.append(item)
        if touched:
            raise AssertionError((
                case_id, "unrecognized transaction wrote target managed rows",
                commit.seq, sorted({repr(item) for item in touched}),
            ))
        if non_target:
            is_request = commit.call_actor == "request" or (
                commit.in_request_handler and commit.call_actor is None and commit.booking_actor is None
            )
            reason = (
                "unrecognized request transaction wrote non-target managed rows"
                if is_request
                else "unrecognized transaction wrote non-target managed rows"
            )
            raise AssertionError((
                case_id, reason,
                commit.seq, sorted({repr(item) for item in non_target}),
            ))


def _row_dict_same(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    return set(left) == set(right) and all(_strict_same(left[k], right[k]) for k in left)


def _row_frozen_intent_inputs(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """Mirror storage_gcp_settle_outbox.frozen_intent_inputs (lines 386-396) for a dict row."""
    return (
        row.get("settle_origin"),
        row.get("reservation_id"),
        int(row["actual_cost_micro"]) if row.get("actual_cost_micro") is not None else 0,
        row.get("selected_endpoint_id"),
        row.get("model_id"),
        row.get("selected_usage_type"),
        row.get("settle_body"),
    )


def _row_intent_lease_active(row: Mapping[str, Any], check_now: dt.datetime) -> bool:
    """Mirror storage_gcp_settle_outbox.intent_lease_active (lines 399-407) for a dict row."""
    raw_until = row.get("leased_until")
    if row.get("status") != "pending" or row.get("lease_owner") is None or raw_until is None:
        return False
    until_str = storage_gcp_settle_outbox._ts_str(raw_until)
    if not until_str:
        return False
    try:
        leased_until = dt.datetime.fromisoformat(until_str.replace("Z", "+00:00"))
    except ValueError:
        return False
    if leased_until.tzinfo is None:
        leased_until = leased_until.replace(tzinfo=dt.UTC)
    norm_now = check_now if check_now.tzinfo is not None else check_now.replace(tzinfo=dt.UTC)
    return leased_until >= norm_now


def _parse_zero_reap_check_iso(raw_iso: str) -> dt.datetime:
    """Parse outbox _iso_now() the same way storage_gcp.py:6252 and intent_lease_active:406 do."""
    parsed = dt.datetime.fromisoformat(raw_iso.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)


def _rebuild_pending_intent_generation(
    auth_id: str,
    pre_auth: Mapping[str, Any],
    live_intent: Mapping[str, Any],
) -> storage_models.Generation | None:
    """Mirror storage_gcp.py:6292-6304 using production's frozen generation helper."""
    if live_intent.get("status") != "pending":
        return None
    raw_payload = pre_auth.get("payload")
    if type(raw_payload) is not str:
        return None
    try:
        decoded = json.loads(raw_payload)
    except ValueError:
        return None
    if not isinstance(decoded, Mapping):
        return None
    typed = {col: pre_auth.get(col) for col in storage_gcp_request_records.AUTHORIZATION_READ_TYPED_COLUMNS}
    auth = storage_gcp_request_records._authorization_from_payload(
        json.dumps(storage_gcp_request_records.merge_authorization_typed_columns(decoded, typed))
    )
    auth.settled = bool(pre_auth.get("settled"))
    created_at = pre_auth.get("created_at")
    if created_at is not None:
        auth.created_at = storage_gcp_request_records._timestamp_string(created_at)
    zr_at = pre_auth.get("zero_reap_at")
    auth.zero_reap_at = storage_gcp_request_records._timestamp_string(zr_at) if zr_at is not None else None
    if type(live_intent.get("actual_cost_micro")) is not int:
        return None
    row = storage_gcp_settle_outbox._row_from_tuple(
        tuple(live_intent.get(col) for col in storage_gcp_settle_outbox.OUTBOX_COLUMNS)
    )
    rebuilt = settle_outbox_apply.frozen_generation_for_row(auth, row)
    if rebuilt is None:
        return None
    return replace(
        rebuilt,
        id=storage_models.generation_id_for_authorization(auth_id),
        total_cost_microdollars=0,
        app_markup_microdollars=0,
        custom_model_markup_microdollars=0,
    )


def _zero_reap_expected_mark_done(
    call_args: _ZeroReapCallArgs,
    existing_intent: Mapping[str, Any] | None,
    *,
    ctx: tuple[Any, ...],
) -> bool:
    """Enforce storage_gcp.py:6186-6291 and return whether typed_record_zero_reap_settle must mark done."""
    # storage_gcp.py:6186-6189
    assert call_args.mark_intent in (None, "settle"), (
        *ctx, "zero_reap_settle committed with invalid mark_intent", call_args.mark_intent,
    )
    # storage_gcp.py:6199-6213
    assert call_args.persist_generation is not False and call_args.has_activity_outbox is not False, (
        *ctx, "zero_reap_settle committed without recording capability",
        call_args.persist_generation, call_args.has_activity_outbox,
    )
    mark_settle_intent = call_args.mark_intent == "settle"
    if existing_intent is None:
        # storage_gcp.py:6230-6232
        assert call_args.expected_lease_owner is None, (
            *ctx, "zero_reap_settle committed with expected_lease_owner but missing settle intent",
        )
        return False
    status = existing_intent.get("status")
    async_ver = existing_intent.get("async_version")
    lease_owner = existing_intent.get("lease_owner")
    if call_args.intent_payload_hash is not None:
        # storage_gcp.py:6234-6241
        assert async_ver == 1 and existing_intent.get("payload_hash") == call_args.intent_payload_hash, (
            *ctx, "zero_reap_settle committed despite payload conflict", async_ver,
        )
    elif call_args.expected_lease_owner is not None:
        # storage_gcp.py:6242-6245
        assert async_ver != 1, (*ctx, "zero_reap_settle committed leased non-async call against async v1 intent")
    # storage_gcp.py:6246-6247
    assert status != "release_approved", (*ctx, "zero_reap_settle committed against release_approved intent")
    if call_args.expected_lease_owner is not None:
        # storage_gcp.py:6248-6264, storage_gcp_settle_outbox.py:399-407
        assert status == "pending" and lease_owner == call_args.expected_lease_owner, (
            *ctx, "zero_reap_settle committed after losing expected lease", status, lease_owner,
            call_args.expected_lease_owner,
        )
        assert existing_intent.get("leased_until") is not None, (
            *ctx, "zero_reap_settle committed against leased intent with missing leased_until",
        )
        assert call_args.lease_check_now is not None, (
            *ctx, "zero_reap_settle committed leased call without captured lease check time",
        )
        assert _row_intent_lease_active(existing_intent, call_args.lease_check_now), (
            *ctx, "zero_reap_settle committed against expired lease",
            existing_intent.get("leased_until"), call_args.lease_check_now,
        )
        if call_args.expected_intent_inputs is not None:
            assert _row_frozen_intent_inputs(existing_intent) == call_args.expected_intent_inputs, (
                *ctx, "zero_reap_settle committed against superseded leased intent",
            )
        return False
    if call_args.intent_payload_hash is not None:
        # storage_gcp.py:6265-6276
        if status == "pending" and call_args.expected_intent_inputs is not None:
            assert _row_frozen_intent_inputs(existing_intent) == call_args.expected_intent_inputs, (
                *ctx, "zero_reap_settle committed against superseded async intent",
            )
        return bool(mark_settle_intent and status == "pending" and lease_owner is None)
    # storage_gcp.py:6277-6291
    assert async_ver != 1, (*ctx, "zero_reap_settle committed without payload hash against async v1 intent")
    if status == "pending" and call_args.expected_intent_inputs is not None:
        assert _row_frozen_intent_inputs(existing_intent) == call_args.expected_intent_inputs, (
            *ctx, "zero_reap_settle committed against superseded legacy intent",
        )
    return bool(mark_settle_intent and async_ver is None and status == "pending" and lease_owner is None)


def _outbox_retention_reservations(
    commit: _ObservedCommit,
    auth_id: str,
) -> tuple[frozenset[str], frozenset[str]]:
    """Return (arm_ids, clear_ids) for reservations an outbox retention owner may touch for auth_id.

    Covers zero_reap_settle (mark_done_unleased_tx, settle only), outbox_mark (done via
    _mark_done_tx, or pending/dead via _defer_retention), outbox_park (_defer_retention),
    and outbox_enqueue (intent_insert_statements or refresh_txn _defer_retention). Each
    targets the reservation_id named by its own outbox row rather than scope.res_id
    (storage_gcp_settle_outbox.py:103-109, 142-169, 284-285, 333-336, 430-467, 582-590,
    610-663, 834-899, 972-994, 1011-1060).
    """
    arm_ids: set[str] = set()
    clear_ids: set[str] = set()
    if commit.owner == "zero_reap_settle" or (commit.owner == "outbox_mark" and commit.done_outbox):
        has_sibling = auth_id in commit.done_outbox_guarded_auths
        for aid, ik in commit.done_outbox:
            if aid != auth_id:
                continue
            if commit.owner == "zero_reap_settle" and ik != "settle":
                continue
            pre_ob = commit.outbox_pre.get((aid, ik))
            if pre_ob is None or pre_ob.get("status") != "pending":
                continue
            post_ob = commit.outbox_post.get((aid, ik))
            if post_ob is not None and post_ob.get("status") != "done":
                continue
            ob_rid = pre_ob.get("reservation_id")
            if (
                type(ob_rid) is str
                and ob_rid
                and (post_ob is None or _strict_same(ob_rid, post_ob.get("reservation_id")))
            ):
                (clear_ids if has_sibling else arm_ids).add(ob_rid)
    elif commit.owner in ("outbox_mark", "outbox_park"):
        allowed_post = _OUTBOX_GUARD_STATUSES if commit.owner == "outbox_mark" else frozenset({"pending"})
        for ob_k, post_ob in commit.outbox_post.items():
            if ob_k[0] != auth_id or ob_k in commit.done_outbox:
                continue
            pre_ob = commit.outbox_pre.get(ob_k)
            if pre_ob is None or pre_ob.get("status") != "pending":
                continue
            if post_ob.get("status") not in allowed_post:
                continue
            pre_rid = pre_ob.get("reservation_id")
            if type(pre_rid) is str and pre_rid and _strict_same(pre_rid, post_ob.get("reservation_id")):
                clear_ids.add(pre_rid)
    elif commit.owner == "outbox_enqueue":
        for ob_k, post_ob in commit.outbox_post.items():
            if ob_k[0] != auth_id:
                continue
            pre_ob = commit.outbox_pre.get(ob_k)
            if (pre_ob is None or pre_ob.get("status") == "pending") and post_ob.get("status") == "pending":
                post_rid = post_ob.get("reservation_id")
                if type(post_rid) is str and post_rid:
                    clear_ids.add(post_rid)
    return frozenset(arm_ids), frozenset(clear_ids)


def _verify_outbox_reservation_writes(
    commit: _ObservedCommit,
    *,
    auth_id: str,
    ctx: tuple[Any, ...],
) -> None:
    """Verify reservation retention writes match the outbox-named IDs and arm/clear mode."""
    arm_rids, clear_rids = _outbox_retention_reservations(commit, auth_id)
    allowed_rids = arm_rids | clear_rids
    is_done_mode = commit.owner == "zero_reap_settle" or (commit.owner == "outbox_mark" and bool(commit.done_outbox))
    for r_k in sorted(set(commit.res_pre) | set(commit.res_post)):
        pre_r = commit.res_pre.get(r_k)
        post_r = commit.res_post.get(r_k)
        assert pre_r is not None and post_r is not None, (
            *ctx, auth_id, f"{commit.owner} inserted or deleted reservation", r_k,
        )
        _assert_only_allowed_row_changes(
            pre_r, post_r, frozenset({"terminal_at"}), context=(*ctx, "reservation", r_k),
        )
        assert r_k in allowed_rids, (
            *ctx, auth_id,
            f"{commit.owner} touched reservation without matching {'done ' if is_done_mode else ''}intent",
            r_k, sorted(allowed_rids),
        )
        pre_ta, post_ta = pre_r.get("terminal_at"), post_r.get("terminal_at")
        if not _strict_same(pre_ta, post_ta):
            res_change = commit.res_changes.get(r_k)
            if post_ta is None:
                assert pre_ta is not None and r_k in clear_rids, (
                    *ctx, auth_id,
                    f"{commit.owner} cleared reservation terminal_at without "
                    f"{'sibling guard' if is_done_mode else 'clearing intent'}",
                    r_k,
                )
            else:
                has_sibling = auth_id in commit.done_outbox_guarded_auths
                assert pre_ta is None and post_r.get("settled") is True and r_k in arm_rids, (
                    *ctx, auth_id, f"{commit.owner} armed reservation terminal_at when ineligible",
                    r_k, pre_ta, post_r.get("settled"), has_sibling,
                )
                assert res_change is None or not res_change[3], (
                    *ctx, auth_id, f"{commit.owner} armed reservation terminal_at while reservation auth is guarded",
                    r_k, pre_r.get("authorization_id"),
                )
                done_ts = [
                    d_ta
                    for (d_aid, d_ik), d_ta in commit.done_outbox.items()
                    if d_aid == auth_id
                    and (commit.owner != "zero_reap_settle" or d_ik == "settle")
                    and _strict_same((commit.outbox_pre.get((d_aid, d_ik)) or {}).get("reservation_id"), r_k)
                ]
                assert any(_strict_same(post_ta, d_ta) for d_ta in done_ts), (
                    *ctx, auth_id, f"{commit.owner} reservation terminal_at mismatch",
                    done_ts, post_ta,
                )


def _verify_zero_reap_auth_update(
    auth_id: str,
    pre_a: Mapping[str, Any] | None,
    post_a: Mapping[str, Any],
    *,
    done_outbox: Mapping[tuple[str, str], Any],
    ctx: tuple[Any, ...],
) -> None:
    """Verify the single allowed tr_gateway_authorization transition for zero_reap_settle."""
    _extract_authorization_row(auth_id, post_a)
    assert pre_a is not None, (*ctx, auth_id, "zero_reap_settle inserted authorization instead of updating")
    assert pre_a.get("settled") is True and post_a.get("settled") is True, (
        *ctx, auth_id, "zero_reap_settle requires settled=True", pre_a.get("settled"), post_a.get("settled"),
    )
    pre_zr = pre_a.get("zero_reap_at")
    post_zr = post_a.get("zero_reap_at")
    assert pre_zr is not None, (*ctx, auth_id, "zero_reap_settle updated authorization without zero_reap_at")
    assert _strict_same(pre_zr, post_zr), (*ctx, auth_id, "zero_reap_settle changed zero_reap_at", pre_zr, post_zr)
    assert pre_a.get("finalized_generation_id") is None, (
        *ctx, auth_id, "zero_reap_settle overwrote typed finalized_generation_id", pre_a.get("finalized_generation_id"),
    )
    expected_gid = storage_models.generation_id_for_authorization(auth_id)
    assert _strict_same(post_a.get("finalized_generation_id"), expected_gid), (
        *ctx, auth_id, "zero_reap_settle finalized_generation_id mismatch",
        expected_gid, post_a.get("finalized_generation_id"),
    )
    allowed_cols = _AUTH_ZERO_REAP_TYPED_COLS | (
        frozenset({"terminal_at"}) if (auth_id, "settle") in done_outbox else frozenset()
    )
    _assert_only_allowed_row_changes(pre_a, post_a, allowed_cols, context=(*ctx, "authorization", auth_id))
    pre_grid = pre_a.get("gateway_request_id")
    post_grid = post_a.get("gateway_request_id")
    if not _strict_same(pre_grid, post_grid):
        assert pre_grid is None, (*ctx, auth_id, "zero_reap_settle overwrote gateway_request_id", pre_grid, post_grid)
        assert type(post_grid) is str and len(post_grid) <= 37, (
            *ctx, auth_id, "zero_reap_settle invalid gateway_request_id", post_grid,
        )
    pre_raw = pre_a.get("payload")
    assert type(pre_raw) is str, (*ctx, auth_id, "pre authorization payload must be str", type(pre_raw))
    pre_p = json.loads(pre_raw)
    post_p = json.loads(post_a["payload"])
    assert isinstance(pre_p, dict) and isinstance(post_p, dict), (*ctx, auth_id, "authorization payload must be dict")
    assert "zero_reap_at" not in post_p, (*ctx, auth_id, "zero_reap_at leaked into payload")
    assert pre_p.get("finalized_generation_id") is None, (
        *ctx, auth_id, "zero_reap_settle overwrote payload finalized_generation_id",
        pre_p.get("finalized_generation_id"),
    )
    assert _strict_same(post_p.get("finalized_generation_id"), expected_gid), (
        *ctx, auth_id, "zero_reap_settle payload finalized_generation_id mismatch",
        expected_gid, post_p.get("finalized_generation_id"),
    )
    for key in sorted((set(pre_p) | set(post_p)) - _AUTH_ZERO_REAP_PAYLOAD_KEYS):
        assert (key in pre_p) == (key in post_p) and _strict_same(pre_p.get(key), post_p.get(key)), (
            *ctx, auth_id, "zero_reap_settle changed immutable payload key", key, pre_p.get(key), post_p.get(key),
        )


def _verify_typed_auth_immutable_cols(
    commit: _ObservedCommit,
    aid: str,
    pre_a: Mapping[str, Any] | None,
    post_a: Mapping[str, Any],
    *,
    ctx: tuple[Any, ...],
) -> None:
    """Keep lease_id immutable and allow zero_reap_at and typed
    finalized_generation_id writes on non-zero_reap_settle commits only when
    leased_finalize settles an open row as a zero-cost Credits refund."""
    is_zr_finalize = (
        commit.owner == "leased_finalize"
        and commit.leased_zero_reap
        and pre_a is not None
        and pre_a.get("settled") is not True
        and post_a.get("settled") is True
    )
    for col in sorted(_AUTH_TYPED_IMMUTABLE_COLS | {"finalized_generation_id"}):
        pre_v = pre_a.get(col) if pre_a is not None else None
        post_v = post_a.get(col)
        if _strict_same(pre_v, post_v):
            continue
        if is_zr_finalize and col == "zero_reap_at":
            assert pre_v is None and post_v is not None, (*ctx, "authorization", aid, col, pre_v, post_v)
            _assert_utc_datetime(post_v, context=(*ctx, "authorization", aid, col))
            assert post_a.get("finalization_outcome") == "refunded", (
                *ctx, "authorization", aid, "zero_reap_at requires refunded outcome", post_a.get("finalization_outcome"),
            )
            assert post_a.get("finalized_cost_microdollars") == 0, (
                *ctx, "authorization", aid, "zero_reap_at requires zero cost", post_a.get("finalized_cost_microdollars"),
            )
            post_p = json.loads(post_a["payload"]) if isinstance(post_a.get("payload"), str) else {}
            assert post_p.get("finalized_usage_type") == "Credits", (
                *ctx, "authorization", aid, "zero_reap_at requires Credits usage type", post_p.get("finalized_usage_type"),
            )
            continue
        if is_zr_finalize and col == "finalized_generation_id" and commit.leased_zero_reap_has_gen:
            expected_gid = storage_models.generation_id_for_authorization(aid)
            assert pre_v is None and _strict_same(post_v, expected_gid), (
                *ctx, "authorization", aid, col, pre_v, post_v, expected_gid,
            )
            continue
        raise AssertionError((*ctx, "authorization", aid, col, "unexpected typed column write", pre_v, post_v))


def _verify_zero_reap_settle_commits(
    commits: Sequence[_ObservedCommit],
    *,
    case_id: str,
    pre_gen_ids: frozenset[str] = frozenset(),
    pre_zero_reap_auth_ids: frozenset[str] = frozenset(),
    pre_outbox_rows: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    target_auth_id: str | None = None,
    response_status: int | None = None,
) -> frozenset[str]:
    """Verify zero-reap column ownership, zero-cost record writes, and once-only semantics across commits."""
    recorded_auths: set[str] = set()
    request_recorded_auths: set[str] = set()
    written_gen_ids: set[str] = set(pre_gen_ids)
    known_zero_reap: set[str] = set(pre_zero_reap_auth_ids)
    for commit in commits:
        if commit.independent:
            for aid_k, post_a in commit.auth_post.items():
                if post_a.get("settled") is True and post_a.get("zero_reap_at") is not None:
                    known_zero_reap.add(aid_k)
            written_gen_ids.update(commit.gen_rows)
            continue
        ctx = (case_id, commit.owner, commit.seq)
        if commit.owner == "zero_reap_settle":
            assert not commit.transitions, (*ctx, "zero_reap_settle settled a reservation", commit.transitions)
            assert not commit.unsettled_rows, (*ctx, "zero_reap_settle unsettled a reservation", commit.unsettled_rows)
            assert not (
                commit.credit_pre or commit.credit_post or commit.credit_workspaces
                or commit.credit_updated_at_written or commit.credit_extra_changed
                or commit.payment_claims_pre or commit.payment_claims_post
                or commit.trust_workspaces or commit.trust_nonclaim_writes
                or commit.ws_entity_written or commit.ws_updated_at_written
                or commit.release_credit_calls
            ), (*ctx, "zero_reap_settle wrote credit, trust, or workspace state")
            assert not (
                commit.key_pre or commit.key_post or commit.key_meta_pre
                or commit.key_meta_post or commit.key_hashes
            ), (*ctx, "zero_reap_settle wrote key usage state")
            assert not (
                commit.payout_ops or commit.movement_pre or commit.movement_post
                or commit.earnings_pre or commit.earnings_post or commit.earnings_updated_at_written
            ), (*ctx, "zero_reap_settle wrote payout or earnings state")
            assert not (
                commit.entity_keys or commit.entity_pre or commit.entity_post
                or commit.entity_updated_at_written or commit.other_writes
            ), (*ctx, "zero_reap_settle wrote entity or uncaptured table", commit.entity_keys, commit.other_writes)
            has_write = bool(
                commit.auth_pre or commit.auth_post or commit.auth_written
                or commit.res_pre or commit.res_post or commit.res_written
                or commit.outbox_pre or commit.outbox_post or commit.outbox_written
                or commit.gen_rows or commit.gen_written
                or commit.activity_inserts or commit.benchmark_inserts
            )
            if not has_write:
                continue
            assert commit.call_actor in _VALID_BOOKING_ACTORS, (
                *ctx, "zero-reap settle committed outside request or worker context", commit.call_actor,
            )
            assert not (set(commit.auth_pre) - set(commit.auth_post)), (*ctx, "zero_reap_settle deleted authorization")
            assert len(commit.auth_post) == 1, (
                *ctx, "zero_reap_settle must update exactly one authorization", sorted(commit.auth_post),
            )
            aid = next(iter(commit.auth_post))
            assert aid not in recorded_auths, (*ctx, aid, "zero_reap_settle recorded authorization more than once")
            recorded_auths.add(aid)
            if commit.call_actor == "request":
                request_recorded_auths.add(aid)
            _verify_zero_reap_auth_update(
                aid, commit.auth_pre.get(aid), commit.auth_post[aid], done_outbox=commit.done_outbox, ctx=ctx,
            )
            expected_gid = storage_models.generation_id_for_authorization(aid)
            assert set(commit.gen_rows) == {expected_gid}, (
                *ctx, aid, "zero_reap_settle must insert exactly one generation", expected_gid, sorted(commit.gen_rows),
            )
            assert expected_gid not in written_gen_ids, (
                *ctx, aid, "zero_reap_settle rewrote existing generation", expected_gid,
            )
            written_gen_ids.add(expected_gid)
            gen_row = commit.gen_rows[expected_gid]
            extra_g = sorted(set(gen_row) - _GENERATION_KNOWN_COLS)
            assert not extra_g, (*ctx, "generation", expected_gid, "unexpected columns", extra_g)
            gen_payload, raw_gen_payload = _extract_generation_row(expected_gid, gen_row)
            for ck in _ZERO_REAP_COST_KEYS:
                assert type(gen_payload.get(ck)) is int and gen_payload[ck] == 0, (
                    *ctx, aid, "generation", ck, gen_payload.get(ck),
                )
            assert len(commit.activity_inserts) == 1, (
                *ctx, aid, "zero_reap_settle must insert exactly one activity event", len(commit.activity_inserts),
            )
            act = commit.activity_inserts[0]
            assert act.get("event_id") == expected_gid and act.get("event_kind") == "activity", (
                *ctx, aid, "activity event mismatch", expected_gid, act.get("event_id"), act.get("event_kind"),
            )
            act_p = json.loads(act["payload"]) if type(act.get("payload")) is str else None
            assert isinstance(act_p, dict), (*ctx, aid, "activity payload must be JSON object")
            for ck in _ZERO_REAP_COST_KEYS:
                assert type(act_p.get(ck)) is int and act_p[ck] == 0, (
                    *ctx, aid, "activity", ck, act_p.get(ck),
                )
            # Enforce atomic done-mark decision and rebuild a pending settle intent before checking
            # benchmark eligibility or recorded generation fields (storage_gcp.py:6224-6335).
            live_intent = (
                commit.zero_reap_live_intent
                if commit.zero_reap_live_intent is not None
                else (commit.outbox_pre.get((aid, "settle")) if commit.zero_reap_call is not None else None)
            )
            if commit.zero_reap_call is not None:
                should_mark_done = _zero_reap_expected_mark_done(commit.zero_reap_call, live_intent, ctx=ctx)
                marked_done = (aid, "settle") in commit.done_outbox
                assert marked_done == should_mark_done, (
                    *ctx,
                    aid,
                    "zero_reap_settle skipped marking eligible settle intent done"
                    if should_mark_done
                    else "zero_reap_settle marked ineligible settle intent done",
                    should_mark_done,
                    marked_done,
                )
            rebuilt_gen: storage_models.Generation | None = None
            pre_auth_row = commit.auth_pre.get(aid)
            if live_intent is not None and live_intent.get("status") == "pending" and pre_auth_row is not None:
                # storage_gcp.py:6292-6304
                rebuilt_gen = _rebuild_pending_intent_generation(aid, pre_auth_row, live_intent)
                assert rebuilt_gen is not None, (
                    *ctx, aid, "zero_reap_settle committed against invalid pending intent body",
                )
            # Matches SpannerGenerations.benchmark_sample (storage_gcp_generations.py:204-212)
            # and fail-closed batching in typed_record_zero_reap_settle (storage_gcp.py:6305-6311, 6327-6329).
            if rebuilt_gen is not None:
                expected_bench_sample = storage_gcp_generations.SpannerGenerations.benchmark_sample(rebuilt_gen)
                expected_bench_count = 0 if expected_bench_sample is None else 1
                expected_bench_app: Any = rebuilt_gen.app
            else:
                expected_bench_app = gen_payload.get("app")
                expected_bench_count = 0 if expected_bench_app == storage_models.SYNTHETIC_APP_NAME else 1
            assert len(commit.benchmark_inserts) == expected_bench_count, (
                *ctx, aid, "zero_reap_settle benchmark event count mismatch",
                expected_bench_app, expected_bench_count, len(commit.benchmark_inserts),
            )
            if expected_bench_count > 0 and commit.zero_reap_call is not None:
                # storage_gcp.py:6305-6311
                assert commit.zero_reap_call.has_benchmark_outbox is not False, (
                    *ctx, aid, "zero_reap_settle committed benchmark without benchmark outbox",
                )
            if rebuilt_gen is not None:
                # storage_gcp.py:6298-6304, 6319-6322; storage_gcp_generation_records.py:22-28
                expected_gen_payload = json.loads(storage_gcp_generation_records.generation_record_body(rebuilt_gen))
                recorded_gen_payload = json.loads(raw_gen_payload)
                assert set(recorded_gen_payload) == set(expected_gen_payload), (
                    *ctx, aid, "zero_reap_settle recorded generation keys differ from rebuilt pending intent",
                    sorted(set(expected_gen_payload) - set(recorded_gen_payload)),
                    sorted(set(recorded_gen_payload) - set(expected_gen_payload)),
                )
                for field_name in sorted(expected_gen_payload):
                    exp_val = expected_gen_payload[field_name]
                    rec_val = recorded_gen_payload[field_name]
                    assert _strict_same(rec_val, exp_val) and (
                        json.dumps(rec_val, sort_keys=True, separators=(",", ":"))
                        == json.dumps(exp_val, sort_keys=True, separators=(",", ":"))
                    ), (
                        *ctx, aid, "zero_reap_settle recorded generation field differs from rebuilt pending intent",
                        field_name, exp_val, rec_val,
                    )
            if commit.benchmark_inserts:
                bench = commit.benchmark_inserts[0]
                exp_bid = _benchmark_id_for_generation(expected_gid)
                assert bench.get("event_id") == exp_bid, (
                    *ctx, aid, "benchmark event mismatch", exp_bid, bench.get("event_id"),
                )
                bench_p = json.loads(bench["payload"]) if type(bench.get("payload")) is str else None
                assert isinstance(bench_p, dict), (*ctx, aid, "benchmark payload must be JSON object")
                assert type(bench_p.get("total_cost_microdollars")) is int and bench_p["total_cost_microdollars"] == 0, (
                    *ctx, aid, "benchmark", bench_p.get("total_cost_microdollars"),
                )
            for ob_k in sorted(set(commit.outbox_pre) | set(commit.outbox_post)):
                pre_ob = commit.outbox_pre.get(ob_k)
                post_ob = commit.outbox_post.get(ob_k)
                assert ob_k == (aid, "settle"), (*ctx, aid, "zero_reap_settle wrote unexpected outbox row", ob_k)
                assert pre_ob is not None and post_ob is not None, (
                    *ctx, aid, "zero_reap_settle must only update existing settle outbox row", ob_k,
                )
                assert pre_ob.get("status") == "pending", (
                    *ctx, aid, "zero_reap_settle marked non-pending outbox row", pre_ob.get("status"),
                )
                assert pre_ob.get("lease_owner") is None, (
                    *ctx, aid, "zero_reap_settle marked leased outbox row", pre_ob.get("lease_owner"),
                )
                assert post_ob.get("status") == "done", (
                    *ctx, aid, "zero_reap_settle outbox row must transition to done", post_ob.get("status"),
                )
                _assert_only_allowed_row_changes(pre_ob, post_ob, _OUTBOX_DONE_COLS, context=(*ctx, "outbox", ob_k))
                exp_att = int(pre_ob.get("attempts") or 0) + 1
                assert type(post_ob.get("attempts")) is int and post_ob["attempts"] == exp_att, (
                    *ctx, aid, "outbox attempts mismatch", exp_att, post_ob.get("attempts"),
                )
                assert (
                    post_ob.get("settle_body") is None
                    and post_ob.get("last_error") is None
                    and post_ob.get("next_attempt_at") is None
                ), (*ctx, aid, "outbox done cleanup mismatch", post_ob)
            _verify_outbox_reservation_writes(commit, auth_id=aid, ctx=ctx)
            known_zero_reap.add(aid)
            continue
        if commit.owner is not None:
            for aid_k, post_a in sorted(commit.auth_post.items()):
                pre_a = commit.auth_pre.get(aid_k)
                _verify_typed_auth_immutable_cols(commit, aid_k, pre_a, post_a, ctx=ctx)
            if known_zero_reap:
                known_zr_gids = {storage_models.generation_id_for_authorization(a): a for a in known_zero_reap}
                known_zr_bids = {_benchmark_id_for_generation(g): a for g, a in known_zr_gids.items()}
                for gid in sorted(commit.gen_rows):
                    assert gid not in known_zr_gids, (
                        *ctx, "non-zero-reap owner wrote generation for zero-reaped authorization",
                        known_zr_gids[gid], gid,
                    )
                for act in commit.activity_inserts:
                    act_id = act.get("event_id")
                    assert act_id not in known_zr_gids, (
                        *ctx, "non-zero-reap owner wrote activity for zero-reaped authorization",
                        known_zr_gids[str(act_id)], act_id,
                    )
                for bench in commit.benchmark_inserts:
                    bench_id = bench.get("event_id")
                    assert bench_id not in known_zr_bids, (
                        *ctx, "non-zero-reap owner wrote benchmark for zero-reaped authorization",
                        known_zr_bids[str(bench_id)], bench_id,
                    )
        for aid_k, post_a in commit.auth_post.items():
            if post_a.get("settled") is True and post_a.get("zero_reap_at") is not None:
                known_zero_reap.add(aid_k)
        written_gen_ids.update(commit.gen_rows)
    if target_auth_id is not None:
        if response_status == 409:
            # A racing worker may record an accepted payload while a conflicting request answers 409.
            assert target_auth_id not in request_recorded_auths, (
                case_id, "conflicting 409 response also recorded zero-reap settle", target_auth_id,
            )
        if (
            pre_outbox_rows is not None
            and (pre_outbox_rows.get((target_auth_id, "settle")) or {}).get("status") == "release_approved"
        ):
            assert target_auth_id not in recorded_auths, (
                case_id, "abandoned release_approved intent was recorded by zero-reap settle", target_auth_id,
            )
    return frozenset(recorded_auths)


def _verify_auth_res_transitions(
    commits: Sequence[_ObservedCommit],
    *,
    db: Any,
    auth_id: str | None,
    res_id: str | None,
    pre_gateway_request_id: Any,
    case_id: str,
    scope: _TargetScope | None = None,
) -> None:
    """Verify every intermediate owned write to the target authorization and reservation rows."""
    if db is None:
        return
    resolved_scope = _ensure_target_scope(scope, auth_id, res_id)
    tracked_auth: Any = _MISSING
    tracked_res: Any = _MISSING
    for commit in commits:
        touches_auth = auth_id is not None and (auth_id in commit.auth_pre or auth_id in commit.auth_post)
        touches_res = res_id is not None and (res_id in commit.res_pre or res_id in commit.res_post)
        if commit.owner is None and not commit.independent:
            assert not (touches_auth or touches_res), (
                case_id, "unrecognized transaction wrote target authorization or reservation", commit.seq,
            )
            continue
        if touches_auth and auth_id is not None:
            pre_a = commit.auth_pre.get(auth_id)
            post_a = commit.auth_post.get(auth_id)
            if tracked_auth is not _MISSING and pre_a is not None:
                assert _row_dict_same(tracked_auth, pre_a), (
                    case_id, "authorization", "changed between commits", commit.seq,
                )
            if not commit.independent and not _is_unrelated_commit(commit, resolved_scope):
                assert post_a is not None, (case_id, "owned commit deleted target authorization", commit.owner, commit.seq)
                _extract_authorization_row(auth_id, post_a, expected_gateway_request_id=pre_gateway_request_id)
                if pre_a is not None:
                    is_settle = commit.owner in _FINALIZER_OWNERS and pre_a.get("settled") is not True and post_a.get("settled") is True
                    if is_settle:
                        for col in sorted(_AUTH_IMMUTABLE_COLS):
                            if col in pre_a:
                                assert col in post_a and _strict_same(pre_a[col], post_a[col]), (
                                    case_id, "authorization", commit.owner, col, pre_a[col], post_a.get(col),
                                )
                        _verify_typed_auth_immutable_cols(
                            commit, auth_id, pre_a, post_a, ctx=(case_id, commit.owner, commit.seq),
                        )
                    elif commit.owner == "zero_reap_settle":
                        _verify_zero_reap_auth_update(
                            auth_id, pre_a, post_a, done_outbox=commit.done_outbox,
                            ctx=(case_id, commit.owner, commit.seq),
                        )
                    else:
                        _assert_only_allowed_row_changes(
                            pre_a, post_a, frozenset({"terminal_at"}),
                            context=(case_id, "authorization", commit.owner, commit.seq),
                        )
                elif commit.owner == "zero_reap_settle":
                    raise AssertionError((case_id, "authorization", "zero_reap_settle inserted authorization", commit.seq))
            tracked_auth = dict(post_a) if post_a is not None else _MISSING
        if touches_res and res_id is not None:
            pre_r = commit.res_pre.get(res_id)
            post_r = commit.res_post.get(res_id)
            if tracked_res is not _MISSING and pre_r is not None:
                assert _row_dict_same(tracked_res, pre_r), (
                    case_id, "reservation", "changed between commits", commit.seq,
                )
            if not commit.independent and not _is_unrelated_commit(commit, resolved_scope):
                assert post_r is not None, (case_id, "owned commit deleted target reservation", commit.owner, commit.seq)
                if pre_r is not None:
                    is_settle = commit.owner in _FINALIZER_OWNERS and pre_r.get("settled") is not True and post_r.get("settled") is True
                    if is_settle:
                        _assert_only_allowed_row_changes(
                            pre_r, post_r, _RES_SETTLE_COLS,
                            context=(case_id, "reservation", commit.owner, commit.seq),
                        )
                    elif commit.owner == "extend_reservation_expiry":
                        _assert_only_allowed_row_changes(
                            pre_r, post_r, frozenset({"expires_at"}),
                            context=(case_id, "reservation", commit.owner, commit.seq),
                        )
                    else:
                        _assert_only_allowed_row_changes(
                            pre_r, post_r, frozenset({"terminal_at"}),
                            context=(case_id, "reservation", commit.owner, commit.seq),
                        )
                        if (
                            commit.owner in _OUTBOX_ROW_RETENTION_OWNERS
                            and auth_id is None
                            and not _strict_same(pre_r.get("terminal_at"), post_r.get("terminal_at"))
                        ):
                            owner_auths = {k[0] for k in commit.done_outbox} | {k[0] for k in commit.outbox_post}
                            want_clear = post_r.get("terminal_at") is None
                            is_done_mode = commit.owner == "zero_reap_settle" or bool(commit.done_outbox)
                            assert any(
                                res_id in (c_ids if want_clear else a_ids)
                                for o_aid in owner_auths
                                for a_ids, c_ids in (_outbox_retention_reservations(commit, o_aid),)
                            ), (
                                case_id, "reservation",
                                f"{commit.owner} changed terminal_at without matching {'done ' if is_done_mode else ''}intent",
                                commit.seq,
                            )
                elif commit.owner == "zero_reap_settle":
                    raise AssertionError((case_id, "reservation", "zero_reap_settle inserted reservation", commit.seq))
            tracked_res = dict(post_r) if post_r is not None else _MISSING
        if (
            not commit.independent
            and not _is_unrelated_commit(commit, resolved_scope)
            and commit.owner in _OUTBOX_ROW_RETENTION_OWNERS
            and auth_id is not None
        ):
            _verify_outbox_reservation_writes(commit, auth_id=auth_id, ctx=(case_id, commit.owner, commit.seq))
    if auth_id is not None and tracked_auth is not _MISSING and hasattr(db, "gateway_authorizations"):
        cur_a = db.gateway_authorizations.get(auth_id)
        assert cur_a is not None and _row_dict_same(tracked_auth, cur_a), (
            case_id, "authorization", "changed without commit",
        )
    if res_id is not None and tracked_res is not _MISSING and hasattr(db, "reservations"):
        cur_r = db.reservations.get(res_id)
        assert cur_r is not None and _row_dict_same(tracked_res, cur_r), (
            case_id, "reservation", "changed without commit",
        )


def _verify_outbox_row_transition(
    commit: _ObservedCommit,
    ob_k: tuple[str, str],
    pre_row: Mapping[str, Any] | None,
    post_row: Mapping[str, Any] | None,
    *,
    ctx: tuple[Any, ...],
) -> None:
    if pre_row is None and post_row is not None:
        if commit.owner not in _OUTBOX_INSERT_OWNERS:
            raise AssertionError((*ctx, "unexpected insert on update-only outbox owner"))
        if commit.owner == "typed_finalize" and post_row.get("status") != "done":
            raise AssertionError((*ctx, "typed_finalize inserted non-done outbox row", post_row.get("status")))
        return
    if pre_row is None or post_row is None:
        return
    if commit.owner == "outbox_claim":
        _assert_only_allowed_row_changes(pre_row, post_row, _OUTBOX_CLAIM_COLS, context=ctx)
        assert pre_row.get("status") == "pending" and post_row.get("status") == "pending", (
            *ctx, pre_row.get("status"), post_row.get("status"),
        )
        if commit.claim_args is not None:
            assert commit.claim_args[:2] == ob_k, (*ctx, commit.claim_args)
            assert _strict_same(post_row.get("lease_owner"), commit.claim_args[2]), (
                *ctx, "lease_owner mismatch", commit.claim_args[2], post_row.get("lease_owner"),
            )
            assert _strict_same(post_row.get("leased_until"), commit.claim_args[3]), (
                *ctx, "leased_until mismatch", commit.claim_args[3], post_row.get("leased_until"),
            )
    elif commit.owner == "outbox_release_claim":
        _assert_only_allowed_row_changes(pre_row, post_row, _OUTBOX_CLAIM_COLS, context=ctx)
        assert post_row.get("lease_owner") is None and post_row.get("leased_until") is None, ctx
    elif commit.owner == "outbox_attach_refill":
        _assert_only_allowed_row_changes(pre_row, post_row, _AUTO_REFILL_OUTBOX_COLS, context=ctx)
    elif commit.owner == "outbox_park":
        _assert_only_allowed_row_changes(pre_row, post_row, _OUTBOX_PARK_COLS, context=ctx)
        assert pre_row.get("status") == "pending" and post_row.get("status") == "pending", (
            *ctx, pre_row.get("status"), post_row.get("status"),
        )
    elif commit.owner == "outbox_mark":
        # Matches SpannerSettleOutbox.mark (storage_gcp_settle_outbox.py:834-944).
        assert pre_row.get("status") == "pending", (*ctx, "non-pending row marked", pre_row.get("status"))
        pre_attempts = int(pre_row.get("attempts") or 0)
        post_attempts = post_row.get("attempts")
        mark = commit.mark_call
        if mark is None:
            if post_row.get("status") == "done":
                _assert_only_allowed_row_changes(pre_row, post_row, _OUTBOX_DONE_COLS, context=ctx)
                assert post_attempts == pre_attempts + 1, (*ctx, "attempts mismatch", pre_attempts + 1, post_attempts)
            else:
                _assert_only_allowed_row_changes(pre_row, post_row, _OUTBOX_DONE_COLS - {"settle_body"}, context=ctx)
        else:
            if mark.target_key is not None:
                # storage_gcp_settle_outbox.py:333, 846-847, 866, 941-942
                assert ob_k == mark.target_key, (
                    *ctx, "outbox_mark updated wrong intent key", mark.target_key, ob_k,
                )
            if mark.check_lease_owner:
                assert _strict_same(pre_row.get("lease_owner"), mark.lease_owner), (
                    *ctx, "outbox_mark lease_owner mismatch", mark.lease_owner, pre_row.get("lease_owner"),
                )
            if mark.done:
                # storage_gcp_settle_outbox.py:834-838
                expect_done = True
                inputs_superseded = False
                zero_reap_pending = False
            else:
                # storage_gcp_settle_outbox.py:842-861
                inputs_superseded = (
                    mark.expected_intent_inputs is not None
                    and _row_frozen_intent_inputs(pre_row) != mark.expected_intent_inputs
                )
                expect_done = False
                zero_reap_pending = False
                if mark.guard_zero_reap and not inputs_superseded:
                    # storage_gcp_settle_outbox.py:883-900
                    auth_state = next((s for s in commit.mark_zero_reap_auth_states if s[0] == ob_k[0]), None)
                    if auth_state is not None and auth_state[1] and auth_state[2]:
                        if ob_k[1] == "refund" or auth_state[3]:
                            expect_done = True
                        else:
                            zero_reap_pending = True
            if expect_done:
                _assert_only_allowed_row_changes(pre_row, post_row, _OUTBOX_DONE_COLS, context=ctx)
                assert post_row.get("status") == "done", (
                    *ctx, "outbox_mark expected status done", post_row.get("status"),
                )
                assert post_attempts == pre_attempts + 1, (*ctx, "attempts mismatch", pre_attempts + 1, post_attempts)
                assert (
                    post_row.get("settle_body") is None
                    and post_row.get("last_error") is None
                    and post_row.get("next_attempt_at") is None
                    and post_row.get("lease_owner") is None
                    and post_row.get("leased_until") is None
                ), (*ctx, "outbox_mark done cleanup mismatch", post_row)
            else:
                assert post_row.get("status") != "done", (
                    *ctx,
                    "outbox_mark transitioned to done when superseded or not done/guarded",
                    mark.done, mark.guard_zero_reap, inputs_superseded,
                )
                _assert_only_allowed_row_changes(pre_row, post_row, _OUTBOX_DONE_COLS - {"settle_body"}, context=ctx)
                assert post_row.get("lease_owner") is None and post_row.get("leased_until") is None, (
                    *ctx, "outbox_mark did not clear lease",
                )
                assert post_row.get("terminal_at") is None, (*ctx, "outbox_mark set terminal_at on non-done row")
                if inputs_superseded or zero_reap_pending:
                    # storage_gcp_settle_outbox.py:901-914
                    assert post_row.get("status") == "pending", (
                        *ctx, "outbox_mark must keep superseded or unrecorded zero-reap row pending",
                        post_row.get("status"), inputs_superseded, zero_reap_pending,
                    )
                    assert post_attempts == pre_attempts, (
                        *ctx, "outbox_mark must preserve attempts on supersession or zero-reap deferral",
                        pre_attempts, post_attempts,
                    )
                    exp_err = pre_row.get("last_error") if inputs_superseded else "zero-reap reconciliation pending"
                    assert _strict_same(post_row.get("last_error"), exp_err), (
                        *ctx, "outbox_mark last_error mismatch", exp_err, post_row.get("last_error"),
                    )
                    post_updated = storage_gcp_settle_outbox._ts_str(post_row.get("updated_at"))
                    live_next = (
                        storage_gcp_settle_outbox._ts_str(pre_row.get("next_attempt_at"))
                        if mark.expected_intent_inputs is not None
                        else None
                    )
                    exp_next = (
                        live_next
                        if live_next is not None and post_updated is not None and live_next <= post_updated
                        else post_updated
                    )
                    assert _strict_same(storage_gcp_settle_outbox._ts_str(post_row.get("next_attempt_at")), exp_next), (
                        *ctx, "outbox_mark next_attempt_at mismatch", exp_next, post_row.get("next_attempt_at"),
                    )
                elif mark.park_seconds is not None:
                    # storage_gcp_settle_outbox.py: park_seconds keeps pending without spending attempts.
                    assert post_row.get("status") == "pending", (
                        *ctx, "outbox_mark park_seconds must keep row pending", post_row.get("status"),
                    )
                    assert post_attempts == pre_attempts, (
                        *ctx, "outbox_mark park_seconds must preserve attempts", pre_attempts, post_attempts,
                    )
                    exp_err = (mark.error or "drain failed")[:1000]
                    assert _strict_same(post_row.get("last_error"), exp_err), (
                        *ctx, "outbox_mark last_error mismatch", exp_err, post_row.get("last_error"),
                    )
                    post_updated = storage_gcp_settle_outbox._ts_str(post_row.get("updated_at"))
                    assert post_updated is not None, (*ctx, "outbox_mark park_seconds missing updated_at")
                    exp_next = (
                        _parse_utc_iso(post_updated, context=(*ctx, "updated_at"))
                        + dt.timedelta(seconds=mark.park_seconds)
                    ).isoformat().replace("+00:00", "Z")
                    assert _strict_same(storage_gcp_settle_outbox._ts_str(post_row.get("next_attempt_at")), exp_next), (
                        *ctx, "outbox_mark next_attempt_at mismatch", exp_next, post_row.get("next_attempt_at"),
                    )
                else:
                    # storage_gcp_settle_outbox.py:915-935
                    exp_attempts = pre_attempts + 1
                    assert post_attempts == exp_attempts, (*ctx, "attempts mismatch", exp_attempts, post_attempts)
                    exp_status = "dead" if (mark.force_dead or exp_attempts >= mark.max_attempts) else "pending"
                    assert post_row.get("status") == exp_status, (
                        *ctx, "outbox_mark status mismatch", exp_status, post_row.get("status"),
                    )
                    if exp_status == "dead":
                        assert post_row.get("next_attempt_at") is None, (
                            *ctx, "dead outbox_mark row must clear next_attempt_at", post_row.get("next_attempt_at"),
                        )
                    else:
                        assert post_row.get("next_attempt_at") is not None, (
                            *ctx, "pending outbox_mark row must set next_attempt_at",
                        )
                    exp_err = (mark.error or "drain failed")[:1000]
                    assert _strict_same(post_row.get("last_error"), exp_err), (
                        *ctx, "outbox_mark last_error mismatch", exp_err, post_row.get("last_error"),
                    )
    elif commit.owner in ("outbox_claim_refill", "outbox_resolve_refill"):
        _assert_only_allowed_row_changes(
            pre_row, post_row, _AUTO_REFILL_OUTBOX_COLS | {"updated_at"}, context=ctx,
        )
    elif commit.owner in (_FINALIZER_OWNERS | {"zero_reap_settle"}) and post_row.get("status") == "done":
        _assert_only_allowed_row_changes(pre_row, post_row, _OUTBOX_DONE_COLS, context=ctx)
        if commit.owner == "zero_reap_settle":
            assert ob_k[1] == "settle" and pre_row.get("status") == "pending" and pre_row.get("lease_owner") is None, (
                *ctx, "zero_reap_settle may only mark an unleased pending settle row done", ob_k, pre_row,
            )
    elif commit.owner == "outbox_enqueue":
        assert pre_row.get("status") == "pending" and post_row.get("status") == "pending", (
            *ctx, "non-pending row refreshed", pre_row.get("status"), post_row.get("status"),
        )
        pre_leased = pre_row.get("leased_until")
        post_updated = post_row.get("updated_at")
        if pre_leased is not None and post_updated is not None:
            assert _parse_utc_iso(pre_leased, context=(*ctx, "leased_until")) < _parse_utc_iso(
                post_updated, context=(*ctx, "updated_at"),
            ), (*ctx, "actively leased row refreshed", pre_leased, post_updated)
        _assert_only_allowed_row_changes(pre_row, post_row, _OUTBOX_REFRESH_COLS, context=ctx)
    elif commit.owner in _HANDLER_ENQUEUE_OWNERS:
        _assert_only_allowed_row_changes(pre_row, post_row, _OUTBOX_ENQUEUE_COLS, context=ctx)
    else:
        raise AssertionError((*ctx, "unexpected owner wrote outbox row"))
    _verify_outbox_row_clocks(commit, post_row, ctx=ctx)


def _verify_outbox_transitions(
    commits: Sequence[_ObservedCommit],
    *,
    auth_id: str | None,
    res_id: str | None,
    kind: str,
    extracted_outbox: dict[str, Any] | None,
    case_id: str,
    pre_outbox_rows: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    db: Any = None,
    scope: _TargetScope | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify per-commit owned outbox transitions and capture overwritten and sibling rows."""
    resolved_scope = _ensure_target_scope(scope, auth_id, res_id)
    target_key = (auth_id, kind) if auth_id is not None else None
    raw_enqueued: list[dict[str, Any]] = []
    target_writes: list[tuple[int, _ObservedCommit, Mapping[str, Any] | None, Mapping[str, Any] | None]] = []
    sibling_changes: list[dict[str, Any]] = []
    tracked_outbox: dict[tuple[str, str], dict[str, Any]] | None = (
        {ob_k: dict(row) for ob_k, row in pre_outbox_rows.items() if ob_k[0] == auth_id}
        if auth_id is not None and pre_outbox_rows is not None
        else None
    )
    for commit in commits:
        if tracked_outbox is not None:
            for ob_k in sorted(k for k in (set(commit.outbox_pre) | set(commit.outbox_post)) if k[0] == auth_id):
                pre_t = commit.outbox_pre.get(ob_k)
                post_t = commit.outbox_post.get(ob_k)
                if pre_t is not None:
                    assert ob_k in tracked_outbox, (case_id, "outbox", ob_k, "created without commit")
                    assert _row_dict_same(tracked_outbox[ob_k], pre_t), (
                        case_id, "outbox", ob_k, "changed between commits", tracked_outbox[ob_k], pre_t,
                    )
                elif post_t is not None:
                    assert ob_k not in tracked_outbox, (case_id, "outbox", ob_k, "deleted without commit")
                if post_t is not None:
                    tracked_outbox[ob_k] = dict(post_t)
                else:
                    tracked_outbox.pop(ob_k, None)
        if target_key is not None and (target_key in commit.outbox_pre or target_key in commit.outbox_post):
            target_writes.append((
                len(target_writes), commit, commit.outbox_pre.get(target_key), commit.outbox_post.get(target_key),
            ))
        if commit.owner is None and not commit.independent:
            if auth_id is not None:
                assert not any(ob_k[0] == auth_id for ob_k in set(commit.outbox_pre) | set(commit.outbox_post)), (
                    case_id, "unrecognized transaction wrote target outbox row", commit.seq,
                )
            continue
        if commit.independent:
            continue
        if _is_unrelated_commit(commit, resolved_scope):
            for ob_k in sorted(set(commit.outbox_pre) | set(commit.outbox_post)):
                _verify_outbox_row_transition(
                    commit, ob_k, commit.outbox_pre.get(ob_k), commit.outbox_post.get(ob_k),
                    ctx=(case_id, "outbox", ob_k, commit.owner, commit.seq),
                )
            continue
        if auth_id is None:
            continue
        for ob_k in sorted(set(commit.outbox_pre) | set(commit.outbox_post)):
            if ob_k[0] != auth_id:
                continue
            pre_row = commit.outbox_pre.get(ob_k)
            post_row = commit.outbox_post.get(ob_k)
            if post_row is not None:
                extra_cols = sorted(set(post_row) - _OUTBOX_ROW_COL_SET)
                assert not extra_cols, (case_id, "outbox", ob_k, "unexpected columns", extra_cols)
            if ob_k != target_key and (
                pre_row is None or post_row is None or not _row_dict_same(pre_row, post_row)
            ):
                sibling_changes.append({
                    "intent_kind": ob_k[1],
                    "owner": commit.owner,
                    "before": _extract_outbox_row(pre_row),
                    "after": _extract_outbox_row(post_row),
                })
            if pre_row is None and post_row is not None and commit.owner in _HANDLER_ENQUEUE_OWNERS and ob_k == target_key:
                raw_enqueued.append(dict(post_row))
                continue
            _verify_outbox_row_transition(
                commit, ob_k, pre_row, post_row,
                ctx=(case_id, "outbox", ob_k, commit.owner, commit.seq),
            )
    if auth_id is None:
        return None, [], []
    if tracked_outbox is not None and db is not None and hasattr(db, "settle_outbox"):
        cur_outbox = {ob_k: row for ob_k, row in db.settle_outbox.items() if ob_k[0] == auth_id}
        assert set(cur_outbox) == set(tracked_outbox), (
            case_id, "outbox", "row set changed without commit", sorted(tracked_outbox), sorted(cur_outbox),
        )
        for ob_k, cur_row in cur_outbox.items():
            assert _row_dict_same(tracked_outbox[ob_k], cur_row), (
                case_id, "outbox", ob_k, "changed without commit", tracked_outbox[ob_k], cur_row,
            )
    assert len(raw_enqueued) <= 1, (case_id, "multiple handler-owned enqueue inserts observed", len(raw_enqueued))
    enqueued_outbox_row: dict[str, Any] | None = None
    if raw_enqueued:
        candidate_enqueued = _extract_outbox_row(raw_enqueued[0])
        if _canonical_json(candidate_enqueued) != _canonical_json(extracted_outbox):
            enqueued_outbox_row = candidate_enqueued
    replaced_outbox_rows: list[dict[str, Any]] = []
    final_canon = _canonical_json(extracted_outbox)
    for idx, commit, pre_ob_row, post_ob_row in target_writes:
        if commit.owner is None or commit.independent:
            continue
        if _is_unrelated_commit(commit, resolved_scope):
            continue
        if post_ob_row is None:
            if pre_ob_row is not None:
                deleted_row = _extract_outbox_row(pre_ob_row)
                if deleted_row is not None:
                    replaced_outbox_rows.append({"deleted": deleted_row})
            continue
        if pre_ob_row is None and commit.owner in _HANDLER_ENQUEUE_OWNERS:
            continue
        later_writes = target_writes[idx + 1 :]
        if not later_writes:
            continue
        later_deleted = any(lp is None for _i, _c, _lpre, lp in later_writes)
        if not later_deleted:
            if commit.owner == "outbox_claim" and commit.claim_args is not None and commit.outbox_iso_window is not None:
                continue
            if commit.owner == "outbox_attach_refill" and all(
                lp is not None and all(_strict_same(post_ob_row.get(col), lp.get(col)) for col in _AUTO_REFILL_OUTBOX_COLS)
                for _i, _c, _lpre, lp in later_writes
            ):
                continue
        extracted_mid = _extract_outbox_row(post_ob_row)
        if extracted_mid is not None and _canonical_json(extracted_mid) != final_canon:
            replaced_outbox_rows.append(extracted_mid)
    return enqueued_outbox_row, replaced_outbox_rows, sibling_changes


def _collect_replaced_generations(
    commits: Sequence[_ObservedCommit],
    *,
    db: Any,
    scope: _TargetScope,
    pre_gen_ids: frozenset[str],
    case_id: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Validate committed generation writes; return `(replaced, independent_gens, missing_at_finalization)`."""
    if db is None:
        return [], [], False
    writes_by_gid: dict[str, list[dict[str, Any]]] = {}
    independent_gids: set[str] = set()
    gen_target = scope.gen_id
    pre_had_target_gen = gen_target is not None and gen_target in pre_gen_ids
    saw_target_finalization = False
    finalized_without_gen = False
    expected_gen_at_finalization = False
    repaired_target_gen_after_finalize = False
    for commit in commits:
        if commit.owner is None and not commit.independent:
            assert not any(gen_target is None or gid == gen_target for gid in commit.gen_rows), (
                case_id, "unrecognized transaction wrote target generation", commit.seq,
            )
            continue
        if commit.independent or _is_unrelated_commit(commit, scope):
            for gid, gen_row in sorted(commit.gen_rows.items()):
                if not commit.independent:
                    extra_cols = sorted(set(gen_row) - _GENERATION_KNOWN_COLS)
                    assert not extra_cols, (case_id, "generation", gid, "unexpected columns", extra_cols)
                    _extract_generation_row(gid, gen_row)
                if gid != gen_target:
                    independent_gids.add(gid)
            continue
        is_target_finalization = commit.owner in _FINALIZER_OWNERS and any(
            _matches_target_identity(t.authorization_id, t.reservation_id, auth_id=scope.auth_id, res_id=scope.res_id)
            for t in commit.transitions
        )
        if is_target_finalization:
            saw_target_finalization = True
            wrote_target_gen = gen_target is not None and gen_target in commit.gen_rows
            if not pre_had_target_gen and not wrote_target_gen:
                finalized_without_gen = True
            if commit.expect_generation_at_commit:
                expected_gen_at_finalization = True
        elif (
            commit.owner == "repair_delivery"
            and saw_target_finalization
            and finalized_without_gen
            and gen_target is not None
            and gen_target in commit.gen_rows
        ):
            repaired_target_gen_after_finalize = True
        for gid, gen_row in sorted(commit.gen_rows.items()):
            assert gen_target is not None and gid == gen_target, (
                case_id, "generation", "unexpected generation written for target", gen_target, gid, commit.owner, commit.seq,
            )
            extra_cols = sorted(set(gen_row) - _GENERATION_KNOWN_COLS)
            assert not extra_cols, (case_id, "generation", gid, "unexpected columns", extra_cols)
            writes_by_gid.setdefault(gid, []).append(gen_row)
    replaced: list[dict[str, Any]] = []
    for gid, rows in sorted(writes_by_gid.items()):
        final_row = db.generation_records.get(gid)
        final_extracted: dict[str, Any] | None = None
        final_raw: str | None = None
        if final_row is not None:
            final_extracted, final_raw = _extract_generation_row(gid, final_row)
        final_canon = None if final_extracted is None else _canonical_json(final_extracted)
        for idx, row in enumerate(rows):
            extracted, raw_payload = _extract_generation_row(gid, row)
            is_last_and_present = idx == len(rows) - 1 and final_row is not None
            if is_last_and_present:
                assert _canonical_json(extracted) == final_canon and raw_payload == final_raw, (
                    case_id, "generation", gid, "changed without commit",
                )
                continue
            if _canonical_json(extracted) != final_canon or raw_payload != final_raw:
                entry = dict(extracted)
                if raw_payload != final_raw:
                    entry["payload_raw_sha256"] = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
                replaced.append(entry)
    independent_gens: list[dict[str, Any]] = []
    for gid, gen_row in sorted(db.generation_records.items()):
        gid_s = str(gid)
        if gid_s == gen_target:
            continue
        if gid_s in independent_gids:
            extracted_ind, _raw = _extract_generation_row(gid_s, gen_row)
            independent_gens.append(extracted_ind)
        else:
            assert gid_s in pre_gen_ids, (
                case_id, "generation", gid_s, "unexpected non-target generation present",
            )
    missing_at_finalization = finalized_without_gen and (
        expected_gen_at_finalization or repaired_target_gen_after_finalize
    )
    return replaced, independent_gens, missing_at_finalization


def _verify_append_only_outboxes(
    commits: Sequence[_ObservedCommit],
    *,
    db: Any,
    pre_activity: Sequence[Mapping[str, Any]],
    pre_benchmark: Sequence[Mapping[str, Any]],
    case_id: str,
) -> None:
    """Confirm activity and benchmark outboxes stayed append-only with no hidden columns or overwrites."""
    if db is None:
        return
    for label, pre_rows, cur_rows, added_rows, known_cols in (
        (
            "activity_outbox",
            pre_activity,
            db.operational_analytics_outbox,
            [row for c in commits for row in c.activity_inserts],
            _ACTIVITY_KNOWN_COLS,
        ),
        (
            "benchmark_outbox",
            pre_benchmark,
            db.analytics_outbox,
            [row for c in commits for row in c.benchmark_inserts],
            _BENCHMARK_KNOWN_COLS,
        ),
    ):
        expected = [*pre_rows, *added_rows]
        assert len(cur_rows) == len(expected), (case_id, label, "row count mismatch", len(expected), len(cur_rows))
        for idx, (exp_row, act_row) in enumerate(zip(expected, cur_rows, strict=True)):
            extra = sorted(set(act_row) - known_cols)
            assert not extra, (case_id, label, idx, "unexpected columns", extra)
            assert set(exp_row) == set(act_row) and all(_strict_same(exp_row[k], act_row[k]) for k in exp_row), (
                case_id, label, idx, "row altered or overwritten", exp_row, act_row,
            )


def _extract_outbox_events(
    rows: Sequence[Mapping[str, Any]],
    *,
    payload_id_key: str,
    shard_fn: Any,
    expected_kind: str | None = None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for ev in rows:
        raw_payload = ev.get("payload")
        assert type(raw_payload) is str, (ev.get("event_id"), "outbox payload must be str", type(raw_payload))
        payload = json.loads(raw_payload)
        assert type(payload) is dict, (ev.get("event_id"), "outbox payload must decode to dict", type(payload))
        event_id, shard = ev.get("event_id"), ev.get("shard")
        assert type(event_id) is str and type(shard) is int, ev
        assert _strict_same(event_id, payload.get(payload_id_key)), (
            event_id, payload_id_key, payload.get(payload_id_key),
        )
        item: dict[str, Any] = {"shard": shard, "event_id": event_id, "payload": payload}
        if expected_kind is not None:
            event_kind = ev.get("event_kind")
            assert type(event_kind) is str and event_kind == expected_kind, (event_id, event_kind, expected_kind)
            assert shard == shard_fn(f"{event_kind}:{event_id}"), (event_id, event_kind, shard)
            item["event_kind"] = event_kind
        else:
            assert shard == shard_fn(event_id), (event_id, shard)
        events.append(item)
    return events


def _partition_outbox_events(
    rows: Sequence[Mapping[str, Any]],
    *,
    pre_count: int,
    target_event_id: str | None,
    payload_id_key: str,
    shard_fn: Any,
    expected_kind: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    extracted = _extract_outbox_events(
        rows, payload_id_key=payload_id_key, shard_fn=shard_fn, expected_kind=expected_kind,
    )
    target_events: list[dict[str, Any]] = []
    other_events: list[dict[str, Any]] = []
    for idx, item in enumerate(extracted):
        if target_event_id is not None and item["event_id"] == target_event_id:
            target_events.append(item)
        elif idx >= pre_count:
            other_events.append(item)
    return target_events, other_events


def _encode_body_fields(body_obj: Any) -> dict[str, Any]:
    """Store canonical JSON body inline, or its sha256 when over BODY_HASH_THRESHOLD bytes."""
    canonical_bytes = _canonical_json(body_obj).encode("utf-8")
    if len(canonical_bytes) > BODY_HASH_THRESHOLD:
        return {"body_sha256": hashlib.sha256(canonical_bytes).hexdigest()}
    return {"body": body_obj}


def _render_http_exception(exc: HTTPException, *, runner: asyncio.Runner | None = None) -> Any:
    """Render an HTTPException through the real application StarletteHTTPException handler once."""
    from trusted_router import main as app_main

    exc_handler: Any = app_main.app.exception_handlers[StarletteHTTPException]
    req = Request({"type": "http", "method": "POST", "path": "/v1/settlements", "headers": [], "query_string": b""})
    res = exc_handler(req, exc)
    if not inspect.iscoroutine(res):
        return res
    if runner is not None:
        return runner.run(res)
    with asyncio.Runner(loop_factory=asyncio.new_event_loop) as local_runner:
        return local_runner.run(res)


def _extract_response_meta(resp: Any, raw_body_bytes: bytes, *, case_id: str) -> tuple[Any, int, list[list[str]]]:
    """Extract `(content_type, content_length, extra_headers)` keeping repeated header value order."""
    raw_headers = getattr(resp, "raw_headers", None)
    assert raw_headers is not None, (case_id, "response missing raw_headers")
    raw_pairs: list[tuple[str, str]] = []
    for k, v in raw_headers:
        assert type(k) is bytes and type(v) is bytes, (
            case_id, "raw_headers entries must be (bytes, bytes)", type(k), type(v),
        )
        assert k == k.lower(), (case_id, "raw_headers names must be lowercase bytes", k)
        raw_pairs.append((k.decode("latin-1"), v.decode("latin-1")))
    cl_vals = [v for k, v in raw_pairs if k == "content-length"]
    assert cl_vals == [str(len(raw_body_bytes))], (case_id, cl_vals, len(raw_body_bytes))
    ct_vals = [v for k, v in raw_pairs if k == "content-type"]
    ct: Any = _MISSING if not ct_vals else (ct_vals[0] if len(ct_vals) == 1 else ct_vals)
    # Stable sort by header name only so repeated values for the same header keep wire order.
    extras = [
        [k, v] for k, v in sorted(
            ((k, v) for k, v in raw_pairs if k not in ("content-length", "content-type")),
            key=lambda pair: pair[0],
        )
    ]
    return ct, len(raw_body_bytes), extras


def _parse_identity(raw: bytes, *, runtime: Any, now: int) -> tuple[str | None, str | None, str | None]:
    try:
        parsed = handler.parse(raw)
    except HTTPException:
        return None, None, None
    res_id: str | None = None
    if runtime is not None and runtime.signer is not None:
        try:
            res_id = verify_lookup_ticket(parsed.ticket, [runtime.signer.trusted], now).reservation_id
        except (ValueError, TypeError):
            res_id = None
    return parsed.terminal.authorization_id, res_id, billing.canonical_hash(parsed.terminal)


_T = TypeVar("_T")


class _LocalScope(Generic[_T]):
    """Thread-local slot paired with a ContextVar token so child threads and Context().run do not inherit it."""

    def __init__(self, name: str, default: _T) -> None:
        self._local = threading.local()
        self._cv: ContextVar[object | None] = ContextVar(name, default=None)
        self._default = default

    def get(self) -> _T:
        entry = getattr(self._local, "entry", None)
        if entry is None:
            return self._default
        tok, value = entry
        return value if self._cv.get() is tok else self._default

    @contextmanager
    def bind(self, value: _T) -> Iterator[None]:
        prev = getattr(self._local, "entry", None)
        tok = object()
        self._local.entry = (tok, value)
        cv_tok = self._cv.set(tok)
        try:
            yield
        finally:
            self._cv.reset(cv_tok)
            self._local.entry = prev


@dataclass
class _ScopedClaim:
    consumed: bool = False
    in_flight: bool = False
    retry_token_ref: weakref.ReferenceType[Any] | None = None
    last_retry_attempt: int = 0
    payload: Any = None


_BOOKING_ACTOR: ContextVar[str | None] = ContextVar("async_v1_booking_actor", default=None)
_ACTOR_EXPLICIT: _LocalScope[bool] = _LocalScope("async_v1_actor_explicit_token", False)
_WORKER_ENTRY: _LocalScope[tuple[Any, str, Any] | None] = _LocalScope("async_v1_worker_entry_token", None)
_TLS_TOKENS: ContextVar[frozenset[object]] = ContextVar("async_v1_tls_tokens", default=frozenset())
_REQUEST_HANDLER: _LocalScope[bool] = _LocalScope("async_v1_request_handler_token", False)
_ENQUEUE_SCOPE: _LocalScope[_ScopedClaim | None] = _LocalScope("async_v1_enqueue_scope_token", None)
_INDEPENDENT_TXN: _LocalScope[_ScopedClaim | None] = _LocalScope("async_v1_independent_txn_token", None)
_SLOT_RELEASE_SCOPE: _LocalScope[_ScopedClaim | None] = _LocalScope("async_v1_slot_release_scope_token", None)
_USER_MODEL_SLOT_RELEASE_OWNER = "user_model_slot_release"
_HANDLER_ENQUEUE_TAGS: frozenset[str] = frozenset({"tr_async_settle_enqueue", "tr_async_refund_enqueue"})
_HANDLER_ENQUEUE_OWNERS: frozenset[str] = _HANDLER_ENQUEUE_TAGS | {"async_settle_enqueue"}
_RETENTION_DEFER_OUTBOX_OWNERS: frozenset[str] = frozenset({"outbox_enqueue", "outbox_park"}) | _HANDLER_ENQUEUE_OWNERS
_RETENTION_DONE_OUTBOX_OWNERS: frozenset[str] = frozenset({
    "outbox_mark", "typed_finalize", "leased_finalize", "zero_reap_settle",
})
_OUTBOX_ROW_RETENTION_OWNERS: frozenset[str] = frozenset({
    "zero_reap_settle", "outbox_mark", "outbox_park", "outbox_enqueue",
})
_RETENTION_OP_CLOCK_ARM_OWNERS: frozenset[str] = frozenset({"typed_finalize", "reap_finalize", "settle_atomic"})
_RETENTION_RES_ID_MUTABLE_OWNERS: frozenset[str] = frozenset({"outbox_enqueue"})
_OUTBOX_INSERT_OWNERS: frozenset[str] = _HANDLER_ENQUEUE_OWNERS | frozenset({"outbox_enqueue", "typed_finalize"})
_OUTBOX_GUARD_STATUSES: frozenset[str] = frozenset(storage_gcp_settle_outbox.GUARD_STATUSES)
_FINALIZER_OWNERS: frozenset[str] = frozenset({
    "typed_finalize", "leased_finalize", "reap_finalize", "settle_atomic",
})
_OWNER_TO_OP_KIND: dict[str, str] = {
    "typed_finalize": "typed",
    "leased_finalize": "leased",
    "reap_finalize": "reap",
    "settle_atomic": "settle",
    "repair_delivery": "repair",
    "zero_reap_settle": "zero_reap_settle",
}
_VALID_BOOKING_ACTORS: frozenset[str] = frozenset({"request", "worker"})
_VALID_SETTLE_OUTCOMES: frozenset[str] = frozenset(
    val for name, val in vars(storage_gcp_authorize.SettleOutcome).items()
    if name.isupper() and type(val) is str
)
# Production modules remain unchanged under the corpus-only boundary, so real
# worker entry points (including drain leased reconciliation, reaper, and
# memory-handoff flushing) are wrapped on their module attributes while
# observing. Neither request scope nor automatic worker entry scope grants a
# blanket actor to arbitrary hooks: both validate one call-stack walk from the
# installed entry point (by code identity) through the required apply or
# reconciliation/reap endpoint (by code identity), allowing flexible helpers
# defined in those production modules while checking every intervening call
# site whether or not an external frame is visible. Race fixtures that
# deliberately act as a worker opt in explicitly with `_booking_actor`.
_WORKER_ENTRY_POINTS: tuple[tuple[Any, str], ...] = (
    (settle_outbox_worker, "_apply_claimed"),
    (settle_outbox_worker, "_apply_slot"),
    (settle_outbox_worker, "drain_pass"),
    (settle_outbox_drain, "drain_settle_outbox"),
    (settle_outbox_drain, "housekeeping"),
    (settle_outbox_drain, "reconcile_expired_leases"),
    (storage_gcp_authorize, "reap_expired_reservations_result"),
    (storage_gcp_authorize, "reap_expired_reservations"),
    (fastpath_settle, "reconcile_each"),
    (fastpath_settle, "reconcile_reaped"),
    (internal_gateway, "drain_settle_outbox"),
    (internal_gateway, "reconcile_expired_leases"),
)


def _nested_code(fn: Any, *names: str) -> CodeType:
    code = getattr(_unwrap_callable(fn), "__code__", None)
    if not isinstance(code, CodeType):
        raise AssertionError(f"no code object for {fn!r}")
    for name in names:
        matched = next((const for const in code.co_consts if isinstance(const, CodeType) and const.co_name == name), None)
        if matched is None:
            raise AssertionError(f"nested code {name!r} not found in {fn!r}")
        code = matched
    return code


def _unwrap_callable(obj: Any) -> Any:
    cur = obj
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, functools.partial):
            cur = cur.func
            continue
        if isinstance(cur, MethodType):
            cur = cur.__func__
            continue
        if isinstance(cur, NonCallableMock) and cur._mock_wraps is not None:
            cur = cur._mock_wraps
            continue
        wrapped = getattr(cur, "__wrapped__", None)
        if wrapped is not None:
            cur = wrapped
            continue
        break
    return cur


@functools.lru_cache(maxsize=64)
def _resolved_filename(filename: str) -> str | None:
    if not filename or (filename.startswith("<") and filename.endswith(">")):
        return None
    try:
        return str(Path(filename).resolve())
    except OSError:
        return None


@functools.lru_cache(maxsize=16)
def _file_call_targets(resolved_path: str) -> dict[str, dict[str | None, frozenset[int]]]:
    try:
        source = Path(resolved_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=resolved_path)
    except (OSError, SyntaxError):
        return {}
    grouped: dict[str, dict[str | None, set[int]]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            callee = node.func
            if isinstance(callee, ast.Name):
                recv_name: str | None = None
                name = callee.id
            elif isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name):
                recv_name = callee.value.id
                name = callee.attr
            else:
                continue
            end_line = node.end_lineno if node.end_lineno is not None else node.lineno
            grouped.setdefault(name, {}).setdefault(recv_name, set()).update(range(node.lineno, end_line + 1))
    return {
        name: {recv: frozenset(lines) for recv, lines in recv_map.items()}
        for name, recv_map in grouped.items()
    }


def _matches_bound_callee(callable_obj: Any, arg0: Any, expected: Any) -> bool:
    if callable_obj is expected:
        return True
    if isinstance(expected, MethodType):
        if callable_obj is expected.__func__ and arg0 is expected.__self__:
            return True
        if (
            isinstance(callable_obj, MethodType)
            and callable_obj.__func__ is expected.__func__
            and callable_obj.__self__ is expected.__self__
        ):
            return True
    return False


def _matches_frame_target(
    frame: FrameType, recv_name: str | None, call_name: str, callable_obj: Any, arg0: Any,
) -> bool:
    if recv_name is None:
        expected = frame.f_locals[call_name] if call_name in frame.f_locals else frame.f_globals.get(call_name, _MISSING)
        return expected is not _MISSING and _matches_bound_callee(callable_obj, arg0, expected)
    recv = frame.f_locals.get(recv_name, _MISSING)
    if recv is _MISSING:
        recv = frame.f_globals.get(recv_name, _MISSING)
    if recv is _MISSING or recv is None:
        return False
    if isinstance(recv, NonCallableMock):
        inst_dict = getattr(recv, "__dict__", None)
        if isinstance(inst_dict, dict) and call_name in inst_dict:
            return _matches_bound_callee(callable_obj, arg0, inst_dict[call_name])
        child = recv._mock_children.get(call_name, _MISSING)
        return child is not _MISSING and _matches_bound_callee(callable_obj, arg0, child)
    cls = type(recv)
    cls_attr = inspect.getattr_static(cls, call_name, _MISSING)
    if cls_attr is not _MISSING and (hasattr(type(cls_attr), "__set__") or hasattr(type(cls_attr), "__delete__")):
        expected = getattr(recv, call_name, _MISSING)
        return expected is not _MISSING and _matches_bound_callee(callable_obj, arg0, expected)
    inst_dict = getattr(recv, "__dict__", None)
    if isinstance(inst_dict, dict) and call_name in inst_dict:
        return _matches_bound_callee(callable_obj, arg0, inst_dict[call_name])
    if isinstance(cls_attr, FunctionType):
        return (callable_obj is cls_attr and arg0 is recv) or (
            isinstance(callable_obj, MethodType)
            and callable_obj.__func__ is cls_attr
            and callable_obj.__self__ is recv
        )
    if isinstance(cls_attr, staticmethod):
        return callable_obj is cls_attr.__func__
    if isinstance(cls_attr, classmethod):
        fn_obj = cls_attr.__func__
        return (callable_obj is fn_obj and arg0 is cls) or (
            isinstance(callable_obj, MethodType)
            and callable_obj.__func__ is fn_obj
            and callable_obj.__self__ is cls
        )
    expected = getattr(recv, call_name, _MISSING)
    return expected is not _MISSING and _matches_bound_callee(callable_obj, arg0, expected)


class _CodeIdentityMap(MutableMapping[CodeType, _T]):
    """Map retained code objects strictly by identity, ignoring structural equality."""

    def __init__(self, items: Iterable[tuple[CodeType, _T]] = ()) -> None:
        self._items: dict[int, tuple[CodeType, _T]] = {}
        for code, value in items:
            self._items[id(code)] = (code, value)

    def __getitem__(self, code: CodeType) -> _T:
        entry = self._items.get(id(code))
        if entry is None or entry[0] is not code:
            raise KeyError(code)
        return entry[1]

    def __setitem__(self, code: CodeType, value: _T) -> None:
        self._items[id(code)] = (code, value)

    def __delitem__(self, code: CodeType) -> None:
        entry = self._items.get(id(code))
        if entry is None or entry[0] is not code:
            raise KeyError(code)
        del self._items[id(code)]

    def __contains__(self, code: object) -> bool:
        entry = self._items.get(id(code))
        return entry is not None and entry[0] is code

    def __iter__(self) -> Iterator[CodeType]:
        return (entry[0] for entry in self._items.values())

    def __len__(self) -> int:
        return len(self._items)


class _CodeIdentitySet:
    """Immutable set of retained code objects compared strictly with `is`."""

    def __init__(self, codes: Iterable[CodeType] = ()) -> None:
        self._codes: _CodeIdentityMap[None] = _CodeIdentityMap((code, None) for code in codes)

    def __contains__(self, code: object) -> bool:
        return code in self._codes

    def __iter__(self) -> Iterator[CodeType]:
        return iter(self._codes)

    def __len__(self) -> int:
        return len(self._codes)

    def __or__(self, other: Iterable[CodeType]) -> _CodeIdentitySet:
        return _CodeIdentitySet((*self._codes, *other))


_EMPTY_CODE_SET: _CodeIdentitySet = _CodeIdentitySet()


class _CallSiteMonitor:
    """Track active runtime calls in watched production frames via sys.monitoring."""

    def __init__(
        self,
        *,
        watched_files: Iterable[str],
        watched_pairs: Iterable[tuple[str | None, str]],
        watched_prefixes: Iterable[tuple[str, tuple[str, ...]]] = (),
        base_codes: Iterable[CodeType] = (),
    ) -> None:
        self._watched_files = frozenset(watched_files)
        self._watched_pairs = frozenset(watched_pairs)
        self._watched_prefixes = tuple(watched_prefixes)
        self._base_codes = tuple(base_codes)
        self._lock = threading.Lock()
        self._tls = threading.local()
        self._refcount = 0
        self._tool_id: int | None = None
        self._generation = 0
        self._tracked: dict[int, weakref.ReferenceType[CodeType]] = {}

    def _should_watch(self, code: CodeType) -> bool:
        resolved = _resolved_filename(code.co_filename)
        if resolved is None:
            return False
        if resolved in self._watched_files:
            return True
        if (resolved, code.co_name) in self._watched_pairs:
            return True
        return any(resolved == path and code.co_name.startswith(prefixes) for path, prefixes in self._watched_prefixes)

    def _thread_calls(self) -> dict[int, tuple[CodeType, Any, Any]]:
        gen = self._generation
        if getattr(self._tls, "gen", -1) != gen:
            self._tls.gen = gen
            self._tls.calls = {}
        calls: dict[int, tuple[CodeType, Any, Any]] = self._tls.calls
        return calls

    def _enable_code_locked(self, code: CodeType) -> None:
        if self._tool_id is None:
            return
        cid = id(code)
        ref = self._tracked.get(cid)
        if ref is not None and ref() is code:
            return
        events = sys.monitoring.events
        sys.monitoring.set_local_events(
            self._tool_id, code, events.CALL | events.INSTRUCTION | events.PY_RETURN,
        )
        self._tracked[cid] = weakref.ref(code)

    def _on_start(self, code: CodeType, _offset: int) -> Any:
        if self._should_watch(code):
            with self._lock:
                self._enable_code_locked(code)
        return sys.monitoring.DISABLE

    def _on_instruction(self, _code: CodeType, _offset: int) -> None:
        self._thread_calls().pop(id(sys._getframe(1)), None)

    def _on_return(self, _code: CodeType, _offset: int, _retval: Any) -> None:
        self._thread_calls().pop(id(sys._getframe(1)), None)

    def _on_call(self, code: CodeType, _offset: int, callable_obj: Any, arg0: Any) -> None:
        frame = sys._getframe(1)
        self._thread_calls()[id(frame)] = (code, callable_obj, arg0)

    def active_call(self, frame: FrameType) -> tuple[Any, Any] | None:
        if self._refcount <= 0:
            return None
        entry = self._thread_calls().get(id(frame))
        if entry is None or entry[0] is not frame.f_code:
            return None
        return entry[1], entry[2]

    @contextmanager
    def acquire(self) -> Iterator[None]:
        events = sys.monitoring.events
        with self._lock:
            if self._refcount == 0:
                tid = next(
                    (cand for cand in (3, 4, 2, 5, 1, 0) if sys.monitoring.get_tool(cand) is None),
                    None,
                )
                if tid is None:
                    raise AssertionError("no free sys.monitoring tool id available for call-site attribution")
                sys.monitoring.use_tool_id(tid, "async_v1_call_sites")
                self._tool_id = tid
                self._generation += 1
                sys.monitoring.register_callback(tid, events.PY_START, self._on_start)
                sys.monitoring.register_callback(tid, events.CALL, self._on_call)
                sys.monitoring.register_callback(tid, events.INSTRUCTION, self._on_instruction)
                sys.monitoring.register_callback(tid, events.PY_RETURN, self._on_return)
                for code in self._base_codes:
                    self._enable_code_locked(code)
                sys.monitoring.set_events(tid, events.PY_START)
            self._refcount += 1
        try:
            yield
        finally:
            with self._lock:
                self._refcount -= 1
                if self._refcount == 0 and self._tool_id is not None:
                    tid = self._tool_id
                    self._tool_id = None
                    sys.monitoring.set_events(tid, 0)
                    for ref in tuple(self._tracked.values()):
                        tracked_code = ref()
                        if tracked_code is not None:
                            sys.monitoring.set_local_events(tid, tracked_code, 0)
                    self._tracked.clear()
                    for ev in (events.PY_START, events.CALL, events.INSTRUCTION, events.PY_RETURN):
                        sys.monitoring.register_callback(tid, ev, None)
                    sys.monitoring.free_tool_id(tid)
                    self._generation += 1
                    self._tls.calls = {}


def _collect_nested_codes(root: CodeType, out: _CodeIdentityMap[None]) -> None:
    if root in out:
        return
    out[root] = None
    for const in root.co_consts:
        if isinstance(const, CodeType):
            _collect_nested_codes(const, out)


def _prod_code_set(base: CodeType, *fns: Any) -> _CodeIdentitySet:
    """Return `base` plus any same-file, same-name replacement code (e.g. in-memory exec mutations)."""
    codes: list[CodeType] = [base]
    base_file = _resolved_filename(base.co_filename)
    for fn in fns:
        cur = fn if isinstance(fn, CodeType) else getattr(_unwrap_callable(fn), "__code__", None)
        if isinstance(cur, CodeType) and cur.co_name == base.co_name and _resolved_filename(cur.co_filename) == base_file:
            codes.append(cur)
    return _CodeIdentitySet(codes)


def _is_at_any_call_site(
    frame: FrameType, call_names: Iterable[str], *, base_codes: _CodeIdentitySet | None = None,
) -> bool:
    active = _CALL_SITE_MONITOR.active_call(frame)
    if active is None:
        return False
    callable_obj, arg0 = active
    code = frame.f_code
    resolved = _resolved_filename(code.co_filename)
    if resolved is None:
        return False
    targets_by_name = _file_call_targets(resolved)
    check_lines = code in (base_codes if base_codes is not None else _BASE_CALL_CODES)
    for name in call_names:
        recv_map = targets_by_name.get(name)
        if recv_map:
            for recv_name, lines in recv_map.items():
                if check_lines and frame.f_lineno not in lines:
                    continue
                if _matches_frame_target(frame, recv_name, name, callable_obj, arg0):
                    return True
        elif not check_lines and _matches_frame_target(frame, None, name, callable_obj, arg0):
            return True
    return False


def _is_at_call_site(frame: FrameType, call_name: str, *, base_codes: _CodeIdentitySet | None = None) -> bool:
    return _is_at_any_call_site(frame, (call_name,), base_codes=base_codes)


assert (
    storage_gcp_authorize.__file__ is not None
    and fake_spanner.__file__ is not None
    and handler.__file__ is not None
    and settle_outbox_apply.__file__ is not None
    and settle_outbox_drain.__file__ is not None
    and settle_outbox_worker.__file__ is not None
    and fastpath_settle.__file__ is not None
    and storage_gcp.__file__ is not None
    and async_settle_memory.__file__ is not None
)
_PROD_PACKAGE_PREFIX: str = str(Path(storage_gcp_authorize.__file__).resolve().parent) + os.sep
_HANDLER_FILE: str = str(Path(handler.__file__).resolve())
_APPLY_FILE: str = str(Path(settle_outbox_apply.__file__).resolve())
_DRAIN_FILE: str = str(Path(settle_outbox_drain.__file__).resolve())
_WORKER_FILE: str = str(Path(settle_outbox_worker.__file__).resolve())
_FASTPATH_SETTLE_FILE: str = str(Path(fastpath_settle.__file__).resolve())
_AUTHORIZE_FILE: str = str(Path(storage_gcp_authorize.__file__).resolve())
_STORAGE_GCP_FILE: str = str(Path(storage_gcp.__file__).resolve())
_MEMORY_HANDOFF_FILE: str = str(Path(async_settle_memory.__file__).resolve())
_REQUEST_FINISH_FILES: frozenset[str] = frozenset({_HANDLER_FILE, _APPLY_FILE})
_WORKER_FINISH_FILES: frozenset[str] = frozenset({
    _APPLY_FILE, _DRAIN_FILE, _WORKER_FILE, _FASTPATH_SETTLE_FILE, _MEMORY_HANDOFF_FILE,
})
_STORAGE_GCP_FINALIZE_PREFIXES: tuple[str, ...] = ("typed_finalize", "typed_record_zero_reap")
_STORAGE_GCP_WORKER_PREFIXES: tuple[str, ...] = (*_STORAGE_GCP_FINALIZE_PREFIXES, "reap_expired_reservations")
_AUTHORIZE_WORKER_PREFIXES: tuple[str, ...] = ("reap_expired_reservations",)
_PROD_FILE_OWNERS: dict[str, tuple[Any, ...]] = {
    _HANDLER_FILE: (handler,),
    _APPLY_FILE: (settle_outbox_apply,),
    _DRAIN_FILE: (settle_outbox_drain,),
    _WORKER_FILE: (settle_outbox_worker,),
    _FASTPATH_SETTLE_FILE: (fastpath_settle,),
    _MEMORY_HANDOFF_FILE: (async_settle_memory, MemoryHandoff),
    _AUTHORIZE_FILE: (storage_gcp_authorize,),
    _STORAGE_GCP_FILE: (SpannerStore,),
}
_CALL_ALIASES: dict[str, tuple[str, ...]] = {
    "typed_record_zero_reap_settle": ("record_zero_reap",),
    "finish_here": ("reconcile",),
    "reap_expired_reservations_result": ("rich_reaper", "_reap_result"),
    "reap_expired_reservations": ("_reap",),
}
_FAKE_SPANNER_FILE: str = str(Path(fake_spanner.__file__).resolve())
_CHECKER_FILE: str = str(Path(__file__).resolve())


def _find_direct_caller(
    start_frame: FrameType | None,
    *,
    allowed_codes: _CodeIdentitySet,
    call_name: str,
    base_codes: _CodeIdentitySet | None = None,
    allowed_internal_skips: _CodeIdentitySet = _EMPTY_CODE_SET,
) -> FrameType | None:
    """Walk upward across external wrappers to `allowed_codes` paused at `call_name`."""
    frame = start_frame
    while frame is not None:
        code = frame.f_code
        if code in allowed_codes:
            return frame if _is_at_call_site(frame, call_name, base_codes=base_codes) else None
        if code not in allowed_internal_skips:
            resolved = _resolved_filename(code.co_filename)
            if resolved is not None and (
                resolved.startswith(_PROD_PACKAGE_PREFIX)
                or resolved == _FAKE_SPANNER_FILE
                or resolved == _CHECKER_FILE
            ):
                return None
        frame = frame.f_back
    return None


def _is_claimed_row(row: Any) -> bool:
    return getattr(row, "lease_owner", None) is not None or getattr(row, "leased_until", None) is not None


@dataclass(frozen=True)
class _ObservedBooking:
    actor: str
    authorization_id: str | None
    reservation_id: str | None
    finalizer: str = "typed"
    reap_timestamp: dt.datetime | None = None
    reap_pass_timestamp: dt.datetime | None = None
    reap_clock_window: tuple[dt.datetime, dt.datetime] | None = None
    leased_key_shard_count: int | None = None
    key_usage: int = 0
    window_utc_window: tuple[dt.datetime, dt.datetime] | None = None


@dataclass(frozen=True)
class _ReleaseCreditCall:
    workspace_id: str
    shard: int
    hold: int
    actual: int
    window: tuple[dt.datetime, dt.datetime]


@dataclass(frozen=True)
class _SettlementTransition:
    authorization_id: str | None
    reservation_id: str | None


@dataclass(frozen=True)
class _FrozenPayoutInput:
    authorization_id: str
    intent_kind: str
    actual_cost_micro: int
    user_model: tuple[Any, Any, Any] = (None, None, None)
    app_markup: tuple[Any, Any, Any] = (None, None, None)
    custom_model_markup: tuple[Any, Any, Any, Any] = (None, None, None, None)


@dataclass(frozen=True)
class _TypedPayoutCall:
    authorization_id: str | None
    success: bool | None
    actual_micro: int | None
    user_model: tuple[Any, Any, Any, Any] | None = None
    app_markup: tuple[Any, Any, Any, Any] | None = None
    custom_model_markup: tuple[Any, Any, Any, Any] | None = None


def _extract_frozen_payout_input(row: Any) -> _FrozenPayoutInput | None:
    auth_id = getattr(row, "authorization_id", None)
    intent_kind = getattr(row, "intent_kind", None)
    actual_cost = getattr(row, "actual_cost_micro", None)
    raw_body = getattr(row, "settle_body", None)
    if type(auth_id) is not str or type(intent_kind) is not str or type(actual_cost) is not int or type(raw_body) is not str:
        return None
    try:
        parsed = json.loads(raw_body)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return _FrozenPayoutInput(
        authorization_id=auth_id,
        intent_kind=intent_kind,
        actual_cost_micro=actual_cost,
        user_model=(
            parsed.get(USER_MODEL_PAYOUT_SETTLE_FIELD),
            parsed.get(USER_MODEL_OWNER_SETTLE_FIELD),
            parsed.get(USER_MODEL_ID_SETTLE_FIELD),
        ),
        app_markup=(
            parsed.get(APP_MARKUP_PAYOUT_SETTLE_FIELD),
            parsed.get(APP_MARKUP_OWNER_SETTLE_FIELD),
            parsed.get(APP_MARKUP_APP_ID_SETTLE_FIELD),
        ),
        custom_model_markup=(
            parsed.get(CUSTOM_MODEL_MARKUP_CHARGE_SETTLE_FIELD),
            parsed.get(CUSTOM_MODEL_MARKUP_PAYOUT_SETTLE_FIELD),
            parsed.get(CUSTOM_MODEL_MARKUP_OWNER_SETTLE_FIELD),
            parsed.get(CUSTOM_MODEL_MARKUP_ID_SETTLE_FIELD),
        ),
    )


def _pack_payout_obj(obj: Any, id_attr: str) -> tuple[Any, Any, Any, Any] | None:
    if obj is None:
        return None
    return (
        getattr(obj, "owner_user_id", None),
        getattr(obj, id_attr, None),
        getattr(obj, "amount_microdollars", None),
        getattr(obj, "payer_workspace_id", None),
    )


@dataclass(frozen=True)
class _OutboxMarkCall:
    done: bool
    guard_zero_reap: bool = False
    expected_intent_inputs: tuple[Any, ...] | None = None
    force_dead: bool = False
    max_attempts: int = 8
    error: str | None = None
    lease_owner: str | None = None
    check_lease_owner: bool = True
    target_key: tuple[str, str] | None = None
    park_seconds: int | None = None


@dataclass(frozen=True)
class _ZeroReapCallArgs:
    mark_intent: str | None = None
    intent_payload_hash: str | None = None
    expected_lease_owner: str | None = None
    expected_intent_inputs: tuple[Any, ...] | None = None
    lease_check_now: dt.datetime | None = None
    persist_generation: bool | None = None
    has_activity_outbox: bool | None = None
    has_benchmark_outbox: bool | None = None


@dataclass
class _BookingCallState:
    owner: str
    finalizer: str
    database: Any
    actor: str | None
    authorization_id: str | None
    reservation_id: str | None
    utc_before: dt.datetime
    reap_timestamp: dt.datetime | None = None
    reap_pass_timestamp: dt.datetime | None = None
    reap_clock_window: tuple[dt.datetime, dt.datetime] | None = None
    key_usage: int = 0
    expect_generation_at_commit: bool = False
    frozen_payout_input: _FrozenPayoutInput | None = None
    payout_call: _TypedPayoutCall | None = None
    shard_counts: list[tuple[str, int]] = field(default_factory=list)
    committed_transitions: list[_SettlementTransition] = field(default_factory=list)
    zero_reap_call: _ZeroReapCallArgs | None = None
    committed_zero_reap: list[tuple[str, bool, dict[str, Any] | None, dt.datetime | None]] = field(default_factory=list)
    zero_reap_explicit_now: dt.datetime | None = None
    zero_reap_iso_fn: Callable[[], str] | None = None
    leased_starts_retention: bool = False
    leased_zero_reap: bool = False
    leased_zero_reap_has_gen: bool = False


@dataclass(frozen=True)
class _CapturedBookingContext:
    actor: str | None
    finalizer: str
    window_utc_window: tuple[dt.datetime, dt.datetime]
    reap_timestamp: dt.datetime | None = None
    reap_pass_timestamp: dt.datetime | None = None
    reap_clock_window: tuple[dt.datetime, dt.datetime] | None = None
    key_usage: int = 0
    expect_generation_at_commit: bool = False
    frozen_payout_input: _FrozenPayoutInput | None = None
    payout_call: _TypedPayoutCall | None = None
    shard_counts: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class _SlotReleaseInfo:
    authorization_id: str
    model_id: str
    slot_id: str
    stored_model_id: str | None
    writes_exact: bool
    apply_authorization_id: str | None = None


@dataclass(frozen=True)
class _CommitCapture:
    independent: bool
    owner: str | None
    rc_calls: tuple[_ReleaseCreditCall, ...]
    done_iso_window: tuple[str, str] | None
    outbox_iso_window: tuple[str, str] | None
    claim_args: tuple[str, str, str, str] | None
    op_kind: str | None
    op_now: dt.datetime | None
    op_clock_window: tuple[dt.datetime, dt.datetime] | None
    transitions: tuple[_SettlementTransition, ...]
    unsettled_rows: tuple[tuple[str, str], ...]
    booking_context: _CapturedBookingContext | None
    auth_keys: frozenset[str]
    res_keys: frozenset[str]
    outbox_keys: frozenset[tuple[str, str]]
    gen_keys: frozenset[str]
    ws_written: frozenset[str]
    entity_keys: frozenset[tuple[str, str]]
    trust_workspaces: frozenset[str]
    credit_workspaces: frozenset[str] = frozenset()
    key_hashes: frozenset[str] = frozenset()
    other_writes: tuple[tuple[Any, ...], ...] = ()
    payout_ops: tuple[tuple[str, str, Any], ...] = ()
    pre_existing_movements: frozenset[tuple[str, str]] = frozenset()
    call_actor: str | None = None
    in_request_handler: bool = False
    slot_release: _SlotReleaseInfo | None = None
    admit_zero_reap: bool = False
    zero_reap_admit_auth_states: tuple[tuple[str, bool, bool, bool], ...] = ()
    mark_call: _OutboxMarkCall | None = None
    mark_zero_reap_auth_states: tuple[tuple[str, bool, bool, bool], ...] = ()
    zero_reap_call: _ZeroReapCallArgs | None = None
    zero_reap_live_intent: dict[str, Any] | None = None
    leased_starts_retention: bool = False
    leased_zero_reap: bool = False
    leased_zero_reap_has_gen: bool = False


def _matches_target_identity(
    b_aid: str | None, b_rid: str | None, *, auth_id: str | None, res_id: str | None,
) -> bool:
    return (auth_id is not None and b_aid == auth_id) or (res_id is not None and b_rid == res_id)


def _is_valid_unrelated_slot_release(commit: _ObservedCommit, scope: _TargetScope) -> bool:
    sr = commit.slot_release
    if commit.owner != _USER_MODEL_SLOT_RELEASE_OWNER or sr is None or not sr.writes_exact:
        return False
    if not sr.authorization_id or sr.authorization_id == scope.auth_id:
        return False
    if sr.apply_authorization_id != sr.authorization_id:
        return False
    if sr.stored_model_id is None or sr.stored_model_id != sr.model_id:
        return False
    if sr.slot_id != _user_model_slot_id(sr.model_id, sr.authorization_id):
        return False
    if async_v1.generation_id_for_authorization(sr.authorization_id) not in scope.other_gen_ids:
        return False
    credit_ws, key_ids, trust_ws, ws_ids = _commit_counter_identities(commit)
    if credit_ws or key_ids or trust_ws or ws_ids:
        return False
    if (
        commit.transitions or commit.unsettled_rows
        or commit.auth_written or commit.auth_pre or commit.auth_post
        or commit.res_written or commit.res_pre or commit.res_post
        or commit.outbox_written or commit.outbox_pre or commit.outbox_post
        or commit.gen_rows or commit.gen_written
        or commit.activity_inserts or commit.benchmark_inserts
        or commit.payout_ops or commit.movement_pre or commit.movement_post
        or commit.earnings_pre or commit.earnings_post
        or commit.entity_pre or commit.entity_post
    ):
        return False
    if commit.entity_keys != frozenset({(_USER_MODEL_SLOT_KIND, sr.slot_id)}):
        return False
    return commit.other_writes == (("tr_entities", _USER_MODEL_SLOT_KIND, sr.slot_id),)


def _is_unrelated_commit(commit: _ObservedCommit, scope: _TargetScope) -> bool:
    """Return True for a worker commit belonging solely to a known non-target identity."""
    if commit.independent:
        return False
    actor = commit.call_actor or commit.booking_actor
    if commit.owner is None or actor != "worker":
        return False
    if commit.owner == _USER_MODEL_SLOT_RELEASE_OWNER:
        return _is_valid_unrelated_slot_release(commit, scope)
    if scope.auth_id is not None:
        if scope.auth_id in commit.auth_written or any(aid == scope.auth_id for aid, _ik in commit.outbox_written):
            return False
        if ("gateway_authorization", scope.auth_id) in commit.entity_keys:
            return False
    if scope.res_id is not None and scope.res_id in commit.res_written:
        return False
    if scope.gen_id is not None:
        if scope.gen_id in commit.gen_rows or ("generation", scope.gen_id) in commit.entity_keys:
            return False
        if any(row.get("event_id") == scope.gen_id for row in commit.activity_inserts):
            return False
        if any(ek == "generation_by_workspace" and scope.gen_id in eid for ek, eid in commit.entity_keys):
            return False
    if scope.benchmark_id is not None and any(
        row.get("event_id") == scope.benchmark_id for row in commit.benchmark_inserts
    ):
        return False
    if any(
        _matches_target_identity(t.authorization_id, t.reservation_id, auth_id=scope.auth_id, res_id=scope.res_id)
        for t in commit.transitions
    ):
        return False
    if commit.other_writes:
        if any(not item or item[0] not in _PAYOUT_TABLES for item in commit.other_writes):
            return False
        if commit.owner not in _PAYOUT_OWNERS:
            return False
        if not any(
            t.authorization_id is not None and t.authorization_id != scope.auth_id
            for t in commit.transitions
        ):
            return False
    has_other_identity = bool(
        commit.transitions
        or commit.auth_written
        or commit.res_written
        or commit.outbox_written
        or any(ek in _LEGACY_ENTITY_KINDS for ek, _eid in commit.entity_keys)
        or (commit.gen_rows and all(gid in scope.other_gen_ids for gid in commit.gen_rows))
        or (commit.activity_inserts and all(row.get("event_id") in scope.other_gen_ids for row in commit.activity_inserts))
        or (
            commit.benchmark_inserts
            and all(row.get("event_id") in scope.other_benchmark_ids for row in commit.benchmark_inserts)
        )
    )
    if not has_other_identity:
        return False
    if any(gid not in scope.other_gen_ids for gid in commit.gen_rows):
        return False
    if any(row.get("event_id") not in scope.other_gen_ids for row in commit.activity_inserts):
        return False
    if any(row.get("event_id") not in scope.other_benchmark_ids for row in commit.benchmark_inserts):
        return False
    return True


def _extract_settlement_transitions(
    *,
    owner: str | None,
    auth_keys: frozenset[str],
    res_keys: frozenset[str],
    pre_auth_tbl: Mapping[str, Mapping[str, Any]],
    post_auth_tbl: Mapping[str, Mapping[str, Any]],
    pre_res_tbl: Mapping[str, Mapping[str, Any]],
    post_res_tbl: Mapping[str, Mapping[str, Any]],
    existing_auths: Mapping[str, Mapping[str, Any]],
    entity_keys: frozenset[tuple[str, str]] = frozenset(),
    pre_rows: Mapping[tuple[str, str], Any] | None = None,
    post_rows: Mapping[tuple[str, str], Any] | None = None,
) -> tuple[tuple[_SettlementTransition, ...], tuple[tuple[str, str], ...]]:
    """Pair committed settled False->True transitions across authorizations and reservations."""
    settled_auths: dict[str, str | None] = {}
    unsettled_rows: list[tuple[str, str]] = []
    for a_k in sorted(auth_keys):
        pre_row = pre_auth_tbl.get(a_k)
        post_row = post_auth_tbl.get(a_k)
        was = bool(pre_row is not None and pre_row.get("settled") is True)
        now = bool(post_row is not None and post_row.get("settled") is True)
        if post_row is not None and was and not now:
            unsettled_rows.append(("authorization", a_k))
        elif post_row is not None and not was and now:
            rid_val = post_row.get("reservation_id")
            if rid_val is None and pre_row is not None:
                rid_val = pre_row.get("reservation_id")
            settled_auths[a_k] = None if rid_val is None else str(rid_val)
    for ekind, eid in sorted(entity_keys):
        if ekind != "gateway_authorization" or eid in settled_auths:
            continue
        pre_ent = pre_rows.get((ekind, eid)) if pre_rows is not None else None
        post_ent = post_rows.get((ekind, eid)) if post_rows is not None else None
        pre_doc = json.loads(pre_ent.body) if (pre_ent is not None and type(getattr(pre_ent, "body", None)) is str) else None
        post_doc = json.loads(post_ent.body) if (post_ent is not None and type(getattr(post_ent, "body", None)) is str) else None
        was = isinstance(pre_doc, dict) and pre_doc.get("settled") is True
        now = isinstance(post_doc, dict) and post_doc.get("settled") is True
        if isinstance(post_doc, dict) and was and not now:
            unsettled_rows.append(("legacy_authorization", eid))
        elif isinstance(post_doc, dict) and not was and now:
            rid_val = post_doc.get("credit_reservation_id")
            if rid_val is None and isinstance(pre_doc, dict):
                rid_val = pre_doc.get("credit_reservation_id")
            settled_auths[eid] = None if rid_val is None else str(rid_val)
    settled_res: dict[str, str | None] = {}
    for r_k in sorted(res_keys):
        pre_row = pre_res_tbl.get(r_k)
        post_row = post_res_tbl.get(r_k)
        was = bool(pre_row is not None and pre_row.get("settled") is True)
        now = bool(post_row is not None and post_row.get("settled") is True)
        if post_row is not None and was and not now:
            unsettled_rows.append(("reservation", r_k))
        elif post_row is not None and not was and now:
            aid_val = post_row.get("authorization_id")
            if aid_val is None and pre_row is not None:
                aid_val = pre_row.get("authorization_id")
            aid_str = None if aid_val is None else str(aid_val)
            # Closing an orphaned zero-hold scope row whose authorization was already settled is not a booking.
            if (
                owner == "reap_finalize"
                and aid_str is not None
                and aid_str not in settled_auths
                and int(post_row.get("credit_reserved_micro") or 0) == 0
                and int(post_row.get("key_reserved_micro") or 0) == 0
            ):
                prior_auth = pre_auth_tbl.get(aid_str) if aid_str in pre_auth_tbl else existing_auths.get(aid_str)
                if prior_auth is not None and prior_auth.get("settled") is True:
                    continue
            settled_res[r_k] = aid_str
    matched_res: set[str] = set()
    transitions: list[_SettlementTransition] = []
    for a_k, a_rid in settled_auths.items():
        if a_rid is not None and a_rid in settled_res and a_rid not in matched_res and settled_res[a_rid] in (None, a_k):
            matched_res.add(a_rid)
            transitions.append(_SettlementTransition(a_k, a_rid))
        elif a_rid is None:
            pair_r = next((rk for rk, raid in settled_res.items() if rk not in matched_res and raid == a_k), None)
            if pair_r is not None:
                matched_res.add(pair_r)
                transitions.append(_SettlementTransition(a_k, pair_r))
            else:
                transitions.append(_SettlementTransition(a_k, None))
        else:
            transitions.append(_SettlementTransition(a_k, a_rid))
    for r_k, r_aid in settled_res.items():
        if r_k not in matched_res:
            transitions.append(_SettlementTransition(r_aid, r_k))
    return tuple(transitions), tuple(unsettled_rows)


@dataclass
class _OutboxCallTracker:
    owner: str
    status_field: str | None = None
    committed_updates: int = 0
    committed_statuses: list[Any] = field(default_factory=list)
    mark_call: _OutboxMarkCall | None = None


@dataclass
class _TxnRunScope:
    independent: bool
    enqueue_active: bool
    explicit_actor: str | None
    in_request_handler: bool
    booking_call: Any
    mark_iso: str | None
    outbox_op_iso: tuple[str, str] | None
    claim_args: tuple[str, str, str, str] | None
    active_op: Any
    outbox_call: _OutboxCallTracker | None = None
    is_batch: bool = False
    slot_release: tuple[str, str, str] | None = None
    slot_release_apply_auth_id: str | None = None
    retry_deferred: bool = False
    actor_explicit: bool = False
    retry_tokens: frozenset[object] = frozenset()
    pending_retry: tuple[_RetryInvocation, _ScopedClaim | None, _ScopedClaim | None, _ScopedClaim | None] | None = None
    pending_enqueue_owner: str | None = None
    claimed: tuple[_ScopedClaim | None, _ScopedClaim | None, _ScopedClaim | None] = (None, None, None)
    claimed_retry_info: _RetryInvocation | None = None
    invoked_txn: Any = None
    rb_succeeded: bool = False
    admit_zero_reap: bool = False
    zero_reap_iso_slot: list[str | None] | None = None
    zero_reap_attempt_iso: str | None = None
    zero_reap_rb_tokens: frozenset[object] = frozenset()
    zero_reap_last_txn: Any = None


def _active_claim(scope: _LocalScope[_ScopedClaim | None]) -> _ScopedClaim | None:
    claim = scope.get()
    return None if claim is None or claim.consumed else claim


_RetryInvocation = tuple[Any, int, int, tuple[type[BaseException], ...], str | None]
_RETRY_RB_TOKENS: weakref.WeakKeyDictionary[Any, frozenset[object]] = weakref.WeakKeyDictionary()


def _claim_object(
    claim: _ScopedClaim | None,
    retry_info: _RetryInvocation | None,
) -> _ScopedClaim | None:
    if claim is None:
        return None
    if not claim.consumed:
        claim.consumed = True
        claim.in_flight = True
        if retry_info is not None:
            claim.retry_token_ref = weakref.ref(retry_info[0])
            claim.last_retry_attempt = retry_info[1]
        return claim
    if (
        not claim.in_flight
        and retry_info is not None
        and claim.retry_token_ref is not None
        and claim.retry_token_ref() is retry_info[0]
        and retry_info[1] > claim.last_retry_attempt
    ):
        claim.in_flight = True
        claim.last_retry_attempt = retry_info[1]
        return claim
    return None


def _claim_for_run(
    scope: _LocalScope[_ScopedClaim | None],
    retry_info: _RetryInvocation | None,
) -> _ScopedClaim | None:
    return _claim_object(scope.get(), retry_info)


def _release_claim_after_run(
    claim: _ScopedClaim | None,
    retry_info: _RetryInvocation | None,
    exc: BaseException | None,
) -> None:
    if claim is None:
        return
    claim.in_flight = False
    if (
        exc is not None
        and retry_info is not None
        and isinstance(exc, retry_info[3])
        and retry_info[1] < retry_info[2]
    ):
        return
    claim.retry_token_ref = None


def _is_enqueue_scope_active() -> bool:
    return _active_claim(_ENQUEUE_SCOPE) is not None


def _is_independent_transaction() -> bool:
    return _active_claim(_INDEPENDENT_TXN) is not None


@dataclass(frozen=True)
class _ObservedCommit:
    seq: int = 0
    owner: str | None = None
    independent: bool = False
    done_outbox: dict[tuple[str, str], Any] = field(default_factory=dict)
    done_outbox_guarded_auths: frozenset[str] = frozenset()
    outbox_pre: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    outbox_post: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    done_iso_window: tuple[str, str] | None = None
    outbox_iso_window: tuple[str, str] | None = None
    claim_args: tuple[str, str, str, str] | None = None
    auth_changes: dict[str, tuple[Any, Any, bool, bool]] = field(default_factory=dict)
    res_changes: dict[str, tuple[Any, Any, bool, bool]] = field(default_factory=dict)
    auth_pre: dict[str, dict[str, Any]] = field(default_factory=dict)
    auth_post: dict[str, dict[str, Any]] = field(default_factory=dict)
    res_pre: dict[str, dict[str, Any]] = field(default_factory=dict)
    res_post: dict[str, dict[str, Any]] = field(default_factory=dict)
    auth_written: frozenset[str] = frozenset()
    res_written: frozenset[str] = frozenset()
    outbox_written: frozenset[tuple[str, str]] = frozenset()
    transitions: tuple[_SettlementTransition, ...] = ()
    unsettled_rows: tuple[tuple[str, str], ...] = ()
    booking_actor: str | None = None
    call_actor: str | None = None
    in_request_handler: bool = False
    slot_release: _SlotReleaseInfo | None = None
    gen_rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    gen_written: frozenset[str] = frozenset()
    expect_generation_at_commit: bool = False
    activity_inserts: tuple[dict[str, Any], ...] = ()
    benchmark_inserts: tuple[dict[str, Any], ...] = ()
    credit_pre: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    credit_post: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    payment_claims_pre: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    payment_claims_post: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    key_pre: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    key_post: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    key_meta_pre: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    key_meta_post: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    credit_updated_at_written: dict[tuple[str, int], tuple[Any, ...]] = field(default_factory=dict)
    ws_pre: dict[str, tuple[int, Any] | None] = field(default_factory=dict)
    ws_post: dict[str, tuple[int, Any] | None] = field(default_factory=dict)
    ws_body_pre: dict[str, str | None] = field(default_factory=dict)
    ws_body_post: dict[str, str | None] = field(default_factory=dict)
    ws_entity_written: frozenset[str] = frozenset()
    ws_updated_at_written: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    entity_keys: frozenset[tuple[str, str]] = frozenset()
    entity_pre: dict[tuple[str, str], tuple[int, Any, str | None]] = field(default_factory=dict)
    entity_post: dict[tuple[str, str], tuple[int, Any, str | None]] = field(default_factory=dict)
    entity_updated_at_written: dict[tuple[str, str], tuple[Any, ...]] = field(default_factory=dict)
    credit_extra_changed: tuple[tuple[str, int, str, Any, Any], ...] = ()
    trust_nonclaim_writes: tuple[tuple[str, str, str], ...] = ()
    other_writes: tuple[tuple[Any, ...], ...] = ()
    payout_ops: tuple[tuple[str, str, Any], ...] = ()
    pre_existing_movements: frozenset[tuple[str, str]] = frozenset()
    frozen_payout_input: _FrozenPayoutInput | None = None
    payout_call: _TypedPayoutCall | None = None
    movement_pre: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    movement_post: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    earnings_pre: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    earnings_post: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    earnings_updated_at_written: dict[tuple[str, int], tuple[Any, ...]] = field(default_factory=dict)
    trust_workspaces: frozenset[str] = frozenset()
    credit_workspaces: frozenset[str] = frozenset()
    key_hashes: frozenset[str] = frozenset()
    release_credit_calls: tuple[_ReleaseCreditCall, ...] = ()
    op_kind: str | None = None
    op_now: dt.datetime | None = None
    op_clock_window: tuple[dt.datetime, dt.datetime] | None = None
    admit_zero_reap: bool = False
    zero_reap_admit_auth_states: tuple[tuple[str, bool, bool, bool], ...] = ()
    mark_call: _OutboxMarkCall | None = None
    mark_zero_reap_auth_states: tuple[tuple[str, bool, bool, bool], ...] = ()
    zero_reap_call: _ZeroReapCallArgs | None = None
    zero_reap_live_intent: dict[str, Any] | None = None
    leased_starts_retention: bool = False
    leased_zero_reap: bool = False
    leased_zero_reap_has_gen: bool = False


@contextmanager
def _booking_actor(actor: str) -> Iterator[None]:
    """Bind the explicit booking actor for the current execution context and restore on exit."""
    assert actor in _VALID_BOOKING_ACTORS, f"invalid booking actor: {actor!r}"
    token = _BOOKING_ACTOR.set(actor)
    try:
        with _ACTOR_EXPLICIT.bind(True), _WORKER_ENTRY.bind(None):
            yield
    finally:
        _BOOKING_ACTOR.reset(token)


@contextmanager
def _worker_entry_scope(owner: Any, attr: str, orig: Any) -> Iterator[None]:
    """Bind automatic worker scope for a wrapped production worker entry point."""
    token = _BOOKING_ACTOR.set("worker")
    try:
        with _ACTOR_EXPLICIT.bind(False), _REQUEST_HANDLER.bind(False), _WORKER_ENTRY.bind((owner, attr, orig)):
            yield
    finally:
        _BOOKING_ACTOR.reset(token)


@contextmanager
def _request_handler_scope() -> Iterator[None]:
    """Mark execution inside `_record_handle_call`'s `handler.handle` without setting a blanket actor."""
    with _REQUEST_HANDLER.bind(True):
        yield


@contextmanager
def _clear_booking_actor() -> Iterator[None]:
    """Clear any inherited booking actor, request/worker scope, enqueue binding, and independent flag."""
    actor_token = _BOOKING_ACTOR.set(None)
    tls_token = _TLS_TOKENS.set(frozenset())
    try:
        with (
            _ACTOR_EXPLICIT.bind(False),
            _WORKER_ENTRY.bind(None),
            _REQUEST_HANDLER.bind(False),
            _ENQUEUE_SCOPE.bind(None),
            _INDEPENDENT_TXN.bind(None),
            _SLOT_RELEASE_SCOPE.bind(None),
        ):
            yield
    finally:
        _TLS_TOKENS.reset(tls_token)
        _BOOKING_ACTOR.reset(actor_token)


@contextmanager
def _independent_transaction() -> Iterator[None]:
    """Bind an explicit independent exemption to the single transaction or batch declared in this block."""
    with _clear_booking_actor(), _INDEPENDENT_TXN.bind(_ScopedClaim()):
        yield


class _SyncFrontDoorClient(fastpath_frontdoor.FrontDoorClient):
    """Run mock front-door calls inline without daemon-thread scheduling or wall-clock waits.

    Keeps real terminal serialization, MockTransport I/O, and response parsing;
    real thread-timeout behavior stays in the focused front-door tests.
    """

    def _call(
        self,
        path: str,
        body: dict[str, Any],
        *,
        permits: threading.BoundedSemaphore | None = None,
        unserved_ok: bool = False,
        deadline: float | None = None,
        strict_json: bool = False,
        budget: fastpath_frontdoor.CallersBudget | None = None,
    ) -> dict[str, Any] | None:
        pool = permits if permits is not None else self._permits
        if not pool.acquire(blocking=False):
            return None
        try:
            if deadline is None:
                deadline = self._clock() + self._budget
            if min(deadline - self._clock(), self._budget) <= 0:
                return None
            try:
                return self._call_within(path, body, deadline, unserved_ok, strict_json, budget)
            except Exception:  # noqa: BLE001 - matches FrontDoorClient._call boundary
                fastpath_frontdoor.logger.exception("fastpath %s failed", path)
                return None
        finally:
            pool.release()


def _make_front_door_client(answer: Mapping[str, Any]) -> fastpath_frontdoor.FrontDoorClient:
    """Build a deterministic synchronous mock-transport FrontDoorClient returning `answer`."""
    payload = dict(answer)
    return _SyncFrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=60.0,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=payload)),
    )


def _decode_front_door_request(request: httpx.Request) -> dict[str, Any]:
    """Decode one outbound front-door HTTP request, hashing serialized wire and record bytes."""
    raw_bytes = bytes(request.read())
    body = json.loads(raw_bytes)
    assert isinstance(body, dict), (request.method, request.url.path, type(body))
    entry: dict[str, Any] = {
        "method": request.method,
        "path": request.url.path,
        "body_raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }
    if "Envelope" in body:
        entry["envelope"] = body["Envelope"]
    if "Charge" in body:
        entry["charge"] = body["Charge"]
    for wire_key, rec_key in (("Full", "full"), ("Money", "money")):
        if wire_key in body:
            assert type(body[wire_key]) is str, (wire_key, type(body[wire_key]))
            decoded_bytes = base64.b64decode(body[wire_key].encode("ascii"), validate=True)
            entry[rec_key] = json.loads(decoded_bytes)
            entry[f"{rec_key}_raw_sha256"] = hashlib.sha256(decoded_bytes).hexdigest()
    extra = {k: v for k, v in body.items() if k not in ("Envelope", "Charge", "Full", "Money")}
    if extra:
        entry["extra"] = extra
    return entry


@contextmanager
def _observe_front_door() -> Iterator[tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
    """Capture ordered outbound front-door requests and owner decisions separately."""
    requests_log: list[dict[str, Any]] = []
    responses_log: list[dict[str, Any]] = []
    decisions_log: list[dict[str, Any]] = []
    lock = threading.Lock()
    orig_call_within = fastpath_frontdoor.FrontDoorClient._call_within
    orig_forward = fastpath_settle.forward_terminal

    class _RecordingTransport(httpx.BaseTransport):
        def __init__(self, inner: httpx.BaseTransport) -> None:
            self._inner = inner

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            req_entry = _decode_front_door_request(request)
            with lock:
                requests_log.append(req_entry)
            response = self._inner.handle_request(request)
            raw_resp = bytes(response.read())
            resp_entry: dict[str, Any] = {
                "status_code": response.status_code,
                "body_raw_sha256": hashlib.sha256(raw_resp).hexdigest(),
            }
            try:
                resp_entry["body"] = json.loads(raw_resp)
            except ValueError:
                pass
            with lock:
                responses_log.append(resp_entry)
            return response

    def _wrapped_call_within(self: Any, *args: Any, **kwargs: Any) -> Any:
        client = self._client
        orig_transport = client._transport
        client._transport = _RecordingTransport(orig_transport)
        try:
            return orig_call_within(self, *args, **kwargs)
        finally:
            client._transport = orig_transport

    def _wrapped_forward(client: Any, authorization: Any, *args: Any, **kwargs: Any) -> Any:
        if client is None:
            return orig_forward(client, authorization, *args, **kwargs)
        with lock:
            resp_start = len(responses_log)
        try:
            decision = orig_forward(client, authorization, *args, **kwargs)
        except fastpath_settle.Undecided as exc:
            with lock:
                owner_responses = list(responses_log[resp_start:])
                undec_entry: dict[str, Any] = {
                    "kind": "undecided",
                    "frontdoor_failed": exc.frontdoor_failed,
                    "reason": str(exc),
                    "owner_responses": owner_responses,
                }
                if exc.frontdoor_recorded:
                    undec_entry["frontdoor_recorded"] = True
                decisions_log.append(undec_entry)
            raise
        with lock:
            owner_responses = list(responses_log[resp_start:])
            dec_entry: dict[str, Any] = {
                "kind": "decided",
                "success": decision.success,
                "charge": decision.charge,
                "outcome": decision.outcome,
                "closed": decision.closed,
                "owner_responses": owner_responses,
            }
            if decision.generation is not None:
                dec_entry["generation_cost"] = decision.generation.total_cost_microdollars
            decisions_log.append(dec_entry)
        return decision

    with (
        _patch_attr(fastpath_frontdoor.FrontDoorClient, "_call_within", _wrapped_call_within),
        _patch_attr(fastpath_settle, "forward_terminal", _wrapped_forward),
    ):
        yield requests_log, decisions_log


_CALLBACK_OWNERS: _CodeIdentityMap[str] = _CodeIdentityMap((
    (_nested_code(storage_gcp_authorize.typed_finalize_atomic, "txn"), "typed_finalize"),
    (_nested_code(storage_gcp_authorize.typed_finalize_atomic, "run", "tracked"), "typed_finalize"),
    (_nested_code(SpannerStore.typed_finalize_leased_result, "txn"), "leased_finalize"),
    (_nested_code(SpannerStore.typed_record_zero_reap_settle, "txn"), "zero_reap_settle"),
    (_nested_code(storage_gcp_authorize._finalize_reaped_reservation_atomic, "txn"), "reap_finalize"),
    (_nested_code(storage_gcp_authorize.settle_atomic, "txn"), "settle_atomic"),
    (_nested_code(SpannerStore.extend_reservation_expiry, "extend"), "extend_reservation_expiry"),
    (_nested_code(SpannerGenerations.add, "txn"), "generation_add"),
    (_nested_code(SpannerGenerations.record_prepaid, "txn"), "generation_record_prepaid"),
    (_nested_code(SpannerAnalyticsOutbox.enqueue, "txn"), "post_commit_analytics"),
    (_nested_code(SpannerGenerations._repair_durable_delivery, "txn"), "repair_delivery"),
    (_nested_code(SpannerSettleOutbox.enqueue, "insert_txn"), "outbox_enqueue"),
    (_nested_code(SpannerSettleOutbox.enqueue, "refresh_txn"), "outbox_enqueue"),
    (_nested_code(SpannerSettleOutbox._claim_one, "txn"), "outbox_claim"),
    (_nested_code(SpannerSettleOutbox.release_claim, "release_txn"), "outbox_release_claim"),
    (_nested_code(SpannerSettleOutbox.mark, "txn"), "outbox_mark"),
    (_nested_code(SpannerSettleOutbox.park, "txn"), "outbox_park"),
    (_nested_code(SpannerSettleOutbox.attach_auto_refill, "txn"), "outbox_attach_refill"),
    (_nested_code(SpannerSettleOutbox._claim_auto_refill_one, "txn"), "outbox_claim_refill"),
    (_nested_code(SpannerSettleOutbox.resolve_auto_refill, "txn"), "outbox_resolve_refill"),
))
_ENQUEUE_TXN_CODE: CodeType = _nested_code(storage_gcp_async_settle.enqueue, "transaction")
_ENQUEUE_CALLERS: _CodeIdentitySet = _CodeIdentitySet((
    inspect.unwrap(handler._handle).__code__,
    inspect.unwrap(handler.enqueue_outcome).__code__,
))
_HANDLE_CODE: CodeType = inspect.unwrap(handler.handle).__code__
_INNER_FINISH_CODE: CodeType = inspect.unwrap(handler._finish).__code__
_APPLY_FROZEN_CODE: CodeType = inspect.unwrap(settle_outbox_apply.apply_frozen_settle).__code__
_FROZEN_APPLY_CODE: CodeType = _nested_code(async_settle_fence.frozen_apply, "apply")
_RECONCILE_REAPED_CODE: CodeType = inspect.unwrap(fastpath_settle.reconcile_reaped).__code__
_APPLY_LEASED_CODE: CodeType = inspect.unwrap(settle_outbox_apply._apply_leased).__code__
_REAP_RESULT_CODE: CodeType = inspect.unwrap(storage_gcp_authorize.reap_expired_reservations_result).__code__
_ENQUEUE_OUTCOME_CODE: CodeType = inspect.unwrap(handler.enqueue_outcome).__code__
_INNER_HANDLE_CODE: CodeType = inspect.unwrap(handler._handle).__code__
_MEMORY_WRITE_ONCE_CODE: CodeType = inspect.unwrap(MemoryHandoff.write_once).__code__
_RETRY_TXN_CODE: CodeType = inspect.unwrap(storage_gcp_io.run_in_transaction_with_retry).__code__
_ROLLBACK_TXN_CODE: CodeType = _nested_code(storage_gcp_io._rollback_on_api_error, "rolled_back")
_FAKE_RUN_TXN_CODE: CodeType = inspect.unwrap(FakeSpannerDatabase.run_in_transaction).__code__
_FAKE_BATCH_ENTER_CODE: CodeType = inspect.unwrap(_FakeBatch.__enter__).__code__
_WORKER_EXTRA_ENTRY_POINTS: tuple[tuple[Any, str], ...] = (
    (SpannerStore, "reap_expired_reservations_result"),
    (SpannerStore, "reap_expired_reservations"),
    (MemoryHandoff, "write_once"),
    (MemoryHandoff, "_run"),
)
_WORKER_BASE_CODES: dict[tuple[Any, str], CodeType] = {
    (owner, attr): inspect.unwrap(getattr(owner, attr)).__code__
    for owner, attr in (*_WORKER_ENTRY_POINTS, *_WORKER_EXTRA_ENTRY_POINTS)
}
_ALL_WATCHED_FILES: frozenset[str] = _REQUEST_FINISH_FILES | _WORKER_FINISH_FILES


def _build_base_call_codes() -> _CodeIdentitySet:
    codes: _CodeIdentityMap[None] = _CodeIdentityMap()
    for owner in (
        handler,
        settle_outbox_apply,
        settle_outbox_drain,
        settle_outbox_worker,
        fastpath_settle,
        async_settle_memory,
        MemoryHandoff,
    ):
        for val in vars(owner).values():
            unwrapped = _unwrap_callable(val)
            code = getattr(unwrapped, "__code__", None)
            if isinstance(code, CodeType) and _resolved_filename(code.co_filename) in _ALL_WATCHED_FILES:
                _collect_nested_codes(code, codes)
    for fn in (
        SpannerStore.typed_finalize_gateway,
        SpannerStore.typed_finalize_leased_result,
        SpannerStore.typed_record_zero_reap_settle,
        SpannerStore.reap_expired_reservations_result,
        SpannerStore.reap_expired_reservations,
        storage_gcp_authorize.reap_expired_reservations_result,
        storage_gcp_authorize.reap_expired_reservations,
        storage_gcp_io.run_in_transaction_with_retry,
    ):
        code = getattr(_unwrap_callable(fn), "__code__", None)
        if isinstance(code, CodeType):
            _collect_nested_codes(code, codes)
    return _CodeIdentitySet(codes)


def _is_installed_prod_code(
    code: CodeType,
    resolved: str,
    *,
    storage_prefixes: tuple[str, ...],
    extra_owners: tuple[Any, ...] = (),
) -> bool:
    """Return True for import-time production code or an installed same-name replacement (including nested)."""
    if code in _BASE_CALL_CODES:
        return True
    owners = _PROD_FILE_OWNERS.get(resolved, ())
    if extra_owners:
        owners = (*owners, *extra_owners)
    for owner in owners:
        owner_dict = getattr(owner, "__dict__", None)
        if owner_dict is None:
            continue
        for attr_name, raw_val in owner_dict.items():
            if resolved == _STORAGE_GCP_FILE and not attr_name.startswith(storage_prefixes):
                continue
            if resolved == _AUTHORIZE_FILE and not attr_name.startswith(_AUTHORIZE_WORKER_PREFIXES):
                continue
            unwrapped = _unwrap_callable(raw_val)
            top_code = getattr(unwrapped, "__code__", None)
            if (
                isinstance(top_code, CodeType)
                and top_code.co_name == attr_name
                and _resolved_filename(top_code.co_filename) == resolved
            ):
                if top_code is code:
                    return True
                if top_code not in _BASE_CALL_CODES:
                    nested: _CodeIdentityMap[None] = _CodeIdentityMap()
                    _collect_nested_codes(top_code, nested)
                    if code in nested:
                        return True
    return False


_BASE_CALL_CODES: _CodeIdentitySet = _build_base_call_codes()
_CALL_SITE_MONITOR: _CallSiteMonitor = _CallSiteMonitor(
    watched_files=_ALL_WATCHED_FILES,
    watched_pairs=(
        (_resolved_filename(_RETRY_TXN_CODE.co_filename), _RETRY_TXN_CODE.co_name),
    ),
    watched_prefixes=(
        (_STORAGE_GCP_FILE, _STORAGE_GCP_WORKER_PREFIXES),
        (_AUTHORIZE_FILE, _AUTHORIZE_WORKER_PREFIXES),
    ),
    base_codes=_BASE_CALL_CODES,
)


@contextmanager
def _observe_money_bookings(
    *,
    target_store: Any,
    target_db: Any,
    commits: list[_ObservedCommit] | None = None,
) -> Iterator[list[_ObservedBooking]]:
    """Observe committed money transactions and writing-operation clocks on the target store."""
    from trusted_router import storage_gcp_generations

    bookings: list[_ObservedBooking] = []
    unknown_errors: list[AssertionError] = []
    lock = threading.Lock()
    orig_typed_finalize = storage_gcp_authorize.typed_finalize_atomic
    orig_settle_atomic = storage_gcp_authorize.settle_atomic
    orig_leased_finalize = SpannerStore.typed_finalize_leased_result
    orig_zero_reap_settle = SpannerStore.typed_record_zero_reap_settle
    orig_leased_shard_count = SpannerStore._leased_key_usage_shard_count
    orig_reap_finalize = storage_gcp_authorize._finalize_reaped_reservation_atomic
    orig_handle = handler.handle
    orig_apply_frozen = settle_outbox_apply.apply_frozen_settle
    orig_drain_apply_frozen = settle_outbox_drain.apply_frozen_settle
    orig_apply_typed = settle_outbox_apply._apply_typed
    orig_reconcile_reaped = fastpath_settle.reconcile_reaped
    orig_reap_result = storage_gcp_authorize.reap_expired_reservations_result
    orig_release_credit = storage_gcp_counter_dml.release_credit
    orig_mark = SpannerSettleOutbox.mark
    orig_mark_done_tx = storage_gcp_settle_outbox._mark_done_tx
    orig_outbox_iso_now = storage_gcp_settle_outbox._iso_now
    orig_claim_one = SpannerSettleOutbox._claim_one
    orig_release_claim = SpannerSettleOutbox.release_claim
    orig_park = SpannerSettleOutbox.park
    orig_attach_refill = SpannerSettleOutbox.attach_auto_refill
    orig_claim_refill = SpannerSettleOutbox._claim_auto_refill_one
    orig_resolve_refill = SpannerSettleOutbox.resolve_auto_refill
    orig_repair_delivery = SpannerGenerations._repair_durable_delivery
    orig_handler_enqueue = handler.enqueue
    orig_release_slot = SpannerUserProvidedModels.release_slot
    orig_release_slot_safely = settle_outbox_apply._release_user_model_slot_safely
    orig_rollback_on_api_error = storage_gcp_io._rollback_on_api_error
    orig_retry_txn = storage_gcp_io.run_in_transaction_with_retry
    observing_commits = target_db is not None and hasattr(target_db, "observe_commits")
    # Thread-local paired with _TLS_TOKENS so neither copied-context child threads
    # nor same-thread empty Context().run() calls can inherit active operation state.
    op_tls = threading.local()

    @contextmanager
    def _tls_attr(name: str, value: Any) -> Iterator[None]:
        tok = object()
        prev = getattr(op_tls, name, _MISSING)
        setattr(op_tls, name, (tok, value))
        cv_tok = _TLS_TOKENS.set(_TLS_TOKENS.get() | {tok})
        try:
            yield
        finally:
            _TLS_TOKENS.reset(cv_tok)
            if prev is _MISSING:
                delattr(op_tls, name)
            else:
                setattr(op_tls, name, prev)

    def _get_tls(name: str) -> Any:
        entry = getattr(op_tls, name, _MISSING)
        if entry is _MISSING:
            return None
        tok, value = entry
        return value if tok in _TLS_TOKENS.get() else None

    def _wrapped_outbox_iso_now() -> str:
        val = orig_outbox_iso_now()
        slot = _get_tls("zero_reap_iso")
        if slot is not None and slot[0] is None:
            slot[0] = val
        return val

    txn_rc_calls: weakref.WeakKeyDictionary[Any, list[_ReleaseCreditCall]] = weakref.WeakKeyDictionary()
    txn_mark_iso: weakref.WeakKeyDictionary[Any, tuple[str, str]] = weakref.WeakKeyDictionary()
    run_scopes: dict[object, _TxnRunScope] = {}

    @functools.wraps(orig_rollback_on_api_error)
    def _wrapped_rollback_on_api_error(func: Any) -> Any:
        rb = orig_rollback_on_api_error(func)
        rb_token = object()
        try:
            prev_tokens = _RETRY_RB_TOKENS.get(rb, frozenset())
        except TypeError:
            prev_tokens = frozenset()

        @functools.wraps(rb)
        def _tracked_rb(transaction: Any, *args: Any, **kwargs: Any) -> Any:
            raw_txn = _unwrap_callable(transaction)
            cur_run_id = _get_tls("run_id")
            activated_scope: _TxnRunScope | None = None
            refresh_zr_scope: tuple[_TxnRunScope, Callable[[], str]] | None = None
            set_owner = False
            if (
                target_db is not None
                and cur_run_id is not None
                and isinstance(raw_txn, _FakeTransaction)
                and raw_txn.db is target_db
                and raw_txn.run_id is cur_run_id
            ):
                with lock:
                    cur_scope = run_scopes.get(cur_run_id)
                    if (
                        cur_scope is not None
                        and cur_scope.zero_reap_iso_slot is not None
                        and rb_token in cur_scope.zero_reap_rb_tokens
                        and cur_scope.zero_reap_last_txn is not raw_txn
                    ):
                        # Discard an earlier attempt's lease-check clock on inner run_in_transaction retries.
                        is_inner_retry = cur_scope.zero_reap_last_txn is not None
                        cur_scope.zero_reap_iso_slot[0] = None
                        cur_scope.zero_reap_last_txn = raw_txn
                        if (
                            is_inner_retry
                            and isinstance(cur_scope.booking_call, _BookingCallState)
                            and cur_scope.booking_call.zero_reap_iso_fn is not None
                            and cur_scope.booking_call.zero_reap_iso_fn is not _wrapped_outbox_iso_now
                        ):
                            refresh_zr_scope = (cur_scope, cur_scope.booking_call.zero_reap_iso_fn)
                    if cur_scope is not None and rb_token in cur_scope.retry_tokens:
                        activated_scope = cur_scope
                        if cur_scope.pending_retry is not None:
                            r_info, p_ind, p_enq, p_sr = cur_scope.pending_retry
                            cur_scope.pending_retry = None
                            c_ind = _claim_object(p_ind, r_info)
                            c_enq = _claim_object(p_enq, r_info)
                            c_sr = _claim_object(p_sr, r_info)
                            cur_scope.claimed = (c_ind, c_enq, c_sr)
                            cur_scope.claimed_retry_info = r_info
                            cur_scope.independent = c_ind is not None
                            cur_scope.enqueue_active = c_enq is not None
                            cur_scope.admit_zero_reap = bool(c_enq is not None and c_enq.payload)
                        cur_scope.invoked_txn = raw_txn
                        cur_scope.rb_succeeded = False
                        if cur_scope.enqueue_active and cur_scope.pending_enqueue_owner is not None and raw_txn.owner is None:
                            raw_txn.owner = cur_scope.pending_enqueue_owner
                            set_owner = True
            if refresh_zr_scope is not None:
                refresh_zr_scope[0].zero_reap_attempt_iso = refresh_zr_scope[1]()
            try:
                result = rb(transaction, *args, **kwargs)
            except BaseException:
                if set_owner:
                    raw_txn.owner = None
                raise
            if activated_scope is not None:
                with lock:
                    if activated_scope.invoked_txn is raw_txn:
                        activated_scope.rb_succeeded = True
            return result

        _RETRY_RB_TOKENS[_tracked_rb] = prev_tokens | {rb_token}
        return _tracked_rb

    def _find_retry_invocation(caller_frame: FrameType | None) -> _RetryInvocation | None:
        if target_db is None:
            return None
        retry_codes = _prod_code_set(_RETRY_TXN_CODE, orig_retry_txn, storage_gcp_io.run_in_transaction_with_retry)
        frame = caller_frame
        seen_run = 0
        while frame is not None:
            code = frame.f_code
            if code is _FAKE_RUN_TXN_CODE and frame.f_locals.get("self") is target_db:
                seen_run += 1
                if seen_run > 1:
                    return None
            elif code is _FAKE_BATCH_ENTER_CODE and getattr(frame.f_locals.get("self"), "db", None) is target_db:
                return None
            elif seen_run == 1 and code is _ROLLBACK_TXN_CODE:
                return None
            elif seen_run >= 1 and code in retry_codes:
                if not _is_at_call_site(frame, "run_in_transaction", base_codes=_CodeIdentitySet((_RETRY_TXN_CODE,))):
                    return None
                retry_db = frame.f_locals.get("database")
                rolled_back = frame.f_locals.get("rolled_back_func")
                if (
                    (retry_db is target_db or _unwrap_callable(retry_db) is target_db)
                    and rolled_back is not None
                ):
                    attempt = frame.f_locals.get("attempt")
                    attempts = frame.f_locals.get("attempts")
                    retryable = frame.f_locals.get("retryable_errors")
                    retry_tag = frame.f_locals.get("transaction_tag")
                    if (
                        type(attempt) is int
                        and type(attempts) is int
                        and isinstance(retryable, tuple)
                        and all(isinstance(err_t, type) and issubclass(err_t, BaseException) for err_t in retryable)
                    ):
                        return (rolled_back, attempt, attempts, retryable, retry_tag if type(retry_tag) is str else None)
                return None
            frame = frame.f_back
        return None

    @contextmanager
    def _on_transaction_run(run_id: object, _fn: Any, _transaction_tag: str | None) -> Iterator[None]:
        is_batch = _fn is None and _transaction_tag is None
        in_nested_capture = (
            target_db is not None
            and hasattr(target_db, "capture_phase_depth")
            and target_db.capture_phase_depth() > 1
        )
        zr_iso_slot: list[str | None] | None = None
        if in_nested_capture:
            scope_obj = _TxnRunScope(
                independent=False,
                enqueue_active=False,
                explicit_actor=None,
                in_request_handler=False,
                booking_call=None,
                mark_iso=None,
                outbox_op_iso=None,
                claim_args=None,
                active_op=None,
                outbox_call=None,
                is_batch=is_batch,
                slot_release=None,
            )
        else:
            retry_info = None if (is_batch or _fn is None) else _find_retry_invocation(sys._getframe(1))
            p_ind = _INDEPENDENT_TXN.get()
            p_enq = _ENQUEUE_SCOPE.get()
            p_sr = _SLOT_RELEASE_SCOPE.get()
            apply_auth_entry = _get_tls("apply_frozen_auth")
            cur_booking = _get_tls("booking_call")
            zr_attempt_iso: str | None = None
            zr_rb_tokens: frozenset[object] = frozenset()
            if (
                isinstance(cur_booking, _BookingCallState)
                and cur_booking.owner == "zero_reap_settle"
                and cur_booking.zero_reap_call is not None
                and cur_booking.zero_reap_call.expected_lease_owner is not None
                and cur_booking.zero_reap_explicit_now is None
            ):
                zr_iso_slot = [None]
                zr_fn = retry_info[0] if retry_info is not None else _fn
                if zr_fn is not None:
                    try:
                        zr_rb_tokens = _RETRY_RB_TOKENS.get(zr_fn, frozenset())
                    except TypeError:
                        zr_rb_tokens = frozenset()
                iso_fn = cur_booking.zero_reap_iso_fn
                if iso_fn is not None and iso_fn is not _wrapped_outbox_iso_now:
                    zr_attempt_iso = iso_fn()
            if retry_info is not None and (p_ind is not None or p_enq is not None or p_sr is not None):
                try:
                    r_tokens = _RETRY_RB_TOKENS.get(retry_info[0], frozenset())
                except TypeError:
                    r_tokens = frozenset()
                rb_code = getattr(_unwrap_callable(retry_info[0]), "__code__", None)
                retry_tag = retry_info[4]
                pending_enq_owner = (
                    (retry_tag or "async_settle_enqueue")
                    if (rb_code is _ENQUEUE_TXN_CODE or retry_tag in _HANDLER_ENQUEUE_TAGS)
                    else None
                )
                is_explicit = _ACTOR_EXPLICIT.get()
                in_worker = _WORKER_ENTRY.get() is not None
                scope_obj = _TxnRunScope(
                    independent=False,
                    enqueue_active=False,
                    explicit_actor=_BOOKING_ACTOR.get() if (is_explicit or in_worker) else None,
                    in_request_handler=_REQUEST_HANDLER.get(),
                    booking_call=_get_tls("booking_call"),
                    mark_iso=_get_tls("mark_iso"),
                    outbox_op_iso=_get_tls("outbox_op_iso"),
                    claim_args=_get_tls("claim_args"),
                    active_op=_get_tls("active_op"),
                    outbox_call=_get_tls("outbox_call"),
                    is_batch=is_batch,
                    slot_release=None,
                    retry_deferred=True,
                    retry_tokens=r_tokens,
                    pending_retry=(retry_info, p_ind, p_enq, p_sr),
                    pending_enqueue_owner=pending_enq_owner,
                    actor_explicit=is_explicit,
                    zero_reap_iso_slot=zr_iso_slot,
                    zero_reap_attempt_iso=zr_attempt_iso,
                    zero_reap_rb_tokens=zr_rb_tokens,
                )
            else:
                ind_claim = _claim_object(p_ind, None)
                enq_claim = _claim_object(p_enq, None)
                sr_claim = _claim_object(p_sr, None)
                is_explicit = _ACTOR_EXPLICIT.get()
                in_worker = _WORKER_ENTRY.get() is not None
                scope_obj = _TxnRunScope(
                    independent=ind_claim is not None,
                    enqueue_active=enq_claim is not None,
                    admit_zero_reap=bool(enq_claim is not None and enq_claim.payload),
                    explicit_actor=_BOOKING_ACTOR.get() if (is_explicit or in_worker) else None,
                    in_request_handler=_REQUEST_HANDLER.get(),
                    booking_call=_get_tls("booking_call"),
                    mark_iso=_get_tls("mark_iso"),
                    outbox_op_iso=_get_tls("outbox_op_iso"),
                    claim_args=_get_tls("claim_args"),
                    active_op=_get_tls("active_op"),
                    outbox_call=_get_tls("outbox_call"),
                    is_batch=is_batch,
                    slot_release=sr_claim.payload if (sr_claim is not None and is_batch) else None,
                    slot_release_apply_auth_id=(
                        apply_auth_entry[0]
                        if (sr_claim is not None and is_batch and apply_auth_entry is not None)
                        else None
                    ),
                    claimed=(ind_claim, enq_claim, sr_claim),
                    actor_explicit=is_explicit,
                    zero_reap_iso_slot=zr_iso_slot,
                    zero_reap_attempt_iso=zr_attempt_iso,
                    zero_reap_rb_tokens=zr_rb_tokens,
                )
        with lock:
            run_scopes[run_id] = scope_obj
        exc_caught: BaseException | None = None
        try:
            with (
                _tls_attr("run_id", run_id),
                _tls_attr("booking_call", None),
                _tls_attr("mark_iso", None),
                _tls_attr("outbox_op_iso", None),
                _tls_attr("claim_args", None),
                _tls_attr("active_op", None),
                _tls_attr("outbox_call", None),
                _tls_attr("frozen_payout_input", None),
                _tls_attr("apply_frozen_auth", None),
                _tls_attr("slot_release_auth", None),
                _tls_attr("zero_reap_iso", zr_iso_slot),
                _INDEPENDENT_TXN.bind(None),
                _ENQUEUE_SCOPE.bind(None),
                _SLOT_RELEASE_SCOPE.bind(None),
            ):
                yield
        except BaseException as exc:
            exc_caught = exc
            raise
        finally:
            with lock:
                done_scope = run_scopes.pop(run_id, None)
            if done_scope is not None:
                c_ind, c_enq, c_sr = done_scope.claimed
                c_retry = done_scope.claimed_retry_info
                _release_claim_after_run(c_ind, c_retry, exc_caught)
                _release_claim_after_run(c_enq, c_retry, exc_caught)
                _release_claim_after_run(c_sr, c_retry, exc_caught)

    def _guard_apply(fn: Callable[..., Any], *, is_apply_frozen: bool = False) -> Callable[..., Any]:
        is_typed = fn is orig_apply_typed

        @functools.wraps(fn)
        def _wrapped(row: Any, *args: Any, **kwargs: Any) -> Any:
            actor = _BOOKING_ACTOR.get()
            if actor != "worker" and _is_claimed_row(row):
                reason = (
                    "claimed worker row executed under request actor"
                    if actor == "request"
                    else "claimed worker row executed outside worker context"
                )
                err = AssertionError(
                    f"{reason} "
                    f"(actor={actor!r}, "
                    f"lease_owner={getattr(row, 'lease_owner', None)!r}, "
                    f"leased_until={getattr(row, 'leased_until', None)!r}, "
                    f"authorization_id={getattr(row, 'authorization_id', None)!r})"
                )
                with lock:
                    unknown_errors.append(err)
                raise err
            cur_fpi = _get_tls("frozen_payout_input")
            row_aid = getattr(row, "authorization_id", None)
            fpi_ctx: Any = (
                _tls_attr("frozen_payout_input", _extract_frozen_payout_input(row))
                if (cur_fpi is None or cur_fpi.authorization_id != row_aid)
                else nullcontext()
            )
            typed_ctx: Any = (
                _tls_attr("apply_before", settle_outbox_apply.dt.datetime.now(dt.UTC))
                if is_typed
                else nullcontext()
            )
            apply_auth_ctx: Any = (
                _tls_attr("apply_frozen_auth", (row_aid, [False]) if (type(row_aid) is str and row_aid) else None)
                if is_apply_frozen
                else _tls_attr("apply_frozen_auth", None)
            )
            with fpi_ctx, typed_ctx, apply_auth_ctx:
                return fn(row, *args, **kwargs)

        return _wrapped

    def _wrap_worker_entry(owner: Any, attr: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            with _worker_entry_scope(owner, attr, fn):
                return fn(*args, **kwargs)

        return _wrapped

    def _wrap_housekeeping(owner: Any, attr: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            with _tls_attr("housekeeping_before", settle_outbox_drain.dt.datetime.now(dt.UTC)), _worker_entry_scope(owner, attr, fn):
                return fn(*args, **kwargs)

        return _wrapped

    def _wrap_reap_pass(owner: Any, attr: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            supplied = kwargs.get("now")
            pass_ctx: Any = nullcontext()
            if supplied is not None and _get_tls("reap_pass") is None:
                pass_ts = storage_gcp_authorize._reap_datetime(supplied)
                hk_before = _get_tls("housekeeping_before")
                hk_win = (hk_before, settle_outbox_drain.dt.datetime.now(dt.UTC)) if hk_before is not None else None
                pass_ctx = _tls_attr("reap_pass", (pass_ts, hk_win))
            with pass_ctx, _worker_entry_scope(owner, attr, fn):
                return fn(*args, **kwargs)

        return _wrapped

    guard_code = _nested_code(_guard_apply, "_wrapped")
    apply_internal_skips = _CodeIdentitySet((
        guard_code,
        _FROZEN_APPLY_CODE,
        _nested_code(_interleave_outbox_lookup, "_wrapped_apply"),
        _nested_code(_wrap_worker_entry, "_wrapped"),
        _nested_code(_wrap_housekeeping, "_wrapped"),
        _nested_code(_wrap_reap_pass, "_wrapped"),
    ))
    enqueue_internal_skips = _CodeIdentitySet((
        _nested_code(_interleave_outbox_lookup, "_wrapped_enqueue"),
    ))

    def _apply_frozen_codes() -> _CodeIdentitySet:
        return _prod_code_set(
            _APPLY_FROZEN_CODE,
            orig_apply_frozen,
            orig_drain_apply_frozen,
            settle_outbox_apply.apply_frozen_settle,
            settle_outbox_drain.apply_frozen_settle,
        )

    def _worker_bottom_codes(entry_call_name: str) -> _CodeIdentitySet:
        if entry_call_name in ("_finalize_reaped_reservation_atomic", "settle_atomic"):
            return _prod_code_set(_REAP_RESULT_CODE, orig_reap_result, storage_gcp_authorize.reap_expired_reservations_result)
        apply_codes = _apply_frozen_codes()
        if entry_call_name == "typed_finalize_leased_result":
            return apply_codes | _prod_code_set(_RECONCILE_REAPED_CODE, orig_reconcile_reaped, fastpath_settle.reconcile_reaped)
        return apply_codes

    def _is_attributed_call_path(
        caller_frame: FrameType | None,
        *,
        entry_codes: _CodeIdentitySet,
        required_bottom_codes: _CodeIdentitySet,
        allowed_files: frozenset[str],
        storage_prefixes: tuple[str, ...],
        allow_authorize_reap: bool,
        entry_call_name: str,
        expected_auth_id: Any = None,
        reject_claimed_in_apply: bool = False,
    ) -> bool:
        """Validate a request or worker call chain between identified entry and bottom endpoints.

        Intermediate helpers defined in the allowed production modules are
        accepted without pinning each helper name, while every intervening
        production frame's call site is checked whether or not an external
        frame is visible (catching frameless redirects such as functools.partial).
        """
        frame = caller_frame
        lower_names: tuple[str, ...] = (entry_call_name, *_CALL_ALIASES.get(entry_call_name, ()))
        saw_bottom = False
        seen_row_key: tuple[Any, Any] | None = None
        saw_auth_match = False
        extra_storage = (target_store,) if target_store is not None else ()

        def _check_row(obj: Any, *, reject_claimed: bool) -> bool:
            nonlocal seen_row_key
            if obj is None or not (hasattr(obj, "authorization_id") and hasattr(obj, "intent_kind")):
                return True
            if reject_claimed and _is_claimed_row(obj):
                return False
            row_aid = getattr(obj, "authorization_id", None)
            row_kind = getattr(obj, "intent_kind", None)
            if expected_auth_id is not None and row_aid != expected_auth_id:
                return False
            if seen_row_key is None:
                seen_row_key = (row_aid, row_kind)
            elif (row_aid, row_kind) != seen_row_key:
                return False
            return True

        while frame is not None:
            code = frame.f_code
            if code in apply_internal_skips:
                frame = frame.f_back
                continue
            resolved = _resolved_filename(code.co_filename)
            in_allowed_module = resolved is not None and (
                resolved in allowed_files
                or (resolved == _STORAGE_GCP_FILE and code.co_name.startswith(storage_prefixes))
                or (allow_authorize_reap and resolved == _AUTHORIZE_FILE and code.co_name.startswith(_AUTHORIZE_WORKER_PREFIXES))
            )
            is_prod_frame = in_allowed_module and resolved is not None and _is_installed_prod_code(
                code,
                resolved,
                storage_prefixes=storage_prefixes,
                extra_owners=extra_storage if resolved == _STORAGE_GCP_FILE else (),
            )
            if not is_prod_frame:
                if not in_allowed_module and resolved is not None and (
                    resolved.startswith(_PROD_PACKAGE_PREFIX)
                    or resolved == _FAKE_SPANNER_FILE
                    or resolved == _CHECKER_FILE
                ):
                    return False
                frame = frame.f_back
                continue
            if not _is_at_any_call_site(frame, lower_names, base_codes=_BASE_CALL_CODES):
                return False
            if code in required_bottom_codes:
                saw_bottom = True
            if resolved == _APPLY_FILE:
                if not _check_row(frame.f_locals.get("row"), reject_claimed=reject_claimed_in_apply):
                    return False
            elif resolved == _HANDLER_FILE:
                if not _check_row(frame.f_locals.get("row"), reject_claimed=False):
                    return False
                if not _check_row(frame.f_locals.get("existing"), reject_claimed=False):
                    return False
                if code.co_name == "_handle" and expected_auth_id is not None:
                    claims = frame.f_locals.get("claims")
                    if claims is not None and getattr(claims, "authorization_id", None) != expected_auth_id:
                        return False
            elif resolved == _FASTPATH_SETTLE_FILE:
                if code.co_name == "reconcile_reaped" and expected_auth_id is not None:
                    if frame.f_locals.get("authorization_id") != expected_auth_id:
                        return False
                    saw_auth_match = True
            elif resolved in (_DRAIN_FILE, _WORKER_FILE, _MEMORY_HANDOFF_FILE):
                if not _check_row(frame.f_locals.get("row"), reject_claimed=False):
                    return False
                if not _check_row(frame.f_locals.get("existing"), reject_claimed=False):
                    return False
                if resolved == _MEMORY_HANDOFF_FILE:
                    entry_obj = frame.f_locals.get("entry")
                    if entry_obj is not None and not _check_row(getattr(entry_obj, "row", None), reject_claimed=False):
                        return False
            if code in entry_codes:
                return saw_bottom and (expected_auth_id is None or seen_row_key is not None or saw_auth_match)
            lower_names = (code.co_name, *_CALL_ALIASES.get(code.co_name, ()))
            frame = frame.f_back
        return False

    def _worker_entry_codes(worker_entry: tuple[Any, str, Any]) -> _CodeIdentitySet:
        entry_owner, entry_attr, entry_orig = worker_entry
        base = _WORKER_BASE_CODES.get((entry_owner, entry_attr))
        if base is None:
            return _EMPTY_CODE_SET
        return _prod_code_set(base, entry_orig, getattr(entry_owner, entry_attr, None))

    def _resolve_call_actor(
        caller_frame: FrameType | None,
        *,
        entry_call_name: str,
        allow_direct_request: bool,
        expected_auth_id: Any = None,
    ) -> str | None:
        if _ACTOR_EXPLICIT.get():
            return _BOOKING_ACTOR.get()
        worker_entry = _WORKER_ENTRY.get()
        if worker_entry is not None:
            if _is_attributed_call_path(
                caller_frame,
                entry_codes=_worker_entry_codes(worker_entry),
                required_bottom_codes=_worker_bottom_codes(entry_call_name),
                allowed_files=_WORKER_FINISH_FILES,
                storage_prefixes=_STORAGE_GCP_WORKER_PREFIXES,
                allow_authorize_reap=True,
                entry_call_name=entry_call_name,
                expected_auth_id=expected_auth_id,
                reject_claimed_in_apply=False,
            ):
                return "worker"
            return None
        if allow_direct_request and _REQUEST_HANDLER.get():
            if _is_attributed_call_path(
                caller_frame,
                entry_codes=_prod_code_set(_HANDLE_CODE, orig_handle, handler.handle),
                required_bottom_codes=_apply_frozen_codes(),
                allowed_files=_REQUEST_FINISH_FILES,
                storage_prefixes=_STORAGE_GCP_FINALIZE_PREFIXES,
                allow_authorize_reap=False,
                entry_call_name=entry_call_name,
                expected_auth_id=expected_auth_id,
                reject_claimed_in_apply=True,
            ):
                return "request"
        return None

    def _extract_settle_outcome(owner: str, database: Any, result: Any) -> Any:
        outcome = result.get("outcome") if isinstance(result, dict) else None
        if observing_commits and database is target_db and not (
            isinstance(result, dict) and type(outcome) is str and outcome in _VALID_SETTLE_OUTCOMES
        ):
            err = AssertionError(f"{owner} returned malformed outcome {result!r}")
            with lock:
                unknown_errors.append(err)
            raise err
        return outcome

    def _reconcile_booking_return(
        call_state: _BookingCallState,
        *,
        reported_settled: bool,
        authorization_id: str | None,
        reservation_id: str | None,
        outcome_desc: Any,
    ) -> None:
        if not observing_commits or call_state.database is not target_db:
            return
        with lock:
            committed = tuple(call_state.committed_transitions)
        err: AssertionError | None = None
        if reported_settled:
            if not committed:
                err = AssertionError(
                    f"{call_state.owner} reported settled without committed settlement transition "
                    f"(authorization_id={authorization_id!r}, reservation_id={reservation_id!r})"
                )
            elif (authorization_id is not None or reservation_id is not None) and not any(
                (authorization_id is None or t.authorization_id in (None, authorization_id))
                and (reservation_id is None or t.reservation_id in (None, reservation_id))
                and (
                    (authorization_id is not None and t.authorization_id == authorization_id)
                    or (reservation_id is not None and t.reservation_id == reservation_id)
                )
                for t in committed
            ):
                err = AssertionError(
                    f"{call_state.owner} reported settled for unexpected identity "
                    f"(authorization_id={authorization_id!r}, reservation_id={reservation_id!r}, "
                    f"committed={committed!r})"
                )
        elif committed:
            err = AssertionError(
                f"{call_state.owner} committed settlement transition but reported {outcome_desc!r} "
                f"(committed={committed!r})"
            )
        if err is not None:
            with lock:
                unknown_errors.append(err)
            raise err

    @functools.wraps(orig_typed_finalize)
    def _wrapped_typed_finalize(*args: Any, **kwargs: Any) -> dict[str, Any]:
        database = args[0] if args else kwargs.get("database")
        tx_now = kwargs.get("now")
        tx_auth_id = kwargs.get("authorization_id")
        tx_res_id = kwargs.get("reservation_id")
        apply_before = _get_tls("apply_before")
        apply_win = (
            (apply_before, settle_outbox_apply.dt.datetime.now(dt.UTC))
            if apply_before is not None
            else None
        )
        store_gen_enabled = (
            bool(getattr(target_store, "_generation_records_enabled", False))
            if target_store is not None
            else False
        )
        tx_expect_gen = bool(
            kwargs.get("success")
            and kwargs.get("generation") is not None
            and (bool(kwargs.get("persist_generation_record", False)) or store_gen_enabled)
        )
        active_fpi = _get_tls("frozen_payout_input")
        matched_fpi = active_fpi if (isinstance(active_fpi, _FrozenPayoutInput) and active_fpi.authorization_id == tx_auth_id) else None
        tx_success = kwargs.get("success")
        tx_actual = kwargs.get("actual_micro")
        tx_payout_call = _TypedPayoutCall(
            authorization_id=tx_auth_id,
            success=tx_success if type(tx_success) is bool else None,
            actual_micro=tx_actual if type(tx_actual) is int else None,
            user_model=_pack_payout_obj(kwargs.get("user_model_payout"), "model_id"),
            app_markup=_pack_payout_obj(kwargs.get("app_markup_payout"), "app_id"),
            custom_model_markup=_pack_payout_obj(kwargs.get("custom_model_markup_payout"), "model_id"),
        )
        call_state = _BookingCallState(
            owner="typed_finalize",
            finalizer="typed",
            database=database,
            actor=_resolve_call_actor(
                sys._getframe(1), entry_call_name="typed_finalize_atomic", allow_direct_request=True, expected_auth_id=tx_auth_id,
            ),
            authorization_id=tx_auth_id,
            reservation_id=tx_res_id,
            utc_before=storage_gcp_authorize.utcnow(),
            expect_generation_at_commit=tx_expect_gen,
            frozen_payout_input=matched_fpi,
            payout_call=tx_payout_call,
        )
        with (
            _tls_attr("booking_call", call_state),
            _tls_attr("active_op", ("typed", tx_now, apply_win, None, None)),
        ):
            result = orig_typed_finalize(*args, **kwargs)
        outcome = _extract_settle_outcome("typed_finalize", database, result)
        _reconcile_booking_return(
            call_state,
            reported_settled=outcome == storage_gcp_authorize.SettleOutcome.SETTLED,
            authorization_id=tx_auth_id,
            reservation_id=tx_res_id,
            outcome_desc=outcome,
        )
        return result

    def _wrapped_settle_atomic(*args: Any, **kwargs: Any) -> dict[str, Any]:
        database = args[0] if args else kwargs.get("database")
        tx_res_id = kwargs.get("reservation_id")
        utc_before = storage_gcp_authorize.utcnow()
        call_state = _BookingCallState(
            owner="settle_atomic",
            finalizer="settle",
            database=database,
            actor=_resolve_call_actor(sys._getframe(1), entry_call_name="settle_atomic", allow_direct_request=False),
            authorization_id=None,
            reservation_id=tx_res_id,
            utc_before=utc_before,
        )
        with (
            _tls_attr("booking_call", call_state),
            _tls_attr("active_op", ("settle", None, None, utc_before, storage_gcp_authorize.utcnow)),
        ):
            result = orig_settle_atomic(*args, **kwargs)
        outcome = _extract_settle_outcome("settle_atomic", database, result)
        _reconcile_booking_return(
            call_state,
            reported_settled=outcome == storage_gcp_authorize.SettleOutcome.SETTLED,
            authorization_id=None,
            reservation_id=tx_res_id,
            outcome_desc=outcome,
        )
        return result

    def _wrapped_leased_shard_count(self: Any, key_hash: str) -> int:
        count = orig_leased_shard_count(self, key_hash)
        slot = _get_tls("shard_counts")
        if slot is not None and slot[0] is self:
            slot[1].append((key_hash, int(count)))
        return count

    @functools.wraps(orig_leased_finalize)
    def _wrapped_leased_finalize(self: Any, *args: Any, **kwargs: Any) -> Any:
        tx_auth_id = args[0] if args else kwargs.get("authorization_id")
        tx_key_usage = int(kwargs.get("actual_microdollars", 0)) if bool(kwargs.get("success", False)) else 0
        captured: list[tuple[str, int]] = []
        leased_before = storage_gcp.dt.datetime.now(dt.UTC)
        matches_store = (
            (target_store is not None and self is target_store)
            or (target_db is not None and getattr(self, "_database", None) is target_db)
        )
        caller_code = sys._getframe(1).f_code
        # Nothing else starts these rows' retention: the reaper's reconcile has
        # no intent, and neither has a terminal the handler applied unqueued.
        starts_retention = caller_code is _unwrap_callable(fastpath_settle.reconcile_reaped).__code__ or (
            caller_code is _APPLY_LEASED_CODE
            and not any(aid == tx_auth_id for aid, _kind in getattr(self._database, "settle_outbox", {}))
        )
        is_zero_reap = bool(kwargs.get("zero_reap", False))
        call_state = _BookingCallState(
            owner="leased_finalize",
            finalizer="leased",
            database=target_db if matches_store else getattr(self, "_database", None),
            actor=_resolve_call_actor(
                sys._getframe(1), entry_call_name="typed_finalize_leased_result", allow_direct_request=True, expected_auth_id=tx_auth_id,
            ),
            authorization_id=tx_auth_id,
            reservation_id=None,
            utc_before=storage_gcp_authorize.utcnow(),
            key_usage=tx_key_usage,
            expect_generation_at_commit=bool(
                (
                    (kwargs.get("success") and (kwargs.get("generation") is not None or kwargs.get("outcome") == "reaped_snapshot"))
                    or (is_zero_reap and kwargs.get("generation") is not None)
                )
                and getattr(self, "_generation_records_enabled", False)
            ),
            shard_counts=captured,
            leased_starts_retention=bool(
                starts_retention and kwargs.get("start_retention", False) and kwargs.get("mark_intent") is None
            ),
            leased_zero_reap=is_zero_reap,
            leased_zero_reap_has_gen=bool(is_zero_reap and kwargs.get("generation") is not None),
        )
        with (
            _tls_attr("shard_counts", (self, captured)),
            _tls_attr("booking_call", call_state),
            _tls_attr("active_op", ("leased", None, None, leased_before, lambda: storage_gcp.dt.datetime.now(dt.UTC))),
        ):
            result = orig_leased_finalize(self, *args, **kwargs)
        auth_obj: storage_models.GatewayAuthorization | None = None
        reported_settled = False
        if result is not None:
            if matches_store:
                leased_err: AssertionError | None = None
                if type(result) is not tuple or len(result) != 2:
                    leased_err = AssertionError(
                        (tx_auth_id, "malformed leased finalize return", type(result).__name__, result),
                    )
                else:
                    fin_res, cand_auth = result
                    if not isinstance(fin_res, storage_models.TypedFinalizeResult) or fin_res.finalized is not True:
                        leased_err = AssertionError((tx_auth_id, "malformed leased finalize result", fin_res))
                    elif not isinstance(cand_auth, storage_models.GatewayAuthorization):
                        leased_err = AssertionError(
                            (tx_auth_id, "leased finalize returned missing or invalid authorization", cand_auth),
                        )
                    else:
                        auth_obj = cand_auth
                        reported_settled = True
                        if captured:
                            if len(captured) != 1:
                                leased_err = AssertionError((tx_auth_id, "unexpected multiple shard-count reads", captured))
                            elif captured[0][0] != auth_obj.key_hash:
                                leased_err = AssertionError((tx_auth_id, captured[0], auth_obj.key_hash))
                        if leased_err is None and tx_auth_id is not None and auth_obj.id != tx_auth_id:
                            leased_err = AssertionError((tx_auth_id, "returned authorization id mismatch", auth_obj.id))
                if leased_err is not None:
                    with lock:
                        unknown_errors.append(leased_err)
                    raise leased_err
            elif isinstance(result, tuple) and len(result) == 2:
                auth_obj = result[1] if isinstance(result[1], storage_models.GatewayAuthorization) else None
                reported_settled = getattr(result[0], "finalized", False) is True
        _reconcile_booking_return(
            call_state,
            reported_settled=reported_settled,
            authorization_id=tx_auth_id,
            reservation_id=getattr(auth_obj, "credit_reservation_id", None),
            outcome_desc=result,
        )
        return result

    @functools.wraps(orig_zero_reap_settle)
    def _wrapped_zero_reap_settle(self: Any, *args: Any, **kwargs: Any) -> Any:
        tx_auth_id = args[0] if args else kwargs.get("authorization_id")
        tx_now = kwargs.get("now")
        mark_intent = kwargs.get("mark_intent")
        explicit_now = (
            (tx_now if tx_now.tzinfo is not None else tx_now.replace(tzinfo=dt.UTC))
            if isinstance(tx_now, dt.datetime)
            else None
        )
        iso_now_fn = storage_gcp_settle_outbox._iso_now
        persist_generation = bool(getattr(self, "_generation_records_enabled", False))
        act_ob = getattr(self, "_operational_analytics_outbox", None)
        has_activity = act_ob is not None and callable(getattr(act_ob, "activity_insert_statement", None))
        gen_store = getattr(self, "generation_store", None)
        bench_ob = getattr(gen_store, "analytics_outbox", None) if gen_store is not None else None
        has_benchmark = bench_ob is not None and callable(getattr(bench_ob, "enqueue_statement", None))
        zr_args = _ZeroReapCallArgs(
            mark_intent=mark_intent,
            intent_payload_hash=kwargs.get("intent_payload_hash"),
            expected_lease_owner=kwargs.get("expected_lease_owner"),
            expected_intent_inputs=kwargs.get("expected_intent_inputs"),
            lease_check_now=explicit_now,
            persist_generation=persist_generation,
            has_activity_outbox=has_activity,
            has_benchmark_outbox=has_benchmark,
        )
        zr_before = storage_gcp.dt.datetime.now(dt.UTC)
        matches_store = (
            (target_store is not None and self is target_store)
            or (target_db is not None and getattr(self, "_database", None) is target_db)
        )
        call_state = _BookingCallState(
            owner="zero_reap_settle",
            finalizer="zero_reap_settle",
            database=target_db if matches_store else getattr(self, "_database", None),
            actor=_resolve_call_actor(
                sys._getframe(1),
                entry_call_name="typed_record_zero_reap_settle",
                allow_direct_request=True,
                expected_auth_id=tx_auth_id,
            ),
            authorization_id=tx_auth_id,
            reservation_id=None,
            utc_before=storage_gcp_authorize.utcnow(),
            zero_reap_call=zr_args,
            zero_reap_explicit_now=explicit_now,
            zero_reap_iso_fn=iso_now_fn,
        )
        with (
            _tls_attr("booking_call", call_state),
            _tls_attr("active_op", ("zero_reap_settle", tx_now, None, zr_before, lambda: storage_gcp.dt.datetime.now(dt.UTC))),
        ):
            result = orig_zero_reap_settle(self, *args, **kwargs)
        if observing_commits and matches_store:
            with lock:
                committed = tuple(call_state.committed_zero_reap)
            zr_err: AssertionError | None = None
            if result is None:
                if committed:
                    zr_err = AssertionError(
                        f"zero_reap_settle committed writes but returned None (authorization_id={tx_auth_id!r}, committed={committed!r})"
                    )
            else:
                if type(result) is not tuple or len(result) != 2:
                    zr_err = AssertionError((tx_auth_id, "malformed zero_reap_settle return", type(result).__name__, result))
                else:
                    fin_res, cand_auth = result
                    if not isinstance(fin_res, storage_models.TypedFinalizeResult) or fin_res.finalized is not True:
                        zr_err = AssertionError((tx_auth_id, "malformed zero_reap_settle result", fin_res))
                    elif not isinstance(cand_auth, storage_models.GatewayAuthorization):
                        zr_err = AssertionError((tx_auth_id, "zero_reap_settle returned missing or invalid authorization", cand_auth))
                    elif tx_auth_id is not None and cand_auth.id != tx_auth_id:
                        zr_err = AssertionError((tx_auth_id, "zero_reap_settle authorization id mismatch", cand_auth.id))
                    elif len(committed) != 1 or committed[0][0] != tx_auth_id:
                        zr_err = AssertionError(
                            f"zero_reap_settle reported recorded without matching commit (authorization_id={tx_auth_id!r}, committed={committed!r})"
                        )
                    else:
                        _rec_aid, marked_done, live_intent, check_now = committed[0]
                        call_args = (
                            replace(zr_args, lease_check_now=check_now)
                            if zr_args.expected_lease_owner is not None
                            else zr_args
                        )
                        try:
                            should_mark_done = _zero_reap_expected_mark_done(
                                call_args, live_intent, ctx=(tx_auth_id, "zero_reap_settle"),
                            )
                        except AssertionError as exc:
                            zr_err = exc
                        else:
                            if marked_done != should_mark_done:
                                zr_err = AssertionError((
                                    tx_auth_id,
                                    "zero_reap_settle skipped marking eligible settle intent done"
                                    if should_mark_done
                                    else "zero_reap_settle marked ineligible settle intent done",
                                    should_mark_done,
                                    marked_done,
                                ))
                            else:
                                expected_marked: bool | None = should_mark_done if mark_intent == "settle" else None
                                if not _strict_same(fin_res.outbox_marked, expected_marked):
                                    zr_err = AssertionError((
                                        tx_auth_id, "zero_reap_settle outbox_marked mismatch",
                                        expected_marked, fin_res.outbox_marked,
                                    ))
            if zr_err is not None:
                with lock:
                    unknown_errors.append(zr_err)
                raise zr_err
        return result

    def _wrapped_reap_finalize(*args: Any, **kwargs: Any) -> Any:
        database = args[0] if args else kwargs.get("database")
        tx_res_id = kwargs.get("reservation_id")
        reap_now = kwargs.get("reap_now")
        reap_ts = storage_gcp_authorize._reap_datetime(reap_now)
        pass_info = _get_tls("reap_pass")
        pass_ts = pass_info[0] if pass_info is not None else None
        pass_win = pass_info[1] if pass_info is not None else None
        call_state = _BookingCallState(
            owner="reap_finalize",
            finalizer="reap",
            database=database,
            actor=_resolve_call_actor(
                sys._getframe(1), entry_call_name="_finalize_reaped_reservation_atomic", allow_direct_request=False,
            ),
            authorization_id=None,
            reservation_id=tx_res_id,
            utc_before=storage_gcp_authorize.utcnow(),
            reap_timestamp=reap_ts,
            reap_pass_timestamp=pass_ts,
            reap_clock_window=pass_win,
        )
        with (
            _tls_attr("booking_call", call_state),
            _tls_attr("active_op", ("reap", reap_ts, pass_win, None, None)),
        ):
            result = orig_reap_finalize(*args, **kwargs)
        outcome = getattr(result, "outcome", None)
        if observing_commits and database is target_db and not (
            type(outcome) is str and outcome in _VALID_SETTLE_OUTCOMES
        ):
            err = AssertionError(f"reap_finalize returned malformed outcome {result!r}")
            with lock:
                unknown_errors.append(err)
            raise err
        _reconcile_booking_return(
            call_state,
            reported_settled=outcome == storage_gcp_authorize.SettleOutcome.SETTLED,
            authorization_id=None,
            reservation_id=tx_res_id,
            outcome_desc=outcome,
        )
        return result

    def _wrapped_release_credit(transaction: Any, *args: Any, **kwargs: Any) -> int:
        is_target = getattr(transaction, "db", None) is target_db
        pending = getattr(transaction, "pending_writes", None) if is_target else None
        before_len = len(pending) if isinstance(pending, list) else -1
        rc_before = storage_gcp_counter_dml.datetime.now(dt.UTC)
        count = 0
        returned = False
        try:
            count = int(orig_release_credit(transaction, *args, **kwargs))
            returned = True
            return count
        finally:
            rc_after = storage_gcp_counter_dml.datetime.now(dt.UTC)
            if is_target and isinstance(pending, list) and before_len >= 0:
                ws_id = str(args[1] if len(args) > 1 else kwargs["workspace_id"])
                shard = int(kwargs.get("shard", storage_gcp_counter_dml.UNSHARDED))
                wrote_credit = any(
                    op[0] == "update_typed" and op[1] == CREDIT_BALANCE_TABLE
                    for op in pending[before_len:]
                )
                if returned and count == 1:
                    assert wrote_credit, ("release_credit returned 1 without staging credit write", ws_id, shard)
                elif returned and count == 0:
                    assert not wrote_credit, ("release_credit returned 0 after staging credit write", ws_id, shard)
                if wrote_credit:
                    rc_call = _ReleaseCreditCall(
                        workspace_id=ws_id,
                        shard=shard,
                        hold=int(args[2] if len(args) > 2 else kwargs["hold"]),
                        actual=int(args[3] if len(args) > 3 else kwargs["actual"]),
                        window=(rc_before, rc_after),
                    )
                    with lock:
                        txn_rc_calls.setdefault(transaction, []).append(rc_call)

    def _reconcile_outbox_return(
        self_obj: Any,
        tracker: _OutboxCallTracker,
        res: Any,
        *,
        expected_statuses: tuple[str, ...] | None = None,
        allow_noop_true: bool = False,
    ) -> None:
        if not observing_commits or getattr(self_obj, "_database", None) is not target_db:
            return
        with lock:
            updates = tracker.committed_updates
            statuses = tuple(tracker.committed_statuses)
        if tracker.status_field is not None:
            if updates == 0:
                bad = res is not None
            else:
                bad = (
                    type(res) is not str
                    or len(statuses) != 1
                    or res != statuses[0]
                    or (expected_statuses is not None and res not in expected_statuses)
                )
        else:
            did_write = updates > 0
            bad = (
                type(res) is not bool
                or (res and not did_write and not allow_noop_true)
                or (not res and did_write)
            )
        if bad:
            err = AssertionError(
                f"{tracker.owner} return disagreed with committed outbox write "
                f"(returned={res!r}, committed_updates={updates}, committed_statuses={statuses!r})"
            )
            with lock:
                unknown_errors.append(err)
            raise err

    def _wrapped_mark(self: Any, *args: Any, **kwargs: Any) -> Any:
        done_flag = bool(kwargs.get("done", False))
        guard_zr = bool(kwargs.get("guard_zero_reap", False))
        park_seconds = kwargs.get("park_seconds")
        mark_aid = args[0] if args else kwargs.get("authorization_id")
        mark_kind = args[1] if len(args) > 1 else kwargs.get("intent_kind")
        target_key = (str(mark_aid), str(mark_kind)) if (mark_aid is not None and mark_kind is not None) else None
        mark_call = _OutboxMarkCall(
            done=done_flag,
            guard_zero_reap=guard_zr,
            expected_intent_inputs=kwargs.get("expected_intent_inputs"),
            force_dead=bool(kwargs.get("force_dead", False)),
            max_attempts=int(kwargs.get("max_attempts", 8)),
            error=kwargs.get("error"),
            lease_owner=kwargs.get("lease_owner"),
            target_key=target_key,
            park_seconds=None if park_seconds is None else int(park_seconds),
        )
        tracker = _OutboxCallTracker("outbox_mark", status_field="status", mark_call=mark_call)
        with _tls_attr("mark_iso", storage_gcp_settle_outbox._iso_now()), _tls_attr("outbox_call", tracker):
            res = orig_mark(self, *args, **kwargs)
        if done_flag:
            want: tuple[str, ...] = ("done",)
        elif park_seconds is not None:
            want = ("done", "pending") if guard_zr else ("pending",)
        elif guard_zr:
            want = ("done", "pending", "dead")
        else:
            want = ("pending", "dead")
        _reconcile_outbox_return(self, tracker, res, expected_statuses=want)
        return res

    def _wrapped_claim_one(self: Any, row: Any, *, owner: str, lease_until: str) -> Any:
        tracker = _OutboxCallTracker("outbox_claim")
        with (
            _tls_attr("outbox_op_iso", ("outbox_claim", storage_gcp_settle_outbox._iso_now())),
            _tls_attr("claim_args", (str(row.authorization_id), str(row.intent_kind), owner, lease_until)),
            _tls_attr("outbox_call", tracker),
        ):
            res = orig_claim_one(self, row, owner=owner, lease_until=lease_until)
        _reconcile_outbox_return(self, tracker, res)
        return res

    def _wrap_outbox_iso(owner_name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        allow_noop_true = owner_name == "outbox_attach_refill"
        status_field = "auto_refill_status" if owner_name == "outbox_resolve_refill" else None

        @functools.wraps(fn)
        def _wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
            tracker = _OutboxCallTracker(owner_name, status_field=status_field)
            with (
                _tls_attr("outbox_op_iso", (owner_name, storage_gcp_settle_outbox._iso_now())),
                _tls_attr("outbox_call", tracker),
            ):
                res = fn(self, *args, **kwargs)
            want = (
                (("done",) if kwargs.get("done", False) is True else ("pending", "dead"))
                if status_field is not None
                else None
            )
            _reconcile_outbox_return(self, tracker, res, expected_statuses=want, allow_noop_true=allow_noop_true)
            return res

        return _wrapped

    def _wrapped_mark_done_tx(transaction: Any, *args: Any, **kwargs: Any) -> Any:
        is_target = getattr(transaction, "db", None) is target_db
        if is_target:
            pending = getattr(transaction, "pending_writes", None)
            before_len = len(pending) if isinstance(pending, list) else -1
            iso_before = storage_gcp_settle_outbox._iso_now()
            res: Any = False
            returned = False
            try:
                res = orig_mark_done_tx(transaction, *args, **kwargs)
                returned = True
                return res
            finally:
                iso_after = storage_gcp_settle_outbox._iso_now()
                if isinstance(pending, list) and before_len >= 0:
                    wrote_done = any(
                        op[0] == "update_settle_outbox" and op[2].get("status") == "done"
                        for op in pending[before_len:]
                    )
                    if returned and (type(res) is not bool or res != wrote_done):
                        err = AssertionError(
                            "_mark_done_tx return disagreed with staged done write "
                            f"(returned={res!r}, wrote_done={wrote_done!r})"
                        )
                        with lock:
                            unknown_errors.append(err)
                        raise err
                    if wrote_done:
                        with lock:
                            txn_mark_iso[transaction] = (iso_before, iso_after)
        return orig_mark_done_tx(transaction, *args, **kwargs)

    def _wrapped_repair_delivery(self: Any, *args: Any, **kwargs: Any) -> Any:
        rep_before = storage_gcp_generations.dt.datetime.now(dt.UTC)
        with _tls_attr("active_op", ("repair", None, None, rep_before, lambda: storage_gcp_generations.dt.datetime.now(dt.UTC))):
            return orig_repair_delivery(self, *args, **kwargs)

    @functools.wraps(orig_handler_enqueue)
    def _wrapped_handler_enqueue(*args: Any, **kwargs: Any) -> Any:
        enq_codes = (
            _ENQUEUE_CALLERS
            | _prod_code_set(_INNER_HANDLE_CODE, handler._handle)
            | _prod_code_set(_ENQUEUE_OUTCOME_CODE, handler.enqueue_outcome)
        )
        caller = _find_direct_caller(
            sys._getframe(1),
            allowed_codes=enq_codes,
            call_name="enqueue",
            base_codes=_ENQUEUE_CALLERS,
            allowed_internal_skips=enqueue_internal_skips,
        )
        allowed_enqueue = False
        if caller is not None:
            in_worker_ctx = (_ACTOR_EXPLICIT.get() and _BOOKING_ACTOR.get() == "worker") or _WORKER_ENTRY.get() is not None
            if caller.f_code.co_name == "enqueue_outcome" and in_worker_ctx:
                allowed_enqueue = _find_direct_caller(
                    caller.f_back,
                    allowed_codes=_prod_code_set(_MEMORY_WRITE_ONCE_CODE, MemoryHandoff.write_once),
                    call_name="enqueue_outcome",
                    base_codes=_CodeIdentitySet((_MEMORY_WRITE_ONCE_CODE,)),
                ) is not None
            elif _REQUEST_HANDLER.get():
                allowed_enqueue = True
        admit_zr = bool(storage_gcp_async_settle._ADMIT_ZERO_REAP_SETTLE.get())
        claim = _ScopedClaim(payload=admit_zr) if allowed_enqueue else None
        with _ENQUEUE_SCOPE.bind(claim):
            return orig_handler_enqueue(*args, **kwargs)

    @functools.wraps(orig_release_slot_safely)
    def _wrapped_release_slot_safely(auth: Any) -> None:
        auth_id = getattr(auth, "id", None)
        model_id = getattr(auth, "user_provided_model_id", None)
        bound: tuple[str, str, list[bool]] | None = None
        is_explicit_worker = _ACTOR_EXPLICIT.get() and _BOOKING_ACTOR.get() == "worker"
        worker_entry = _WORKER_ENTRY.get()
        if (
            (is_explicit_worker or worker_entry is not None)
            and type(auth_id) is str
            and auth_id
            and type(model_id) is str
            and model_id.strip()
        ):
            apply_entry = _get_tls("apply_frozen_auth")
            if apply_entry is not None and not apply_entry[1][0] and apply_entry[0] == auth_id:
                caller = _find_direct_caller(
                    sys._getframe(1),
                    allowed_codes=_apply_frozen_codes(),
                    call_name="_release_user_model_slot_safely",
                    base_codes=_CodeIdentitySet((_APPLY_FROZEN_CODE,)),
                )
                worker_path_ok = is_explicit_worker or (
                    worker_entry is not None
                    and _is_attributed_call_path(
                        sys._getframe(1),
                        entry_codes=_worker_entry_codes(worker_entry),
                        required_bottom_codes=_apply_frozen_codes(),
                        allowed_files=_WORKER_FINISH_FILES,
                        storage_prefixes=_STORAGE_GCP_WORKER_PREFIXES,
                        allow_authorize_reap=False,
                        entry_call_name="_release_user_model_slot_safely",
                        expected_auth_id=auth_id,
                        reject_claimed_in_apply=False,
                    )
                )
                if (
                    worker_path_ok
                    and caller is not None
                    and getattr(caller.f_locals.get("row"), "authorization_id", None) == auth_id
                    and caller.f_locals.get("auth") is auth
                ):
                    apply_entry[1][0] = True
                    bound = (auth_id, normalize_user_provided_model_id(model_id), [False])
        with _tls_attr("slot_release_auth", bound):
            orig_release_slot_safely(auth)

    @functools.wraps(orig_release_slot)
    def _wrapped_release_slot(self: Any, model_id: str, authorization_id: str) -> None:
        io_db = getattr(getattr(self, "_io", None), "database", None)
        claim: _ScopedClaim | None = None
        if (
            io_db is target_db
            and type(model_id) is str
            and model_id.strip()
            and type(authorization_id) is str
            and authorization_id
        ):
            norm_model = normalize_user_provided_model_id(model_id)
            sr_entry = _get_tls("slot_release_auth")
            if sr_entry is not None and not sr_entry[2][0]:
                sr_entry[2][0] = True
                if sr_entry[0] == authorization_id and sr_entry[1] == norm_model:
                    claim = _ScopedClaim(
                        payload=(authorization_id, norm_model, _user_model_slot_id(norm_model, authorization_id)),
                    )
        with _SLOT_RELEASE_SCOPE.bind(claim):
            orig_release_slot(self, model_id, authorization_id)

    def _resolve_owner(fn: Any, transaction_tag: str | None) -> str | None:
        inner = _unwrap_callable(fn)
        code = getattr(inner, "__code__", None)
        if code is _ENQUEUE_TXN_CODE or transaction_tag in _HANDLER_ENQUEUE_TAGS:
            cur_run_id = _get_tls("run_id")
            if cur_run_id is None:
                return None
            with lock:
                cur_scope = run_scopes.get(cur_run_id)
            if cur_scope is None or not cur_scope.enqueue_active:
                return None
            return transaction_tag or "async_settle_enqueue"
        return _CALLBACK_OWNERS.get(code) if isinstance(code, CodeType) else None

    def _make_commit_hooks(
        out_commits: list[_ObservedCommit] | None,
    ) -> tuple[Callable[[FakeCommit], _CommitCapture], Callable[[FakeCommit], None]]:
        guard_statuses = set(storage_gcp_settle_outbox.GUARD_STATUSES)

        def _capture_commit(event: FakeCommit) -> _CommitCapture:
            # Runs synchronously inside FakeSpannerDatabase._commit_lock before queuing.
            run_id = getattr(event.txn, "run_id", None)
            with lock:
                rc_calls = tuple(txn_rc_calls.pop(event.txn, ()))
                tx_iso = txn_mark_iso.pop(event.txn, None)
                run_scope = run_scopes.get(run_id) if run_id is not None else None
                retry_blocked = bool(
                    run_scope is not None
                    and run_scope.retry_deferred
                    and not (run_scope.rb_succeeded and event.txn is run_scope.invoked_txn)
                )
                is_independent = bool(run_scope is not None and run_scope.independent and not retry_blocked)
                is_admit_zero_reap = bool(run_scope is not None and run_scope.admit_zero_reap and not retry_blocked)
                pending_enq_owner = run_scope.pending_enqueue_owner if run_scope is not None else None
                if run_scope is not None and event.writes and run_scope.outbox_call is not None:
                    sf = run_scope.outbox_call.status_field
                    for w_op in event.writes:
                        if w_op[0] == "update_settle_outbox":
                            run_scope.outbox_call.committed_updates += 1
                            if sf is not None:
                                run_scope.outbox_call.committed_statuses.append(w_op[2].get(sf))
            outbox_keys: set[tuple[str, str]] = set()
            auth_keys: set[str] = set()
            res_keys: set[str] = set()
            gen_keys: set[str] = set()
            ws_written: set[str] = set()
            entity_keys: set[tuple[str, str]] = set()
            trust_workspaces: set[str] = set()
            credit_workspaces: set[str] = set()
            key_hashes: set[str] = set()
            other_writes: list[tuple[Any, ...]] = []
            payout_ops: list[tuple[str, str, Any]] = []
            for op in event.writes:
                tag = op[0]
                if tag in ("insert_settle_outbox", "update_settle_outbox", "delete_settle_outbox"):
                    outbox_keys.add(op[1])
                elif tag in ("insert_gateway_authorization", "update_gateway_authorization"):
                    auth_keys.add(str(op[1]))
                elif tag == "update_reservation":
                    res_keys.add(str(op[1]))
                elif tag == "insert_reservation":
                    res_keys.add(str(op[1]["reservation_id"]))
                elif tag in ("insert_generation", "upsert_generation"):
                    gen_keys.add(str(op[1]))
                elif tag in ("insert_operational_analytics_outbox", "insert_analytics_outbox"):
                    pass
                elif tag in ("insert_entity_dml", "update_entity_dml", "delete_entity_dml"):
                    ekind, eid = str(op[1]), str(op[2])
                    entity_keys.add((ekind, eid))
                    if ekind == "workspace":
                        ws_written.add(eid)
                    elif ekind not in _LEGACY_ENTITY_KINDS:
                        other_writes.append(("tr_entities", ekind, eid))
                elif tag in ("upsert", "delete"):
                    ekind, eid = str(op[2]), str(op[3])
                    entity_keys.add((ekind, eid))
                    if ekind == "workspace":
                        ws_written.add(eid)
                    elif ekind not in _LEGACY_ENTITY_KINDS:
                        other_writes.append(("tr_entities", ekind, eid))
                elif tag in ("update_typed", "insert_typed_dml", "delete_typed"):
                    tbl, pk = str(op[1]), op[2]
                    if tbl == _TRUST_EVENT_TABLE:
                        trust_workspaces.add(str(pk[0]))
                    elif tbl == CREDIT_BALANCE_TABLE:
                        credit_workspaces.add(str(pk[0]))
                    elif tbl == KEY_LIMIT_TABLE:
                        key_hashes.add(str(pk[0]))
                    else:
                        other_writes.append((tbl, pk))
                        if tbl in _PAYOUT_TABLES:
                            payout_ops.append((str(tag), tbl, pk))
                elif tag in ("upsert_typed", "insert_typed"):
                    tbl, cols, vals = str(op[1]), op[2], op[3]
                    if tbl == _TRUST_EVENT_TABLE and "workspace_id" in cols:
                        trust_workspaces.add(str(vals[cols.index("workspace_id")]))
                    elif tbl == CREDIT_BALANCE_TABLE and "workspace_id" in cols:
                        credit_workspaces.add(str(vals[cols.index("workspace_id")]))
                    elif tbl == KEY_LIMIT_TABLE and "key_hash" in cols:
                        key_hashes.add(str(vals[cols.index("key_hash")]))
                    elif tbl == _CREDIT_MOVEMENT_TABLE and "account_id" in cols and "movement_id" in cols:
                        mpk = (str(vals[cols.index("account_id")]), str(vals[cols.index("movement_id")]))
                        other_writes.append((tbl, mpk))
                        payout_ops.append((str(tag), tbl, mpk))
                    elif tbl == _EARNINGS_BALANCE_TABLE and "user_id" in cols and "shard" in cols:
                        epk = (str(vals[cols.index("user_id")]), int(vals[cols.index("shard")]))
                        other_writes.append((tbl, epk))
                        payout_ops.append((str(tag), tbl, epk))
                    else:
                        other_writes.append((tbl, vals[:2]))
                elif tag in ("insert_stage_d_policy_watermark", "update_stage_d_policy_watermark"):
                    other_writes.append(("tr_stage_d_policy_watermark", str(op[1])))
                else:
                    other_writes.append((str(tag),))
            auth_fs = frozenset(auth_keys)
            res_fs = frozenset(res_keys)
            entity_fs = frozenset(entity_keys)
            pre = event.pre_state
            post = event.post_state
            resolved_owner = event.owner
            if retry_blocked and pending_enq_owner is not None and resolved_owner == pending_enq_owner:
                resolved_owner = None
            slot_release_info: _SlotReleaseInfo | None = None
            if (
                resolved_owner is None
                and run_scope is not None
                and run_scope.is_batch
                and run_scope.slot_release is not None
            ):
                resolved_owner = _USER_MODEL_SLOT_RELEASE_OWNER
                sr_aid, sr_model, sr_slot_id = run_scope.slot_release
                stored_model: str | None = None
                if target_db is not None:
                    auth_map: dict[str, Any] | None = None
                    raw_auth = getattr(target_db, "gateway_authorizations", {}).get(sr_aid)
                    if isinstance(raw_auth, Mapping):
                        raw_payload = raw_auth.get("payload")
                        if type(raw_payload) is str:
                            decoded = json.loads(raw_payload)
                            if isinstance(decoded, dict):
                                auth_map = decoded
                        else:
                            auth_map = dict(raw_auth)
                    if auth_map is None:
                        raw_ent = getattr(target_db, "rows", {}).get(("gateway_authorization", sr_aid))
                        if raw_ent is not None and type(getattr(raw_ent, "body", None)) is str:
                            decoded_e = json.loads(raw_ent.body)
                            if isinstance(decoded_e, dict):
                                auth_map = decoded_e
                    if auth_map is not None:
                        cand_model = auth_map.get("user_provided_model_id")
                        if type(cand_model) is str and cand_model.strip():
                            stored_model = normalize_user_provided_model_id(cand_model)
                slot_release_info = _SlotReleaseInfo(
                    authorization_id=sr_aid,
                    model_id=sr_model,
                    slot_id=sr_slot_id,
                    stored_model_id=stored_model,
                    writes_exact=(
                        len(event.writes) == 1
                        and event.writes[0] == ("delete", "tr_entities", _USER_MODEL_SLOT_KIND, sr_slot_id)
                    ),
                    apply_authorization_id=run_scope.slot_release_apply_auth_id,
                )
            existing_auths = getattr(target_db, "gateway_authorizations", {}) if target_db is not None else {}
            transitions, unsettled_rows = _extract_settlement_transitions(
                owner=resolved_owner,
                auth_keys=auth_fs,
                res_keys=res_fs,
                pre_auth_tbl=pre["gateway_authorizations"],
                post_auth_tbl=post["gateway_authorizations"],
                pre_res_tbl=pre["reservations"],
                post_res_tbl=post["reservations"],
                existing_auths=existing_auths,
                entity_keys=entity_fs,
                pre_rows=pre["rows"],
                post_rows=post["rows"],
            )
            booking_ctx: _CapturedBookingContext | None = None
            explicit_actor = run_scope.explicit_actor if run_scope is not None else None
            actor_explicit = run_scope.actor_explicit if run_scope is not None else False
            in_req = run_scope.in_request_handler if run_scope is not None else False
            if transitions:
                call_state = (
                    run_scope.booking_call
                    if run_scope is not None and resolved_owner in _FINALIZER_OWNERS
                    else None
                )
                utc_now = storage_gcp_authorize.utcnow()
                if (
                    isinstance(call_state, _BookingCallState)
                    and call_state.owner == resolved_owner
                    and call_state.database is target_db
                ):
                    with lock:
                        call_state.committed_transitions.extend(transitions)
                    booking_ctx = _CapturedBookingContext(
                        actor=call_state.actor,
                        finalizer=call_state.finalizer,
                        window_utc_window=(call_state.utc_before, utc_now),
                        reap_timestamp=call_state.reap_timestamp,
                        reap_pass_timestamp=call_state.reap_pass_timestamp,
                        reap_clock_window=call_state.reap_clock_window,
                        key_usage=call_state.key_usage,
                        expect_generation_at_commit=call_state.expect_generation_at_commit,
                        frozen_payout_input=call_state.frozen_payout_input,
                        payout_call=call_state.payout_call,
                        shard_counts=tuple(call_state.shard_counts),
                    )
                else:
                    fallback_fin = _OWNER_TO_OP_KIND.get(resolved_owner or "") or (resolved_owner or "unknown")
                    booking_ctx = _CapturedBookingContext(
                        actor=explicit_actor if actor_explicit else None,
                        finalizer=fallback_fin,
                        window_utc_window=(utc_now, utc_now),
                    )
            iso_start = (
                run_scope.mark_iso if (run_scope is not None and resolved_owner == "outbox_mark") else None
            )
            done_iso_window = (
                (iso_start, storage_gcp_settle_outbox._iso_now())
                if iso_start is not None
                else (tx_iso if resolved_owner is not None else None)
            )
            ob_iso_info = run_scope.outbox_op_iso if (run_scope is not None and resolved_owner is not None) else None
            outbox_iso_window = (
                (ob_iso_info[1], storage_gcp_settle_outbox._iso_now())
                if ob_iso_info is not None and ob_iso_info[0] == resolved_owner
                else None
            )
            claim_args = run_scope.claim_args if (run_scope is not None and resolved_owner == "outbox_claim") else None
            op_info = run_scope.active_op if (run_scope is not None and resolved_owner is not None) else None
            if op_info is None or _OWNER_TO_OP_KIND.get(resolved_owner or "") != op_info[0]:
                op_kind, op_now, op_win = None, None, None
            else:
                op_kind, op_now, fixed_win, open_start, clock_fn = op_info
                op_win = (open_start, clock_fn()) if (open_start is not None and clock_fn is not None) else fixed_win
            has_analytics_insert = any(
                op[0] in ("insert_operational_analytics_outbox", "insert_analytics_outbox")
                for op in event.writes
            )
            zr_actor: str | None = None
            zr_call_args: _ZeroReapCallArgs | None = None
            zr_live_intent: dict[str, Any] | None = None
            if resolved_owner == "zero_reap_settle":
                zr_call = run_scope.booking_call if run_scope is not None else None
                zr_matches = (
                    isinstance(zr_call, _BookingCallState)
                    and zr_call.owner == "zero_reap_settle"
                    and zr_call.database is target_db
                )
                if isinstance(zr_call, _BookingCallState) and zr_matches:
                    zr_actor = zr_call.actor
                    attempt_check_now: dt.datetime | None = None
                    if zr_call.zero_reap_call is not None and zr_call.zero_reap_call.expected_lease_owner is not None:
                        if zr_call.zero_reap_explicit_now is not None:
                            attempt_check_now = zr_call.zero_reap_explicit_now
                        else:
                            raw_iso = (
                                run_scope.zero_reap_iso_slot[0]
                                if (run_scope is not None and run_scope.zero_reap_iso_slot is not None)
                                else None
                            )
                            if raw_iso is None and run_scope is not None:
                                raw_iso = run_scope.zero_reap_attempt_iso
                            if raw_iso is None and zr_call.zero_reap_iso_fn is not None:
                                raw_iso = (
                                    orig_outbox_iso_now()
                                    if zr_call.zero_reap_iso_fn is _wrapped_outbox_iso_now
                                    else zr_call.zero_reap_iso_fn()
                                )
                            if raw_iso is not None:
                                attempt_check_now = _parse_zero_reap_check_iso(raw_iso)
                        zr_call_args = replace(zr_call.zero_reap_call, lease_check_now=attempt_check_now)
                    else:
                        zr_call_args = zr_call.zero_reap_call
                    if (
                        auth_fs or res_fs or outbox_keys or gen_keys or entity_fs or other_writes or has_analytics_insert
                    ):
                        recorded_entries: list[tuple[str, bool, dict[str, Any] | None, dt.datetime | None]] = []
                        for a_k in sorted(auth_fs):
                            pre_a = pre["gateway_authorizations"].get(a_k)
                            post_a = post["gateway_authorizations"].get(a_k)
                            if (
                                post_a is not None
                                and post_a.get("finalized_generation_id") is not None
                                and (pre_a is None or pre_a.get("finalized_generation_id") is None)
                            ):
                                live_ob = pre["settle_outbox"].get((a_k, "settle"))
                                marked_done = bool(
                                    (post["settle_outbox"].get((a_k, "settle")) or {}).get("status") == "done"
                                    and (live_ob or {}).get("status") != "done"
                                )
                                live_copy = dict(live_ob) if live_ob is not None else None
                                recorded_entries.append((a_k, marked_done, live_copy, attempt_check_now))
                        if len(recorded_entries) == 1:
                            zr_live_intent = recorded_entries[0][2]
                        if not recorded_entries:
                            recorded_entries.append(("", False, None, attempt_check_now))
                        with lock:
                            zr_call.committed_zero_reap.extend(recorded_entries)
                else:
                    zr_actor = explicit_actor if actor_explicit else None
            if booking_ctx is not None:
                call_actor = booking_ctx.actor if booking_ctx.actor is not None else ("independent" if is_independent else None)
            elif resolved_owner == "zero_reap_settle":
                call_actor = zr_actor if zr_actor is not None else ("independent" if is_independent else None)
            elif is_independent:
                call_actor = "independent"
            elif explicit_actor is not None:
                call_actor = explicit_actor
            elif in_req:
                call_actor = "request"
            else:
                call_actor = None
            zr_admit_states: list[tuple[str, bool, bool, bool]] = []
            if is_admit_zero_reap and resolved_owner in _HANDLER_ENQUEUE_OWNERS:
                for aid in sorted({ob_k[0] for ob_k in outbox_keys if ob_k[1] == "settle"}):
                    a_row = pre["gateway_authorizations"].get(aid)
                    if a_row is None:
                        a_row = existing_auths.get(aid)
                    if a_row is not None:
                        zr_admit_states.append((
                            aid,
                            a_row.get("settled") is True,
                            a_row.get("zero_reap_at") is not None,
                            a_row.get("finalized_generation_id") is not None,
                        ))
            mark_call: _OutboxMarkCall | None = (
                run_scope.outbox_call.mark_call
                if (run_scope is not None and run_scope.outbox_call is not None and resolved_owner == "outbox_mark")
                else None
            )
            mark_zr_states: list[tuple[str, bool, bool, bool]] = []
            if resolved_owner == "outbox_mark" and mark_call is not None and mark_call.guard_zero_reap:
                for aid in sorted({ob_k[0] for ob_k in outbox_keys}):
                    a_row = pre["gateway_authorizations"].get(aid)
                    if a_row is None:
                        a_row = existing_auths.get(aid)
                    if a_row is not None:
                        has_gid = a_row.get("finalized_generation_id") is not None
                        if not has_gid and type(a_row.get("payload")) is str:
                            try:
                                has_gid = json.loads(a_row["payload"]).get("finalized_generation_id") is not None
                            except ValueError:
                                has_gid = False
                        mark_zr_states.append((
                            aid,
                            a_row.get("settled") is True,
                            a_row.get("zero_reap_at") is not None,
                            has_gid,
                        ))
            pre_existing_movements: set[tuple[str, str]] = set()
            if transitions and target_db is not None:
                settled_aids = {t.authorization_id for t in transitions if t.authorization_id is not None}
                wanted_mids = {mid_fn(aid) for aid in settled_aids for mid_fn in _PAYOUT_KINDS.values()}
                written_mpks = {
                    pk for (tbl, pk) in (*pre["typed"], *post["typed"])
                    if tbl == _CREDIT_MOVEMENT_TABLE and isinstance(pk, tuple) and len(pk) == 2
                }
                for pk in written_mpks:
                    if (_CREDIT_MOVEMENT_TABLE, pk) in pre["typed"]:
                        pre_existing_movements.add((str(pk[0]), str(pk[1])))
                for pk in getattr(target_db, "typed", {}).get(_CREDIT_MOVEMENT_TABLE, {}):
                    if isinstance(pk, tuple) and len(pk) == 2 and pk not in written_mpks and pk[1] in wanted_mids:
                        pre_existing_movements.add((str(pk[0]), str(pk[1])))
            leased_starts_retention = False
            leased_zero_reap = False
            leased_zero_reap_has_gen = False
            if resolved_owner == "leased_finalize" and run_scope is not None:
                lc = run_scope.booking_call
                if isinstance(lc, _BookingCallState) and lc.owner == "leased_finalize" and lc.database is target_db:
                    leased_starts_retention = lc.leased_starts_retention
                    leased_zero_reap = lc.leased_zero_reap
                    leased_zero_reap_has_gen = lc.leased_zero_reap_has_gen
            return _CommitCapture(
                independent=is_independent,
                owner=resolved_owner,
                rc_calls=rc_calls,
                done_iso_window=done_iso_window,
                outbox_iso_window=outbox_iso_window,
                claim_args=claim_args,
                op_kind=op_kind,
                op_now=op_now,
                op_clock_window=op_win,
                transitions=transitions,
                unsettled_rows=unsettled_rows,
                booking_context=booking_ctx,
                auth_keys=auth_fs,
                res_keys=res_fs,
                outbox_keys=frozenset(outbox_keys),
                gen_keys=frozenset(gen_keys),
                ws_written=frozenset(ws_written),
                entity_keys=entity_fs,
                trust_workspaces=frozenset(trust_workspaces),
                credit_workspaces=frozenset(credit_workspaces),
                key_hashes=frozenset(key_hashes),
                other_writes=tuple(other_writes),
                payout_ops=tuple(payout_ops),
                pre_existing_movements=frozenset(pre_existing_movements),
                call_actor=call_actor,
                in_request_handler=in_req,
                slot_release=slot_release_info,
                admit_zero_reap=is_admit_zero_reap,
                zero_reap_admit_auth_states=tuple(zr_admit_states),
                mark_call=mark_call,
                mark_zero_reap_auth_states=tuple(mark_zr_states),
                zero_reap_call=zr_call_args,
                zero_reap_live_intent=zr_live_intent,
                leased_starts_retention=leased_starts_retention,
                leased_zero_reap=leased_zero_reap,
                leased_zero_reap_has_gen=leased_zero_reap_has_gen,
            )

        def _on_commit(event: FakeCommit) -> None:
            # Delivery reads only the frozen FakeCommit and its _CommitCapture metadata.
            cap = event.metadata
            assert isinstance(cap, _CommitCapture), (event.seq, "missing commit boundary capture")
            pre = event.pre_state
            post = event.post_state
            pre_ob = pre["settle_outbox"]
            post_ob = post["settle_outbox"]
            pre_auth_tbl = pre["gateway_authorizations"]
            post_auth_tbl = post["gateway_authorizations"]
            pre_res_tbl = pre["reservations"]
            post_res_tbl = post["reservations"]
            post_gen_tbl = post["generation_records"]
            pre_typed = pre["typed"]
            post_typed = post["typed"]
            pre_rows = pre["rows"]
            post_rows = post["rows"]

            booking_error: AssertionError | None = None
            booking_actor: str | None = None
            if cap.transitions:
                bctx = cap.booking_context
                assert bctx is not None, (event.seq, "missing booking context for settlement transition")
                booking_actor = bctx.actor
                if booking_actor is None and cap.independent:
                    booking_actor = "independent"
                if booking_actor not in _VALID_BOOKING_ACTORS and booking_actor != "independent":
                    first_t = cap.transitions[0]
                    booking_error = AssertionError(
                        "money transaction booked outside request or worker context "
                        f"(actor={booking_actor!r}, authorization_id={first_t.authorization_id!r}, "
                        f"reservation_id={first_t.reservation_id!r})"
                    )
                    with lock:
                        unknown_errors.append(booking_error)
                else:
                    for transition in cap.transitions:
                        selected_count: int | None = None
                        if bctx.finalizer == "leased" and bctx.shard_counts:
                            assert len(bctx.shard_counts) == 1, (
                                transition.authorization_id, "unexpected multiple shard-count reads", bctx.shard_counts,
                            )
                            post_auth = (
                                post_auth_tbl.get(transition.authorization_id)
                                if transition.authorization_id is not None
                                else None
                            )
                            if post_auth is not None and post_auth.get("key_hash") is not None:
                                assert bctx.shard_counts[0][0] == post_auth["key_hash"], (
                                    transition.authorization_id, bctx.shard_counts[0], post_auth["key_hash"],
                                )
                            selected_count = bctx.shard_counts[0][1]
                        with lock:
                            bookings.append(_ObservedBooking(
                                actor=booking_actor,
                                authorization_id=transition.authorization_id,
                                reservation_id=transition.reservation_id,
                                finalizer=bctx.finalizer,
                                reap_timestamp=bctx.reap_timestamp,
                                reap_pass_timestamp=bctx.reap_pass_timestamp,
                                reap_clock_window=bctx.reap_clock_window,
                                leased_key_shard_count=selected_count,
                                key_usage=bctx.key_usage,
                                window_utc_window=bctx.window_utc_window,
                            ))

            has_zr_write = bool(
                cap.owner == "zero_reap_settle"
                and (
                    cap.auth_keys or cap.res_keys or cap.outbox_keys or cap.gen_keys
                    or cap.entity_keys or cap.other_writes or cap.credit_workspaces
                    or cap.key_hashes or cap.trust_workspaces or cap.payout_ops or cap.rc_calls
                    or any(
                        op[0] in ("insert_operational_analytics_outbox", "insert_analytics_outbox")
                        for op in event.writes
                    )
                )
            )
            if has_zr_write and not cap.independent and cap.call_actor not in _VALID_BOOKING_ACTORS and booking_error is None:
                booking_error = AssertionError(
                    "zero-reap settle committed outside request or worker context "
                    f"(actor={cap.call_actor!r}, auth_keys={sorted(cap.auth_keys)!r})"
                )
                with lock:
                    unknown_errors.append(booking_error)

            def _guarded(aid: Any) -> bool:
                if aid is None:
                    return False
                return any(r.get("status") in guard_statuses for (a, _ik), r in post_ob.items() if a == aid)

            if out_commits is not None:
                done_outbox: dict[tuple[str, str], Any] = {}
                outbox_pre: dict[tuple[str, str], dict[str, Any]] = {}
                outbox_post: dict[tuple[str, str], dict[str, Any]] = {}
                for ob_k in cap.outbox_keys:
                    if ob_k in pre_ob:
                        outbox_pre[ob_k] = dict(pre_ob[ob_k])
                    row = post_ob.get(ob_k)
                    if row is not None:
                        outbox_post[ob_k] = dict(row)
                    prev_status = pre_ob.get(ob_k, {}).get("status")
                    if row is not None and row.get("status") == "done" and prev_status != "done":
                        done_outbox[ob_k] = row.get("terminal_at")
                done_outbox_guarded_auths = frozenset(aid for aid, _ik in done_outbox if _guarded(aid))
                auth_changes: dict[str, tuple[Any, Any, bool, bool]] = {}
                auth_pre: dict[str, dict[str, Any]] = {}
                auth_post: dict[str, dict[str, Any]] = {}
                for a_k in cap.auth_keys:
                    if a_k in pre_auth_tbl:
                        auth_pre[a_k] = dict(pre_auth_tbl[a_k])
                    row = post_auth_tbl.get(a_k)
                    if row is not None:
                        auth_post[a_k] = dict(row)
                    prev_ta = pre_auth_tbl.get(a_k, {}).get("terminal_at")
                    if row is not None and not _strict_same(prev_ta, row.get("terminal_at")):
                        auth_changes[a_k] = (prev_ta, row.get("terminal_at"), row.get("settled") is True, _guarded(a_k))
                res_changes: dict[str, tuple[Any, Any, bool, bool]] = {}
                res_pre: dict[str, dict[str, Any]] = {}
                res_post: dict[str, dict[str, Any]] = {}
                for r_k in cap.res_keys:
                    if r_k in pre_res_tbl:
                        res_pre[r_k] = dict(pre_res_tbl[r_k])
                    row = post_res_tbl.get(r_k)
                    if row is not None:
                        res_post[r_k] = dict(row)
                    prev_ta = pre_res_tbl.get(r_k, {}).get("terminal_at")
                    if row is not None and not _strict_same(prev_ta, row.get("terminal_at")):
                        res_changes[r_k] = (
                            prev_ta, row.get("terminal_at"), row.get("settled") is True, _guarded(row.get("authorization_id")),
                        )
                expect_gen = bool(
                    (cap.booking_context is not None and cap.booking_context.expect_generation_at_commit)
                    or (
                        cap.owner == "reap_finalize"
                        and any(
                            t.authorization_id is not None
                            and post_auth_tbl.get(t.authorization_id, {}).get("finalization_outcome") == "reaped_snapshot"
                            for t in cap.transitions
                        )
                    )
                )
                gen_rows = {
                    g_k: dict(post_gen_tbl[g_k])
                    for g_k in cap.gen_keys
                    if g_k in post_gen_tbl
                }
                activity_inserts = tuple(
                    dict(op[1]) for op in event.writes if op[0] == "insert_operational_analytics_outbox"
                )
                benchmark_inserts = tuple(
                    dict(op[1]) for op in event.writes if op[0] == "insert_analytics_outbox"
                )

                def _copy_credit_fields(row: Mapping[str, Any]) -> dict[str, Any]:
                    causes = row.get("billing_pause_causes")
                    return {
                        **{col: row.get(col) for col in _CREDIT_COUNTER_COLS},
                        "in_debt": row.get("in_debt", False),
                        "billing_pause_causes": list(causes) if isinstance(causes, list) else causes,
                        "pause_epoch": row.get("pause_epoch", 0),
                        "updated_at": row.get("updated_at"),
                    }

                credit_pre: dict[tuple[str, int], dict[str, Any]] = {}
                credit_post: dict[tuple[str, int], dict[str, Any]] = {}
                payment_claims_pre: dict[tuple[str, str], dict[str, Any]] = {}
                payment_claims_post: dict[tuple[str, str], dict[str, Any]] = {}
                key_pre: dict[tuple[str, int], dict[str, Any]] = {}
                key_post: dict[tuple[str, int], dict[str, Any]] = {}
                key_meta_pre: dict[tuple[str, int], dict[str, Any]] = {}
                key_meta_post: dict[tuple[str, int], dict[str, Any]] = {}
                movement_pre: dict[tuple[str, str], dict[str, Any]] = {}
                movement_post: dict[tuple[str, str], dict[str, Any]] = {}
                earnings_pre: dict[tuple[str, int], dict[str, Any]] = {}
                earnings_post: dict[tuple[str, int], dict[str, Any]] = {}
                for src_typed, dst_cr, dst_cl, dst_key, dst_km, dst_mov, dst_earn in (
                    (pre_typed, credit_pre, payment_claims_pre, key_pre, key_meta_pre, movement_pre, earnings_pre),
                    (post_typed, credit_post, payment_claims_post, key_post, key_meta_post, movement_post, earnings_post),
                ):
                    for (tbl, pk), row in src_typed.items():
                        if tbl == CREDIT_BALANCE_TABLE:
                            dst_cr[(str(pk[0]), int(pk[1]))] = _copy_credit_fields(row)
                        elif tbl == _TRUST_EVENT_TABLE and row.get("kind") == "payment":
                            dst_cl[(str(pk[0]), str(pk[1]))] = {col: row.get(col) for col in _CLAIM_COLS}
                        elif tbl == KEY_LIMIT_TABLE:
                            dst_key[(str(pk[0]), int(pk[1]))] = {col: row.get(col) for col in _KEY_SNAPSHOT_COLS}
                            dst_km[(str(pk[0]), int(pk[1]))] = {col: row.get(col) for col in _KEY_META_COLS}
                        elif tbl == _CREDIT_MOVEMENT_TABLE and isinstance(pk, tuple) and len(pk) == 2:
                            dst_mov[(str(pk[0]), str(pk[1]))] = dict(row)
                        elif tbl == _EARNINGS_BALANCE_TABLE and isinstance(pk, tuple) and len(pk) == 2:
                            dst_earn[(str(pk[0]), int(pk[1]))] = dict(row)
                credit_extra_changed_list: list[tuple[str, int, str, Any, Any]] = []
                trust_nonclaim_list: list[tuple[str, str, str]] = []
                claim_col_set = frozenset(_CLAIM_COLS)
                for tbl, pk in set(pre_typed) | set(post_typed):
                    pre_r = pre_typed.get((tbl, pk))
                    post_r = post_typed.get((tbl, pk))
                    if tbl == CREDIT_BALANCE_TABLE and pre_r is not None and post_r is not None:
                        for col in sorted((set(pre_r) | set(post_r)) - _CREDIT_HANDLED_COLS):
                            if (col in pre_r) != (col in post_r) or not _strict_same(pre_r.get(col), post_r.get(col)):
                                credit_extra_changed_list.append((
                                    str(pk[0]), int(pk[1]), col, pre_r.get(col), post_r.get(col),
                                ))
                    elif tbl == _TRUST_EVENT_TABLE:
                        pre_k = pre_r.get("kind") if pre_r is not None else None
                        post_k = post_r.get("kind") if post_r is not None else None
                        if pre_k != "payment" or post_k != "payment":
                            trust_nonclaim_list.append((
                                str(pk[0]), str(pk[1]), f"non-payment trust event write ({pre_k!r}->{post_k!r})",
                            ))
                        elif pre_r is not None and post_r is not None:
                            for col in sorted((set(pre_r) | set(post_r)) - claim_col_set):
                                if (col in pre_r) != (col in post_r) or not _strict_same(pre_r.get(col), post_r.get(col)):
                                    trust_nonclaim_list.append((
                                        str(pk[0]), str(pk[1]), f"non-claim column {col} changed",
                                    ))
                credit_ua_lists: dict[tuple[str, int], list[Any]] = {}
                earnings_ua_lists: dict[tuple[str, int], list[Any]] = {}
                ws_ua_lists: dict[str, list[Any]] = {}
                ent_ua_lists: dict[tuple[str, str], list[Any]] = {}
                for tbl, pk, ts_val in event.updated_at_writes:
                    if tbl == CREDIT_BALANCE_TABLE:
                        credit_ua_lists.setdefault((str(pk[0]), int(pk[1])), []).append(ts_val)
                    elif tbl == _EARNINGS_BALANCE_TABLE and isinstance(pk, tuple) and len(pk) == 2:
                        earnings_ua_lists.setdefault((str(pk[0]), int(pk[1])), []).append(ts_val)
                    elif tbl == "tr_entities":
                        ek = (str(pk[0]), str(pk[1]))
                        ent_ua_lists.setdefault(ek, []).append(ts_val)
                        if pk[0] == "workspace":
                            ws_ua_lists.setdefault(str(pk[1]), []).append(ts_val)
                credit_updated_at_written = {k: tuple(v) for k, v in credit_ua_lists.items()}
                earnings_updated_at_written = {k: tuple(v) for k, v in earnings_ua_lists.items()}
                ws_updated_at_written = {k: tuple(v) for k, v in ws_ua_lists.items()}
                entity_updated_at_written = {k: tuple(v) for k, v in ent_ua_lists.items()}
                entity_pre: dict[tuple[str, str], tuple[int, Any, str | None]] = {}
                entity_post: dict[tuple[str, str], tuple[int, Any, str | None]] = {}
                for ek in cap.entity_keys:
                    if ek[0] not in _LEGACY_ENTITY_KINDS:
                        continue
                    ent_pre = pre_rows.get(ek)
                    ent_post = post_rows.get(ek)
                    if ent_pre is not None:
                        entity_pre[ek] = (int(ent_pre.version), getattr(ent_pre, "updated_at", None), getattr(ent_pre, "body", None))
                    if ent_post is not None:
                        entity_post[ek] = (int(ent_post.version), getattr(ent_post, "updated_at", None), getattr(ent_post, "body", None))
                ws_keys = set(cap.ws_written) | set(ws_updated_at_written)
                for ws_id, _shard in set(credit_pre) | set(credit_post):
                    ws_keys.add(ws_id)
                ws_pre: dict[str, tuple[int, Any] | None] = {}
                ws_post: dict[str, tuple[int, Any] | None] = {}
                ws_body_pre: dict[str, str | None] = {}
                ws_body_post: dict[str, str | None] = {}
                for w_k in ws_keys:
                    ent_pre = pre_rows.get(("workspace", w_k))
                    ent_post = post_rows.get(("workspace", w_k))
                    ws_pre[w_k] = (int(ent_pre.version), getattr(ent_pre, "updated_at", None)) if ent_pre is not None else None
                    ws_post[w_k] = (int(ent_post.version), getattr(ent_post, "updated_at", None)) if ent_post is not None else None
                    ws_body_pre[w_k] = getattr(ent_pre, "body", None) if ent_pre is not None else None
                    ws_body_post[w_k] = getattr(ent_post, "body", None) if ent_post is not None else None
                if (
                    done_outbox or outbox_pre or outbox_post or auth_changes or res_changes
                    or auth_pre or auth_post or res_pre or res_post or gen_rows
                    or activity_inserts or benchmark_inserts
                    or cap.transitions or cap.unsettled_rows
                    or credit_pre or credit_post or payment_claims_pre or payment_claims_post
                    or key_pre or key_post or cap.ws_written
                    or cap.entity_keys or cap.trust_workspaces or cap.credit_workspaces or cap.key_hashes
                    or cap.gen_keys or cap.other_writes or cap.payout_ops
                    or movement_pre or movement_post or earnings_pre or earnings_post
                    or entity_pre or entity_post or credit_extra_changed_list or trust_nonclaim_list
                    or credit_updated_at_written or ws_updated_at_written or cap.rc_calls
                    or cap.owner is None
                ):
                    with lock:
                        out_commits.append(_ObservedCommit(
                            seq=event.seq, owner=cap.owner, independent=cap.independent,
                            done_outbox=done_outbox,
                            done_outbox_guarded_auths=done_outbox_guarded_auths,
                            outbox_pre=outbox_pre, outbox_post=outbox_post,
                            done_iso_window=cap.done_iso_window,
                            outbox_iso_window=cap.outbox_iso_window,
                            claim_args=cap.claim_args,
                            auth_changes=auth_changes, res_changes=res_changes,
                            auth_pre=auth_pre, auth_post=auth_post,
                            res_pre=res_pre, res_post=res_post,
                            auth_written=cap.auth_keys, res_written=cap.res_keys,
                            outbox_written=cap.outbox_keys,
                            transitions=cap.transitions, unsettled_rows=cap.unsettled_rows,
                            booking_actor=booking_actor,
                            call_actor=cap.call_actor,
                            in_request_handler=cap.in_request_handler,
                            slot_release=cap.slot_release,
                            gen_rows=gen_rows,
                            gen_written=cap.gen_keys,
                            expect_generation_at_commit=expect_gen,
                            activity_inserts=activity_inserts, benchmark_inserts=benchmark_inserts,
                            credit_pre=credit_pre, credit_post=credit_post,
                            payment_claims_pre=payment_claims_pre, payment_claims_post=payment_claims_post,
                            key_pre=key_pre, key_post=key_post,
                            key_meta_pre=key_meta_pre, key_meta_post=key_meta_post,
                            credit_updated_at_written=credit_updated_at_written,
                            ws_pre=ws_pre, ws_post=ws_post,
                            ws_body_pre=ws_body_pre, ws_body_post=ws_body_post,
                            ws_entity_written=cap.ws_written,
                            ws_updated_at_written=ws_updated_at_written,
                            entity_keys=cap.entity_keys,
                            entity_pre=entity_pre, entity_post=entity_post,
                            entity_updated_at_written=entity_updated_at_written,
                            credit_extra_changed=tuple(credit_extra_changed_list),
                            trust_nonclaim_writes=tuple(trust_nonclaim_list),
                            other_writes=cap.other_writes,
                            payout_ops=cap.payout_ops,
                            pre_existing_movements=cap.pre_existing_movements,
                            frozen_payout_input=(
                                cap.booking_context.frozen_payout_input if cap.booking_context is not None else None
                            ),
                            payout_call=cap.booking_context.payout_call if cap.booking_context is not None else None,
                            movement_pre=movement_pre, movement_post=movement_post,
                            earnings_pre=earnings_pre, earnings_post=earnings_post,
                            earnings_updated_at_written=earnings_updated_at_written,
                            trust_workspaces=cap.trust_workspaces,
                            credit_workspaces=cap.credit_workspaces,
                            key_hashes=cap.key_hashes,
                            release_credit_calls=cap.rc_calls,
                            op_kind=cap.op_kind, op_now=cap.op_now, op_clock_window=cap.op_clock_window,
                            admit_zero_reap=cap.admit_zero_reap,
                            zero_reap_admit_auth_states=cap.zero_reap_admit_auth_states,
                            mark_call=cap.mark_call,
                            mark_zero_reap_auth_states=cap.mark_zero_reap_auth_states,
                            zero_reap_call=cap.zero_reap_call,
                            zero_reap_live_intent=cap.zero_reap_live_intent,
                            leased_starts_retention=cap.leased_starts_retention,
                            leased_zero_reap=cap.leased_zero_reap,
                            leased_zero_reap_has_gen=cap.leased_zero_reap_has_gen,
                        ))
            if booking_error is not None:
                raise booking_error

        return _capture_commit, _on_commit

    entry_points = (*_WORKER_ENTRY_POINTS, *_WORKER_EXTRA_ENTRY_POINTS)
    apply_points = (
        (settle_outbox_apply, "apply_frozen_settle", True),
        (settle_outbox_drain, "apply_frozen_settle", True),
        (settle_outbox_apply, "_apply_typed", False),
    )
    with ExitStack() as stack:
        stack.enter_context(_CALL_SITE_MONITOR.acquire())
        stack.enter_context(_patch_attr(storage_gcp_io, "_rollback_on_api_error", _wrapped_rollback_on_api_error))
        stack.enter_context(_patch_attr(storage_gcp_authorize, "typed_finalize_atomic", _wrapped_typed_finalize))
        stack.enter_context(_patch_attr(storage_gcp_authorize, "settle_atomic", _wrapped_settle_atomic))
        stack.enter_context(_patch_attr(SpannerStore, "typed_finalize_leased_result", _wrapped_leased_finalize))
        stack.enter_context(_patch_attr(SpannerStore, "typed_record_zero_reap_settle", _wrapped_zero_reap_settle))
        stack.enter_context(_patch_attr(SpannerStore, "_leased_key_usage_shard_count", _wrapped_leased_shard_count))
        stack.enter_context(
            _patch_attr(storage_gcp_authorize, "_finalize_reaped_reservation_atomic", _wrapped_reap_finalize)
        )
        stack.enter_context(_patch_attr(storage_gcp_counter_dml, "release_credit", _wrapped_release_credit))
        stack.enter_context(_patch_attr(SpannerSettleOutbox, "mark", _wrapped_mark))
        stack.enter_context(_patch_attr(storage_gcp_settle_outbox, "_mark_done_tx", _wrapped_mark_done_tx))
        stack.enter_context(_patch_attr(storage_gcp_settle_outbox, "_iso_now", _wrapped_outbox_iso_now))
        stack.enter_context(_patch_attr(SpannerSettleOutbox, "_claim_one", _wrapped_claim_one))
        stack.enter_context(_patch_attr(SpannerSettleOutbox, "release_claim", _wrap_outbox_iso("outbox_release_claim", orig_release_claim)))
        stack.enter_context(_patch_attr(SpannerSettleOutbox, "park", _wrap_outbox_iso("outbox_park", orig_park)))
        stack.enter_context(
            _patch_attr(SpannerSettleOutbox, "attach_auto_refill", _wrap_outbox_iso("outbox_attach_refill", orig_attach_refill))
        )
        stack.enter_context(
            _patch_attr(SpannerSettleOutbox, "_claim_auto_refill_one", _wrap_outbox_iso("outbox_claim_refill", orig_claim_refill))
        )
        stack.enter_context(
            _patch_attr(SpannerSettleOutbox, "resolve_auto_refill", _wrap_outbox_iso("outbox_resolve_refill", orig_resolve_refill))
        )
        stack.enter_context(_patch_attr(SpannerGenerations, "_repair_durable_delivery", _wrapped_repair_delivery))
        stack.enter_context(_patch_attr(handler, "enqueue", _wrapped_handler_enqueue))
        stack.enter_context(_patch_attr(settle_outbox_apply, "_release_user_model_slot_safely", _wrapped_release_slot_safely))
        stack.enter_context(_patch_attr(SpannerUserProvidedModels, "release_slot", _wrapped_release_slot))
        if target_db is not None and hasattr(target_db, "transaction_owners"):
            stack.enter_context(target_db.transaction_owners(_resolve_owner))
        if target_db is not None and hasattr(target_db, "on_transaction_run"):
            stack.enter_context(target_db.on_transaction_run(_on_transaction_run, phase="capture"))
        if observing_commits:
            capture_cb, observe_cb = _make_commit_hooks(commits)
            stack.enter_context(target_db.observe_commits(observe_cb, capture=capture_cb))
        for owner, attr, is_apply_frozen in apply_points:
            stack.enter_context(_patch_attr(owner, attr, _guard_apply(getattr(owner, attr), is_apply_frozen=is_apply_frozen)))
        for owner, attr in entry_points:
            orig = getattr(owner, attr)
            if owner is settle_outbox_drain and attr in ("housekeeping", "drain_settle_outbox"):
                wrapped = _wrap_housekeeping(owner, attr, orig)
            elif attr in ("reap_expired_reservations_result", "reap_expired_reservations"):
                wrapped = _wrap_reap_pass(owner, attr, orig)
            else:
                wrapped = _wrap_worker_entry(owner, attr, orig)
            stack.enter_context(_patch_attr(owner, attr, wrapped))
        yield bookings
    # Surface unknown-context errors even if a worker loop caught Exception around apply.
    if unknown_errors:
        raise unknown_errors[0]


def _record_handle_call(
    *, case_id: str, group: str, raw: bytes, kind: str, runtime: Any, settings: Settings,
    synchronous: bool, now: int, store: Any, db: Any, started: float | None = None,
    catalog_lifecycle: dict[str, Any] | None = None, commit_window_start: dt.datetime | None = None,
    runner: asyncio.Runner | None = None,
    defer_milestone_workspaces: Sequence[str] = (),
) -> dict[str, Any]:
    """Run real `handler.handle` with count and follow-up observation and build one answer record."""
    auth_id, res_id, caller_payload_hash = _parse_identity(raw, runtime=runtime, now=now)
    memory = runtime.memory if runtime is not None and isinstance(runtime.memory, MemoryHandoff) else None
    pre_queue_snapshot = _async_v1_test_helpers.snapshot_memory_queue(memory)
    pre_memory_clock = memory.clock() if memory is not None else None
    pre_had_mem = auth_id is not None and memory is not None and memory.get(auth_id, kind) is not None
    pre_had_outbox = auth_id is not None and db is not None and (auth_id, kind) in db.settle_outbox
    pre_res_settled = bool(res_id is not None and db is not None and db.reservations.get(res_id, {}).get("settled") is True)
    pre_scope = _build_target_scope(db, auth_id, res_id)
    pre_key_windows = _snapshot_key_windows(db, res_id, key_hash=pre_scope.key_hash)
    pre_credit_rows = _snapshot_credit_rows(db, res_id, ws_id=pre_scope.ws_id)
    pre_workspace_row = _snapshot_workspace_row(db, res_id, ws_id=pre_scope.ws_id)
    pre_payment_claims = _snapshot_payment_claims(db, res_id, ws_id=pre_scope.ws_id)
    pre_shared_terminal_at, _pre_outbox_statuses = _snapshot_shared_retention(db, auth_id, res_id)
    pre_outbox_rows: dict[tuple[str, str], dict[str, Any]] = (
        {ob_k: dict(row) for ob_k, row in db.settle_outbox.items() if ob_k[0] == auth_id}
        if db is not None and auth_id is not None and hasattr(db, "settle_outbox")
        else {}
    )
    pre_generation_terminal_at = _snapshot_generation_retention(db)
    pre_zero_reap_auth_ids = frozenset(
        str(aid_k)
        for aid_k, a_row in (
            db.gateway_authorizations.items()
            if db is not None and hasattr(db, "gateway_authorizations")
            else ()
        )
        if a_row.get("settled") is True and a_row.get("zero_reap_at") is not None
    )
    pre_other_auth_ids = _snapshot_other_auth_ids(db, auth_id)
    pre_gateway_request_id = _snapshot_gateway_request_id(db, auth_id)
    target_gen_id = pre_scope.gen_id
    pre_legacy_entities = _snapshot_legacy_entities(db, auth_id, target_gen_id, ws_id=pre_scope.ws_id)
    pre_activity = (
        [dict(r) for r in db.operational_analytics_outbox]
        if db is not None and hasattr(db, "operational_analytics_outbox")
        else []
    )
    pre_benchmark = (
        [dict(r) for r in db.analytics_outbox]
        if db is not None and hasattr(db, "analytics_outbox")
        else []
    )
    pre_auth_settled = bool(
        auth_id is not None and db is not None and db.gateway_authorizations.get(auth_id, {}).get("settled") is True
    )
    if not pre_auth_settled and auth_id is not None and ("gateway_authorization", auth_id) in pre_legacy_entities:
        pre_leg_body = pre_legacy_entities[("gateway_authorization", auth_id)][2]
        if type(pre_leg_body) is str:
            pre_leg_doc = json.loads(pre_leg_body)
            pre_auth_settled = isinstance(pre_leg_doc, dict) and pre_leg_doc.get("settled") is True
    pre_settled = pre_res_settled or pre_auth_settled

    resp: Any | None = None
    caught: HTTPException | None = None
    commit_events: list[_ObservedCommit] = []
    mem_accept_bounds: dict[tuple[str, str], tuple[float, float]] = {}
    mem_accept_ctx: Any = nullcontext()
    if memory is not None:
        orig_mem_accept = MemoryHandoff.accept

        def _wrapped_mem_accept(self: Any, row: Any) -> Any:
            if self is not memory:
                return orig_mem_accept(self, row)
            key = (row.authorization_id, row.intent_kind)
            c0 = self.clock()
            try:
                return orig_mem_accept(self, row)
            finally:
                c1 = self.clock()
                if key in self.index and key not in mem_accept_bounds:
                    mem_accept_bounds[key] = (c0, c1)

        mem_accept_ctx = _patch_attr(MemoryHandoff, "accept", _wrapped_mem_accept)

    commit_before = dt.datetime.now(dt.UTC)
    _ = commit_window_start
    with (
        _swap_store(store),
        _pinned_wall_time(now),
        mem_accept_ctx,
        observe_count_point() as raw_count_calls,
        _observe_followups(defer_milestone_workspaces=defer_milestone_workspaces) as followups,
        _observe_front_door() as (front_door_requests, front_door_decisions),
        _observe_money_bookings(target_store=store, target_db=db, commits=commit_events) as booking_events,
    ):
        try:
            with _request_handler_scope():
                resp = handler.handle(
                    raw, kind=kind, runtime=runtime, settings=settings,
                    started=handler.time.monotonic() if started is None else started, synchronous=synchronous,
                )
        except HTTPException as exc:
            caught = exc
        tally_delta = dict(sorted(shape_counts.SETTLES.pending().items()))
    commit_after = dt.datetime.now(dt.UTC)

    count_calls = [{"kind": c.kind, "signature": c.signature, "synchronous": c.synchronous} for c in raw_count_calls]
    assert tally_delta == dict(sorted(Counter(str(c["signature"]) for c in count_calls).items())), (case_id, tally_delta)

    rendered = _render_http_exception(caught, runner=runner) if caught is not None else resp
    assert rendered is not None
    assert type(rendered.body) is bytes, (case_id, "response body must be bytes", type(rendered.body))
    raw_body_bytes = bytes(rendered.body)
    body_obj = json.loads(raw_body_bytes)
    content_type, content_length, extra_headers = _extract_response_meta(rendered, raw_body_bytes, case_id=case_id)

    mem_row = memory.get(auth_id, kind) if auth_id is not None and memory is not None else None
    outbox_row = db.settle_outbox.get((auth_id, kind)) if auth_id is not None and db is not None else None
    res_row = db.reservations.get(res_id) if res_id is not None and db is not None else None
    scope = _build_target_scope(
        db, auth_id, res_id,
        fallback_ws_id=pre_scope.ws_id, fallback_key_hash=pre_scope.key_hash,
        pre_other_auth_ids=pre_other_auth_ids,
        pre_gen_ids=frozenset(pre_generation_terminal_at),
        commits=commit_events,
    )
    _verify_commit_ownership(commit_events, scope=scope, case_id=case_id)
    for commit in commit_events:
        if commit.unsettled_rows and not commit.independent:
            raise AssertionError((case_id, "settled row reverted to unsettled", commit.seq, commit.unsettled_rows))
    seen_booked_auths: set[str] = set()
    seen_booked_res: set[str] = set()
    for ev_booking in booking_events:
        if ev_booking.actor == "independent":
            assert not _matches_target_identity(
                ev_booking.authorization_id, ev_booking.reservation_id, auth_id=auth_id, res_id=res_id,
            ), (
                case_id, "independent transaction booked target without request or worker actor",
                auth_id, res_id, ev_booking,
            )
        if ev_booking.actor == "request":
            assert auth_id is None or ev_booking.authorization_id == auth_id, (
                case_id, "request booked unexpected authorization", auth_id, ev_booking,
            )
            assert res_id is None or ev_booking.reservation_id in (None, res_id), (
                case_id, "request booked unexpected reservation", res_id, ev_booking,
            )
        if ev_booking.authorization_id is not None:
            assert ev_booking.authorization_id not in seen_booked_auths, (
                case_id, "duplicate booking transaction observed for authorization",
                ev_booking.authorization_id, booking_events,
            )
            seen_booked_auths.add(ev_booking.authorization_id)
        if ev_booking.reservation_id is not None:
            assert ev_booking.reservation_id not in seen_booked_res, (
                case_id, "duplicate booking transaction observed for reservation",
                ev_booking.reservation_id, booking_events,
            )
            seen_booked_res.add(ev_booking.reservation_id)
    target_bookings = [
        ev_booking for ev_booking in booking_events
        if _matches_target_identity(
            ev_booking.authorization_id, ev_booking.reservation_id, auth_id=auth_id, res_id=res_id,
        )
    ]
    assert len(target_bookings) <= 1, (case_id, "multiple booking transactions observed", target_bookings)
    booking = target_bookings[0] if target_bookings else None
    _verify_commit_scope(
        commit_events, scope=scope, case_id=case_id, commit_before=commit_before, commit_after=commit_after,
    )
    _verify_retention_timestamps(
        db, auth_id=auth_id, res_id=res_id,
        commit_before=commit_before, commit_after=commit_after, case_id=case_id,
        commits=commit_events,
        reap_timestamp=booking.reap_timestamp if booking is not None else None,
        reap_pass_timestamp=booking.reap_pass_timestamp if booking is not None else None,
        reap_clock_window=booking.reap_clock_window if booking is not None else None,
        pre_shared_terminal_at=pre_shared_terminal_at,
        pre_generation_terminal_at=pre_generation_terminal_at,
        scope=scope,
    )
    post_booking_credit_shards = _verify_credit_updated_at(
        db, res_id=res_id, pre_credit_rows=pre_credit_rows,
        case_id=case_id, commits=commit_events, auth_id=auth_id, pre_workspace_row=pre_workspace_row,
        pre_payment_claims=pre_payment_claims,
        scope=scope,
    )
    _verify_auth_res_transitions(
        commit_events, db=db, auth_id=auth_id, res_id=res_id,
        pre_gateway_request_id=pre_gateway_request_id, case_id=case_id,
        scope=scope,
    )
    _verify_zero_reap_settle_commits(
        commit_events,
        case_id=case_id,
        pre_gen_ids=frozenset(pre_generation_terminal_at),
        pre_zero_reap_auth_ids=pre_zero_reap_auth_ids,
        pre_outbox_rows=pre_outbox_rows,
        target_auth_id=auth_id,
        response_status=rendered.status_code,
    )
    legacy_records = _verify_legacy_records(
        commit_events, db=db, auth_id=auth_id, res_id=res_id,
        ws_id=scope.ws_id, key_hash=scope.key_hash,
        pre_legacy=pre_legacy_entities, pre_gateway_request_id=pre_gateway_request_id,
        commit_before=commit_before, commit_after=commit_after, case_id=case_id,
        scope=scope,
    )
    if db is not None and hasattr(db, "operational_analytics_outbox") and hasattr(db, "analytics_outbox"):
        _verify_append_only_outboxes(
            commit_events, db=db, pre_activity=pre_activity, pre_benchmark=pre_benchmark, case_id=case_id,
        )
    auth_record = _extract_authorization(db, auth_id, expected_gateway_request_id=pre_gateway_request_id)
    is_leased = auth_record is not None and auth_record.get("fastpath_envelope") is not None
    # Derive expected key work and shard lookup from the observed finalizer:
    # typed_finalize_leased_result skips key work when key_usage == 0, whereas the
    # ordinary reaper calls release_key on res["key_shard"] even at zero charge.
    leased_paid_settled = (
        is_leased
        and auth_record is not None
        and auth_record.get("settled") is True
        and auth_record.get("finalization_outcome") != "refunded"
        and int(auth_record.get("finalized_cost_microdollars") or 0) > 0
    )
    if booking is not None:
        if booking.finalizer == "leased":
            expect_key_booking = booking.key_usage > 0
            use_leased_usage_shard = expect_key_booking
        elif booking.finalizer in ("reap", "settle"):
            expect_key_booking = res_row is not None and res_row.get("hold_usage_type") != "RegionalCredits"
            use_leased_usage_shard = False
        else:
            expect_key_booking = True
            use_leased_usage_shard = False
    else:
        expect_key_booking = not is_leased or leased_paid_settled
        use_leased_usage_shard = leased_paid_settled
    observed_leased_shard_count = booking.leased_key_shard_count if booking is not None else None
    if use_leased_usage_shard and booking is not None and not pre_res_settled:
        assert observed_leased_shard_count is not None, (case_id, "missing captured leased key shard count")
    booking_floors = (
        (
            spend_windows.window_floors(booking.window_utc_window[0]),
            spend_windows.window_floors(booking.window_utc_window[1]),
        )
        if booking is not None and booking.window_utc_window is not None
        else None
    )
    res_record = _extract_reservation(
        db, res_id, now=now, store=store, auth_id=auth_id, is_leased=use_leased_usage_shard,
        pre_res_settled=pre_res_settled, pre_credit_rows=pre_credit_rows,
        pre_payment_claims=pre_payment_claims,
        pre_key_windows=pre_key_windows, expect_key_booking=expect_key_booking,
        leased_shard_count=observed_leased_shard_count,
        expected_window_floors=booking_floors,
        commits=commit_events,
        scope=scope,
    )
    if res_record is not None and post_booking_credit_shards is not None:
        res_record["post_booking_credit_shards"] = post_booking_credit_shards
    auth_settled = auth_record is not None and auth_record.get("settled") is True
    legacy_auth_settled = bool(
        legacy_records is not None
        and isinstance(legacy_records.get("authorization"), dict)
        and legacy_records["authorization"]["body"].get("settled") is True
    )
    res_settled = res_row is not None and res_row.get("settled") is True

    stored_payload_hash: Any = (
        getattr(mem_row, "payload_hash", _MISSING) if mem_row is not None
        else (outbox_row["payload_hash"] if outbox_row is not None and "payload_hash" in outbox_row else _MISSING)
    )
    data = body_obj.get("data") if caught is None and isinstance(body_obj, dict) else None
    acceptance = data.get("acceptance") if isinstance(data, dict) else None
    settlement_view = data.get("trusted_router_settlement") if isinstance(data, dict) else None
    settlement_status: Any = _MISSING
    if isinstance(acceptance, dict) and "settlement_status" in acceptance:
        settlement_status = acceptance["settlement_status"]
        if isinstance(settlement_view, dict):
            assert _strict_same(settlement_view.get("settlement_status"), settlement_status), (case_id, settlement_view, acceptance)

    # Attribute booking directly from the observed money transaction and pre-call
    # terminal state; never infer booking actor from handoff or ApplyOutcome.
    # "preexisting" means at least one of the pre-call reservation or authorization
    # rows at the ticket's ids already had settled=True before the target call
    # (pre_res_settled or pre_auth_settled), not exclusively that the requested
    # authorization itself was previously settled. Inconsistent-storage fixtures
    # such as outbox_reservation_authorization_mismatch (where the reservation is
    # settled under auth-other-winner while the requested authorization stays open)
    # therefore record "preexisting".
    if booking is not None:
        assert not pre_settled, (case_id, "booked an already-settled terminal", booking_events)
        assert auth_id is None or booking.authorization_id == auth_id, (case_id, auth_id, booking)
        assert res_id is None or booking.reservation_id in (None, res_id), (case_id, res_id, booking)
        booked_by = booking.actor
    elif pre_settled:
        booked_by = "preexisting"
    else:
        assert not res_settled and not auth_settled and not legacy_auth_settled, (
            case_id, "terminal settled without observed money transaction",
        )
        booked_by = "none"

    # Keep handoff strictly for queue and acceptance semantics (H:392 excludes
    # memory handoff for synchronous requests).
    memory_mode = settings.async_settle_handoff_mode == "memory" and not synchronous
    handoff: str | None = None
    if caught is None and isinstance(settlement_view, dict):
        if memory_mode and mem_row is not None:
            handoff = "memory"
        elif outbox_row is not None:
            handoff = "outbox"
        elif (auth_settled or legacy_auth_settled) and (res_row is None or res_settled):
            handoff = "sync"
    elif (
        caught is not None
        and memory_mode
        and mem_row is not None
        and not pre_had_mem
        and _strict_same(getattr(mem_row, "payload_hash", _MISSING), caller_payload_hash)
    ):
        handoff = "memory"
    elif (
        caught is not None
        and outbox_row is not None
        and not pre_had_outbox
        and "payload_hash" in outbox_row
        and _strict_same(outbox_row["payload_hash"], caller_payload_hash)
    ):
        handoff = "outbox"

    memory_newly_accepted = (
        memory is not None
        and auth_id is not None
        and not pre_had_mem
        and (
            handoff == "memory"
            or (caught is None and rendered.status_code == 202 and memory_mode)
        )
    )
    expected_new_key = (auth_id, kind) if memory_newly_accepted and auth_id is not None else None
    accept_low, accept_high = (
        mem_accept_bounds[expected_new_key]
        if expected_new_key is not None and expected_new_key in mem_accept_bounds
        else (pre_memory_clock, pre_memory_clock)
    )
    _async_v1_test_helpers.assert_memory_queue_preserved(
        pre_queue_snapshot, memory, case_id=case_id,
        expected_new_key=expected_new_key, expected_clock=accept_low, expected_clock_end=accept_high,
    )

    # Extract stored charge with exact types and presence; never coerce or fall back to response.
    # Leased authorizations intentionally claim their scope reservation at 0 (storage_gcp.py);
    # record the authoritative stored leased cost separately from the scope reservation amount.
    auth_row = db.gateway_authorizations.get(auth_id) if auth_id is not None and db is not None else None
    leased_charge: Any = (
        auth_row["finalized_cost_microdollars"]
        if is_leased and auth_settled and auth_row is not None and "finalized_cost_microdollars" in auth_row
        else _MISSING
    )
    scope_reservation_charge: Any = (
        res_row["actual_micro"]
        if is_leased and res_settled and res_row is not None and "actual_micro" in res_row
        else _MISSING
    )
    charge: Any = _MISSING
    if caught is None and isinstance(settlement_view, dict):
        if is_leased and auth_settled:
            charge = leased_charge
        elif not is_leased and res_settled:
            charge = res_row["actual_micro"] if res_row is not None and "actual_micro" in res_row else _MISSING
        elif mem_row is not None:
            charge = getattr(mem_row, "actual_cost_micro", _MISSING)
        elif outbox_row is not None:
            charge = outbox_row["actual_cost_micro"] if "actual_cost_micro" in outbox_row else _MISSING
    elif handoff == "memory" and mem_row is not None:
        charge = getattr(mem_row, "actual_cost_micro", _MISSING)
    elif handoff == "outbox" and outbox_row is not None:
        charge = outbox_row["actual_cost_micro"] if "actual_cost_micro" in outbox_row else _MISSING

    record: dict[str, Any] = {
        "id": case_id, "group": group, "status": rendered.status_code,
        "handoff": handoff, "booked_by": booked_by,
        **_encode_body_fields(body_obj),
        "body_raw_sha256": hashlib.sha256(raw_body_bytes).hexdigest(),
        "content_length": content_length,
    }
    for k, v in (
        ("content_type", content_type),
        ("charge", charge),
        ("leased_charge", leased_charge),
        ("scope_reservation_charge", scope_reservation_charge),
        ("settlement_status", settlement_status),
        ("stored_payload_hash", stored_payload_hash),
    ):
        if v is not _MISSING:
            record[k] = v
    if db is not None and getattr(db, "operational_analytics_outbox", None):
        activity_events, independent_activity = _partition_outbox_events(
            db.operational_analytics_outbox,
            pre_count=len(pre_activity),
            target_event_id=scope.gen_id,
            payload_id_key="generation_id",
            shard_fn=operational_analytics_shard,
            expected_kind="activity",
        )
    else:
        activity_events, independent_activity = [], []
    if db is not None and getattr(db, "analytics_outbox", None):
        benchmark_events, independent_benchmark = _partition_outbox_events(
            db.analytics_outbox,
            pre_count=len(pre_benchmark),
            target_event_id=scope.benchmark_id,
            payload_id_key="id",
            shard_fn=analytics_outbox_shard,
        )
    else:
        benchmark_events, independent_benchmark = [], []
    for k, v in (
        ("headers", extra_headers), ("count_calls", count_calls),
        ("activity_events", activity_events), ("benchmark_events", benchmark_events),
        ("followups", {fk: fv for fk, fv in followups.items() if fv}),
        ("front_door_requests", front_door_requests),
        ("front_door_decisions", front_door_decisions),
    ):
        if v:
            record[k] = v
    extracted_outbox = _extract_outbox_row(outbox_row)
    enqueued_outbox_row, replaced_outbox_rows, sibling_outbox_changes = _verify_outbox_transitions(
        commit_events, auth_id=auth_id, res_id=res_id, kind=kind,
        extracted_outbox=extracted_outbox, case_id=case_id,
        pre_outbox_rows=pre_outbox_rows, db=db, scope=scope,
    )
    replaced_generations, independent_generations, gen_missing_at_finalization = _collect_replaced_generations(
        commit_events, db=db, scope=scope,
        pre_gen_ids=frozenset(pre_generation_terminal_at), case_id=case_id,
    )
    independent_records: dict[str, Any] = {}
    if independent_generations:
        independent_records["generations"] = independent_generations
    if independent_activity:
        independent_records["activity_events"] = independent_activity
    if independent_benchmark:
        independent_records["benchmark_events"] = independent_benchmark
    for k, v in (
        ("memory_intent", _extract_memory_intent(mem_row)),
        ("outbox_row", extracted_outbox),
        ("enqueued_outbox_row", enqueued_outbox_row),
        ("replaced_outbox_rows", replaced_outbox_rows or None),
        ("sibling_outbox_changes", sibling_outbox_changes or None),
        ("authorization", auth_record), ("reservation", res_record),
        ("legacy_records", legacy_records),
        ("generation", _extract_generation(db, scope=scope)),
        ("generation_persisted_at_finalization", False if gen_missing_at_finalization else None),
        ("replaced_generations", replaced_generations or None),
        ("independent_records", independent_records or None),
        ("catalog_lifecycle", catalog_lifecycle),
    ):
        if v is not None:
            record[k] = v
    return _order_record(record)


def _setup_invoke(
    raw: bytes,
    *,
    runtime: Any,
    settings: Settings,
    kind: str = "settle",
    synchronous: bool = False,
    now: int = async_v1.NOW,
) -> tuple[Any | None, HTTPException | None]:
    with _pinned_wall_time(now), _observe_followups():
        return setup_invoke(raw, runtime=runtime, settings=settings, kind=kind, synchronous=synchronous, now=now)


@dataclass
class LookupInterleavingTrace:
    """Observed lookup, insertion, callback, enqueue, and apply counts for one interleaving fault."""

    lookup_count: int = 0
    miss_count: int = 0
    hit_count: int = 0
    enqueue_calls: int = 0
    inserted_after_lookup: int | None = None
    hit_callback_at_lookup: int | None = None
    post_enqueue_ran: bool = False
    apply_calls: int = 0


def _drain_complete_outbox_row(outbox: SpannerSettleOutbox, row: Any) -> None:
    """Complete one pending outbox row via real worker primitives with isolated follow-ups."""
    persisted = outbox.get(row.authorization_id, row.intent_kind)
    assert persisted is not None and persisted.status == "pending", persisted
    owner, lease_until = "drain", "2099-01-01T00:00:00Z"
    with _booking_actor("worker"), _observe_followups():
        assert outbox._claim_one(persisted, owner=owner, lease_until=lease_until) is True
        claimed = replace(persisted, lease_owner=owner, leased_until=lease_until)
        outcome = settle_outbox_apply.apply_frozen_settle(claimed)
        settle_outbox_drain.note_refill_after_apply(claimed, outcome)
        settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)


@contextmanager
def _interleave_outbox_lookup(
    insert_row: Any = None,
    *,
    after_miss: int | None = None,
    post_insert: Callable[[], None] | None = None,
    after_hit: int | None = None,
    on_hit: Callable[[Any], None] | None = None,
    after_enqueue: Callable[[Any, Any, float], None] | None = None,
) -> Iterator[LookupInterleavingTrace]:
    """Inject concurrent outbox writes after a miss, after a hit, or between enqueue and reconciliation."""
    trace = LookupInterleavingTrace()
    orig_get = SpannerSettleOutbox.get
    orig_enqueue = handler.enqueue
    orig_apply = settle_outbox_apply.apply_frozen_settle
    in_callback = [False]

    @contextmanager
    def _interleaved() -> Iterator[None]:
        in_callback[0] = True
        try:
            with _clear_booking_actor():
                yield
        finally:
            in_callback[0] = False

    def _wrapped_get(self: Any, authorization_id: str, intent_kind: str) -> Any:
        row = orig_get(self, authorization_id, intent_kind)
        if in_callback[0]:
            return row
        trace.lookup_count += 1
        if row is None:
            trace.miss_count += 1
            if (
                after_miss is not None
                and after_miss > 0
                and (insert_row is not None or post_insert is not None)
                and trace.miss_count == after_miss
                and trace.inserted_after_lookup is None
            ):
                with _interleaved():
                    if insert_row is not None:
                        with _independent_transaction():
                            orig_enqueue(handler.spanner_settle_outbox(), insert_row, handler.time.monotonic() + 2.0)
                    if post_insert is not None:
                        post_insert()
                trace.inserted_after_lookup = trace.lookup_count
        else:
            trace.hit_count += 1
            if (
                after_hit is not None
                and on_hit is not None
                and trace.hit_count == after_hit
                and trace.hit_callback_at_lookup is None
            ):
                with _interleaved():
                    on_hit(row)
                trace.hit_callback_at_lookup = trace.lookup_count
        return row

    def _wrapped_enqueue(outbox: Any, row: Any, deadline: float) -> None:
        if in_callback[0]:
            orig_enqueue(outbox, row, deadline)
            return
        trace.enqueue_calls += 1
        if after_miss == 0 and insert_row is not None and trace.inserted_after_lookup is None:
            with _interleaved():
                with _independent_transaction():
                    orig_enqueue(outbox, insert_row, deadline)
                if post_insert is not None:
                    post_insert()
            trace.inserted_after_lookup = trace.lookup_count
        orig_enqueue(outbox, row, deadline)
        if after_enqueue is not None and not trace.post_enqueue_ran:
            trace.post_enqueue_ran = True
            with _interleaved():
                after_enqueue(outbox, row, deadline)

    @functools.wraps(orig_apply)
    def _wrapped_apply(row: Any) -> Any:
        if not in_callback[0]:
            trace.apply_calls += 1
        return orig_apply(row)

    with (
        _patch_attr(SpannerSettleOutbox, "get", _wrapped_get),
        _patch_attr(handler, "enqueue", _wrapped_enqueue),
        _patch_attr(settle_outbox_apply, "apply_frozen_settle", _wrapped_apply),
    ):
        yield trace


def run_lookup_interleaving_fault(
    fault_id: str,
    *,
    commit_window_start: dt.datetime | None = None,
    runner: asyncio.Runner | None = None,
    record_id: str | None = None,
    post_insert: Callable[[SpannerSettleOutbox, Any], None] | None = None,
) -> tuple[dict[str, Any], LookupInterleavingTrace]:
    """Run one concurrent lookup-interleaving fault and return `(record, trace)`."""
    spec = async_v1_refused.LOOKUP_INTERLEAVING_BY_ID[fault_id]
    window_start = dt.datetime.now(dt.UTC) if commit_window_start is None else commit_window_start
    base_outbox = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={},
        fixture="outbox",
        tag="fault_replay:outbox_base",
    )
    diff_outbox = async_v1.build_case(
        raw_usage={"input_tokens": 200, "output_tokens": 50},
        observed={},
        fixture="outbox",
        tag="fault_replay:outbox_diff",
    )
    equal_cost_diff_outbox = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50, "reasoning_tokens": 1},
        observed={},
        fixture="outbox",
        tag="fault_replay:outbox_equal_cost_diff",
    )
    rt, stg = base_outbox.handler_runtime(), base_outbox.handler_settings()
    store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(base_outbox, runtime=rt, settings=stg)
    ins_cases: dict[str, async_v1.AsyncV1Case] = {
        "matching": base_outbox,
        "competing": diff_outbox,
        "competing_equal_cost": equal_cost_diff_outbox,
    }
    ins_case = ins_cases[spec.insertion]
    ins_parsed = handler.parse(ins_case.wire_bytes())
    insert_row = handler.intent(
        ins_parsed,
        handler.verify(ins_parsed, rt, "settle", async_v1.NOW),
        handler.price(ins_parsed),
    )
    if spec.insertion == "competing_equal_cost":
        base_parsed = handler.parse(base_outbox.wire_bytes())
        base_row = handler.intent(
            base_parsed,
            handler.verify(base_parsed, rt, "settle", async_v1.NOW),
            handler.price(base_parsed),
        )
        assert insert_row.actual_cost_micro == base_row.actual_cost_micro == 75
        assert insert_row.payload_hash != base_row.payload_hash
        assert ins_parsed.terminal.usage != base_parsed.terminal.usage
        assert insert_row.settle_body != base_row.settle_body
        assert insert_row.settle_body is not None and base_row.settle_body is not None
        assert json.loads(insert_row.settle_body)["reasoning_tokens"] == 1
        assert json.loads(base_row.settle_body)["reasoning_tokens"] == 0
    if spec.request_kind == "sync":
        raw, synchronous = base_outbox.wire_bytes(), True
    elif spec.request_kind == "sync_price_disagreement":
        raw, synchronous = async_v1_refused._mutate_retry_bytes(base_outbox, "price"), True
    elif spec.request_kind == "async":
        raw, synchronous = base_outbox.wire_bytes(), False
    else:
        raise ValueError(f"unsupported interleave request_kind: {spec.request_kind!r}")
    post_insert_cb = (
        (lambda: post_insert(handler.spanner_settle_outbox(), insert_row))
        if post_insert is not None
        else None
    )
    with (
        _observe_followups(),
        _interleave_outbox_lookup(insert_row, after_miss=spec.after_miss, post_insert=post_insert_cb) as trace,
    ):
        rec = _record_handle_call(
            case_id=fault_id if record_id is None else record_id, group="fault", raw=raw, kind="settle",
            runtime=rt, settings=stg, synchronous=synchronous, now=async_v1.NOW, store=store, db=db,
            commit_window_start=window_start, runner=runner,
        )
    assert trace.inserted_after_lookup == spec.after_miss, (fault_id, trace)
    return rec, trace


def _raiser(exc: Exception) -> Any:
    def _fn(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return _fn


@contextmanager
def _fail_txn_method(
    db: Any,
    method: Literal["execute_sql", "execute_update"],
    predicate: Callable[[str], bool],
    message: str,
    *,
    params_predicate: Callable[[Mapping[str, Any]], bool] | None = None,
    exc_factory: Callable[[str], Exception] = StoreUnavailable,
) -> Iterator[None]:
    """Raise `exc_factory(message)` when a fake transaction SQL or DML call matches predicates on `db`."""
    from tests.fakes.spanner import _FakeTransaction

    orig = getattr(_FakeTransaction, method)

    def _wrapped(self: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        params = kwargs.get("params") or {}
        if self.db is db and predicate(sql) and (params_predicate is None or params_predicate(params)):
            raise exc_factory(message)
        return orig(self, sql, *args, **kwargs)

    with _patch_attr(_FakeTransaction, method, _wrapped):
        yield


def _fail_txn_execute_sql(
    db: Any,
    predicate: Callable[[str], bool],
    message: str,
    *,
    params_predicate: Callable[[Mapping[str, Any]], bool] | None = None,
    exc_factory: Callable[[str], Exception] = StoreUnavailable,
) -> Any:
    """Raise `exc_factory(message)` when fake transaction execute_sql matches predicates on `db`."""
    return _fail_txn_method(
        db, "execute_sql", predicate, message, params_predicate=params_predicate, exc_factory=exc_factory,
    )


def _fail_txn_execute_update(
    db: Any,
    predicate: Callable[[str], bool],
    message: str,
    *,
    params_predicate: Callable[[Mapping[str, Any]], bool] | None = None,
    exc_factory: Callable[[str], Exception] = StoreUnavailable,
) -> Any:
    """Raise `exc_factory(message)` when fake transaction execute_update matches predicates on `db`."""
    return _fail_txn_method(
        db, "execute_update", predicate, message, params_predicate=params_predicate, exc_factory=exc_factory,
    )


def _is_principal_recovery_debit_update(sql: str) -> bool:
    return (
        sql.startswith("UPDATE tr_credit_balance SET total_credits=total_credits-@amount ")
        and "WHERE workspace_id=@ws AND shard=@shard" in sql
    )


def _is_unrecovered_payment_select(sql: str) -> bool:
    return (
        "FROM tr_trust_event" in sql
        and "kind='payment'" in sql
        and "unrecovered_micro>0" in sql
        and "ORDER BY occurred_at, event_id" in sql
    )


def _is_release_credit_update(sql: str) -> bool:
    return (
        "UPDATE tr_credit_balance SET reserved = reserved - @hold, total_usage = total_usage + @actual" in sql
        and "THEN RETURN" in sql
    )


def _is_lock_credit_release_update(sql: str) -> bool:
    return "UPDATE tr_credit_balance SET reserved = reserved, total_usage = total_usage" in sql


@dataclass(frozen=True)
class _FaultContext:
    """Shared fixtures, store seeders, and real-handler recording for deferred storage faults."""

    fault_id: str
    window_start: dt.datetime
    runner: asyncio.Runner | None
    base_mem: Any
    base_outbox: Any
    diff_outbox: Any
    outbox_raw: bytes

    def seed_outbox(self) -> tuple[Any, Any, Any, Settings]:
        rt, stg = self.base_outbox.handler_runtime(), self.base_outbox.handler_settings()
        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(self.base_outbox, runtime=rt, settings=stg)
        return store, db, rt, stg

    def accept_outbox(self) -> tuple[Any, Any, Any, Settings]:
        store, db, rt, stg = self.seed_outbox()
        with _swap_store(store):
            resp, exc = _setup_invoke(self.outbox_raw, runtime=rt, settings=stg)
            assert exc is None and resp is not None and resp.status_code == 202
        return store, db, rt, stg

    def record(
        self,
        raw: bytes,
        rt: Any,
        stg: Settings,
        store: Any,
        db: Any,
        *,
        kind: str = "settle",
        synchronous: bool = False,
        started: float | None = None,
        now: int = async_v1.NOW,
    ) -> dict[str, Any]:
        return _record_handle_call(
            case_id=self.fault_id, group="fault", raw=raw, kind=kind, runtime=rt, settings=stg,
            synchronous=synchronous, now=now, store=store, db=db, started=started,
            commit_window_start=self.window_start, runner=self.runner,
        )


def _stage_d_seed_kwargs(cand: Any, *, candidates: Sequence[Any] | None = None) -> dict[str, Any]:
    items = candidates if candidates is not None else (cand,)
    eps = tuple(
        async_v1.make_endpoint(
            prompt_convention=item.prompt_convention,
            prompt_price=item.rates.input_micro_per_million,
            completion_price=item.rates.output_micro_per_million,
            endpoint_id=item.endpoint_id,
            model_id=item.model_id,
            provider=item.provider,
        )
        for item in items
    )
    return {
        "pricing_snapshot": stage_d.canonical_pricing_snapshot(stage_d.endpoint_pricing_document(eps)),
        "stage_d_reason": "ok",
        "stage_d_prompt_tokens": 100,
        "stage_d_max_output_tokens": 100,
    }


def _record_leased_disposition_fault(fault_id: str, ctx: _FaultContext) -> dict[str, Any] | None:
    """Record leased front-door disposition and reaped-snapshot deferred storage faults."""
    if fault_id in (
        "finish_leased_undecided_at_60s_parks",
        "finish_leased_undecided_at_3h_boundary",
        "finish_leased_undecided_past_3h_errors",
        "finish_leased_settle_after_zero_settled_marks_done",
        "finish_leased_refund_after_zero_settled_marks_done",
        "finish_leased_refund_won_finalizes",
        "finish_leased_refund_won_preserves_prior_day_windows",
        "finish_leased_refund_closed_settled_parks",
        "finish_leased_settle_won_refund_parks",
        "finish_leased_settle_closed_refund_finalizes",
        "finish_leased_frontdoor_failed_parks_pending_row",
        "finish_leased_frontdoor_recorded_parks_pending_row",
        "finish_leased_frontdoor_recorded_then_worker_refunded",
        "finish_leased_frontdoor_recorded_past_3h_errors",
        "finish_leased_frontdoor_recorded_no_outbox_row",
        "finish_leased_typed_finalize_unavailable",
        "finish_leased_paid_settle_finalizes",
        "finish_leased_paid_settle_sharded_finalizes",
        "finish_leased_paid_settle_cache_refresh_uses_booking_shard",
        "finish_leased_settle_missing_shard_falls_back_to_shard_zero",
        "finish_leased_settle_closed_different_charge_finalizes",
        "finish_leased_settle_won_different_charge_finalizes",
        "finish_leased_settle_closed_released_finalizes",
        "finish_leased_settle_closed_pending_unknown_cost_parks",
        "finish_leased_settle_closed_reaped_snapshot_no_snapshot_finalizes",
        "finish_leased_stream_closed_reaped_snapshot_finalizes",
        "finish_leased_reaped_snapshot_retry",
        "finish_leased_reaped_snapshot_retry_sibling_lookup_unavailable",
    ):
        is_reaped_stream = fault_id in (
            "finish_leased_stream_closed_reaped_snapshot_finalizes",
            "finish_leased_reaped_snapshot_retry",
            "finish_leased_reaped_snapshot_retry_sibling_lookup_unavailable",
        )
        finalize_reap_in_setup = fault_id in (
            "finish_leased_reaped_snapshot_retry",
            "finish_leased_reaped_snapshot_retry_sibling_lookup_unavailable",
        )
        is_leased_refund = fault_id in (
            "finish_leased_refund_after_zero_settled_marks_done",
            "finish_leased_refund_won_finalizes",
            "finish_leased_refund_won_preserves_prior_day_windows",
            "finish_leased_refund_closed_settled_parks",
        )
        leased_kind = "refund" if is_leased_refund else "settle"
        leased_case = (
            async_v1.build_case(
                raw_usage={"input_tokens": 100, "output_tokens": 50},
                observed={"streamed": True},
                fixture="outbox",
                tag="fault_replay:outbox_leased_stream",
            )
            if is_reaped_stream
            else (
                async_v1.build_case(
                    raw_usage={"input_tokens": 0, "output_tokens": 0},
                    observed={},
                    kind="refund",
                    fixture="outbox",
                    tag="fault_replay:outbox_leased_refund",
                )
                if is_leased_refund
                else ctx.base_outbox
            )
        )
        leased_case_raw = leased_case.wire_bytes()
        rt = leased_case.handler_runtime()
        stg = async_v1_refused.make_settings(
            async_settle_handoff_mode="outbox",
            fastpath_pilot_workspaces=async_v1.WORKSPACE_ID,
            async_settle_fastpath_overlap_workspaces=async_v1.WORKSPACE_ID,
        )
        parsed = handler.parse(leased_case_raw)
        cand = parsed.snapshot.candidates[0]
        seed_kwargs: dict[str, Any] = _stage_d_seed_kwargs(cand) if is_reaped_stream else {}
        is_missing_shard = fault_id == "finish_leased_settle_missing_shard_falls_back_to_shard_zero"
        cache_clock = [0.0]

        def _reshard_down(st: Any, d: Any, ws: str) -> None:
            from trusted_router import storage_gcp_key_shard_admin

            st._write_entity("workspace", ws, storage_models.Workspace(id=ws, name="corpus", owner_user_id="owner-corpus-v1"))
            st.update_workspace(ws, billing_paused=True)
            _configure_sharded_leased_key(st, d, async_v1.KEY_ID, 16, clock=lambda: cache_clock[0])
            assert leased_key_usage_shard(async_v1.AUTH_ID, 16) == 6
            now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
            with _pinned_wall_time(async_v1.NOW), _patch_attr(storage_gcp_key_shard_admin, "utcnow", lambda: now_dt):
                reshard = storage_gcp_key_shard_admin.reshard_key_usage(st, async_v1.KEY_ID, 1, apply=True)
            assert reshard.ready is True and reshard.applied is True, reshard
            st.update_workspace(ws, billing_paused=False)
            assert (async_v1.KEY_ID, 6) not in d.typed[KEY_LIMIT_TABLE]
            assert d.typed[KEY_LIMIT_TABLE][(async_v1.KEY_ID, 0)]["day_start"] == spend_windows.window_floors(now_dt)["daily"]

        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
            leased_case, runtime=rt, settings=stg,
            fastpath_envelope="sealed-overlap", fastpath_end_of_life="2099-01-01T00:00:00Z",
            stage_d_boot_kid="boot-corpus-v1",
            before_authorize=_reshard_down if is_missing_shard else None,
            **seed_kwargs,
        )
        auth = store.get_gateway_authorization(async_v1.AUTH_ID)
        assert auth is not None and auth.fastpath_envelope == "sealed-overlap"
        assert auth.stage_d_boot_kid == "boot-corpus-v1"
        assert auth.credit_reservation_id == async_v1.RESERVATION_ID
        assert db.reservations[async_v1.RESERVATION_ID]["credit_reserved_micro"] == 0
        is_cache_refresh = fault_id == "finish_leased_paid_settle_cache_refresh_uses_booking_shard"
        if fault_id == "finish_leased_paid_settle_sharded_finalizes":
            _configure_sharded_leased_key(store, db, auth.key_hash, 16)
            assert leased_key_usage_shard(auth.id, 16) == 6
        if is_cache_refresh:
            _configure_sharded_leased_key(store, db, auth.key_hash, 1, clock=lambda: cache_clock[0])
            _partition_leased_key_rows(store, db, auth.key_hash, 16)
            assert leased_key_usage_shard(auth.id, 16) == 6
            cache_clock[0] = storage_gcp_leased_key_usage.CACHE_TTL_SECONDS + 1.0
        if fault_id == "finish_leased_refund_won_preserves_prior_day_windows":
            prior_floors = spend_windows.window_floors(
                dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC) - dt.timedelta(days=1),
            )
            db.typed[KEY_LIMIT_TABLE][(auth.key_hash, 0)].update(
                day_start=prior_floors["daily"],
                week_start=prior_floors["weekly"],
                month_start=prior_floors["monthly"],
            )
        projection = async_settle_service.snapshot_projection(
            authorization=auth, snapshot=parsed.snapshot, requested=parsed.observed,
            runtime=rt, settings=stg, now=async_v1.NOW,
        )
        assert projection.get("async_eligible") is True and isinstance(projection.get("settlement_ticket"), str), projection
        leased_body = {**leased_case.body, "settlement_ticket": projection["settlement_ticket"]}
        leased_raw = json.dumps(leased_body, separators=(",", ":")).encode("utf-8")
        if is_reaped_stream:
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
        skip_outbox_accept = fault_id == "finish_leased_frontdoor_recorded_no_outbox_row"
        if not skip_outbox_accept:
            with _swap_store(store):
                r_acc, e_acc = _setup_invoke(leased_raw, kind=leased_kind, runtime=rt, settings=stg, now=async_v1.NOW)
            assert e_acc is None and r_acc is not None and r_acc.status_code == 202, (fault_id, r_acc, e_acc)
        stream_snapshot: dict[str, Any] = {
            "counts": {
                "input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0, "price_tier_input_tokens": 0, "reasoning_tokens": 0,
            },
            "endpoint": cand.endpoint_id,
            "charge": 70,
        }
        if finalize_reap_in_setup:
            reap_fd = _make_front_door_client({
                "Status": "won", "Kind": "reap", "Charge": 70, "SnapshotSeq": 1, "Snapshot": stream_snapshot,
            })
            with (
                _swap_store(store),
                _pinned_wall_time(async_v1.NOW),
                _observe_followups(),
                _patch_attr(tr_config, "get_settings", lambda: stg),
                _patch_attr(internal_gateway, "_fastpath_front_door", lambda _settings: reap_fd),
            ):
                persisted = handler.spanner_settle_outbox().get(async_v1.AUTH_ID, "settle")
                assert persisted is not None and persisted.status == "pending", persisted
                reap_outcome = settle_outbox_apply.apply_frozen_settle(persisted)
            assert reap_outcome == settle_outbox_apply.ApplyOutcome.REAPED_SNAPSHOT, reap_outcome
            assert db.settle_outbox[(async_v1.AUTH_ID, "settle")]["status"] == "pending"
            reaped_auth = store.get_gateway_authorization(auth.id)
            assert reaped_auth is not None and reaped_auth.settled is True
            assert reaped_auth.finalization_outcome == "reaped_snapshot"
            assert reaped_auth.finalized_cost_microdollars == 70
        if fault_id in (
            "finish_leased_settle_after_zero_settled_marks_done",
            "finish_leased_refund_after_zero_settled_marks_done",
        ):
            with _swap_store(store), _pinned_wall_time(async_v1.NOW):
                finalized = store.typed_finalize_leased_result(
                    auth.id, success=False, actual_microdollars=0,
                    selected_usage_type=UsageType.CREDITS, authorization_snapshot=auth, mark_intent=None,
                )
            assert finalized is not None and finalized[0].finalized is True
        leased_age_offsets: dict[str, int] = {
            "finish_leased_undecided_at_60s_parks": 60,
            "finish_leased_undecided_at_3h_boundary": 10_800,
            "finish_leased_undecided_past_3h_errors": 10_801,
            "finish_leased_frontdoor_recorded_past_3h_errors": 10_801,
        }
        target_now = async_v1.NOW + leased_age_offsets.get(fault_id, 0)
        pinned_apply_dt = _pinned_dt_module(dt.datetime.fromtimestamp(target_now, dt.UTC))
        recorded_fd_answer: dict[str, Any] = {
            "Status": "recorded", "Kind": "", "Charge": 0, "Outcome": "", "Cost": 0, "CostKnown": False,
        }
        leased_fd_answers: dict[str, dict[str, Any]] = {
            "finish_leased_undecided_at_60s_parks": {
                "Status": "failed", "Kind": "", "Charge": 0, "Outcome": "", "Cost": 0, "CostKnown": False,
            },
            "finish_leased_frontdoor_failed_parks_pending_row": {
                "Status": "failed", "Kind": "", "Charge": 0, "Outcome": "", "Cost": 0, "CostKnown": False,
            },
            "finish_leased_frontdoor_recorded_parks_pending_row": dict(recorded_fd_answer),
            "finish_leased_frontdoor_recorded_then_worker_refunded": dict(recorded_fd_answer),
            "finish_leased_frontdoor_recorded_past_3h_errors": dict(recorded_fd_answer),
            "finish_leased_frontdoor_recorded_no_outbox_row": dict(recorded_fd_answer),
            "finish_leased_typed_finalize_unavailable": {
                "Status": "won", "Kind": "settle", "Charge": 75, "Outcome": "", "Cost": 0, "CostKnown": False,
            },
            "finish_leased_paid_settle_finalizes": {
                "Status": "won", "Kind": "settle", "Charge": 75, "Outcome": "", "Cost": 0, "CostKnown": False,
            },
            "finish_leased_paid_settle_sharded_finalizes": {
                "Status": "won", "Kind": "settle", "Charge": 75, "Outcome": "", "Cost": 0, "CostKnown": False,
            },
            "finish_leased_paid_settle_cache_refresh_uses_booking_shard": {
                "Status": "won", "Kind": "settle", "Charge": 75, "Outcome": "", "Cost": 0, "CostKnown": False,
            },
            "finish_leased_settle_missing_shard_falls_back_to_shard_zero": {
                "Status": "won", "Kind": "settle", "Charge": 75, "Outcome": "", "Cost": 0, "CostKnown": False,
            },
            "finish_leased_refund_won_finalizes": {
                "Status": "won", "Kind": "refund", "Charge": 0, "Outcome": "", "Cost": 0, "CostKnown": False,
            },
            "finish_leased_refund_won_preserves_prior_day_windows": {
                "Status": "won", "Kind": "refund", "Charge": 0, "Outcome": "", "Cost": 0, "CostKnown": False,
            },
            "finish_leased_refund_closed_settled_parks": {
                "Status": "settled", "Outcome": "settled", "CostKnown": True, "Cost": 70,
            },
            "finish_leased_settle_won_refund_parks": {
                "Status": "won", "Kind": "refund", "Charge": 0,
            },
            "finish_leased_settle_closed_refund_finalizes": {
                "Status": "settled", "Outcome": "refunded", "CostKnown": True, "Cost": 0,
            },
            "finish_leased_settle_closed_different_charge_finalizes": {
                "Status": "settled", "Outcome": "settled", "CostKnown": True, "Cost": 70,
            },
            "finish_leased_settle_won_different_charge_finalizes": {
                "Status": "won", "Kind": "settle", "Charge": 70, "Outcome": "", "Cost": 0, "CostKnown": False,
            },
            "finish_leased_settle_closed_released_finalizes": {
                "Status": "settled", "Outcome": "released", "CostKnown": True, "Cost": 0,
            },
            "finish_leased_settle_closed_pending_unknown_cost_parks": {
                "Status": "settled", "Outcome": "pending", "CostKnown": False, "Cost": 0,
            },
            "finish_leased_settle_closed_reaped_snapshot_no_snapshot_finalizes": {
                "Status": "settled", "Outcome": "reaped_snapshot", "CostKnown": True, "Cost": 0, "SnapshotSeq": 0,
            },
            "finish_leased_stream_closed_reaped_snapshot_finalizes": {
                "Status": "settled", "Outcome": "reaped_snapshot", "CostKnown": True, "Cost": 70,
                "SnapshotSeq": 1, "Snapshot": stream_snapshot,
            },
            "finish_leased_reaped_snapshot_retry": {
                "Status": "won", "Kind": "reap", "Charge": 70, "SnapshotSeq": 1, "Snapshot": stream_snapshot,
            },
            "finish_leased_reaped_snapshot_retry_sibling_lookup_unavailable": {
                "Status": "won", "Kind": "reap", "Charge": 70, "SnapshotSeq": 1, "Snapshot": stream_snapshot,
            },
        }
        if fault_id == "finish_leased_settle_closed_reaped_snapshot_no_snapshot_finalizes":
            db.now = dt.datetime.fromtimestamp(target_now, dt.UTC)
        fd_client: Any = (
            _make_front_door_client(leased_fd_answers[fault_id]) if fault_id in leased_fd_answers else None
        )
        finalize_ctx = (
            _patch_attr(type(store), "typed_finalize_leased_result", _raiser(StoreUnavailable("typed finalize leased unavailable")))
            if fault_id == "finish_leased_typed_finalize_unavailable"
            else nullcontext()
        )
        orig_outbox_get = SpannerSettleOutbox.get

        def _fail_leased_refund_get(self: Any, authorization_id: str, intent_kind: str) -> Any:
            if intent_kind == "refund":
                raise StoreUnavailable("sibling refund lookup unavailable")
            return orig_outbox_get(self, authorization_id, intent_kind)

        sibling_get_ctx = (
            _patch_attr(SpannerSettleOutbox, "get", _fail_leased_refund_get)
            if fault_id == "finish_leased_reaped_snapshot_retry_sibling_lookup_unavailable"
            else nullcontext()
        )
        refresh_ran = [0]

        @contextmanager
        def _deterministic_shard_refresh() -> Iterator[None]:
            pending_reads: list[Callable[[], None]] = []
            outer_thread = threading.Thread
            orig_cache_get = storage_gcp_leased_key_usage.LeasedKeyUsageShardCache.get

            def _maybe_capture_thread(*args: Any, **kwargs: Any) -> Any:
                if kwargs.get("name") == "leased-key-usage":
                    target = kwargs["target"]
                    t_args = kwargs.get("args", ())
                    return SimpleNamespace(start=lambda: pending_reads.append(lambda: target(*t_args)))
                return outer_thread(*args, **kwargs)

            def _sync_cache_get(self: Any, kh: str, loader: Callable[[], int]) -> int:
                # Run queued refresh after orig_cache_get chooses its return value, before returning it.
                val = orig_cache_get(self, kh, loader)
                while pending_reads:
                    pending_reads.pop(0)()
                    refresh_ran[0] += 1
                return val

            with (
                _patch_attr(threading, "Thread", _maybe_capture_thread),
                _patch_attr(storage_gcp_leased_key_usage.LeasedKeyUsageShardCache, "get", _sync_cache_get),
            ):
                yield

        refresh_ctx: Any = _deterministic_shard_refresh() if is_cache_refresh else nullcontext()
        worker_refund_ran = [0]
        orig_outbox_park = SpannerSettleOutbox.park

        def _worker_refund_after_park(self: Any, *args: Any, **kwargs: Any) -> bool:
            parked = bool(orig_outbox_park(self, *args, **kwargs))
            if parked and worker_refund_ran[0] == 0 and getattr(self, "_database", None) is db:
                assert db is not None
                worker_refund_ran[0] += 1
                ob_mid = db.settle_outbox[(async_v1.AUTH_ID, "settle")]
                assert ob_mid["status"] == "pending" and ob_mid["attempts"] == 0, ob_mid
                assert ob_mid["last_error"] == "fast path undecided", ob_mid
                with _clear_booking_actor(), _booking_actor("worker"):
                    fin = store.typed_finalize_leased_result(
                        auth.id, success=False, actual_microdollars=0,
                        selected_usage_type=UsageType.CREDITS, authorization_snapshot=auth, mark_intent=None,
                    )
                assert fin is not None and fin[0].finalized is True, fin
            return parked

        park_race_ctx: Any = (
            _patch_attr(SpannerSettleOutbox, "park", _worker_refund_after_park)
            if fault_id == "finish_leased_frontdoor_recorded_then_worker_refunded"
            else nullcontext()
        )
        with (
            _patch_attr(tr_config, "get_settings", lambda: stg),
            _patch_attr(internal_gateway, "_fastpath_front_door", lambda _settings: fd_client),
            _patch_attr(settle_outbox_apply, "dt", pinned_apply_dt),
            finalize_ctx,
            sibling_get_ctx,
            refresh_ctx,
            park_race_ctx,
        ):
            rec = ctx.record(leased_raw, rt, stg, store, db, kind=leased_kind, synchronous=True, now=target_now)
        if fault_id == "finish_leased_frontdoor_recorded_then_worker_refunded":
            assert worker_refund_ran[0] == 1, (fault_id, worker_refund_ran)
        if is_cache_refresh:
            assert refresh_ran[0] == 1, (fault_id, refresh_ran)
            assert _read_leased_key_shard_count(db, store, auth.key_hash) == 16
            assert db.typed[KEY_LIMIT_TABLE][(auth.key_hash, 0)]["usage"] == 75
            assert db.typed[KEY_LIMIT_TABLE][(auth.key_hash, 6)]["usage"] == 0
            assert storage_gcp_leased_key_usage._wait_for_idle_reads(0.0) is True
        if fault_id == "finish_leased_settle_missing_shard_falls_back_to_shard_zero":
            assert (auth.key_hash, 6) not in db.typed[KEY_LIMIT_TABLE]
            assert db.typed[KEY_LIMIT_TABLE][(auth.key_hash, 0)]["usage"] == 75
        return rec
    return None


def _record_credit_and_debt_fault(fault_id: str, ctx: _FaultContext) -> dict[str, Any] | None:
    """Record credit release shortfall, retry exhaustion, and credit debt transition faults."""
    if fault_id in (
        "finish_pending_row_credit_release_shortfall_errors",
        "finish_pending_row_credit_release_shortfall_exhausts_retries",
    ):
        store, db, rt, stg = ctx.accept_outbox()
        assert db.reservations[async_v1.RESERVATION_ID]["credit_reserved_micro"] == 75
        db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)]["reserved"] = 0
        retry_now = async_v1.NOW
        if fault_id == "finish_pending_row_credit_release_shortfall_exhausts_retries":
            for attempt in range(1, 8):
                with _swap_store(store), _pinned_wall_time(retry_now), _observe_followups():
                    r_try, e_try = _setup_invoke(
                        ctx.outbox_raw, runtime=rt, settings=stg, synchronous=True, now=retry_now,
                    )
                assert r_try is None and e_try is not None and e_try.status_code == 503, (attempt, r_try, e_try)
                ob_row = db.settle_outbox[(async_v1.AUTH_ID, "settle")]
                assert ob_row["status"] == "pending" and ob_row["attempts"] == attempt, (attempt, ob_row)
                next_iso = ob_row["next_attempt_at"]
                assert isinstance(next_iso, str), (attempt, ob_row)
                next_now = int(dt.datetime.fromisoformat(next_iso.replace("Z", "+00:00")).timestamp())
                assert next_now - retry_now == 2 ** (attempt - 1), (attempt, retry_now, next_now)
                retry_now = next_now
            assert retry_now == async_v1.NOW + 127, retry_now
        return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True, now=retry_now)
    if fault_id == "finish_pending_row_key_release_shortfall_errors":
        store, db, rt, stg = ctx.accept_outbox()
        assert db.reservations[async_v1.RESERVATION_ID]["key_reserved_micro"] == 75
        db.typed[KEY_LIMIT_TABLE][(async_v1.KEY_ID, 0)]["reserved"] = 0
        return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    if fault_id in (
        "finish_credit_overrun_marks_debt",
        "finish_credit_overrun_debt_read_unavailable",
        "finish_credit_overrun_two_shard_covers_from_donor",
        "finish_credit_overrun_three_shard_unequal_holds",
        "finish_credit_under_hold_clears_debt",
        "finish_credit_under_hold_payment_claim_recovery",
        "finish_credit_under_hold_payment_claim_partial_recovery",
        "finish_credit_under_hold_payment_claim_recovery_keeps_abuse_pause",
        "finish_credit_under_hold_payment_claim_recovery_abuse_during_lookup",
        "finish_credit_under_hold_payment_claim_recovery_keeps_doc_pause",
        "finish_credit_under_hold_payment_claim_recovery_prior_clock_ahead",
    ):
        is_recovery = fault_id == "finish_credit_under_hold_clears_debt"
        is_claim_recovery = fault_id.startswith("finish_credit_under_hold_payment_claim_")
        is_partial_claim = fault_id == "finish_credit_under_hold_payment_claim_partial_recovery"
        is_abuse_claim = fault_id == "finish_credit_under_hold_payment_claim_recovery_keeps_abuse_pause"
        is_abuse_during_lookup = fault_id == "finish_credit_under_hold_payment_claim_recovery_abuse_during_lookup"
        is_doc_claim = fault_id == "finish_credit_under_hold_payment_claim_recovery_keeps_doc_pause"
        is_prior_clock_ahead = fault_id == "finish_credit_under_hold_payment_claim_recovery_prior_clock_ahead"
        is_two_shard = fault_id == "finish_credit_overrun_two_shard_covers_from_donor"
        is_three_shard = fault_id == "finish_credit_overrun_three_shard_unequal_holds"
        debt_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            authorization_requirement=async_v1.AuthorizationRequirement(
                hold_relation=(
                    "default" if is_three_shard
                    else "under" if (is_recovery or is_claim_recovery) else "over"
                ),
            ),
            tag=(
                f"fault_replay:{fault_id.removeprefix('finish_')}"
                if is_claim_recovery and fault_id != "finish_credit_under_hold_payment_claim_recovery"
                else "fault_replay:credit_payment_claim_recovery" if is_claim_recovery
                else "fault_replay:credit_under_hold_debt" if is_recovery
                else "fault_replay:credit_overrun_three_shard" if is_three_shard
                else "fault_replay:credit_overrun_two_shard" if is_two_shard
                else "fault_replay:credit_overrun"
            ),
        )
        rt, stg = debt_case.handler_runtime(), debt_case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)

        def _seed_payment_credit(st: Any, d: Any, ws: str) -> None:
            st._write_entity(
                "workspace", ws,
                storage_models.Workspace(id=ws, name="corpus", owner_user_id="owner-corpus-v1"),
            )
            with d.batch() as batch:
                batch.insert_or_update(
                    table=CREDIT_BALANCE_TABLE,
                    columns=CREDIT_BALANCE_COLUMNS,
                    values=credit_balance_seed_rows(ws, 0, None, shard_count=1),
                )
            with _patch_attr(type(st), "_alert_unrecovered_principal", lambda *_a, **_kw: None):
                credited = st.credit_workspace_typed_direct(
                    ws, 76, "evt_payment_corpus_v1",
                    provenance=storage_models.CreditProvenance("checkout", "stripe", "pi_corpus_v1", now_dt),
                    payment_amount_microdollars=76, currency="usd",
                )
            assert credited is True

        store, db, claims = _async_v1_test_helpers.seed_open_reservation_for_case(
            debt_case, runtime=rt, settings=stg,
            credit_shard_count=3 if is_three_shard else 2 if is_two_shard else 1,
            initial_credits=222 if is_three_shard else 148 if is_two_shard else 0 if is_claim_recovery else 10**16,
            key_shard_count=3 if is_three_shard else 1,
            credit_shard_order=(1, 0, 2) if is_three_shard else None,
            key_shard_order=(2, 0, 1) if is_three_shard else None,
            credit_reservation=74 if is_three_shard else None,
            before_authorize=_seed_payment_credit if is_claim_recovery else None,
        )
        selected_credit_shard = 1 if is_three_shard else 0
        shard_row = db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, selected_credit_shard)]
        expected_hold = 76 if (is_recovery or is_claim_recovery) else 74
        assert shard_row["reserved"] == expected_hold
        assert db.reservations[async_v1.RESERVATION_ID]["credit_reserved_micro"] == expected_hold
        assert db.reservations[async_v1.RESERVATION_ID]["credit_shard"] == selected_credit_shard
        if is_three_shard:
            res_before = db.reservations[async_v1.RESERVATION_ID]
            assert res_before["key_shard"] == 2 and res_before["key_reserved_micro"] == 75
            for s in (0, 1, 2):
                row_s = db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, s)]
                assert row_s["total_credits"] == 74 and row_s["total_usage"] == 0
                assert row_s["reserved"] == (74 if s == 1 else 0)
                krow_s = db.typed[KEY_LIMIT_TABLE][(claims.key_id, s)]
                assert krow_s["reserved"] == (75 if s == 2 else 0)
        elif is_two_shard:
            donor_row = db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 1)]
            assert shard_row["total_credits"] == 74 and donor_row["total_credits"] == 74
            assert donor_row["reserved"] == 0 and donor_row["total_usage"] == 0
        elif is_claim_recovery:
            from trusted_router import storage_gcp

            adverse_amount = 2 if is_partial_claim else 1
            adverse_clock_ctx: Any = (
                _patch_attr(storage_gcp, "dt", _pinned_dt_module(now_dt + dt.timedelta(seconds=2)))
                if is_prior_clock_ahead
                else nullcontext()
            )
            with _patch_attr(type(store), "_alert_unrecovered_principal", lambda *_a, **_kw: None), adverse_clock_ctx:
                adverse = store.record_adverse_trust_event(
                    storage_models.AdverseTrustEvent(
                        event_id="evt_refund_corpus_v1",
                        provider="stripe",
                        kind="refund",
                        adverse_ref="re_corpus_v1",
                        original_payment_ref="pi_corpus_v1",
                        amount_micro=adverse_amount,
                        provider_subtype="charge.refund.updated",
                        lifecycle_status="succeeded",
                        occurred_at=now_dt,
                        provider_ordering_watermark="00000000000000000001:evt_refund_corpus_v1",
                        payload="{}",
                    ),
                )
            assert (
                adverse.outcome == "applied"
                and adverse.recovered_micro == 0
                and adverse.unrecovered_micro == adverse_amount
            ), adverse
            if is_abuse_claim:
                assert store.record_workspace_abuse_and_demote(
                    async_v1.WORKSPACE_ID,
                    abuse_ref="abuse-corpus-v1",
                    operator_identity="operator-corpus-v1",
                    reason="policy_abuse",
                ) is True
            elif is_doc_claim:
                updated_ws = store.update_workspace(async_v1.WORKSPACE_ID, billing_paused=True)
                assert updated_ws is not None and updated_ws.billing_paused is True
            shard_row = db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)]
            assert shard_row["total_credits"] == 76 and shard_row["reserved"] == 76
            expected_shard_causes = ["abuse", "principal_recovery"] if is_abuse_claim else ["principal_recovery"]
            expected_epoch = 2 if is_abuse_claim else 1
            assert shard_row["billing_pause_causes"] == expected_shard_causes and shard_row["pause_epoch"] == expected_epoch
            ws_before = store._read_entity("workspace", async_v1.WORKSPACE_ID, storage_models.Workspace)
            assert ws_before is not None and ws_before.billing_paused is True
            if is_prior_clock_ahead:
                assert shard_row["updated_at"] == now_dt + dt.timedelta(seconds=2)
        elif is_recovery:
            shard_row.update(total_credits=76, total_usage=1, in_debt=True)
        else:
            shard_row["total_credits"] = 74
        debt_ctx: Any = (
            _patch_attr(
                storage_gcp_credit_debt, "read_credit_rows",
                _raiser(StoreUnavailable("credit debt read unavailable")),
            )
            if fault_id == "finish_credit_overrun_debt_read_unavailable"
            else nullcontext()
        )
        release_clock_ctx: Any = (
            _patch_attr(storage_gcp_counter_dml, "datetime", _pinned_dt_module(now_dt).datetime)
            if is_prior_clock_ahead
            else nullcontext()
        )
        abuse_runs = [0]
        if is_abuse_during_lookup:
            def _demote_during_lookup() -> None:
                with _independent_transaction():
                    assert store.record_workspace_abuse_and_demote(
                        async_v1.WORKSPACE_ID,
                        abuse_ref="abuse-corpus-v1",
                        operator_identity="operator-corpus-v1",
                        reason="policy_abuse",
                    ) is True
                abuse_runs[0] += 1

            interleave_ctx: Any = _interleave_outbox_lookup(after_miss=1, post_insert=_demote_during_lookup)
        else:
            interleave_ctx = nullcontext()
        with debt_ctx, release_clock_ctx, interleave_ctx as abuse_trace:
            rec = ctx.record(debt_case.wire_bytes(), rt, stg, store, db, synchronous=True)
        if is_abuse_during_lookup:
            assert abuse_runs[0] == 1 and abuse_trace is not None and abuse_trace.inserted_after_lookup == 1, abuse_trace
        if is_prior_clock_ahead:
            assert db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)]["updated_at"] == now_dt
            assert db.rows[("workspace", async_v1.WORKSPACE_ID)].updated_at == now_dt
        return rec
    if fault_id in (
        "finish_credit_independent_checkout_topup_during_lookup",
        "finish_credit_independent_operator_grant_during_lookup",
    ):
        is_topup = fault_id == "finish_credit_independent_checkout_topup_during_lookup"
        credit_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}",
        )
        rt, stg = credit_case.handler_runtime(), credit_case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
            credit_case, runtime=rt, settings=stg, initial_credits=150,
        )
        assert db.reservations[async_v1.RESERVATION_ID]["credit_reserved_micro"] == 75
        assert db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)]["total_credits"] == 150
        credit_runs = [0]

        def _credit_during_lookup() -> None:
            with _independent_transaction(), _patch_attr(type(store), "_alert_unrecovered_principal", lambda *_a, **_kw: None):
                if is_topup:
                    assert store.credit_workspace_typed_direct(
                        async_v1.WORKSPACE_ID, 10, "evt_topup_lookup_corpus_v1",
                        provenance=storage_models.CreditProvenance("checkout", "stripe", "pi_topup_lookup_v1", now_dt),
                        payment_amount_microdollars=10, currency="usd",
                    ) is True
                else:
                    assert store.credit_workspace_typed_direct(
                        async_v1.WORKSPACE_ID, 10, "evt_grant_lookup_corpus_v1",
                        provenance=storage_models.CreditProvenance("grant", "operator", None, now_dt),
                    ) is True
            credit_runs[0] += 1

        with _interleave_outbox_lookup(after_miss=1, post_insert=_credit_during_lookup) as credit_trace:
            rec = ctx.record(credit_case.wire_bytes(), rt, stg, store, db, synchronous=True)
        assert credit_runs[0] == 1 and credit_trace.inserted_after_lookup == 1, credit_trace
        return rec
    if fault_id == "finish_credit_independent_other_auth_refund_during_lookup":
        credit_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            tag="fault_replay:credit_independent_other_auth_refund_during_lookup",
        )
        rt, stg = credit_case.handler_runtime(), credit_case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        store, db, claims = _async_v1_test_helpers.seed_open_reservation_for_case(
            credit_case, runtime=rt, settings=stg, initial_credits=150,
        )
        cand = handler.parse(credit_case.wire_bytes()).snapshot.candidates[0]
        other_auth_id = "auth-independent-refund-v1"
        with _swap_store(store), _pinned_wall_time(async_v1.NOW):
            out_o, other_auth = store.authorize_gateway_typed(
                workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
                authorization_id=other_auth_id, estimate=10, has_credit_candidate=True,
                reservation_usage_type="Credits", model_id=cand.model_id, provider=cand.provider,
                requested_model_id=cand.model_id, candidate_model_ids=[cand.model_id],
                region=claims.journal_region, endpoint_id=cand.endpoint_id,
                candidate_endpoint_ids=[cand.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
                app_id=None, tags=None, expires_at="2099-01-01T00:00:00Z", created_at=now_dt,
            )
        assert out_o == "accepted" and other_auth is not None and other_auth.credit_reservation_id is not None
        other_res_id = other_auth.credit_reservation_id
        assert db.reservations[async_v1.RESERVATION_ID]["credit_reserved_micro"] == 75
        assert db.reservations[other_res_id]["credit_reserved_micro"] == 10
        assert db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)]["reserved"] == 85
        refund_runs = [0]

        def _refund_other_during_lookup() -> None:
            refunded_other = replace(other_auth)
            refunded_other.record_finalization(
                success=False, actual_microdollars=0, selected_usage_type=UsageType.CREDITS, generation=None,
            )
            with _booking_actor("worker"):
                fin = store.typed_finalize_gateway(
                    reservation_id=other_res_id, authorization_id=other_auth.id,
                    success=False, actual_micro=0, settled_usage_type="Credits", now=now_dt,
                    authorization=refunded_other,
                    auth_body_settled=json.dumps(asdict(refunded_other), sort_keys=True, default=str),
                    generation_writes=[], generation=None,
                )
            assert fin["outcome"] == storage_gcp_authorize.SettleOutcome.SETTLED, fin
            refund_runs[0] += 1

        with _interleave_outbox_lookup(after_miss=1, post_insert=_refund_other_during_lookup) as refund_trace:
            rec = ctx.record(credit_case.wire_bytes(), rt, stg, store, db, synchronous=True)
        assert refund_runs[0] == 1 and refund_trace.inserted_after_lookup == 1, refund_trace
        other_auth_row = db.gateway_authorizations[other_auth_id]
        other_res_row = db.reservations[other_res_id]
        assert other_auth_row["settled"] is True and other_auth_row["finalization_outcome"] == "refunded"
        assert other_auth_row["finalized_cost_microdollars"] == 0
        assert other_res_row["settled"] is True and other_res_row["actual_micro"] == 0
        assert db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)]["reserved"] == 0
        return rec
    if fault_id in (
        "finish_credit_independent_other_auth_paid_settle_during_lookup",
        "finish_credit_independent_other_auth_paid_settle_after_async_enqueue",
    ):
        is_async_enqueue = fault_id == "finish_credit_independent_other_auth_paid_settle_after_async_enqueue"
        credit_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            fixture="outbox" if is_async_enqueue else None,
            mode="async" if is_async_enqueue else "sync",
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}",
        )
        rt, stg = credit_case.handler_runtime(), credit_case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        store, db, claims = _async_v1_test_helpers.seed_open_reservation_for_case(
            credit_case, runtime=rt, settings=stg, initial_credits=150,
        )
        cand = handler.parse(credit_case.wire_bytes()).snapshot.candidates[0]
        other_auth_id = (
            "auth-independent-paid-async-v1" if is_async_enqueue else "auth-independent-paid-v1"
        )
        other_nonce = "nonce-independent-paid-v1"
        with _swap_store(store), _pinned_wall_time(async_v1.NOW):
            out_o, other_auth = store.authorize_gateway_typed(
                workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
                authorization_id=other_auth_id, estimate=10, has_credit_candidate=True,
                reservation_usage_type="Credits", model_id=cand.model_id, provider=cand.provider,
                requested_model_id=cand.model_id, candidate_model_ids=[cand.model_id],
                region=claims.journal_region, endpoint_id=cand.endpoint_id,
                candidate_endpoint_ids=[cand.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
                app_id="", tags=None, expires_at="2099-01-01T00:00:00Z",
                invocation_nonce=other_nonce, created_at=now_dt,
            )
        assert out_o == "accepted" and other_auth is not None and other_auth.credit_reservation_id is not None
        other_res_id = other_auth.credit_reservation_id
        other_case = async_v1.build_case(
            raw_usage={"input_tokens": 10, "output_tokens": 10},
            observed={},
            mode="sync",
            authorization_id=other_auth_id,
            reservation_id=other_res_id,
            invocation_nonce=other_nonce,
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}_other",
        )
        other_parsed = handler.parse(other_case.wire_bytes())
        other_claims = handler.verify(other_parsed, rt, "settle", async_v1.NOW)
        other_cost = handler.price(other_parsed)
        assert other_cost == 10, other_cost
        other_row = handler.intent(other_parsed, other_claims, other_cost)
        paid_runs = [0]

        def _settle_other_paid() -> None:
            with _booking_actor("worker"), _observe_followups():
                outcome = settle_outbox_apply.apply_frozen_settle(other_row)
            assert outcome == settle_outbox_apply.ApplyOutcome.SETTLED_NOW, outcome
            paid_runs[0] += 1

        if is_async_enqueue:
            interleave_paid = _interleave_outbox_lookup(after_enqueue=lambda _ob, _row, _dl: _settle_other_paid())
        else:
            interleave_paid = _interleave_outbox_lookup(after_miss=1, post_insert=_settle_other_paid)
        with interleave_paid:
            rec = ctx.record(
                credit_case.wire_bytes(), rt, stg, store, db, synchronous=not is_async_enqueue,
            )
        assert paid_runs[0] == 1, paid_runs
        assert db.gateway_authorizations[other_auth_id]["settled"] is True
        assert db.reservations[other_res_id]["actual_micro"] == 10
        assert len(db.generation_records) == (1 if is_async_enqueue else 2)
        return rec
    if fault_id in (
        "finish_credit_independent_other_auth_app_markup_zero_during_lookup",
        "finish_credit_independent_other_auth_app_markup_500bps_during_lookup",
    ):
        bps = 500 if fault_id.endswith("500bps_during_lookup") else 0
        credit_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}",
        )
        rt, stg = credit_case.handler_runtime(), credit_case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        store, db, claims = _async_v1_test_helpers.seed_open_reservation_for_case(
            credit_case, runtime=rt, settings=stg, initial_credits=5_000_000,
        )
        cand = handler.parse(credit_case.wire_bytes()).snapshot.candidates[0]
        other_auth_id = f"auth-independent-app-markup-{bps}bps-v1"
        with _swap_store(store), _pinned_wall_time(async_v1.NOW):
            out_o, other_auth = store.authorize_gateway_typed(
                workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
                authorization_id=other_auth_id, estimate=1_000_000, has_credit_candidate=True,
                reservation_usage_type="Credits", model_id=cand.model_id, provider=cand.provider,
                requested_model_id=cand.model_id, candidate_model_ids=[cand.model_id],
                region=claims.journal_region, endpoint_id=cand.endpoint_id,
                candidate_endpoint_ids=[cand.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
                app_id="app-markup-corpus-v1", app_markup_basis_points=bps,
                app_owner_user_id="owner-app-markup-v1", tags=None,
                expires_at="2099-01-01T00:00:00Z", created_at=now_dt,
            )
            assert out_o == "accepted" and other_auth is not None and other_auth.credit_reservation_id is not None
            other_res_id = other_auth.credit_reservation_id
            other_row = storage_models.SettleOutboxRow(
                authorization_id=other_auth_id, intent_kind="settle", settle_origin="typed",
                actual_cost_micro=800_000, reservation_id=other_res_id,
                selected_endpoint_id=cand.endpoint_id, model_id=cand.model_id,
                selected_usage_type="Credits",
                settle_body=json.dumps({
                    "authorization_id": other_auth_id,
                    "actual_input_tokens": 100,
                    "actual_output_tokens": 50,
                    "request_id": f"req-{other_auth_id}",
                    "finish_reason": "stop",
                    "status": "success",
                    "streamed": False,
                    "elapsed_seconds": 1.0,
                    "selected_model": cand.model_id,
                    "selected_endpoint": cand.endpoint_id,
                }, sort_keys=True, separators=(",", ":")),
            )
            outbox = SpannerSettleOutbox(db, store._param_types)
            outbox.enqueue(other_row)
        drain_runs = [0]

        def _drain_other_app() -> None:
            _drain_complete_outbox_row(outbox, other_row)
            drain_runs[0] += 1

        with _interleave_outbox_lookup(after_miss=1, post_insert=_drain_other_app):
            rec = ctx.record(credit_case.wire_bytes(), rt, stg, store, db, synchronous=True)
        assert drain_runs[0] == 1, drain_runs
        assert db.gateway_authorizations[other_auth_id]["settled"] is True
        assert db.reservations[other_res_id]["actual_micro"] == 800_000
        assert db.settle_outbox[(other_auth_id, "settle")]["status"] == "done"
        expected_payout = 26_666 if bps == 500 else 0
        assert store.earnings_summary("owner-app-markup-v1")["total_earned"] == expected_payout
        return rec
    if fault_id in (
        "finish_credit_overrun_three_shard_exact_zero_sum",
        "finish_credit_refund_multi_shard_partial_repay",
        "finish_credit_under_hold_multi_shard_stays_in_debt",
        "finish_credit_under_hold_multi_shard_exact_repay_payment_read_unavailable",
        "finish_credit_under_hold_multi_shard_exits_debt_and_absorbs_claims",
        "finish_credit_under_hold_multi_shard_exits_debt_partial_claims",
    ):
        is_zero_sum = fault_id == "finish_credit_overrun_three_shard_exact_zero_sum"
        is_partial_repay = fault_id == "finish_credit_refund_multi_shard_partial_repay"
        is_stays_in_debt = fault_id == "finish_credit_under_hold_multi_shard_stays_in_debt"
        is_exact_repay_fault = fault_id == "finish_credit_under_hold_multi_shard_exact_repay_payment_read_unavailable"
        is_partial_claims = fault_id == "finish_credit_under_hold_multi_shard_exits_debt_partial_claims"
        needs_claims = not is_zero_sum and not is_partial_repay and not is_stays_in_debt and not is_exact_repay_fault
        op_kind = "refund" if is_partial_repay else "settle"
        case = async_v1.build_case(
            raw_usage={"input_tokens": 0, "output_tokens": 0} if is_partial_repay else {"input_tokens": 100, "output_tokens": 50},
            observed={},
            kind="refund" if is_partial_repay else "settle",
            mode="sync",
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}",
        )
        rt, stg = case.handler_runtime(), case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)

        def _seed_three_payments(st: Any, d: Any, ws: str) -> None:
            st._write_entity("workspace", ws, storage_models.Workspace(id=ws, name="corpus", owner_user_id="owner-corpus-v1"))
            with _patch_attr(type(st), "_alert_unrecovered_principal", lambda *_a, **_kw: None):
                for idx in (1, 2, 3):
                    assert st.credit_workspace_typed_direct(
                        ws, 110, f"evt_payment_ms_{idx}",
                        provenance=storage_models.CreditProvenance("checkout", "stripe", f"pi_ms_{idx}", now_dt),
                        payment_amount_microdollars=110, currency="usd",
                    ) is True

        target_shard = 1 if is_zero_sum else 2
        store, db, claims = _async_v1_test_helpers.seed_open_reservation_for_case(
            case, runtime=rt, settings=stg,
            credit_shard_count=3,
            initial_credits=0 if needs_claims else (225 if is_zero_sum else 456 if is_partial_repay else 330),
            credit_shard_order=(target_shard, 0, 2 if target_shard == 1 else 1),
            credit_reservation=74 if is_zero_sum else None,
            estimate_override=None if is_zero_sum else (75 if is_partial_repay else 100),
            include_byok_in_limit=not is_zero_sum,
            before_authorize=_seed_three_payments if needs_claims else None,
        )
        parsed = handler.parse(case.wire_bytes())
        cand = parsed.snapshot.candidates[0]
        holds_plan: tuple[tuple[int, int, int], ...] = (
            ((0, 75, 75), (1, 1, 1), (2, 74, 74)) if is_zero_sum
            else ((0, 150, 150), (1, 152, 162), (2, 77, 157)) if is_partial_repay
            else ((1, 110, 110), (2, 10, 10), (0, 110, 160)) if is_stays_in_debt
            else ((1, 110, 110), (2, 10, 10), (0, 110, 135)) if is_exact_repay_fault
            else ((1, 110, 110), (0, 110, 120), (2, 10, 14)) if not is_partial_claims
            else ((1, 110, 110), (2, 10, 10), (0, 110, 113))
        )
        setup_auths: list[tuple[Any, int]] = []
        with _swap_store(store), _pinned_wall_time(async_v1.NOW):
            for idx, (shard, hold, actual) in enumerate(holds_plan):
                cand_order = (shard, *(x for x in (0, 1, 2) if x != shard))
                with (
                    _patch_attr(type(store), "_credit_shard_candidates", lambda _s, _w, co=cand_order: co),
                    # Two of these holds each move credit between the shards. The cooldown between
                    # such moves is half a real second, which the second one would wait out.
                    _patch_attr(type(store), "_credit_rebalance_cooldown_allows", lambda _s, _w: True),
                ):
                    out_s, auth_s = store.authorize_gateway_typed(
                        workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
                        authorization_id=f"auth-setup-ms-{idx}", estimate=hold, has_credit_candidate=True,
                        reservation_usage_type="Credits", model_id=cand.model_id, provider=cand.provider,
                        requested_model_id=cand.model_id, candidate_model_ids=[cand.model_id],
                        region=claims.journal_region, endpoint_id=cand.endpoint_id,
                        candidate_endpoint_ids=[cand.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
                        app_id=None, tags=None, expires_at="2099-01-01T00:00:00Z", created_at=now_dt,
                    )
                assert out_s == "accepted" and auth_s is not None and auth_s.credit_reservation_id is not None
                setup_auths.append((auth_s, actual))
            for auth_s, actual in setup_auths:
                settled_s = replace(auth_s)
                settled_s.record_finalization(
                    success=True, actual_microdollars=actual, selected_usage_type=UsageType.CREDITS, generation=None,
                )
                fin = store.typed_finalize_gateway(
                    reservation_id=auth_s.credit_reservation_id, authorization_id=auth_s.id,
                    success=True, actual_micro=actual, settled_usage_type="Credits", now=now_dt,
                    authorization=settled_s, auth_body_settled=json.dumps(asdict(settled_s), sort_keys=True, default=str),
                    generation_writes=[], generation=None,
                )
                assert fin["outcome"] == storage_gcp_authorize.SettleOutcome.SETTLED, fin
        if needs_claims:
            claim_plan = ((1, 5), (2, 20), (3, 7)) if is_partial_claims else ((1, 3), (2, 5))
            with _patch_attr(type(store), "_alert_unrecovered_principal", lambda *_a, **_kw: None):
                for idx, amt in claim_plan:
                    adv = store.record_adverse_trust_event(storage_models.AdverseTrustEvent(
                        event_id=f"evt_refund_ms_{idx}", provider="stripe", kind="refund",
                        adverse_ref=f"re_ms_{idx}", original_payment_ref=f"pi_ms_{idx}",
                        amount_micro=amt, provider_subtype="charge.refund.updated", lifecycle_status="succeeded",
                        occurred_at=now_dt + dt.timedelta(seconds=idx - 1),
                        provider_ordering_watermark=f"0000000000000000000{idx}:evt_refund_ms_{idx}", payload="{}",
                    ))
                    assert adv.outcome == "applied" and adv.unrecovered_micro == amt, adv
        assert not db.generation_records
        if is_exact_repay_fault:
            rooms_before = [
                db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, s)]["total_credits"]
                - db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, s)]["total_usage"]
                - db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, s)]["reserved"]
                for s in (0, 1, 2)
            ]
            assert rooms_before == [-25, 0, 0], rooms_before
            assert db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 2)].get("in_debt") is True
            with _fail_txn_execute_sql(db, _is_unrecovered_payment_select, "payment read unavailable"):
                return ctx.record(case.wire_bytes(), rt, stg, store, db, kind=op_kind, synchronous=True)
        return ctx.record(case.wire_bytes(), rt, stg, store, db, kind=op_kind, synchronous=True)
    if fault_id in (
        "finish_sync_refund_sequential_with_pending_settle_sibling",
        "finish_sync_settle_overrun_with_pending_refund_sibling",
        "finish_sync_settle_overrun_with_pending_refund_sibling_debt_read_unavailable",
    ):
        is_refund = fault_id == "finish_sync_refund_sequential_with_pending_settle_sibling"
        is_debt_read_fault = fault_id == "finish_sync_settle_overrun_with_pending_refund_sibling_debt_read_unavailable"
        refund_case = async_v1.build_case(
            raw_usage={"input_tokens": 0, "output_tokens": 0}, observed={}, kind="refund",
            fixture="outbox", mode="async" if not is_refund else "sync",
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}_refund",
        )
        if is_refund:
            store, db, rt, stg = ctx.accept_outbox()
            rec = ctx.record(refund_case.wire_bytes(), rt, stg, store, db, kind="refund", synchronous=True)
            assert db.settle_outbox[(async_v1.AUTH_ID, "settle")]["status"] == "pending"
        else:
            settle_case = async_v1.build_case(
                raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync",
                fixture="outbox", authorization_requirement=async_v1.AuthorizationRequirement(hold_relation="over"),
                tag="fault_replay:sync_settle_overrun_pending_refund",
            )
            rt, stg = settle_case.handler_runtime(), settle_case.handler_settings()
            store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(settle_case, runtime=rt, settings=stg)
            with _swap_store(store):
                r_ref, e_ref = _setup_invoke(refund_case.wire_bytes(), kind="refund", runtime=rt, settings=stg, now=async_v1.NOW)
            assert e_ref is None and r_ref is not None and r_ref.status_code == 202
            overrun_fault_ctx: Any = (
                _fail_txn_execute_sql(
                    db,
                    lambda sql: sql == storage_gcp_credit_debt._READ_ROWS_SQL,
                    "all-credit-shards read unavailable",
                )
                if is_debt_read_fault
                else nullcontext()
            )
            with overrun_fault_ctx:
                rec = ctx.record(settle_case.wire_bytes(), rt, stg, store, db, synchronous=True)
            assert db.settle_outbox[(async_v1.AUTH_ID, "refund")]["status"] == "pending"
        assert db.gateway_authorizations[async_v1.AUTH_ID]["terminal_at"] is None
        assert db.reservations[async_v1.RESERVATION_ID]["terminal_at"] is None
        return rec
    if fault_id in (
        "finish_sync_settle_overrun_exact_zero_headroom_debt_read_unavailable",
        "finish_credit_overrun_already_marked_debt_read_unavailable",
    ):
        is_marked = fault_id == "finish_credit_overrun_already_marked_debt_read_unavailable"
        overrun_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            authorization_requirement=async_v1.AuthorizationRequirement(hold_relation="over"),
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}",
        )
        rt, stg = overrun_case.handler_runtime(), overrun_case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        store, db, claims = _async_v1_test_helpers.seed_open_reservation_for_case(
            overrun_case, runtime=rt, settings=stg, initial_credits=174 if is_marked else 75,
        )
        if is_marked:
            cand = handler.parse(overrun_case.wire_bytes()).snapshot.candidates[0]
            with _swap_store(store), _pinned_wall_time(async_v1.NOW):
                out_s, auth_s = store.authorize_gateway_typed(
                    workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
                    authorization_id="auth-setup-already-marked-0", estimate=100, has_credit_candidate=True,
                    reservation_usage_type="Credits", model_id=cand.model_id, provider=cand.provider,
                    requested_model_id=cand.model_id, candidate_model_ids=[cand.model_id],
                    region=claims.journal_region, endpoint_id=cand.endpoint_id,
                    candidate_endpoint_ids=[cand.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
                    app_id=None, tags=None, expires_at="2099-01-01T00:00:00Z", created_at=now_dt,
                )
                assert out_s == "accepted" and auth_s is not None and auth_s.credit_reservation_id is not None
                settled_s = replace(auth_s)
                settled_s.record_finalization(
                    success=True, actual_microdollars=101, selected_usage_type=UsageType.CREDITS, generation=None,
                )
                fin = store.typed_finalize_gateway(
                    reservation_id=auth_s.credit_reservation_id, authorization_id=auth_s.id,
                    success=True, actual_micro=101, settled_usage_type="Credits", now=now_dt,
                    authorization=settled_s, auth_body_settled=json.dumps(asdict(settled_s), sort_keys=True, default=str),
                    generation_writes=[], generation=None,
                )
                assert fin["outcome"] == storage_gcp_authorize.SettleOutcome.SETTLED, fin
            assert not db.generation_records
        cr0 = db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)]
        assert cr0["reserved"] == 74 and db.reservations[async_v1.RESERVATION_ID]["credit_reserved_micro"] == 74
        if is_marked:
            assert cr0["total_credits"] == 174 and cr0["total_usage"] == 101 and cr0.get("in_debt") is True, cr0
        else:
            assert cr0["total_credits"] == 75 and cr0["total_usage"] == 0 and not cr0.get("in_debt"), cr0
        with _fail_txn_execute_sql(
            db,
            lambda sql: sql == storage_gcp_credit_debt._READ_ROWS_SQL,
            "all-credit-shards read unavailable",
        ):
            return ctx.record(overrun_case.wire_bytes(), rt, stg, store, db, synchronous=True)
    if fault_id == "finish_credit_refund_unmarked_debt_read_and_debit_unavailable":
        refund_case = async_v1.build_case(
            raw_usage={"input_tokens": 0, "output_tokens": 0},
            observed={},
            kind="refund",
            mode="sync",
            tag="fault_replay:credit_refund_unmarked_debt_read_and_debit_unavailable",
        )
        rt, stg = refund_case.handler_runtime(), refund_case.handler_settings()
        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
            refund_case, runtime=rt, settings=stg, initial_credits=100, estimate_override=1,
        )
        cr0 = db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)]
        assert cr0["total_credits"] == 100 and cr0["reserved"] == 1 and not cr0.get("in_debt"), cr0
        assert not db.typed.get(_TRUST_EVENT_TABLE)
        with (
            _fail_txn_execute_sql(
                db,
                lambda sql: sql == storage_gcp_credit_debt._READ_ROWS_SQL,
                "all-credit-shards read unavailable",
            ),
            _fail_txn_execute_update(
                db,
                _is_principal_recovery_debit_update,
                "principal recovery debit unavailable",
            ),
        ):
            return ctx.record(refund_case.wire_bytes(), rt, stg, store, db, kind="refund", synchronous=True)
    if fault_id == "finish_sync_settle_speculative_zero_key_hold_current_windows_sequential_unavailable":
        spec_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            tag="fault_replay:sync_settle_speculative_zero_key_hold_current_windows",
        )
        rt, stg = spec_case.handler_runtime(), spec_case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        cand = handler.parse(spec_case.wire_bytes()).snapshot.candidates[0]
        store, db, claims = _async_v1_test_helpers.seed_open_reservation_for_case(
            spec_case, runtime=rt, settings=stg, initial_credits=1000,
            key_limit_microdollars=None, skip_key_limit=True,
        )
        with _swap_store(store), _pinned_wall_time(async_v1.NOW):
            out_s, auth_s = store.authorize_gateway_typed(
                workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
                authorization_id="auth-setup-current-win-0", estimate=1, has_credit_candidate=True,
                reservation_usage_type="Credits", model_id=cand.model_id, provider=cand.provider,
                requested_model_id=cand.model_id, candidate_model_ids=[cand.model_id],
                region=claims.journal_region, endpoint_id=cand.endpoint_id,
                candidate_endpoint_ids=[cand.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
                app_id=None, tags=None, expires_at="2099-01-01T00:00:00Z", created_at=now_dt,
                skip_key_limit=True,
            )
            assert out_s == "accepted" and auth_s is not None and auth_s.credit_reservation_id is not None
            settled_s = replace(auth_s)
            settled_s.record_finalization(
                success=True, actual_microdollars=1, selected_usage_type=UsageType.CREDITS, generation=None,
            )
            fin = store.typed_finalize_gateway(
                reservation_id=auth_s.credit_reservation_id, authorization_id=auth_s.id,
                success=True, actual_micro=1, settled_usage_type="Credits", now=now_dt,
                authorization=settled_s, auth_body_settled=json.dumps(asdict(settled_s), sort_keys=True, default=str),
                generation_writes=[], generation=None,
            )
            assert fin["outcome"] == storage_gcp_authorize.SettleOutcome.SETTLED, fin
        assert not db.generation_records
        floors = spend_windows.window_floors(now_dt)
        kr0 = db.typed[KEY_LIMIT_TABLE][(claims.key_id, 0)]
        res_before = db.reservations[async_v1.RESERVATION_ID]
        assert res_before["credit_reserved_micro"] == 75 and res_before["key_reserved_micro"] == 0, res_before
        assert kr0["usage"] == 1 and kr0["day_start"] == floors["daily"], kr0
        with _fail_txn_execute_sql(db, _is_release_credit_update, "sequential credit release unavailable"):
            return ctx.record(spec_case.wire_bytes(), rt, stg, store, db, synchronous=True)
    if fault_id in (
        "finish_sync_settle_speculative_under_hold_sequential_unavailable",
        "finish_sync_settle_speculative_zero_charge_sequential_unavailable",
        "finish_sync_refund_sequential_credit_release_unavailable",
    ):
        is_under = fault_id == "finish_sync_settle_speculative_under_hold_sequential_unavailable"
        is_refund_seq = fault_id == "finish_sync_refund_sequential_credit_release_unavailable"
        spec_kind: Literal["settle", "refund"] = "refund" if is_refund_seq else "settle"
        spec_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50} if is_under else {"input_tokens": 0, "output_tokens": 0},
            observed={},
            kind=spec_kind,
            mode="sync",
            authorization_requirement=async_v1.AuthorizationRequirement(
                hold_relation="under" if is_under else "default",
            ),
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}",
        )
        rt, stg = spec_case.handler_runtime(), spec_case.handler_settings()
        seed_kw: dict[str, Any] = {} if is_under else {"estimate_override": 1}
        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
            spec_case, runtime=rt, settings=stg, **seed_kw,
        )
        res_before = db.reservations[async_v1.RESERVATION_ID]
        expected_hold = 76 if is_under else 1
        assert res_before["credit_reserved_micro"] == expected_hold, res_before
        with _fail_txn_execute_sql(db, _is_release_credit_update, "sequential credit release unavailable"):
            return ctx.record(spec_case.wire_bytes(), rt, stg, store, db, kind=spec_kind, synchronous=True)
    if fault_id in (
        "finish_sync_settle_speculative_midnight_cross_sequential_unavailable",
        "finish_sync_settle_speculative_midnight_cross_retries_sequential",
    ):
        from tests.fakes.spanner import _FakeTransaction

        oct5_now = async_v1.NOW - 2
        oct6_now = async_v1.NOW - 1
        oct5_dt = dt.datetime.fromtimestamp(oct5_now, dt.UTC)
        oct6_dt = dt.datetime.fromtimestamp(oct6_now, dt.UTC)
        oct6_f = float(oct6_now)
        oct6_iso = oct6_dt.isoformat().replace("+00:00", "Z")
        mc = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            ticket_now=async_v1.NOW - 10,
            authorization_requirement=async_v1.AuthorizationRequirement(created_at_offset_seconds=10),
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}",
        )
        rt, stg = mc.handler_runtime(), mc.handler_settings()
        cand = handler.parse(mc.wire_bytes()).snapshot.candidates[0]
        store, db, claims = _async_v1_test_helpers.seed_open_reservation_for_case(
            mc, runtime=rt, settings=stg, initial_credits=1000,
        )
        with _swap_store(store), _pinned_wall_time(oct5_now):
            out_p, auth_p = store.authorize_gateway_typed(
                workspace_id=async_v1.WORKSPACE_ID, key_hash=claims.key_id,
                authorization_id="auth-setup-prior-day-0", estimate=1, has_credit_candidate=True,
                reservation_usage_type="Credits", model_id=cand.model_id, provider=cand.provider,
                requested_model_id=cand.model_id, candidate_model_ids=[cand.model_id],
                region=claims.journal_region, endpoint_id=cand.endpoint_id,
                candidate_endpoint_ids=[cand.endpoint_id], idempotency_key=None, idempotency_fingerprint=None,
                app_id=None, tags=None, expires_at="2099-01-01T00:00:00Z", created_at=oct5_dt,
            )
            assert out_p == "accepted" and auth_p is not None and auth_p.credit_reservation_id is not None
            settled_p = replace(auth_p)
            settled_p.record_finalization(
                success=True, actual_microdollars=1, selected_usage_type=UsageType.CREDITS, generation=None,
            )
            fin_p = store.typed_finalize_gateway(
                reservation_id=auth_p.credit_reservation_id, authorization_id=auth_p.id,
                success=True, actual_micro=1, settled_usage_type="Credits", now=oct5_dt,
                authorization=settled_p, auth_body_settled=json.dumps(asdict(settled_p), sort_keys=True, default=str),
                generation_writes=[], generation=None,
            )
            assert fin_p["outcome"] == storage_gcp_authorize.SettleOutcome.SETTLED, fin_p
        assert not db.generation_records
        kr_before = db.typed[KEY_LIMIT_TABLE][(claims.key_id, 0)]
        assert kr_before["usage"] == 1 and kr_before["day_usage"] == 1 and kr_before["reserved"] == 75, kr_before
        assert kr_before["day_start"] == spend_windows.window_floors(oct5_dt)["daily"], kr_before
        orig_batch_update = _FakeTransaction.batch_update
        advanced = [False]

        def _advance_across_midnight(self: Any, *args: Any, **kwargs: Any) -> Any:
            out = orig_batch_update(self, *args, **kwargs)
            if self.db is db and not advanced[0]:
                advanced[0] = True
                time.time = lambda: oct6_f
                storage_models.utcnow = lambda: oct6_dt
                spend_windows.utcnow = lambda: oct6_dt
                storage_gcp_authorize.utcnow = lambda: oct6_dt
                storage_gcp_async_settle._iso_now = lambda: oct6_iso
                storage_gcp_settle_outbox._iso_now = lambda: oct6_iso
                settle_outbox_drain.dt = _pinned_dt_module(oct6_dt)
            return out

        seq_fault_ctx: Any = (
            _fail_txn_execute_sql(db, _is_release_credit_update, "sequential credit release unavailable")
            if fault_id == "finish_sync_settle_speculative_midnight_cross_sequential_unavailable"
            else nullcontext()
        )
        with _patch_attr(_FakeTransaction, "batch_update", _advance_across_midnight), seq_fault_ctx:
            rec = ctx.record(mc.wire_bytes(), rt, stg, store, db, synchronous=True, now=oct5_now)
        assert advanced[0] is True, fault_id
        return rec
    if fault_id == "finish_sync_settle_speculative_fold_retention_second_batch_unavailable":
        from google.rpc import code_pb2
        from google.rpc.status_pb2 import Status

        from tests.fakes.spanner import _FakeTransaction

        spec_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            tag="fault_replay:sync_settle_fold_retention_second_batch_unavailable",
        )
        rt, stg = spec_case.handler_runtime(), spec_case.handler_settings()
        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(spec_case, runtime=rt, settings=stg)
        orig_batch_update = _FakeTransaction.batch_update
        per_txn_batches: dict[int, int] = {}

        def _fail_second_batch(self: Any, *args: Any, **kwargs: Any) -> Any:
            if self.db is db:
                key = id(self)
                count = per_txn_batches.get(key, 0) + 1
                per_txn_batches[key] = count
                if count >= 2:
                    return Status(code=code_pb2.UNAVAILABLE, message="retention batch unavailable"), []
            return orig_batch_update(self, *args, **kwargs)

        with _patch_attr(_FakeTransaction, "batch_update", _fail_second_batch):
            return ctx.record(spec_case.wire_bytes(), rt, stg, store, db, synchronous=True)
    if fault_id in (
        "finish_sync_settle_activity_outbox_disabled_leaves_retention_unarmed",
        "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback",
    ):
        is_legacy = fault_id == "finish_sync_settle_legacy_entity_authorization_typed_zero_fallback"
        spec_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}",
        )
        rt, stg = spec_case.handler_runtime(), spec_case.handler_settings()
        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
            spec_case,
            runtime=rt,
            settings=stg,
            before_authorize=(
                (lambda s, _d, _w: setattr(s, "request_record_write_mode", "legacy"))
                if is_legacy
                else None
            ),
        )
        if is_legacy:
            store.request_record_write_mode = "typed"
            assert async_v1.AUTH_ID not in db.gateway_authorizations
            assert ("gateway_authorization", async_v1.AUTH_ID) in db.rows
        else:
            store._operational_analytics_outbox = None
        return ctx.record(spec_case.wire_bytes(), rt, stg, store, db, synchronous=True)
    if fault_id == "finish_credit_under_hold_payment_claim_after_dispute_won_restore":
        case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, mode="sync",
            authorization_requirement=async_v1.AuthorizationRequirement(hold_relation="under"),
            tag="fault_replay:credit_claim_after_dispute_won_restore",
        )
        rt, stg = case.handler_runtime(), case.handler_settings()
        now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)

        def _seed_two_payments(st: Any, _d: Any, ws: str) -> None:
            st._write_entity("workspace", ws, storage_models.Workspace(id=ws, name="corpus", owner_user_id="owner-corpus-v1"))
            with _patch_attr(type(st), "_alert_unrecovered_principal", lambda *_a, **_kw: None):
                for pid, amt in (("1", 76), ("2", 10)):
                    assert st.credit_workspace_typed_direct(
                        ws, amt, f"evt_pay_dw_{pid}",
                        provenance=storage_models.CreditProvenance("checkout", "stripe", f"pi_dw_{pid}", now_dt),
                        payment_amount_microdollars=amt, currency="usd",
                    ) is True

        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
            case, runtime=rt, settings=stg, initial_credits=0, before_authorize=_seed_two_payments,
        )
        with _patch_attr(type(store), "_alert_unrecovered_principal", lambda *_a, **_kw: None):
            for eid, kind_ev, ref, pi, amt, sub, status_ev, wm in (
                ("evt_dw_1", "dispute", "dp_dw_1", "pi_dw_2", 10, "charge.dispute.created", "succeeded", "01:dp"),
                ("evt_dw_2", "refund", "re_dw_1", "pi_dw_1", 5, "charge.refund.updated", "succeeded", "02:re"),
                ("evt_dw_3", "dispute", "dp_dw_1", "pi_dw_2", 10, "charge.dispute.closed", "won", "03:won"),
            ):
                res_ev = store.record_adverse_trust_event(storage_models.AdverseTrustEvent(
                    event_id=eid, provider="stripe", kind=kind_ev, adverse_ref=ref, original_payment_ref=pi,
                    amount_micro=amt, provider_subtype=sub, lifecycle_status=status_ev,
                    occurred_at=now_dt, provider_ordering_watermark=wm, payload="{}",
                ))
                assert res_ev.outcome == "applied", (eid, res_ev)
        cr0 = db.typed[CREDIT_BALANCE_TABLE][(async_v1.WORKSPACE_ID, 0)]
        assert cr0["total_credits"] == 86 and cr0["reserved"] == 76 and not cr0.get("in_debt"), cr0
        return ctx.record(case.wire_bytes(), rt, stg, store, db, synchronous=True)
    if fault_id in (
        "finish_ordinary_settle_skip_key_limit_missing_shard",
        "finish_ordinary_settle_skip_key_limit_missing_shard_payment_read_unavailable",
        "finish_ordinary_refund_skip_key_limit_missing_shard",
        "finish_ordinary_refund_skip_key_limit_missing_shard_exists_read_unavailable",
    ):
        from trusted_router import storage_gcp_key_shard_admin

        is_refund = fault_id.startswith("finish_ordinary_refund_")
        is_payment_fault = fault_id.endswith("_payment_read_unavailable")
        is_exists_fault = fault_id.endswith("_exists_read_unavailable")
        op_kind_skip: Literal["settle", "refund"] = "refund" if is_refund else "settle"
        case = async_v1.build_case(
            raw_usage={"input_tokens": 0, "output_tokens": 0} if is_refund else {"input_tokens": 100, "output_tokens": 50},
            observed={}, kind=op_kind_skip, mode="sync",
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}",
        )
        rt, stg = case.handler_runtime(), case.handler_settings()
        prev_day = dt.datetime.fromtimestamp(async_v1.NOW - 86400, dt.UTC)
        prev_day_floor = spend_windows.window_floors(prev_day)["daily"]

        def _shrink_before_auth(st: Any, _d: Any, ws: str) -> None:
            st._write_entity("workspace", ws, storage_models.Workspace(id=ws, name="corpus", owner_user_id="owner-corpus-v1"))
            st.update_workspace(ws, billing_paused=True)
            with _pinned_wall_time(async_v1.NOW - 86400), _patch_attr(storage_gcp_key_shard_admin, "utcnow", lambda: prev_day):
                reshard = storage_gcp_key_shard_admin.reshard_key_usage(st, async_v1.KEY_ID, 1, apply=True)
            assert reshard.ready is True and reshard.applied is True, reshard
            st.update_workspace(ws, billing_paused=False)

        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
            case, runtime=rt, settings=stg, key_shard_count=16,
            key_shard_order=(6, *(s for s in range(16) if s != 6)),
            key_limit_microdollars=None, skip_key_limit=True,
            before_authorize=_shrink_before_auth,
        )
        res_before = db.reservations[async_v1.RESERVATION_ID]
        assert res_before["key_shard"] == 6 and res_before["key_reserved_micro"] == 0, res_before
        assert (async_v1.KEY_ID, 6) not in db.typed[KEY_LIMIT_TABLE]
        assert db.typed[KEY_LIMIT_TABLE][(async_v1.KEY_ID, 0)]["day_start"] == prev_day_floor
        skip_fault_ctx: Any = (
            _fail_txn_execute_sql(db, _is_unrecovered_payment_select, "payment read unavailable")
            if is_payment_fault
            else _fail_txn_execute_sql(
                db,
                lambda sql: sql == "SELECT 1 FROM tr_key_limit WHERE key_hash=@kh AND shard=@shard",
                "key limit existence read unavailable",
                params_predicate=lambda params: type(params.get("shard")) is int and params["shard"] == 6,
            )
            if is_exists_fault
            else nullcontext()
        )
        with skip_fault_ctx:
            rec = ctx.record(case.wire_bytes(), rt, stg, store, db, kind=op_kind_skip, synchronous=True)
        if not is_payment_fault and not is_exists_fault:
            if is_refund:
                assert db.typed[KEY_LIMIT_TABLE][(async_v1.KEY_ID, 0)]["day_start"] == prev_day_floor
            else:
                assert db.typed[KEY_LIMIT_TABLE][(async_v1.KEY_ID, 0)]["usage"] == 75
        return rec
    if fault_id in (
        "finish_sync_decide_zero_credit_hold_positive_charge",
        "finish_sync_decide_zero_credit_hold_zero_charge_lock_unavailable",
    ):
        is_zero_charge = fault_id == "finish_sync_decide_zero_credit_hold_zero_charge_lock_unavailable"
        ep = async_v1.make_endpoint(
            prompt_price=20_045,
            completion_price=0,
            model_id="decisionmodelsio/s1-fast",
            provider="decisionmodelsio",
            endpoint_id="decisionmodelsio/s1-fast@decisionmodelsio/prepaid",
        )
        case = async_v1.build_case(
            raw_usage={"input_tokens": 0, "output_tokens": 1} if is_zero_charge else {"input_tokens": 100, "output_tokens": 0},
            observed={"route_type": "decide"},
            endpoints=(ep,),
            mode="sync",
            tag=f"fault_replay:{fault_id.removeprefix('finish_')}",
        )
        rt = case.handler_runtime()
        stg = async_v1_refused.make_settings(async_settle_decide_route=True)
        parsed = handler.parse(case.wire_bytes())
        assert billing.evaluate(
            parsed.snapshot, ep.id, billing.RawUsage(input_tokens=0, output_tokens=1), parsed.observed,
        ).charge_micro == 0
        assert parsed.terminal.charge_micro == (0 if is_zero_charge else 2)
        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
            case, runtime=rt, settings=stg,
            estimate_override=0, allow_zero_estimate=True,
            stage_d_prompt_tokens=0, stage_d_max_output_tokens=1,
        )
        res_before = db.reservations[async_v1.RESERVATION_ID]
        assert res_before["credit_reserved_micro"] == 0 and res_before["key_reserved_micro"] == 0, res_before
        assert db.gateway_authorizations[async_v1.AUTH_ID]["estimated_microdollars"] == 0
        auth_before = store.get_gateway_authorization(async_v1.AUTH_ID)
        assert auth_before is not None
        proj = async_settle_service.snapshot_projection(
            authorization=auth_before, snapshot=parsed.snapshot, requested=parsed.observed,
            runtime=rt, settings=stg, now=async_v1.NOW,
        )
        assert proj.get("async_eligible") is True, proj
        lock_ctx: Any = (
            _fail_txn_execute_update(
                db, _is_lock_credit_release_update, "credit release lock unavailable", exc_factory=ServiceUnavailable,
            )
            if is_zero_charge
            else nullcontext()
        )
        with lock_ctx:
            return ctx.record(case.wire_bytes(), rt, stg, store, db, synchronous=True)
    return None


def _record_activity_repair_fault(fault_id: str, ctx: _FaultContext) -> dict[str, Any] | None:
    """Record post-booking activity repair and zero-cost repair-boundary faults."""
    if fault_id in ("finish_post_booking_activity_pending", "finish_post_booking_activity_repair_succeeds"):
        store, db, rt, stg = ctx.accept_outbox()
        store._operational_analytics_outbox = None
        fail_ctx: Any = (
            _patch_attr(
                SpannerOperationalAnalyticsOutbox,
                "enqueue_activity_tx",
                _raiser(StoreUnavailable("activity repair unavailable")),
            )
            if fault_id == "finish_post_booking_activity_pending"
            else nullcontext()
        )
        with fail_ctx:
            return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    if fault_id in (
        "finish_zero_cost_settle_after_refund_activity_repair_unavailable",
        "finish_zero_cost_settle_after_refund_sibling_lookup_unavailable",
    ):
        sc = async_v1_refused.prepare_replay_state_scenario(
            "outbox_sync_zero_cost_settle_after_refund_winner",
            seed_reservation=_async_v1_test_helpers.seed_open_reservation_for_case,
            invoke=_setup_invoke,
        )
        if fault_id == "finish_zero_cost_settle_after_refund_activity_repair_unavailable":
            zero_ctx: Any = _patch_attr(
                SpannerOperationalAnalyticsOutbox, "enqueue_activity_tx",
                _raiser(StoreUnavailable("activity repair unavailable")),
            )
        else:
            orig_get = SpannerSettleOutbox.get

            def _fail_zero_refund_get(self: Any, authorization_id: str, intent_kind: str) -> Any:
                if intent_kind == "refund":
                    raise StoreUnavailable("sibling refund lookup unavailable")
                return orig_get(self, authorization_id, intent_kind)

            zero_ctx = _patch_attr(SpannerSettleOutbox, "get", _fail_zero_refund_get)
        with zero_ctx:
            return _record_handle_call(
                case_id=fault_id, group="fault", raw=sc.raw, kind=sc.kind, runtime=sc.runtime,
                settings=sc.settings, synchronous=True, now=sc.now, store=sc.store, db=sc.db,
                commit_window_start=ctx.window_start, runner=ctx.runner,
            )
    activity_repair_targets: dict[str, int | None] = {
        "finish_activity_repair_at_6h_boundary": 6 * 60 * 60,
        "finish_activity_repair_past_6h_expired": 6 * 60 * 60 + 1,
        "finish_activity_repair_typed_outage_preserves_since_to_expiry": 6 * 60 * 60 + 1,
        "finish_activity_repair_future_since_clamped": 0,
        "finish_activity_repair_succeeds_resolves_pending": None,
        "finish_read_typed_reservation_unavailable": None,
    }
    if fault_id in activity_repair_targets:
        store, db, rt, stg = ctx.accept_outbox()
        repair_attempts = [0]

        def _unavailable_activity_repair(*_args: Any, **_kwargs: Any) -> Any:
            repair_attempts[0] += 1
            raise StoreUnavailable("activity repair unavailable")

        # Complete real frozen apply without resolving the outbox row.
        with _swap_store(store), _pinned_wall_time(async_v1.NOW), _observe_followups():
            outbox = handler.spanner_settle_outbox()
            persisted = outbox.get(async_v1.AUTH_ID, "settle")
            assert persisted is not None and persisted.status == "pending", persisted
            step2_outcome = settle_outbox_apply.apply_frozen_settle(persisted)
            assert step2_outcome == settle_outbox_apply.ApplyOutcome.SETTLED_NOW, step2_outcome
        assert db.reservations[async_v1.RESERVATION_ID]["settled"] is True
        assert db.settle_outbox[(async_v1.AUTH_ID, "settle")]["status"] == "pending"

        offset = activity_repair_targets[fault_id]
        if offset is None:
            read_ctx: Any = (
                _patch_attr(type(store), "read_typed_reservation", _raiser(StoreUnavailable("typed read unavailable")))
                if fault_id == "finish_read_typed_reservation_unavailable"
                else nullcontext()
            )
            with read_ctx:
                return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True, now=async_v1.NOW)

        # First synchronous retry with activity repair unavailable records the repair window start.
        step3_now = (
            async_v1.NOW + 3600 if fault_id == "finish_activity_repair_future_since_clamped" else async_v1.NOW
        )
        with (
            _swap_store(store),
            _patch_attr(SpannerOperationalAnalyticsOutbox, "enqueue_activity_tx", _unavailable_activity_repair),
        ):
            r3, e3 = _setup_invoke(ctx.outbox_raw, runtime=rt, settings=stg, synchronous=True, now=step3_now)
        assert e3 is None and r3 is not None and r3.status_code == 200, (fault_id, r3, e3)
        step3_iso = dt.datetime.fromtimestamp(step3_now, dt.UTC).isoformat().replace("+00:00", "Z")
        expected_since = f"{settle_outbox_apply._ACTIVITY_PARK_NOTE} since={step3_iso}"
        ob_after_step3 = db.settle_outbox[(async_v1.AUTH_ID, "settle")]
        assert ob_after_step3["status"] == "pending" and ob_after_step3["attempts"] == 0, ob_after_step3
        assert ob_after_step3["last_error"] == expected_since, ob_after_step3
        assert repair_attempts[0] == 1, (fault_id, repair_attempts)

        if fault_id == "finish_activity_repair_typed_outage_preserves_since_to_expiry":
            read_typed_calls = [0]

            def _unavailable_read_typed(*_args: Any, **_kwargs: Any) -> Any:
                read_typed_calls[0] += 1
                raise StoreUnavailable("typed reservation read unavailable")

            with (
                _swap_store(store),
                _patch_attr(type(store), "read_typed_reservation", _unavailable_read_typed),
            ):
                r_mid, e_mid = _setup_invoke(
                    ctx.outbox_raw, runtime=rt, settings=stg, synchronous=True,
                    now=async_v1.NOW + 5 * 60 * 60 + 59 * 60,
                )
            assert e_mid is None and r_mid is not None and r_mid.status_code == 200, (fault_id, r_mid, e_mid)
            assert read_typed_calls[0] == 1, (fault_id, read_typed_calls)
            ob_after_mid = db.settle_outbox[(async_v1.AUTH_ID, "settle")]
            assert ob_after_mid["status"] == "pending" and ob_after_mid["attempts"] == 0, ob_after_mid

        # Retry synchronously at or just past the six-hour boundary with repair still unavailable.
        target_now = async_v1.NOW + offset
        with _patch_attr(SpannerOperationalAnalyticsOutbox, "enqueue_activity_tx", _unavailable_activity_repair):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True, now=target_now)
        assert repair_attempts[0] == 2, (fault_id, repair_attempts)
        return rec
    return None


def _record_admission_health_fault(fault_id: str, ctx: _FaultContext) -> dict[str, Any] | None:
    """Record outbox and memory admission-cache and drain-health refresh faults."""
    if fault_id == "outbox_admission_refresh_health_expires_during_read":
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        clock_val, read_calls = [10.0], [0]
        rt.admission.clock = lambda: clock_val[0]
        rt.admission.entries.clear()
        rt.admission.health = DrainHealth(observed_at=5.125, p95_age_seconds=0.0)
        rt.admission.health_read = None

        def _advancing_read(_ws: str) -> Admission:
            read_calls[0] += 1
            clock_val[0] = 10.125
            return Admission(0, 2)

        rt.admission.read = _advancing_read
        with pinned_settle_handler_budgets(), _patch_attr(time, "monotonic", lambda: clock_val[0]):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, started=10.0)
        assert read_calls[0] == 1 and clock_val[0] == 10.125, (fault_id, read_calls, clock_val)
        return rec
    if fault_id == "outbox_admission_health_refresh_at_1s_boundary_unhealthy":
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        rt.admission.clock = lambda: 10.0
        rt.admission.wall_clock = lambda: async_v1.NOW
        rt.admission.health_read_at = 9.0
        rt.admission.health = DrainHealth(observed_at=9.0, p95_age_seconds=0.0)
        rt.admission.entries[async_v1.WORKSPACE_ID] = (10.0, Admission(0, 2))
        unhealthy_payload = async_v1.DrainHealthRecord(
            p50_age_seconds=2.0, p95_age_seconds=6.0, oldest_unresolved_age_seconds=7.0,
        ).to_dict()
        health_calls = [0]

        def _unhealthy_health_read() -> dict[str, Any]:
            health_calls[0] += 1
            return dict(unhealthy_payload)

        rt.admission.health_read = _unhealthy_health_read
        rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        assert health_calls[0] == 1, (fault_id, health_calls)
        return rec
    if fault_id == "outbox_admission_refresh_workspace_expires_during_health_read":
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        clock_val, health_calls = [10.0], [0]
        rt.admission.clock = lambda: clock_val[0]
        rt.admission.wall_clock = lambda: async_v1.NOW
        rt.admission.health_read_at = float("-inf")
        rt.admission.health = None
        rt.admission.entries.clear()
        rt.admission.entries[async_v1.WORKSPACE_ID] = (5.125, Admission(0, 2))
        healthy_payload = async_v1.DrainHealthRecord(
            p50_age_seconds=1.0, p95_age_seconds=4.0, oldest_unresolved_age_seconds=4.5,
        ).to_dict()

        def _advancing_health_read() -> dict[str, Any]:
            health_calls[0] += 1
            clock_val[0] = 10.125
            return dict(healthy_payload)

        rt.admission.health_read = _advancing_health_read
        with pinned_settle_handler_budgets(), _patch_attr(time, "monotonic", lambda: clock_val[0]):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, started=10.0)
        assert health_calls[0] == 1 and clock_val[0] == 10.125, (fault_id, health_calls, clock_val)
        return rec
    if fault_id in (
        "outbox_admission_health_refresh_subsecond_suppressed_after_failure",
        "outbox_admission_health_refresh_at_0s_suppressed",
    ):
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        rt.admission.clock = lambda: 10.0
        rt.admission.wall_clock = lambda: async_v1.NOW
        rt.admission.health_read_at = (
            10.0 if fault_id == "outbox_admission_health_refresh_at_0s_suppressed" else 9.125
        )
        rt.admission.health = None
        rt.admission.entries[async_v1.WORKSPACE_ID] = (10.0, Admission(0, 2))
        healthy_payload = async_v1.DrainHealthRecord(
            p50_age_seconds=1.0, p95_age_seconds=4.0, oldest_unresolved_age_seconds=4.5,
        ).to_dict()
        health_calls = [0]

        def _suppressed_health_read() -> dict[str, Any]:
            health_calls[0] += 1
            return dict(healthy_payload)

        rt.admission.health_read = _suppressed_health_read
        rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        assert health_calls[0] == 0 and rt.admission.health is None, (fault_id, health_calls, rt.admission.health)
        return rec
    if fault_id == "outbox_admission_health_refresh_clock_zero_accepted":
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        rt.admission.clock = lambda: 0.0
        rt.admission.wall_clock = lambda: async_v1.NOW
        rt.admission.health_read_at = float("-inf")
        rt.admission.health = None
        rt.admission.entries[async_v1.WORKSPACE_ID] = (0.0, Admission(0, 2))
        fresh_payload = async_v1.DrainHealthRecord(
            observed_at=async_v1.NOW, worker_heartbeat=async_v1.NOW,
            p50_age_seconds=0.0, p95_age_seconds=0.0, oldest_unresolved_age_seconds=0.0,
        ).to_dict()
        fresh_payload.update(backlog_count=0, sample_count=0, dead_count=0, frozen_micro=0)
        rt.admission.health_read = lambda: dict(fresh_payload)
        return ctx.record(ctx.outbox_raw, rt, stg, store, db)
    bad_admissions: dict[str, Any] = {
        "outbox_admission_negative_pending_rejected": Admission(-1, 2),
        "outbox_admission_bool_tier_rejected": Admission(0, True),
        "outbox_admission_bool_pending_rejected": Admission(True, 2),
    }
    if fault_id in bad_admissions:
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        rt.admission.clock = lambda: 10.0
        rt.admission.health = DrainHealth(observed_at=10.0, p95_age_seconds=0.0)
        rt.admission.health_read = None
        rt.admission.entries.clear()
        bad_val = bad_admissions[fault_id]
        rt.admission.read = lambda _ws: bad_val
        return ctx.record(ctx.outbox_raw, rt, stg, store, db)
    if fault_id == "outbox_admission_health_refresh_exact_4096_bytes_accepted" or fault_id.startswith(
        "outbox_admission_health_refresh_invalid_"
    ):
        is_exact_limit = fault_id == "outbox_admission_health_refresh_exact_4096_bytes_accepted"
        base_h = async_v1.DrainHealthRecord(
            observed_at=async_v1.NOW, worker_heartbeat=async_v1.NOW,
            p50_age_seconds=1.0, p95_age_seconds=2.0, oldest_unresolved_age_seconds=3.0,
        ).to_dict()
        base_h.update(backlog_count=1, sample_count=1, dead_count=0)
        if is_exact_limit:
            exact_h = {**base_h, "frozen_micro": 0}
            exact_h["frozen_micro"] = 10 ** (4096 - len(json.dumps(exact_h)))
            exact_body = json.dumps(exact_h)
            assert len(exact_body.encode("utf-8")) == 4096
            health_reader: Callable[[], Any] = lambda: parse_health_record(exact_body)  # noqa: E731
        else:
            suffix = fault_id.removeprefix("outbox_admission_health_refresh_invalid_")
            class _DictSub(dict[str, Any]):
                pass

            class _StrSub(str):
                pass

            invalid_payloads: dict[str, Any] = {
                "non_dict": ["not-a-dict"],
                "dict_subclass": _DictSub(base_h),
                "missing_key": {k: v for k, v in base_h.items() if k != "v"},
                "extra_key": {**base_h, "extra": 1},
                "bad_version": {**base_h, "v": 2},
                "bad_version_bool": {**base_h, "v": True},
                "bad_authority": {**base_h, "authority": "remote"},
                "bad_authority_int": {**base_h, "authority": _StrSub("local")},
                "bad_complete_bool": {**base_h, "complete": 1},
                "bad_int_bool": {**base_h, "dead_count": False},
                "bad_int_negative": {**base_h, "frozen_micro": -1},
                "bad_num_bool": {**base_h, "p50_age_seconds": False},
                "bad_num_nan": {**base_h, "p50_age_seconds": float("nan")},
                "bad_num_negative": {**base_h, "p50_age_seconds": -1.0},
                "heartbeat_before_observed": {**base_h, "worker_heartbeat": async_v1.NOW - 1},
                "p50_above_p95": {**base_h, "p50_age_seconds": 3.0, "p95_age_seconds": 2.0},
                "p95_above_oldest": {**base_h, "p95_age_seconds": 4.0, "oldest_unresolved_age_seconds": 3.0},
                "dead_above_backlog": {**base_h, "dead_count": 2},
                "backlog_ne_sample": {**base_h, "sample_count": 2},
                "zero_backlog_nonzero_age": {**base_h, "backlog_count": 0, "sample_count": 0},
                "oversize_json": {**base_h, "frozen_micro": 10**4000},
                "oversize_json_digits": {**base_h, "frozen_micro": 10**4500},
                "future_heartbeat": {**base_h, "worker_heartbeat": async_v1.NOW + 1},
                "stale_observed_at_5s": {**base_h, "observed_at": async_v1.NOW - 5, "worker_heartbeat": async_v1.NOW - 5},
            }
            payload = invalid_payloads[suffix]
            health_reader = lambda: payload  # noqa: E731
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        rt.admission.clock = lambda: 10.0
        rt.admission.wall_clock = lambda: async_v1.NOW
        rt.admission.health_read_at = float("-inf")
        rt.admission.health = None
        rt.admission.entries[async_v1.WORKSPACE_ID] = (10.0, Admission(0, 2))
        rt.admission.health_read = health_reader
        rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        if not is_exact_limit:
            assert rt.admission.health is None, (fault_id, rt.admission.health)
        return rec
    if fault_id == "outbox_admission_cache_full_entry_missing":
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        rt.admission.clock = lambda: 10.0
        rt.admission.health = DrainHealth(observed_at=10.0, p95_age_seconds=0.0)
        rt.admission.health_read = None
        rt.admission.entries.clear()
        for i in range(4096):
            rt.admission.entries[f"ws-fill-{i}"] = (10.0, Admission(0, 2))
        read_calls = [0]

        def _uncalled_ws_read(_ws: str) -> Admission:
            read_calls[0] += 1
            return Admission(0, 2)

        rt.admission.read = _uncalled_ws_read
        rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        assert read_calls[0] == 0 and len(rt.admission.entries) == 4096, (fault_id, read_calls)
        assert async_v1.WORKSPACE_ID not in rt.admission.entries
        return rec
    if fault_id == "outbox_admission_workspace_read_unavailable":
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        rt.admission.clock = lambda: 10.0
        rt.admission.health = DrainHealth(observed_at=10.0, p95_age_seconds=0.0)
        rt.admission.health_read = None
        rt.admission.entries.clear()
        read_calls = [0]

        def _unavailable_ws_read(_ws: str) -> Admission:
            read_calls[0] += 1
            raise StoreUnavailable("admission workspace read unavailable")

        rt.admission.read = _unavailable_ws_read
        rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        assert read_calls[0] == 1 and rt.admission.entries.get(async_v1.WORKSPACE_ID) == (10.0, None), (
            fault_id, read_calls, rt.admission.entries.get(async_v1.WORKSPACE_ID),
        )
        return rec
    if fault_id == "outbox_admission_health_refresh_incomplete_record":
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        rt.admission.clock = lambda: 10.0
        rt.admission.wall_clock = lambda: async_v1.NOW
        rt.admission.health_read_at = float("-inf")
        rt.admission.health = None
        rt.admission.entries[async_v1.WORKSPACE_ID] = (10.0, Admission(0, 2))
        incomplete_payload = async_v1.DrainHealthRecord(
            complete=False, p50_age_seconds=1.0, p95_age_seconds=4.0, oldest_unresolved_age_seconds=4.5,
        ).to_dict()
        assert parse_health_record(json.dumps(incomplete_payload)) == incomplete_payload
        health_calls = [0]

        def _incomplete_health_read() -> dict[str, Any]:
            health_calls[0] += 1
            return dict(incomplete_payload)

        rt.admission.health_read = _incomplete_health_read
        rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        assert health_calls[0] == 1 and rt.admission.health is None, (fault_id, health_calls, rt.admission.health)
        return rec
    if fault_id == "outbox_admission_health_refresh_clock_advances_during_read":
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        clock_val, health_calls = [10.0], [0]
        rt.admission.clock = lambda: clock_val[0]
        rt.admission.wall_clock = lambda: async_v1.NOW
        rt.admission.health_read_at = float("-inf")
        rt.admission.health = None
        rt.admission.entries[async_v1.WORKSPACE_ID] = (10.0, Admission(0, 2))
        healthy_payload = async_v1.DrainHealthRecord(
            observed_at=async_v1.NOW - 4.8,
            worker_heartbeat=async_v1.NOW,
            p50_age_seconds=1.0, p95_age_seconds=4.0, oldest_unresolved_age_seconds=4.5,
        ).to_dict()

        def _slow_health_read() -> dict[str, Any]:
            health_calls[0] += 1
            clock_val[0] = 10.25
            return dict(healthy_payload)

        rt.admission.health_read = _slow_health_read
        with pinned_settle_handler_budgets(), _patch_attr(time, "monotonic", lambda: clock_val[0]):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, started=10.0)
        assert health_calls[0] == 1 and clock_val[0] == 10.25, (fault_id, health_calls, clock_val)
        return rec
    if fault_id == "memory_admission_cached_only_skips_health_read":
        store, db = make_fake_store(request_record_write_mode="typed")
        rt, stg = ctx.base_mem.handler_runtime(), ctx.base_mem.handler_settings()
        assert rt.admission is not None
        rt.admission.clock = lambda: 10.0
        rt.admission.wall_clock = lambda: async_v1.NOW
        rt.admission.health_read_at = float("-inf")
        rt.admission.health = DrainHealth(observed_at=10.0, p95_age_seconds=0.0)
        rt.admission.entries[async_v1.WORKSPACE_ID] = (10.0, Admission(0, 2))
        health_calls = [0]

        def _unhealthy_if_called() -> dict[str, Any] | None:
            health_calls[0] += 1
            return None

        rt.admission.health_read = _unhealthy_if_called
        rec = ctx.record(ctx.base_mem.wire_bytes(), rt, stg, store, db)
        assert health_calls[0] == 0, (fault_id, health_calls)
        return rec
    if fault_id == "outbox_admission_cache_full_prunes_stale_entry":
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        rt.admission.clock = lambda: 10.0
        rt.admission.health = DrainHealth(observed_at=10.0, p95_age_seconds=0.0)
        rt.admission.health_read = None
        rt.admission.entries.clear()
        for i in range(4095):
            rt.admission.entries[f"ws-fill-{i}"] = (10.0, Admission(0, 2))
        rt.admission.entries["ws-stale-5s"] = (5.0, Admission(0, 2))
        read_calls = [0]

        def _read_after_prune(_ws: str) -> Admission:
            read_calls[0] += 1
            return Admission(0, 2)

        rt.admission.read = _read_after_prune
        rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        assert read_calls[0] == 1 and len(rt.admission.entries) == 4096, (fault_id, read_calls)
        assert "ws-stale-5s" not in rt.admission.entries and async_v1.WORKSPACE_ID in rt.admission.entries
        return rec
    if fault_id == "outbox_admission_full_cache_refresh_keeps_peer_demand":
        from trusted_router.services.async_settle_admission_refresh import AdmissionRefresher

        ws_a, ws_b = "ws-corpus-v1-peer-a", async_v1.WORKSPACE_ID
        case_a = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            fixture="outbox",
            workspace_id=ws_a,
            authorization_id="auth-corpus-v1-peer-a",
            reservation_id="res-corpus-v1-peer-a",
            tag="fault_replay:outbox_peer_a",
        )
        store, db, rt, _ = ctx.seed_outbox()
        stg = async_v1_refused.make_settings(
            async_settle_handoff_mode="outbox",
            async_settle_pilot_workspaces=f"{ws_a},{ws_b}",
        )
        store_a, _db_a, _ = _async_v1_test_helpers.seed_open_reservation_for_case(case_a, runtime=rt, settings=stg)
        cache = rt.admission
        assert cache is not None
        clock_val = [10.0]
        cache.clock = lambda: clock_val[0]
        cache.wall_clock = lambda: float(async_v1.NOW)
        cache.entries.clear()
        cache.evaluated_at.clear()
        cache.health = None
        cache.health_read_at = float("-inf")
        healthy_payload = async_v1.DrainHealthRecord(
            p50_age_seconds=0.0, p95_age_seconds=0.0, oldest_unresolved_age_seconds=0.0,
        ).to_dict()
        cache.health_read = lambda: dict(healthy_payload)
        tier2 = Admission(0, 2)
        read_fail = [False]

        def _read_ws(_ws: str) -> Admission:
            if read_fail[0]:
                raise StoreUnavailable("admission workspace read unavailable")
            return tier2

        cache.read = _read_ws
        cap = stg.async_settle_pilot_cap_micro
        assert cache.eligible(ws_a, cap) is True
        assert cache.eligible(ws_b, cap) is True
        clock_val[0] = 14.0
        for i in range(4094):
            assert cache.eligible(f"ws-fill-{i}", cap) is True
        assert len(cache.entries) == 4096
        clock_val[0] = 15.0
        with _swap_store(store_a):
            r_a, e_a = _setup_invoke(case_a.wire_bytes(), runtime=rt, settings=stg)
        assert e_a is None and r_a is not None and r_a.status_code == 202, (r_a, e_a)
        clock_val[0] = 15.1
        AdmissionRefresher(cache).refresh_once()
        clock_val[0] = 15.2
        read_fail[0] = True
        rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        assert len(db.settle_outbox) == (1 if rec["status"] == 202 else 0), (fault_id, rec["status"], db.settle_outbox)
        return rec
    if fault_id == "outbox_admission_stale_workspace_refreshes_at_5s":
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        rt.admission.clock = lambda: 10.0
        rt.admission.health = DrainHealth(observed_at=10.0, p95_age_seconds=0.0)
        rt.admission.health_read = None
        rt.admission.entries[async_v1.WORKSPACE_ID] = (5.0, Admission(0, 2))
        read_calls = [0]

        def _refresh_at_5s(_ws: str) -> Admission:
            read_calls[0] += 1
            return Admission(0, 2)

        rt.admission.read = _refresh_at_5s
        rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        assert read_calls[0] == 1 and rt.admission.entries[async_v1.WORKSPACE_ID] == (10.0, Admission(0, 2))
        return rec
    if fault_id in ("outbox_admission_lock_contended", "outbox_admission_ignores_installed_memory_queue"):
        store, db, rt, stg = ctx.seed_outbox()
        assert rt.admission is not None
        is_mem_ignored = fault_id == "outbox_admission_ignores_installed_memory_queue"
        acquire_calls: list[tuple[bool, float]] = []

        class _ContendedLock:
            def acquire(self, blocking: bool = True, timeout: float = -1.0) -> bool:
                acquire_calls.append((blocking, timeout))
                return is_mem_ignored and not blocking

            def release(self) -> None:
                if not is_mem_ignored:
                    raise AssertionError("release() called on unacquired admission lock")

        if is_mem_ignored:
            mem_rt, mem_stg = ctx.base_mem.handler_runtime(), ctx.base_mem.handler_settings()
            other_mem = async_v1.build_case(
                raw_usage={"input_tokens": 100, "output_tokens": 50},
                observed={},
                authorization_id="auth-other-mem-queue",
                tag="fault_replay:other_mem_queue",
            )
            with _swap_store(store):
                r0, e0 = _setup_invoke(other_mem.wire_bytes(), runtime=mem_rt, settings=mem_stg)
            assert e0 is None and r0 is not None and r0.status_code == 202
            assert isinstance(mem_rt.memory, MemoryHandoff)
            assert mem_rt.memory.pending(async_v1.WORKSPACE_ID) == 75
            rt.memory = mem_rt.memory
            rt.admission.entries[async_v1.WORKSPACE_ID] = (rt.admission.clock(), Admission(100_000, 1))
            rt.admission.lock = _ContendedLock()
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
            assert acquire_calls == [(True, 0.2), (False, -1.0)], (fault_id, acquire_calls)
            return rec

        read_calls = [0]

        def _uncalled_read(_ws: str) -> Admission:
            read_calls[0] += 1
            return Admission(0, 2)

        rt.admission.health = None
        rt.admission.health_read = None
        rt.admission.read = _uncalled_read
        rt.admission.lock = _ContendedLock()
        rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        assert acquire_calls == [(True, 0.2), (False, -1.0)] and read_calls[0] == 0, (
            fault_id, acquire_calls, read_calls,
        )
        return rec
    return None


def _record_outbox_row_fault(fault_id: str, ctx: _FaultContext) -> dict[str, Any] | None:
    """Record outbox enqueue, refill attachment, lookup interleaving, and row-integrity faults."""
    if fault_id == "outbox_reservation_unreadable":
        store, db, rt, stg = ctx.seed_outbox()
        db.reservations[async_v1.RESERVATION_ID]["settled"] = True
        with _patch_attr(handler, "typed_billing_store", lambda _store=None: None):
            return ctx.record(ctx.outbox_raw, rt, stg, store, db)
    if fault_id == "outbox_reservation_not_open_duplicate_race":
        store, db, rt, stg = ctx.accept_outbox()
        with (
            _patch_attr(handler, "enqueue", _raiser(ReservationNotOpen("raced reservation not open"))),
            _patch_attr(handler, "typed_billing_store", lambda _store=None: None),
        ):
            return ctx.record(ctx.outbox_raw, rt, stg, store, db)
    if fault_id in (
        "outbox_reservation_not_open_worker_settled",
        "outbox_enqueue_uncertain_commit_worker_settled",
    ):
        store, db, rt, stg = ctx.seed_outbox()
        is_rno = fault_id == "outbox_reservation_not_open_worker_settled"

        def _drain_and_fail(outbox: Any, row: Any, _deadline: float) -> None:
            _drain_complete_outbox_row(outbox, row)
            if is_rno:
                raise ReservationNotOpen("raced reservation not open after worker settlement")
            raise RuntimeError("lost commit reply after worker settlement")

        with pinned_settle_handler_budgets(), _interleave_outbox_lookup(after_enqueue=_drain_and_fail) as trace:
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        assert trace.post_enqueue_ran is True and trace.lookup_count == 1 and trace.hit_count == 1, (fault_id, trace)
        assert trace.enqueue_calls == (1 if is_rno else 2) and trace.apply_calls == 0, (fault_id, trace)
        return rec
    enqueue_errors: dict[str, Exception] = {
        "outbox_reservation_inconsistent_unsettled": ReservationNotOpen("raced reservation not open"),
        "outbox_already_exists_unresolved": FakeAlreadyExists("raced missing readback"),
        "outbox_enqueue_uncertain_commit": RuntimeError("uncertain commit"),
    }
    if fault_id in enqueue_errors:
        store, db, rt, stg = ctx.seed_outbox()
        with pinned_settle_handler_budgets(), _patch_attr(handler, "enqueue", _raiser(enqueue_errors[fault_id])):
            return ctx.record(ctx.outbox_raw, rt, stg, store, db)
    if fault_id in (
        "outbox_enqueue_uncertain_commit_retry_succeeds",
        "outbox_enqueue_uncertain_commit_lost_reply",
    ):
        store, db, rt, stg = ctx.seed_outbox()
        real_enqueue = handler.enqueue
        attempts: list[tuple[Any, dict[str, Any], float]] = []
        first_row_counts: list[int] = []

        def _frozen_inputs(row: Any) -> dict[str, Any]:
            return {
                "authorization_id": row.authorization_id,
                "intent_kind": row.intent_kind,
                "settle_origin": row.settle_origin,
                "reservation_id": row.reservation_id,
                "actual_cost_micro": row.actual_cost_micro,
                "selected_endpoint_id": row.selected_endpoint_id,
                "model_id": row.model_id,
                "selected_usage_type": row.selected_usage_type,
                "settle_body": row.settle_body,
                "async_version": row.async_version,
                "workspace_id": row.workspace_id,
                "snapshot_hash": row.snapshot_hash,
                "payload_hash": row.payload_hash,
                "auto_refill_workspace_id": row.auto_refill_workspace_id,
            }

        def _injected_enqueue(outbox: Any, row: Any, deadline: float) -> None:
            attempts.append((outbox, _frozen_inputs(row), deadline))
            if len(attempts) == 1:
                first_row_counts.append(len(db.settle_outbox))
                if fault_id == "outbox_enqueue_uncertain_commit_retry_succeeds":
                    raise RuntimeError("uncertain commit before write")
                real_enqueue(outbox, row, deadline)
                first_row_counts.append(len(db.settle_outbox))
                raise RuntimeError("lost commit reply")
            real_enqueue(outbox, row, deadline)

        with pinned_settle_handler_budgets(), _patch_attr(handler, "enqueue", _injected_enqueue):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db)
        # Assert outside production exception handling so no mismatch can be caught by retry recovery.
        assert len(attempts) == 2, (fault_id, len(attempts))
        expected_counts = [0] if fault_id == "outbox_enqueue_uncertain_commit_retry_succeeds" else [0, 1]
        assert first_row_counts == expected_counts, (fault_id, first_row_counts)
        first_outbox, first_inputs, first_deadline = attempts[0]
        second_outbox, second_inputs, second_deadline = attempts[1]
        assert first_outbox is second_outbox, (fault_id, "retry used different outbox instance")
        assert _strict_same(first_deadline, second_deadline), (fault_id, first_deadline, second_deadline)
        assert set(first_inputs) == set(second_inputs), (fault_id, first_inputs, second_inputs)
        for field_name in first_inputs:
            assert _strict_same(first_inputs[field_name], second_inputs[field_name]), (
                fault_id, field_name, first_inputs[field_name], second_inputs[field_name],
            )
        assert len(db.settle_outbox) == 1, (fault_id, len(db.settle_outbox))
        return rec
    commit_elapsed_targets: dict[str, float] = {
        "outbox_enqueue_commit_elapsed_499ms": 0.499,
        "outbox_enqueue_commit_elapsed_500ms": 0.500,
        "outbox_enqueue_commit_elapsed_501ms": 0.501,
    }
    if fault_id in commit_elapsed_targets:
        store, db, rt, stg = ctx.seed_outbox()
        clock_val = [10.0]
        elapsed = commit_elapsed_targets[fault_id]
        real_run_in_tx = db.run_in_transaction
        commit_calls = [0]

        def _commit_and_advance(*args: Any, **kwargs: Any) -> Any:
            result = real_run_in_tx(*args, **kwargs)
            commit_calls[0] += 1
            clock_val[0] = 10.0 + elapsed
            return result

        with (
            pinned_settle_handler_budgets(),
            _patch_attr(time, "monotonic", lambda: clock_val[0]),
            _patch_attr(db, "run_in_transaction", _commit_and_advance),
        ):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, started=10.0)
        assert commit_calls[0] == 1, (fault_id, commit_calls)
        return rec
    if fault_id == "outbox_enqueue_uncertain_commit_deadline_competing_conflict":
        store, db, rt, stg = ctx.seed_outbox()
        dp = handler.parse(ctx.diff_outbox.wire_bytes())
        competing_row = handler.intent(dp, handler.verify(dp, rt, "settle", async_v1.NOW), handler.price(dp))
        assert competing_row.actual_cost_micro == 125
        clock_val, real_enqueue, calls = [10.0], handler.enqueue, [0]

        def _commit_competing_and_expire(outbox: Any, _row: Any, deadline: float) -> None:
            calls[0] += 1
            with _independent_transaction():
                real_enqueue(outbox, competing_row, deadline)
            clock_val[0] = 10.5
            raise RuntimeError("uncertain outcome at deadline")

        with (
            pinned_settle_handler_budgets(),
            _patch_attr(time, "monotonic", lambda: clock_val[0]),
            _patch_attr(handler, "enqueue", _commit_competing_and_expire),
        ):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, started=10.0)
        assert calls[0] == 1, (fault_id, calls)
        return rec
    if fault_id == "outbox_enqueue_uncertain_commit_deadline_during_auth_read":
        store, db, rt, stg = ctx.seed_outbox()
        clock_val, real_enqueue = [10.0], handler.enqueue
        store_cls = type(store)
        orig_get_auth = store_cls.get_gateway_authorization
        enqueue_calls, auth_reads = [0], [0]

        def _commit_and_lose_reply(outbox: Any, row: Any, deadline: float) -> None:
            enqueue_calls[0] += 1
            if enqueue_calls[0] == 1:
                real_enqueue(outbox, row, deadline)
                clock_val[0] = 10.499
                raise RuntimeError("lost commit reply at 499ms")
            real_enqueue(outbox, row, deadline)

        def _advancing_get_auth(self: Any, authorization_id: str) -> Any:
            auth_obj = orig_get_auth(self, authorization_id)
            if self is store and authorization_id == async_v1.AUTH_ID:
                auth_reads[0] += 1
                clock_val[0] = 10.5
            return auth_obj

        with (
            pinned_settle_handler_budgets(),
            _patch_attr(time, "monotonic", lambda: clock_val[0]),
            _patch_attr(handler, "enqueue", _commit_and_lose_reply),
            _patch_attr(store_cls, "get_gateway_authorization", _advancing_get_auth),
        ):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, started=10.0)
        assert enqueue_calls[0] == 2 and auth_reads[0] == 1 and clock_val[0] == 10.5, (
            fault_id, enqueue_calls, auth_reads, clock_val,
        )
        return rec
    if fault_id in ("outbox_already_exists_duplicate_race", "outbox_already_exists_conflict_race"):
        store, db, rt, stg = ctx.seed_outbox()
        real_enqueue, winner_row = handler.enqueue, None
        if fault_id == "outbox_already_exists_conflict_race":
            dp = handler.parse(ctx.diff_outbox.wire_bytes())
            winner_row = handler.intent(dp, handler.verify(dp, rt, "settle", async_v1.NOW), handler.price(dp))

        def _race_insert(outbox: Any, row: Any, deadline: float) -> None:
            with _independent_transaction():
                real_enqueue(outbox, row if winner_row is None else winner_row, deadline)
            raise FakeAlreadyExists("raced insert")

        with _patch_attr(handler, "enqueue", _race_insert):
            return ctx.record(ctx.outbox_raw, rt, stg, store, db)
    if fault_id == "finish_attach_missing_refill_failed":
        store, db, rt, _stg = ctx.accept_outbox()
        internal_stg = async_v1_refused.make_settings(async_settle_handoff_mode="outbox", service_surface="internal")
        with _patch_attr(SpannerSettleOutbox, "attach_auto_refill", _raiser(RuntimeError("attach_auto_refill failed"))):
            return ctx.record(ctx.outbox_raw, rt, internal_stg, store, db, synchronous=True)
    if fault_id == "finish_attach_missing_refill_concurrent_race":
        store, db, rt, _stg = ctx.accept_outbox()
        internal_stg = async_v1_refused.make_settings(async_settle_handoff_mode="outbox", service_surface="internal")
        orig_attach = SpannerSettleOutbox.attach_auto_refill
        orig_get_refill = SpannerSettleOutbox.get_auto_refill
        raced, get_calls = [False], [0]

        def _raced_attach(
            self: Any, authorization_id: str, workspace_id: str, *, initial_delay_seconds: int = 0,
        ) -> bool:
            if not raced[0]:
                raced[0] = True
                assert orig_attach(
                    self, authorization_id, workspace_id, initial_delay_seconds=initial_delay_seconds,
                ) is True
            return orig_attach(
                self, authorization_id, workspace_id, initial_delay_seconds=initial_delay_seconds,
            )

        def _counting_get_refill(self: Any, authorization_id: str) -> Any:
            get_calls[0] += 1
            return orig_get_refill(self, authorization_id)

        with (
            _patch_attr(SpannerSettleOutbox, "attach_auto_refill", _raced_attach),
            _patch_attr(SpannerSettleOutbox, "get_auto_refill", _counting_get_refill),
        ):
            rec = ctx.record(ctx.outbox_raw, rt, internal_stg, store, db, synchronous=True)
        assert raced[0] is True and get_calls[0] == 1, (fault_id, raced, get_calls)
        return rec
    if fault_id == "finish_done_row_unreadable":
        store, db, rt, stg = ctx.accept_outbox()
        db.settle_outbox[(async_v1.AUTH_ID, "settle")]["status"] = "done"
        return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    if fault_id == "finish_post_apply_conflicting_readback":
        rec, trace = run_lookup_interleaving_fault(
            "lookup_interleave_sync_after_3_competing",
            commit_window_start=ctx.window_start,
            runner=ctx.runner,
            record_id=fault_id,
        )
        assert trace.lookup_count == 4 and trace.inserted_after_lookup == 3 and trace.apply_calls == 1, trace
        return rec
    if fault_id in (
        "finish_pre_apply_legacy_async_version_readback",
        "lookup_interleave_sync_after_1_abandoned",
    ):
        store, db, rt, stg = ctx.seed_outbox()
        bp = handler.parse(ctx.outbox_raw)
        ins_row = handler.intent(bp, handler.verify(bp, rt, "settle", async_v1.NOW), handler.price(bp))
        is_legacy = fault_id == "finish_pre_apply_legacy_async_version_readback"
        after_miss = 2 if is_legacy else 1

        def _mutate_inserted() -> None:
            key = (async_v1.AUTH_ID, "settle")
            updated = dict(db.settle_outbox[key])
            if is_legacy:
                updated["async_version"] = None
            else:
                updated["status"] = "release_approved"
            with _independent_transaction():
                db.run_in_transaction(
                    lambda tx, _row=updated: tx.pending_writes.append(("update_settle_outbox", key, _row))
                )

        with _interleave_outbox_lookup(ins_row, after_miss=after_miss, post_insert=_mutate_inserted) as trace:
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
        assert trace.inserted_after_lookup == after_miss and trace.apply_calls == 0, (fault_id, trace)
        return rec
    if fault_id in (
        "lookup_interleave_sync_pending_to_done_between_reads",
        "lookup_interleave_sync_pending_to_done_after_pre_apply_readback",
        "lookup_interleave_sync_pending_to_done_after_pre_apply_readback_repair_failed",
    ):
        store, db, rt, stg = ctx.accept_outbox()
        after_hit = 1 if fault_id == "lookup_interleave_sync_pending_to_done_between_reads" else 2
        repair_failed = fault_id == "lookup_interleave_sync_pending_to_done_after_pre_apply_readback_repair_failed"
        repair_calls = [0]

        def _complete_on_hit(row: Any) -> None:
            _drain_complete_outbox_row(handler.spanner_settle_outbox(), row)

        def _failing_repair(_self: Any, _gen: Any) -> bool:
            repair_calls[0] += 1
            return False

        repair_ctx: Any = (
            _patch_attr(SpannerGenerations, "_repair_durable_delivery", _failing_repair)
            if repair_failed
            else nullcontext()
        )
        with repair_ctx, _interleave_outbox_lookup(after_hit=after_hit, on_hit=_complete_on_hit) as trace:
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
        assert (
            trace.lookup_count == (2 if after_hit == 1 else 4)
            and trace.hit_count == (2 if after_hit == 1 else 4)
            and trace.hit_callback_at_lookup == after_hit
            and trace.apply_calls == (0 if after_hit == 1 else 1)
            and (not repair_failed or repair_calls[0] == 1)
        ), (fault_id, trace, repair_calls)
        return rec
    if fault_id == "lookup_interleave_sync_refund_worker_apply_claimed":
        sc = async_v1_refused.prepare_replay_state_scenario(
            "outbox_sync_retry_resolves_pending_refund_intent",
            seed_reservation=_async_v1_test_helpers.seed_open_reservation_for_case,
            invoke=_setup_invoke,
        )
        worker_results: list[tuple[int, str, int]] = []

        def _run_apply_claimed(row: Any) -> None:
            outbox = handler.spanner_settle_outbox()
            persisted = outbox.get(row.authorization_id, row.intent_kind)
            assert persisted is not None and persisted.status == "pending", persisted
            owner, lease_until = "drain-worker", "2099-01-01T00:00:00Z"
            assert outbox._claim_one(persisted, owner=owner, lease_until=lease_until) is True
            claimed = replace(persisted, lease_owner=owner, leased_until=lease_until)
            assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1) is True
            try:
                with _booking_actor("worker"), _observe_followups():
                    worker_results.append(settle_outbox_worker._apply_claimed(
                        outbox, claimed, (None, None), float("inf"),
                        None, 0.0, sc.settings.service_surface,
                    ))
            finally:
                settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

        with _interleave_outbox_lookup(after_hit=2, on_hit=_run_apply_claimed) as trace:
            rec = _record_handle_call(
                case_id=fault_id, group="fault", raw=sc.raw, kind=sc.kind, runtime=sc.runtime,
                settings=sc.settings, synchronous=True, now=sc.now, store=sc.store, db=sc.db,
                commit_window_start=ctx.window_start, runner=ctx.runner,
            )
        assert worker_results == [(1, "settled_now", 0)], (fault_id, worker_results)
        assert trace.hit_callback_at_lookup == 2 and trace.apply_calls == 1, (fault_id, trace)
        return rec
    if fault_id == "lookup_interleave_sync_after_3_matching_late_claim":
        store, db, rt, stg = ctx.seed_outbox()
        bp = handler.parse(ctx.outbox_raw)
        ins_row = handler.intent(bp, handler.verify(bp, rt, "settle", async_v1.NOW), handler.price(bp))

        def _claim_inserted() -> None:
            outbox = handler.spanner_settle_outbox()
            persisted = outbox.get(async_v1.AUTH_ID, "settle")
            assert persisted is not None
            assert outbox._claim_one(persisted, owner="drain", lease_until="2099-01-01T00:00:00Z") is True

        with _interleave_outbox_lookup(ins_row, after_miss=3, post_insert=_claim_inserted) as trace:
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
        assert (
            trace.lookup_count == 4
            and trace.miss_count == 3
            and trace.hit_count == 1
            and trace.inserted_after_lookup == 3
            and trace.apply_calls == 1
        ), (fault_id, trace)
        return rec
    if fault_id == "lookup_interleave_sync_after_3_competing_equal_cost_worker_settled":
        rec, trace = run_lookup_interleaving_fault(
            "lookup_interleave_sync_after_3_competing_equal_cost",
            commit_window_start=ctx.window_start,
            runner=ctx.runner,
            record_id=fault_id,
            post_insert=_drain_complete_outbox_row,
        )
        assert (
            trace.lookup_count == 5
            and trace.miss_count == 3
            and trace.hit_count == 2
            and trace.inserted_after_lookup == 3
            and trace.apply_calls == 1
        ), (fault_id, trace)
        return rec
    if fault_id == "lookup_interleave_sync_after_3_matching_worker_settled":
        rec, trace = run_lookup_interleaving_fault(
            "lookup_interleave_sync_after_3_matching",
            commit_window_start=ctx.window_start,
            runner=ctx.runner,
            record_id=fault_id,
            post_insert=_drain_complete_outbox_row,
        )
        assert (
            trace.lookup_count == 5
            and trace.miss_count == 3
            and trace.hit_count == 2
            and trace.inserted_after_lookup == 3
            and trace.apply_calls == 1
        ), (fault_id, trace)
        return rec
    if fault_id == "finish_apply_unconfirmed_or_front_door_failed":
        store, db, rt, stg = ctx.seed_outbox()
        del db.reservations[async_v1.RESERVATION_ID]
        return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    if fault_id == "finish_pending_row_missing_reservation_marks_dead":
        store, db, rt, stg = ctx.accept_outbox()
        del db.reservations[async_v1.RESERVATION_ID]
        return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    if fault_id == "finish_get_authorization_unavailable":
        store, db, rt, stg = ctx.accept_outbox()
        with _patch_attr(type(store), "get_gateway_authorization", _raiser(StoreUnavailable("get auth unavailable"))):
            return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    if fault_id == "finish_pending_row_missing_authorization_marks_dead":
        store, db, rt, stg = ctx.accept_outbox()
        del db.gateway_authorizations[async_v1.AUTH_ID]
        return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    if fault_id == "finish_pending_row_damaged_settle_body_marks_dead":
        store, db, rt, stg = ctx.accept_outbox()
        ob_row = db.settle_outbox[(async_v1.AUTH_ID, "settle")]
        damaged_body = json.loads(ob_row["settle_body"])
        assert "authorization_id" in damaged_body
        damaged_body.pop("authorization_id")
        ob_row["settle_body"] = json.dumps(damaged_body, sort_keys=True, separators=(",", ":"))
        return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    if fault_id == "finish_typed_billing_store_none":
        store, db, rt, stg = ctx.accept_outbox()
        with _patch_attr(settle_outbox_apply, "typed_billing_store", lambda _store=None: None):
            return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    return None


def _prepare_ordinary_stream_reap_fixture(
    *, with_heartbeat: bool, tag: str, leased: bool = False,
    cache_read_input_tokens: int = 0, reasoning_tokens: int = 0,
    endpoints: Sequence[Any] | None = None,
    selected_endpoint: str | None = None,
    heartbeat_endpoint_id: str | None = None,
    reissue_ticket: bool = False,
) -> tuple[Any, Any, Any, Settings, bytes]:
    """Build a streamed Stage D authorization expiring at NOW + 60 with empty outbox."""
    case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={"streamed": True},
        endpoints=endpoints,
        selected_endpoint=selected_endpoint,
        fixture="outbox",
        tag=tag,
    )
    raw = case.wire_bytes()
    rt = case.handler_runtime()
    stg_kwargs: dict[str, Any] = {"async_settle_handoff_mode": "outbox"}
    if leased:
        stg_kwargs.update(
            fastpath_pilot_workspaces=async_v1.WORKSPACE_ID,
            async_settle_fastpath_overlap_workspaces=async_v1.WORKSPACE_ID,
        )
    stg = async_v1_refused.make_settings(**stg_kwargs)
    parsed = handler.parse(raw)
    cand = parsed.snapshot.candidates[0]
    now_dt = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
    exp_dt = now_dt + dt.timedelta(seconds=60)
    exp_iso = exp_dt.isoformat().replace("+00:00", "Z")
    seed_extra: dict[str, Any] = {}
    if leased:
        seed_extra.update(
            fastpath_envelope="sealed-overlap",
            fastpath_end_of_life=exp_iso,
            stage_d_boot_kid="boot-corpus-v1",
        )
    store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
        case, runtime=rt, settings=stg,
        expires_at=exp_iso,
        **_stage_d_seed_kwargs(cand, candidates=parsed.snapshot.candidates if endpoints is not None else None),
        **seed_extra,
    )
    if leased or reissue_ticket:
        auth = store.get_gateway_authorization(async_v1.AUTH_ID)
        assert auth is not None
        if leased:
            assert auth.fastpath_envelope == "sealed-overlap"
        projection = async_settle_service.snapshot_projection(
            authorization=auth, snapshot=parsed.snapshot, requested=parsed.observed,
            runtime=rt, settings=stg, now=async_v1.NOW,
        )
        assert projection.get("async_eligible") is True and isinstance(projection.get("settlement_ticket"), str), projection
        raw = json.dumps({**case.body, "settlement_ticket": projection["settlement_ticket"]}, separators=(",", ":")).encode("utf-8")
    if with_heartbeat:
        hb = store.heartbeat_gateway_typed(
            authorization_id=async_v1.AUTH_ID, seq=1, started_at=now_dt,
            selected_endpoint_id=heartbeat_endpoint_id or cand.endpoint_id,
            usage={
                "input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": cache_read_input_tokens,
                "cache_creation_input_tokens": 0, "price_tier_input_tokens": 0, "reasoning_tokens": reasoning_tokens,
            },
            heartbeat_hash="hb-corpus-v1-seq1", stream=True, grace_seconds=60, now=now_dt,
        )
        assert hb.accepted is True and (
            cache_read_input_tokens > 0 or reasoning_tokens > 0 or hb.running_micro == 70
        ), hb
    assert storage_gcp_authorize._reap_datetime(db.reservations[async_v1.RESERVATION_ID]["expires_at"]) == exp_dt
    assert db.settle_outbox == {}
    return store, db, rt, stg, raw


def _record_other_storage_fault(fault_id: str, ctx: _FaultContext) -> dict[str, Any] | None:
    """Record remaining finish-path post-booking, typed-finalize, and handler-deadline faults."""
    if fault_id in (
        "finish_ordinary_reaper_snapshot_during_lookup",
        "finish_ordinary_reaper_snapshot_cache_and_reasoning",
        "finish_ordinary_reaper_snapshot_fallback_model_cache_convention",
        "finish_ordinary_reaper_unheartbeated_during_lookup",
        "finish_ordinary_reaper_unheartbeated_leased_during_lookup",
        "finish_ordinary_reaper_unheartbeated_leased_credit_release_unavailable",
    ):
        is_cache_hb = fault_id == "finish_ordinary_reaper_snapshot_cache_and_reasoning"
        is_fallback_hb = fault_id == "finish_ordinary_reaper_snapshot_fallback_model_cache_convention"
        with_hb = fault_id == "finish_ordinary_reaper_snapshot_during_lookup" or is_cache_hb or is_fallback_hb
        is_credit_release_fault = fault_id == "finish_ordinary_reaper_unheartbeated_leased_credit_release_unavailable"
        is_leased_reap = (
            fault_id == "finish_ordinary_reaper_unheartbeated_leased_during_lookup" or is_credit_release_fault
        )
        fb_kwargs: dict[str, Any] = {}
        if is_fallback_hb:
            primary_ep = async_v1.make_endpoint(
                prompt_convention="includes_cache",
                model_id="a-lab/billing-v1",
                provider="fixture-provider",
                endpoint_id="a-lab/billing-v1@fixture-provider/prepaid",
            )
            fallback_ep = async_v1.make_endpoint(
                prompt_convention="excludes_cache",
                model_id="anthropic/billing-v1",
                provider="amazon-bedrock",
                endpoint_id="anthropic/billing-v1@amazon-bedrock/prepaid",
            )
            assert primary_ep.id < fallback_ep.id
            fb_kwargs = {
                "endpoints": (primary_ep, fallback_ep),
                "selected_endpoint": fallback_ep.id,
                "heartbeat_endpoint_id": fallback_ep.id,
                "reissue_ticket": True,
            }
        store, db, rt, stg, raw = _prepare_ordinary_stream_reap_fixture(
            with_heartbeat=with_hb, tag=f"fault_replay:{fault_id}", leased=is_leased_reap,
            cache_read_input_tokens=10 if (is_cache_hb or is_fallback_hb) else 0,
            reasoning_tokens=5 if is_cache_hb else 0,
            **fb_kwargs,
        )
        if is_leased_reap:
            db.gateway_authorizations[async_v1.AUTH_ID]["lease_id"] = "AbCdEfGhIjKlMnOpQrSt0_"
        expired_at = storage_gcp_authorize._reap_datetime(db.reservations[async_v1.RESERVATION_ID]["expires_at"])
        if is_fallback_hb:
            auth_before = db.gateway_authorizations[async_v1.AUTH_ID]
            assert json.loads(auth_before["payload"])["model_id"] == "a-lab/billing-v1"
            assert auth_before["selected_endpoint_id"] == "anthropic/billing-v1@amazon-bedrock/prepaid"
        drain_results: list[dict[str, Any]] = []

        def _run_reaper() -> None:
            drain_results.append(
                settle_outbox_drain.drain_settle_outbox(10, reap_snapshot_booking_enabled=True, settings=stg),
            )
            settle_outbox_drain.reconcile_expired_leases(stg)

        reap_fault_ctx: Any = (
            _fail_txn_execute_sql(db, _is_release_credit_update, "credit release update unavailable")
            if is_credit_release_fault
            else nullcontext()
        )
        fd_ctx: Any = (
            _patch_attr(internal_gateway, "_fastpath_front_door", lambda _s: None)
            if is_leased_reap
            else nullcontext()
        )
        with (
            reap_fault_ctx,
            fd_ctx,
            _patch_attr(tr_config, "get_settings", lambda: stg),
            _interleave_outbox_lookup(after_miss=1, post_insert=_run_reaper) as trace,
        ):
            rec = ctx.record(raw, rt, stg, store, db, synchronous=True, now=async_v1.NOW + 61)
        assert trace.miss_count >= 1 and trace.inserted_after_lookup == 1, (fault_id, trace)
        assert len(drain_results) == 1, (fault_id, drain_results)
        assert drain_results[0]["claimed"] == 0, (fault_id, drain_results)
        if not is_credit_release_fault:
            assert drain_results[0]["reaped"] == (0 if is_leased_reap else 1), (fault_id, drain_results)
        if is_leased_reap:
            # The leased pass asked no one and gave the row one more grace.
            renewed = storage_gcp_authorize._reap_datetime(db.reservations[async_v1.RESERVATION_ID]["expires_at"])
            pass_at = dt.datetime.fromtimestamp(async_v1.NOW + 61, dt.UTC)
            assert expired_at < pass_at and renewed == pass_at + dt.timedelta(seconds=stg.heartbeat_grace_seconds), (fault_id, renewed)
        return rec
    if fault_id in (
        "finish_ordinary_reaper_started_before_request",
        "finish_ordinary_reaper_retry_reuses_generation",
    ):
        store, db, rt, stg, raw = _prepare_ordinary_stream_reap_fixture(
            with_heartbeat=True, tag=f"fault_replay:{fault_id}",
        )
        reap_now = dt.datetime.fromtimestamp(async_v1.NOW + 61, dt.UTC)
        if fault_id == "finish_ordinary_reaper_started_before_request":
            reap_results: list[Any] = []
            with _interleave_outbox_lookup(
                after_miss=1,
                post_insert=lambda: reap_results.append(
                    store.reap_expired_reservations_result(now=reap_now, limit=200, snapshot_booking_enabled=True),
                ),
            ) as trace:
                rec = ctx.record(raw, rt, stg, store, db, synchronous=True, now=async_v1.NOW + 62)
            assert trace.inserted_after_lookup == 1 and len(reap_results) == 1 and reap_results[0].count == 1
        else:
            with (
                _swap_store(store),
                _pinned_wall_time(async_v1.NOW + 61),
                _patch_attr(tr_config, "get_settings", lambda: stg),
            ):
                prior_drain = settle_outbox_drain.drain_settle_outbox(10, reap_snapshot_booking_enabled=True, settings=stg)
                settle_outbox_drain.reconcile_expired_leases(stg)
            assert prior_drain["claimed"] == 0 and prior_drain["reaped"] == 1, prior_drain
            assert next(iter(db.generation_records.values()))["terminal_at"] == reap_now
            rec = ctx.record(raw, rt, stg, store, db, synchronous=True, now=async_v1.NOW + 62)
        assert db.gateway_authorizations[async_v1.AUTH_ID]["terminal_at"] == reap_now
        assert db.reservations[async_v1.RESERVATION_ID]["terminal_at"] == reap_now
        assert next(iter(db.generation_records.values()))["terminal_at"] == reap_now
        return rec
    if fault_id in (
        "finish_ordinary_reaper_heartbeated_leased_skips_reap",
        "finish_ordinary_reaper_outbox_guarded_after_stale_scan",
    ):
        is_leased_skip = fault_id == "finish_ordinary_reaper_heartbeated_leased_skips_reap"
        store, db, rt, stg, raw = _prepare_ordinary_stream_reap_fixture(
            with_heartbeat=True, tag=f"fault_replay:{fault_id}", leased=is_leased_skip,
        )
        reap_now = dt.datetime.fromtimestamp(async_v1.NOW + 61, dt.UTC)
        reap_results = []
        if is_leased_skip:
            fd = _make_front_door_client({"Status": "won", "Kind": "settle", "Charge": 75, "Outcome": "", "Cost": 0, "CostKnown": False})
            with (
                _patch_attr(tr_config, "get_settings", lambda: stg),
                _patch_attr(internal_gateway, "_fastpath_front_door", lambda _s: fd),
                _interleave_outbox_lookup(
                    after_miss=1,
                    post_insert=lambda: reap_results.append(
                        store.reap_expired_reservations_result(now=reap_now, limit=200, snapshot_booking_enabled=True),
                    ),
                ) as trace,
            ):
                rec = ctx.record(raw, rt, stg, store, db, synchronous=True, now=async_v1.NOW + 61)
            assert trace.inserted_after_lookup == 1 and len(reap_results) == 1
            assert reap_results[0].count == 0 and reap_results[0].leased == 1, reap_results[0]
            return rec
        parsed = handler.parse(raw)
        assert rt.signer is not None
        claims = verify_lookup_ticket(parsed.ticket, [rt.signer.trusted], async_v1.NOW)
        pending_row = handler.intent(parsed, claims, 75)
        injected = [0]

        def _reap_with_stale_scan() -> None:
            orig_fin = storage_gcp_authorize._finalize_reaped_reservation_atomic

            def _wrapped_fin(*a: Any, **kw: Any) -> Any:
                if injected[0] == 0:
                    injected[0] += 1
                    with _independent_transaction(), _pinned_wall_time(async_v1.NOW):
                        handler.enqueue(handler.spanner_settle_outbox(), pending_row, time.monotonic() + 5.0)
                return orig_fin(*a, **kw)

            with _patch_attr(storage_gcp_authorize, "_finalize_reaped_reservation_atomic", _wrapped_fin):
                reap_results.append(
                    store.reap_expired_reservations_result(now=reap_now, limit=200, snapshot_booking_enabled=True),
                )

        with _interleave_outbox_lookup(after_miss=1, post_insert=_reap_with_stale_scan) as trace:
            rec = ctx.record(raw, rt, stg, store, db, synchronous=True, now=async_v1.NOW + 61)
        assert trace.inserted_after_lookup == 1 and injected[0] == 1 and len(reap_results) == 1
        assert reap_results[0].count == 0
        assert reap_results[0].outcome_counts[storage_gcp_authorize.SettleOutcome.OUTBOX_GUARDED] == 1, reap_results[0]
        return rec
    if fault_id == "finish_worker_books_across_midnight_during_lookup":
        mc = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            fixture="outbox",
            ticket_now=async_v1.NOW - 10,
            authorization_requirement=async_v1.AuthorizationRequirement(created_at_offset_seconds=10),
            tag="fault_replay:worker_books_across_midnight",
        )
        rt, stg = mc.handler_runtime(), mc.handler_settings()
        store, db, claims = _async_v1_test_helpers.seed_open_reservation_for_case(mc, runtime=rt, settings=stg)
        with _swap_store(store):
            r_acc, e_acc = _setup_invoke(mc.wire_bytes(), runtime=rt, settings=stg, now=async_v1.NOW - 4)
        assert e_acc is None and r_acc is not None and r_acc.status_code == 202
        kr_before = db.typed[KEY_LIMIT_TABLE][(claims.key_id, 0)]
        assert kr_before["day_start"] is None and kr_before["week_start"] is None and kr_before["month_start"] is None

        def _complete_at_midnight(row: Any) -> None:
            with _pinned_wall_time(async_v1.NOW - 1):
                _drain_complete_outbox_row(handler.spanner_settle_outbox(), row)

        with _interleave_outbox_lookup(after_hit=1, on_hit=_complete_at_midnight) as trace:
            rec = ctx.record(mc.wire_bytes(), rt, stg, store, db, synchronous=True, now=async_v1.NOW - 2)
        assert trace.hit_callback_at_lookup == 1, trace
        return rec
    if fault_id == "finish_sibling_retention_armed_by_earlier_clock_second_committer":
        refund_case = async_v1.build_case(
            raw_usage={"input_tokens": 0, "output_tokens": 0},
            observed={},
            kind="refund",
            fixture="outbox",
            tag="fault_replay:sibling_retention_refund",
        )
        store, db, rt, stg = ctx.accept_outbox()
        refund_raw = refund_case.wire_bytes()
        with _swap_store(store):
            r_ref, e_ref = _setup_invoke(refund_raw, kind="refund", runtime=rt, settings=stg, now=async_v1.NOW)
        assert e_ref is None and r_ref is not None and r_ref.status_code == 202

        def _complete_settle_ahead(_row: Any) -> None:
            outbox = handler.spanner_settle_outbox()
            settle_row = outbox.get(async_v1.AUTH_ID, "settle")
            assert settle_row is not None and settle_row.status == "pending", settle_row
            with _pinned_wall_time(async_v1.NOW + 61):
                _drain_complete_outbox_row(outbox, settle_row)
            assert db.settle_outbox[(async_v1.AUTH_ID, "settle")]["terminal_at"] == "2026-10-06T00:01:02Z"
            assert db.settle_outbox[(async_v1.AUTH_ID, "refund")]["status"] == "pending"
            assert db.gateway_authorizations[async_v1.AUTH_ID]["terminal_at"] is None
            assert db.reservations[async_v1.RESERVATION_ID]["terminal_at"] is None

        with _interleave_outbox_lookup(after_hit=1, on_hit=_complete_settle_ahead) as trace:
            rec = ctx.record(refund_raw, rt, stg, store, db, kind="refund", synchronous=True, now=async_v1.NOW + 60)
        assert trace.hit_callback_at_lookup == 1, trace
        assert db.settle_outbox[(async_v1.AUTH_ID, "refund")]["terminal_at"] == "2026-10-06T00:01:01Z"
        assert db.gateway_authorizations[async_v1.AUTH_ID]["terminal_at"] == "2026-10-06T00:01:01Z"
        assert db.reservations[async_v1.RESERVATION_ID]["terminal_at"] == "2026-10-06T00:01:01Z"
        return rec
    if fault_id == "finish_paid_settle_preserves_later_midnight_key_window":
        midnight_case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            ticket_now=async_v1.NOW - 10,
            authorization_requirement=async_v1.AuthorizationRequirement(created_at_offset_seconds=10),
            tag="fault_replay:midnight_later_key_window",
        )
        rt, stg = midnight_case.handler_runtime(), midnight_case.handler_settings()
        store, db, claims = _async_v1_test_helpers.seed_open_reservation_for_case(
            midnight_case, runtime=rt, settings=stg,
        )
        oct6_floors = spend_windows.window_floors(dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC))
        updated = store._run_in_transaction(
            lambda tx: storage_gcp_counter_dml.release_key(
                tx, store._param_types, claims.key_id, 0, 1,
                book_to_byok=False, window_floors=oct6_floors, shard=0,
            ),
        )
        assert updated == 1
        kr_before = db.typed[KEY_LIMIT_TABLE][(claims.key_id, 0)]
        assert kr_before["day_start"] == oct6_floors["daily"] == dt.datetime(2026, 10, 6, 0, 0, tzinfo=dt.UTC)
        assert kr_before["day_usage"] == 1 and kr_before["usage"] == 1 and kr_before["reserved"] == 75
        return ctx.record(midnight_case.wire_bytes(), rt, stg, store, db, synchronous=True, now=async_v1.NOW - 2)
    if fault_id == "finish_retry_first_completed_sibling_preserves_retention":
        sc = async_v1_refused.prepare_replay_state_scenario(
            "outbox_sync_refund_after_settle_winner",
            seed_reservation=_async_v1_test_helpers.seed_open_reservation_for_case,
            invoke=_setup_invoke,
        )
        assert sc.db is not None
        assert sc.db.settle_outbox[(async_v1.AUTH_ID, "settle")]["terminal_at"] == "2026-10-06T00:00:01Z"
        assert sc.db.settle_outbox[(async_v1.AUTH_ID, "refund")]["status"] == "pending"
        assert sc.db.gateway_authorizations[async_v1.AUTH_ID]["terminal_at"] is None
        assert sc.db.reservations[async_v1.RESERVATION_ID]["terminal_at"] is None
        with _swap_store(sc.store):
            r_ref, e_ref = _setup_invoke(
                sc.raw, kind="refund", runtime=sc.runtime, settings=sc.settings,
                synchronous=True, now=async_v1.NOW + 60,
            )
        assert e_ref is None and r_ref is not None and r_ref.status_code == 200
        assert sc.db.settle_outbox[(async_v1.AUTH_ID, "refund")]["terminal_at"] == "2026-10-06T00:01:01Z"
        assert sc.db.gateway_authorizations[async_v1.AUTH_ID]["terminal_at"] == "2026-10-06T00:01:01Z"
        assert sc.db.reservations[async_v1.RESERVATION_ID]["terminal_at"] == "2026-10-06T00:01:01Z"
        return ctx.record(
            ctx.outbox_raw, sc.runtime, sc.settings, sc.store, sc.db,
            kind="settle", synchronous=True, now=async_v1.NOW + 61,
        )
    if fault_id == "finish_sync_settle_after_sync_refund_no_row_sibling_lookup_unavailable":
        sc = async_v1_refused.prepare_replay_state_scenario(
            "outbox_sync_settle_after_sync_refund_without_outbox_row",
            seed_reservation=_async_v1_test_helpers.seed_open_reservation_for_case,
            invoke=_setup_invoke,
        )
        orig_get = SpannerSettleOutbox.get
        orig_mark = SpannerSettleOutbox.mark

        def _fail_refund_get(self: Any, authorization_id: str, intent_kind: str) -> Any:
            if intent_kind == "refund":
                raise StoreUnavailable("sibling refund lookup unavailable")
            return orig_get(self, authorization_id, intent_kind)

        def _fail_mark_undone(self: Any, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("done") is False:
                raise StoreUnavailable("unsuccessful outbox mark unavailable")
            return orig_mark(self, *args, **kwargs)

        with (
            _patch_attr(SpannerSettleOutbox, "get", _fail_refund_get),
            _patch_attr(SpannerSettleOutbox, "park", _raiser(StoreUnavailable("outbox park unavailable"))),
            _patch_attr(SpannerSettleOutbox, "mark", _fail_mark_undone),
        ):
            return _record_handle_call(
                case_id=fault_id, group="fault", raw=sc.raw, kind=sc.kind, runtime=sc.runtime,
                settings=sc.settings, synchronous=True, now=sc.now, store=sc.store, db=sc.db,
                commit_window_start=ctx.window_start, runner=ctx.runner,
            )
    if fault_id == "finish_sync_settle_after_sync_settle_no_row_park_unavailable":
        store, db, rt, stg = ctx.seed_outbox()
        with _swap_store(store):
            r1, e1 = _setup_invoke(ctx.outbox_raw, runtime=rt, settings=stg, synchronous=True)
        assert e1 is None and r1 is not None and r1.status_code == 200 and not db.settle_outbox
        with _patch_attr(SpannerSettleOutbox, "park", _raiser(StoreUnavailable("outbox park unavailable"))):
            return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    if fault_id == "finish_post_booking_mark_unavailable":
        store, db, rt, stg = ctx.accept_outbox()
        mark_calls = [0]

        def _unavailable_mark(*_args: Any, **_kwargs: Any) -> Any:
            mark_calls[0] += 1
            raise StoreUnavailable("outbox mark unavailable after booking")

        with _patch_attr(SpannerSettleOutbox, "mark", _unavailable_mark):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
        assert mark_calls[0] == 1, (fault_id, mark_calls)
        return rec
    if fault_id == "finish_post_booking_readback_unavailable":
        store, db, rt, stg = ctx.accept_outbox()
        orig_get = SpannerSettleOutbox.get
        get_calls = [0]

        def _fail_third_get(self: Any, authorization_id: str, intent_kind: str) -> Any:
            get_calls[0] += 1
            if get_calls[0] == 3:
                raise StoreUnavailable("post-apply outbox readback unavailable")
            return orig_get(self, authorization_id, intent_kind)

        with _patch_attr(SpannerSettleOutbox, "get", _fail_third_get):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
        assert get_calls[0] == 3, (fault_id, get_calls)
        return rec
    if fault_id in ("finish_typed_finalize_lost_reply_sync", "finish_typed_finalize_lost_reply_pending"):
        is_pending = fault_id == "finish_typed_finalize_lost_reply_pending"
        if is_pending:
            store, db, rt, stg = ctx.accept_outbox()
            raw = ctx.outbox_raw
        else:
            sync_case = async_v1.build_case(
                raw_usage={"input_tokens": 100, "output_tokens": 50},
                observed={},
                mode="sync",
                tag="fault_replay:typed_finalize_lost_reply_sync",
            )
            rt, stg = sync_case.handler_runtime(), sync_case.handler_settings()
            store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(sync_case, runtime=rt, settings=stg)
            raw = sync_case.wire_bytes()
        real_run_in_tx = db.run_in_transaction
        lost_replies = [0]

        def _lose_finalize_reply(*args: Any, **kwargs: Any) -> Any:
            result = real_run_in_tx(*args, **kwargs)
            if kwargs.get("transaction_tag") == "tr_finalize" and lost_replies[0] == 0:
                lost_replies[0] += 1
                raise ServiceUnavailable("lost tr_finalize commit reply")
            return result

        with _patch_attr(db, "run_in_transaction", _lose_finalize_reply):
            rec = ctx.record(raw, rt, stg, store, db, synchronous=True)
        assert lost_replies[0] == 1, (fault_id, lost_replies)
        res_after = db.reservations[async_v1.RESERVATION_ID]
        assert res_after["settled"] is True and res_after["actual_micro"] == 75, res_after
        if is_pending:
            ob_after = db.settle_outbox[(async_v1.AUTH_ID, "settle")]
            assert ob_after["status"] == "pending" and ob_after["last_error"] == "typed store unavailable", ob_after
        else:
            assert db.settle_outbox == {}, db.settle_outbox
        return rec
    if fault_id in ("finish_typed_finalize_unavailable", "finish_typed_finalize_unavailable_second_retry"):
        store, db, rt, stg = ctx.accept_outbox()
        finalize_calls = [0]

        def _unavailable_finalize(*_args: Any, **_kwargs: Any) -> Any:
            finalize_calls[0] += 1
            raise StoreUnavailable("typed finalize gateway unavailable")

        with _patch_attr(type(store), "typed_finalize_gateway", _unavailable_finalize):
            if fault_id == "finish_typed_finalize_unavailable_second_retry":
                with _swap_store(store), _pinned_wall_time(async_v1.NOW), _observe_followups():
                    outbox = handler.spanner_settle_outbox()
                    persisted = outbox.get(async_v1.AUTH_ID, "settle")
                    assert persisted is not None and persisted.status == "pending", persisted
                    first_outcome = settle_outbox_apply.apply_frozen_settle(persisted)
                    assert first_outcome == settle_outbox_apply.ApplyOutcome.PARK_TYPED_UNAVAILABLE, first_outcome
                    settle_outbox_drain._resolve_row(outbox, persisted, first_outcome, error_note=None)
                assert db.settle_outbox[(async_v1.AUTH_ID, "settle")]["last_error"] == "typed store unavailable"
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
        expected_calls = 2 if fault_id == "finish_typed_finalize_unavailable_second_retry" else 1
        assert finalize_calls[0] == expected_calls, (fault_id, finalize_calls)
        return rec
    if fault_id in ("handler_deadline_near_limit", "handler_deadline_exceeded"):
        store, db = make_fake_store(request_record_write_mode="typed")
        rt, stg = ctx.base_mem.handler_runtime(), ctx.base_mem.handler_settings()
        clock_val, finish_at, real_response = [10.3], (11.999 if fault_id == "handler_deadline_near_limit" else 12.0), handler.response

        def _timed_response(row: Any, **kwargs: Any) -> Any:
            clock_val[0] = finish_at
            return real_response(row, **kwargs)

        with _patch_attr(time, "monotonic", lambda: clock_val[0]), _patch_attr(handler, "response", _timed_response):
            return ctx.record(ctx.base_mem.wire_bytes(), rt, stg, store, db, started=10.0)
    if fault_id == "handler_deadline_exceeded_during_followups":
        store, db, rt, stg = ctx.seed_outbox()
        clock_val, real_note_followups, noted = [10.3], handler.note_followups, [0]

        def _timed_note_followups(result: Any, seen: dict[str, Any]) -> None:
            real_note_followups(result, seen)
            noted[0] += 1
            clock_val[0] = 12.0

        with (
            _patch_attr(time, "monotonic", lambda: clock_val[0]),
            _patch_attr(handler, "note_followups", _timed_note_followups),
        ):
            rec = ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True, started=10.0)
        assert noted[0] == 1, (fault_id, noted)
        return rec
    if fault_id == "finish_sync_settle_preserves_gateway_request_id":
        gateway_req_id = "rlog_" + "1" * 32
        case = async_v1.build_case(
            raw_usage={"input_tokens": 100, "output_tokens": 50},
            observed={},
            mode="sync",
            tag="fault_replay:sync_settle_preserves_gateway_request_id",
        )
        assert "gateway_request_id" not in case.body["terminal"]
        assert "gateway_request_id" not in case.body["observed"]
        rt, stg = case.handler_runtime(), case.handler_settings()
        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
            case, runtime=rt, settings=stg, gateway_request_id=gateway_req_id,
        )
        pre_auth = db.gateway_authorizations[async_v1.AUTH_ID]
        assert pre_auth["gateway_request_id"] == gateway_req_id
        assert json.loads(pre_auth["payload"])["gateway_request_id"] == gateway_req_id
        rec = ctx.record(case.wire_bytes(), rt, stg, store, db, synchronous=True)
        post_auth = db.gateway_authorizations[async_v1.AUTH_ID]
        assert post_auth["gateway_request_id"] == gateway_req_id
        assert json.loads(post_auth["payload"])["gateway_request_id"] == gateway_req_id
        return rec
    if fault_id == "handler_transient_store_error":
        store, db, rt, stg = ctx.seed_outbox()
        with _patch_attr(SpannerSettleOutbox, "get", _raiser(StoreUnavailable("store busy"))):
            return ctx.record(ctx.outbox_raw, rt, stg, store, db, synchronous=True)
    return None


def _seed_zero_reaped_outbox(
    case: async_v1.AsyncV1Case,
    *,
    settings: Settings | None = None,
    reap_ts: dt.datetime | None = None,
) -> tuple[Any, Any, Any, Settings, dt.datetime]:
    """Seed an authorization, reap it through the real reaper, and stamp zero_reap_at."""
    rt = case.handler_runtime()
    stg = case.handler_settings() if settings is None else settings
    if reap_ts is None and case.authorization_requirement.created_at_offset_seconds < 7:
        case = replace(
            case,
            authorization_requirement=replace(case.authorization_requirement, created_at_offset_seconds=10),
        )
    store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(case, runtime=rt, settings=stg)
    ts = dt.datetime.fromtimestamp(async_v1.NOW - 5, dt.UTC) if reap_ts is None else reap_ts
    expires_ts = ts - dt.timedelta(seconds=1)
    created_ts = db.gateway_authorizations[async_v1.AUTH_ID]["created_at"]
    assert created_ts <= expires_ts < ts, (created_ts, expires_ts, ts)
    db.reservations[async_v1.RESERVATION_ID]["expires_at"] = expires_ts
    with _swap_store(store), _pinned_wall_time(int(ts.timestamp())):
        store.reap_expired_reservations_result(now=ts, limit=200, snapshot_booking_enabled=False)
    assert db.reservations[async_v1.RESERVATION_ID]["settled"] is True
    assert db.gateway_authorizations[async_v1.AUTH_ID]["settled"] is True
    db.gateway_authorizations[async_v1.AUTH_ID]["zero_reap_at"] = ts
    db._global_version += 1
    db.gateway_authorization_versions[async_v1.AUTH_ID] = db._global_version
    return store, db, rt, stg, ts


def _commit_zero_reap_stamp(db: Any, auth_id: str, reap_ts: dt.datetime) -> None:
    """Stamp zero_reap_at in an independent transaction (the readers release has no writer yet)."""
    def _stamp(txn: Any) -> None:
        cur = txn._gateway_authorization_current(auth_id)
        assert cur is not None and cur.get("settled") is True, cur
        txn.pending_writes.append(("update_gateway_authorization", auth_id, dict(cur, zero_reap_at=reap_ts)))

    with _independent_transaction():
        db.run_in_transaction(_stamp)


def _record_zero_reap_fault(fault_id: str, ctx: _FaultContext) -> dict[str, Any] | None:
    """Record zero-reap reader, reconciliation, conflict, race, memory, and SDK-Unknown faults."""
    if not fault_id.startswith("zero_reap_"):
        return None
    aid = async_v1.AUTH_ID
    rid = async_v1.RESERVATION_ID
    gid = storage_models.generation_id_for_authorization(aid)

    def _seeded_case(**kw: Any) -> async_v1.AsyncV1Case:
        return async_v1.build_case(
            ticket_now=async_v1.NOW - 10,
            authorization_requirement=async_v1.AuthorizationRequirement(created_at_offset_seconds=10),
            **kw,
        )

    def _enqueue_async_intent(store: Any, db: Any, rt: Any, raw: bytes, *, kind: str = "settle", amount: int | None = None) -> Any:
        parsed = handler.parse(raw)
        claims = handler.verify(parsed, rt, kind, async_v1.NOW)
        priced = handler.price(parsed) if amount is None else amount
        row = handler.intent(parsed, claims, priced)
        outbox = SpannerSettleOutbox(db, store._param_types)
        with _pinned_wall_time(async_v1.NOW), storage_gcp_async_settle.admit_zero_reap_settle(kind == "settle"):
            storage_gcp_async_settle.enqueue(outbox, row, float("inf"))
        return row

    if fault_id in (
        "zero_reap_sync_settle_records_once",
        "zero_reap_sync_settle_pending_intent_marks_done",
        "zero_reap_sync_settle_leased_pending_intent_leaves_pending",
        "zero_reap_sync_settle_dead_intent_records_and_keeps_dead",
        "zero_reap_sync_done_intent_outstanding_returns_503",
        "zero_reap_sync_missing_generation_capability_503",
        "zero_reap_async_fresh_settle_reservation_not_open",
        "zero_reap_async_duplicate_reconciles_outstanding",
    ):
        case = _seeded_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag=f"fault_replay:{fault_id}")
        store, db, rt, stg, _ts = _seed_zero_reaped_outbox(case)
        raw = case.wire_bytes()
        if fault_id in (
            "zero_reap_sync_settle_pending_intent_marks_done",
            "zero_reap_sync_settle_leased_pending_intent_leaves_pending",
            "zero_reap_sync_settle_dead_intent_records_and_keeps_dead",
            "zero_reap_sync_done_intent_outstanding_returns_503",
            "zero_reap_async_duplicate_reconciles_outstanding",
        ):
            _enqueue_async_intent(store, db, rt, raw)
        if fault_id == "zero_reap_sync_settle_leased_pending_intent_leaves_pending":
            db.settle_outbox[(aid, "settle")].update(lease_owner="drain", leased_until="2099-01-01T00:00:00Z")
        elif fault_id == "zero_reap_sync_settle_dead_intent_records_and_keeps_dead":
            db.settle_outbox[(aid, "settle")].update(status="dead", attempts=8, last_error="prior failure", next_attempt_at=None)
        elif fault_id == "zero_reap_sync_done_intent_outstanding_returns_503":
            db.settle_outbox[(aid, "settle")].update(
                status="done", attempts=1, settle_body=None, next_attempt_at=None, terminal_at="2026-10-06T00:00:00Z",
            )
        elif fault_id == "zero_reap_sync_missing_generation_capability_503":
            store._generation_records_enabled = False
        synchronous = fault_id not in (
            "zero_reap_async_fresh_settle_reservation_not_open",
            "zero_reap_async_duplicate_reconciles_outstanding",
        )
        return ctx.record(raw, rt, stg, store, db, synchronous=synchronous)

    if fault_id in (
        "zero_reap_sync_settle_duplicate_already_recorded",
        "zero_reap_sync_settle_duplicate_after_generation_deleted",
        "zero_reap_async_duplicate_already_recorded",
    ):
        case = _seeded_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag=f"fault_replay:{fault_id}")
        store, db, rt, stg, _ts = _seed_zero_reaped_outbox(case)
        raw = case.wire_bytes()
        if fault_id == "zero_reap_async_duplicate_already_recorded":
            _enqueue_async_intent(store, db, rt, raw)
        with _swap_store(store):
            first, exc = _setup_invoke(raw, runtime=rt, settings=stg, synchronous=True)
            assert exc is None and first is not None and first.status_code == 200
        assert db.gateway_authorizations[aid].get("finalized_generation_id") == gid
        if fault_id == "zero_reap_sync_settle_duplicate_after_generation_deleted":
            db.generation_records.pop(gid, None)
        synchronous = fault_id != "zero_reap_async_duplicate_already_recorded"
        pre_act_n = len(db.operational_analytics_outbox)
        pre_bench_n = len(db.analytics_outbox)
        pre_gen_keys = set(db.generation_records)
        pre_auth_ver = db.gateway_authorization_versions.get(aid)
        rec = ctx.record(raw, rt, stg, store, db, synchronous=synchronous)
        assert len(db.operational_analytics_outbox) == pre_act_n
        assert len(db.analytics_outbox) == pre_bench_n
        assert set(db.generation_records) == pre_gen_keys
        assert db.gateway_authorization_versions.get(aid) == pre_auth_ver
        return rec

    if fault_id in (
        "zero_reap_sync_settle_conflict_different_payload",
        "zero_reap_sync_settle_conflict_abandoned_intent",
        "zero_reap_sync_settle_conflict_legacy_async_version",
        "zero_reap_sync_settle_conflict_raced_pending_insert",
    ):
        case = _seeded_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag=f"fault_replay:{fault_id}")
        diff_case = _seeded_case(raw_usage={"input_tokens": 200, "output_tokens": 50}, observed={}, fixture="outbox", tag=f"fault_replay:{fault_id}:diff")
        store, db, rt, stg, _ts = _seed_zero_reaped_outbox(case)
        raw = case.wire_bytes()
        diff_raw = diff_case.wire_bytes()
        if fault_id == "zero_reap_sync_settle_conflict_different_payload":
            _enqueue_async_intent(store, db, rt, diff_raw)
            return ctx.record(raw, rt, stg, store, db, synchronous=True)
        if fault_id == "zero_reap_sync_settle_conflict_abandoned_intent":
            _enqueue_async_intent(store, db, rt, raw)
            db.settle_outbox[(aid, "settle")].update(status="release_approved", next_attempt_at=None, terminal_at="2026-10-06T00:00:00Z")
            return ctx.record(raw, rt, stg, store, db, synchronous=True)
        if fault_id == "zero_reap_sync_settle_conflict_legacy_async_version":
            parsed = handler.parse(raw)
            row = handler.intent(parsed, handler.verify(parsed, rt, "settle", async_v1.NOW), handler.price(parsed))
            with _pinned_wall_time(async_v1.NOW):
                SpannerSettleOutbox(db, store._param_types).enqueue(replace(row, async_version=None, payload_hash=None))
            return ctx.record(raw, rt, stg, store, db, synchronous=True)
        # zero_reap_sync_settle_conflict_raced_pending_insert
        orig_zr = SpannerStore.typed_record_zero_reap_settle
        inserted = [False]

        def _insert_conflict_then_zr(self: Any, *args: Any, **kwargs: Any) -> Any:
            if not inserted[0] and self is store:
                inserted[0] = True
                parsed_d = handler.parse(diff_raw)
                row_d = handler.intent(parsed_d, handler.verify(parsed_d, rt, "settle", async_v1.NOW), handler.price(parsed_d))
                with _clear_booking_actor(), _independent_transaction(), storage_gcp_async_settle.admit_zero_reap_settle(True):
                    storage_gcp_async_settle.enqueue(SpannerSettleOutbox(db, store._param_types), row_d, float("inf"))
            return orig_zr(self, *args, **kwargs)

        with _patch_attr(SpannerStore, "typed_record_zero_reap_settle", _insert_conflict_then_zr):
            rec = ctx.record(raw, rt, stg, store, db, synchronous=True)
        assert inserted[0] is True
        return rec

    if fault_id in (
        "zero_reap_async_duplicate_on_excluded_reconciles",
        "zero_reap_async_duplicate_on_price_error_reconciles",
        "zero_reap_async_duplicate_on_admission_disabled_reconciles",
    ):
        case = _seeded_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag=f"fault_replay:{fault_id}")
        stg_override = (
            async_v1_refused.make_settings(async_settle_handoff_mode="outbox", async_settle_enabled=False)
            if fault_id == "zero_reap_async_duplicate_on_admission_disabled_reconciles"
            else None
        )
        store, db, rt, stg, _ts = _seed_zero_reaped_outbox(case, settings=stg_override)
        raw = case.wire_bytes()
        _enqueue_async_intent(store, db, rt, raw)
        if fault_id == "zero_reap_async_duplicate_on_excluded_reconciles":
            replay_raw = async_v1_refused._mutate_retry_bytes(case, "exclusion")
        elif fault_id == "zero_reap_async_duplicate_on_price_error_reconciles":
            replay_raw = async_v1_refused._mutate_retry_bytes(case, "price")
        else:
            replay_raw = raw
        return ctx.record(replay_raw, rt, stg, store, db, synchronous=False)

    if fault_id == "zero_reap_sync_refund_no_generation":
        case = _seeded_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, kind="refund", fixture="outbox", tag=f"fault_replay:{fault_id}")
        store, db, rt, stg, _ts = _seed_zero_reaped_outbox(case)
        return ctx.record(case.wire_bytes(), rt, stg, store, db, kind="refund", synchronous=True)

    if fault_id == "zero_reap_sync_settle_race_loser_rereads_winner":
        case = _seeded_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag=f"fault_replay:{fault_id}")
        store, db, rt, stg, _ts = _seed_zero_reaped_outbox(case)
        orig_zr = SpannerStore.typed_record_zero_reap_settle
        state = {"fired": False, "in_winner": False}

        def _winner_first(self: Any, *args: Any, **kwargs: Any) -> Any:
            if state["in_winner"] or self is not store:
                return orig_zr(self, *args, **kwargs)
            if not state["fired"]:
                state["fired"] = True
                state["in_winner"] = True
                try:
                    with _clear_booking_actor(), _booking_actor("worker"):
                        won = self.typed_record_zero_reap_settle(*args, **kwargs)
                    assert won is not None and won[0].finalized is True
                finally:
                    state["in_winner"] = False
            return orig_zr(self, *args, **kwargs)

        with _patch_attr(SpannerStore, "typed_record_zero_reap_settle", _winner_first):
            rec = ctx.record(case.wire_bytes(), rt, stg, store, db, synchronous=True)
        assert state["fired"] is True
        return rec

    if fault_id == "zero_reap_sync_competing_zero_reap_after_initial_read":
        case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag=f"fault_replay:{fault_id}")
        rt, stg = case.handler_runtime(), case.handler_settings()
        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(case, runtime=rt, settings=stg)
        reap_now = dt.datetime.fromtimestamp(async_v1.NOW, dt.UTC)
        db.reservations[rid]["expires_at"] = reap_now - dt.timedelta(seconds=1)
        orig_tfg = SpannerStore.typed_finalize_gateway
        reaped = [False]

        def _reap_before_finalize(self: Any, *args: Any, **kwargs: Any) -> Any:
            if not reaped[0] and self is store:
                reaped[0] = True
                with _clear_booking_actor(), _booking_actor("worker"):
                    store.reap_expired_reservations_result(now=reap_now, limit=200, snapshot_booking_enabled=False)
                _commit_zero_reap_stamp(db, aid, reap_now)
            return orig_tfg(self, *args, **kwargs)

        with _patch_attr(SpannerStore, "typed_finalize_gateway", _reap_before_finalize):
            rec = ctx.record(case.wire_bytes(), rt, stg, store, db, synchronous=True)
        assert reaped[0] is True
        return rec

    if fault_id in (
        "zero_reap_sync_leased_finalize_race_recovers",
        "zero_reap_sync_leased_undecided_recovers",
        "zero_reap_sync_leased_undecided_expired_recovers",
        "zero_reap_sync_leased_undecided_expired_guarded_mark_recovers",
    ):
        is_guarded_mark = fault_id == "zero_reap_sync_leased_undecided_expired_guarded_mark_recovers"
        case = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag=f"fault_replay:{fault_id}")
        raw = case.wire_bytes()
        rt = case.handler_runtime()
        stg = async_v1_refused.make_settings(
            async_settle_handoff_mode="outbox",
            fastpath_pilot_workspaces=async_v1.WORKSPACE_ID,
            async_settle_fastpath_overlap_workspaces=async_v1.WORKSPACE_ID,
        )
        store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(
            case, runtime=rt, settings=stg,
            fastpath_envelope="sealed-overlap", fastpath_end_of_life="2099-01-01T00:00:00Z",
            stage_d_boot_kid="boot-corpus-v1",
        )
        open_auth = store.get_gateway_authorization(aid)
        assert open_auth is not None
        if fault_id in (
            "zero_reap_sync_leased_undecided_expired_recovers",
            "zero_reap_sync_leased_undecided_expired_guarded_mark_recovers",
        ):
            with _swap_store(store):
                acc, exc = _setup_invoke(raw, runtime=rt, settings=stg, synchronous=False)
                assert exc is None and acc is not None and acc.status_code == 202
            if is_guarded_mark:
                # One attempt below max_attempts=8 so unguarded failure would transition to dead.
                db.settle_outbox[(aid, "settle")].update(attempts=7, last_error="prior failure")
            target_now = async_v1.NOW + 10_801
        else:
            target_now = async_v1.NOW
        reap_now = dt.datetime.fromtimestamp(target_now, dt.UTC)
        pinned_apply_dt = _pinned_dt_module(reap_now)
        fd_answer: dict[str, Any] = (
            {"Status": "won", "Kind": "settle", "Charge": 75, "Outcome": "", "Cost": 0, "CostKnown": False}
            if fault_id == "zero_reap_sync_leased_finalize_race_recovers"
            else {"Status": "settled", "Outcome": "pending", "CostKnown": False, "Cost": 0}
        )
        fd_client = _make_front_door_client(fd_answer)
        raced = [False]
        guarded_mark_ran = [False]

        def _do_leased_zero_reap() -> None:
            if raced[0]:
                return
            raced[0] = True
            with _clear_booking_actor(), _booking_actor("worker"):
                fin = store.typed_finalize_leased_result(
                    aid, success=False, actual_microdollars=0,
                    selected_usage_type=UsageType.CREDITS, authorization_snapshot=open_auth, mark_intent=None,
                )
            assert fin is not None and fin[0].finalized is True
            _commit_zero_reap_stamp(db, aid, reap_now)

        orig_fwd = fastpath_settle.forward_terminal
        orig_mark = SpannerSettleOutbox.mark

        def _fwd_then_reap(*args: Any, **kwargs: Any) -> Any:
            try:
                return orig_fwd(*args, **kwargs)
            finally:
                _do_leased_zero_reap()

        def _reap_before_guarded_mark(self: Any, *args: Any, **kwargs: Any) -> Any:
            if not guarded_mark_ran[0] and getattr(self, "_database", _MISSING) is db:
                assert kwargs.get("done") is False and kwargs.get("guard_zero_reap") is True, kwargs
                assert db.gateway_authorizations[aid].get("settled") is False
                _do_leased_zero_reap()
                res = orig_mark(self, *args, **kwargs)
                assert res == "pending", res
                ob_now = db.settle_outbox[(aid, "settle")]
                assert ob_now["status"] == "pending" and ob_now["attempts"] == 7, ob_now
                assert ob_now["last_error"] == "zero-reap reconciliation pending", ob_now
                guarded_mark_ran[0] = True
                return res
            return orig_mark(self, *args, **kwargs)

        race_ctx: Any = (
            _patch_attr(SpannerSettleOutbox, "mark", _reap_before_guarded_mark)
            if is_guarded_mark
            else _patch_attr(fastpath_settle, "forward_terminal", _fwd_then_reap)
        )
        with (
            _patch_attr(tr_config, "get_settings", lambda: stg),
            _patch_attr(internal_gateway, "_fastpath_front_door", lambda _s: fd_client),
            _patch_attr(settle_outbox_apply, "dt", pinned_apply_dt),
            race_ctx,
        ):
            rec = ctx.record(raw, rt, stg, store, db, synchronous=True, now=target_now)
        assert raced[0] is True
        if is_guarded_mark:
            assert guarded_mark_ran[0] is True
        return rec

    if fault_id in (
        "zero_reap_memory_fresh_accept_does_not_resolve",
        "zero_reap_memory_duplicate_does_not_reconcile",
    ):
        case = _seeded_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="memory", mode="async", tag=f"fault_replay:{fault_id}")
        store, db, rt, stg, _ts = _seed_zero_reaped_outbox(case)
        raw = case.wire_bytes()
        if fault_id == "zero_reap_memory_duplicate_does_not_reconcile":
            with _swap_store(store):
                acc, exc = _setup_invoke(raw, runtime=rt, settings=stg, synchronous=False)
                assert exc is None and acc is not None and acc.status_code == 202
        return ctx.record(raw, rt, stg, store, db, synchronous=False)

    if fault_id == "zero_reap_uncertain_sdk_unknown_maps_503":
        case = _seeded_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag=f"fault_replay:{fault_id}")
        store, db, rt, stg, _ts = _seed_zero_reaped_outbox(case)
        orig_get = SpannerSettleOutbox.get
        orig_finish = handler.finish
        hits = [0]
        finish_get_hits = [0]
        finish_mapped = [0]

        def _fail_finish_get(self: Any, auth_id: str, intent_kind: str) -> Any:
            hits[0] += 1
            # Inject at the outbox.get inside _finish (async_settle_handler.py:438),
            # after the two lookups in _handle (lines 583 and 612).
            if sys._getframe(1).f_code is _INNER_FINISH_CODE:
                finish_get_hits[0] += 1
                raise Unknown("uncertain rpc status")
            return orig_get(self, auth_id, intent_kind)

        def _watch_finish(*args: Any, **kwargs: Any) -> Any:
            try:
                return orig_finish(*args, **kwargs)
            except HTTPException as exc:
                assert exc.status_code == 503 and isinstance(exc.__cause__, Unknown), (exc.status_code, exc.__cause__)
                finish_mapped[0] += 1
                raise

        with (
            _patch_attr(SpannerSettleOutbox, "get", _fail_finish_get),
            _patch_attr(handler, "finish", _watch_finish),
        ):
            rec = ctx.record(case.wire_bytes(), rt, stg, store, db, synchronous=True)
        assert hits[0] == 3 and finish_get_hits[0] == 1 and finish_mapped[0] == 1, (
            hits, finish_get_hits, finish_mapped,
        )
        return rec

    return None


_FAULT_FAMILY_RECORDERS: tuple[Callable[[str, _FaultContext], dict[str, Any] | None], ...] = (
    _record_leased_disposition_fault,
    _record_credit_and_debt_fault,
    _record_activity_repair_fault,
    _record_admission_health_fault,
    _record_outbox_row_fault,
    _record_zero_reap_fault,
    _record_other_storage_fault,
)


def record_storage_fault(
    fault_id: str,
    *,
    commit_window_start: dt.datetime | None = None,
    runner: asyncio.Runner | None = None,
) -> dict[str, Any]:
    """Inject the deferred storage fault `fault_id` and record real `handler.handle`'s answer."""
    if fault_id in async_v1_refused.LOOKUP_INTERLEAVING_BY_ID:
        rec, _trace = run_lookup_interleaving_fault(
            fault_id, commit_window_start=commit_window_start, runner=runner,
        )
        return rec
    base_outbox = async_v1.build_case(raw_usage={"input_tokens": 100, "output_tokens": 50}, observed={}, fixture="outbox", tag="fault_replay:outbox_base")
    ctx = _FaultContext(
        fault_id=fault_id,
        window_start=dt.datetime.now(dt.UTC) if commit_window_start is None else commit_window_start,
        runner=runner,
        base_mem=async_v1.baseline_case(),
        base_outbox=base_outbox,
        diff_outbox=async_v1.build_case(raw_usage={"input_tokens": 200, "output_tokens": 50}, observed={}, fixture="outbox", tag="fault_replay:outbox_diff"),
        outbox_raw=base_outbox.wire_bytes(),
    )
    with _observe_followups():
        for recorder in _FAULT_FAMILY_RECORDERS:
            matched = recorder(fault_id, ctx)
            if matched is not None:
                return matched
    raise KeyError(f"unknown deferred storage fault: {fault_id!r}")



def collect_answers(
    cases: Sequence[async_v1.AsyncV1Case] | None = None,
    refused: Sequence[async_v1.RefusedCase] | None = None,
    *, include_state_scenarios: bool = True, include_storage_faults: bool = True,
) -> list[dict[str, Any]]:
    """Replay every emitted case, state scenario, and storage fault and return sorted answer records."""
    counted_cases = async_v1.generate_cases() if cases is None else cases
    refused_cases = async_v1.generate_refused_cases() if refused is None else refused
    unseeded_pair = make_fake_store(request_record_write_mode="typed")
    unseeded_store, unseeded_db = unseeded_pair
    records: list[dict[str, Any]] = []
    commit_window_start = dt.datetime.now(dt.UTC)
    with (
        pinned_settle_handler_budgets(),
        _observe_followups(),
        asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner,
    ):
        for case in counted_cases:
            rt, stg = case.handler_runtime(), case.handler_settings()
            store, db, _claims, seeded = prepare_store_for_counted_case(
                case, runtime=rt, settings=stg, synchronous=case.synchronous, shared_store=unseeded_pair,
            )
            with _async_v1_test_helpers.install_catalog_lifecycle_for_case(case) as catalog_lifecycle:
                records.append(_record_handle_call(
                    case_id=case.tag, group="counted", raw=case.wire_bytes(), kind=case.kind,
                    runtime=rt, settings=stg, synchronous=case.synchronous, now=async_v1.NOW,
                    store=store, db=db, catalog_lifecycle=catalog_lifecycle, commit_window_start=commit_window_start,
                    runner=runner,
                ))
            if not seeded:
                assert not unseeded_db.settle_outbox, (case.tag, unseeded_db.settle_outbox)
        for rc in refused_cases:
            records.append(_record_handle_call(
                case_id=rc.tag, group="refused", raw=rc.wire_bytes(), kind=rc.kind,
                runtime=rc.handler_runtime(), settings=rc.handler_settings(), synchronous=rc.synchronous,
                now=async_v1.NOW, store=unseeded_store, db=unseeded_db, commit_window_start=commit_window_start,
                runner=runner,
            ))
            assert not unseeded_db.settle_outbox, (rc.tag, unseeded_db.settle_outbox)
        if include_state_scenarios:
            for outcome in async_v1_refused.REPLAY_STATE_OUTCOMES:
                sc = async_v1_refused.prepare_replay_state_scenario(
                    outcome.outcome_id, seed_reservation=_async_v1_test_helpers.seed_open_reservation_for_case, invoke=_setup_invoke,
                )
                records.append(_record_handle_call(
                    case_id=outcome.outcome_id, group="state", raw=sc.raw, kind=sc.kind, runtime=sc.runtime,
                    settings=sc.settings, synchronous=sc.synchronous, now=sc.now, store=sc.store, db=sc.db,
                    commit_window_start=commit_window_start, runner=runner,
                    defer_milestone_workspaces=sc.defer_milestone_workspaces,
                ))
        if include_storage_faults:
            for fault in async_v1_refused.REPLAY_STORAGE_FAULTS:
                records.append(record_storage_fault(fault.fault_id, commit_window_start=commit_window_start, runner=runner))
    records.sort(key=lambda rec: str(rec["id"]))
    ids = [str(rec["id"]) for rec in records]
    if len(set(ids)) != len(ids):
        seen: set[str] = set()
        dups = sorted({cid for cid in ids if cid in seen or seen.add(cid)})  # type: ignore[func-returns-value]
        raise AssertionError(f"duplicate answer record ids: {dups}")
    return records


def serialize_answers(records: Sequence[Mapping[str, Any]]) -> str:
    """Serialize answer records as deterministic JSONL sorted by `id` with lead keys first."""
    ordered = sorted(records, key=lambda rec: str(rec["id"]))
    return "".join(_serialize_record(rec) + "\n" for rec in ordered)


def write_answers(records: Sequence[Mapping[str, Any]], path: Path = ANSWERS_PATH) -> Path:
    """Write canonical JSONL answer records to `path`."""
    path.write_text(serialize_answers(records), encoding="utf-8")
    return path


def load_answers(path: Path = ANSWERS_PATH) -> dict[str, dict[str, Any]]:
    """Load canonical JSONL answer records from `path`, verifying unique sorted ids."""
    records: dict[str, dict[str, Any]] = {}
    prev_id: str | None = None
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        rec = json.loads(line)
        if not isinstance(rec, dict) or not isinstance(rec.get("id"), str):
            raise AssertionError(f"{path}:{lineno}: record must be a JSON object with string 'id'")
        cid = rec["id"]
        if prev_id is not None and cid <= prev_id:
            raise AssertionError(f"{path}:{lineno}: ids out of order ({prev_id!r} -> {cid!r})")
        prev_id = cid
        records[cid] = rec
    return records


def diff_answers(
    expected: Mapping[str, Mapping[str, Any]],
    actual: Mapping[str, Mapping[str, Any]],
) -> tuple[list[str], list[str], list[tuple[str, list[str]]]]:
    """Return `(added, removed, changed)` where `changed` lists `(case_id, differing_fields)`."""
    expected_ids, actual_ids = set(expected), set(actual)
    added, removed = sorted(actual_ids - expected_ids), sorted(expected_ids - actual_ids)
    changed: list[tuple[str, list[str]]] = []
    for cid in sorted(expected_ids & actual_ids):
        exp_rec, act_rec = expected[cid], actual[cid]
        diff_fields = [
            field for field in sorted(set(exp_rec) | set(act_rec))
            if ((exp_rec.get(field, _MISSING) is _MISSING) != (act_rec.get(field, _MISSING) is _MISSING))
            or (
                exp_rec.get(field, _MISSING) is not _MISSING
                and _canonical_json(exp_rec[field]) != _canonical_json(act_rec[field])
            )
        ]
        if diff_fields:
            changed.append((cid, diff_fields))
    return added, removed, changed


def _iter_leaf_diffs(left: Any, right: Any, path: str) -> Iterator[tuple[str, Any, Any]]:
    """Yield `(dotted_path, old_val, new_val)` for every leaf difference with strict type checks."""
    if left is _MISSING or right is _MISSING or type(left) is not type(right):
        yield (path, left, right)
        return
    if isinstance(left, dict):
        for key in sorted(set(left) | set(right)):
            sub = f"{path}.{key}" if path else key
            yield from _iter_leaf_diffs(left.get(key, _MISSING), right.get(key, _MISSING), sub)
        return
    if isinstance(left, list):
        if len(left) != len(right):
            yield (f"{path}.length", len(left), len(right))
        for idx in range(min(len(left), len(right))):
            yield from _iter_leaf_diffs(left[idx], right[idx], f"{path}[{idx}]")
        return
    if left != right:
        yield (path, left, right)


def _format_diff_value(val: Any, *, show_type: bool) -> str:
    if val is _MISSING:
        return "<missing>"
    if val is None:
        return "null"
    rendered = _canonical_json(val)
    if len(rendered) > MAX_DIFF_VALUE_CHARS:
        rendered = rendered[: MAX_DIFF_VALUE_CHARS - 3] + "..."
    return f"{rendered} ({type(val).__name__})" if show_type else rendered


def _format_diff(
    expected: Mapping[str, Mapping[str, Any]],
    actual: Mapping[str, Mapping[str, Any]],
    added: Sequence[str],
    removed: Sequence[str],
    changed: Sequence[tuple[str, list[str]]],
) -> list[str]:
    """Bounded recursive difference reporter emitting `case  section.field  old -> new` lines."""
    lines: list[str] = []
    for label, prefix, ids in (("added", "+", added), ("removed", "-", removed)):
        if ids:
            lines.append(f"  {label} ({len(ids)}):")
            for cid in ids[:MAX_DIFF_ADDED_REMOVED]:
                lines.append(f"    {prefix} {cid}")
            if len(ids) > MAX_DIFF_ADDED_REMOVED:
                lines.append(f"    ... and {len(ids) - MAX_DIFF_ADDED_REMOVED} more {label} case(s)")
    if changed:
        lines.append(f"  changed ({len(changed)}):")
        shown_cases = 0
        for cid, fields in changed:
            if shown_cases >= MAX_DIFF_CASES or len(lines) >= MAX_DIFF_LINES:
                remaining = len(changed) - shown_cases
                lines.append(f"    ... truncated ({remaining} more changed case(s) omitted)")
                break
            shown_cases += 1
            leaf_diffs: list[tuple[str, Any, Any]] = []
            for field in fields:
                leaf_diffs.extend(
                    _iter_leaf_diffs(expected[cid].get(field, _MISSING), actual[cid].get(field, _MISSING), field)
                )
            for path, old_val, new_val in leaf_diffs[:MAX_DIFF_FIELDS_PER_CASE]:
                if len(lines) >= MAX_DIFF_LINES:
                    break
                type_mismatch = (
                    old_val is not _MISSING
                    and new_val is not _MISSING
                    and old_val is not None
                    and new_val is not None
                    and type(old_val) is not type(new_val)
                )
                old_s = _format_diff_value(old_val, show_type=type_mismatch)
                new_s = _format_diff_value(new_val, show_type=type_mismatch)
                lines.append(f"    {cid}  {path}  {old_s} -> {new_s}")
            if len(leaf_diffs) > MAX_DIFF_FIELDS_PER_CASE and len(lines) < MAX_DIFF_LINES:
                lines.append(f"    ... and {len(leaf_diffs) - MAX_DIFF_FIELDS_PER_CASE} more field(s) in {cid}")
    return lines


def assert_answers_match(
    cases: Sequence[async_v1.AsyncV1Case] | None = None,
    refused: Sequence[async_v1.RefusedCase] | None = None,
    *,
    path: Path = ANSWERS_PATH,
    include_state_scenarios: bool = True,
    include_storage_faults: bool = True,
) -> dict[str, dict[str, Any]]:
    """Replay every case, state scenario, and fault and compare strictly against `path`."""
    expected = load_answers(path)
    actual_list = collect_answers(
        cases, refused,
        include_state_scenarios=include_state_scenarios,
        include_storage_faults=include_storage_faults,
    )
    actual = {str(rec["id"]): rec for rec in actual_list}
    added, removed, changed = diff_answers(expected, actual)
    if added or removed or changed:
        raise AssertionError("\n".join([
            f"async-v1 recorded answers mismatch ({len(added)} added, {len(removed)} removed, {len(changed)} changed):",
            *_format_diff(expected, actual, added, removed, changed),
            f"Review the behavioral changes and regenerate with:\n  {REGENERATE_COMMAND}",
        ]))
    return actual


def _setup_standalone_env() -> None:
    os.environ["TR_STORAGE_BACKEND"] = "memory"
    os.environ.setdefault("PYTEST_CURRENT_TEST", "async_v1_answers")
    import tests.catalog_freshness_freeze  # noqa: F401
    import tests.catalog_vehicles  # noqa: F401
    import tests.lifecycle_freeze  # noqa: F401
    import trusted_router.main  # noqa: F401

    logging.getLogger("trusted_router").setLevel(logging.WARNING)
    shape_counts.FLUSHER.enabled = False
    shape_counts.FLUSHER.stop()
    shape_counts.OUT.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record or check async-v1 real-handler answers.")
    parser.add_argument("--write", action="store_true", help=f"Write recorded answers to {ANSWERS_PATH} (or --path).")
    parser.add_argument("--path", type=Path, default=ANSWERS_PATH, help="Path to the JSONL answers file.")
    args = parser.parse_args(list(argv) if argv is not None else None)
    _setup_standalone_env()
    t0 = time.perf_counter()
    records = collect_answers()
    elapsed = time.perf_counter() - t0
    if args.write:
        write_answers(records, args.path)
        print(f"wrote {args.path} records={len(records)} bytes={args.path.stat().st_size} elapsed={elapsed:.3f}s")
        return 0
    expected = load_answers(args.path)
    actual = {str(rec["id"]): rec for rec in records}
    added, removed, changed = diff_answers(expected, actual)
    if added or removed or changed:
        print(f"MISMATCH: added={len(added)} removed={len(removed)} changed={len(changed)}", file=sys.stderr)
        for line in _format_diff(expected, actual, added, removed, changed):
            print(line, file=sys.stderr)
        return 1
    print(f"OK: {len(records)} records match {args.path} elapsed={elapsed:.3f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
