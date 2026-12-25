"""Durable settle outbox — native-Spanner storage (docs/design/durable-settle-outbox.md).

A native `tr_settle_outbox` table, NOT the broadcast entity/upsert store: the
exactly-once guarantee needs INSERT-as-claim (raises ALREADY_EXISTS on a
duplicate PK) plus lease-fenced conditional-DML, the same primitives
`storage_gcp_counter_dml` uses for `tr_reservation`. This module mirrors the
broadcast durable-job STATE MACHINE (pending -> done/dead + lease + exponential
backoff + max_attempts) but keeps its own persistence.

Increment 1 (this module): the storage layer + a `has_intent` predicate for the
reaper guard. The reaper wiring, the enqueue-at-settle call, the drain worker,
and the frozen-cost finalize primitive land in later increments; nothing here is
called on the live settle/reaper path yet.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from google.api_core.exceptions import FailedPrecondition

from trusted_router.storage_gcp_batch_dml import DmlStatement, execute_batch_dml
from trusted_router.storage_gcp_counter_dml import (
    clear_reservation_retention,
    reservation_retention_clear_statement,
)
from trusted_router.storage_gcp_io import run_in_transaction_with_retry
from trusted_router.storage_gcp_request_records import (
    clear_gateway_authorization_retention,
    gateway_authorization_retention_clear_statement,
    read_gateway_authorization,
)
from trusted_router.storage_models import AutoRefillOutboxRow, GatewayAuthorization, SettleOutboxRow

# Column order shared by INSERT and the row-tuple SELECTs (keep in sync with the
# DDL in scripts/deploy/migrate_typed_counters.sh).
OUTBOX_COLUMNS = [
    "authorization_id",
    "intent_kind",
    "settle_origin",
    "reservation_id",
    "actual_cost_micro",
    "selected_endpoint_id",
    "model_id",
    "selected_usage_type",
    "settle_body",
    "status",
    "attempts",
    "last_error",
    "next_attempt_at",
    "lease_owner",
    "leased_until",
    "created_at",
    "updated_at",
    "terminal_at",
    "async_version",
    "workspace_id",
    "snapshot_hash",
    "payload_hash",
]

AUTO_REFILL_COLUMNS = [
    "authorization_id",
    "auto_refill_workspace_id",
    "auto_refill_status",
    "auto_refill_attempts",
    "auto_refill_last_error",
    "auto_refill_next_attempt_at",
    "auto_refill_lease_owner",
    "auto_refill_leased_until",
    "auto_refill_enqueued_at",
    "auto_refill_updated_at",
    "auto_refill_terminal_at",
]
INSERT_COLUMNS = [*OUTBOX_COLUMNS[:-4], *AUTO_REFILL_COLUMNS[1:]]

# Statuses that must FREEZE the hold — the reaper may not free-release a
# reservation whose authorization still has an outbox row in one of these
# (pending = will be drained; dead = drain gave up, a human must resolve).
# `release_approved` is deliberately excluded: it is the human's explicit ok to
# let the reaper free the hold. `done` means the charge already applied.
GUARD_STATUSES = ("pending", "dead")
_GUARD_STATUS_SQL = ", ".join(f"'{status}'" for status in GUARD_STATUSES)

# The reaper-guard predicate. SINGLE SOURCE OF TRUTH for this SQL: it is
# executed on a snapshot by has_intent (advisory pre-scan), on a snapshot by
# the reaper's advisory skip, and INSIDE settle_atomic's read-write
# transaction (the real interlock, MF2). Guard statuses come from
# GUARD_STATUSES; update the tuple, not the SQL literals.
GUARD_COUNT_SQL = (
    "SELECT COUNT(*) FROM tr_settle_outbox WHERE authorization_id=@aid "  # noqa: S608
    f"AND status IN ({_GUARD_STATUS_SQL})"
)
# Enqueue outcomes.
ENQ_INSERTED = "inserted"  # new pending row
ENQ_REFRESHED = "refreshed"  # existing pending row's frozen inputs updated
ENQ_EXISTS_TERMINAL = "terminal"  # existing done/dead/release_approved row — left as is
ENQ_LEASED = "leased"  # existing pending row is actively leased by a drain — deferred


def _defer_retention_tx(
    transaction: Any, param_types: Any, authorization_id: str, reservation_id: Any
) -> None:
    """Keep both referenced records TTL-ineligible (see _defer_retention)."""
    clear_gateway_authorization_retention(transaction, param_types, authorization_id)
    if reservation_id:
        clear_reservation_retention(transaction, param_types, str(reservation_id))


def _resolve_done_retention_tx(
    transaction: Any,
    param_types: Any,
    *,
    authorization_id: str,
    intent_kind: str,
    reservation_id: Any,
    now: str,
) -> None:
    """After an intent row goes ``done``: arm or defer retention on the shared
    authorization and reservation records, in the SAME transaction.

    The PK is (authorization_id, intent_kind): settle and refund coexist by
    design, so shared records must outlive the last pending/dead intent, not
    merely the first one to finish. Skipping the arm is not enough when a
    sibling is outstanding: a winning claim (or a rolling legacy finalize) may
    have ALREADY armed terminal_at after this row was enqueued, so the shared
    records would stay TTL-eligible while the sibling intent is outstanding.

    Shared by ``SpannerSettleOutbox.mark`` (the standalone commit) and
    ``mark_done_unleased_tx`` (inside the finalize commit) so the two cannot
    drift: the fold moved the mark, it must not move the retention contract.
    """
    statements = done_retention_statements(
        param_types, authorization_id=authorization_id, intent_kind=intent_kind,
        reservation_id=reservation_id, now=now,
    )
    execute_batch_dml(transaction, statements, [(0, 1)] * len(statements))


def done_retention_statements(
    param_types: Any, *, authorization_id: str, intent_kind: str,
    reservation_id: Any, now: str,
) -> list[DmlStatement]:
    """Resolve TTL in SQL against this transaction's current outbox range.

    Clear even an active record when a sibling is pending/dead. Otherwise arm
    only settled, unarmed records with no outstanding intent for THEIR auth;
    the reservation can reference a different auth in rolling/repair data.
    Never extend an already armed deadline.
    """
    sibling = (
        "EXISTS (SELECT 1 FROM tr_settle_outbox s WHERE s.authorization_id=@aid "  # noqa: S608
        f"AND s.intent_kind != @kind AND s.status IN ({_GUARD_STATUS_SQL}))"
    )
    statements = []
    targets = [("tr_gateway_authorization", "authorization_id", authorization_id)]
    if reservation_id:
        targets.append(("tr_reservation", "reservation_id", str(reservation_id)))
    for table, key, value in targets:
        sql = (
            f"UPDATE {table} SET terminal_at=IF({sibling}, NULL, @now) "  # noqa: S608
            f"WHERE {key}=@record_id AND IF({sibling}, terminal_at IS NOT NULL, "
            "settled=true AND terminal_at IS NULL AND NOT EXISTS "
            "(SELECT 1 FROM tr_settle_outbox o "
            f"WHERE o.authorization_id = {table}.authorization_id "
            f"AND o.status IN ({_GUARD_STATUS_SQL})))"
        )
        statements.append((
            sql,
            {"aid": authorization_id, "kind": intent_kind, "record_id": value, "now": now},
            {"aid": param_types.STRING, "kind": param_types.STRING,
             "record_id": param_types.STRING, "now": param_types.TIMESTAMP},
        ))
    return statements


def intent_insert_statements(
    param_types: Any,
    row: SettleOutboxRow,
    *,
    now: str,
    next_attempt_at: str,
    resolved: bool = False,
    async_metadata: bool = False,
    refill_next_attempt_at: str | None = None,
) -> list[DmlStatement]:
    """INSERT-as-claim of one intent, plus the retention clears the intent implies.

    ``enqueue`` writes the pending intent. ``resolved=True`` writes the same row
    in exactly the state ``mark(done=True)`` leaves a just-enqueued, unleased row:
    status done, one attempt, ``terminal_at`` armed, frozen body dropped and no
    settlement due time (so it never enters the sparse due index). The one-commit
    settle records and resolves its intent in the commit that applies the charge.
    Refill work is attached identically either way: it has its own due time,
    ``refill_next_attempt_at``, the settlement's ``next_attempt_at`` unless given.

    Both callers share this builder so a fold cannot silently drop the enqueue's
    retention clears (lesson: folding moves only the statements you copy). Row
    counts: ``intent_insert_counts``. The INSERT raises ALREADY_EXISTS when the
    intent is already recorded; callers own that replay.
    """
    pt = param_types
    auto_refill_requested = row.auto_refill_workspace_id is not None
    columns = [*INSERT_COLUMNS, *OUTBOX_COLUMNS[-4:]] if async_metadata else INSERT_COLUMNS
    cols = ", ".join(columns)
    binds = ", ".join(f"@{c}" for c in columns)
    values = {
        "authorization_id": row.authorization_id,
        "intent_kind": row.intent_kind,
        "settle_origin": row.settle_origin,
        "reservation_id": row.reservation_id,
        "actual_cost_micro": int(row.actual_cost_micro),
        "selected_endpoint_id": row.selected_endpoint_id,
        "model_id": row.model_id,
        "selected_usage_type": row.selected_usage_type,
        "settle_body": None if resolved else row.settle_body,
        "status": "done" if resolved else "pending",
        "attempts": 1 if resolved else 0,
        "last_error": None,
        "next_attempt_at": None if resolved else next_attempt_at,
        "lease_owner": None,
        "leased_until": None,
        "created_at": now,
        "updated_at": now,
        "terminal_at": now if resolved else None,
        "auto_refill_workspace_id": row.auto_refill_workspace_id,
        "auto_refill_status": "pending" if auto_refill_requested else None,
        "auto_refill_attempts": 0,
        "auto_refill_last_error": None,
        "auto_refill_next_attempt_at": (
            (refill_next_attempt_at or next_attempt_at) if auto_refill_requested else None
        ),
        "auto_refill_lease_owner": None,
        "auto_refill_leased_until": None,
        "auto_refill_enqueued_at": now if auto_refill_requested else None,
        "auto_refill_updated_at": now if auto_refill_requested else None,
        "auto_refill_terminal_at": None,
    }
    types = {
        "authorization_id": pt.STRING,
        "intent_kind": pt.STRING,
        "settle_origin": pt.STRING,
        "reservation_id": pt.STRING,
        "actual_cost_micro": pt.INT64,
        "selected_endpoint_id": pt.STRING,
        "model_id": pt.STRING,
        "selected_usage_type": pt.STRING,
        "settle_body": pt.STRING,
        "status": pt.STRING,
        "attempts": pt.INT64,
        "last_error": pt.STRING,
        "next_attempt_at": pt.TIMESTAMP,
        "lease_owner": pt.STRING,
        "leased_until": pt.TIMESTAMP,
        "created_at": pt.TIMESTAMP,
        "updated_at": pt.TIMESTAMP,
        "terminal_at": pt.TIMESTAMP,
        "auto_refill_workspace_id": pt.STRING,
        "auto_refill_status": pt.STRING,
        "auto_refill_attempts": pt.INT64,
        "auto_refill_last_error": pt.STRING,
        "auto_refill_next_attempt_at": pt.TIMESTAMP,
        "auto_refill_lease_owner": pt.STRING,
        "auto_refill_leased_until": pt.TIMESTAMP,
        "auto_refill_enqueued_at": pt.TIMESTAMP,
        "auto_refill_updated_at": pt.TIMESTAMP,
        "auto_refill_terminal_at": pt.TIMESTAMP,
    }
    if async_metadata:
        values.update(async_version=1, workspace_id=row.workspace_id,
                      snapshot_hash=row.snapshot_hash, payload_hash=row.payload_hash)
        types.update({"async_version": pt.INT64, "workspace_id": pt.STRING,
                      "snapshot_hash": pt.STRING, "payload_hash": pt.STRING})
    statements = [
        (
            f"INSERT INTO tr_settle_outbox ({cols}) VALUES ({binds})",  # noqa: S608 - fixed columns
            values,
            types,
        ),
        gateway_authorization_retention_clear_statement(pt, row.authorization_id),
    ]
    if row.reservation_id:
        statements.append(reservation_retention_clear_statement(pt, str(row.reservation_id)))
    return statements


def intent_insert_counts(statements: list[DmlStatement]) -> list[tuple[int, ...]]:
    """The INSERT must create its row; each retention UPDATE may find nothing to do."""
    return [(1,), *[(0, 1)] * (len(statements) - 1)]


def resolved_intent_statements(
    param_types: Any,
    row: SettleOutboxRow,
    *,
    initial_delay_seconds: int = 0,
) -> list[DmlStatement]:
    """The one-commit settle's outbox writes, in the order the two commits made them.

    First the enqueue's own statements (the INSERT, already resolved, and its
    retention clears), then the done-mark's retention resolution: arm both
    shared records, or keep them TTL-ineligible while a sibling intent is
    pending/dead. One ``now`` is shared, as one done-mark would. The caller has
    already claimed the reservation in the same batch; the claim's deferred
    ``terminal_at`` is what the resolution below arms. Every statement after the
    INSERT is a retention UPDATE, so ``intent_insert_counts`` covers the list.
    """
    if not row.reservation_id:
        raise ValueError("a one-commit settle intent names its reservation")
    now = _iso_now()
    next_attempt_at = (
        _iso_after_seconds(initial_delay_seconds) if initial_delay_seconds > 0 else now
    )
    return [
        *intent_insert_statements(
            param_types, row, now=now, next_attempt_at=next_attempt_at, resolved=True,
        ),
        *done_retention_statements(
            param_types, authorization_id=row.authorization_id, intent_kind=row.intent_kind,
            reservation_id=row.reservation_id, now=now,
        ),
    ]


# Sequential callers consume the authoritative reservation ID before retention.
# Speculative callers below guard their candidate ID and discard on a miss.
_DONE_ROW_SQL = (
    "UPDATE tr_settle_outbox SET status=@status, attempts=COALESCE(attempts, 0)+1, "
    "last_error=NULL, next_attempt_at=NULL, lease_owner=NULL, leased_until=NULL, "
    "updated_at=@now, terminal_at=@now, settle_body=NULL "
    "WHERE authorization_id=@aid AND intent_kind=@kind AND status='pending' "
    "AND ((@lease_owner IS NULL AND lease_owner IS NULL) OR "
    "(@lease_owner IS NOT NULL AND lease_owner=@lease_owner)) "
    "THEN RETURN reservation_id"
)
_DONE_MISS_SQL = (
    "SELECT status, lease_owner FROM tr_settle_outbox "
    "WHERE authorization_id=@aid AND intent_kind=@kind"
)


def speculative_done_statements(
    param_types: Any, *, authorization_id: str, intent_kind: str,
    reservation_id: str,
) -> list[DmlStatement]:
    """Use the caller's retention target only after checking the stored identity.

    A miss must discard the transaction and rerun the returning sequential path.
    NULL, empty and foreign stored IDs cannot authorize speculative retention.
    """
    now = _iso_now()
    return [(
        _DONE_ROW_SQL.removesuffix("THEN RETURN reservation_id") + "AND reservation_id=@rid",
        {"aid": authorization_id, "kind": intent_kind, "lease_owner": None,
         "now": now, "status": "done", "rid": reservation_id},
        {"aid": param_types.STRING, "kind": param_types.STRING,
         "lease_owner": param_types.STRING, "now": param_types.TIMESTAMP,
         "status": param_types.STRING, "rid": param_types.STRING},
    ), *done_retention_statements(
        param_types, authorization_id=authorization_id, intent_kind=intent_kind,
        reservation_id=reservation_id, now=now,
    )]


def read_settle_outbox_row(
    reader: Any,
    param_types: Any,
    *,
    authorization_id: str,
    intent_kind: str,
) -> SettleOutboxRow | None:
    """Read one settle outbox row by primary key on a snapshot or transaction."""
    rows = list(
        reader.execute_sql(
            f"SELECT {', '.join(OUTBOX_COLUMNS)} FROM tr_settle_outbox "  # noqa: S608 - fixed column list
            "WHERE authorization_id=@aid AND intent_kind=@kind",
            params={"aid": authorization_id, "kind": intent_kind},
            param_types={"aid": param_types.STRING, "kind": param_types.STRING},
        )
    )
    return _row_from_tuple(rows[0]) if rows else None


def frozen_intent_inputs(row: SettleOutboxRow) -> tuple[Any, ...]:
    """Frozen settle inputs that determine an intent row's generation and charge."""
    return (
        row.settle_origin,
        row.reservation_id,
        int(row.actual_cost_micro),
        row.selected_endpoint_id,
        row.model_id,
        row.selected_usage_type,
        row.settle_body,
    )


