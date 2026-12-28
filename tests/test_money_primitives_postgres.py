from __future__ import annotations

import sqlite3

import pytest
from psycopg.types.numeric import Int8

from tests.fakes.postgres import postgres_store_on, sqlite_postgres_conn
from trusted_router.storage_errors import StoreConflict
from trusted_router.storage_models import (
    CreditAccount,
    CreditMovement,
    CreditProvenance,
    User,
    Workspace,
)


def _seed_workspace(store: object, conn: object, workspace_id: str) -> None:
    store._write_entity_tx(conn, "user", workspace_id, User(id=workspace_id, email="test@example.com"))  # type: ignore[attr-defined]
    store._write_entity_tx(conn, "workspace", workspace_id, Workspace(id=workspace_id, name="test", owner_user_id=workspace_id))  # type: ignore[attr-defined]
    store._write_entity_tx(  # type: ignore[attr-defined]
        conn,
        "credit",
        workspace_id,
        CreditAccount(workspace_id=workspace_id),
    )
    conn.execute(  # type: ignore[attr-defined]
        "INSERT INTO tr_credit_balance "
        "(workspace_id, shard, total_credits, total_usage, reserved) "
        "VALUES (%s, 0, 0, 0, 0)",
        (workspace_id,),
    )


def test_credit_movement_insert_binds_bigint_without_server_preparation() -> None:
    calls: list[dict[str, object]] = []

    class RecordingConnection:
        def execute(
            self,
            sql: str,
            params: tuple[object, ...],
            **kwargs: object,
        ) -> None:
            calls.append({"sql": sql, "params": params, "kwargs": kwargs})

    from trusted_router.storage_postgres import PostgresStore

    PostgresStore._insert_credit_movement_tx(
        RecordingConnection(),
        CreditMovement(
            account_id="user:test",
            movement_id="movement-test",
            kind="custom_model_payout",
            amount_microdollars=1,
        ),
    )
    assert len(calls) == 1
    params = calls[0]["params"]
    assert isinstance(params, tuple)
    assert isinstance(params[3], Int8)
    assert int(params[3]) == 1
    assert calls[0]["kwargs"] == {"prepare": False}


def test_postgres_guarded_debit_runs_real_conditional_sql_once() -> None:
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = "ws-pg-debit"
    _seed_workspace(store, conn, workspace_id)
    assert store.credit_workspace_typed_direct(
        workspace_id,
        100,
        "evt-pg-fund",
        provenance=CreditProvenance.system_grant(),
    )

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            60,
            "evt-pg-debit",
            kind="verification_fee",
        )
        == "accepted"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            60,
            "evt-pg-debit",
            kind="verification_fee",
        )
        == "duplicate"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            41,
            "evt-pg-overdraw",
            kind="adjustment",
        )
        == "insufficient"
    )
    assert conn.balance(workspace_id) == (40, 0, 0)


def test_postgres_guarded_debit_remembered_refusal_marker_body_and_replay() -> None:
    """F5g: Postgres writes outcome/workspace_id/created_at on the stripe_event marker."""
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = "ws-pg-refuse-body"
    event_id = "auction_hold:pg-refuse-body"
    _seed_workspace(store, conn, workspace_id)
    assert store.credit_workspace_typed_direct(
        workspace_id,
        100,
        "evt-pg-refuse-fund",
        provenance=CreditProvenance.system_grant(),
    )

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            101,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )

    marker = store._read_entity_tx(conn, "stripe_event", event_id, dict)
    assert marker is not None
    assert marker["outcome"] == "refused"
    assert marker["workspace_id"] == workspace_id
    assert marker["created_at"]
    assert set(marker) == {"created_at", "workspace_id", "outcome"}
    assert conn.balance(workspace_id) == (100, 0, 0)
    assert store.list_credit_movements(workspace_id) == []

    # After a top-up, replays with either flag value still return "refused".
    assert store.credit_workspace_typed_direct(
        workspace_id,
        500,
        "evt-pg-refuse-topup",
        provenance=CreditProvenance.system_grant(),
    )
    for remember in (True, False):
        assert (
            store.debit_workspace_guarded(
                workspace_id,
                101,
                event_id,
                kind="auction_hold",
                remember_refusal=remember,
            )
            == "refused"
        )
    assert conn.balance(workspace_id) == (600, 0, 0)
    assert store.list_credit_movements(workspace_id) == []


