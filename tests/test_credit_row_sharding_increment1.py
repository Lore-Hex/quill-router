from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.fakes.spanner import make_fake_store
from trusted_router.storage_gcp_authorize import (
    AuthorizeOutcome,
    SettleOutcome,
    authorize_atomic,
    settle_atomic,
)
from trusted_router.storage_gcp_counter_dml import transfer_credit_budget
from trusted_router.storage_gcp_counter_reconcile import audit_typed_invariants
from trusted_router.storage_gcp_counters import (
    CREDIT_BALANCE_TABLE,
    credit_shard_count,
    distribute_credit_amount,
)
from trusted_router.storage_gcp_credit_shard_admin import reshard_credit_account
from trusted_router.storage_models import CreditAccount, CreditProvenance, Workspace
from trusted_router.typed_balance import live_credit_summary


def _credit_row(
    workspace_id: str,
    shard: int,
    *,
    total_credits: int,
    total_usage: int = 0,
    reserved: int = 0,
) -> dict[str, object]:
    return {
        "workspace_id": workspace_id,
        "shard": shard,
        "total_credits": total_credits,
        "total_usage": total_usage,
        "reserved": reserved,
        "source_updated_at": None,
        "updated_at": None,
    }


def _seed_sharded_credit(
    store: object,
    database: object,
    workspace_id: str,
    totals: list[int],
) -> None:
    account = CreditAccount(workspace_id=workspace_id, shard_count=len(totals))
    store._write_entity("credit", workspace_id, account)  # type: ignore[attr-defined]
    table = database.typed.setdefault(CREDIT_BALANCE_TABLE, {})  # type: ignore[attr-defined]
    for shard, total in enumerate(totals):
        table[(workspace_id, shard)] = _credit_row(
            workspace_id, shard, total_credits=total
        )


def _auth_body(authorization_id: str, reservation_id: str) -> str:
    return json.dumps(
        {"id": authorization_id, "credit_reservation_id": reservation_id, "model": "m"}
    )


def test_credit_shard_schema_is_additive_and_rolling_compatible() -> None:
    migration = (
        Path(__file__).parents[1] / "scripts/deploy/migrate_typed_counters.sh"
    ).read_text()

    assert "credit_shard INT64 NOT NULL DEFAULT (0)" in migration
    assert 'ensure_column tr_reservation credit_shard "INT64 DEFAULT (0)"' in migration


def test_legacy_credit_account_defaults_to_exactly_one_shard() -> None:
    account = CreditAccount(workspace_id="ws")

    assert account.shard_count == 1
    assert credit_shard_count(account) == 1
    assert credit_shard_count({"workspace_id": "legacy"}) == 1
    assert distribute_credit_amount(17, 1) == (17,)


@pytest.mark.parametrize("invalid", [0, -1, True])
def test_invalid_credit_shard_count_fails_closed(invalid: object) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        credit_shard_count({"shard_count": invalid})


def test_credit_grant_distribution_puts_remainder_on_shard_zero() -> None:
    assert distribute_credit_amount(10, 3) == (4, 3, 3)
    assert distribute_credit_amount(-10, 3) == (-4, -3, -3)


def test_authorize_records_credit_shard_and_settle_releases_that_shard() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-shard-plumbing"
    _seed_sharded_credit(store, database, workspace_id, [2_000_000, 2_000_000, 2_000_000])
    _raw, key = store.api_keys.create(
        workspace_id=workspace_id,
        name="key",
        creator_user_id=None,
        limit_microdollars=6_000_000,
    )

    result = authorize_atomic(
        store._database,
        store._param_types,
        workspace_id=workspace_id,
        key_hash=key.hash,
        estimate=500_000,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        idempotency_scope="scope-shard-2",
        idempotency_fingerprint="fingerprint",
        expires_at="2026-12-01T00:00:00Z",
        build_auth_body=_auth_body,
        credit_shard=2,
    )

    assert result["outcome"] == AuthorizeOutcome.ACCEPTED
    reservation = database.reservations[result["reservation_id"]]
    assert reservation["credit_shard"] == 2
    assert reservation["ws_shard"] == 2
    assert database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 2)]["reserved"] == 500_000
    assert database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 0)]["reserved"] == 0

    settled = settle_atomic(
        store._database,
        store._param_types,
        reservation_id=result["reservation_id"],
        actual_micro=450_000,
        settled_usage_type="Credits",
        success=True,
    )

    assert settled["outcome"] == SettleOutcome.SETTLED
    assert database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 2)]["reserved"] == 0
    assert database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 2)]["total_usage"] == 450_000
    assert database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 0)]["total_usage"] == 0


def test_idempotent_replay_keeps_original_credit_shard() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-shard-replay"
    _seed_sharded_credit(store, database, workspace_id, [1_000_000, 1_000_000, 1_000_000])
    _raw, key = store.api_keys.create(
        workspace_id=workspace_id,
        name="key",
        creator_user_id=None,
        limit_microdollars=3_000_000,
    )
    common = {
        "database": store._database,
        "param_types": store._param_types,
        "workspace_id": workspace_id,
        "key_hash": key.hash,
        "estimate": 250_000,
        "has_credit_candidate": True,
        "reservation_usage_type": "Credits",
        "idempotency_scope": "same-scope",
        "idempotency_fingerprint": "same-fingerprint",
        "expires_at": "2026-12-01T00:00:00Z",
        "build_auth_body": _auth_body,
    }

    first = authorize_atomic(**common, credit_shard=2)
    replay = authorize_atomic(**common, credit_shard=0)

    assert first["outcome"] == AuthorizeOutcome.ACCEPTED
    assert replay["outcome"] == AuthorizeOutcome.REPLAY
    assert replay["reservation_id"] == first["reservation_id"]
    assert database.reservations[first["reservation_id"]]["credit_shard"] == 2
    assert database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 2)]["reserved"] == 250_000
    assert database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 0)]["reserved"] == 0


def test_pre_migration_reservation_falls_back_to_ws_shard() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-old-reservation"
    _seed_sharded_credit(store, database, workspace_id, [1_000_000])
    database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 0)]["reserved"] = 200_000
    database.reservations["old-r"] = {
        "reservation_id": "old-r",
        "workspace_id": workspace_id,
        "key_hash": None,
        "ws_shard": 0,
        "credit_shard": None,
        "key_shard": 0,
        "credit_reserved_micro": 200_000,
        "key_reserved_micro": 0,
        "hold_usage_type": "Credits",
        "settled_usage_type": None,
        "actual_micro": None,
        "authorization_id": "old-a",
        "settled": False,
        "expires_at": "2026-12-01T00:00:00Z",
    }

    result = settle_atomic(
        store._database,
        store._param_types,
        reservation_id="old-r",
        actual_micro=150_000,
        settled_usage_type="Credits",
        success=True,
    )

    assert result["outcome"] == SettleOutcome.SETTLED
    row = database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 0)]
    assert row["reserved"] == 0
    assert row["total_usage"] == 150_000