def intent_lease_active(row: SettleOutboxRow, now: datetime) -> bool:
    """True when the row is pending under an unexpired drain lease at now."""
    if row.status != "pending" or row.lease_owner is None or row.leased_until is None:
        return False
    leased_until = datetime.fromisoformat(row.leased_until.replace("Z", "+00:00"))
    if leased_until.tzinfo is None:
        leased_until = leased_until.replace(tzinfo=UTC)
    check_now = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return leased_until >= check_now


def mark_done_unleased_tx(
    transaction: Any,
    param_types: Any,
    *,
    authorization_id: str,
    intent_kind: str,
    retention_statements: list[DmlStatement] | None = None,
) -> bool:
    """Resolve only an unleased intent in the finalize commit.

    A caller may collect retention statements to batch with its evidence writes.
    The returned reservation belongs to the outbox row, not the caller's snapshot.
    """
    return _mark_done_tx(
        transaction, param_types, authorization_id=authorization_id,
        intent_kind=intent_kind, lease_owner=None,
        retention_statements=retention_statements,
    )


def _mark_done_tx(
    transaction: Any, param_types: Any, *, authorization_id: str,
    intent_kind: str, lease_owner: str | None, now: str | None = None,
    retention_statements: list[DmlStatement] | None = None,
) -> bool:
    now = now if now is not None else _iso_now()
    rows = list(transaction.execute_sql(
        _DONE_ROW_SQL,
        params={"aid": authorization_id, "kind": intent_kind, "lease_owner": lease_owner,
                "now": now, "status": "done"},
        param_types={"aid": param_types.STRING, "kind": param_types.STRING,
                     "lease_owner": param_types.STRING, "now": param_types.TIMESTAMP,
                     "status": param_types.STRING},
    ))
    if not rows:
        # Rare-path classification stays in the transaction. Missing/terminal
        # and leased-by-another-worker all retain the old False/None outcome.
        current = list(transaction.execute_sql(
            _DONE_MISS_SQL,
            params={"aid": authorization_id, "kind": intent_kind},
            param_types={"aid": param_types.STRING, "kind": param_types.STRING},
        ))
        if not current or current[0][0] != "pending":
            return False
        if current[0][1] != lease_owner:
            return False
        raise FailedPrecondition("Done UPDATE missed an eligible outbox row")
    if len(rows) != 1:
        raise FailedPrecondition("Done UPDATE returned more than one outbox row")
    if retention_statements is None:
        _resolve_done_retention_tx(
            transaction, param_types, authorization_id=authorization_id,
            intent_kind=intent_kind, reservation_id=rows[0][0], now=now,
        )
    else:
        retention_statements.extend(done_retention_statements(
            param_types, authorization_id=authorization_id, intent_kind=intent_kind,
            reservation_id=rows[0][0], now=now,
        ))
    return True

