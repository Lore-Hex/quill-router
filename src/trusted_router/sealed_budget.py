"""Cloud Spanner fixed exposure ledger library."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

__all__ = [
    "Budget",
    "BudgetError",
    "MAX_COUNT",
    "MAX_MICRO",
    "MIN_COUNT",
    "MIN_MICRO",
    "covered",
    "reserve",
]

MIN_MICRO = 1
MAX_MICRO = (1 << 63) - 1
MIN_COUNT = 1
MAX_COUNT = 50_000

_HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z", re.ASCII)
_BATCH_RE = re.compile(r"\Abatch_[0-9a-f]{32}\Z", re.ASCII)


class BudgetError(Exception):
    """Raised when a fixed exposure reservation is invalid or rejected."""


class ParamTypes(Protocol):
    INT64: Any
    STRING: Any


class WriteTransaction(Protocol):
    def execute_update(
        self,
        dml: str,
        params: dict[str, Any] | None = None,
        param_types: dict[str, Any] | None = None,
    ) -> int: ...


class ReadSnapshot(Protocol):
    def execute_sql(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        param_types: dict[str, Any] | None = None,
    ) -> Iterable[Any]: ...


def _is_hex64(value: object) -> bool:
    return type(value) is str and len(value) == 64 and _HEX64_RE.fullmatch(value) is not None


def _is_batch(value: object) -> bool:
    return type(value) is str and len(value) == 38 and _BATCH_RE.fullmatch(value) is not None


def _is_micro(value: object) -> bool:
    return type(value) is int and MIN_MICRO <= value <= MAX_MICRO


def _is_count(value: object) -> bool:
    return type(value) is int and MIN_COUNT <= value <= MAX_COUNT


def _parse_bool(value: object) -> bool | None:
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return value == 1
    return None


def _parse_timestamp(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if type(value) is str:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


@dataclass(frozen=True, slots=True)
class Budget:
    """Batch exposure claim; per_item_maximum is a trusted all-in maximum."""

    run_id: str
    authority: str
    owner: str
    batch: str
    count: int
    per_item_maximum: int

    def valid(self) -> bool:
        return (
            _is_hex64(self.run_id)
            and _is_hex64(self.authority)
            and _is_hex64(self.owner)
            and _is_batch(self.batch)
            and _is_count(self.count)
            and _is_micro(self.per_item_maximum)
            and self.per_item_maximum <= MAX_MICRO // self.count
        )


_RESERVE_UPDATE_SQL = """
UPDATE tr_sealed_budget
SET held_micro = held_micro + @exposure
WHERE run_id = @run_id
  AND authority = @authority
  AND owner = @owner
  AND per_item_maximum = @per_item_maximum
  AND enabled = TRUE
  AND limit_micro >= 1
  AND per_item_maximum >= 1
  AND held_micro >= 0
  AND held_micro <= limit_micro
  AND opens < expires
  AND opens <= CURRENT_TIMESTAMP()
  AND CURRENT_TIMESTAMP() < expires
  AND limit_micro - CASE
        WHEN held_micro >= 0 AND held_micro <= limit_micro THEN held_micro
        ELSE limit_micro
      END >= @exposure
""".strip()

_RESERVE_INSERT_SQL = """
INSERT INTO tr_sealed_exposure (
  owner,
  batch,
  run_id,
  authority,
  count,
  per_item_maximum
) VALUES (
  @owner,
  @batch,
  @run_id,
  @authority,
  @count,
  @per_item_maximum
)
""".strip()

_COVERED_BASE_SQL = """
SELECT
  b.run_id,
  b.authority,
  b.owner,
  b.limit_micro,
  b.per_item_maximum,
  b.held_micro,
  b.enabled,
  b.opens,
  b.expires,
  e.owner,
  e.batch,
  e.run_id,
  e.authority,
  e.count,
  e.per_item_maximum
FROM tr_sealed_exposure AS e
JOIN tr_sealed_budget AS b
  ON b.run_id = e.run_id
 AND b.authority = e.authority
 AND b.owner = e.owner
 AND b.per_item_maximum = e.per_item_maximum
WHERE e.owner = @owner
  AND e.batch = @batch
  AND e.run_id = @run_id
  AND e.authority = @authority
  AND e.count = @count
  AND e.per_item_maximum = @per_item_maximum
  AND b.limit_micro >= 1
  AND b.per_item_maximum >= 1
  AND b.held_micro >= @exposure
  AND b.held_micro <= b.limit_micro
  AND b.enabled IN (TRUE, FALSE)
  AND b.opens IS NOT NULL
  AND b.expires IS NOT NULL
  AND b.opens < b.expires