def test_typed_direct_grant_distributes_delta_and_is_idempotent() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-grant-shards"
    _seed_sharded_credit(store, database, workspace_id, [40, 30, 30])

    assert store.credit_workspace_typed_direct(
        workspace_id, 10, "evt-sharded", provenance=CreditProvenance.system_grant()
    ) is True
    assert store.credit_workspace_typed_direct(
        workspace_id, 10, "evt-sharded", provenance=CreditProvenance.system_grant()
    ) is False

    rows = database.typed[CREDIT_BALANCE_TABLE]
    assert [rows[(workspace_id, shard)]["total_credits"] for shard in range(3)] == [44, 33, 33]
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    assert summary["total_credits"] == 110
    assert store.get_credit_account(workspace_id).shard_count == 3


def test_typed_direct_grant_rolls_back_when_active_shard_is_missing() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-grant-missing-shard"
    _seed_sharded_credit(store, database, workspace_id, [50, 50])
    del database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 1)]

    with pytest.raises(RuntimeError, match="missing authoritative tr_credit_balance shard 1"):
        store.credit_workspace_typed_direct(
            workspace_id, 10, "evt-missing", provenance=CreditProvenance.system_grant()
        )

    assert database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 0)]["total_credits"] == 50
    assert store.get_credit_account(workspace_id).shard_count == 2
    assert ("stripe_event", "evt-missing") not in database.rows


@pytest.mark.parametrize(
    ("totals", "remaining"), [([10, 90], [0, 20]), ([40, 60], [0, 20])],
)
def test_guarded_debit_rebalances_to_shard_zero_once_before_retry(
    totals: list[int], remaining: list[int],
) -> None:
    store, database = make_fake_store()
    workspace_id = "ws-debit-rebalance"
    _seed_sharded_credit(store, database, workspace_id, totals)

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            80,
            "evt-debit-rebalance",
            kind="verification_fee",
        )
        == "accepted"
    )

    rows = database.typed[CREDIT_BALANCE_TABLE]
    assert [rows[(workspace_id, shard)]["total_credits"] for shard in range(2)] == remaining
    assert store.debit_workspace_guarded(
        workspace_id, 80, "evt-debit-rebalance", kind="verification_fee",
    ) == "duplicate"
    assert [rows[(workspace_id, shard)]["total_credits"] for shard in range(2)] == remaining
    assert len(store.list_credit_movements(workspace_id)) == 1
    movement = store.list_credit_movements(workspace_id)[0]
    assert movement.amount_microdollars == -80


def _guarded_debit_marker(database: object, event_id: str) -> dict[str, object] | None:
    row = database.rows.get(("stripe_event", event_id))  # type: ignore[attr-defined]
    return None if row is None else json.loads(row.body)


def test_guarded_debit_does_not_remember_a_refusal_the_rebalance_overturns() -> None:
    """Shard zero is short but the account is not: the first answer is not final."""
    store, database = make_fake_store()
    workspace_id = "ws-debit-remember-rebalance"
    _seed_sharded_credit(store, database, workspace_id, [10, 90])

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            80,
            "auction_hold:remember-rebalance",
            kind="auction_hold",
            remember_refusal=True,
        )
        == "accepted"
    )

    rows = database.typed[CREDIT_BALANCE_TABLE]
    assert [rows[(workspace_id, shard)]["total_credits"] for shard in range(2)] == [0, 20]
    marker = _guarded_debit_marker(database, "auction_hold:remember-rebalance")
    assert marker is not None
    assert "outcome" not in marker
    assert [m.amount_microdollars for m in store.list_credit_movements(workspace_id)] == [-80]
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            80,
            "auction_hold:remember-rebalance",
            kind="auction_hold",
            remember_refusal=True,
        )
        == "duplicate"
    )


def test_guarded_debit_remembers_a_refusal_that_survives_the_rebalance() -> None:
    """Short on every shard together: the retried answer is final and is kept."""
    store, database = make_fake_store()
    workspace_id = "ws-debit-remember-short"
    _seed_sharded_credit(store, database, workspace_id, [10, 30])
    rows = database.typed[CREDIT_BALANCE_TABLE]

    def total() -> int:
        return sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(2))

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            80,
            "auction_hold:remember-short",
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )
    assert total() == 40
    marker = _guarded_debit_marker(database, "auction_hold:remember-short")
    assert marker is not None
    assert marker["outcome"] == "refused"
    assert marker["workspace_id"] == workspace_id
    assert store.list_credit_movements(workspace_id) == []

    # A top-up that would cover the amount changes nothing for this event id,
    # with or without the flag.
    rows[(workspace_id, 0)]["total_credits"] += 500
    for remember in (True, False):
        assert (
            store.debit_workspace_guarded(
                workspace_id,
                80,
                "auction_hold:remember-short",
                kind="auction_hold",
                remember_refusal=remember,
            )
            == "refused"
        )
    assert total() == 540
    assert store.list_credit_movements(workspace_id) == []


def test_guarded_debit_without_the_flag_forgets_a_sharded_refusal() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-debit-forget-short"
    _seed_sharded_credit(store, database, workspace_id, [10, 30])
    rows = database.typed[CREDIT_BALANCE_TABLE]

    assert (
        store.debit_workspace_guarded(
            workspace_id, 80, "evt-forget-short", kind="verification_fee"
        )
        == "insufficient"
    )
    assert _guarded_debit_marker(database, "evt-forget-short") is None

    rows[(workspace_id, 0)]["total_credits"] += 500
    assert (
        store.debit_workspace_guarded(
            workspace_id, 80, "evt-forget-short", kind="verification_fee"
        )
        == "accepted"
    )
    assert [m.amount_microdollars for m in store.list_credit_movements(workspace_id)] == [-80]


