"""Behavioral pins for the reviewed exceptions to the limit-column check.

The writer inventory's backstop (tests/key_limit_writers.py) counts any scope
that holds the key-limit table, a limit column and a write as writing every
limit column, whatever the parser reads; a scope that writes no limit column
is listed in tests/test_key_limit_writer_inventory.py LIMIT_COLUMN_EXCEPTIONS,
pinned to a fingerprint of its reviewed source, and proven here by running it:
every statement it sends, and every mutation it makes, is captured and holds
no limit column (or, for the reshard and the escrow rebalance, holds them
only through the chokepoint).
"""

from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fakes.spanner import _ParamTypes
from tests.key_limit_writers import (
    LIMIT_COLUMNS,
    ROOT,
    _statements,
    _strip_comments,
    names_table,
    sql_tokens,
    written_columns,
)


def _vector_script(name: str) -> Any:
    """Import one of scripts/fastpath's vector generators, putting back what
    loading one changes for its own process, so the tests that run after it
    in this worker see none of it:
    - os.environ: each deletes every TR_* variable (the post-cutover job's
      lifecycle clock, TR_LIFECYCLE_CLOCK_OVERRIDE, among them);
    - sys.path: each puts the repository and its src in front;
    - any attribute of a trusted_router module already loaded that the
      import replaces: authorize_vectors sets gateway_timing.perf_counter
      to a constant (loaded first, so its own is put back)."""
    importlib.import_module("trusted_router.gateway_timing")
    environment, path = dict(os.environ), list(sys.path)
    modules = [(module, dict(vars(module))) for loaded, module in list(sys.modules.items())
               if module is not None and (loaded == "trusted_router" or loaded.startswith("trusted_router."))]
    try:
        return importlib.import_module(name)
    finally:
        os.environ.clear()
        os.environ.update(environment)
        sys.path[:] = path
        for module, attributes in modules:
            for attribute, value in attributes.items():
                if getattr(module, attribute, None) is not value:
                    setattr(module, attribute, value)


