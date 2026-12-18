"""Run the user-transfer contract against all three implementations' local fakes."""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import psycopg
import psycopg.sql
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from tests.fakes.credit_hold import reserve_for_transfer
from tests.fakes.postgres import postgres_store_on, sqlite_postgres_conn
from tests.fakes.spanner import make_fake_store
from tests.real_time_free import GUARD, WatchingLock, freeze_spanner_clock
from trusted_router.auth import Principal
from trusted_router.config import Settings
from trusted_router.routes import credit_transfers
from trusted_router.schemas import CreditTransferRequest
from trusted_router.storage import InMemoryStore
from trusted_router.storage_models import CreditAccount, CreditProvenance, User, Workspace
from trusted_router.storage_postgres import PostgresStore
from trusted_router.typed_balance import live_credit_summary


@pytest.fixture(params=["memory", "postgres", "spanner"])
def backend(request: Any) -> Any:
    if request.param == "memory":
        store = InMemoryStore()
    elif request.param == "postgres":
        store = postgres_store_on(sqlite_postgres_conn())
    else:
        store, _ = make_fake_store()
    for uid in ["alice", "bob", "carol"]:
        user = User(id=uid, email=f"{uid}@example.com", username=uid, identity_status="approved")
        if isinstance(store, InMemoryStore):
            store.users[uid] = user
        elif isinstance(store, PostgresStore):
            store._run_transaction(
                lambda conn, uid=uid, user=user: store._write_entity_tx(conn, "user", uid, user)
            )
        else:
            store._run_in_transaction(
                lambda tx, uid=uid, user=user: store._write_entity_tx(tx, "user", uid, user)
            )
    for wid, uid in [("a1", "alice"), ("a2", "alice"), ("b", "bob"), ("c", "carol")]:
        workspace = Workspace(id=wid, name=wid, owner_user_id=uid)
        if isinstance(store, InMemoryStore):
            created = store.create_workspace(uid, wid, trial_credit_microdollars=0)
            # Keep the fixture's stable IDs via the returned mapping below.
            workspace = created
        elif isinstance(store, PostgresStore):

            def seed(conn: Any, wid: str = wid, workspace: Workspace = workspace) -> None:
                store._write_entity_tx(conn, "workspace", wid, workspace)
                store._write_entity_tx(conn, "credit", wid, CreditAccount(workspace_id=wid))
                conn.execute(
                    "INSERT INTO tr_credit_balance (workspace_id, shard, total_credits, total_usage, reserved) VALUES (%s, 0, 0, 0, 0)",
                    (wid,),
                )

            store._run_transaction(seed)
        else:
            workspace = store.create_workspace(uid, wid, trial_credit_microdollars=0)
        request.node.__dict__.setdefault("workspace_ids", {})[wid] = workspace.id
        store.credit_workspace_typed_direct(
            workspace.id, 10_000_000, f"fund-{wid}", provenance=CreditProvenance.system_grant()
        )
    return store, request.node.workspace_ids


def test_daily_cap_is_shared_across_owned_workspaces(backend: Any) -> None:
    store, ids = backend
    when = dt.datetime(2026, 9, 5, tzinfo=dt.UTC)
    assert (
        store.transfer_workspace_credits(
            ids["a1"], ids["b"], 2_000_000, "one", daily_cap_microdollars=3_000_000, now=when
        )[0]
        == "accepted"
    )
    assert store.transfer_workspace_credits(
        ids["a2"], ids["b"], 2_000_000, "two", daily_cap_microdollars=3_000_000, now=when
    ) == ("daily_limit", None)
    assert store.list_credit_movements(ids["a2"], kinds=["user_transfer_out"]) == []
    assert live_credit_summary(ids["a2"], store=store)["available"] == 10_000_000
    assert (
        store.transfer_workspace_credits(
            ids["a2"],
            ids["b"],
            2_000_000,
            "two",
            daily_cap_microdollars=3_000_000,
            now=when + dt.timedelta(days=1),
        )[0]
        == "accepted"
    )