@pytest.mark.parametrize(
    ("competitor", "competitor_answer", "first_answer", "total_after", "debits_after"),
    [
        # Another caller remembers a refusal under the same id: it is final for
        # this caller too, although its own amount is now affordable.
        ("refusal", "refused", "refused", 100, []),
        # Another caller is accepted under the same id: this one is a duplicate.
        ("acceptance", "accepted", "duplicate", 50, [-50]),
        # A once-only credit used the id: again a duplicate, and no debit.
        ("credit", True, "duplicate", 110, []),
    ],
)
def test_guarded_debit_second_attempt_obeys_an_outcome_recorded_during_the_rebalance(
    monkeypatch: pytest.MonkeyPatch,
    competitor: str,
    competitor_answer: object,
    first_answer: str,
    total_after: int,
    debits_after: list[int],
) -> None:
    """The two attempts are separate transactions with a rebalance between them.

    Whatever another caller records under the same event id in that gap must
    decide the second attempt: it reads the marker again and may not treat a
    remembered refusal as a mere duplicate, nor debit after a completed use.
    """
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = f"ws-debit-gap-{competitor}"
    event_id = f"auction_hold:gap-{competitor}"
    _seed_sharded_credit(store, database, workspace_id, [10, 90])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    competitor_results: list[object] = []

    def run_competitor() -> object:
        if competitor == "refusal":
            return store.debit_workspace_guarded(
                workspace_id, 101, event_id, kind="auction_hold", remember_refusal=True
            )
        if competitor == "acceptance":
            return store.debit_workspace_guarded(
                workspace_id, 50, event_id, kind="auction_hold", remember_refusal=True
            )
        return store.credit_workspace_typed_direct(
            workspace_id, 10, event_id, provenance=CreditProvenance.system_grant()
        )

    def rebalance_then_competitor(*args: object, **kwargs: object) -> object:
        result = real_rebalance(*args, **kwargs)  # type: ignore[arg-type]
        if not competitor_results:
            # Mark first: the competitor's own rebalance comes back through here.
            competitor_results.append("running")
            competitor_results[0] = run_competitor()
        return result

    monkeypatch.setattr(
        rebalance_mod, "rebalance_credit_for_estimate", rebalance_then_competitor
    )

    answer = store.debit_workspace_guarded(
        workspace_id, 80, event_id, kind="auction_hold", remember_refusal=True
    )

    assert competitor_results == [competitor_answer]
    assert answer == first_answer
    assert sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(2)) == total_after
    assert [
        m.amount_microdollars
        for m in store.list_credit_movements(workspace_id)
        if m.amount_microdollars < 0
    ] == debits_after
    marker = _guarded_debit_marker(database, event_id)
    assert marker is not None
    assert marker.get("outcome") == ("refused" if competitor == "refusal" else None)
    # And it stays that way, with or without the flag.
    for remember in (True, False):
        assert (
            store.debit_workspace_guarded(
                workspace_id, 80, event_id, kind="auction_hold", remember_refusal=remember
            )
            == first_answer
        )
    assert sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(2)) == total_after


@pytest.mark.parametrize(
    ("totals", "left"),
    [
        # Shard one still holds 120 at the last attempt: 40 are left.
        ([10, 190], 40),
        # Shard one holds exactly the 80 asked for: a balance equal to the
        # amount covers it, and nothing is left.
        ([10, 150], 0),
    ],
)
def test_guarded_debit_remember_refusal_sequence1_competing_debit_drains_shard_zero(
    monkeypatch: pytest.MonkeyPatch,
    totals: list[int],
    left: int,
) -> None:
    """Sequence (1): a peer debit drains shard zero after rebalance while shard one can cover."""
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = f"ws-debit-seq1-{left}"
    _seed_sharded_credit(store, database, workspace_id, totals)
    rows = database.typed[CREDIT_BALANCE_TABLE]
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    second_rebalance_outcomes: list[str] = []
    competitor_answers: list[str] = []

    def interleaved_rebalance(*args: object, **kwargs: object) -> dict[str, int | str]:
        first_result = real_rebalance(*args, **kwargs)  # type: ignore[arg-type]
        if not competitor_answers:
            # Peer's rebalance moves 70 -> [80, 120] (or [80, 80]); our rebalance sees
            # shard zero at 80 and moves nothing; then the peer debits 80 -> [0, 120]
            # (or [0, 80]) before our last attempt.
            second_result = real_rebalance(*args, **kwargs)  # type: ignore[arg-type]
            second_rebalance_outcomes.append(str(second_result["outcome"]))
            competitor_answers.append("running")
            competitor_answers[0] = store.debit_workspace_guarded(
                workspace_id,
                80,
                "auction_hold:seq1-first",
                kind="auction_hold",
                remember_refusal=True,
            )
            return second_result
        return first_result

    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", interleaved_rebalance)

    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        "auction_hold:seq1-second",
        kind="auction_hold",
        remember_refusal=True,
    )

    assert second_rebalance_outcomes == [rebalance_mod.RebalanceOutcome.NOT_NEEDED]
    assert competitor_answers == ["accepted"]
    assert answer == "accepted"
    # The last attempt moved 80 from shard one to shard zero and took them.
    assert [rows[(workspace_id, shard)]["total_credits"] for shard in range(2)] == [0, left]
    movements = [
        (m.movement_id, m.amount_microdollars)
        for m in store.list_credit_movements(workspace_id)
        if m.movement_id == "auction_hold:seq1-second"
    ]
    assert movements == [("auction_hold:seq1-second", -80)]
    marker = _guarded_debit_marker(database, "auction_hold:seq1-second")
    assert marker is not None
    assert "outcome" not in marker


def test_guarded_debit_remember_refusal_sequence2_reservation_lands_on_shard_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sequence (2): a reservation trims shard zero by 1 after rebalance, leaving 79."""
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = "ws-debit-seq2"
    _seed_sharded_credit(store, database, workspace_id, [10, 90, 90])
    _raw, key = store.api_keys.create(
        workspace_id=workspace_id,
        name="seq2-key",
        creator_user_id=None,
        limit_microdollars=None,
    )
    rows = database.typed[CREDIT_BALANCE_TABLE]
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    reserved_outcomes: list[str] = []

    def rebalance_then_reserve(*args: object, **kwargs: object) -> dict[str, int | str]:
        result = real_rebalance(*args, **kwargs)  # type: ignore[arg-type]
        if not reserved_outcomes:
            auth = authorize_atomic(
                store._database,
                store._param_types,
                workspace_id=workspace_id,
                key_hash=key.hash,
                estimate=1,
                has_credit_candidate=True,
                reservation_usage_type="Credits",
                idempotency_scope="scope-seq2-hold",
                idempotency_fingerprint="fp-seq2",
                expires_at="2026-12-01T00:00:00Z",
                build_auth_body=_auth_body,
                credit_shard=0,
            )
            reserved_outcomes.append(str(auth["outcome"]))
        return result

    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", rebalance_then_reserve)

    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        "auction_hold:seq2",
        kind="auction_hold",
        remember_refusal=True,
    )

    assert reserved_outcomes == [AuthorizeOutcome.ACCEPTED]
    assert answer == "accepted"
    assert rows[(workspace_id, 0)]["reserved"] == 1
    assert sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(3)) == 110
    assert [
        (m.movement_id, m.amount_microdollars) for m in store.list_credit_movements(workspace_id)
    ] == [("auction_hold:seq2", -80)]
    marker = _guarded_debit_marker(database, "auction_hold:seq2")
    assert marker is not None
    assert "outcome" not in marker


def test_guarded_debit_remember_refusal_sequence3_topup_lands_after_short_rebalance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sequence (3): a top-up spread across shards lands after an insufficient rebalance."""
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = "ws-debit-seq3"
    _seed_sharded_credit(store, database, workspace_id, [10, 30])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    rebalance_outcomes: list[str] = []

    def rebalance_then_topup(*args: object, **kwargs: object) -> dict[str, int | str]:
        result = real_rebalance(*args, **kwargs)  # type: ignore[arg-type]
        if not rebalance_outcomes:
            rebalance_outcomes.append(str(result["outcome"]))
            assert store.credit_workspace_typed_direct(
                workspace_id,
                100,
                "evt-seq3-topup",
                provenance=CreditProvenance.system_grant(),
            )
            # Spread over both shards -> [60, 80]: shard zero is still < 80, total is 140.
            assert rows[(workspace_id, 0)]["total_credits"] == 60
            assert rows[(workspace_id, 1)]["total_credits"] == 80
        return result

    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", rebalance_then_topup)

    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        "auction_hold:seq3",
        kind="auction_hold",
        remember_refusal=True,
    )

    assert rebalance_outcomes == [rebalance_mod.RebalanceOutcome.INSUFFICIENT]
    assert answer == "accepted"
    assert sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(2)) == 60
    debit_movements = [
        (m.movement_id, m.amount_microdollars)
        for m in store.list_credit_movements(workspace_id)
        if m.amount_microdollars < 0
    ]
    assert debit_movements == [("auction_hold:seq3", -80)]
    marker = _guarded_debit_marker(database, "auction_hold:seq3")
    assert marker is not None
    assert "outcome" not in marker


