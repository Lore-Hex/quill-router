"""Cloud Spanner transaction check for an assigned sealed batch item."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from trusted_router.sealed_budget import Budget
from trusted_router.sealed_start import (
    MAX_MICRO,
    Hold,
    ParamTypes,
    _is_utc_datetime,
)

__all__ = [
    "assigned",
]

_MAX_COUNT = 60
_MAX_INT64 = (1 << 63) - 1
_ZERO_HEX64 = "0" * 64

_ASSIGNED_SQL = """\
SELECT TRUE
FROM tr_sealed_position
WHERE owner_lookup_hash = @owner
  AND batch_id = @batch
  AND item_index = @index
  AND item_count = @count
  AND ledger_authority = @authority
  AND restricted = TRUE
  AND position_state = 'booked'
  AND claim_generation = @generation
  AND closed_generation IS NULL
  AND position_ref = @reference
  AND workspace_id = @workspace
  AND key_hash = @account
  AND authorization_id = @authorization
  AND reservation_id = @reservation
  AND allow_from <= decision_at
  AND decision_at <= CURRENT_TIMESTAMP()
  AND CURRENT_TIMESTAMP() < @until
  AND @until <= request_until
  AND request_until <= allow_until
  AND allow_until < close_from
  AND close_from < assignment_until"""


def _is_positive_int64(value: object) -> bool:
    return type(value) is int and 1 <= value <= _MAX_INT64


def assigned(
    tx: Any,
    pt: ParamTypes,
    *,
    budget: Budget,
    hold: Hold,
    index: int,
    generation: int,
    until: datetime,
) -> bool:
    """Verify in a transaction that a budget and hold match the assigned item.

    Must run inside a caller-owned transaction alongside fixed booking, active
    budget, policy, permission, and ``start_held`` checks. Never catches
    database errors. Returns ``True`` only when exactly one row returns an
    exact boolean ``True``.
    """
    if type(budget) is not Budget or not budget.valid():
        return False
    if type(hold) is not Hold or not hold.valid():
        return False
    if _ZERO_HEX64 in (budget.run_id, budget.authority, budget.owner, hold.reference):
        return False
    if budget.run_id != hold.run_id or budget.per_item_maximum != hold.maximum:
        return False
    if budget.count > _MAX_COUNT or budget.count * budget.per_item_maximum > MAX_MICRO:
        return False
    if type(index) is not int or not (0 <= index < budget.count):
        return False
    if not _is_positive_int64(generation):
        return False
    if not _is_utc_datetime(until):
        return False

    rows = list(
        tx.execute_sql(
            _ASSIGNED_SQL,
            params={
                "owner": budget.owner,
                "batch": budget.batch,
                "index": index,
                "count": budget.count,
                "authority": budget.authority,
                "generation": generation,
                "reference": hold.reference,
                "workspace": hold.workspace,
                "account": hold.account,
                "authorization": hold.authorization,
                "reservation": hold.reservation,
                "until": until,
            },
            param_types={
                "owner": pt.STRING,
                "batch": pt.STRING,
                "index": pt.INT64,
                "count": pt.INT64,
                "authority": pt.STRING,
                "generation": pt.INT64,
                "reference": pt.STRING,
                "workspace": pt.STRING,
                "account": pt.STRING,
                "authorization": pt.STRING,
                "reservation": pt.STRING,
                "until": pt.TIMESTAMP,
            },
        )
    )
    if len(rows) != 1:
        return False
    row = rows[0]
    if not isinstance(row, (list, tuple)) or len(row) != 1:
        return False
    return row[0] is True
