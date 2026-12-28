"""Unit tests for verifying an assigned sealed batch item in a transaction."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from types import SimpleNamespace
from typing import Any

import pytest

from trusted_router.sealed_assigned import assigned
from trusted_router.sealed_budget import Budget
from trusted_router.sealed_start import Hold

_PT = SimpleNamespace(STRING=object(), INT64=object(), TIMESTAMP=object())
_BUDGET = Budget("1" * 64, "2" * 64, "3" * 64, "batch_" + "4" * 32, 2, 9)
_HOLD = Hold(
    reservation="sbc-" + "6" * 32,
    authorization="example-auth",
    workspace="test-workspace",
    account="example-account",
    run_id="1" * 64,
    reference="5" * 64,
    fingerprint="7" * 64,
    commitment="8" * 64,
    model_id="example/model",
    provider="example-provider",
    maximum=9,
)
_UNTIL = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class _BudgetSub(Budget):
    pass


class _HoldSub(Hold):
    pass


class _IntSub(int):
    pass


class _ZeroOffsetWithDst(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1)

    def tzname(self, dt: datetime | None) -> str:
        return "BAD"


class Tx:
    def __init__(self, rows: list[Any]) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.rows = rows

    def execute_sql(
        self,
        sql: str,
        *,
        params: dict[str, Any],
        param_types: dict[str, Any],
    ) -> Any:
        self.calls.append((sql, params, param_types))
        return iter(self.rows)


def _check(tx: Any, **changes: Any) -> bool:
    terms: dict[str, Any] = dict(
        budget=_BUDGET,
        hold=_HOLD,
        index=1,
        generation=23,
        until=_UNTIL,
    )
    return assigned(tx, _PT, **(terms | changes))


def test_assigned_checks_exact_statement_and_bindings() -> None:
    tx = Tx([(True,)])
    result = _check(tx)
    assert result is True
    (sql, params, param_types), = tx.calls
    assert params == {
        "owner": _BUDGET.owner,
        "batch": _BUDGET.batch,
        "index": 1,
        "count": _BUDGET.count,
        "authority": _BUDGET.authority,
        "generation": 23,
        "reference": _HOLD.reference,
        "workspace": _HOLD.workspace,
        "account": _HOLD.account,
        "authorization": _HOLD.authorization,
        "reservation": _HOLD.reservation,
        "until": _UNTIL,
    }
    assert param_types == {
        "owner": _PT.STRING,
        "batch": _PT.STRING,
        "index": _PT.INT64,
        "count": _PT.INT64,
        "authority": _PT.STRING,
        "generation": _PT.INT64,
        "reference": _PT.STRING,
        "workspace": _PT.STRING,
        "account": _PT.STRING,
        "authorization": _PT.STRING,
        "reservation": _PT.STRING,
        "until": _PT.TIMESTAMP,
    }
    assert sql.startswith("SELECT TRUE\nFROM tr_sealed_position\nWHERE ")
    for clause in (
        "owner_lookup_hash = @owner",
        "batch_id = @batch",
        "item_index = @index",
        "item_count = @count",
        "ledger_authority = @authority",
        "restricted = TRUE",
        "position_state = 'booked'",
        "claim_generation = @generation",
        "closed_generation IS NULL",
        "position_ref = @reference",
        "workspace_id = @workspace",
        "key_hash = @account",
        "authorization_id = @authorization",
        "reservation_id = @reservation",
        "allow_from <= decision_at",
        "decision_at <= CURRENT_TIMESTAMP()",
        "CURRENT_TIMESTAMP() < @until",
        "@until <= request_until",
        "request_until <= allow_until",
        "allow_until < close_from",
        "close_from < assignment_until",
    ):
        assert clause in sql
    for value in (
        _BUDGET.owner,
        _BUDGET.batch,
        _BUDGET.authority,
        _HOLD.reference,
        _HOLD.workspace,
        _HOLD.account,
        _HOLD.authorization,
        _HOLD.reservation,
    ):
        assert value not in sql


def test_list_row_is_accepted() -> None:
    assert _check(Tx([[True]])) is True


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [(False,)],
        [(True,), (True,)],
        [(True,), (False,)],
        [()],
        [(True, True)],
        [(True, None)],
        [True],
        [{"ok": True}],
        [(1,)],
        [(0,)],
        [(None,)],
        [("true",)],
    ],
)
def test_malformed_or_ambiguous_result_is_rejected(rows: list[Any]) -> None:
    assert _check(Tx(rows)) is False


@pytest.mark.parametrize(
    "changes",
    [
        {"budget": None},
        {"budget": _BudgetSub(**asdict(_BUDGET))},
        {"budget": replace(_BUDGET, count=0)},
        {"budget": replace(_BUDGET, count=True)},
        {"budget": replace(_BUDGET, count=61)},
        {"budget": replace(_BUDGET, per_item_maximum=0)},
        {"budget": replace(_BUDGET, per_item_maximum=True)},
        {"budget": replace(_BUDGET, per_item_maximum=(1 << 53) + 1)},
        {
            "budget": replace(_BUDGET, per_item_maximum=(1 << 52) + 1),
            "hold": replace(_HOLD, maximum=(1 << 52) + 1),
        },
        {"budget": replace(_BUDGET, authority="1")},
        {"budget": replace(_BUDGET, authority="0" * 64)},
        {"budget": replace(_BUDGET, owner="0" * 64)},
        {
            "budget": replace(_BUDGET, run_id="0" * 64),
            "hold": replace(_HOLD, run_id="0" * 64),
        },
        {"budget": replace(_BUDGET, batch="bad")},
        {"hold": None},
        {"hold": _HoldSub(**asdict(_HOLD))},
        {"hold": replace(_HOLD, reference="0" * 64)},
        {"hold": replace(_HOLD, reference="a" * 63)},
        {"hold": replace(_HOLD, reservation="other")},
        {"hold": replace(_HOLD, authorization="")},
        {"hold": replace(_HOLD, workspace="wrong owner")},
        {"hold": replace(_HOLD, account="")},
        {"hold": replace(_HOLD, run_id="9" * 64)},
        {"hold": replace(_HOLD, maximum=10)},
        {"hold": replace(_HOLD, maximum=True)},
        {"index": True},
        {"index": False},
        {"index": _IntSub(0)},
        {"index": -1},
        {"index": _BUDGET.count},
        {"generation": True},
        {"generation": False},
        {"generation": _IntSub(1)},
        {"generation": 0},
        {"generation": -1},
        {"generation": 1 << 63},
        {"until": None},
        {"until": "2026-01-02T03:04:05Z"},
        {"until": date(2026, 1, 2)},
        {"until": datetime(2026, 1, 2, 3, 4, 5)},
        {"until": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=1)))},
        {"until": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC, fold=1)},
        {"until": datetime(2026, 1, 2, 3, 4, 5, tzinfo=_ZeroOffsetWithDst())},
    ],
)
def test_invalid_inputs_do_not_query(changes: dict[str, Any]) -> None:
    tx = Tx([(True,)])
    assert _check(tx, **changes) is False
    assert not tx.calls


@pytest.mark.parametrize(
    "changes",
    [
        {"index": 0},
        {"budget": replace(_BUDGET, count=60), "index": 59},
        {
            "budget": replace(_BUDGET, per_item_maximum=1 << 52),
            "hold": replace(_HOLD, maximum=1 << 52),
        },
        {"generation": 1},
        {"generation": (1 << 63) - 1},
        {"until": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(0)))},
    ],
)
def test_inclusive_bounds_are_accepted(changes: dict[str, Any]) -> None:
    tx = Tx([(True,)])
    assert _check(tx, **changes) is True
    assert len(tx.calls) == 1


def test_database_errors_propagate() -> None:
    class FailingTx:
        def execute_sql(self, sql: str, *, params: Any, param_types: Any) -> Any:
            raise RuntimeError("db error")

    with pytest.raises(RuntimeError, match="db error"):
        _check(FailingTx())