def test_guarded_debit_remember_refusal_sequence4_reshard_grows_shard_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sequence (4): shard count grows from 2 to 4 between attempt one and the rebalance."""
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = "ws-debit-seq4"
    store._write_entity(
        "workspace",
        workspace_id,
        Workspace(
            id=workspace_id,
            name="seq4",
            owner_user_id="owner",
            billing_paused=True,
        ),
    )
    _seed_sharded_credit(store, database, workspace_id, [10, 90])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    rebalance_outcomes: list[str] = []

    def reshard_before_rebalance(*args: object, **kwargs: object) -> dict[str, int | str]:
        if not rebalance_outcomes:
            reshard = reshard_credit_account(store, workspace_id, 4, apply=True)
            assert reshard.applied
            # Reshard splits 100 into [25, 25, 25, 25]; the stale 2-shard rebalance below
            # sums only shards 0..1 (= 50 < 80) and moves nothing.
            assert [rows[(workspace_id, shard)]["total_credits"] for shard in range(4)] == [
                25, 25, 25, 25,
            ]
        result = real_rebalance(*args, **kwargs)  # type: ignore[arg-type]
        rebalance_outcomes.append(str(result["outcome"]))
        return result

    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", reshard_before_rebalance)

    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        "auction_hold:seq4",
        kind="auction_hold",
        remember_refusal=True,
    )

    assert rebalance_outcomes == [rebalance_mod.RebalanceOutcome.INSUFFICIENT]
    assert answer == "accepted"
    assert sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(4)) == 20
    assert [
        (m.movement_id, m.amount_microdollars) for m in store.list_credit_movements(workspace_id)
    ] == [("auction_hold:seq4", -80)]
    marker = _guarded_debit_marker(database, "auction_hold:seq4")
    assert marker is not None
    assert "outcome" not in marker


@pytest.mark.parametrize(
    ("totals", "drop_shard_zero", "answer"),
    [
        # One shard holds 40 after the merge: short of 80, and remembered.
        ([10, 30], False, "refused"),
        # One shard's single row is missing after the merge: record nothing.
        ([10, 30], True, "insufficient"),
        # One shard holds 100 after the merge: the last attempt takes 80 of it.
        ([10, 90], False, "accepted"),
    ],
)
def test_guarded_debit_remember_refusal_sequence5_reshard_merges_to_one_shard(
    monkeypatch: pytest.MonkeyPatch,
    totals: list[int],
    drop_shard_zero: bool,
    answer: str,
) -> None:
    """Sequence (5): the shards are merged into one between attempt one and the rebalance.

    The last attempt then finds a single-shard account, whose shard zero is the
    whole balance, and reads that shard row before deciding on refusal.
    """
    from trusted_router import storage_gcp
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = f"ws-debit-seq5-{answer}"
    event_id = f"auction_hold:seq5-{answer}"
    store._write_entity(
        "workspace",
        workspace_id,
        Workspace(
            id=workspace_id,
            name="seq5",
            owner_user_id="owner",
            billing_paused=True,
        ),
    )
    _seed_sharded_credit(store, database, workspace_id, totals)
    rows = database.typed[CREDIT_BALANCE_TABLE]
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    real_rebalance_tx = rebalance_mod.rebalance_credit_tx
    real_run_in_txn = database.run_in_transaction
    real_insert_entity = storage_gcp.insert_entity_dml_at
    rebalance_outcomes: list[str] = []
    rebalance_tx_shard_counts: list[object] = []
    last_txns: list[object] = []
    last_txn_commits: list[int] = []
    last_txn_events: list[tuple[object, ...]] = []

    def spy_run_in_txn(fn: object, *args: object, **kwargs: object) -> object:
        if kwargs.get("transaction_tag") == "auto:SpannerStore.debit_workspace_guarded.txn_last":
            commits_before = database.commits

            def wrapped(transaction: object) -> object:
                last_txns.append(transaction)
                return fn(transaction)  # type: ignore[operator]

            result = real_run_in_txn(wrapped, *args, **kwargs)  # type: ignore[arg-type]
            last_txn_commits.append(database.commits - commits_before)
            return result
        return real_run_in_txn(fn, *args, **kwargs)  # type: ignore[arg-type]

    def spy_rebalance_tx(*args: object, **kwargs: object) -> dict[str, int | str]:
        rebalance_tx_shard_counts.append(kwargs["shard_count"])
        if last_txns and args[0] is last_txns[-1]:
            last_txn_events.append(("rebalance_tx", args[0], kwargs["shard_count"]))
        return real_rebalance_tx(*args, **kwargs)  # type: ignore[arg-type]

    def spy_insert_entity(
        transaction: object,
        param_types: object,
        kind: str,
        entity_id: str,
        body: str,
        now: object,
    ) -> None:
        if kind == "stripe_event" and entity_id == event_id:
            last_txn_events.append(("insert_marker", transaction, json.loads(body).get("outcome")))
        real_insert_entity(transaction, param_types, kind, entity_id, body, now)

    def reshard_before_rebalance(*args: object, **kwargs: object) -> dict[str, int | str]:
        if not rebalance_outcomes:
            reshard = reshard_credit_account(store, workspace_id, 1, apply=True)
            assert reshard.applied
            assert rows[(workspace_id, 0)]["total_credits"] == sum(totals)
            assert (workspace_id, 1) not in rows
            if drop_shard_zero:
                del rows[(workspace_id, 0)]
        result = real_rebalance(*args, **kwargs)  # type: ignore[arg-type]
        rebalance_outcomes.append(str(result["outcome"]))
        return result

    monkeypatch.setattr(database, "run_in_transaction", spy_run_in_txn)
    monkeypatch.setattr(storage_gcp, "insert_entity_dml_at", spy_insert_entity)
    monkeypatch.setattr(rebalance_mod, "rebalance_credit_tx", spy_rebalance_tx)
    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", reshard_before_rebalance)

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            80,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == answer
    )

    # The separate rebalance still asked for the two shards attempt one saw and
    # found one of them gone. When shard zero does not debit, the last attempt
    # reads the remaining single shard row via rebalance_credit_tx before deciding;
    # on acceptance shard zero debits directly.
    assert rebalance_outcomes == [rebalance_mod.RebalanceOutcome.INCOMPLETE]
    assert rebalance_tx_shard_counts == ([2] if answer == "accepted" else [2, 1])
    assert len(last_txns) == 1
    assert last_txn_commits == [1]
    marker = _guarded_debit_marker(database, event_id)
    if answer == "refused":
        assert last_txn_events == [
            ("rebalance_tx", last_txns[0], 1),
            ("insert_marker", last_txns[0], "refused"),
        ]
        assert marker is not None
        assert marker["outcome"] == "refused"
        assert rows[(workspace_id, 0)]["total_credits"] == sum(totals)
        assert store.list_credit_movements(workspace_id) == []
    elif answer == "insufficient":
        assert last_txn_events == [("rebalance_tx", last_txns[0], 1)]
        assert marker is None
        assert (workspace_id, 0) not in rows
        assert store.list_credit_movements(workspace_id) == []
    else:
        assert last_txn_events == [("insert_marker", last_txns[0], None)]
        assert marker is not None
        assert "outcome" not in marker
        assert rows[(workspace_id, 0)]["total_credits"] == sum(totals) - 80
        assert [
            (m.movement_id, m.amount_microdollars)
            for m in store.list_credit_movements(workspace_id)
        ] == [(event_id, -80)]


@pytest.mark.parametrize(
    ("remember", "missing_row"),
    [
        (True, False),
        (False, False),
        (False, True),
    ],
)
def test_guarded_debit_on_one_shard_decides_in_one_transaction(
    monkeypatch: pytest.MonkeyPatch,
    remember: bool,
    missing_row: bool,
) -> None:
    """A single-shard account decides in the first transaction, with or without the flag.

    No separate rebalance is asked for and there is no second attempt. Without
    remember_refusal, neither a short nor a missing shard-zero row runs
    rebalance_credit_tx or records a marker.
    """
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = f"ws-debit-one-shard-{remember}-{missing_row}"
    event_id = f"auction_hold:one-shard-{remember}-{missing_row}"
    _seed_sharded_credit(store, database, workspace_id, [40])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    if missing_row:
        del rows[(workspace_id, 0)]
    rebalances: list[str] = []
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    real_rebalance_tx = rebalance_mod.rebalance_credit_tx

    def spy_rebalance(*args: object, **kwargs: object) -> dict[str, int | str]:
        rebalances.append("for_estimate")
        return real_rebalance(*args, **kwargs)  # type: ignore[arg-type]

    def spy_rebalance_tx(*args: object, **kwargs: object) -> dict[str, int | str]:
        rebalances.append("tx")
        return real_rebalance_tx(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", spy_rebalance)
    monkeypatch.setattr(rebalance_mod, "rebalance_credit_tx", spy_rebalance_tx)

    tags_before = len(database.transaction_tags)
    commits_before = database.commits
    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        event_id,
        kind="auction_hold",
        remember_refusal=remember,
    )

    assert answer == ("refused" if remember else "insufficient")
    assert database.transaction_tags[tags_before:] == [
        "auto:SpannerStore.debit_workspace_guarded.txn"
    ]
    assert database.commits == commits_before + 1
    assert rebalances == (["tx"] if remember else [])
    if missing_row:
        assert (workspace_id, 0) not in rows
    else:
        assert rows[(workspace_id, 0)]["total_credits"] == 40
    assert store.list_credit_movements(workspace_id) == []
    marker = _guarded_debit_marker(database, event_id)
    if remember:
        assert marker is not None
        assert marker["outcome"] == "refused"
    else:
        assert marker is None


def test_guarded_debit_remember_refusal_one_shard_missing_row_answers_insufficient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One-shard account with missing shard-zero row cannot read whole balance: record nothing."""
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = "ws-debit-one-shard-missing-row"
    event_id = "auction_hold:one-shard-missing-row"
    _seed_sharded_credit(store, database, workspace_id, [40])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    del rows[(workspace_id, 0)]

    txns_seen: list[object] = []
    rebalance_tx_calls: list[tuple[object, object]] = []
    for_estimate_calls: list[str] = []
    real_run_in_txn = database.run_in_transaction
    real_rebalance_tx = rebalance_mod.rebalance_credit_tx
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate

    def spy_run_in_txn(fn: object, *args: object, **kwargs: object) -> object:
        def wrapped(transaction: object) -> object:
            txns_seen.append(transaction)
            return fn(transaction)  # type: ignore[operator]

        return real_run_in_txn(wrapped, *args, **kwargs)  # type: ignore[arg-type]

    def spy_rebalance_tx(*args: object, **kwargs: object) -> dict[str, int | str]:
        rebalance_tx_calls.append((args[0], kwargs["shard_count"]))
        return real_rebalance_tx(*args, **kwargs)  # type: ignore[arg-type]

    def spy_rebalance(*args: object, **kwargs: object) -> dict[str, int | str]:
        for_estimate_calls.append("for_estimate")
        return real_rebalance(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(database, "run_in_transaction", spy_run_in_txn)
    monkeypatch.setattr(rebalance_mod, "rebalance_credit_tx", spy_rebalance_tx)
    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", spy_rebalance)

    tags_before = len(database.transaction_tags)
    commits_before = database.commits
    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        event_id,
        kind="auction_hold",
        remember_refusal=True,
    )

    assert answer == "insufficient"
    assert _guarded_debit_marker(database, event_id) is None
    assert store.list_credit_movements(workspace_id) == []
    assert database.transaction_tags[tags_before:] == [
        "auto:SpannerStore.debit_workspace_guarded.txn"
    ]
    assert database.commits == commits_before + 1
    assert len(txns_seen) == 1
    assert rebalance_tx_calls == [(txns_seen[0], 1)]
    assert for_estimate_calls == []

    # Put the row back with enough balance: the same id can now succeed.
    rows[(workspace_id, 0)] = _credit_row(workspace_id, 0, total_credits=100)
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            80,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "accepted"
    )
    assert rows[(workspace_id, 0)]["total_credits"] == 20
    assert [
        (m.movement_id, m.amount_microdollars)
        for m in store.list_credit_movements(workspace_id)
    ] == [(event_id, -80)]
    marker = _guarded_debit_marker(database, event_id)
    assert marker is not None
    assert "outcome" not in marker


