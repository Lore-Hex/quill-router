"""``rebalance_credit_tx`` asked directly, inside one open transaction.

``rebalance_credit_for_estimate`` wraps it in a transaction of its own and
repeats its two entry checks, so those checks, the whole of each answer and
the single read of the shard rows are only seen by a caller that hands it a
transaction. The guarded debit is such a caller. The wrapper's own entry
checks are here too: they answer before any transaction is opened.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.fakes.spanner import make_fake_store
from trusted_router import storage_gcp_credit_rebalance as rebalance_mod
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, MAX_CREDIT_SHARDS
from trusted_router.storage_gcp_credit_rebalance import (
    RebalanceOutcome,
    rebalance_credit_for_estimate,
    rebalance_credit_tx,
)
from trusted_router.storage_models import CreditAccount

_SHARD_READ = (
    "SELECT shard, total_credits, total_usage, reserved "
    "FROM tr_credit_balance WHERE workspace_id=@pk "
    "AND shard>=0 AND shard<@shard_count ORDER BY shard"
)


class _SinglePassReads:
    """A transaction whose reads can be walked once, like the client library's.

    The in-process fake answers ``execute_sql`` with a list. A result stream
    from the client library is spent after one pass, so code that walks a
    result twice sees nothing the second time.
    """

    def __init__(self, transaction: Any) -> None:
        self._transaction = transaction
        self.reads: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def execute_sql(self, sql: str, *, params: dict[str, Any], param_types: dict[str, Any]) -> Any:
        self.reads.append((sql, dict(params), dict(param_types)))
        return iter(self._transaction.execute_sql(sql, params=params, param_types=param_types))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._transaction, name)


class _Untouchable:
    """Stands in for a transaction or a database that must not be used at all."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"it was used: {name}")


def _seed(workspace_id: str, shards: list[tuple[int, int, int]]) -> tuple[Any, Any]:
    """One row per shard: (total_credits, total_usage, reserved)."""
    store, database = make_fake_store()
    store._write_entity(
        "credit",
        workspace_id,
        CreditAccount(workspace_id=workspace_id, shard_count=len(shards)),
    )
    table = database.typed.setdefault(CREDIT_BALANCE_TABLE, {})
    for shard, (total_credits, total_usage, reserved) in enumerate(shards):
        table[(workspace_id, shard)] = {
            "workspace_id": workspace_id,
            "shard": shard,
            "total_credits": total_credits,
            "total_usage": total_usage,
            "reserved": reserved,
            "source_updated_at": None,
            "updated_at": None,
        }
    return store, database


def _balances(database: Any, workspace_id: str, count: int) -> list[tuple[int, int, int]]:
    rows = database.typed[CREDIT_BALANCE_TABLE]
    return [
        (
            rows[(workspace_id, shard)]["total_credits"],
            rows[(workspace_id, shard)]["total_usage"],
            rows[(workspace_id, shard)]["reserved"],
        )
        for shard in range(count)
    ]


def _rebalance(
    store: Any,
    workspace_id: str,
    *,
    shard_count: int,
    target_shard: int,
    estimate: int,
) -> tuple[dict[str, int | str], list[tuple[str, dict[str, Any], dict[str, Any]]]]:
    reads: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def txn(transaction: Any) -> dict[str, int | str]:
        single_pass = _SinglePassReads(transaction)
        reads.clear()
        result = rebalance_credit_tx(
            single_pass,
            store._param_types,
            workspace_id=workspace_id,
            shard_count=shard_count,
            target_shard=target_shard,
            estimate=estimate,
        )
        reads.extend(single_pass.reads)
        return result

    return store._run_in_transaction(txn), reads