def test_postgres_guarded_debit_refusal_write_failure_rolls_back_initial_marker() -> None:
    """F5g: failing when upgrading the marker to a refusal rolls back the whole txn."""
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = "ws-pg-refuse-rollback"
    event_id = "auction_hold:pg-refuse-rollback"
    _seed_workspace(store, conn, workspace_id)
    assert store.credit_workspace_typed_direct(
        workspace_id,
        100,
        "evt-pg-refuse-rollback-fund",
        provenance=CreditProvenance.system_grant(),
    )

    # debit_workspace_guarded first inserts the marker via ON CONFLICT DO NOTHING,
    # runs the conditional UPDATE, and then overwrites the marker with outcome="refused"
    # via _write_entity_tx (ON CONFLICT (kind, id) DO UPDATE). Fail on that second write.
    conn.fail_on = "ON CONFLICT (kind, id) DO UPDATE"
    with pytest.raises(RuntimeError, match="connection reset"):
        store.debit_workspace_guarded(
            workspace_id,
            101,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
    conn.fail_on = None

    assert not conn.has_entity("stripe_event", event_id)
    assert conn.balance(workspace_id) == (100, 0, 0)
    assert store.list_credit_movements(workspace_id) == []

    # The id is still fresh after rollback and can now succeed for an affordable debit.
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            60,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "accepted"
    )
    assert conn.balance(workspace_id) == (40, 0, 0)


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
def test_postgres_guarded_debit_takes_only_the_outcome_refused_for_a_remembered_refusal(
    remember: bool,
    body: dict[str, object],
) -> None:
    """Any other marker under the id stands for a completed operation: "duplicate"."""
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = "ws-pg-other-outcome"
    event_id = "auction_hold:pg-other-outcome"
    _seed_workspace(store, conn, workspace_id)
    assert store.credit_workspace_typed_direct(
        workspace_id,
        100,
        "evt-pg-other-outcome-fund",
        provenance=CreditProvenance.system_grant(),
    )
    store._write_entity_tx(conn, "stripe_event", event_id, body)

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
    assert conn.balance(workspace_id) == (100, 0, 0)
    assert store.list_credit_movements(workspace_id) == []
    assert store._read_entity_tx(conn, "stripe_event", event_id, dict) == body


def test_postgres_guarded_debit_replay_reads_the_marker_it_lost_to() -> None:
    """A replay runs one statement more than before refusals could be remembered.

    The insert that claims the event id cannot say what the marker already
    there stands for, and an id with a remembered refusal answers "refused"
    with either flag value. So a call that loses the insert reads the marker
    by its primary key, flag or no flag. A first call runs what it always ran.
    """
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = "ws-pg-replay-sql"
    _seed_workspace(store, conn, workspace_id)
    assert store.credit_workspace_typed_direct(
        workspace_id,
        100,
        "evt-pg-replay-fund",
        provenance=CreditProvenance.system_grant(),
    )
    claim = (
        "INSERT INTO tr_entities (kind, id, body, updated_at) "
        "VALUES (%s, %s, %s::jsonb, CURRENT_TIMESTAMP) ON CONFLICT (kind, id) DO NOTHING"
    )
    read_marker = "SELECT body FROM tr_entities WHERE kind = %s AND id = %s"

    def run(amount: int, event_id: str, **flags: bool) -> tuple[str, list[tuple[str, tuple[object, ...]]]]:
        start = len(conn.statements)
        answer = store.debit_workspace_guarded(
            workspace_id, amount, event_id, kind="auction_hold", **flags
        )
        return answer, conn.statements[start:]

    def first_words(ran: list[tuple[str, tuple[object, ...]]]) -> list[str]:
        return [" ".join(sql.split()[:3]) for sql, _ in ran]

    # First calls: accepted, short without the flag, short with it.
    answer, ran = run(60, "auction_hold:pg-replay-accepted")
    assert answer == "accepted"
    assert ran[0][0] == claim
    assert first_words(ran) == [
        "INSERT INTO tr_entities",
        "UPDATE tr_credit_balance SET",
        "INSERT INTO tr_credit_movement",
    ]
    answer, ran = run(41, "auction_hold:pg-replay-short")
    assert answer == "insufficient"
    assert ran[0][0] == claim
    assert first_words(ran) == [
        "INSERT INTO tr_entities",
        "UPDATE tr_credit_balance SET",
        "DELETE FROM tr_entities",
    ]
    answer, ran = run(41, "auction_hold:pg-replay-refused", remember_refusal=True)
    assert answer == "refused"
    assert ran[0][0] == claim
    assert first_words(ran) == [
        "INSERT INTO tr_entities",
        "UPDATE tr_credit_balance SET",
        "INSERT INTO tr_entities",
    ]
    assert "ON CONFLICT (kind, id) DO UPDATE" in ran[2][0]

    # Replays: the claim loses, then one read of the marker by its key.
    for event_id, expected in (
        ("auction_hold:pg-replay-accepted", "duplicate"),
        ("auction_hold:pg-replay-refused", "refused"),
    ):
        for flags in ({}, {"remember_refusal": True}):
            answer, ran = run(60, event_id, **flags)
            assert answer == expected
            assert [sql for sql, _ in ran] == [claim, read_marker]
            assert ran[1][1] == ("stripe_event", event_id)
    assert conn.balance(workspace_id) == (40, 0, 0)


