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