@pytest.mark.parametrize("changed", [{"amount": "2"}, {"recipient_username": "carol"}])
def test_mismatched_replay_is_409_on_every_backend(
    backend: Any, monkeypatch: pytest.MonkeyPatch, changed: dict[str, str]
) -> None:
    store, ids = backend
    monkeypatch.setattr(credit_transfers, "STORE", store)
    # Postgres intentionally disables the endpoint until these lookups ship.
    # Supply only identity lookups; execute its actual money transaction.
    monkeypatch.setattr(type(store), "supports_user_credit_transfers", lambda self: True)
    monkeypatch.setattr(
        type(store), "find_user_by_username", lambda self, name, **kwargs: self.get_user(name)
    )
    monkeypatch.setattr(
        type(store),
        "list_workspaces_for_user",
        lambda self, uid: [self.get_workspace(ids[{"alice": "a1", "bob": "b", "carol": "c"}[uid]])],
    )
    principal = Principal(
        user=store.get_user("alice"),
        workspace=store.get_workspace(ids["a1"]),
        api_key=None,
        is_management=True,
        scopes=frozenset(),
    )
    body = {"recipient_username": "bob", "amount": "1", "idempotency_key": "same"}
    first, duplicate = credit_transfers.execute_credit_transfer(
        principal, CreditTransferRequest(**body), Settings()
    )
    assert not duplicate
    repeated, duplicate = credit_transfers.execute_credit_transfer(
        principal, CreditTransferRequest(**body), Settings()
    )
    assert duplicate and repeated == first
    with pytest.raises(HTTPException) as error:
        credit_transfers.execute_credit_transfer(
            principal, CreditTransferRequest(**(body | changed)), Settings()
        )
    assert error.value.status_code == 409
    assert live_credit_summary(ids["a1"], store=store)["available"] == 9_000_000
    assert len(store.list_credit_movements(ids["a1"], kinds=["user_transfer_out"])) == 1


def test_postgres_endpoint_reports_unsupported(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_credit_transfers import _headers, _setup_sender_and_recipient

    _setup_sender_and_recipient()
    monkeypatch.setattr(credit_transfers, "STORE", postgres_store_on(sqlite_postgres_conn()))
    response = client.post(
        "/v1/credits/transfers",
        headers=_headers("alice"),
        json={"recipient_username": "bob", "amount": "1"},
    )
    assert response.status_code == 501


def test_batch_history_resolves_missing_and_existing_users(backend: Any) -> None:
    store, ids = backend
    assert store.workspace_owner_usernames([ids["a1"], ids["a2"], ids["b"], "missing"]) == {
        ids["a1"]: "alice",
        ids["a2"]: "alice",
        ids["b"]: "bob",
        "missing": None,
    }


def test_refused_transfers_release_claim_and_preserve_reserved_money(backend: Any) -> None:
    store, ids = backend
    when = dt.datetime(2026, 9, 5, tzinfo=dt.UTC)
    release_hold = reserve_for_transfer(store, ids["a1"], 9_000_000)
    assert store.transfer_workspace_credits(
        ids["a1"], ids["b"], 2_000_000, "retry", daily_cap_microdollars=3_000_000, now=when
    ) == ("insufficient", None)
    assert store.list_credit_movements(ids["a1"], kinds=["user_transfer_out"]) == []
    release_hold()
    assert (
        store.transfer_workspace_credits(
            ids["a1"], ids["b"], 2_000_000, "retry", daily_cap_microdollars=3_000_000, now=when
        )[0]
        == "accepted"
    )
    assert (
        store.transfer_workspace_credits(
            ids["a1"], ids["b"], 2_000_000, "retry", daily_cap_microdollars=3_000_000, now=when
        )[0]
        == "duplicate"
    )
    assert store.transfer_workspace_credits(
        ids["a1"], ids["b"], 2_000_000, "cap", daily_cap_microdollars=3_000_000, now=when
    ) == ("daily_limit", None)
    assert len(store.list_credit_movements(ids["a1"], kinds=["user_transfer_out"])) == 1
    assert (
        store.transfer_workspace_credits(
            ids["a1"],
            ids["b"],
            2_000_000,
            "cap",
            daily_cap_microdollars=3_000_000,
            now=when + dt.timedelta(days=1),
        )[0]
        == "accepted"
    )


@pytest.mark.parametrize("paused", ["a1", "b"])
def test_pause_committed_after_route_validation_refuses_transfer(
    backend: Any, monkeypatch: pytest.MonkeyPatch, paused: str,
) -> None:
    store, ids = backend
    monkeypatch.setattr(credit_transfers, "STORE", store)
    monkeypatch.setattr(type(store), "supports_user_credit_transfers", lambda self: True)
    monkeypatch.setattr(type(store), "find_user_by_username", lambda self, name, **kwargs: self.get_user(name))
    monkeypatch.setattr(type(store), "list_workspaces_for_user",
                        lambda self, uid: [self.get_workspace(ids[{"alice": "a1", "bob": "b"}[uid]])])
    original = type(store).transfer_workspace_credits

    def pause_then_transfer(self: Any, *args: Any, **kwargs: Any) -> Any:
        # The route has finished both workspace checks; commit the pause now.
        self.update_workspace(ids[paused], billing_paused=True)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(store), "transfer_workspace_credits", pause_then_transfer)
    principal = Principal(user=store.get_user("alice"), workspace=store.get_workspace(ids["a1"]),
                          api_key=None, is_management=True, scopes=frozenset())
    with pytest.raises(HTTPException) as error:
        credit_transfers.execute_credit_transfer(principal, CreditTransferRequest(
            recipient_username="bob", amount="1", idempotency_key="pause-race"), Settings())
    assert error.value.status_code == 403
    for wid in (ids["a1"], ids["b"]):
        assert live_credit_summary(wid, store=store)["available"] == 10_000_000
        assert store.list_credit_movements(wid, kinds=["user_transfer_out", "user_transfer_in"]) == []