""".strip()

_COVERED_ACTIVE_SQL = (
    _COVERED_BASE_SQL
    + "\n  AND b.enabled = TRUE"
    + "\n  AND b.opens <= CURRENT_TIMESTAMP()"
    + "\n  AND CURRENT_TIMESTAMP() < b.expires"
)


def reserve(transaction: WriteTransaction, pt: ParamTypes, budget: Budget) -> None:
    """Charge batch exposure and insert an immutable exposure record.

    Must run inside a caller-owned read-write transaction. Caller must roll back
    the transaction on any exception. Never catches database errors.
    """
    if type(budget) is not Budget or not budget.valid():
        raise BudgetError("invalid budget")
    exposure = budget.count * budget.per_item_maximum

    updated = transaction.execute_update(
        _RESERVE_UPDATE_SQL,
        params={
            "run_id": budget.run_id,
            "authority": budget.authority,
            "owner": budget.owner,
            "per_item_maximum": budget.per_item_maximum,
            "exposure": exposure,
        },
        param_types={
            "run_id": pt.STRING,
            "authority": pt.STRING,
            "owner": pt.STRING,
            "per_item_maximum": pt.INT64,
            "exposure": pt.INT64,
        },
    )
    if type(updated) is not int or updated != 1:
        raise BudgetError("budget reservation rejected")

    inserted = transaction.execute_update(
        _RESERVE_INSERT_SQL,
        params={
            "owner": budget.owner,
            "batch": budget.batch,
            "run_id": budget.run_id,
            "authority": budget.authority,
            "count": budget.count,
            "per_item_maximum": budget.per_item_maximum,
        },
        param_types={
            "owner": pt.STRING,
            "batch": pt.STRING,
            "run_id": pt.STRING,
            "authority": pt.STRING,
            "count": pt.INT64,
            "per_item_maximum": pt.INT64,
        },
    )
    if type(inserted) is not int or inserted != 1:
        raise BudgetError("exposure insert rejected")


def covered(reader: ReadSnapshot, pt: ParamTypes, budget: Budget, *, active: bool) -> bool:
    """Verify in a single consistent read that a batch exposure is covered.

    Trusted callers must still establish worst-case item exposure independently.
    """
    if type(budget) is not Budget or not budget.valid() or type(active) is not bool:
        return False
    exposure = budget.count * budget.per_item_maximum

    sql = _COVERED_ACTIVE_SQL if active else _COVERED_BASE_SQL
    rows = list(
        reader.execute_sql(
            sql,
            params={
                "owner": budget.owner,
                "batch": budget.batch,
                "run_id": budget.run_id,
                "authority": budget.authority,
                "count": budget.count,
                "per_item_maximum": budget.per_item_maximum,
                "exposure": exposure,
            },
            param_types={
                "owner": pt.STRING,
                "batch": pt.STRING,
                "run_id": pt.STRING,
                "authority": pt.STRING,
                "count": pt.INT64,
                "per_item_maximum": pt.INT64,
                "exposure": pt.INT64,
            },
        )
    )
    if len(rows) != 1:
        return False
    row = rows[0]
    if not isinstance(row, (list, tuple)) or len(row) != 15:
        return False
    (
        b_run_id,
        b_authority,
        b_owner,
        b_limit_micro,
        b_per_item_maximum,
        b_held_micro,
        b_enabled,
        b_opens,
        b_expires,
        e_owner,
        e_batch,
        e_run_id,
        e_authority,
        e_count,
        e_per_item_maximum,
    ) = row

    enabled = _parse_bool(b_enabled)
    opens_dt = _parse_timestamp(b_opens)
    expires_dt = _parse_timestamp(b_expires)
    if enabled is None or opens_dt is None or expires_dt is None:
        return False
    if (opens_dt.utcoffset() is None) != (expires_dt.utcoffset() is None):
        return False
    if not (opens_dt < expires_dt):
        return False
    if active and not enabled:
        return False

    return (
        type(b_run_id) is str
        and b_run_id == budget.run_id
        and type(b_authority) is str
        and b_authority == budget.authority
        and type(b_owner) is str
        and b_owner == budget.owner
        and _is_micro(b_limit_micro)
        and type(b_per_item_maximum) is int
        and b_per_item_maximum == budget.per_item_maximum
        and type(b_held_micro) is int
        and exposure <= b_held_micro <= b_limit_micro
        and type(e_owner) is str
        and e_owner == budget.owner
        and type(e_batch) is str
        and e_batch == budget.batch
        and type(e_run_id) is str
        and e_run_id == budget.run_id
        and type(e_authority) is str
        and e_authority == budget.authority
        and type(e_count) is int
        and e_count == budget.count
        and type(e_per_item_maximum) is int
        and e_per_item_maximum == budget.per_item_maximum
    )