# Wall-clock budget for handing back a deferred claim (release_claim).
RELEASE_BUDGET_SECONDS = 1.0


def _iso_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iso_after_seconds(seconds: int) -> str:
    # Derive from _iso_now so this module reads one clock: a delayed timestamp
    # and the "now" stamped beside it can never come from different seconds,
    # and a test that pins _iso_now pins both.
    base = datetime.fromisoformat(_iso_now().replace("Z", "+00:00"))
    return (base + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def _backoff_seconds(attempts: int) -> int:
    return min(60 * 60, 2 ** max(attempts - 1, 0))


def _row_from_tuple(values: Any) -> SettleOutboxRow:
    d = dict(zip(OUTBOX_COLUMNS, values, strict=True))
    return SettleOutboxRow(
        authorization_id=d["authorization_id"],
        intent_kind=d["intent_kind"],
        settle_origin=d["settle_origin"],
        actual_cost_micro=int(d["actual_cost_micro"]),
        reservation_id=d["reservation_id"],
        selected_endpoint_id=d["selected_endpoint_id"],
        model_id=d["model_id"],
        selected_usage_type=d["selected_usage_type"],
        settle_body=d["settle_body"],
        status=d["status"],
        attempts=int(d["attempts"] or 0),
        last_error=d["last_error"],
        next_attempt_at=_ts_str(d["next_attempt_at"]),
        lease_owner=d["lease_owner"],
        leased_until=_ts_str(d["leased_until"]),
        created_at=_ts_str(d["created_at"]) or "",
        updated_at=_ts_str(d["updated_at"]),
        terminal_at=_ts_str(d["terminal_at"]),
        async_version=d["async_version"], workspace_id=d["workspace_id"],
        snapshot_hash=d["snapshot_hash"], payload_hash=d["payload_hash"],
    )


def _auto_refill_row_from_tuple(values: Any) -> AutoRefillOutboxRow:
    d = dict(zip(AUTO_REFILL_COLUMNS, values, strict=True))
    return AutoRefillOutboxRow(
        authorization_id=d["authorization_id"],
        workspace_id=d["auto_refill_workspace_id"],
        status=d["auto_refill_status"],
        attempts=int(d["auto_refill_attempts"] or 0),
        last_error=d["auto_refill_last_error"],
        next_attempt_at=_ts_str(d["auto_refill_next_attempt_at"]),
        lease_owner=d["auto_refill_lease_owner"],
        leased_until=_ts_str(d["auto_refill_leased_until"]),
        enqueued_at=_ts_str(d["auto_refill_enqueued_at"]) or "",
        updated_at=_ts_str(d["auto_refill_updated_at"]),
        terminal_at=_ts_str(d["auto_refill_terminal_at"]),
    )


def _ts_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    # spanner returns datetime; normalize to the Z-suffixed iso the model uses
    return value.isoformat().replace("+00:00", "Z")


class SpannerSettleOutbox:
    """Durable settle-intent store on a native `tr_settle_outbox` table."""

    def __init__(self, database: Any, param_types: Any, *, async_fence: bool = False) -> None:
        self._database = database
        self._pt = param_types
        self._async_fence = async_fence

    # ── enqueue (INSERT-as-claim, refresh-latest on a still-pending row) ──────
    def enqueue(
        self,
        row: SettleOutboxRow,
        *,
        initial_delay_seconds: int = 0,
        preserve_existing: bool = False,
        refill_delay_seconds: int | None = None,
    ) -> str:
        """Record a settle intent. Idempotent by (authorization_id, intent_kind):

        - no row yet -> INSERT a pending row (ENQ_INSERTED)
        - a PENDING row exists -> refresh its frozen inputs to this (latest)
          delivery (ENQ_REFRESHED) — the enclave may retry with corrected actuals
        - a terminal row exists (done/dead/release_approved) -> leave it
          (ENQ_EXISTS_TERMINAL); the charge is already resolved or frozen.
        """
        pt = self._pt
        now = _iso_now()
        next_attempt_at = (
            _iso_after_seconds(initial_delay_seconds) if initial_delay_seconds > 0 else now
        )
        # A refill attached to a new row is due with it unless the caller gives
        # it its own delay (a settle the drain charges at once, whose refill
        # still waits for the charge).
        refill_next_attempt_at = (
            None
            if refill_delay_seconds is None
            else _iso_after_seconds(refill_delay_seconds) if refill_delay_seconds > 0 else now
        )

        def insert_txn(transaction: Any) -> None:
            statements = intent_insert_statements(
                pt, row, now=now, next_attempt_at=next_attempt_at,
                refill_next_attempt_at=refill_next_attempt_at,
            )
            # INSERT-as-claim and its retention clears are independent. A failed
            # INSERT stops the batch; the caller's existing replay path is unchanged.
            execute_batch_dml(transaction, statements, intent_insert_counts(statements))

        try:
            run_in_transaction_with_retry(self._database, insert_txn)
            return ENQ_INSERTED
        except Exception as exc:  # ALREADY_EXISTS -> the intent is already recorded
            if not _is_already_exists(exc):
                raise

        if preserve_existing:
            # Regional local CAS can precede a failed Spanner commit. Its split
            # must remain immutable across corrected deliveries and drain replay.
            return "frozen"

        # Refresh the frozen inputs iff the existing row is still pending AND not
        # actively leased. A claimed row stays status='pending' while a drain
        # worker applies it, so refreshing on status alone could overwrite
        # actual_cost_micro / body out from under an in-flight apply (codex #113
        # finding 2). The lease fence makes a retry-enqueue a no-op while a drain
        # holds the row; once the lease lapses (or the drain fails back to
        # pending) a later enqueue can refresh again.
        def refresh_txn(transaction: Any) -> int:
            refreshed = transaction.execute_update(
                "UPDATE tr_settle_outbox SET settle_origin=@settle_origin, "  # noqa: S608 - fixed flag predicate
                "reservation_id=@reservation_id, actual_cost_micro=@actual_cost_micro, "
                "selected_endpoint_id=@selected_endpoint_id, model_id=@model_id, "
                "selected_usage_type=@selected_usage_type, settle_body=@settle_body, "
                "auto_refill_workspace_id=COALESCE(auto_refill_workspace_id, "
                "@auto_refill_workspace_id), auto_refill_status=CASE WHEN "
                "auto_refill_status IS NULL AND @auto_refill_workspace_id IS NOT NULL "
                "THEN 'pending' ELSE auto_refill_status END, "
                "auto_refill_next_attempt_at=CASE WHEN auto_refill_status IS NULL AND "
                "@auto_refill_workspace_id IS NOT NULL THEN @now ELSE "
                "auto_refill_next_attempt_at END, auto_refill_enqueued_at=CASE WHEN "
                "auto_refill_status IS NULL AND @auto_refill_workspace_id IS NOT NULL "
                "THEN @now ELSE auto_refill_enqueued_at END, "
                "auto_refill_updated_at=CASE WHEN auto_refill_status IS NULL AND "
                "@auto_refill_workspace_id IS NOT NULL THEN @now ELSE "
                "auto_refill_updated_at END, "
                "updated_at=@now WHERE authorization_id=@authorization_id "
                "AND intent_kind=@intent_kind AND status='pending' "
                + ("AND async_version IS NULL " if self._async_fence else "") +
                "AND (leased_until IS NULL OR leased_until < @now)",
                params={
                    "settle_origin": row.settle_origin,
                    "reservation_id": row.reservation_id,
                    "actual_cost_micro": int(row.actual_cost_micro),
                    "selected_endpoint_id": row.selected_endpoint_id,
                    "model_id": row.model_id,
                    "selected_usage_type": row.selected_usage_type,
                    "settle_body": row.settle_body,
                    "auto_refill_workspace_id": row.auto_refill_workspace_id,
                    "now": now,
                    "authorization_id": row.authorization_id,
                    "intent_kind": row.intent_kind,
                },
                param_types={
                    "settle_origin": pt.STRING,
                    "reservation_id": pt.STRING,
                    "actual_cost_micro": pt.INT64,
                    "selected_endpoint_id": pt.STRING,
                    "model_id": pt.STRING,
                    "selected_usage_type": pt.STRING,
                    "settle_body": pt.STRING,
                    "auto_refill_workspace_id": pt.STRING,
                    "now": pt.TIMESTAMP,
                    "authorization_id": pt.STRING,
                    "intent_kind": pt.STRING,
                },
            )
            if refreshed == 1:
                # Refresh is an outstanding intent too, so its referenced
                # records must remain ineligible for retention TTL.
                self._defer_retention(transaction, row.authorization_id, row.reservation_id)
            return refreshed

        refreshed = run_in_transaction_with_retry(self._database, refresh_txn)
        if refreshed == 1:
            return ENQ_REFRESHED
        # 0-row: classify for accurate observability (codex #113) — a still-pending
        # row means the refresh was fenced out by an active lease (a drain holds
        # it), distinct from a genuinely terminal (done/dead/release_approved) row.
        existing = self.get(row.authorization_id, row.intent_kind)
        if existing is not None and existing.status == "pending":
            return ENQ_LEASED
        return ENQ_EXISTS_TERMINAL

    # ── due / claim / mark ───────────────────────────────────────────────────
    def due(self, *, limit: int = 100, legacy_only: bool = False) -> list[SettleOutboxRow]:
        now = _iso_now()
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    f"SELECT {', '.join(OUTBOX_COLUMNS)} "  # noqa: S608 - fixed column list
                    "FROM tr_settle_outbox"
                    "@{FORCE_INDEX=tr_settle_outbox_due_v2} "
                    "WHERE queue_shard IS NOT NULL "
                    "AND next_attempt_at IS NOT NULL "
                    "AND status='pending' AND next_attempt_at <= @now "
                    + ("AND async_version IS NULL " if legacy_only else "")
                    + "ORDER BY next_attempt_at LIMIT @limit",
                    params={"now": now, "limit": int(limit)},
                    param_types={"now": self._pt.TIMESTAMP, "limit": self._pt.INT64},
                )
            )
        return [_row_from_tuple(r) for r in rows]

    def claim(self, *, limit: int = 100, lease_seconds: int = 60) -> list[SettleOutboxRow]:
        owner = f"soworker_{uuid.uuid4().hex}"
        lease_until = _iso_after_seconds(lease_seconds)
        claimed: list[SettleOutboxRow] = []
        for candidate in self.due(limit=limit * 2, legacy_only=True):
            if len(claimed) >= limit:
                break
            if self._claim_one(candidate, owner=owner, lease_until=lease_until):
                candidate.lease_owner = owner
                candidate.leased_until = lease_until
                claimed.append(candidate)
        return claimed

    def due_shard(self, *, shard: int, async_only: bool = False) -> list[SettleOutboxRow]:
        """Bounded advisory scan; recovery can inspect without taking a lease."""
        sql, params, types = shard_due_statement(self._pt, shard, _iso_now(), async_only=async_only)
        with self._database.snapshot() as snapshot:
            candidates = list(snapshot.execute_sql(sql, params=params, param_types=types,
                timeout=0.2, retry=None, request_options={"priority": "PRIORITY_LOW"}))
        return [_row_from_tuple(values) for values in candidates]

    def claim_shard(self, *, shard: int, lease_seconds: int) -> list[SettleOutboxRow]:
        """Fast mode: only one row for an already-running worker slot."""
        return self.claim_candidates(self.due_shard(shard=shard), lease_seconds=lease_seconds)

    def claim_candidates(self, candidates: list[SettleOutboxRow], *,
                         lease_seconds: int) -> list[SettleOutboxRow]:
        """Claim at most one advisory candidate with the existing owner fence."""
        for row in candidates:
            owner = f"soworker_{uuid.uuid4().hex}"
            lease_until = _iso_after_seconds(lease_seconds)
            if self._claim_one(row, owner=owner, lease_until=lease_until):
                row.lease_owner, row.leased_until = owner, lease_until
                return [row]
        return []

    def _claim_one(self, row: SettleOutboxRow, *, owner: str, lease_until: str) -> bool:
        now = _iso_now()

        def txn(transaction: Any) -> int:
            return transaction.execute_update(
                "UPDATE tr_settle_outbox SET lease_owner=@owner, leased_until=@lease, "
                "updated_at=@now WHERE authorization_id=@aid AND intent_kind=@kind "
                "AND status='pending' AND (leased_until IS NULL OR leased_until < @now)",
                params={
                    "owner": owner,
                    "lease": lease_until,
                    "now": now,
                    "aid": row.authorization_id,
                    "kind": row.intent_kind,
                },
                param_types={
                    "owner": self._pt.STRING,
                    "lease": self._pt.TIMESTAMP,
                    "now": self._pt.TIMESTAMP,
                    "aid": self._pt.STRING,
                    "kind": self._pt.STRING,
                },
            )

        return run_in_transaction_with_retry(self._database, txn) == 1

    def release_claim(self, row: SettleOutboxRow) -> bool:
        """Hand back a claim its worker deferred without applying the row.

        The row goes back to the unleased state `park` leaves, due again at
        once instead of when the claim's lease runs out. Only the claim's own
        owner token matches, so a row that another worker has claimed since,
        or that has been resolved, is left as it is.
        """
        if not row.lease_owner:
            return False
        now = _iso_now()

        def release_txn(transaction: Any) -> int:
            return transaction.execute_update(
                "UPDATE tr_settle_outbox SET lease_owner=NULL, leased_until=NULL, "
                "updated_at=@now WHERE authorization_id=@aid AND intent_kind=@kind "
                "AND status='pending' AND lease_owner=@owner",
                params={
                    "now": now,
                    "aid": row.authorization_id,
                    "kind": row.intent_kind,
                    "owner": row.lease_owner,
                },
                param_types={
                    "now": self._pt.TIMESTAMP,
                    "aid": self._pt.STRING,
                    "kind": self._pt.STRING,
                    "owner": self._pt.STRING,
                },
            )

        # The release runs after the pass budget, and its pass waits for it. One
        # that cannot finish quickly is not worth that wait: the lease runs out.
        return run_in_transaction_with_retry(
            self._database, release_txn, total_budget_seconds=RELEASE_BUDGET_SECONDS) == 1

    def mark(
        self,
        authorization_id: str,
        intent_kind: str,
        *,
        done: bool,
        error: str | None = None,
        lease_owner: str | None = None,
        max_attempts: int = 8,
        force_dead: bool = False,
        expected_intent_inputs: tuple[Any, ...] | None = None,
        guard_zero_reap: bool = False,
        park_seconds: int | None = None,
    ) -> str | None:
        """Resolve a drained row in ONE lease-fenced conditional-DML transaction.

        `done=True` -> status='done' (terminal). `done=False` -> back off to
        'pending' with the next attempt time, or 'dead' at max_attempts (which
        FREEZES the hold for a human -- see GUARD_STATUSES). With
        `done=False, force_dead=True`, the row goes straight to `dead` while
        still incrementing attempts for the audit trail. With `done=False` and
        `park_seconds` set, an open, unsuperseded row stays `pending` with
        attempts unchanged, its claim released, `last_error` set to `error`, and
        `next_attempt_at` moved ahead by `park_seconds`; this returns `"parked"`
        so callers can tell it apart from a supersession or zero-reap deferral
        (which return `"pending"`). When `expected_intent_inputs` is supplied
        (across all six failed-resolution paths: activity-repair expiry, lost
        charge, reservation missing, invalid row, ordinary apply error, and
        unknown outcome) and the live pending row's frozen inputs differ from
        the candidate inputs that produced the failure, release the claim back
        to 'pending' with attempts and `last_error` preserved instead of
        advancing attempts or marking it dead. When `guard_zero_reap` is true on
        a `done=False` call, the transaction also reads the authorization row:
        if it is settled with a non-null `zero_reap_at`, a refund or
        already-recorded settle transitions to `done`, and an unrecorded settle
        is released back to `pending` (due immediately, attempts preserved)
        instead of failing or parking. Dead FREEZES the hold (GUARD_STATUSES)
        until a human sets `release_approved`. Returns the new status (`"done"`,
        `"pending"`, `"dead"`), `"parked"` when `park_seconds` parked the row,
        or None if the row was not claimable by this owner (lost lease / already
        resolved). A worker that lost its lease cannot resolve the row; the
        winner (or next claimant) re-runs the idempotent apply to re-derive the
        outcome. Only 'pending' rows are marked."""
        if park_seconds is not None and (done or force_dead):
            raise ValueError("park_seconds cannot be combined with done or force_dead")
        now = _iso_now()

        def txn(transaction: Any) -> str | None:
            if done:
                return "done" if _mark_done_tx(
                    transaction, self._pt, authorization_id=authorization_id,
                    intent_kind=intent_kind, lease_owner=lease_owner, now=now,
                ) else None
            inputs_superseded = False
            live_last_error: str | None = None
            live_next_attempt_at: str | None = None
            if expected_intent_inputs is not None:
                live = read_settle_outbox_row(
                    transaction,
                    self._pt,
                    authorization_id=authorization_id,
                    intent_kind=intent_kind,
                )
                if live is None or live.status != "pending":
                    return None
                attempts, cur_owner, reservation_id = (
                    int(live.attempts or 0),
                    live.lease_owner,
                    live.reservation_id,
                )
                if cur_owner != lease_owner:
                    return None
                live_next_attempt_at = live.next_attempt_at
                if frozen_intent_inputs(live) != expected_intent_inputs:
                    inputs_superseded = True
                    live_last_error = live.last_error
            else:
                rows = list(
                    transaction.execute_sql(
                        "SELECT attempts, lease_owner, reservation_id FROM tr_settle_outbox "
                        "WHERE authorization_id=@aid AND intent_kind=@kind AND status='pending'",
                        params={"aid": authorization_id, "kind": intent_kind},
                        param_types={"aid": self._pt.STRING, "kind": self._pt.STRING},
                    )
                )
                if not rows:
                    return None
                attempts, cur_owner, reservation_id = (
                    int(rows[0][0] or 0),
                    rows[0][1],
                    rows[0][2],
                )
                # Issue #355: anonymous inline callers may touch only unleased rows,
                # while drain workers may touch only rows they still own.
                if cur_owner != lease_owner:
                    return None
            zero_reap_pending = False
            if guard_zero_reap and not inputs_superseded:
                live_auth = read_gateway_authorization(
                    transaction, self._pt, authorization_id,
                )
                if (
                    live_auth is not None
                    and live_auth.settled
                    and live_auth.zero_reap_at is not None
                ):
                    if (
                        intent_kind == "refund"
                        or live_auth.finalized_generation_id is not None
                    ):
                        return "done" if _mark_done_tx(
                            transaction, self._pt, authorization_id=authorization_id,
                            intent_kind=intent_kind, lease_owner=lease_owner, now=now,
                        ) else None
                    zero_reap_pending = True
            parked = False
            if inputs_superseded or zero_reap_pending:
                new_status = "pending"
                next_attempts = attempts
                next_at: str | None = (
                    live_next_attempt_at
                    if live_next_attempt_at is not None and live_next_attempt_at <= now
                    else now
                )
                err: str | None = (
                    live_last_error
                    if inputs_superseded
                    else "zero-reap reconciliation pending"
                )
                terminal_at: str | None = None
            elif park_seconds is not None:
                parked = True
                new_status = "pending"
                next_attempts = attempts
                next_at = _iso_after_seconds(park_seconds)
                err = (error or "drain failed")[:1000]
                terminal_at = None
            else:
                next_attempts = attempts + 1
                if force_dead:
                    new_status, next_at, err, terminal_at = (
                        "dead",
                        None,
                        (error or "drain failed")[:1000],
                        None,
                    )
                elif next_attempts >= max_attempts:
                    new_status, next_at, err, terminal_at = (
                        "dead",
                        None,
                        (error or "drain failed")[:1000],
                        None,
                    )
                else:
                    new_status = "pending"
                    next_at = _iso_after_seconds(_backoff_seconds(next_attempts))
                    err = (error or "drain failed")[:1000]
                    terminal_at = None
            updated = transaction.execute_update(
                "UPDATE tr_settle_outbox SET status=@status, attempts=@attempts, "
                "last_error=@err, next_attempt_at=@next_at, lease_owner=NULL, "
                "leased_until=NULL, updated_at=@now, terminal_at=@terminal_at, "
                "settle_body=IF(@done, CAST(NULL AS STRING), settle_body) "
                "WHERE authorization_id=@aid "
                "AND intent_kind=@kind AND status='pending' "
                "AND ((@lease_owner IS NULL AND lease_owner IS NULL) OR "
                "(@lease_owner IS NOT NULL AND lease_owner=@lease_owner))",
                params={
                    "status": new_status,
                    "attempts": next_attempts,
                    "err": err,
                    "next_at": next_at,
                    "now": now,
                    "terminal_at": terminal_at,
                    "done": done,
                    "aid": authorization_id,
                    "kind": intent_kind,
                    "lease_owner": lease_owner,
                },
                param_types={
                    "status": self._pt.STRING,
                    "attempts": self._pt.INT64,
                    "err": self._pt.STRING,
                    "next_at": self._pt.TIMESTAMP,
                    "now": self._pt.TIMESTAMP,
                    "aid": self._pt.STRING,
                    "kind": self._pt.STRING,
                    "lease_owner": self._pt.STRING,
                    "terminal_at": self._pt.TIMESTAMP,
                    "done": self._pt.BOOL,
                },
            )
            if updated != 1:
                return None
            # Failed/backoff intents must disarm even an already armed TTL.
            self._defer_retention(transaction, authorization_id, reservation_id)
            return "parked" if parked else new_status

        return run_in_transaction_with_retry(self._database, txn)

    def _defer_retention(
        self,
        transaction: Any,
        authorization_id: str,
        reservation_id: Any,
    ) -> None:
        """Keep both referenced records TTL-ineligible.

        THE INVARIANT: an outstanding (pending/dead) outbox intent always implies
        its reservation and gateway authorization are ineligible for the 30-day
        row-deletion policy — otherwise the frozen row outlives the very evidence
        its freeze exists to preserve. The three retention-arming DML sites now
        enforce that invariant structurally; these clears remain belt-and-braces
        defense-in-depth for already-armed state and every path that leaves or
        keeps an intent outstanding.
        """
        _defer_retention_tx(transaction, self._pt, authorization_id, reservation_id)

    def park(
        self,
        authorization_id: str,
        intent_kind: str,
        *,
        lease_owner: str | None,
        retry_after_seconds: int = 60,
        note: str = "typed store unavailable",
    ) -> bool:
        """Reschedule a row without burning attempts when typed storage is down."""
        now = _iso_now()
        next_at = _iso_after_seconds(retry_after_seconds)

        def txn(transaction: Any) -> bool:
            rows = list(
                transaction.execute_sql(
                    "SELECT attempts, lease_owner, reservation_id FROM tr_settle_outbox "
                    "WHERE authorization_id=@aid AND intent_kind=@kind AND status='pending'",
                    params={"aid": authorization_id, "kind": intent_kind},
                    param_types={"aid": self._pt.STRING, "kind": self._pt.STRING},
                )
            )
            if not rows:
                return False
            attempts, cur_owner = int(rows[0][0] or 0), rows[0][1]
            parked_reservation_id = rows[0][2]
            # Issue #355: anonymous callers may park only unleased rows, while
            # drain workers must still own the lease they are fencing with.
            if cur_owner != lease_owner:
                return False
            # §6: park != failure. A whole typed-backend outage must not walk
            # frozen rows toward dead; attempts stays unchanged and only the
            # schedule/error/lease fields move.
            updated = transaction.execute_update(
                "UPDATE tr_settle_outbox SET status='pending', last_error=@err, "
                "next_attempt_at=@next_at, lease_owner=NULL, leased_until=NULL, "
                "updated_at=@now WHERE authorization_id=@aid AND intent_kind=@kind "
                "AND status='pending' AND attempts=@attempts "
                "AND ((@lease_owner IS NULL AND lease_owner IS NULL) OR "
                "(@lease_owner IS NOT NULL AND lease_owner=@lease_owner))",
                params={
                    "attempts": attempts,
                    "err": note[:1000],
                    "next_at": next_at,
                    "now": now,
                    "aid": authorization_id,
                    "kind": intent_kind,
                    "lease_owner": lease_owner,
                },
                param_types={
                    "attempts": self._pt.INT64,
                    "err": self._pt.STRING,
                    "next_at": self._pt.TIMESTAMP,
                    "now": self._pt.TIMESTAMP,
                    "aid": self._pt.STRING,
                    "kind": self._pt.STRING,
                    "lease_owner": self._pt.STRING,
                },
            )
            if updated != 1:
                return False
            # A parked row is still an outstanding intent, and park() is reached
            # AFTER a winning claim may have armed retention (e.g. the settle
            # committed but its activity index has not), so disarm here too.
            self._defer_retention(transaction, authorization_id, parked_reservation_id)
            return True

        return bool(run_in_transaction_with_retry(self._database, txn))

    # ── control-owned auto-refill sub-queue ─────────────────────────────────
    def attach_auto_refill(
        self,
        authorization_id: str,
        workspace_id: str,
        *,
        initial_delay_seconds: int = 0,
    ) -> bool:
        """Attach refill work independently of settlement status and leasing.

        This is a one-way NULL -> pending transition. It can therefore repair a
        pre-cutover row while a settle worker owns its lease, or after the
        settlement row became terminal, without mutating the frozen settlement.
        """
        now = _iso_now()
        next_attempt_at = (
            _iso_after_seconds(initial_delay_seconds) if initial_delay_seconds > 0 else now
        )

        def txn(transaction: Any) -> int:
            return transaction.execute_update(
                "UPDATE tr_settle_outbox SET auto_refill_workspace_id=@workspace_id, "
                "auto_refill_status='pending', auto_refill_attempts=0, "
                "auto_refill_last_error=NULL, auto_refill_next_attempt_at=@next_at, "
                "auto_refill_lease_owner=NULL, auto_refill_leased_until=NULL, "
                "auto_refill_enqueued_at=@now, auto_refill_updated_at=@now, "
                "auto_refill_terminal_at=NULL WHERE authorization_id=@aid "
                "AND intent_kind='settle' AND auto_refill_status IS NULL",
                params={
                    "workspace_id": workspace_id,
                    "next_at": next_attempt_at,
                    "now": now,
                    "aid": authorization_id,
                },
                param_types={
                    "workspace_id": self._pt.STRING,
                    "next_at": self._pt.TIMESTAMP,
                    "now": self._pt.TIMESTAMP,
                    "aid": self._pt.STRING,
                },
            )

        if run_in_transaction_with_retry(self._database, txn) == 1:
            return True
        existing = self.get_auto_refill(authorization_id)
        return existing is not None and existing.workspace_id == workspace_id

    def due_auto_refills(self, *, limit: int = 100) -> list[AutoRefillOutboxRow]:
        now = _iso_now()
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    f"SELECT {', '.join(AUTO_REFILL_COLUMNS)} "  # noqa: S608 - fixed columns
                    "FROM tr_settle_outbox"
                    "@{FORCE_INDEX=tr_settle_outbox_auto_refill_due} "
                    "WHERE queue_shard IS NOT NULL "
                    "AND auto_refill_next_attempt_at IS NOT NULL "
                    "AND auto_refill_status='pending' "
                    "AND auto_refill_next_attempt_at <= @now "
                    "ORDER BY auto_refill_next_attempt_at LIMIT @limit",
                    params={"now": now, "limit": int(limit)},
                    param_types={"now": self._pt.TIMESTAMP, "limit": self._pt.INT64},
                )
            )
        return [_auto_refill_row_from_tuple(row) for row in rows]

    def claim_auto_refills(
        self,
        *,
        limit: int = 100,
        lease_seconds: int = 60,
    ) -> list[AutoRefillOutboxRow]:
        owner = f"arworker_{uuid.uuid4().hex}"
        lease_until = _iso_after_seconds(lease_seconds)
        claimed: list[AutoRefillOutboxRow] = []
        for candidate in self.due_auto_refills(limit=limit * 2):
            if len(claimed) >= limit:
                break
            if self._claim_auto_refill_one(
                candidate.authorization_id,
                owner=owner,
                lease_until=lease_until,
            ):
                candidate.lease_owner = owner
                candidate.leased_until = lease_until
                claimed.append(candidate)
        return claimed

    def _claim_auto_refill_one(
        self,
        authorization_id: str,
        *,
        owner: str,
        lease_until: str,
    ) -> bool:
        now = _iso_now()

        def txn(transaction: Any) -> int:
            return transaction.execute_update(
                "UPDATE tr_settle_outbox SET auto_refill_lease_owner=@owner, "
                "auto_refill_leased_until=@lease, auto_refill_updated_at=@now "
                "WHERE authorization_id=@aid AND intent_kind='settle' "
                # Due is checked again here: another worker may have taken and
                # rescheduled the row since this pass listed it.
                "AND auto_refill_status='pending' AND auto_refill_next_attempt_at <= @now AND "
                "(auto_refill_leased_until IS NULL OR auto_refill_leased_until < @now)",
                params={
                    "owner": owner,
                    "lease": lease_until,
                    "now": now,
                    "aid": authorization_id,
                },
                param_types={
                    "owner": self._pt.STRING,
                    "lease": self._pt.TIMESTAMP,
                    "now": self._pt.TIMESTAMP,
                    "aid": self._pt.STRING,
                },
            )

        return run_in_transaction_with_retry(self._database, txn) == 1

    def resolve_auto_refill(
        self,
        authorization_id: str,
        *,
        lease_owner: str,
        done: bool,
        error: str | None = None,
        retry_after_seconds: int = 60,
        count_attempt: bool = True,
        max_attempts: int = 12,
    ) -> str | None:
        """Lease-fenced terminal or retry transition for refill work."""
        now = _iso_now()

        def txn(transaction: Any) -> str | None:
            rows = list(
                transaction.execute_sql(
                    "SELECT auto_refill_attempts, auto_refill_lease_owner "
                    "FROM tr_settle_outbox WHERE authorization_id=@aid "
                    "AND intent_kind='settle' AND auto_refill_status='pending'",
                    params={"aid": authorization_id},
                    param_types={"aid": self._pt.STRING},
                )
            )
            if not rows:
                return None
            attempts = int(rows[0][0] or 0)
            if rows[0][1] != lease_owner:
                return None
            next_attempts = attempts + (1 if count_attempt else 0)
            if done:
                status, next_at, terminal_at, note = "done", None, now, None
            elif next_attempts >= max_attempts:
                status, next_at, terminal_at = "dead", None, None
                note = (error or "auto-refill drain failed")[:1000]
            else:
                status = "pending"
                next_at = _iso_after_seconds(max(1, retry_after_seconds))
                terminal_at = None
                note = (error or "auto-refill retry")[:1000]
            updated = transaction.execute_update(
                "UPDATE tr_settle_outbox SET auto_refill_status=@status, "
                "auto_refill_attempts=@attempts, auto_refill_last_error=@error, "
                "auto_refill_next_attempt_at=@next_at, auto_refill_lease_owner=NULL, "
                "auto_refill_leased_until=NULL, auto_refill_updated_at=@now, "
                "auto_refill_terminal_at=@terminal_at WHERE authorization_id=@aid "
                "AND intent_kind='settle' AND auto_refill_status='pending' "
                "AND auto_refill_lease_owner=@lease_owner",
                params={
                    "status": status,
                    "attempts": next_attempts,
                    "error": note,
                    "next_at": next_at,
                    "now": now,
                    "terminal_at": terminal_at,
                    "aid": authorization_id,
                    "lease_owner": lease_owner,
                },
                param_types={
                    "status": self._pt.STRING,
                    "attempts": self._pt.INT64,
                    "error": self._pt.STRING,
                    "next_at": self._pt.TIMESTAMP,
                    "now": self._pt.TIMESTAMP,
                    "terminal_at": self._pt.TIMESTAMP,
                    "aid": self._pt.STRING,
                    "lease_owner": self._pt.STRING,
                },
            )
            return status if updated == 1 else None

        return run_in_transaction_with_retry(self._database, txn)

    def get_auto_refill(self, authorization_id: str) -> AutoRefillOutboxRow | None:
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    f"SELECT {', '.join(AUTO_REFILL_COLUMNS)} "  # noqa: S608 - fixed columns
                    "FROM tr_settle_outbox WHERE authorization_id=@aid "
                    "AND intent_kind='settle' AND auto_refill_status IS NOT NULL",
                    params={"aid": authorization_id},
                    param_types={"aid": self._pt.STRING},
                )
            )
        return _auto_refill_row_from_tuple(rows[0]) if rows else None

    def auto_refill_pending_freshness(self) -> tuple[str | None, str | None, int]:
        """Return queue freshness without scanning terminal settlement history:
        the oldest pending row's queue time, the earliest time a pending row
        is due (in the past when the drain is behind), and the depth."""
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    "SELECT MIN(auto_refill_enqueued_at), MIN(auto_refill_next_attempt_at), "
                    "COUNT(*) "
                    "FROM tr_settle_outbox"
                    "@{FORCE_INDEX=tr_settle_outbox_auto_refill_due} "
                    "WHERE queue_shard IS NOT NULL "
                    "AND auto_refill_next_attempt_at IS NOT NULL "
                    "AND auto_refill_status='pending'"
                )
            )
        if not rows:
            return None, None, 0
        return _ts_str(rows[0][0]), _ts_str(rows[0][1]), int(rows[0][2] or 0)

    # ── reaper guard predicate ───────────────────────────────────────────────
    def has_intent(self, authorization_id: str) -> bool:
        """True iff this authorization has an outbox row that FREEZES the hold
        (status in GUARD_STATUSES). The reaper must not free-release such a
        reservation. Read on a snapshot for the advisory pre-scan; the reaper
        also re-checks in-transaction (Increment 2) for the real interlock."""
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    GUARD_COUNT_SQL,
                    params={"aid": authorization_id},
                    param_types={"aid": self._pt.STRING},
                )
            )
        return bool(rows) and int(rows[0][0]) > 0

    def get(self, authorization_id: str, intent_kind: str) -> SettleOutboxRow | None:
        with self._database.snapshot() as snapshot:
            return read_settle_outbox_row(
                snapshot, self._pt, authorization_id=authorization_id, intent_kind=intent_kind,
            )

    def authorization(self, authorization_id: str) -> GatewayAuthorization | None:
        """The typed row alone: one that is not there takes as many reads as one
        that is."""
        with self._database.snapshot() as snapshot:
            return read_gateway_authorization(snapshot, self._pt, authorization_id)

    def get_with_zero_reap_state(
        self, authorization_id: str, intent_kind: str,
    ) -> tuple[SettleOutboxRow | None, bool]:
        """Read one outbox row and whether its authorization awaits a zero-reap generation."""
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    f"SELECT {', '.join('o.' + column for column in OUTBOX_COLUMNS)}, "  # noqa: S608 - fixed column list
                    "a.settled, a.zero_reap_at, a.finalized_generation_id "
                    "FROM tr_settle_outbox o "
                    "LEFT JOIN tr_gateway_authorization a "
                    "ON a.authorization_id=o.authorization_id "
                    "WHERE o.authorization_id=@aid AND o.intent_kind=@kind",
                    params={"aid": authorization_id, "kind": intent_kind},
                    param_types={"aid": self._pt.STRING, "kind": self._pt.STRING},
                )
            )
        if not rows:
            return None, False
        row_tuple = rows[0]
        ncols = len(OUTBOX_COLUMNS)
        outbox_row = _row_from_tuple(row_tuple[:ncols])
        settled, zero_reap_at, finalized_generation_id = row_tuple[ncols : ncols + 3]
        outstanding = (
            bool(settled)
            and zero_reap_at is not None
            and finalized_generation_id is None
        )
        return outbox_row, outstanding

    def purge_done(self, *, older_than_days: int = 30) -> int:
        """Compatibility no-op; Spanner TTL owns bounded terminal cleanup.

        Existing production rows intentionally retain ``terminal_at=NULL`` and
        are not deleted by this rollout. The argument remains to avoid breaking
        older drain callers during the rolling deployment.
        """
        _ = older_than_days
        return 0