def test_guarded_debit_remember_refusal_one_shard_short_reads_and_refuses_in_same_txn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One-shard short balance reads shard zero via rebalance_credit_tx and refuses in one txn."""
    from trusted_router import storage_gcp
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = "ws-debit-one-shard-short-same-txn"
    event_id = "auction_hold:one-shard-short-same-txn"
    _seed_sharded_credit(store, database, workspace_id, [40])
    rows = database.typed[CREDIT_BALANCE_TABLE]

    events: list[tuple[object, ...]] = []
    real_run_in_txn = database.run_in_transaction
    real_rebalance_tx = rebalance_mod.rebalance_credit_tx
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    real_insert_entity = storage_gcp.insert_entity_dml_at

    def spy_run_in_txn(fn: object, *args: object, **kwargs: object) -> object:
        def wrapped(transaction: object) -> object:
            events.append(("txn_start", transaction))
            result = fn(transaction)  # type: ignore[operator]
            events.append(("txn_end", transaction))
            return result

        return real_run_in_txn(wrapped, *args, **kwargs)  # type: ignore[arg-type]

    def spy_rebalance_tx(*args: object, **kwargs: object) -> dict[str, int | str]:
        events.append(("rebalance_tx", args[0], kwargs["shard_count"]))
        return real_rebalance_tx(*args, **kwargs)  # type: ignore[arg-type]

    def spy_rebalance(*args: object, **kwargs: object) -> dict[str, int | str]:
        events.append(("for_estimate",))
        return real_rebalance(*args, **kwargs)  # type: ignore[arg-type]

    def spy_insert_entity(
        transaction: object,
        param_types: object,
        kind: str,
        entity_id: str,
        body: str,
        now: object,
    ) -> None:
        if kind == "stripe_event" and entity_id == event_id:
            events.append(("insert_marker", transaction, json.loads(body).get("outcome")))
        real_insert_entity(transaction, param_types, kind, entity_id, body, now)

    monkeypatch.setattr(database, "run_in_transaction", spy_run_in_txn)
    monkeypatch.setattr(rebalance_mod, "rebalance_credit_tx", spy_rebalance_tx)
    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", spy_rebalance)
    monkeypatch.setattr(storage_gcp, "insert_entity_dml_at", spy_insert_entity)

    tags_before = len(database.transaction_tags)
    commits_before = database.commits
    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        event_id,
        kind="auction_hold",
        remember_refusal=True,
    )

    assert answer == "refused"
    marker = _guarded_debit_marker(database, event_id)
    assert marker is not None
    assert marker["outcome"] == "refused"
    assert marker["workspace_id"] == workspace_id
    assert rows[(workspace_id, 0)]["total_credits"] == 40
    assert store.list_credit_movements(workspace_id) == []
    assert database.transaction_tags[tags_before:] == [
        "auto:SpannerStore.debit_workspace_guarded.txn"
    ]
    assert database.commits == commits_before + 1
    txn = events[0][1]
    assert events == [
        ("txn_start", txn),
        ("rebalance_tx", txn, 1),
        ("insert_marker", txn, "refused"),
        ("txn_end", txn),
    ]


@pytest.mark.parametrize("remember", [True, False])
def test_guarded_debit_without_a_credit_account_decides_in_one_transaction(
    monkeypatch: pytest.MonkeyPatch,
    remember: bool,
) -> None:
    """No credit account counts as short and as one shard: one transaction, no shard read.

    With remember_refusal the refusal is recorded at once. Without it nothing
    is recorded, no rebalance is asked for and there is no second attempt.
    """
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = f"ws-debit-no-credit-account-{remember}"
    event_id = f"auction_hold:no-credit-account-{remember}"
    rebalances: list[str] = []
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    real_rebalance_tx = rebalance_mod.rebalance_credit_tx

    def spy_rebalance(*args: object, **kwargs: object) -> dict[str, int | str]:
        rebalances.append("for_estimate")
        return real_rebalance(*args, **kwargs)  # type: ignore[arg-type]

    def spy_rebalance_tx(*args: object, **kwargs: object) -> dict[str, int | str]:
        rebalances.append("tx")
        return real_rebalance_tx(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", spy_rebalance)
    monkeypatch.setattr(rebalance_mod, "rebalance_credit_tx", spy_rebalance_tx)

    tags_before = len(database.transaction_tags)
    commits_before = database.commits
    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        event_id,
        kind="auction_hold",
        remember_refusal=remember,
    )

    assert answer == ("refused" if remember else "insufficient")
    assert database.transaction_tags[tags_before:] == [
        "auto:SpannerStore.debit_workspace_guarded.txn"
    ]
    assert database.commits == commits_before + 1
    assert rebalances == []
    marker = _guarded_debit_marker(database, event_id)
    if remember:
        assert marker is not None
        assert marker["outcome"] == "refused"
        assert marker["workspace_id"] == workspace_id
    else:
        assert marker is None
    assert store.list_credit_movements(workspace_id) == []


def test_guarded_debit_remember_refusal_truly_short_across_all_shards_at_last_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the whole balance is genuinely short in txn_last, the refusal is remembered."""
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = "ws-debit-truly-short"
    _seed_sharded_credit(store, database, workspace_id, [10, 90])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    competitor_done = False

    def rebalance_then_drain(*args: object, **kwargs: object) -> dict[str, int | str]:
        nonlocal competitor_done
        result = real_rebalance(*args, **kwargs)  # type: ignore[arg-type]
        if not competitor_done:
            competitor_done = True
            # Leaves [30, 20] = 50 total < 80 across all shards.
            assert (
                store.debit_workspace_guarded(
                    workspace_id,
                    50,
                    "auction_hold:short-competitor",
                    kind="auction_hold",
                    remember_refusal=True,
                )
                == "accepted"
            )
        return result

    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", rebalance_then_drain)

    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        "auction_hold:short-target",
        kind="auction_hold",
        remember_refusal=True,
    )

    assert answer == "refused"
    assert sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(2)) == 50
    marker = _guarded_debit_marker(database, "auction_hold:short-target")
    assert marker is not None
    assert marker["outcome"] == "refused"
    assert marker["workspace_id"] == workspace_id
    # Whole seconds, like the marker of an accepted debit.
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", str(marker["created_at"])
    )
    assert set(marker) == {"created_at", "workspace_id", "outcome"}
    assert [
        m.movement_id for m in store.list_credit_movements(workspace_id)
    ] == ["auction_hold:short-competitor"]

    assert store.credit_workspace_typed_direct(
        workspace_id,
        500,
        "evt-short-target-topup",
        provenance=CreditProvenance.system_grant(),
    )
    for remember in (True, False):
        assert (
            store.debit_workspace_guarded(
                workspace_id,
                80,
                "auction_hold:short-target",
                kind="auction_hold",
                remember_refusal=remember,
            )
            == "refused"
        )
    assert sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(2)) == 550


