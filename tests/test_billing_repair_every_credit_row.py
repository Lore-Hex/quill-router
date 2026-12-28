"""The two shard-zero repairs write shard 0 of `tr_credit_balance` with a debt
mark taken from it alone. The configured shard count can say one shard where the
table has more, and then another row would keep its own mark and its own share
of the workspace's sum (section 4.7 of the fast-admission design). Both repairs
therefore look at the table itself, in the plan and again in the write.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest

from tests.fakes.spanner import make_fake_store
from tests.fakes.spanner_order import record_statements
from trusted_router.storage import CreditAccount, Workspace
from trusted_router.storage_gcp_counter_reconcile import repair_typed_reserved, repair_typed_usage
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE

WS = "ws_rows"
REPAIRS = [pytest.param(repair_typed_reserved, id="reserved"), pytest.param(repair_typed_usage, id="usage")]
Repair = Callable[..., Any]


def _row(shard: int, *, credits: int = 0, reserved: int = 0, in_debt: bool = False) -> dict[str, Any]:
    return {"workspace_id": WS, "shard": shard, "total_credits": credits, "total_usage": 0, "reserved": reserved,
            "in_debt": in_debt}


def _store() -> tuple[Any, Any, dict[Any, dict[str, Any]]]:
    """A paused workspace of one configured shard. Shard 0 alone is in credit, and
    both repairs have something to do: its hold is gone, and a settle was not
    booked."""
    store, db = make_fake_store()
    store._write_entity("workspace", WS, Workspace(id=WS, name="t", owner_user_id="u", billing_paused=True))
    store._write_entity("credit", WS, CreditAccount(workspace_id=WS))
    rows = db.typed.setdefault(CREDIT_BALANCE_TABLE, {})
    rows[(WS, 0)] = _row(0, credits=1_000_000, reserved=700_000)
    db.reservations["r1"] = {"reservation_id": "r1", "workspace_id": WS, "ws_shard": 0, "settled": True,
                             "settled_usage_type": "Credits", "actual_micro": 250_000, "credit_reserved_micro": 0}
    return store, db, rows


@pytest.mark.parametrize("repair", REPAIRS)
@pytest.mark.parametrize("other", [1, 3])
@pytest.mark.parametrize("credits", [-5_000_000, 0, 5_000_000])
@pytest.mark.parametrize("marks", [(False, False), (True, False), (False, True), (True, True)])
def test_a_repair_refuses_a_workspace_with_another_credit_row(
    repair: Repair, other: int, credits: int, marks: tuple[bool, bool]
) -> None:
    """Whatever the other row holds and whatever either is marked."""
    store, _db, rows = _store()
    rows[(WS, 0)]["in_debt"] = marks[0]
    rows[(WS, other)] = _row(other, credits=credits, in_debt=marks[1])
    before = copy.deepcopy(rows)
    for apply in (False, True):
        result = repair(store, WS, apply=apply)
        assert not result.ready and not result.applied
        assert [reason for reason in result.reasons if "credit rows beside shard 0" in reason], result.reasons
        assert rows == before


@pytest.mark.parametrize("repair", REPAIRS)
def test_a_repair_aborts_when_another_credit_row_comes_before_its_write(
    repair: Repair, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write's own transaction reads the rows, so one that comes later still
    makes it start again."""
    store, _db, rows = _store()
    run, before = store._run_in_transaction, copy.deepcopy(rows[(WS, 0)])

    def row_then_run(fn: Any) -> Any:
        rows[(WS, 1)] = _row(1, credits=-5_000_000, in_debt=True)
        monkeypatch.setattr(store._database, "snapshot", _no_snapshot)
        return run(fn)

    monkeypatch.setattr(store, "_run_in_transaction", row_then_run)
    result = repair(store, WS, apply=True)
    assert not result.ready and not result.applied
    assert [reason for reason in result.reasons if "aborted" in reason and "another credit row" in reason], result.reasons
    assert rows[(WS, 0)] == before