def _is_already_exists(exc: Exception) -> bool:
    # Name-based check first (covers the test fake's FakeAlreadyExists too), then
    # the real type when the google libs are importable.
    if type(exc).__name__ in ("AlreadyExists", "FakeAlreadyExists"):
        return True
    try:
        from google.api_core.exceptions import AlreadyExists
    except Exception:  # pragma: no cover - google libs always present in prod/tests
        return False
    return isinstance(exc, AlreadyExists)


def shard_due_statement(pt: Any, shard: int, now: str, *, async_only: bool = False) -> tuple[str, dict[str, Any], dict[str, Any]]:
    return (
        f"SELECT {', '.join(OUTBOX_COLUMNS)} FROM tr_settle_outbox"  # noqa: S608
        "@{FORCE_INDEX=tr_settle_outbox_due_v2} "
        "WHERE queue_shard IS NOT NULL AND queue_shard=@shard "
        "AND next_attempt_at IS NOT NULL AND status='pending' AND next_attempt_at <= @now "
        "AND (leased_until IS NULL OR leased_until < @now) "
        + ("AND async_version IS NOT NULL " if async_only else "")
        + "ORDER BY next_attempt_at LIMIT @limit",
        {"shard": shard, "now": now, "limit": 2},
        {"shard": pt.INT64, "now": pt.TIMESTAMP, "limit": pt.INT64},
    )
