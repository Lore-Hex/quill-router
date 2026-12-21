"""Cloud Spanner transaction layer for fixed restricted managed preassignment."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, TypeGuard

from trusted_router.sealed_budget import Budget, BudgetError, covered, reserve
from trusted_router.sealed_start import (
    MAX_MICRO as MAX_EXPOSURE,
)
from trusted_router.sealed_start import (
    _is_hex64,
    _is_identifier,
    _is_utc_datetime,
)
from trusted_router.storage_gcp_batch_dml import DmlStatement, execute_batch_dml

__all__ = [
    "MAX_COUNT",
    "MAX_EXPOSURE",
    "MAX_WINDOW",
    "ParamTypes",
    "ReadyPlan",
    "confirm_ready",
    "prepare",
]

MAX_COUNT = 60
MAX_WINDOW = timedelta(seconds=30)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ZERO_HEX64 = "0" * 64
_SCOPE_PREFIX = "tr-sealed-v1:"
_READY_STATE = "ready"
_POSITION_COLUMNS = 20

_PREPARE_PRECHECK_SQL = """\
SELECT
  @valid_from <= CURRENT_TIMESTAMP()
    AND CURRENT_TIMESTAMP() < @valid_until
    AND CURRENT_TIMESTAMP() < @allow_until,
  EXISTS (
    SELECT 1
    FROM tr_sealed_position
    WHERE owner_lookup_hash = @owner
      AND batch_id = @batch
  )"""

_RESERVATION_SCOPE_SQL = """\
SELECT 1
FROM tr_reservation@{FORCE_INDEX=tr_reservation_by_idemp}
WHERE idempotency_scope IS NOT NULL
  AND idempotency_scope IN UNNEST(@scopes)
LIMIT 1"""

_INSERT_POSITION_SQL = """\
INSERT INTO tr_sealed_position (
  owner_lookup_hash,
  batch_id,
  item_index,
  item_count,
  position_ref,
  workspace_id,
  key_hash,
  ledger_authority,
  restricted,
  allow_from,
  allow_until,
  close_from,
  assignment_until,
  position_state,
  decision_at,
  request_until,
  claim_generation,
  closed_generation,
  authorization_id,
  reservation_id
)
SELECT
  @owner,
  @batch,
  @index,
  @count,
  @reference,
  @workspace,
  @account,
  @authority,
  TRUE,
  @allow_from,
  @allow_until,
  @close_from,
  @assignment_until,
  'ready',
  CAST(NULL AS TIMESTAMP),
  CAST(NULL AS TIMESTAMP),
  CAST(NULL AS INT64),
  CAST(NULL AS INT64),
  CAST(NULL AS STRING),
  CAST(NULL AS STRING)
FROM UNNEST([1])
WHERE @valid_from <= CURRENT_TIMESTAMP()
  AND CURRENT_TIMESTAMP() < @valid_until
  AND CURRENT_TIMESTAMP() < @allow_until"""

_CONFIRM_POSITIONS_SQL = """\
SELECT
  owner_lookup_hash,
  batch_id,
  item_index,
  item_count,
  position_ref,
  workspace_id,
  key_hash,
  ledger_authority,
  restricted,
  allow_from,
  allow_until,
  close_from,
  assignment_until,
  position_state,
  decision_at,
  request_until,
  claim_generation,
  closed_generation,
  authorization_id,
  reservation_id
FROM tr_sealed_position
WHERE owner_lookup_hash = @owner
  AND batch_id = @batch
  AND @valid_from <= CURRENT_TIMESTAMP()
  AND CURRENT_TIMESTAMP() < @valid_until
  AND CURRENT_TIMESTAMP() < @allow_until
