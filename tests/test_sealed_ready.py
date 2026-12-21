"""Unit tests for fixed restricted managed preassignment preparation and confirmation."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, asdict, fields, replace
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core.exceptions import Aborted, AlreadyExists, FailedPrecondition
from google.rpc import code_pb2
from google.rpc.error_details_pb2 import RetryInfo
from google.rpc.status_pb2 import Status

from trusted_router.sealed_budget import Budget, BudgetError
from trusted_router.sealed_ready import MAX_COUNT, MAX_EXPOSURE, ReadyPlan, confirm_ready, prepare

_STRING = object()
_INT64 = object()
_TIMESTAMP = object()
_ARRAY_STRING = object()


def _array_type(element_type: object) -> object:
    assert element_type is _STRING
    return _ARRAY_STRING


_PT = SimpleNamespace(
    STRING=_STRING,
    INT64=_INT64,
    TIMESTAMP=_TIMESTAMP,
    Array=_array_type,
)

_BUDGET = Budget("1" * 64, "2" * 64, "3" * 64, "batch_" + "4" * 32, 2, 9)
_REFS = ("a" * 64, "b" * 64)
_ALLOW_FROM = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
_ALLOW_UNTIL = datetime(2026, 1, 2, 3, 5, 5, 123456, tzinfo=UTC)
_CLOSE_FROM = datetime(2026, 1, 2, 3, 6, 5, 123456, tzinfo=UTC)
_ASSIGNMENT_UNTIL = datetime(2026, 1, 2, 3, 7, 5, 123456, tzinfo=UTC)
_VALID_FROM = datetime(2026, 1, 2, 3, 4, 0, tzinfo=UTC)
_VALID_UNTIL = datetime(2026, 1, 2, 3, 4, 20, tzinfo=UTC)
_BUDGET_OPENS = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
_BUDGET_EXPIRES = datetime(2026, 1, 3, 0, 0, 0, tzinfo=UTC)

_PLAN = ReadyPlan(
    budget=_BUDGET,
    workspace="test-workspace",
    account="example-account",
    references=_REFS,
    allow_from=_ALLOW_FROM,
    allow_until=_ALLOW_UNTIL,
    close_from=_CLOSE_FROM,
    assignment_until=_ASSIGNMENT_UNTIL,
)


class _BudgetSub(Budget):
    pass


class _PlanSub(ReadyPlan):
    pass


class _IntSub(int):
    pass


class _StrSub(str):
    pass


class _TupleSub(tuple):
    pass


class _DatetimeSub(datetime):
    pass


class _NanoDatetime(datetime):
    nanosecond: int

    def __new__(
        cls,
        year: int,
        month: int,
        day: int,
        hour: int = 0,
        minute: int = 0,
        second: int = 0,
        microsecond: int = 0,
        tzinfo: tzinfo | None = None,
        *,
        fold: int = 0,
        nanosecond: int | None = None,
    ) -> _NanoDatetime:
        inst = super().__new__(
            cls, year, month, day, hour, minute, second, microsecond, tzinfo, fold=fold
        )
        inst.nanosecond = microsecond * 1000 if nanosecond is None else nanosecond
        return inst


class _ZeroOffsetWithDst(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1)

    def tzname(self, dt: datetime | None) -> str:
        return "BAD"


def _make_refs(count: int) -> tuple[str, ...]:
    return tuple(f"{index + 1:064x}" for index in range(count))


def _covered_row(plan: ReadyPlan, *, limit_micro: int | None = None) -> tuple[Any, ...]:
    exposure = plan.budget.count * plan.budget.per_item_maximum
    limit = exposure if limit_micro is None else limit_micro
    return (
        plan.budget.run_id,
        plan.budget.authority,
        plan.budget.owner,
        limit,
        plan.budget.per_item_maximum,
        exposure,
        True,
        _BUDGET_OPENS,
        _BUDGET_EXPIRES,
        plan.budget.owner,
        plan.budget.batch,
        plan.budget.run_id,
        plan.budget.authority,
        plan.budget.count,
        plan.budget.per_item_maximum,
    )


def _position_row(plan: ReadyPlan, index: int) -> tuple[Any, ...]:
    return (
        plan.budget.owner,
        plan.budget.batch,
        index,
        plan.budget.count,
        plan.references[index],
        plan.workspace,
        plan.account,
        plan.budget.authority,
        True,
        plan.allow_from,
        plan.allow_until,
        plan.close_from,
        plan.assignment_until,
        "ready",
        None,
        None,
        None,
        None,
        None,
        None,
    )


def _position_rows(plan: ReadyPlan) -> list[tuple[Any, ...]]:
    return [_position_row(plan, index) for index in range(plan.budget.count)]


class FakeTx:
    def __init__(
        self,
        *,
        sql_results: list[list[Any]] | None = None,
        update_results: list[Any] | None = None,
        batch_result: tuple[Any, list[Any]] | None = None,
    ) -> None:
        self.events: list[str] = []
        self.sql_calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.update_calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.batch_calls: list[list[tuple[str, dict[str, Any], dict[str, Any]]]] = []
        self._sql_results = list(sql_results or [])
        self._update_results = list(update_results or [])
        self._batch_result = batch_result

    def execute_sql(
        self,
        sql: str,
        *,
        params: dict[str, Any],
        param_types: dict[str, Any],
    ) -> Any:
        self.events.append("sql")
        self.sql_calls.append((sql, params, param_types))
        return iter(self._sql_results.pop(0))

    def execute_update(
        self,
        sql: str,
        *,
        params: dict[str, Any],
        param_types: dict[str, Any],
    ) -> Any:
        self.events.append("update")
        self.update_calls.append((sql, params, param_types))
        return self._update_results.pop(0)

    def batch_update(
        self,
        statements: list[tuple[str, dict[str, Any], dict[str, Any]]],
    ) -> tuple[Any, list[Any]]:
        self.events.append("batch")
        self.batch_calls.append(list(statements))
        assert self._batch_result is not None
        return self._batch_result


def _prepare_tx(plan: ReadyPlan = _PLAN) -> FakeTx:
    return FakeTx(
        sql_results=[[(True, False)], []],
        update_results=[1, 1],
        batch_result=(SimpleNamespace(code=0, message="", details=()), [1] * plan.budget.count),
    )


def _confirm_tx(plan: ReadyPlan = _PLAN) -> FakeTx:
    return FakeTx(
        sql_results=[[_covered_row(plan)], [], _position_rows(plan)],
    )


def _plan_fields(plan: ReadyPlan) -> dict[str, Any]:
    return {field.name: getattr(plan, field.name) for field in fields(plan)}


def test_ready_plan_is_frozen_slotted_and_hides_repr() -> None:
    assert not hasattr(_PLAN, "__dict__")
    with pytest.raises(FrozenInstanceError):
        _PLAN.workspace = "other"  # type: ignore[misc]
    # Slots refuse extra attributes even independently of frozen assignment.
    with pytest.raises(AttributeError):
        object.__setattr__(_PLAN, "extra", 1)
    # Python versions differ in the error from a frozen slots setter.
    with pytest.raises((AttributeError, TypeError)):
        _PLAN.extra = 1  # type: ignore[attr-defined]
    rendered = repr(_PLAN)
    for secret in (_PLAN.workspace, _PLAN.account, _BUDGET.owner, _REFS[0]):
        assert secret not in rendered


def test_prepare_executes_exact_statements_order_and_bindings() -> None:
    tx = _prepare_tx()
    prepare(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)

    assert tx.events == ["sql", "sql", "update", "update", "batch"]
    (precheck_sql, precheck_params, precheck_types), (scope_sql, scope_params, scope_types) = (
        tx.sql_calls
    )
    assert precheck_params == {
        "owner": _BUDGET.owner,
        "batch": _BUDGET.batch,
        "valid_from": _VALID_FROM,
        "valid_until": _VALID_UNTIL,
        "allow_until": _ALLOW_UNTIL,
    }
    assert precheck_types == {
        "owner": _STRING,
        "batch": _STRING,
        "valid_from": _TIMESTAMP,
        "valid_until": _TIMESTAMP,
        "allow_until": _TIMESTAMP,
    }
    for clause in (
        "@valid_from <= CURRENT_TIMESTAMP()",
        "CURRENT_TIMESTAMP() < @valid_until",
        "CURRENT_TIMESTAMP() < @allow_until",
        "FROM tr_sealed_position",
        "owner_lookup_hash = @owner",
        "batch_id = @batch",
    ):
        assert clause in precheck_sql

    assert scope_params == {"scopes": [f"tr-sealed-v1:{ref}" for ref in _REFS]}
    assert scope_types == {"scopes": _ARRAY_STRING}
    for clause in (
        "FROM tr_reservation@{FORCE_INDEX=tr_reservation_by_idemp}",
        "idempotency_scope IS NOT NULL",
        "idempotency_scope IN UNNEST(@scopes)",
        "LIMIT 1",
    ):
        assert clause in scope_sql

    assert len(tx.update_calls) == 2
    assert tx.update_calls[0][1]["exposure"] == _BUDGET.count * _BUDGET.per_item_maximum
    assert tx.update_calls[1][1]["batch"] == _BUDGET.batch

    (statements,) = tx.batch_calls
    assert len(statements) == 2
    assert statements[0][0] is statements[1][0]
    insert_sql = statements[0][0]
    for clause in (
        "INSERT INTO tr_sealed_position (",
        "TRUE,",
        "'ready',",
        "CAST(NULL AS TIMESTAMP),",
        "CAST(NULL AS INT64),",
        "CAST(NULL AS STRING)",
        "FROM UNNEST([1])",
        "@valid_from <= CURRENT_TIMESTAMP()",
        "CURRENT_TIMESTAMP() < @valid_until",
        "CURRENT_TIMESTAMP() < @allow_until",
    ):
        assert clause in insert_sql
    for value in (
        _BUDGET.owner,
        _BUDGET.batch,
        _BUDGET.authority,
        _PLAN.workspace,
        _PLAN.account,
        *_REFS,
    ):
        assert value not in precheck_sql
        assert value not in scope_sql
        assert value not in insert_sql

    expected_insert_types = {
        "owner": _STRING,
        "batch": _STRING,
        "index": _INT64,
        "count": _INT64,
        "reference": _STRING,
        "workspace": _STRING,
        "account": _STRING,
        "authority": _STRING,
        "allow_from": _TIMESTAMP,
        "allow_until": _TIMESTAMP,
        "close_from": _TIMESTAMP,
        "assignment_until": _TIMESTAMP,
        "valid_from": _TIMESTAMP,
        "valid_until": _TIMESTAMP,
    }
    for index, (sql, params, param_types) in enumerate(statements):
        assert sql == insert_sql
        assert param_types == expected_insert_types
        assert params == {
            "owner": _BUDGET.owner,
            "batch": _BUDGET.batch,
            "index": index,
            "count": _BUDGET.count,
            "reference": _REFS[index],
            "workspace": _PLAN.workspace,
            "account": _PLAN.account,
            "authority": _BUDGET.authority,
            "allow_from": _ALLOW_FROM,
            "allow_until": _ALLOW_UNTIL,
            "close_from": _CLOSE_FROM,
            "assignment_until": _ASSIGNMENT_UNTIL,
            "valid_from": _VALID_FROM,
            "valid_until": _VALID_UNTIL,
        }


def test_confirm_ready_executes_exact_strong_reads_only() -> None:
    tx = _confirm_tx()
    assert confirm_ready(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)
    assert tx.events == ["sql", "sql", "sql"]
    assert not tx.update_calls
    assert not tx.batch_calls

    covered_call, scope_call, pos_call = tx.sql_calls
    assert "b.enabled = TRUE" in covered_call[0]
    assert scope_call[1] == {"scopes": [f"tr-sealed-v1:{ref}" for ref in _REFS]}
    assert scope_call[2] == {"scopes": _ARRAY_STRING}
    assert "FORCE_INDEX=tr_reservation_by_idemp" in scope_call[0]

    pos_sql, pos_params, pos_types = pos_call
    assert pos_params == {
        "owner": _BUDGET.owner,
        "batch": _BUDGET.batch,
        "valid_from": _VALID_FROM,
        "valid_until": _VALID_UNTIL,
        "allow_until": _ALLOW_UNTIL,
    }
    assert pos_types == {
        "owner": _STRING,
        "batch": _STRING,
        "valid_from": _TIMESTAMP,
        "valid_until": _TIMESTAMP,
        "allow_until": _TIMESTAMP,
    }
    for clause in (
        "FROM tr_sealed_position",
        "owner_lookup_hash = @owner",
        "batch_id = @batch",
        "@valid_from <= CURRENT_TIMESTAMP()",
        "CURRENT_TIMESTAMP() < @valid_until",
        "CURRENT_TIMESTAMP() < @allow_until",
        "ORDER BY item_index ASC",
        "LIMIT 61",
    ):
        assert clause in pos_sql
    for value in (_BUDGET.owner, _BUDGET.batch, _PLAN.workspace, _PLAN.account, *_REFS):
        assert value not in pos_sql


@pytest.mark.parametrize(
    ("plan", "valid_from", "valid_until"),
    [
        (None, _VALID_FROM, _VALID_UNTIL),
        (_PlanSub(**_plan_fields(_PLAN)), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, budget=None), _VALID_FROM, _VALID_UNTIL),  # type: ignore[arg-type]
        (replace(_PLAN, budget=_BudgetSub(**asdict(_BUDGET))), _VALID_FROM, _VALID_UNTIL),
        (
            replace(_PLAN, budget=replace(_BUDGET, count=0), references=()),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(_PLAN, budget=replace(_BUDGET, count=True), references=_make_refs(1)),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(_PLAN, budget=replace(_BUDGET, count=_IntSub(2))),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(_PLAN, budget=replace(_BUDGET, count=61), references=_make_refs(61)),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (replace(_PLAN, budget=replace(_BUDGET, per_item_maximum=0)), _VALID_FROM, _VALID_UNTIL),
        (
            replace(_PLAN, budget=replace(_BUDGET, per_item_maximum=True)),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(_PLAN, budget=replace(_BUDGET, per_item_maximum=_IntSub(9))),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(
                _PLAN,
                budget=replace(_BUDGET, count=1, per_item_maximum=MAX_EXPOSURE + 1),
                references=_make_refs(1),
            ),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(_PLAN, budget=replace(_BUDGET, count=2, per_item_maximum=(1 << 52) + 1)),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(
                _PLAN,
                budget=replace(_BUDGET, count=MAX_COUNT, per_item_maximum=(MAX_EXPOSURE // 60) + 1),
                references=_make_refs(MAX_COUNT),
            ),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (replace(_PLAN, budget=replace(_BUDGET, owner="0" * 64)), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, budget=replace(_BUDGET, run_id="0" * 64)), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, budget=replace(_BUDGET, authority="0" * 64)), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, budget=replace(_BUDGET, owner="A" * 64)), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, budget=replace(_BUDGET, batch="bad")), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, workspace=""), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, workspace="bad space"), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, workspace="w" * 65), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, workspace=_StrSub("test-workspace")), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, account=""), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, account="bad space"), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, account=_StrSub("example-account")), _VALID_FROM, _VALID_UNTIL),
        (
            replace(_PLAN, references=list(_REFS)),  # type: ignore[arg-type]
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (replace(_PLAN, references=_TupleSub(_REFS)), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, references=(_REFS[0],)), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, references=(*_REFS, "c" * 64)), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, references=(_REFS[0], _REFS[0])), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, references=("0" * 64, _REFS[1])), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, references=("A" * 64, _REFS[1])), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, references=("a" * 63, _REFS[1])), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, references=(_StrSub(_REFS[0]), _REFS[1])), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, allow_from=None), _VALID_FROM, _VALID_UNTIL),  # type: ignore[arg-type]
        (
            replace(_PLAN, allow_from="2026-01-02T03:04:05Z"),  # type: ignore[arg-type]
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(_PLAN, allow_from=date(2026, 1, 2)),  # type: ignore[arg-type]
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (replace(_PLAN, allow_from=_ALLOW_FROM.replace(tzinfo=None)), _VALID_FROM, _VALID_UNTIL),
        (
            replace(_PLAN, allow_from=_ALLOW_FROM.replace(tzinfo=timezone(timedelta(hours=1)))),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (replace(_PLAN, allow_from=_ALLOW_FROM.replace(fold=1)), _VALID_FROM, _VALID_UNTIL),
        (
            replace(_PLAN, allow_from=_ALLOW_FROM.replace(tzinfo=_ZeroOffsetWithDst())),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(_PLAN, allow_from=_DatetimeSub(2026, 1, 2, 3, 4, 5, tzinfo=UTC)),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(
                _PLAN,
                allow_from=_NanoDatetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC, nanosecond=0),
            ),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(
                _PLAN,
                allow_from=_NanoDatetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC, nanosecond=1),
            ),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(_PLAN, allow_from=datetime(1970, 1, 1, tzinfo=UTC)),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(_PLAN, allow_from=datetime(1969, 12, 31, 23, 59, 59, tzinfo=UTC)),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (replace(_PLAN, allow_until=_ALLOW_FROM), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, close_from=_ALLOW_UNTIL), _VALID_FROM, _VALID_UNTIL),
        (replace(_PLAN, assignment_until=_CLOSE_FROM), _VALID_FROM, _VALID_UNTIL),
        (_PLAN, None, _VALID_UNTIL),
        (_PLAN, _VALID_FROM, None),
        (_PLAN, _VALID_FROM.replace(tzinfo=None), _VALID_UNTIL),
        (_PLAN, _VALID_FROM, _VALID_UNTIL.replace(fold=1)),
        (_PLAN, _DatetimeSub(2026, 1, 2, 3, 4, 0, tzinfo=UTC), _VALID_UNTIL),
        (_PLAN, _NanoDatetime(2026, 1, 2, 3, 4, 0, tzinfo=UTC, nanosecond=1), _VALID_UNTIL),
        (_PLAN, datetime(1970, 1, 1, tzinfo=UTC), datetime(1970, 1, 1, 0, 0, 5, tzinfo=UTC)),
        (_PLAN, _VALID_FROM, _VALID_FROM),
        (_PLAN, _VALID_UNTIL, _VALID_FROM),
        (_PLAN, _VALID_FROM, _VALID_FROM + timedelta(seconds=30, microseconds=1)),
        (_PLAN, _ALLOW_UNTIL, _ALLOW_UNTIL + timedelta(seconds=5)),
        (_PLAN, _ALLOW_UNTIL + timedelta(microseconds=1), _ALLOW_UNTIL + timedelta(seconds=5)),
    ],
)
def test_invalid_inputs_refuse_without_querying(
    plan: Any,
    valid_from: Any,
    valid_until: Any,
) -> None:
    tx_prepare = FakeTx()
    with pytest.raises(BudgetError):
        prepare(tx_prepare, _PT, plan=plan, valid_from=valid_from, valid_until=valid_until)
    assert not tx_prepare.events

    tx_confirm = FakeTx()
    assert (
        confirm_ready(tx_confirm, _PT, plan=plan, valid_from=valid_from, valid_until=valid_until)
        is False
    )
    assert not tx_confirm.events


@pytest.mark.parametrize(
    ("plan", "valid_from", "valid_until"),
    [
        (
            replace(
                _PLAN,
                budget=replace(_BUDGET, count=1, per_item_maximum=MAX_EXPOSURE),
                references=_make_refs(1),
            ),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(_PLAN, budget=replace(_BUDGET, count=2, per_item_maximum=1 << 52)),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (
            replace(
                _PLAN,
                budget=replace(_BUDGET, count=MAX_COUNT, per_item_maximum=MAX_EXPOSURE // 60),
                references=_make_refs(MAX_COUNT),
            ),
            _VALID_FROM,
            _VALID_UNTIL,
        ),
        (_PLAN, _VALID_FROM, _VALID_FROM + timedelta(microseconds=1)),
        (_PLAN, _VALID_FROM, _VALID_FROM + timedelta(seconds=30)),
        (
            _PLAN,
            _ALLOW_UNTIL - timedelta(seconds=5),
            _ALLOW_UNTIL + timedelta(seconds=25),
        ),
        (
            replace(
                _PLAN,
                allow_from=datetime(1970, 1, 1, 0, 0, 0, 1, tzinfo=timezone(timedelta(0))),
            ),
            datetime(1970, 1, 1, 0, 0, 0, 1, tzinfo=timezone(timedelta(0))),
            datetime(1970, 1, 1, 0, 0, 10, 1, tzinfo=timezone(timedelta(0))),
        ),
    ],
)
def test_inclusive_bounds_succeed(
    plan: ReadyPlan,
    valid_from: datetime,
    valid_until: datetime,
) -> None:
    tx_prepare = _prepare_tx(plan)
    prepare(tx_prepare, _PT, plan=plan, valid_from=valid_from, valid_until=valid_until)
    assert len(tx_prepare.batch_calls[0]) == plan.budget.count

    tx_confirm = _confirm_tx(plan)
    assert confirm_ready(
        tx_confirm,
        _PT,
        plan=plan,
        valid_from=valid_from,
        valid_until=valid_until,
    )


@pytest.mark.parametrize(
    "precheck_rows",
    [
        [],
        [(False, False)],
        [(True, True)],
        [(False, True)],
        [(1, False)],
        [(True, 0)],
        [(True, None)],
        [(None, False)],
        [(True,)],
        [(True, False, True)],
        [(True, False), (True, False)],
    ],
)
def test_prepare_rejects_precheck_failure_before_writes(precheck_rows: list[Any]) -> None:
    tx = FakeTx(sql_results=[precheck_rows])
    with pytest.raises(BudgetError):
        prepare(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)
    assert tx.events == ["sql"]


def test_prepare_rejects_existing_reservation_scope_before_reserve() -> None:
    tx = FakeTx(sql_results=[[(True, False)], [(1,)]])
    with pytest.raises(BudgetError):
        prepare(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)
    assert tx.events == ["sql", "sql"]


@pytest.mark.parametrize("update_results", [[0], [1, 0]])
def test_prepare_propagates_reserve_refusal_before_batch(update_results: list[int]) -> None:
    tx = FakeTx(sql_results=[[(True, False)], []], update_results=update_results)
    with pytest.raises(BudgetError):
        prepare(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)
    assert not tx.batch_calls


@pytest.mark.parametrize("row_counts", [[0, 0], [1, 0], [0, 1], [True, 1]])
def test_prepare_rejects_zero_or_non_int_batch_counts_with_budget_error(
    row_counts: list[Any],
) -> None:
    tx = FakeTx(
        sql_results=[[(True, False)], []],
        update_results=[1, 1],
        batch_result=(SimpleNamespace(code=0, message="", details=()), row_counts),
    )
    with pytest.raises(BudgetError):
        prepare(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)


@pytest.mark.parametrize("row_counts", [[1], [2, 1], [1, 1, 1]])
def test_prepare_raises_failed_precondition_on_unexpected_batch_counts(
    row_counts: list[int],
) -> None:
    tx = FakeTx(
        sql_results=[[(True, False)], []],
        update_results=[1, 1],
        batch_result=(SimpleNamespace(code=0, message="", details=()), row_counts),
    )
    with pytest.raises(FailedPrecondition):
        prepare(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)


def test_prepare_propagates_batch_aborted_with_retry_metadata() -> None:
    retry_info = RetryInfo()
    retry_info.retry_delay.seconds = 2
    status = Status(code=code_pb2.ABORTED, message="aborted")
    status.details.add().Pack(retry_info)
    tx = FakeTx(
        sql_results=[[(True, False)], []],
        update_results=[1, 1],
        batch_result=(status, [0]),
    )
    with pytest.raises(Aborted) as exc_info:
        prepare(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)
    assert exc_info.value.errors[0].trailing_metadata() == (
        ("google.rpc.retryinfo-bin", retry_info.SerializeToString()),
    )


def test_prepare_propagates_batch_already_exists() -> None:
    status = Status(code=code_pb2.ALREADY_EXISTS, message="duplicate position_ref")
    tx = FakeTx(
        sql_results=[[(True, False)], []],
        update_results=[1, 1],
        batch_result=(status, [1]),
    )
    with pytest.raises(AlreadyExists):
        prepare(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)


def test_confirm_ready_accepts_list_rows_and_exact_microsecond_nanodatetime() -> None:
    rows = []
    for index in range(_PLAN.budget.count):
        row = list(_position_row(_PLAN, index))
        row[9] = _NanoDatetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
        row[10] = _NanoDatetime(2026, 1, 2, 3, 5, 5, 123456, tzinfo=UTC)
        row[11] = _NanoDatetime(2026, 1, 2, 3, 6, 5, 123456, tzinfo=UTC)
        row[12] = _NanoDatetime(2026, 1, 2, 3, 7, 5, 123456, tzinfo=UTC)
        rows.append(row)
    tx = FakeTx(sql_results=[[_covered_row(_PLAN)], [], rows])
    assert confirm_ready(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)


def test_confirm_ready_rejects_uncovered_budget() -> None:
    tx = FakeTx(sql_results=[[]])
    assert (
        confirm_ready(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)
        is False
    )
    assert tx.events == ["sql"]


def test_confirm_ready_rejects_existing_reservation_scope() -> None:
    tx = FakeTx(sql_results=[[_covered_row(_PLAN)], [(1,)]])
    assert (
        confirm_ready(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)
        is False
    )
    assert tx.events == ["sql", "sql"]


def test_confirm_ready_rejects_stale_missing_orphan_and_out_of_order_reads() -> None:
    row0, row1 = _position_rows(_PLAN)
    orphan = list(row1)
    orphan[2] = 2
    orphan[4] = "c" * 64

    for bad_rows in (
        [],
        [row0],
        [row0, row1, tuple(orphan)],
        [row1, row0],
        [row0, row0],
        [row0, tuple(orphan)],
        [row0[:-1], row1],
        [(*row0, None), row1],
        [{"owner_lookup_hash": _BUDGET.owner}, row1],
    ):
        tx = FakeTx(sql_results=[[_covered_row(_PLAN)], [], bad_rows])
        assert (
            confirm_ready(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)
            is False
        )


def test_confirm_ready_rejects_61st_orphan_row_for_max_batch() -> None:
    plan = replace(
        _PLAN,
        budget=replace(_BUDGET, count=MAX_COUNT),
        references=_make_refs(MAX_COUNT),
    )
    rows = _position_rows(plan)
    extra = list(rows[-1])
    extra[2] = MAX_COUNT
    extra[4] = "f" * 64
    rows.append(tuple(extra))
    tx = FakeTx(sql_results=[[_covered_row(plan)], [], rows])
    assert (
        confirm_ready(tx, _PT, plan=plan, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)
        is False
    )


@pytest.mark.parametrize(
    ("column_index", "bad_value"),
    [
        (0, "9" * 64),
        (0, _StrSub(_BUDGET.owner)),
        (1, "batch_" + "9" * 32),
        (2, 0),  # Duplicate index with every other field, including the reference, intact.
        (2, True),
        (2, _IntSub(1)),
        (3, 3),
        (3, _IntSub(2)),
        (4, _REFS[0]),
        (4, "c" * 64),
        (5, "other-workspace"),
        (6, "other-account"),
        (7, "9" * 64),
        (8, False),
        (8, 1),
        (8, None),
        (9, _ALLOW_FROM + timedelta(microseconds=1)),
        (9, _NanoDatetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC, nanosecond=123456001)),
        (9, _DatetimeSub(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)),
        (9, _ALLOW_FROM.replace(tzinfo=None)),
        (9, _ALLOW_FROM.replace(fold=1)),
        (9, _ALLOW_FROM.isoformat()),
        (10, _ALLOW_UNTIL + timedelta(microseconds=1)),
        (11, _CLOSE_FROM + timedelta(microseconds=1)),
        (12, _ASSIGNMENT_UNTIL + timedelta(microseconds=1)),
        (13, "booked"),
        (13, "closed"),
        (13, "READY"),
        (13, None),
        (14, _ALLOW_FROM),
        (15, _ALLOW_UNTIL),
        (16, 1),
        (16, 0),
        (17, 1),
        (18, "example-auth"),
        (18, ""),
        (19, "sbc-" + "6" * 32),
        (19, ""),
    ],
)
def test_confirm_ready_rejects_any_mismatched_position_field(
    column_index: int,
    bad_value: Any,
) -> None:
    rows = [list(row) for row in _position_rows(_PLAN)]
    rows[1][column_index] = bad_value
    tx = FakeTx(sql_results=[[_covered_row(_PLAN)], [], rows])
    assert (
        confirm_ready(tx, _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)
        is False
    )


def test_database_errors_propagate() -> None:
    class FailingTx:
        def execute_sql(self, sql: str, *, params: Any, param_types: Any) -> Any:
            raise RuntimeError("db error")

    with pytest.raises(RuntimeError, match="db error"):
        prepare(FailingTx(), _PT, plan=_PLAN, valid_from=_VALID_FROM, valid_until=_VALID_UNTIL)

    with pytest.raises(RuntimeError, match="db error"):
        confirm_ready(
            FailingTx(),
            _PT,
            plan=_PLAN,
            valid_from=_VALID_FROM,
            valid_until=_VALID_UNTIL,
        )