def _until_one_waits_for(
    dsn: str,
    backend_pid: int,
    peer_pid: Callable[[], int | None],
    *,
    unless: threading.Event,
) -> None:
    """Return once the peer connection waits for a lock this one holds, or the event is set."""
    deadline = time.monotonic() + GUARD
    with psycopg.connect(dsn, autocommit=True) as watcher:
        while not unless.is_set():
            waiting_pid = peer_pid()
            if waiting_pid is not None and watcher.execute(
                "SELECT 1 FROM pg_stat_activity "
                "WHERE pid = %s AND %s = ANY(pg_blocking_pids(pid))",
                (waiting_pid, backend_pid),
            ).fetchone():
                return
            assert time.monotonic() < deadline, "the other transfer neither waited nor read the cap"


@pytest.fixture(autouse=True)
def _freeze_spanner_io(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_spanner_clock(monkeypatch)


def _freeze_backend_dt(monkeypatch: pytest.MonkeyPatch, backend_name: str, when: dt.datetime) -> None:
    real_datetime = dt.datetime

    class _FrozenDateTimeMeta(type):
        def __instancecheck__(cls, instance: object) -> bool:
            return isinstance(instance, real_datetime)

        def __getattr__(cls, name: str) -> Any:
            return getattr(real_datetime, name)

    class _FrozenDateTime(metaclass=_FrozenDateTimeMeta):
        def __new__(cls, *args: Any, **kwargs: Any) -> Any:
            return real_datetime(*args, **kwargs)

        @staticmethod
        def now(tz: Any = None) -> dt.datetime:
            return when.astimezone(tz) if tz is not None else when.replace(tzinfo=None)

    from trusted_router import storage as storage_mod
    from trusted_router import storage_gcp as gcp_mod
    from trusted_router import storage_postgres as pg_mod

    target = {"memory": storage_mod, "postgres": pg_mod, "spanner": gcp_mod}[backend_name]
    monkeypatch.setattr(target, "dt", SimpleNamespace(**{**vars(dt), "datetime": _FrozenDateTime}))


def test_daily_cap_uses_backend_clock_when_now_is_omitted(
    backend: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, ids = backend
    when = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
    name = (
        "memory"
        if isinstance(store, InMemoryStore)
        else "postgres"
        if isinstance(store, PostgresStore)
        else "spanner"
    )
    _freeze_backend_dt(monkeypatch, name, when)
    outcome, movement = store.transfer_workspace_credits(
        ids["a1"], ids["b"], 2_000_000, "default-now-one", daily_cap_microdollars=3_000_000,
    )
    assert outcome == "accepted" and movement is not None
    assert movement.created_at == "2026-12-15T12:00:00Z"
    assert store.transfer_workspace_credits(
        ids["a2"], ids["b"], 2_000_000, "default-now-two", daily_cap_microdollars=3_000_000,
    ) == ("daily_limit", None)


@pytest.mark.parametrize("backend_name", ["memory", "postgres", "spanner"])
@pytest.mark.parametrize("pass_now", [True, False])
def test_daily_cap_races_across_owned_workspaces(
    backend_name: str, pass_now: bool,
) -> None:
    dsn = ""
    # Undone in reverse: the store's close, then its schema's drop, which is
    # tried even when the close raises.
    cleanup = contextlib.ExitStack()
    try:
        if backend_name == "memory":
            store: Any = InMemoryStore()
        elif backend_name == "spanner":
            store, _ = make_fake_store()
        else:
            dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN") or ""
            if not dsn:
                pytest.skip("concurrent Postgres transactions need TR_CONFORMANCE_POSTGRES_DSN")
            # Its own schema. Another test's schema setup on the shared server
            # (ALTER TABLE ... IF NOT EXISTS) takes its table's lock even when
            # nothing changes; queued behind this test's open transaction, it
            # would hold the other transfer behind it, which then never waits
            # on this one.
            schema_name = f"race_{uuid.uuid4().hex}"
            private_schema = psycopg.sql.Identifier(schema_name)
            server_dsn = dsn

            def drop_schema() -> None:
                with psycopg.connect(server_dsn, autocommit=True) as admin:
                    admin.execute(psycopg.sql.SQL("DROP SCHEMA {} CASCADE").format(private_schema))

            with psycopg.connect(server_dsn, autocommit=True) as admin:
                admin.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(private_schema))
                cleanup.callback(drop_schema)  # before the close, which can fail too
            dsn = make_conninfo(server_dsn, options=f"-c search_path={schema_name}")
            store = PostgresStore(dsn)
            cleanup.callback(store.close)
            store.apply_schema()
        unique = uuid.uuid4().hex
        when = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)
        alice = store.ensure_user(f"race-alice-{unique}@example.com", trial_credit_microdollars=0)
        bob = store.ensure_user(f"race-bob-{unique}@example.com", trial_credit_microdollars=0)
        senders = [store.create_workspace(alice.id, str(i), trial_credit_microdollars=0).id for i in range(2)]
        recipients = [store.create_workspace(bob.id, str(i), trial_credit_microdollars=0).id for i in range(2)]
        for wid in senders:
            store.credit_workspace_once(wid, 10_000_000, f"fund-{wid}")
        start = threading.Barrier(2)
        observed = threading.Event()
        read_lock = threading.Lock()
        readers: set[int] = set()
        transfer_threads: set[int] = set()
        pids: dict[int, int] = {}
        watched_lock: WatchingLock | None = None

        def peer_pid_for(caller_tid: int) -> int | None:
            with read_lock:
                for tid, pid in pids.items():
                    if tid != caller_tid and tid in transfer_threads:
                        return pid
            return None

        def after_cap_read(tx: Any = None) -> None:
            # Hold the first snapshot before debit so an unprotected second
            # transaction can read the same usage. Correct locks serialize this;
            # Spanner instead lets both read and aborts/retries a stale transaction.
            caller_tid = threading.get_ident()
            with read_lock:
                readers.add(caller_tid)
                if len(readers) == 2:
                    observed.set()
            if backend_name == "postgres":
                # Postgres serializes via row locks inside the server, outside Python:
                # wait for the second transfer's own backend PID to block on this one.
                _until_one_waits_for(
                    dsn,
                    tx.info.backend_pid,
                    lambda: peer_pid_for(caller_tid),
                    unless=observed,
                )
            else:
                assert observed.wait(timeout=GUARD)

        with pytest.MonkeyPatch.context() as mp:
            if not pass_now:
                _freeze_backend_dt(mp, backend_name, when)
            if backend_name == "memory":
                watched_lock = WatchingLock(store._lock, observed.set)
                store._lock = watched_lock

                class Counter(dict):
                    def get(self, key: Any, default: Any = None) -> Any:
                        value = super().get(key, default)
                        with read_lock:
                            is_transfer = threading.get_ident() in transfer_threads
                        if is_transfer:
                            after_cap_read()
                        return value
                store.user_transfer_daily = Counter()
            else:
                if backend_name == "postgres":
                    original_run = type(store)._run_transaction

                    def run_tx(self: Any, operation: Any) -> Any:
                        if self is not store:
                            return original_run(self, operation)

                        def wrapped(conn: Any) -> Any:
                            tid = threading.get_ident()
                            with read_lock:
                                if tid in transfer_threads:
                                    pids[tid] = conn.info.backend_pid
                            return operation(conn)

                        return original_run(self, wrapped)

                    mp.setattr(type(store), "_run_transaction", run_tx)
                original = type(store)._read_entity_tx

                def read(self: Any, tx: Any, kind: str, *args: Any, **kwargs: Any) -> Any:
                    value = original(self, tx, kind, *args, **kwargs)
                    if self is store and kind == "user_transfer_daily":
                        with read_lock:
                            is_transfer = threading.get_ident() in transfer_threads
                        if is_transfer:
                            after_cap_read(tx)
                    return value
                mp.setattr(type(store), "_read_entity_tx", read)

            def send(i: int) -> str:
                tid = threading.get_ident()
                with read_lock:
                    transfer_threads.add(tid)
                try:
                    start.wait(timeout=GUARD)
                    extra = {"now": when} if pass_now else {}
                    return store.transfer_workspace_credits(
                        senders[i],
                        recipients[i],
                        2_000_000,
                        f"race-{unique}-{i}",
                        daily_cap_microdollars=3_000_000,
                        **extra,
                    )[0]
                except BaseException:
                    start.abort()
                    observed.set()
                    raise
                finally:
                    with read_lock:
                        transfer_threads.discard(tid)
                        pids.pop(tid, None)

            with ThreadPoolExecutor(max_workers=2) as executor:
                outcomes = list(executor.map(send, range(2)))
        if watched_lock is not None:
            assert watched_lock.timeouts == []
        assert sorted(outcomes) == ["accepted", "daily_limit"]
        movements = [
            movement
            for wid in senders
            for movement in store.list_credit_movements(wid, kinds=["user_transfer_out"])
        ]
        assert len(movements) == 1
        assert movements[0].created_at == "2026-12-15T12:00:00Z"
        assert sum(live_credit_summary(wid, store=store)["available"] for wid in senders) == 18_000_000
        assert sum(live_credit_summary(wid, store=store)["available"] for wid in recipients) == 2_000_000
    finally:
        cleanup.close()