@pytest.mark.parametrize("remember", [True, False])
def test_guarded_debit_counts_an_overdrawn_shard_against_the_whole_balance(
    remember: bool,
) -> None:
    """The whole balance is the SIGNED sum over every shard.

    Shards hold 10, -40 and 100: 70 in all, though the shards above zero hold
    110. A debit of 80 is not affordable, so nothing moves between shards and
    nothing is debited; with the flag the refusal is remembered.
    """
    store, database = make_fake_store()
    workspace_id = f"ws-debit-overdrawn-shard-{remember}"
    _seed_sharded_credit(store, database, workspace_id, [10, 60, 100])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    rows[(workspace_id, 1)]["total_usage"] = 100  # 60 granted, 100 used: 40 overdrawn
    before = {
        shard: dict(rows[(workspace_id, shard)]) for shard in range(3)
    }
    event_id = "auction_hold:overdrawn-shard"

    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        event_id,
        kind="auction_hold",
        remember_refusal=remember,
    )

    assert answer == ("refused" if remember else "insufficient")
    for shard in range(3):
        for column in ("total_credits", "total_usage", "reserved"):
            assert rows[(workspace_id, shard)][column] == before[shard][column], (shard, column)
    assert store.list_credit_movements(workspace_id) == []
    marker = _guarded_debit_marker(database, event_id)
    if remember:
        assert marker is not None
        assert marker["outcome"] == "refused"
    else:
        assert marker is None

    # 70 is affordable: the same account accepts it, taking it from shard zero
    # after moving 60 there.
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            70,
            "auction_hold:overdrawn-shard-affordable",
            kind="auction_hold",
            remember_refusal=remember,
        )
        == "accepted"
    )
    assert sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(3)) == 100
    assert rows[(workspace_id, 0)]["total_credits"] == 0