def test_loading_a_vector_script_keeps_this_process_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Loading a vector generator for a pin below leaves os.environ,
    sys.path and the modules it patches as they were. Imported plainly, it
    dropped the lifecycle clock override for the rest of the worker (the
    post-cutover job's date-dependent tests there failed), left
    gateway_timing.perf_counter a constant, and put the repository on
    sys.path again."""
    from trusted_router import gateway_timing

    monkeypatch.setenv("TR_LIFECYCLE_CLOCK_OVERRIDE", "2027-05-01T00:00:00Z")
    perf_counter, path = gateway_timing.perf_counter, list(sys.path)
    for name in ("scripts.fastpath.authorize_vectors", "scripts.fastpath.key_window_vectors"):
        monkeypatch.delitem(sys.modules, name, raising=False)
        _vector_script(name)
        assert os.environ.get("TR_LIFECYCLE_CLOCK_OVERRIDE") == "2027-05-01T00:00:00Z", name
        assert gateway_timing.perf_counter is perf_counter, name
        assert sys.path == path, name
    # And in a fresh process, where nothing loaded gateway_timing before the script.
    fresh = ("import sys, time\nsys.path.insert(0, '.')\n"
             "from tests.test_key_limit_writer_exceptions import _vector_script\n"
             "_vector_script('scripts.fastpath.authorize_vectors')\n"
             "from trusted_router import gateway_timing\nassert gateway_timing.perf_counter is time.perf_counter\n")
    subprocess.run([sys.executable, "-c", fresh], check=True, cwd=ROOT, capture_output=True, timeout=600)  # noqa: S603


def _assert_writes_no_limit(statements: list[str]) -> None:
    assert statements
    for sql in statements:
        columns = written_columns(sql)
        assert columns is not None, sql
        assert not columns & LIMIT_COLUMNS, (sql, columns)


class _Capture:
    """A transaction or connection that records every statement and mutation."""

    def __init__(self, *, count: int = 1, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.statements: list[str] = []
        self.mutations: list[tuple[str, tuple[str, ...]]] = []
        self.count = count
        self.rows = rows or []

    def execute_update(self, sql: str, *args: Any, **kwargs: Any) -> int:
        self.statements.append(sql)
        return self.count

    def execute_sql(self, sql: str, *args: Any, **kwargs: Any) -> list[tuple[Any, ...]]:
        self.statements.append(sql)
        return list(self.rows)

    def batch_update(self, statements: list[Any], *args: Any, **kwargs: Any) -> tuple[Any, list[int]]:
        self.statements += [s[0] if isinstance(s, tuple) else s for s in statements]
        return None, [self.count] * len(statements)

    def _mutate(self, table: str, columns: Any, values: Any) -> None:
        self.mutations.append((table, tuple(columns)))

    insert = update = insert_or_update = replace = _mutate


# --- storage_gcp_counter_dml ------------------------------------------------


@pytest.mark.parametrize("is_byok", [False, True])
@pytest.mark.parametrize("exclusive", [False, True])
def test_the_key_reserve_statement_assigns_reserved_only(is_byok: bool, exclusive: bool) -> None:
    from trusted_router.storage_gcp_counter_dml import reserve_key_statement

    sql, _params, _types = reserve_key_statement(_ParamTypes(), "kh", 5, is_byok=is_byok, exclusive=exclusive)
    assert written_columns(sql) == {"reserved"}


@pytest.mark.parametrize(("count", "rows"), [(1, []), (0, []), (0, [(None, True)]), (0, [(10, False)]),
                                             (0, [(10, True)])])
def test_the_key_reserve_writes_no_limit(count: int, rows: list[tuple[Any, ...]]) -> None:
    from trusted_router.storage_gcp_counter_dml import reserve_key

    for is_byok in (False, True):
        transaction = _Capture(count=count, rows=rows)
        reserve_key(transaction, _ParamTypes(), "kh", 5, is_byok=is_byok)
        _assert_writes_no_limit(transaction.statements)
        assert transaction.mutations == []


# --- Pool orders booked to the key (pool_budget) ----------------------------


_POOL_LOCKED_CELLS = frozenset(
    {"usage", "day_start", "day_usage", "week_start", "week_usage", "month_start", "month_usage"}
)


def test_the_pool_key_lock_assigns_each_cell_it_locks_to_itself() -> None:
    """Spanner locks cells: the lock covers every cell the Pool hold and
    settle read and rewrite (``SpannerStore._write_pool_counters_tx``), so
    neither has to upgrade a shared lock. Each is written back unchanged."""
    import re

    from trusted_router.storage_gcp_counter_dml import lock_key_row_statement

    sql, params, _types = lock_key_row_statement(_ParamTypes(), "kh", 3)
    assert sql.startswith("@{LOCK_SCANNED_RANGES=EXCLUSIVE} UPDATE tr_key_limit SET ")
    assert written_columns(sql) == _POOL_LOCKED_CELLS
    assignments = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0].split(",")
    assert len(assignments) == len(_POOL_LOCKED_CELLS)
    for assignment in assignments:
        assert re.fullmatch(r"\s*(\w+) = \1\s*", assignment), assignment
    assert params == {"kh": "kh", "shard": 3}


def test_the_pool_key_lock_covers_what_the_pool_write_rewrites() -> None:
    """The cells the Pool write-back assigns, apart from ``updated_at``
    (written, never read), are exactly the cells the lock covers."""
    import inspect

    from trusted_router.storage_gcp import SpannerStore

    source = inspect.getsource(SpannerStore._write_pool_counters_tx)
    sql = source.split('"UPDATE tr_key_limit SET ', 1)[1].split("WHERE", 1)[0]
    cells = {part.split("=", 1)[0].strip().strip('"') for part in sql.replace('"\n', "").split(",")}
    cells = {cell for cell in cells if cell}
    assert cells - {"updated_at"} == _POOL_LOCKED_CELLS


class _BatchCapture(_Capture):
    """A capture whose batch DML reports success, as Spanner's status does."""

    def batch_update(self, statements: list[Any], *args: Any, **kwargs: Any) -> tuple[Any, list[int]]:
        _status, counts = super().batch_update(statements)
        return SimpleNamespace(code=0, message="", details=()), counts


class _ShardRows(_BatchCapture):
    """A capture that answers each shard's read with that shard's own row
    and records the shard each statement names."""

    def __init__(self, rows: dict[int, tuple[Any, ...]]) -> None:
        super().__init__()
        self.by_shard = rows
        self.locked: list[tuple[str, int]] = []
        self.read: list[int] = []

    def batch_update(self, statements: list[Any], *args: Any, **kwargs: Any) -> tuple[Any, list[int]]:
        self.locked += [(sql, params["shard"]) for sql, params, _types in statements]
        return super().batch_update(statements)

    def execute_sql(self, sql: str, *args: Any, **kwargs: Any) -> list[tuple[Any, ...]]:
        self.statements.append(sql)
        shard = kwargs["params"]["shard"]
        self.read.append(shard)
        return [self.by_shard[shard]] if shard in self.by_shard else []


def test_the_pool_key_counter_read_locks_and_reads_only() -> None:
    from trusted_router.storage_gcp import SpannerStore

    def row(shard: int, cap: int) -> tuple[Any, ...]:
        return (shard, cap, 0, 0, 0, True, None, 0, None, 0, None, 0)

    transaction = _ShardRows({0: row(0, 10), 2: row(2, 30)})
    store = SimpleNamespace(_param_types=_ParamTypes())
    counters = SpannerStore._pool_counters_tx(store, transaction, "kh", [0, 1, 2])  # type: ignore[arg-type]
    # Each shard locked once, exclusively, in shard order, before any read;
    # each read once; a missing row is simply absent.
    assert [shard for _sql, shard in transaction.locked] == [0, 1, 2]
    assert all(sql.startswith("@{LOCK_SCANNED_RANGES=EXCLUSIVE} ") for sql, _shard in transaction.locked)
    assert transaction.read == [0, 1, 2]
    assert [(counter.shard, counter.cap) for counter in counters] == [(0, 10), (2, 30)]
    assert [written_columns(sql) for sql in transaction.statements] == [set(_POOL_LOCKED_CELLS)] * 3 + [set()] * 3
    assert transaction.mutations == []


# --- storage_gcp_strict_budget -----------------------------------------------


class _StrictCapture(_Capture):
    """The hold answers with the row it wrote; one that matched no row, with none."""

    def execute_sql(self, sql: str, *args: Any, **kwargs: Any) -> list[tuple[Any, ...]]:
        rows = super().execute_sql(sql, *args, **kwargs)
        return rows if self.count or "UPDATE" not in sql else []


@pytest.mark.parametrize("count", [0, 1])
@pytest.mark.parametrize("is_byok", [False, True])
@pytest.mark.parametrize("enforce_windows", [False, True])
def test_the_strict_reserve_writes_no_limit(count: int, is_byok: bool, enforce_windows: bool) -> None:
    from trusted_router.storage_gcp_strict_budget import reserve_strict_key

    row = (True, 5 * count, 10, 0, None, 20, 0, None, 30, 0, None)
    transaction = _StrictCapture(count=count, rows=[row])
    reserve_strict_key(transaction, _ParamTypes(), "kh", 5, is_byok=is_byok, enforce_windows=enforce_windows)
    _assert_writes_no_limit(transaction.statements)
    # The hold, and only when it is refused the read that says why.
    assert ["UPDATE tr_key_limit" in sql for sql in transaction.statements] == [True] + [False] * (1 - count)
    assert transaction.mutations == []


# --- storage_postgres --------------------------------------------------------


def _postgres_row(*, limit: int | None, strict: bool, alert_only: bool = False) -> tuple[Any, ...]:
    return (limit, 0, 0, 0, True, 10, 20, 30, 0, None, 0, None, 0, None,
            "true" if alert_only else "false", "true" if strict else "false")


@pytest.mark.parametrize(("limit", "strict", "alert_only"), [
    (10_000_000, False, False), (None, True, False), (10_000_000, True, False), (None, True, True)])
def test_the_postgres_reserve_writes_no_limit(monkeypatch: pytest.MonkeyPatch, limit: int | None, strict: bool,
                                              alert_only: bool) -> None:
    from trusted_router.storage_postgres import PostgresStore

    statements: list[str] = []
    row = _postgres_row(limit=limit, strict=strict, alert_only=alert_only)

    class Result:
        rowcount = 1

        def fetchone(self) -> tuple[Any, ...]:
            return row

    class Connection:
        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Result:
            statements.append(sql)
            return Result()

    store = PostgresStore.__new__(PostgresStore)
    store._supports_statement_timeout = True
    monkeypatch.setattr(PostgresStore, "_run_transaction", lambda _self, operation: operation(Connection()))
    store.reserve_key_limit("kh-pg", 1, usage_type="Credits")
    _assert_writes_no_limit([sql for sql in statements if names_table(sql)])
    assert any(sql.lstrip().upper().startswith("UPDATE TR_KEY_LIMIT") for sql in statements)


# --- storage_gcp_key_shard_admin ---------------------------------------------


def test_the_key_reshard_writes_limits_only_through_the_chokepoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every tr_key_limit write naming a limit column is made inside
    storage_gcp_key_limit_mirror.write_key_limit_rows; the reshard's own
    writes (shard deletes, the entity) name none."""
    from tests.fakes import spanner as fake
    from tests.fakes.spanner import make_fake_store
    from trusted_router import storage_gcp_key_shard_admin as admin
    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
    from trusted_router.storage_models import CreditAccount, Workspace

    inside = [False]
    writes: list[tuple[str, tuple[str, ...], bool]] = []
    real_chokepoint = admin.write_key_limit_rows

    def chokepoint(*args: Any, **kwargs: Any) -> None:
        inside[0] = True
        try:
            real_chokepoint(*args, **kwargs)
        finally:
            inside[0] = False

    def recording(method: Any) -> Any:
        def record(self: Any, *, table: str, columns: Any, values: Any) -> Any:
            writes.append((table, tuple(columns), inside[0]))
            return method(self, table=table, columns=columns, values=values)
        return record

    monkeypatch.setattr(admin, "write_key_limit_rows", chokepoint)
    for name in ("insert", "update", "insert_or_update"):
        monkeypatch.setattr(fake._FakeTransaction, name, recording(getattr(fake._FakeTransaction, name)))

    store, database = make_fake_store()
    store._write_entity("workspace", "ws-reshard", Workspace(
        id="ws-reshard", name="w", owner_user_id="owner", billing_paused=True))
    store._write_entity("credit", "ws-reshard", CreditAccount(workspace_id="ws-reshard"))
    database.typed.setdefault(CREDIT_BALANCE_TABLE, {})[("ws-reshard", 0)] = {
        "workspace_id": "ws-reshard", "shard": 0, "total_credits": 1_000_000, "total_usage": 0,
        "reserved": 0, "source_updated_at": None, "updated_at": None,
    }
    _raw, key = store.api_keys.create(workspace_id="ws-reshard", name="k", creator_user_id=None,
                                      limit_microdollars=9_000_000, limit_daily_microdollars=1_000_000)
    writes.clear()
    status = admin.reshard_key_usage(store, key.hash, 2, apply=True)
    assert status.applied, status.reasons
    limit_writes = [(table, inside) for table, columns, inside in writes
                    if table == "tr_key_limit" and set(columns) & LIMIT_COLUMNS]
    assert limit_writes, "the reshard partitions the key's limits"
    assert all(inside for _table, inside in limit_writes)


# --- storage_gcp_key_escrow --------------------------------------------------


def test_the_key_escrow_moves_limits_only_through_the_chokepoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """rebalance_key_limit_headroom, judged with the functions nested in it
    (read_counters reads limit_micro; txn writes): a capped key's shard
    limits are written only inside write_key_limit_rows, their sum kept, and
    a key with any shard's limit unset (a limitless key) gets no write."""
    import copy

    import trusted_router.storage_gcp_key_escrow as escrow
    from tests.fakes import spanner as fake
    from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE

    inside = [False]
    writes: list[tuple[str, tuple[str, ...], bool]] = []
    real_chokepoint = escrow.write_key_limit_rows

    def chokepoint(*args: Any, **kwargs: Any) -> None:
        inside[0] = True
        try:
            real_chokepoint(*args, **kwargs)
        finally:
            inside[0] = False

    def recording(method: Any) -> Any:
        def record(self: Any, *, table: str, columns: Any, values: Any) -> Any:
            writes.append((table, tuple(columns), inside[0]))
            return method(self, table=table, columns=columns, values=values)
        return record

    monkeypatch.setattr(escrow, "write_key_limit_rows", chokepoint)
    for name in ("insert", "update", "insert_or_update", "replace"):
        if hasattr(fake._FakeTransaction, name):
            monkeypatch.setattr(fake._FakeTransaction, name, recording(getattr(fake._FakeTransaction, name)))

    def seeded(limits: list[int | None]) -> fake.FakeSpannerDatabase:
        database = fake.FakeSpannerDatabase()
        database.typed[KEY_LIMIT_TABLE] = {
            ("key", shard): {"key_hash": "key", "shard": shard, "limit_micro": limit, "usage": 0,
                             "byok_usage": 0, "reserved": 0, "include_byok": True}
            for shard, limit in enumerate(limits)
        }
        return database

    def rebalance(database: fake.FakeSpannerDatabase) -> bool:
        return escrow.rebalance_key_limit_headroom(database, _ParamTypes, key_hash="key", shard_count=4,
                                                   estimate=4, preferred_shard=0)

    capped = seeded([5, 3, 4, 4])
    assert rebalance(capped)
    limit_writes = [inside for table, columns, inside in writes
                    if table == KEY_LIMIT_TABLE and set(columns) & LIMIT_COLUMNS]
    assert limit_writes and all(limit_writes)
    assert sum(row["limit_micro"] for row in capped.typed[KEY_LIMIT_TABLE].values()) == 16
    writes.clear()
    limitless = seeded([None, None, None, None])
    before = copy.deepcopy(limitless.typed)
    assert not rebalance(limitless)
    assert writes == [] and limitless.typed == before


# --- storage_gcp_speculation_shadow ------------------------------------------


def test_the_speculation_shadow_resolve_only_reads_tr_key_limit() -> None:
    """resolve reads the key's limit rows in a read-only snapshot, and its
    transaction writes only the shadow's own records."""
    import hashlib
    from contextlib import contextmanager

    from google.cloud.spanner_v1 import param_types

    from trusted_router.config import Settings
    from trusted_router.services import speculation_shadow as shadow
    from trusted_router.storage_gcp_speculation_shadow import SpannerSpeculationShadow

    key = SimpleNamespace(hash="k", workspace_id="w", lookup_hash="a" * 64, usage_shard_count=1,
                          disabled=False, management=False, scopes=[], app_id="", federated_home="",
                          budget_strict=False, expires_at=None, limit_microdollars=None,
                          limit_daily_microdollars=None, limit_weekly_microdollars=None,
                          limit_monthly_microdollars=None)
    credits: list[list[Any]] = [[0, 20_000_000, 0, 0, 2, None, [], 0, dt.datetime.fromtimestamp(1900, dt.UTC)]]
    events = [["payment", "stripe", 20_000_000, 0, "succeeded", 0, 0]]
    statements: list[str] = []

    class Snapshot:
        """Reads only: it has no method that writes."""

        def read(self, table: str, columns: Any, keys: Any) -> list[Any]:
            return []

        def execute_sql(self, sql: str, **kwargs: Any) -> list[Any]:
            statements.append(sql)
            if "tr_credit_balance" in sql:
                return credits
            if "tr_key_limit" in sql:
                return [[0, None, None, None, None]]
            return events

    @contextmanager
    def snapshot(**kwargs: Any) -> Any:
        yield Snapshot()

    backend = SimpleNamespace(
        _database=SimpleNamespace(snapshot=snapshot), _param_types=param_types,
        get_key_by_lookup_hash=lambda lookup: key,
        _read_entity_from=lambda snap, kind, pk, cls: {
            "api_key_lookup": {"key_id": "k"}, "api_key": key, "credit": SimpleNamespace(shard_count=1),
            "workspace": SimpleNamespace(id="w")}[kind])
    store = SpannerSpeculationShadow(backend, Settings(environment="test"))
    anchor = dict(coverage_version="audited-v1", source_ledger_digest=hashlib.sha256(shadow.canonical(events)).hexdigest(),
                  source_credits_micro=20_000_000, source_as_of=1990, source_expires_at=2100)
    store.read = lambda table, pk: anchor
    kinds: list[str] = []

    class Recorder:
        def get(self, kind: str, pk: Any) -> Any:
            kinds.append(kind)
            return None

        def put(self, kind: str, pk: Any, value: Any) -> None:
            kinds.append(kind)

    store.transaction = lambda function: function(Recorder())
    store.resolve(key.lookup_hash, 2000)
    assert any(names_table(sql) for sql in statements)
    _assert_writes_no_limit(statements)
    assert set(kinds) <= {"paid", "scope"}


# --- scripts/backfill_leased_key_usage ---------------------------------------


def test_the_leased_usage_backfill_reads_key_counters_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """read_key_counters interpolates the key hash into a SELECT; the hash is
    checked against [A-Za-z0-9_-] first, so it cannot carry SQL."""
    import scripts.backfill_leased_key_usage as backfill

    seen: list[str] = []

    def recording_sql(sql: str, account: str) -> list[dict[str, int]]:
        seen.append(sql)
        return [{"usage": 0}]

    monkeypatch.setattr(backfill, "_sql", recording_sql)
    backfill.read_key_counters("kh_1", account="ops")
    _assert_writes_no_limit(seen)
    with pytest.raises(ValueError):
        backfill.read_key_counters("x'; UPDATE tr_key_limit SET limit_micro = 1 --", account="ops")
    assert len(seen) == 1


# --- review round 10: the table's name or a statement leaving its scope ------
#
# The escape rule counts a value naming the table that leaves its scope other
# than by an executor, a mutation or a followed helper as writing every
# limit column. Each scope below hands one on, and is run to show what it does.


def test_the_shard_expansion_reader_only_reads_tr_key_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """scripts/expand_billing_shards.Reader.plan gives the table's name to
    Reader.read, a Spanner read request. Run with a client that has only
    read and execute_sql (any other call fails), every request it makes is a
    read and its one statement is a SELECT."""
    from google.cloud.spanner_v1.types import ResultSet

    import scripts.expand_billing_shards as expand

    calls: list[tuple[str, Any]] = []

    class ReadOnlyClient:
        def read(self, *, request: dict[str, Any], timeout: float, retry: Any) -> Any:
            calls.append(("read", (request["table"], tuple(request["columns"]))))
            if request["table"] == "tr_entities":
                return ResultSet(rows=[[kind, entity, json.dumps({"owner_user_id": "owner"})]
                                       for kind, entity in request["key_set"]["keys"]])
            return ResultSet(rows=[])

        def execute_sql(self, *, request: dict[str, Any], timeout: float, retry: Any) -> Any:
            calls.append(("execute_sql", request["sql"]))
            return ResultSet(rows=[["ws"]])

    plans: list[tuple[Any, ...]] = []

    def plan(*args: Any, **kwargs: Any) -> dict[str, Any]:
        plans.append(args)
        return {"changed": False}

    monkeypatch.setattr(expand, "make_plan", plan)
    reader = expand.Reader(ReadOnlyClient(), "session", {"id": b"tx"}, expand.time.monotonic() + 10)
    reader.plan("ws", "kh", 2)
    assert ("read", ("tr_key_limit", expand.KEY_COLUMNS)) in calls and plans
    for kind, detail in calls:
        assert kind in ("read", "execute_sql")
        if kind == "execute_sql":
            assert written_columns(detail) == set(), detail


def test_the_authorize_vectors_record_only_reads_tr_key_limit() -> None:
    """scripts/fastpath/authorize_vectors.stored records the world the Go
    edge reads, the table's name a key of the in-memory fake's rows. Run on
    read-only mappings (any write raises), it reads a strict key's shard 0."""
    import types

    from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE

    vectors = _vector_script("scripts.fastpath.authorize_vectors")

    frozen = types.MappingProxyType
    limits = {"limit_micro": None, "day_limit_micro": None, "week_limit_micro": None, "month_limit_micro": None}
    database = SimpleNamespace(rows=frozen({}), typed=frozen({
        CREDIT_BALANCE_TABLE: frozen({("ws", 0): frozen({"shard": 0, "in_debt": False, "trust_tier": 0,
                                                         "trust_latched_at": None, "billing_pause_causes": ()})}),
        KEY_LIMIT_TABLE: frozen({("kh", 0): frozen(dict(limits, reserved=0))}),
    }))
    key = {"hash": "kh", "budget_strict": True, "disabled": False, "expires_at": None, "scopes": [],
           "federated_home": "", "app_id": "", "limit_microdollars": None, "budget_alert_only": False}
    world = {"key": key, "workspace": {"id": "ws", "billing_pause_causes": [], "federated_home": "",
                                       "deleted": False}}
    recorded = vectors.stored(database, world)
    assert recorded["key_limit_row"] == limits and "key_cap_rows" not in recorded
    # A capped key that is not strict: its rows, every shard, in the columns
    # the edge's cap check reads (docs/design/fast-admission-e2-soft-caps.md
    # section 7), read from the same read-only mappings.
    capped = SimpleNamespace(rows=frozen({}), typed=frozen({
        CREDIT_BALANCE_TABLE: database.typed[CREDIT_BALANCE_TABLE],
        KEY_LIMIT_TABLE: frozen({
            ("kh", 1): frozen({"limit_micro": 40, "usage": 7, "byok_usage": 0, "reserved": 3, "include_byok": True}),
            ("kh", 0): frozen({"limit_micro": 60, "usage": 0, "byok_usage": 5, "reserved": 0, "include_byok": True,
                               "day_limit_micro": 9, "day_usage": 2,
                               "day_start": dt.datetime(2026, 12, 2, tzinfo=dt.UTC)}),
            ("other", 0): frozen({"limit_micro": 1}),
        }),
    }))
    world = {"key": dict(key, budget_strict=False, limit_microdollars=100), "workspace": world["workspace"]}
    recorded = vectors.stored(capped, world)
    assert "key_limit_row" not in recorded
    rows = recorded["key_cap_rows"]
    assert [(row["shard"], row["limit_micro"], row["usage"], row["byok_usage"], row["reserved"]) for row in rows] == [
        (0, 60, 0, 5, 0), (1, 40, 7, 0, 3)]
    assert rows[0]["day_limit_micro"] == 9 and rows[0]["day_usage"] == 2 and rows[0]["day_start_us"] == 1796169600000000
    assert rows[1]["day_limit_micro"] is None and rows[1]["day_start_us"] is None


def test_the_orphan_replay_trace_check_only_reads() -> None:
    """scripts/deploy/replay_orphan_writes.key_traces returns the traces a
    target holds of a key, one labelled with the table's name. Run against a
    transaction that only answers execute_sql, every statement is a SELECT."""
    from scripts.deploy import replay_orphan_writes as replay

    statements: list[str] = []

    class ReadOnlyTransaction:
        def execute_sql(self, sql: str, **kwargs: Any) -> list[tuple[Any, ...]]:
            statements.append(sql)
            return [("{}",)]

    held, body = replay.key_traces(ReadOnlyTransaction(), "kh", {"lookup_hash": "lh", "workspace_id": "ws"})
    assert body == "{}" and "tr_key_limit rows" in held
    assert any(names_table(sql) for sql in statements)
    for sql in statements:
        assert written_columns(sql) == set(), sql


def test_the_missing_key_release_log_only_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """storage_gcp_authorize._log_missing_key_releases logs a message naming
    the table. Run with a recording logger, it only pops its warnings from
    the result and logs one line for each."""
    import trusted_router.storage_gcp_authorize as authorize

    lines: list[str] = []

    def warning(message: str, *args: Any, **kwargs: Any) -> None:
        lines.append(message % args)

    monkeypatch.setattr(authorize, "log", SimpleNamespace(warning=warning))
    result = {"missing_key_releases": [
        {"usage_unbooked": True, "key_hash": "k", "shard": 1, "actual_micro": 5, "book_to_byok": False},
        {"missing_shard": 2, "key_hash": "k", "actual_micro": 5},
        {"key_hash": "k", "hold_micro": 7},
    ], "reservation_id": "r"}
    authorize._log_missing_key_releases(result)
    assert result == {"reservation_id": "r"}
    assert len(lines) == 3 and "missing tr_key_limit row key_hash=k hold_micro=7" in lines[2]


_INCOMPLETE = "configured tr_key_limit usage shard set is incomplete"


def _api_key(**fields: Any) -> Any:
    from trusted_router.storage_models import ApiKey

    return ApiKey(hash="kh", salt="s", secret_hash="x",  # noqa: S106 - inert test fixture digest.
                  lookup_hash="lh", name="key", label="lbl", workspace_id="ws", creator_user_id=None, **fields)


class _ReadOnlySnapshot:
    """A snapshot that answers execute_sql with the rows given, and records
    the statements; it has no method that writes."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows
        self.statements: list[str] = []

    def execute_sql(self, sql: str, **kwargs: Any) -> list[tuple[Any, ...]]:
        self.statements.append(sql)
        return list(self.rows)


def _snapshot_database(snapshot: _ReadOnlySnapshot) -> Any:
    from contextlib import contextmanager

    @contextmanager
    def opened(**kwargs: Any) -> Any:
        yield snapshot

    return SimpleNamespace(snapshot=opened)


def test_the_key_mirror_rows_raise_a_message_naming_the_table() -> None:
    """storage_gcp_counters.key_limit_mirror_rows raises a message naming the
    table on an incomplete shard set; it builds rows the chokepoint writes
    and writes nothing itself."""
    from trusted_router.storage_gcp_counters import KEY_LIMIT_COLUMNS, key_limit_mirror_rows

    key = _api_key(usage_shard_count=2, limit_microdollars=10)
    with pytest.raises(RuntimeError, match=_INCOMPLETE):
        key_limit_mirror_rows("kh", key, None, usage_rows=[(0, 0, 0, 0)])
    rows = key_limit_mirror_rows("kh", key, None, usage_rows=[(0, 0, 0, 0), (1, 0, 0, 0)])
    assert [len(row) for row in rows] == [len(KEY_LIMIT_COLUMNS)] * 2


def test_the_key_usage_snapshot_raises_a_message_naming_the_table() -> None:
    """storage_key_usage.api_key_usage_snapshot sums rows it is given (it
    has no database to write) and raises a message naming the table on an
    incomplete set."""
    from trusted_router.storage_key_usage import api_key_usage_snapshot

    key = _api_key(usage_shard_count=2)
    with pytest.raises(RuntimeError, match=_INCOMPLETE):
        api_key_usage_snapshot(key, [(0, 1, 0, 0, 0, None, 0, None, 0, None)])
    snapshot = api_key_usage_snapshot(key, [(0, 1, 0, 0, 0, None, 0, None, 0, None),
                                            (1, 2, 0, 0, 0, None, 0, None, 0, None)])
    assert snapshot.usage_microdollars == 3


def test_the_key_window_decision_only_reads_and_raises_a_message() -> None:
    """storage_gcp_authorize.key_window_limit_decision reads the key's
    window rows in a snapshot (SELECTs only) and raises a message naming the
    table on an incomplete set."""
    from trusted_router.storage_gcp_authorize import key_window_limit_decision

    snapshot = _ReadOnlySnapshot([(0, 0, None, 0, None, 0, None)])
    with pytest.raises(RuntimeError, match=_INCOMPLETE):
        key_window_limit_decision(_snapshot_database(snapshot), _ParamTypes(), key_hash="kh", estimate=1,
                                  window_limits={"daily": 10}, shard_count=2)
    # The path past the error too (the database has only snapshot()).
    snapshot.rows = [(0, 0, None, 0, None, 0, None), (1, 0, None, 0, None, 0, None)]
    key_window_limit_decision(_snapshot_database(snapshot), _ParamTypes(), key_hash="kh", estimate=1,
                              window_limits={"daily": 10}, shard_count=2)
    assert len(snapshot.statements) == 2 and all(written_columns(sql) == set() for sql in snapshot.statements)


def test_the_typed_key_usage_only_reads_and_raises_a_message() -> None:
    """SpannerStore.typed_key_usage reads the key's rows in a snapshot
    (SELECTs only) and raises a message naming the table on an incomplete
    set."""
    from trusted_router.storage_gcp import SpannerStore

    snapshot = _ReadOnlySnapshot([(0, 0, 0, 0, 0, None, 0, None, 0, None)])
    store = SimpleNamespace(_param_types=_ParamTypes(), _database=_snapshot_database(snapshot),
                            _read_entity_from=lambda snap, kind, pk, cls: _api_key(usage_shard_count=2))
    with pytest.raises(RuntimeError, match=_INCOMPLETE):
        SpannerStore.typed_key_usage(store, "kh")
    # The path past the error too (the database has only snapshot()).
    snapshot.rows = [(0, 1, 0, 0, 0, None, 0, None, 0, None), (1, 2, 0, 0, 0, None, 0, None, 0, None)]
    usage = SpannerStore.typed_key_usage(store, "kh")
    assert usage is not None and usage["usage"] == 3
    assert len(snapshot.statements) == 2 and all(written_columns(sql) == set() for sql in snapshot.statements)


# --- review round 11: a value naming the table given to code it calls ---------


def test_the_authorize_vectors_world_is_built_in_the_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    """scripts/fastpath/authorize_vectors.build_world indexes the fake's
    rows with the table's name, and on purpose changes a strict key's
    mirrored limit behind the entity's back (a golden case): run, every
    change lands in the in-memory fake it makes, never a database."""
    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE

    vectors = _vector_script("scripts.fastpath.authorize_vectors")

    made: list[tuple[Any, Any]] = []
    real = vectors.make_fake_store

    def recording(**kwargs: Any) -> tuple[Any, Any]:
        made.append(real(**kwargs))
        return made[-1]

    monkeypatch.setattr(vectors, "make_fake_store", recording)
    world = vectors._merge(vectors.DEFAULT_WORLD, {"key": {"budget_strict": True}, "key_limit_row": {"limit_micro": 1}})
    _store, database = vectors.build_world(world, vectors.DEFAULT_POLICY)
    assert len(made) == 1 and database is made[0][1] and isinstance(database, FakeSpannerDatabase)
    assert any(row.get("limit_micro") == 1 for row in database.typed[KEY_LIMIT_TABLE].values())
    # A capped key with two usage shards (docs/design/fast-admission-e2-soft-caps.md
    # section 7): a row for each in the same fake, the cap split over them
    # by the store's own partition, and the case's change to shard 0's
    # counters; again never a database.
    world = vectors._merge(vectors.DEFAULT_WORLD, {
        "key": {"limit_microdollars": 10_000_000, "usage_shard_count": 2}, "key_limit_row": {"usage": 7},
    })
    _store, database = vectors.build_world(world, vectors.DEFAULT_POLICY)
    assert len(made) == 2 and database is made[1][1] and isinstance(database, FakeSpannerDatabase)
    rows = {shard: row for (_key, shard), row in database.typed[KEY_LIMIT_TABLE].items()}
    assert sorted(rows) == [0, 1] and [rows[shard]["limit_micro"] for shard in (0, 1)] == [5_000_000, 5_000_000]
    assert rows[0]["usage"] == 7 and rows[1]["usage"] == 0


def test_the_key_window_vectors_snapshot_only_answers_its_select() -> None:
    """scripts/fastpath/key_window_vectors._Snapshot compares the statement
    it is given with the SELECT it expects: a read-only test double that
    returns its rows, refuses any other statement, and has no method that
    writes."""
    vectors = _vector_script("scripts.fastpath.key_window_vectors")

    snapshot = vectors._Snapshot([(0, 1, None, 0, None, 0, None)])
    assert snapshot.execute_sql(vectors.SQL, params={"kh": "k", "shard_count": 1}, param_types={"kh": 0,
                                "shard_count": 0}) == [(0, 1, None, 0, None, 0, None)]
    with pytest.raises(AssertionError, match="UPDATE tr_key_limit"):
        snapshot.execute_sql("UPDATE tr_key_limit SET day_limit_micro = 1", params={"kh": "k", "shard_count": 1},
                             param_types={"kh": 0, "shard_count": 0})
    assert written_columns(vectors.SQL) == set()
    assert not any(hasattr(snapshot, name) for name in ("execute_update", "batch_update", "insert", "update"))


def test_the_key_cap_vectors_scratch_table_is_in_memory_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    """scripts/fastpath/key_cap_vectors._scratch_table makes an in-memory
    SQLite table of the key-limit table's name and inserts the case's one
    row, limit column included: a scratch copy the generator runs Python's
    own reserve statement on. Run with sqlite3.connect recorded: every
    database it opens is ":memory:", it holds the row given, and the
    statements reserve_key runs on it name the table and assign reserved
    alone, each on a fresh copy, so the case's row is never changed."""
    from trusted_router.storage_gcp_counter_dml import EXCLUSIVE_SCAN_HINT
    from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE

    vectors = _vector_script("scripts.fastpath.key_cap_vectors")

    opened: list[Any] = []
    real_connect = vectors.sqlite3.connect

    def connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(database)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(vectors.sqlite3, "connect", connect)
    row = {"shard": 0, "limit_micro": 100, "usage": 10, "byok_usage": 0, "reserved": 5, "include_byok": True}
    before = dict(row)
    connection = vectors._scratch_table(row)
    try:
        assert connection.execute(
            f"SELECT limit_micro, usage, reserved FROM {KEY_LIMIT_TABLE}",  # noqa: S608 - a constant table name
        ).fetchall() == [(100, 10, 5)]
    finally:
        connection.close()
    empty = vectors._scratch_table(None)
    try:
        assert empty.execute(f"SELECT COUNT(*) FROM {KEY_LIMIT_TABLE}").fetchall() == [(0,)]  # noqa: S608
    finally:
        empty.close()

    statements: list[str] = []
    real_run = vectors._RowTransaction._run

    def run(self: Any, sql: str, params: dict[str, Any]) -> Any:
        statements.append(sql.removeprefix(EXCLUSIVE_SCAN_HINT))
        return real_run(self, sql, params)

    monkeypatch.setattr(vectors._RowTransaction, "_run", run)
    transaction = vectors._RowTransaction(row)
    reserve = vectors.reserve_key
    assert reserve(transaction, vectors.PARAM_TYPES, vectors.SYNTHETIC_HASH, 85, is_byok=False, shard=0) == "accepted"
    assert reserve(transaction, vectors.PARAM_TYPES, vectors.SYNTHETIC_HASH, 86, is_byok=False, shard=0) == "insufficient"
    assert reserve(vectors._RowTransaction(None), vectors.PARAM_TYPES, vectors.SYNTHETIC_HASH, 1, is_byok=False,
                   shard=0) == "missing"
    assert len(statements) == 5 and all(names_table(sql) for sql in statements)
    assert sorted(len(written_columns(sql)) for sql in statements) == [0, 0, 1, 1, 1]
    for sql in statements:
        assert written_columns(sql) <= {"reserved"}, sql
    assert opened and all(database == ":memory:" for database in opened)
    assert row == before
    assert not any(hasattr(transaction, name) for name in ("insert", "update", "insert_or_update", "batch_update"))


def test_the_credit_stress_reads_only_its_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    """scripts/stress_credit_shards.run_stress reads the in-memory fake's
    rows by the table's name after a stress run: run small, it works on the
    fake its _seed makes, and the key's limits there are the ones it seeded."""
    import copy

    import scripts.stress_credit_shards as stress
    from tests.fakes.spanner import FakeSpannerDatabase
    from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE

    seeded: list[tuple[Any, Any, Any]] = []
    limits: list[dict[Any, Any]] = []
    real = stress._seed

    def recording(**kwargs: Any) -> tuple[Any, Any, Any]:
        seeded.append(real(**kwargs))
        database = seeded[-1][1]
        limits.append(copy.deepcopy({key: {c: row.get(c) for c in LIMIT_COLUMNS}
                                     for key, row in database.typed[KEY_LIMIT_TABLE].items()}))
        return seeded[-1]

    monkeypatch.setattr(stress, "_seed", recording)
    result = stress.run_stress(request_count=4, concurrency=2, shard_count=2)
    database = seeded[0][1]
    assert isinstance(database, FakeSpannerDatabase) and result.invariant_clean
    assert {key: {c: row.get(c) for c in LIMIT_COLUMNS}
            for key, row in database.typed[KEY_LIMIT_TABLE].items()} == limits[0]


# --- fastpath/schema/fastpath.sql --------------------------------------------


def test_the_fast_path_schema_only_defines_tr_key_limit() -> None:
    """Its write words are DDL clauses elsewhere (ON DELETE CASCADE): every
    statement naming tr_key_limit is a CREATE or ALTER."""
    path = ROOT / "fastpath" / "schema" / "fastpath.sql"
    text = _strip_comments(path, path.read_text())
    assert written_columns(text) == set()
    tokens = sql_tokens(text)
    assert tokens is not None
    on_table = [statement for statement in _statements(tokens)
                if names_table(text[statement[0].start:statement[-1].end])]
    assert on_table and all(statement[0].text in ("create", "alter") for statement in on_table)


# --- scripts/deploy/migrate_typed_counters.sh --------------------------------

MIGRATION = ROOT / "scripts" / "deploy" / "migrate_typed_counters.sh"


def run_migration(tmp_path: Path, script: str, batch: bool = False) -> list[str]:
    """Run the migration with a recording gcloud and nothing else on PATH (a
    command it does not expect fails the run), and return every statement it
    sent: --sql and --ddl. With batch, its batched schema-presence check
    runs too (python3 and schema_presence.py beside it, dirname on PATH):
    the stub answers that snapshot (its SQL passed as an argument of its
    own) with tr_credit_balance present and nothing else."""
    tools = tmp_path / "bin"
    tools.mkdir(parents=True)
    if batch:
        (tools / "python3").symlink_to(sys.executable)
        (tmp_path / "schema_presence.py").write_text((MIGRATION.parent / "schema_presence.py").read_text())
    log = tmp_path / "gcloud.log"
    gcloud = tools / "gcloud"
    gcloud.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "open(os.environ['GCLOUD_LOG'], 'a').write(json.dumps(args) + '\\n')\n"
        "if '--sql' in args and 'INFORMATION_SCHEMA.COLUMNS' in args[args.index('--sql') + 1]:\n"
        "    print(json.dumps({'rows': [['tr_credit_balance', 'shard']]}))\n"
        "    sys.exit(0)\n"
        "sql = next((a[6:] for a in args if a.startswith('--sql=')), '')\n"
        "print('COMMITTED' if 'SPANNER_STATE' in sql else 'READ_WRITE' if 'INDEX_STATE' in sql "
        "else '0' if sql else '')\n")
    gcloud.chmod(0o755)
    for tool in ("seq", "sleep", "dirname"):
        found = shutil.which(tool)
        assert found
        (tools / tool).symlink_to(found)
    target = tmp_path / MIGRATION.name
    target.write_text(script)
    bash = shutil.which("bash")
    assert bash
    subprocess.run(  # noqa: S603 - the repository's script, against a recording stub
        [bash, str(target)], check=True, capture_output=True, text=True, timeout=120,
        env={"PATH": str(tools), "SPANNER_INSTANCE_ID": "i", "SPANNER_DATABASE_ID": "d", "GCLOUD_LOG": str(log),
             **({"TR_BATCH_SCHEMA_CHECKS": "true"} if batch else {})})
    statements = []
    for line in log.read_text().splitlines():
        args = json.loads(line)
        for i, arg in enumerate(args):
            if arg.startswith(("--sql=", "--ddl=")):
                statements.append(arg[6:])
            elif arg in ("--sql", "--ddl") and i + 1 < len(args):
                statements.append(args[i + 1])
    return statements