ORDER BY item_index ASC
LIMIT 61"""


class ParamTypes(Protocol):
    INT64: Any
    STRING: Any
    TIMESTAMP: Any

    def Array(self, element_type: Any, /) -> Any: ...


def _is_nonzero_hex64(value: object) -> bool:
    return _is_hex64(value) and value != _ZERO_HEX64


def _is_precise_utc_datetime(value: object) -> TypeGuard[datetime]:
    return type(value) is datetime and _is_utc_datetime(value) and value > _EPOCH


def _is_creator_window(
    valid_from: object,
    valid_until: object,
    allow_until: datetime,
) -> bool:
    if not (_is_precise_utc_datetime(valid_from) and _is_precise_utc_datetime(valid_until)):
        return False
    delta = valid_until - valid_from
    return timedelta(0) < delta <= MAX_WINDOW and valid_from < allow_until


def _matches_plan_timestamp(value: object, expected: datetime) -> bool:
    if not isinstance(value, datetime) or not _is_utc_datetime(value):
        return False
    nanosecond = getattr(value, "nanosecond", None)
    if nanosecond is not None:
        if type(nanosecond) is not int or nanosecond != value.microsecond * 1000:
            return False
    elif type(value) is not datetime:
        return False
    return (
        value.year == expected.year
        and value.month == expected.month
        and value.day == expected.day
        and value.hour == expected.hour
        and value.minute == expected.minute
        and value.second == expected.second
        and value.microsecond == expected.microsecond
    )


def _reservation_scopes(references: tuple[str, ...]) -> list[str]:
    return [f"{_SCOPE_PREFIX}{ref}" for ref in references]


def _has_reservation_scope(tx: Any, pt: ParamTypes, references: tuple[str, ...]) -> bool:
    rows = list(
        tx.execute_sql(
            _RESERVATION_SCOPE_SQL,
            params={"scopes": _reservation_scopes(references)},
            param_types={"scopes": pt.Array(pt.STRING)},
        )
    )
    return len(rows) != 0


def _check_insert_prefix(row_counts: Sequence[int]) -> None:
    for count in row_counts:
        if type(count) is not int:
            raise BudgetError("unexpected insert row count")
        if count == 0:
            raise BudgetError("ready position insert rejected")


@dataclass(frozen=True, repr=False, slots=True)
class ReadyPlan:
    """Immutable fixed restricted managed preassignment plan.

    Caller must independently verify the immutable plan, live identity,
    permission, and job inside the same transaction.
    """

    budget: Budget
    workspace: str
    account: str
    references: tuple[str, ...]
    allow_from: datetime
    allow_until: datetime
    close_from: datetime
    assignment_until: datetime

    def valid(self) -> bool:
        if type(self.budget) is not Budget or not self.budget.valid():
            return False
        if _ZERO_HEX64 in (
            self.budget.run_id,
            self.budget.authority,
            self.budget.owner,
        ):
            return False
        if self.budget.count > MAX_COUNT:
            return False
        if self.budget.count * self.budget.per_item_maximum > MAX_EXPOSURE:
            return False
        if not (_is_identifier(self.workspace) and _is_identifier(self.account)):
            return False
        if type(self.references) is not tuple or len(self.references) != self.budget.count:
            return False
        if not all(_is_nonzero_hex64(ref) for ref in self.references):
            return False
        if len(set(self.references)) != self.budget.count:
            return False
        if not (
            _is_precise_utc_datetime(self.allow_from)
            and _is_precise_utc_datetime(self.allow_until)
            and _is_precise_utc_datetime(self.close_from)
            and _is_precise_utc_datetime(self.assignment_until)
        ):
            return False
        return (
            self.allow_from < self.allow_until
            and self.allow_until < self.close_from
            and self.close_from < self.assignment_until
        )


def _row_matches_plan(row: object, plan: ReadyPlan, expected_index: int) -> bool:
    if not isinstance(row, (list, tuple)) or len(row) != _POSITION_COLUMNS:
        return False
    (
        owner_lookup_hash,
        batch_id,
        item_index,
        item_count,
        position_ref,
        workspace_id,
        key_hash,
        ledger_authority,
        restricted,
        allow_from,
        allow_until,
        close_from,
        assignment_until,
        position_state,
        decision_at,
        request_until,
        claim_generation,
        closed_generation,
        authorization_id,
        reservation_id,
    ) = row
    return (
        type(owner_lookup_hash) is str
        and owner_lookup_hash == plan.budget.owner
        and type(batch_id) is str
        and batch_id == plan.budget.batch
        and type(item_index) is int
        and item_index == expected_index
        and type(item_count) is int
        and item_count == plan.budget.count
        and type(position_ref) is str
        and position_ref == plan.references[expected_index]
        and type(workspace_id) is str
        and workspace_id == plan.workspace
        and type(key_hash) is str
        and key_hash == plan.account
        and type(ledger_authority) is str
        and ledger_authority == plan.budget.authority
        and restricted is True
        and _matches_plan_timestamp(allow_from, plan.allow_from)
        and _matches_plan_timestamp(allow_until, plan.allow_until)
        and _matches_plan_timestamp(close_from, plan.close_from)
        and _matches_plan_timestamp(assignment_until, plan.assignment_until)
        and type(position_state) is str
        and position_state == _READY_STATE
        and decision_at is None
        and request_until is None
        and claim_generation is None
        and closed_generation is None
        and authorization_id is None
        and reservation_id is None
    )


def prepare(
    tx: Any,
    pt: ParamTypes,
    *,
    plan: ReadyPlan,
    valid_from: datetime,
    valid_until: datetime,
) -> None:
    """Reserve fixed exposure and insert all restricted ready positions.

    Must run inside a caller-owned read-write transaction after the caller
    independently verifies the immutable plan, live identity, permission, and
    job in the same transaction. Caller must roll back on any exception. Raises
    ``BudgetError`` on refusal and never catches database errors.
    """
    if type(plan) is not ReadyPlan or not plan.valid():
        raise BudgetError("invalid ready plan")
    if not _is_creator_window(valid_from, valid_until, plan.allow_until):
        raise BudgetError("invalid creator window")

    precheck_rows = list(
        tx.execute_sql(
            _PREPARE_PRECHECK_SQL,
            params={
                "owner": plan.budget.owner,
                "batch": plan.budget.batch,
                "valid_from": valid_from,
                "valid_until": valid_until,
                "allow_until": plan.allow_until,
            },
            param_types={
                "owner": pt.STRING,
                "batch": pt.STRING,
                "valid_from": pt.TIMESTAMP,
                "valid_until": pt.TIMESTAMP,
                "allow_until": pt.TIMESTAMP,
            },
        )
    )
    if len(precheck_rows) != 1:
        raise BudgetError("precheck rejected")
    precheck = precheck_rows[0]
    if not isinstance(precheck, (list, tuple)) or len(precheck) != 2:
        raise BudgetError("precheck rejected")
    window_ok, position_exists = precheck
    if window_ok is not True:
        raise BudgetError("creator window rejected")
    if position_exists is not False:
        raise BudgetError("existing batch position")

    if _has_reservation_scope(tx, pt, plan.references):
        raise BudgetError("existing reservation scope")

    reserve(tx, pt, plan.budget)

    insert_param_types = {
        "owner": pt.STRING,
        "batch": pt.STRING,
        "index": pt.INT64,
        "count": pt.INT64,
        "reference": pt.STRING,
        "workspace": pt.STRING,
        "account": pt.STRING,
        "authority": pt.STRING,
        "allow_from": pt.TIMESTAMP,
        "allow_until": pt.TIMESTAMP,
        "close_from": pt.TIMESTAMP,
        "assignment_until": pt.TIMESTAMP,
        "valid_from": pt.TIMESTAMP,
        "valid_until": pt.TIMESTAMP,
    }
    statements: list[DmlStatement] = [
        (
            _INSERT_POSITION_SQL,
            {
                "owner": plan.budget.owner,
                "batch": plan.budget.batch,
                "index": index,
                "count": plan.budget.count,
                "reference": reference,
                "workspace": plan.workspace,
                "account": plan.account,
                "authority": plan.budget.authority,
                "allow_from": plan.allow_from,
                "allow_until": plan.allow_until,
                "close_from": plan.close_from,
                "assignment_until": plan.assignment_until,
                "valid_from": valid_from,
                "valid_until": valid_until,
            },
            insert_param_types,
        )
        for index, reference in enumerate(plan.references)
    ]
    execute_batch_dml(
        tx,
        statements,
        ((1,),) * plan.budget.count,
        check_prefix=_check_insert_prefix,
    )


def confirm_ready(
    tx: Any,
    pt: ParamTypes,
    *,
    plan: ReadyPlan,
    valid_from: datetime,
    valid_until: datetime,
) -> bool:
    """Strongly verify that a ready preassignment plan is active and intact.

    Performs only strong reads in the caller-owned transaction with no repair.
    Caller must independently verify the immutable plan, live identity,
    permission, and job in the same transaction. Never catches database errors.
    """
    if type(plan) is not ReadyPlan or not plan.valid():
        return False
    if not _is_creator_window(valid_from, valid_until, plan.allow_until):
        return False

    if not covered(tx, pt, plan.budget, active=True):
        return False

    if _has_reservation_scope(tx, pt, plan.references):
        return False

    rows = list(
        tx.execute_sql(
            _CONFIRM_POSITIONS_SQL,
            params={
                "owner": plan.budget.owner,
                "batch": plan.budget.batch,
                "valid_from": valid_from,
                "valid_until": valid_until,
                "allow_until": plan.allow_until,
            },
            param_types={
                "owner": pt.STRING,
                "batch": pt.STRING,
                "valid_from": pt.TIMESTAMP,
                "valid_until": pt.TIMESTAMP,
                "allow_until": pt.TIMESTAMP,
            },
        )
    )
    if len(rows) != plan.budget.count:
        return False
    return all(_row_matches_plan(row, plan, index) for index, row in enumerate(rows))
