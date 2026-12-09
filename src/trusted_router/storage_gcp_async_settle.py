"""Async admission commits responsibility, never money. No catalog/credit/key IO."""
from __future__ import annotations

import time
from typing import Any

from google.api_core.exceptions import DeadlineExceeded, FailedPrecondition

from trusted_router import async_settle_timing as timing
from trusted_router.storage_gcp_authorize import _dispose_open_transaction
from trusted_router.storage_gcp_batch_dml import DmlStatement, execute_batch_dml
from trusted_router.storage_gcp_io import (
    run_in_transaction_with_retry,
    spanner_rpc_deadline,
)
from trusted_router.storage_gcp_settle_outbox import (
    SpannerSettleOutbox,
    _iso_after_seconds,
    _iso_now,
    intent_insert_counts,
    intent_insert_statements,
)
from trusted_router.storage_models import SettleOutboxRow


class ReservationNotOpen(FailedPrecondition):
    """Definitive admission miss, raised inside the transaction before commit."""


def async_reservation_admission_statement(pt: Any, row: SettleOutboxRow) -> DmlStatement:
    return (
        "UPDATE tr_reservation SET terminal_at=NULL "
        "WHERE reservation_id=@rid AND authorization_id=@aid AND settled=false",
        {"rid": row.reservation_id, "aid": row.authorization_id},
        {"rid": pt.STRING, "aid": pt.STRING},
    )


REFILL_GRACE_SECONDS = 60


def enqueue(outbox: SpannerSettleOutbox, row: SettleOutboxRow, deadline: float) -> None:
    """One INSERT and retention batch. Caller resolves duplicates after rollback.

    Metadata is in the same INSERT, so workspace sparse-index membership cannot
    lag acceptance. Generated due columns are left to Spanner.
    """
    pt = outbox._pt
    now = _iso_now()
    row.created_at = now
    row.updated_at = now
    row.next_attempt_at = now
    # An attached refill check waits a minute for the settle drain to book
    # the charge, as the gateway's attached intents do; the refill drain
    # retries one whose settle is not booked yet.
    statements = intent_insert_statements(
        pt, row, now=now, next_attempt_at=now, resolved=False, async_metadata=True,
        refill_next_attempt_at=(
            _iso_after_seconds(REFILL_GRACE_SECONDS) if row.auto_refill_workspace_id is not None else None
        ),
    )
    counts = [*intent_insert_counts(statements), (1,)]
    statements.append(async_reservation_admission_statement(pt, row))
    opened: list[Any] = []

    def transaction(tx: Any) -> None:
        opened[:] = [tx]

        def admission_count(actual: Any) -> None:
            if len(actual) == len(statements) and actual[-1] == 0:
                raise ReservationNotOpen("Reservation no longer open")

        # Leave 50 ms of the handoff budget for rollback of failed statements.
        # Commit retains the original deadline; a late reply is still unknown.
        with spanner_rpc_deadline(deadline - 0.05):
            execute_batch_dml(tx, statements, counts, check_prefix=admission_count)
        if time.monotonic() >= deadline:
            raise DeadlineExceeded("Async handoff budget exhausted before commit")

    with spanner_rpc_deadline(deadline):
        try:
            with timing.transaction_run():
                run_in_transaction_with_retry(
                    outbox._database, timing.callback(transaction), total_budget_seconds=max(0, deadline-time.monotonic()),
                    transaction_tag="tr_async_" + row.intent_kind + "_enqueue",
                )
            if time.monotonic() >= deadline:
                raise DeadlineExceeded("Async handoff outcome requires reconciliation")
        except BaseException:
            _dispose_open_transaction(opened)
            raise