@pytest.mark.parametrize("batch", [False, True], ids=["checks one by one", "batched schema checks"])
def test_the_typed_counter_migration_only_defines_tr_key_limit(tmp_path: Path, batch: bool) -> None:
    """Its one write word is gcloud's "ddl update" subcommand: run with a
    recording gcloud, every statement it sends is a SELECT or DDL, and those
    naming tr_key_limit create it or add its columns. The batched
    schema-presence check (TR_BATCH_SCHEMA_CHECKS) only reads
    INFORMATION_SCHEMA, and its answer is used: the table it reports
    present is not checked again one by one."""
    statements = run_migration(tmp_path, MIGRATION.read_text(), batch)
    snapshot = [sql for sql in statements if "JOIN INFORMATION_SCHEMA.TABLES" in sql]
    one_by_one = [sql for sql in statements if "INFORMATION_SCHEMA.TABLES WHERE table_name='tr_credit_balance'" in sql]
    if batch:
        assert snapshot and not one_by_one, "the batched snapshot runs and answers tr_credit_balance's check"
    else:
        assert one_by_one and not snapshot
    on_table = [sql for sql in statements if names_table(sql)]
    assert any("day_limit_micro" in sql for sql in on_table), "the run reaches the table's DDL"
    for sql in statements:
        assert written_columns(sql) == set(), sql


# --- a leased settle's key usage, in Go --------------------------------------


@pytest.mark.parametrize("name", ["key_usage_v1", "leased_rows_v1", "marked_settle_v1"])
def test_the_leased_settle_vectors_book_usage_only(name: str) -> None:
    """What Python sent for a settle, which Go's settle writer is tested by."""
    sent: list[str] = []

    def keep(value: Any) -> None:
        for part in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
            keep(part)
        if isinstance(value, str) and names_table(value):
            sent.append(value)

    keep(json.loads((ROOT / "fastpath" / "testdata" / f"{name}.json").read_text()))
    usage = {"reserved", "usage", "byok_usage", *(f"{w}_{of}" for w in ("day", "week", "month") for of in ("usage", "start"))}
    assert sent and not usage & LIMIT_COLUMNS
    for sql in sent:
        written = written_columns(sql)
        assert written and written <= usage, sql