def test_guarded_debit_remember_refusal_missing_shard_row_answers_insufficient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing shard at the last attempt cannot read the whole balance: record nothing."""
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = "ws-debit-missing-shard"
    _seed_sharded_credit(store, database, workspace_id, [10, 30])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    removed: dict[str, object] | None = None

    def rebalance_then_drop_shard(*args: object, **kwargs: object) -> dict[str, int | str]:
        nonlocal removed
        result = real_rebalance(*args, **kwargs)  # type: ignore[arg-type]
        if removed is None:
            # No store primitive deletes a single shard row; drop it directly to simulate drift.
            removed = rows.pop((workspace_id, 1))
        return result

    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", rebalance_then_drop_shard)

    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        "auction_hold:missing-shard",
        kind="auction_hold",
        remember_refusal=True,
    )

    assert answer == "insufficient"
    assert _guarded_debit_marker(database, "auction_hold:missing-shard") is None
    assert store.list_credit_movements(workspace_id) == []

    # Restore the missing shard row and fund the workspace; the same id can now succeed.
    assert removed is not None
    rows[(workspace_id, 1)] = removed
    assert store.credit_workspace_typed_direct(
        workspace_id,
        100,
        "evt-missing-shard-topup",
        provenance=CreditProvenance.system_grant(),
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            80,
            "auction_hold:missing-shard",
            kind="auction_hold",
            remember_refusal=True,
        )
        == "accepted"
    )
    debit_movements = [
        (m.movement_id, m.amount_microdollars)
        for m in store.list_credit_movements(workspace_id)
        if m.amount_microdollars < 0
    ]
    assert debit_movements == [("auction_hold:missing-shard", -80)]
    marker = _guarded_debit_marker(database, "auction_hold:missing-shard")
    assert marker is not None
    assert "outcome" not in marker


def test_guarded_debit_without_flag_sequence1_answers_insufficient_with_old_txn_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C1: without remember_refusal, sequence (1) answers insufficient with the old 3 txns."""
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = "ws-debit-seq1-noflag"
    _seed_sharded_credit(store, database, workspace_id, [10, 190])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    real_rebalance = rebalance_mod.rebalance_credit_for_estimate
    real_rebalance_tx = rebalance_mod.rebalance_credit_tx
    rebalance_tx_calls = 0
    competitor_tags_len = 0

    def spy_rebalance_tx(*args: object, **kwargs: object) -> dict[str, int | str]:
        nonlocal rebalance_tx_calls
        rebalance_tx_calls += 1
        return real_rebalance_tx(*args, **kwargs)  # type: ignore[arg-type]

    def rebalance_then_competitor(*args: object, **kwargs: object) -> dict[str, int | str]:
        nonlocal competitor_tags_len
        result = real_rebalance(*args, **kwargs)  # type: ignore[arg-type]
        if competitor_tags_len == 0:
            before = len(database.transaction_tags)
            assert (
                store.debit_workspace_guarded(
                    workspace_id, 80, "evt-seq1-noflag-first", kind="verification_fee"
                )
                == "accepted"
            )
            competitor_tags_len = len(database.transaction_tags) - before
        return result

    monkeypatch.setattr(rebalance_mod, "rebalance_credit_tx", spy_rebalance_tx)
    monkeypatch.setattr(rebalance_mod, "rebalance_credit_for_estimate", rebalance_then_competitor)

    tags_before = len(database.transaction_tags)
    answer = store.debit_workspace_guarded(
        workspace_id, 80, "evt-seq1-noflag-second", kind="verification_fee"
    )
    all_tags = database.transaction_tags[tags_before:]

    assert answer == "insufficient"
    assert _guarded_debit_marker(database, "evt-seq1-noflag-second") is None
    assert sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(2)) == 120
    assert [
        m.movement_id for m in store.list_credit_movements(workspace_id)
    ] == ["evt-seq1-noflag-first"]
    # Exactly 1 rebalance_credit_tx call (the separate rebalance) and 3 outer transactions:
    # txn, rebalance_credit_for_estimate.txn, txn_last (plus the competitor's 1 txn).
    assert rebalance_tx_calls == 1
    assert competitor_tags_len == 1
    assert all_tags == [
        "auto:SpannerStore.debit_workspace_guarded.txn",
        "auto:rebalance_credit_for_estimate.txn",
        "auto:SpannerStore.debit_workspace_guarded.txn",
        "auto:SpannerStore.debit_workspace_guarded.txn_last",
    ]