@pytest.mark.parametrize("backend_name", ["memory", "postgres", "spanner"])
def test_recipient_lookup_has_identical_read_shape(
    backend_name: str, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observe actual dictionary/SQL reads, not mocked Store lookup calls."""
    reads: list[tuple[str, str, str]] = []

    class ReadLog(dict):
        def __init__(self, kind: str, values: dict) -> None:
            super().__init__(values)
            self.kind = kind

        def get(self, key: Any, default: Any = None) -> Any:
            reads.append(("get", self.kind, key))
            return super().get(key, default)

    sender = User(id="sender-id", email="alice@example.com", username="alice",
                  identity_status="approved")
    recipient = User(id="recipient-id", email="bob@example.com", username="bob")
    workspace = Workspace(id="sender-workspace", name="Sender", owner_user_id=sender.id)
    if backend_name == "memory":
        store: Any = InMemoryStore()
        store.users = ReadLog("user", {sender.id: sender, recipient.id: recipient})
        store.user_ids_by_username = ReadLog("username_user", {"bob": recipient.id})
    elif backend_name == "postgres":
        # Requests run serially, but FastAPI dispatches them to a worker thread.
        conn = sqlite_postgres_conn(check_same_thread=False)
        store = postgres_store_on(conn)
        for user in (sender, recipient):
            store._run_transaction(
                lambda tx, user=user: store._write_entity_tx(tx, "user", user.id, user)
            )
        store._run_transaction(lambda tx: store._write_entity_tx(
            tx, "username_user", "bob", {"user_id": recipient.id}))
    else:
        store, db = make_fake_store()
        for user in (sender, recipient):
            store._run_in_transaction(
                lambda tx, user=user: store._write_entity_tx(tx, "user", user.id, user)
            )
        store._run_in_transaction(lambda tx: store._write_entity_tx(
            tx, "username_user", "bob", {"user_id": recipient.id}))

    principal = Principal(user=sender, workspace=workspace, api_key=None,
                          is_management=True, scopes=frozenset())
    monkeypatch.setattr(credit_transfers, "STORE", store)
    monkeypatch.setattr(credit_transfers, "principal_from_request", lambda *_: principal)
    # Exercise the real Postgres lookup while its unrelated workspace support
    # remains disabled in production (covered by the 501 test above).
    monkeypatch.setattr(type(store), "supports_user_credit_transfers", lambda self: True)
    attempts = []
    for username in ("unknown", "bob"):
        reads.clear()
        if backend_name == "postgres":
            conn.statements.clear()
        elif backend_name == "spanner":
            db.snapshot_sql.clear()
            db.snapshot_sql_params.clear()
        response = client.post("/v1/credits/transfers", json={
            "recipient_username": username, "amount": "1"})
        if backend_name == "postgres":
            reads.extend((sql, params[0], params[1]) for sql, params in conn.statements)
        elif backend_name == "spanner":
            reads.extend((sql, params["kind"], params["id"])
                         for sql, params in zip(db.snapshot_sql, db.snapshot_sql_params, strict=True))
        attempts.append((response, list(reads)))

    missing, unverified = attempts
    assert missing[0].status_code == unverified[0].status_code == 404
    assert missing[0].content == unverified[0].content
    # Assert the miss first: reverting equalization must expose exactly one read.
    assert len(missing[1]) == 2, missing[1]
    assert len(unverified[1]) == 2, unverified[1]
    assert [(sql, kind) for sql, kind, _ in missing[1]] == [
        (sql, kind) for sql, kind, _ in unverified[1]]
    assert [(kind, key) for _, kind, key in missing[1]] == [
        ("username_user", "unknown"), ("user", sender.id)]
    assert [(kind, key) for _, kind, key in unverified[1]] == [
        ("username_user", "bob"), ("user", recipient.id)]