@pytest.mark.parametrize("repair", REPAIRS)
def test_the_transaction_that_writes_the_mark_has_read_every_credit_row(
    repair: Repair, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row that another reader saw is not held until the write."""
    store, _db, _rows = _store()
    calls = record_statements(monkeypatch)
    assert repair(store, WS, apply=True).applied
    [wrote] = [at for at, (_, said) in enumerate(calls) if said == f"mutation:insert_or_update {CREDIT_BALANCE_TABLE}"]
    read = [said for by, said in calls[:wrote] if by is calls[wrote][0] and f" from {CREDIT_BALANCE_TABLE} " in said]
    assert [said for said in read if "shard=0" not in said.replace(" ", "")], read


@pytest.mark.parametrize("repair", REPAIRS)
def test_a_repair_refuses_a_workspace_of_two_configured_shards_with_shard_0_alone(repair: Repair) -> None:
    store, _db, rows = _store()
    store._write_entity("credit", WS, CreditAccount(workspace_id=WS, shard_count=2))
    before = copy.deepcopy(rows)
    result = repair(store, WS, apply=True)
    assert not result.ready and not result.applied and rows == before
    assert [reason for reason in result.reasons if reason.startswith("credit ledger is sharded")] == result.reasons != []


@pytest.mark.parametrize("repair", REPAIRS)
def test_a_repair_aborts_when_a_second_shard_is_configured_before_its_write(
    repair: Repair, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _db, rows = _store()
    before = copy.deepcopy(rows)
    _before_the_write(store, monkeypatch, lambda: store._write_entity(
        "credit", WS, CreditAccount(workspace_id=WS, shard_count=2)))
    result = repair(store, WS, apply=True)
    assert not result.ready and not result.applied and rows == before
    assert [reason for reason in result.reasons if reason.startswith("aborted: ")] == result.reasons != []


def _before_the_write(store: Any, monkeypatch: pytest.MonkeyPatch, change: Callable[[], Any]) -> None:
    """Makes `change` once the plan has been read and before the write's transaction begins."""
    run = store._run_in_transaction

    def change_then_run(fn: Any) -> Any:
        monkeypatch.setattr(store, "_run_in_transaction", run)
        change()
        return run(fn)

    monkeypatch.setattr(store, "_run_in_transaction", change_then_run)


@pytest.mark.parametrize(("credits", "in_debt"), [(400_000, False), (399_999, True)])
def test_the_reserved_repair_marks_with_the_holds_that_are_open(credits: int, in_debt: bool) -> None:
    store, db, rows = _store()
    rows[(WS, 0)].update(total_credits=credits, in_debt=not in_debt)
    db.reservations["r2"] = {"reservation_id": "r2", "workspace_id": WS, "ws_shard": 0, "settled": False,
                             "settled_usage_type": None, "actual_micro": None, "credit_reserved_micro": 400_000}
    result = repair_typed_reserved(store, WS, apply=True)
    assert result.applied, result.reasons
    assert (rows[(WS, 0)]["reserved"], rows[(WS, 0)]["in_debt"]) == (400_000, in_debt)


@pytest.mark.parametrize(("planned", "written", "in_debt"), [(1, 0, False), (0, 1, True)])
def test_the_reserved_repair_marks_with_the_holds_at_the_write(
    planned: int, written: int, in_debt: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hold let go after the plan, and one that came."""
    store, db, rows = _store()
    rows[(WS, 0)].update(total_credits=0, in_debt=not in_debt)
    hold = db.reservations["r2"] = {
        "reservation_id": "r2", "workspace_id": WS, "ws_shard": 0, "settled": False,
        "settled_usage_type": None, "actual_micro": None, "credit_reserved_micro": planned}
    _before_the_write(store, monkeypatch, lambda: hold.update(credit_reserved_micro=written))
    result = repair_typed_reserved(store, WS, apply=True)
    assert result.applied, result.reasons
    assert (rows[(WS, 0)]["reserved"], rows[(WS, 0)]["in_debt"]) == (written, in_debt)


@pytest.mark.parametrize(("repair", "column", "planned", "written", "in_debt"), [
    # A payment, and one taken back.
    pytest.param(repair_typed_reserved, "total_credits", -1, 0, False, id="reserved, paid"),
    pytest.param(repair_typed_reserved, "total_credits", 0, -1, True, id="reserved, taken back"),
    pytest.param(repair_typed_usage, "total_credits", 949_999, 950_000, False, id="usage, paid"),
    pytest.param(repair_typed_usage, "total_credits", 950_000, 949_999, True, id="usage, taken back"),
    # And the column of each that the repair does not write.
    pytest.param(repair_typed_reserved, "total_usage", 1_000_000, 1_000_001, True, id="reserved, used"),
    pytest.param(repair_typed_usage, "reserved", 750_001, 750_000, False, id="usage, let go"),
])
def test_a_repair_marks_what_the_row_has_at_the_write_and_not_in_the_plan(
    repair: Repair, column: str, planned: int, written: int, in_debt: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _db, rows = _store()
    rows[(WS, 0)].update({column: planned, "in_debt": not in_debt})
    _before_the_write(store, monkeypatch, lambda: rows[(WS, 0)].update({column: written}))
    result = repair(store, WS, apply=True)
    assert result.applied, result.reasons
    assert (rows[(WS, 0)][column], rows[(WS, 0)]["in_debt"]) == (written, in_debt)


def _no_snapshot(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("the write reads by a snapshot, which holds nothing")


@pytest.mark.parametrize(("repair", "credits", "usage", "after", "in_debt"), [
    pytest.param(repair_typed_reserved, 0, 0, (0, 0), False, id="reserved, nothing left"),
    pytest.param(repair_typed_reserved, 99, 100, (0, 100), True, id="reserved, one short"),
    pytest.param(repair_typed_usage, 950_000, 0, (700_000, 250_000), False, id="usage, nothing left"),
    pytest.param(repair_typed_usage, 949_999, 0, (700_000, 250_000), True, id="usage, one short"),
])
@pytest.mark.parametrize("marked", [False, True])
def test_a_repair_of_shard_0_alone_marks_what_the_row_then_has(
    repair: Repair, credits: int, usage: int, after: tuple[int, int], in_debt: bool, marked: bool
) -> None:
    store, _db, rows = _store()
    rows[(WS, 0)].update(total_credits=credits, total_usage=usage, in_debt=marked)
    result = repair(store, WS, apply=True)
    assert result.ready and result.applied, result.reasons
    row = rows[(WS, 0)]
    assert ((row["reserved"], row["total_usage"]), row["in_debt"]) == (after, in_debt)


@pytest.mark.parametrize("repair", REPAIRS)
def test_a_repair_without_a_credit_row_says_that_alone(repair: Repair) -> None:
    store, _db, rows = _store()
    del rows[(WS, 0)]
    result = repair(store, WS)
    assert not result.ready
    assert [reason for reason in result.reasons if "credit row" in reason] == ["no typed credit row"]