def test_guarded_debit_remember_refusal_aborts_stale_refusal_on_concurrent_topup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2: a top-up committing between the shard read and refusal write aborts and retries."""
    from trusted_router import storage_gcp

    store, database = make_fake_store()
    second_store, _ = make_fake_store()
    second_store._database = database
    workspace_id = "ws-debit-c2-stale"
    event_id = "auction_hold:c2-stale-read"
    _seed_sharded_credit(store, database, workspace_id, [10, 30])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    real_insert_entity = storage_gcp.insert_entity_dml_at
    topup_done = False

    def insert_with_competing_topup(
        transaction: object,
        param_types: object,
        kind: str,
        entity_id: str,
        body: str,
        now: object,
    ) -> None:
        nonlocal topup_done
        if (
            not topup_done
            and kind == "stripe_event"
            and entity_id == event_id
            and json.loads(body).get("outcome") == "refused"
        ):
            topup_done = True
            # Commit a top-up through a second store on the same fake database after
            # txn_last has read every shard and before it writes the refusal marker.
            # Spread across shards -> [60, 80]: shard zero is still < 80, total is 140.
            assert second_store.credit_workspace_typed_direct(
                workspace_id,
                100,
                "evt-c2-topup",
                provenance=CreditProvenance.system_grant(),
            )
        real_insert_entity(transaction, param_types, kind, entity_id, body, now)

    monkeypatch.setattr(storage_gcp, "insert_entity_dml_at", insert_with_competing_topup)

    aborts_before = database.aborts
    answer = store.debit_workspace_guarded(
        workspace_id,
        80,
        event_id,
        kind="auction_hold",
        remember_refusal=True,
    )

    assert topup_done
    assert database.aborts == aborts_before + 1
    assert answer == "accepted"
    assert sum(rows[(workspace_id, shard)]["total_credits"] for shard in range(2)) == 60
    debit_movements = [
        (m.movement_id, m.amount_microdollars)
        for m in store.list_credit_movements(workspace_id)
        if m.amount_microdollars < 0
    ]
    assert debit_movements == [(event_id, -80)]
    marker = _guarded_debit_marker(database, event_id)
    assert marker is not None
    assert "outcome" not in marker


@pytest.mark.parametrize("reported_outcome", ["moved", "not_needed"])
def test_guarded_debit_remember_refusal_raises_runtime_error_subclass_on_impossible_rebalance(
    monkeypatch: pytest.MonkeyPatch,
    reported_outcome: str,
) -> None:
    """If in-txn rebalance reports moved/not_needed yet shard zero still rejects, roll back."""
    from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

    store, database = make_fake_store()
    workspace_id = f"ws-debit-impossible-{reported_outcome}"
    event_id = f"auction_hold:impossible-{reported_outcome}"
    _seed_sharded_credit(store, database, workspace_id, [10, 90])

    monkeypatch.setattr(
        rebalance_mod,
        "rebalance_credit_for_estimate",
        lambda *_a, **_kw: {"outcome": rebalance_mod.RebalanceOutcome.INSUFFICIENT},
    )
    rows = database.typed[CREDIT_BALANCE_TABLE]
    moved_inside: list[int] = []

    def lying_rebalance_tx(
        transaction: object, param_types: object, **kwargs: object
    ) -> dict[str, int | str]:
        if reported_outcome == "moved":
            # Really move 50 of shard one's 90 inside the open transaction:
            # shard zero then holds 60, still short of 80. The error below has
            # to take this write back.
            assert transfer_credit_budget(
                transaction, param_types, workspace_id, 50, donor_shard=1, target_shard=0
            )
            moved_inside.append(50)
        return {"outcome": reported_outcome, "moved_micro": 0, "target_shard": 0}

    monkeypatch.setattr(rebalance_mod, "rebalance_credit_tx", lying_rebalance_tx)

    with pytest.raises(RuntimeError, match="shard zero rejected debit") as exc_info:
        store.debit_workspace_guarded(
            workspace_id,
            80,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )

    assert type(exc_info.value) is not RuntimeError
    assert moved_inside == ([50] if reported_outcome == "moved" else [])
    assert _guarded_debit_marker(database, event_id) is None
    assert store.list_credit_movements(workspace_id) == []
    assert [rows[(workspace_id, shard)]["total_credits"] for shard in range(2)] == [10, 90]


@pytest.mark.parametrize("remember", [True, False])
@pytest.mark.parametrize(
    "body",
    [
        {"created_at": "2026-01-01T00:00:00Z", "outcome": "other"},
        {"created_at": "2026-01-01T00:00:00Z", "outcome": "REFUSED"},
        {"created_at": "2026-01-01T00:00:00Z", "outcome": True},
        {"created_at": "2026-01-01T00:00:00Z", "refused": True},
    ],
)
def test_guarded_debit_takes_only_the_outcome_refused_for_a_remembered_refusal(
    remember: bool,
    body: dict[str, object],
) -> None:
    """Any other marker under the id stands for a completed operation: "duplicate"."""
    store, database = make_fake_store()
    workspace_id = "ws-debit-other-outcome"
    event_id = "auction_hold:other-outcome"
    _seed_sharded_credit(store, database, workspace_id, [100])
    store._write_entity("stripe_event", event_id, body)

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            80,
            event_id,
            kind="auction_hold",
            remember_refusal=remember,
        )
        == "duplicate"
    )
    assert database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 0)]["total_credits"] == 100
    assert store.list_credit_movements(workspace_id) == []
    assert _guarded_debit_marker(database, event_id) == body


def test_typed_credit_snapshot_sums_only_configured_shards() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-summary-shards"
    _seed_sharded_credit(store, database, workspace_id, [50, 30, 20])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    rows[(workspace_id, 0)].update(total_usage=5, reserved=1)
    rows[(workspace_id, 1)].update(total_usage=6, reserved=2)
    rows[(workspace_id, 2)].update(total_usage=7, reserved=3)
    rows[(workspace_id, 3)] = _credit_row(
        workspace_id, 3, total_credits=999, total_usage=999, reserved=999
    )

    assert store.typed_credit_snapshot(workspace_id) == (100, 18, 6)


def test_typed_credit_snapshot_fails_closed_on_missing_configured_shard() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-summary-gap"
    _seed_sharded_credit(store, database, workspace_id, [50, 50])
    del database.typed[CREDIT_BALANCE_TABLE][(workspace_id, 1)]

    with pytest.raises(RuntimeError, match="shard set is incomplete"):
        store.typed_credit_snapshot(workspace_id)


def test_generic_credit_metadata_write_does_not_overwrite_sharded_sub_budgets() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-mirror-shards"
    account = CreditAccount(workspace_id=workspace_id, shard_count=2)

    store._write_entity("credit", workspace_id, account)

    assert database.typed.get(CREDIT_BALANCE_TABLE, {}) == {}


def test_invariant_audit_is_credit_shard_aware() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-audit-shards"
    _seed_sharded_credit(store, database, workspace_id, [60, 40])
    rows = database.typed[CREDIT_BALANCE_TABLE]
    rows[(workspace_id, 0)]["reserved"] = 7
    rows[(workspace_id, 1)]["reserved"] = 11
    database.reservations["legacy"] = {
        "reservation_id": "legacy",
        "workspace_id": workspace_id,
        "key_hash": None,
        "ws_shard": 0,
        "credit_shard": None,
        "credit_reserved_micro": 7,
        "key_reserved_micro": 0,
        "settled": False,
    }
    database.reservations["new"] = {
        "reservation_id": "new",
        "workspace_id": workspace_id,
        "key_hash": None,
        "ws_shard": 1,
        "credit_shard": 1,
        "credit_reserved_micro": 11,
        "key_reserved_micro": 0,
        "settled": False,
    }

    invariant = audit_typed_invariants(store)

    assert invariant.clean, invariant.samples
    assert invariant.credit_rows == 2