@pytest.mark.parametrize(
    ("shards", "target_shard", "estimate", "moved", "after"),
    [
        # The target is short by 70; the one donor gives it.
        ([(10, 0, 0), (90, 0, 0)], 0, 80, 70, [(80, 0, 0), (20, 0, 0)]),
        # The last shard is a valid target.
        ([(90, 0, 0), (10, 0, 0)], 1, 80, 70, [(20, 0, 0), (80, 0, 0)]),
        # An estimate of one is read like any other.
        ([(0, 0, 0), (5, 0, 0)], 0, 1, 1, [(1, 0, 0), (4, 0, 0)]),
        # Largest donor first, and only the shortfall: 50 from shard two, then
        # 20 of shard one's 30. Shard three is not touched.
        (
            [(0, 0, 0), (30, 0, 0), (50, 0, 0), (10, 0, 0)],
            0,
            70,
            70,
            [(70, 0, 0), (10, 0, 0), (0, 0, 0), (10, 0, 0)],
        ),
        # Usage and reservations are not headroom: shard one can give 40 of
        # its 100, shard two gives the other 20.
        (
            [(10, 0, 0), (100, 35, 25), (30, 0, 0)],
            0,
            70,
            60,
            [(70, 0, 0), (60, 35, 25), (10, 0, 0)],
        ),
        # An overdrawn target (10 of credits against 20 of usage): the move
        # covers its debt of 10 as well as the estimate.
        ([(10, 20, 0), (110, 0, 0)], 0, 80, 90, [(100, 20, 0), (20, 0, 0)]),
    ],
)
def test_moves_the_shortfall_to_the_target_after_one_read(
    shards: list[tuple[int, int, int]],
    target_shard: int,
    estimate: int,
    moved: int,
    after: list[tuple[int, int, int]],
) -> None:
    workspace_id = "ws-rebalance-tx-moved"
    store, database = _seed(workspace_id, shards)

    result, reads = _rebalance(
        store,
        workspace_id,
        shard_count=len(shards),
        target_shard=target_shard,
        estimate=estimate,
    )

    assert result == {
        "outcome": RebalanceOutcome.MOVED,
        "mode": "topped_up",
        "moved_micro": moved,
        "target_shard": target_shard,
    }
    assert _balances(database, workspace_id, len(shards)) == after
    # One read of every configured shard, each parameter with its type.
    assert reads == [
        (
            _SHARD_READ,
            {"pk": workspace_id, "shard_count": len(shards)},
            {"pk": store._param_types.STRING, "shard_count": store._param_types.INT64},
        )
    ]


def test_answers_not_needed_when_the_target_already_covers_the_estimate() -> None:
    workspace_id = "ws-rebalance-tx-not-needed"
    shards = [(80, 0, 0), (20, 0, 0)]
    store, database = _seed(workspace_id, shards)

    result, reads = _rebalance(store, workspace_id, shard_count=2, target_shard=0, estimate=80)

    assert result == {
        "outcome": RebalanceOutcome.NOT_NEEDED,
        "moved_micro": 0,
        "target_shard": 0,
    }
    assert _balances(database, workspace_id, 2) == shards
    assert len(reads) == 1


def test_answers_insufficient_with_what_the_read_saw() -> None:
    """The signed sum decides: an overdrawn shard counts against the others."""
    workspace_id = "ws-rebalance-tx-insufficient"
    # Headroom 10, -40 and 100: 70 in all, 100 at most on one shard.
    shards = [(10, 0, 0), (60, 100, 0), (130, 10, 20)]
    store, database = _seed(workspace_id, shards)

    result, reads = _rebalance(store, workspace_id, shard_count=3, target_shard=0, estimate=71)

    assert result == {
        "outcome": RebalanceOutcome.INSUFFICIENT,
        "moved_micro": 0,
        "target_shard": 0,
        "rows": 3,
        "available_micro": 70,
        "most_micro": 100,
    }
    assert _balances(database, workspace_id, 3) == shards
    assert len(reads) == 1

    # One microdollar less is affordable, and is moved.
    result, _ = _rebalance(store, workspace_id, shard_count=3, target_shard=0, estimate=70)
    assert result["outcome"] == RebalanceOutcome.MOVED
    assert result["moved_micro"] == 60
    assert _balances(database, workspace_id, 3) == [(70, 0, 0), (60, 100, 0), (70, 10, 20)]


@pytest.mark.parametrize("missing", [0, 1, 2])
def test_answers_incomplete_when_a_shard_row_is_missing(missing: int) -> None:
    workspace_id = "ws-rebalance-tx-incomplete"
    shards = [(10, 0, 0), (90, 0, 0), (50, 0, 0)]
    store, database = _seed(workspace_id, shards)
    rows = database.typed[CREDIT_BALANCE_TABLE]
    del rows[(workspace_id, missing)]
    before = {key: dict(row) for key, row in rows.items()}

    result, reads = _rebalance(store, workspace_id, shard_count=3, target_shard=1, estimate=80)

    assert result == {
        "outcome": RebalanceOutcome.INCOMPLETE,
        "moved_micro": 0,
        "target_shard": 1,
    }
    assert rows == before
    assert len(reads) == 1


@pytest.mark.parametrize("target_shard", [-2, -1, 2, 3])
def test_refuses_a_target_outside_the_account_before_reading(target_shard: int) -> None:
    with pytest.raises(ValueError, match="^rebalance target shard is outside configured range$"):
        rebalance_credit_tx(
            _Untouchable(),
            None,
            workspace_id="ws-rebalance-tx-target",
            shard_count=2,
            target_shard=target_shard,
            estimate=80,
        )


_BAD_SHARD_COUNTS = [
    (0, "credit shard_count must be a positive integer"),
    (-1, "credit shard_count must be a positive integer"),
    (True, "credit shard_count must be a positive integer"),
    (MAX_CREDIT_SHARDS + 1, f"credit shard_count must not exceed {MAX_CREDIT_SHARDS}"),
]