@pytest.mark.parametrize("remember", [True, False])
def test_postgres_guarded_debit_does_not_guess_when_the_marker_it_lost_to_is_gone(
    remember: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing deletes a committed marker. If the read finds none, raise: no answer is safe."""
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = "ws-pg-lost-marker"
    event_id = "auction_hold:pg-lost-marker"
    _seed_workspace(store, conn, workspace_id)
    assert store.credit_workspace_typed_direct(
        workspace_id,
        100,
        "evt-pg-lost-marker-fund",
        provenance=CreditProvenance.system_grant(),
    )
    store._write_entity_tx(
        conn, "stripe_event", event_id, {"created_at": "2026-01-01T00:00:00Z"}
    )
    monkeypatch.setattr(store, "_read_entity_tx", lambda *args, **kwargs: None)

    with pytest.raises(StoreConflict, match="guarded debit lost the marker it conflicted with"):
        store.debit_workspace_guarded(
            workspace_id, 60, event_id, kind="auction_hold", remember_refusal=remember
        )
    assert conn.balance(workspace_id) == (100, 0, 0)
    assert store.list_credit_movements(workspace_id) == []


def test_postgres_earnings_transfer_moves_money_atomically() -> None:
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = "ws-pg-transfer"
    user_id = "user-pg-transfer"
    _seed_workspace(store, conn, workspace_id)

    assert store.credit_user_earnings(
        user_id,
        100,
        "evt-pg-payout",
        custom_model_id="model-pg",
        payer_workspace_id="ws-payer",
    )
    assert not store.credit_user_earnings(user_id, 100, "evt-pg-payout")
    assert (
        store.transfer_earnings_to_workspace(
            user_id,
            workspace_id,
            60,
            "evt-pg-transfer",
        )
        == "accepted"
    )
    assert (
        store.transfer_earnings_to_workspace(
            user_id,
            workspace_id,
            60,
            "evt-pg-transfer",
        )
        == "duplicate"
    )
    assert store.earnings_summary(user_id) == {
        "total_earned": 100,
        "total_transferred": 60,
        "available": 40,
    }
    assert conn.balance(workspace_id) == (60, 0, 0)
    payout = store.list_credit_movements(
        f"user:{user_id}",
        kinds=["custom_model_payout"],
    )
    assert [(movement.custom_model_id, movement.amount_microdollars) for movement in payout] == [
        ("model-pg", 100)
    ]
    assert store.custom_model_earnings_by_model(
        user_id,
        since="1970-01-01T00:00:00Z",
    ) == {"model-pg": 100}


def test_postgres_earnings_transfer_rolls_back_every_write_on_failure() -> None:
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = "ws-pg-transfer-rollback"
    user_id = "user-pg-transfer-rollback"
    _seed_workspace(store, conn, workspace_id)
    assert store.credit_user_earnings(user_id, 100, "evt-pg-rollback-fund")

    conn.fail_on = "INSERT INTO tr_credit_movement"
    with pytest.raises(RuntimeError, match="connection reset"):
        store.transfer_earnings_to_workspace(
            user_id,
            workspace_id,
            60,
            "evt-pg-transfer-rollback",
        )
    conn.fail_on = None

    assert store.earnings_summary(user_id)["available"] == 100
    assert conn.balance(workspace_id) == (0, 0, 0)
    assert not conn.has_entity("stripe_event", "evt-pg-transfer-rollback")


def test_postgres_user_credit_transfer_rolls_back_both_balances_on_ledger_failure() -> None:
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    sender_id = "ws-pg-user-transfer-sender"
    recipient_id = "ws-pg-user-transfer-recipient"
    _seed_workspace(store, conn, sender_id)
    _seed_workspace(store, conn, recipient_id)
    assert store.credit_workspace_typed_direct(
        sender_id,
        100,
        "evt-pg-user-transfer-fund",
        provenance=CreditProvenance.system_grant(),
    )

    store._insert_credit_movement_tx(
        conn,
        CreditMovement(
            account_id=recipient_id,
            movement_id="user-transfer-rollback",
            kind="user_transfer_in",
            amount_microdollars=60,
            counterparty_account_id=sender_id,
        ),
    )
    with pytest.raises(sqlite3.IntegrityError):
        store.transfer_workspace_credits(
            sender_id,
            recipient_id,
            60,
            "user-transfer-rollback",
            daily_cap_microdollars=100,
        )
    assert conn.balance(sender_id) == (100, 0, 0)
    assert conn.balance(recipient_id) == (0, 0, 0)
    assert store.list_credit_movements(sender_id, kinds=["user_transfer_out"]) == []
    assert len(store.list_credit_movements(recipient_id, kinds=["user_transfer_in"])) == 1


def test_postgres_lifetime_topup_is_atomic_with_grant_claim() -> None:
    conn = sqlite_postgres_conn()
    store = postgres_store_on(conn)
    workspace_id = "ws-pg-topup"
    user_id = "user-pg-topup"
    _seed_workspace(store, conn, workspace_id)

    assert store.credit_workspace_typed_direct(
        workspace_id,
        25,
        "evt-pg-topup",
        provenance=CreditProvenance.system_grant(),
        lifetime_topup_user_id=user_id,
    )
    assert not store.credit_workspace_typed_direct(
        workspace_id,
        25,
        "evt-pg-topup",
        provenance=CreditProvenance.system_grant(),
        lifetime_topup_user_id=user_id,
    )
    assert store.get_lifetime_topup_microdollars(user_id) == 25