@pytest.mark.parametrize(("shard_count", "message"), _BAD_SHARD_COUNTS)
def test_refuses_a_shard_count_no_account_can_have_before_reading(
    shard_count: int,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=f"^{message}$"):
        rebalance_credit_tx(
            _Untouchable(),
            None,
            workspace_id="ws-rebalance-tx-count",
            shard_count=shard_count,
            target_shard=0,
            estimate=80,
        )


@pytest.mark.parametrize(("shard_count", "message"), _BAD_SHARD_COUNTS)
def test_wrapper_refuses_a_shard_count_no_account_can_have_before_any_transaction(
    shard_count: int,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=f"^{message}$"):
        rebalance_credit_for_estimate(
            _Untouchable(),
            None,
            workspace_id="ws-rebalance-wrapper-count",
            shard_count=shard_count,
            target_shard=0,
            estimate=80,
        )


@pytest.mark.parametrize("estimate", [0, -1, -80])
def test_answers_not_needed_for_a_non_positive_estimate_without_reading(estimate: int) -> None:
    result = rebalance_credit_tx(
        _Untouchable(),
        None,
        workspace_id="ws-rebalance-tx-estimate",
        shard_count=2,
        target_shard=1,
        estimate=estimate,
    )

    assert result == {
        "outcome": RebalanceOutcome.NOT_NEEDED,
        "moved_micro": 0,
        "target_shard": 1,
    }


@pytest.mark.parametrize("target_shard", [-2, -1, 2, 3])
def test_wrapper_refuses_a_target_outside_the_account_before_any_transaction(
    target_shard: int,
) -> None:
    with pytest.raises(ValueError, match="^rebalance target shard is outside configured range$"):
        rebalance_credit_for_estimate(
            _Untouchable(),
            None,
            workspace_id="ws-rebalance-wrapper-target",
            shard_count=2,
            target_shard=target_shard,
            estimate=80,
        )


@pytest.mark.parametrize("estimate", [0, -1, -80])
def test_wrapper_answers_not_needed_for_a_non_positive_estimate_before_any_transaction(
    estimate: int,
) -> None:
    result = rebalance_credit_for_estimate(
        _Untouchable(),
        None,
        workspace_id="ws-rebalance-wrapper-estimate",
        shard_count=2,
        target_shard=1,
        estimate=estimate,
    )

    assert result == {
        "outcome": RebalanceOutcome.NOT_NEEDED,
        "moved_micro": 0,
        "target_shard": 1,
    }


def test_wrapper_runs_the_same_body_in_one_transaction_of_its_own() -> None:
    workspace_id = "ws-rebalance-wrapper-moved"
    store, database = _seed(workspace_id, [(0, 0, 0), (5, 0, 0)])
    tags_before = len(database.transaction_tags)

    # An estimate of one and the last shard as the target are both let through.
    result = rebalance_credit_for_estimate(
        store._database,
        store._param_types,
        workspace_id=workspace_id,
        shard_count=2,
        target_shard=1,
        estimate=1,
    )
    assert result == {
        "outcome": RebalanceOutcome.NOT_NEEDED,
        "moved_micro": 0,
        "target_shard": 1,
    }
    result = rebalance_credit_for_estimate(
        store._database,
        store._param_types,
        workspace_id=workspace_id,
        shard_count=2,
        target_shard=0,
        estimate=1,
    )

    assert result == {
        "outcome": RebalanceOutcome.MOVED,
        "mode": "topped_up",
        "moved_micro": 1,
        "target_shard": 0,
    }
    assert _balances(database, workspace_id, 2) == [(1, 0, 0), (4, 0, 0)]
    assert database.transaction_tags[tags_before:] == [
        "auto:rebalance_credit_for_estimate.txn",
        "auto:rebalance_credit_for_estimate.txn",
    ]


def test_a_transfer_that_changes_no_row_takes_the_whole_plan_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read saw enough headroom, so a transfer that then fails is not a short balance."""
    workspace_id = "ws-rebalance-tx-transfer-fails"
    shards = [(0, 0, 0), (30, 0, 0), (50, 0, 0)]
    store, database = _seed(workspace_id, shards)
    real_transfer = rebalance_mod.transfer_credit_budget
    transfers: list[int] = []

    def second_transfer_fails(*args: Any, **kwargs: Any) -> bool:
        transfers.append(kwargs["donor_shard"])
        if len(transfers) == 2:
            return False
        return real_transfer(*args, **kwargs)

    monkeypatch.setattr(rebalance_mod, "transfer_credit_budget", second_transfer_fails)

    with pytest.raises(
        RuntimeError, match="^credit shard changed or disappeared during rebalance$"
    ):
        _rebalance(store, workspace_id, shard_count=3, target_shard=0, estimate=70)

    # Shard two gave its 50 inside the transaction before shard one's transfer
    # failed; the error took that back.
    assert transfers == [2, 1]
    assert _balances(database, workspace_id, 3) == shards
