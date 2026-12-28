"""SQLite harness tests for the Cloud Spanner fixed exposure ledger."""

from __future__ import annotations

import re
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from pathlib import Path

from trusted_router.sealed_budget import (
    MAX_COUNT,
    MAX_MICRO,
    Budget,
    BudgetError,
    covered,
    reserve,
)

_PARAM_RE = re.compile(r"@([A-Za-z_][A-Za-z0-9_]*)")
_CURRENT_TS_RE = re.compile(r"\bCURRENT_TIMESTAMP\s*\(\s*\)", re.IGNORECASE)


class FakeParamTypes:
    INT64 = "INT64"
    STRING = "STRING"


PT = FakeParamTypes()


def _hex64(ch: str) -> str:
    return ch * 64


def _batch(ch: str) -> str:
    return "batch_" + (ch * 32)


def _format_ts(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _regexp_contains(value: object, pattern: object) -> int:
    if type(value) is not str or type(pattern) is not str:
        return 0
    if pattern.startswith("^") and pattern.endswith("$"):
        return int(re.fullmatch(pattern[1:-1], value, re.ASCII) is not None)
    return int(re.search(pattern, value, re.ASCII) is not None)


def _div(x: object, y: object) -> int:
    if type(x) is not int or type(y) is not int or y == 0:
        raise ValueError("invalid DIV arguments")
    q = abs(x) // abs(y)
    return -q if (x < 0) ^ (y < 0) else q


def translate_ddl(spanner_ddl: str) -> str:
    ddl = re.sub(r"\)\s*PRIMARY KEY\s*\(([^)]+)\)\s*;", r",\n  PRIMARY KEY (\1)\n);", spanner_ddl)
    ddl = re.sub(r"\br'([^']*)'", r"'\1'", ddl)
    ddl = re.sub(r"\bSTRING\(\d+\)", "TEXT", ddl)
    ddl = re.sub(r"\bINT64\b", "INTEGER", ddl)
    ddl = re.sub(r"\bBOOL\b", "INTEGER", ddl)
    ddl = re.sub(r"\bTIMESTAMP\b", "TEXT", ddl)
    return ddl


def _prepare_sql(
    sql: str,
    params: dict[str, object] | None,
    param_types: dict[str, object] | None,
) -> tuple[str, dict[str, object]]:
    if params is None or param_types is None:
        raise AssertionError("params and param_types are required")
    used = set(_PARAM_RE.findall(sql))
    if used != set(params.keys()) or used != set(param_types.keys()):
        raise AssertionError(f"parameter mismatch: sql={used}, params={set(params)}, types={set(param_types)}")
    for name, value in params.items():
        ptype = param_types[name]
        if ptype == PT.STRING:
            if type(value) is not str:
                raise AssertionError(f"STRING param {name} got {type(value)}")
        elif ptype == PT.INT64:
            if type(value) is not int or not (-(1 << 63) <= value <= MAX_MICRO):
                raise AssertionError(f"INT64 param {name} out of range or wrong type: {value!r}")
        else:
            raise AssertionError(f"unsupported param type {ptype!r}")
    translated = _CURRENT_TS_RE.sub("spanner_current_timestamp()", sql)
    translated = _PARAM_RE.sub(r":\1", translated)
    return translated, params


class SqliteTransaction:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def execute_update(
        self,
        dml: str,
        params: dict[str, object] | None = None,
        param_types: dict[str, object] | None = None,
    ) -> int:
        sql, bound = _prepare_sql(dml, params, param_types)
        cur = self._conn.execute(sql, bound)
        return cur.rowcount


class SqliteReader:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def execute_sql(
        self,
        sql: str,
        params: dict[str, object] | None = None,
        param_types: dict[str, object] | None = None,
    ) -> list[tuple[object, ...]]:
        translated, bound = _prepare_sql(sql, params, param_types)
        return self._conn.execute(translated, bound).fetchall()


class SqliteHarness:
    def __init__(self, db_path: Path, now: datetime) -> None:
        self._db_path = db_path
        self._clock_lock = threading.Lock()
        self._now = now.astimezone(UTC)
        ddl = translate_ddl((Path(__file__).resolve().parents[1] / "docs/design/sealed-budget.sql").read_text(encoding="utf-8"))
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(ddl)
        finally:
            conn.close()

    def now_iso(self) -> str:
        with self._clock_lock:
            return _format_ts(self._now)

    def set_now(self, dt: datetime) -> None:
        with self._clock_lock:
            self._now = dt.astimezone(UTC)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.create_function("REGEXP_CONTAINS", 2, _regexp_contains, deterministic=True)
        conn.create_function("DIV", 2, _div, deterministic=True)
        conn.create_function("spanner_current_timestamp", 0, self.now_iso, deterministic=False)
        return conn

    def provision(
        self,
        *,
        run_id: str,
        authority: str,
        owner: str,
        limit_micro: int,
        per_item_maximum: int,
        held_micro: int = 0,
        enabled: bool = True,
        opens: datetime,
        expires: datetime,
    ) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO tr_sealed_budget (
                  run_id, authority, owner, limit_micro, per_item_maximum,
                  held_micro, enabled, opens, expires
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    authority,
                    owner,
                    limit_micro,
                    per_item_maximum,
                    held_micro,
                    int(enabled),
                    _format_ts(opens),
                    _format_ts(expires),
                ),
            )

        self.raw_write(_op)

    def raw_write(self, fn) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                fn(conn)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    def run_in_transaction(self, fn):
        for attempt in range(50):
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                tx = SqliteTransaction(conn)
                try:
                    result = fn(tx)
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
                return result
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 49:
                    time.sleep(0.005)
                    continue
                raise
            finally:
                conn.close()
        raise RuntimeError("transaction retry limit exceeded")

    def read(self, fn):
        conn = self._connect()
        try:
            conn.execute("BEGIN DEFERRED")
            try:
                return fn(SqliteReader(conn))
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
        finally:
            conn.close()

    def held_micro(self, run_id: str) -> int:
        def _get(reader: SqliteReader) -> int:
            rows = reader._conn.execute(
                "SELECT held_micro FROM tr_sealed_budget WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            return rows[0][0]

        return self.read(_get)

    def exposure_count(self) -> int:
        def _count(reader: SqliteReader) -> int:
            return reader._conn.execute("SELECT COUNT(*) FROM tr_sealed_exposure").fetchone()[0]

        return self.read(_count)


class _StrictFailClient:
    def execute_update(self, *args, **kwargs) -> int:
        raise AssertionError("execute_update must not be called")

    def execute_sql(self, *args, **kwargs):
        raise AssertionError("execute_sql must not be called")


class _IntSub(int):
    pass


class _StrSub(str):
    pass


class SealedBudgetTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        self.opens = self.t0
        self.expires = self.t0 + timedelta(hours=1)
        self.db = SqliteHarness(Path(self._tmpdir.name) / "ledger.sqlite3", self.t0 + timedelta(minutes=5))
        self.run1 = _hex64("1")
        self.run2 = _hex64("2")
        self.run3 = _hex64("3")
        self.auth1 = _hex64("a")
        self.auth2 = _hex64("b")
        self.owner1 = _hex64("c")
        self.owner2 = _hex64("d")
        self.batch1 = _batch("e")
        self.batch2 = _batch("f")
        self.batch3 = _batch("0")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_budget_validation_types_and_overflow(self) -> None:
        good = Budget(self.run1, self.auth1, self.owner1, self.batch1, 1, 1)
        self.assertTrue(good.valid())
        self.assertFalse(hasattr(good, "__dict__"))
        with self.assertRaises(FrozenInstanceError):
            good.count = 2  # type: ignore[misc]

        valid_cases = [
            Budget(self.run1, self.auth1, self.owner1, self.batch1, MAX_COUNT, 1),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 1, MAX_MICRO),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, MAX_COUNT, MAX_MICRO // MAX_COUNT),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 2, MAX_MICRO // 2),
        ]
        for b in valid_cases:
            self.assertTrue(b.valid(), b)

        invalid_cases = [
            Budget("A" * 64, self.auth1, self.owner1, self.batch1, 1, 1),
            Budget("a" * 63, self.auth1, self.owner1, self.batch1, 1, 1),
            Budget("a" * 64 + "\n", self.auth1, self.owner1, self.batch1, 1, 1),
            Budget("g" * 64, self.auth1, self.owner1, self.batch1, 1, 1),
            Budget(_StrSub(self.run1), self.auth1, self.owner1, self.batch1, 1, 1),
            Budget(self.run1, b"a" * 64, self.owner1, self.batch1, 1, 1),  # type: ignore[arg-type]
            Budget(self.run1, self.auth1, "A" * 64, self.batch1, 1, 1),
            Budget(self.run1, self.auth1, self.owner1, "batch_" + "A" * 32, 1, 1),
            Budget(self.run1, self.auth1, self.owner1, "batch_" + "a" * 31, 1, 1),
            Budget(self.run1, self.auth1, self.owner1, "batch_" + "a" * 32 + "\n", 1, 1),
            Budget(self.run1, self.auth1, self.owner1, "other_" + "a" * 32, 1, 1),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 0, 1),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, -1, 1),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, MAX_COUNT + 1, 1),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, True, 1),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, False, 1),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, _IntSub(1), 1),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 1.0, 1),  # type: ignore[arg-type]
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 1, 0),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 1, -5),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 1, MAX_MICRO + 1),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 1, True),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 1, _IntSub(10)),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 1, 10.0),  # type: ignore[arg-type]
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 2, (MAX_MICRO // 2) + 1),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, MAX_COUNT, (MAX_MICRO // MAX_COUNT) + 1),
        ]
        fail_client = _StrictFailClient()
        for bad in invalid_cases:
            self.assertFalse(bad.valid(), bad)
            with self.assertRaises(BudgetError):
                reserve(fail_client, PT, bad)
            self.assertFalse(covered(fail_client, PT, bad, active=True))
            self.assertFalse(covered(fail_client, PT, bad, active=False))

        with self.assertRaises(BudgetError):
            reserve(fail_client, PT, None)  # type: ignore[arg-type]
        self.assertFalse(covered(fail_client, PT, None, active=True))  # type: ignore[arg-type]
        self.assertFalse(covered(fail_client, PT, good, active=1))  # type: ignore[arg-type]
        self.assertFalse(covered(fail_client, PT, good, active=0))  # type: ignore[arg-type]
        self.assertFalse(covered(fail_client, PT, good, active=None))  # type: ignore[arg-type]

    def test_sql_headroom_overflow_protection(self) -> None:
        self.db.provision(
            run_id=self.run1,
            authority=self.auth1,
            owner=self.owner1,
            limit_micro=MAX_MICRO,
            per_item_maximum=1,
            held_micro=MAX_MICRO - 10,
            opens=self.opens,
            expires=self.expires,
        )
        too_big = Budget(self.run1, self.auth1, self.owner1, self.batch1, 11, 1)
        with self.assertRaises(BudgetError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, too_big))
        self.assertEqual(self.db.held_micro(self.run1), MAX_MICRO - 10)
        self.assertEqual(self.db.exposure_count(), 0)

        exact = Budget(self.run1, self.auth1, self.owner1, self.batch1, 10, 1)
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, exact))
        self.assertEqual(self.db.held_micro(self.run1), MAX_MICRO)
        self.assertTrue(self.db.read(lambda r: covered(r, PT, exact, active=True)))

        one_more = Budget(self.run1, self.auth1, self.owner1, self.batch2, 1, 1)
        with self.assertRaises(BudgetError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, one_more))
        self.assertEqual(self.db.held_micro(self.run1), MAX_MICRO)

        half = MAX_MICRO // 2
        self.db.provision(
            run_id=self.run2,
            authority=self.auth1,
            owner=self.owner2,
            limit_micro=MAX_MICRO,
            per_item_maximum=half,
            held_micro=0,
            opens=self.opens,
            expires=self.expires,
        )
        b1 = Budget(self.run2, self.auth1, self.owner2, self.batch1, 1, half)
        b2 = Budget(self.run2, self.auth1, self.owner2, self.batch2, 1, half)
        b3 = Budget(self.run2, self.auth1, self.owner2, self.batch3, 1, half)
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b1))
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b2))
        self.assertEqual(self.db.held_micro(self.run2), half * 2)
        with self.assertRaises(BudgetError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, b3))
        self.assertEqual(self.db.held_micro(self.run2), half * 2)

    def test_duplicate_rollback(self) -> None:
        self.db.provision(
            run_id=self.run1,
            authority=self.auth1,
            owner=self.owner1,
            limit_micro=1000,
            per_item_maximum=100,
            opens=self.opens,
            expires=self.expires,
        )
        b = Budget(self.run1, self.auth1, self.owner1, self.batch1, 3, 100)
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b))
        self.assertEqual(self.db.held_micro(self.run1), 300)

        with self.assertRaises(sqlite3.IntegrityError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, b))
        self.assertEqual(self.db.held_micro(self.run1), 300)
        self.assertEqual(self.db.exposure_count(), 1)
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b, active=True)))

    def test_reservation_collisions_across_runs(self) -> None:
        self.db.provision(
            run_id=self.run1,
            authority=self.auth1,
            owner=self.owner1,
            limit_micro=1000,
            per_item_maximum=50,
            opens=self.opens,
            expires=self.expires,
        )
        self.db.provision(
            run_id=self.run2,
            authority=self.auth1,
            owner=self.owner1,
            limit_micro=1000,
            per_item_maximum=50,
            opens=self.opens,
            expires=self.expires,
        )
        self.db.provision(
            run_id=self.run3,
            authority=self.auth2,
            owner=self.owner2,
            limit_micro=1000,
            per_item_maximum=50,
            opens=self.opens,
            expires=self.expires,
        )
        b_run1 = Budget(self.run1, self.auth1, self.owner1, self.batch1, 4, 50)
        b_run2_same_owner_batch = Budget(self.run2, self.auth1, self.owner1, self.batch1, 4, 50)
        b_run3_other_owner = Budget(self.run3, self.auth2, self.owner2, self.batch1, 4, 50)

        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b_run1))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, b_run2_same_owner_batch))

        self.assertEqual(self.db.held_micro(self.run1), 200)
        self.assertEqual(self.db.held_micro(self.run2), 0)
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b_run1, active=True)))
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b_run2_same_owner_batch, active=True)))
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b_run2_same_owner_batch, active=False)))

        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b_run3_other_owner))
        self.assertEqual(self.db.held_micro(self.run3), 200)
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b_run3_other_owner, active=True)))

    def test_run_terms_require_an_exact_match_before_reserving(self) -> None:
        self.db.provision(
            run_id=self.run1, authority=self.auth1, owner=self.owner1,
            limit_micro=200, per_item_maximum=50, opens=self.opens, expires=self.expires,
        )
        for other in (
            Budget(self.run1, self.auth2, self.owner1, self.batch1, 1, 50),
            Budget(self.run1, self.auth1, self.owner2, self.batch1, 1, 50),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 1, 49),
        ):
            with self.subTest(other=other), self.assertRaises(BudgetError):
                self.db.run_in_transaction(lambda tx, other=other: reserve(tx, PT, other))
            self.assertEqual(self.db.held_micro(self.run1), 0)
            self.assertEqual(self.db.exposure_count(), 0)

    def test_mixed_jobs_and_field_matching(self) -> None:
        self.db.provision(
            run_id=self.run1,
            authority=self.auth1,
            owner=self.owner1,
            limit_micro=500,
            per_item_maximum=50,
            opens=self.opens,
            expires=self.expires,
        )
        self.db.provision(
            run_id=self.run2,
            authority=self.auth2,
            owner=self.owner2,
            limit_micro=900,
            per_item_maximum=150,
            opens=self.opens,
            expires=self.expires,
        )
        j1_a = Budget(self.run1, self.auth1, self.owner1, self.batch1, 4, 50)
        j1_b = Budget(self.run1, self.auth1, self.owner1, self.batch2, 6, 50)
        j1_over = Budget(self.run1, self.auth1, self.owner1, self.batch3, 1, 50)
        j2_a = Budget(self.run2, self.auth2, self.owner2, self.batch1, 3, 150)

        self.db.run_in_transaction(lambda tx: reserve(tx, PT, j1_a))
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, j2_a))
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, j1_b))
        self.assertEqual(self.db.held_micro(self.run1), 500)
        self.assertEqual(self.db.held_micro(self.run2), 450)
        self.assertTrue(self.db.read(lambda r: covered(r, PT, j1_a, active=True)))
        self.assertTrue(self.db.read(lambda r: covered(r, PT, j1_b, active=False)))
        self.assertTrue(self.db.read(lambda r: covered(r, PT, j2_a, active=True)))

        with self.assertRaises(BudgetError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, j1_over))
        self.assertEqual(self.db.held_micro(self.run1), 500)

        mismatches = [
            Budget(self.run2, self.auth1, self.owner1, self.batch1, 4, 50),
            Budget(self.run1, self.auth2, self.owner1, self.batch1, 4, 50),
            Budget(self.run1, self.auth1, self.owner2, self.batch1, 4, 50),
            Budget(self.run1, self.auth1, self.owner1, self.batch3, 4, 50),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 5, 50),
            Budget(self.run1, self.auth1, self.owner1, self.batch1, 4, 51),
        ]
        for wrong in mismatches:
            self.assertFalse(self.db.read(lambda r, wrong=wrong: covered(r, PT, wrong, active=True)))
            self.assertFalse(self.db.read(lambda r, wrong=wrong: covered(r, PT, wrong, active=False)))
            with self.assertRaises(BudgetError):
                self.db.run_in_transaction(lambda tx, wrong=wrong: reserve(tx, PT, wrong))

    def test_clock_expiry_and_window_boundaries(self) -> None:
        self.db.provision(
            run_id=self.run1,
            authority=self.auth1,
            owner=self.owner1,
            limit_micro=1000,
            per_item_maximum=100,
            opens=self.opens,
            expires=self.expires,
        )
        b1 = Budget(self.run1, self.auth1, self.owner1, self.batch1, 1, 100)
        b2 = Budget(self.run1, self.auth1, self.owner1, self.batch2, 1, 100)
        b3 = Budget(self.run1, self.auth1, self.owner1, self.batch3, 1, 100)

        self.db.set_now(self.opens - timedelta(microseconds=1))
        with self.assertRaises(BudgetError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, b1))
        self.assertEqual(self.db.held_micro(self.run1), 0)

        self.db.set_now(self.opens)
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b1))
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b1, active=True)))

        self.db.set_now(self.opens - timedelta(seconds=1))
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b1, active=True)))
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b1, active=False)))

        self.db.set_now(self.expires - timedelta(microseconds=1))
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b2))
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b2, active=True)))

        self.db.set_now(self.expires)
        with self.assertRaises(BudgetError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, b3))
        self.assertEqual(self.db.held_micro(self.run1), 200)
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b1, active=True)))
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b1, active=False)))

        self.db.set_now(self.expires + timedelta(hours=1))
        with self.assertRaises(BudgetError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, b3))
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b2, active=True)))
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b2, active=False)))

    def test_disabled_budget(self) -> None:
        self.db.provision(
            run_id=self.run1,
            authority=self.auth1,
            owner=self.owner1,
            limit_micro=500,
            per_item_maximum=100,
            opens=self.opens,
            expires=self.expires,
        )
        b1 = Budget(self.run1, self.auth1, self.owner1, self.batch1, 2, 100)
        b2 = Budget(self.run1, self.auth1, self.owner1, self.batch2, 1, 100)
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b1))

        self.db.raw_write(
            lambda c: c.execute("UPDATE tr_sealed_budget SET enabled = 0 WHERE run_id = ?", (self.run1,))
        )
        with self.assertRaises(BudgetError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, b2))
        self.assertEqual(self.db.held_micro(self.run1), 200)
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b1, active=True)))
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b1, active=False)))
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b2, active=False)))

        self.db.raw_write(
            lambda c: c.execute("UPDATE tr_sealed_budget SET enabled = 1 WHERE run_id = ?", (self.run1,))
        )
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b1, active=True)))
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b2))
        self.assertEqual(self.db.held_micro(self.run1), 300)

    def test_budget_changes_and_schema_constraints(self) -> None:
        self.db.provision(
            run_id=self.run1,
            authority=self.auth1,
            owner=self.owner1,
            limit_micro=500,
            per_item_maximum=100,
            opens=self.opens,
            expires=self.expires,
        )
        b1 = Budget(self.run1, self.auth1, self.owner1, self.batch1, 2, 100)
        b2 = Budget(self.run1, self.auth1, self.owner1, self.batch2, 2, 100)
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b1))

        # Lower limit to held_micro: blocks new reservations, keeps existing covered.
        self.db.raw_write(
            lambda c: c.execute("UPDATE tr_sealed_budget SET limit_micro = 200 WHERE run_id = ?", (self.run1,))
        )
        with self.assertRaises(BudgetError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, b2))
        self.assertTrue(self.db.read(lambda r: covered(r, PT, b1, active=True)))

        # DDL rejects lowering limit below held_micro or invalid window.
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.raw_write(
                lambda c: c.execute("UPDATE tr_sealed_budget SET limit_micro = 199 WHERE run_id = ?", (self.run1,))
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.raw_write(
                lambda c: c.execute(
                    "UPDATE tr_sealed_budget SET expires = opens WHERE run_id = ?",
                    (self.run1,),
                )
            )

        # Raise limit: new reservation succeeds.
        self.db.raw_write(
            lambda c: c.execute("UPDATE tr_sealed_budget SET limit_micro = 400 WHERE run_id = ?", (self.run1,))
        )
        self.db.run_in_transaction(lambda tx: reserve(tx, PT, b2))
        self.assertEqual(self.db.held_micro(self.run1), 400)

        # Changing per_item_maximum invalidates coverage and blocks old rate reservations.
        self.db.raw_write(
            lambda c: c.execute("UPDATE tr_sealed_budget SET per_item_maximum = 125 WHERE run_id = ?", (self.run1,))
        )
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b1, active=True)))
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b1, active=False)))
        b3 = Budget(self.run1, self.auth1, self.owner1, self.batch3, 1, 100)
        with self.assertRaises(BudgetError):
            self.db.run_in_transaction(lambda tx: reserve(tx, PT, b3))

        # Restore per_item_maximum, then change authority: coverage fails.
        self.db.raw_write(
            lambda c: c.execute(
                "UPDATE tr_sealed_budget SET per_item_maximum = 100, authority = ? WHERE run_id = ?",
                (self.auth2, self.run1),
            )
        )
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b1, active=True)))
        self.assertFalse(self.db.read(lambda r: covered(r, PT, b1, active=False)))

        # Schema rejects malformed inserts and orphan foreign key.
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.provision(
                run_id="BAD",
                authority=self.auth1,
                owner=self.owner1,
                limit_micro=100,
                per_item_maximum=10,
                opens=self.opens,
                expires=self.expires,
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.raw_write(
                lambda c: c.execute(
                    "INSERT INTO tr_sealed_exposure VALUES (?, ?, ?, ?, ?, ?)",
                    (self.owner1, self.batch3, _hex64("9"), self.auth1, 1, 10),
                )
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.raw_write(
                lambda c: c.execute(
                    "INSERT INTO tr_sealed_exposure VALUES (?, ?, ?, ?, ?, ?)",
                    (self.owner1, self.batch3, self.run1, self.auth1, 2, (MAX_MICRO // 2) + 1),
                )
            )

    def test_concurrent_last_slot_integrity(self) -> None:
        self.db.provision(
            run_id=self.run1,
            authority=self.auth1,
            owner=self.owner1,
            limit_micro=1000,
            per_item_maximum=100,
            held_micro=900,
            opens=self.opens,
            expires=self.expires,
        )
        workers = 12
        barrier = threading.Barrier(workers)
        batches = [
            Budget(self.run1, self.auth1, self.owner1, f"batch_{i:032x}", 1, 100)
            for i in range(workers)
        ]

        def _try_reserve(b: Budget) -> tuple[Budget, str]:
            barrier.wait()
            try:
                self.db.run_in_transaction(lambda tx: reserve(tx, PT, b))
                return b, "ok"
            except BudgetError:
                return b, "rejected"

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_try_reserve, batches))

        winners = [b for b, status in results if status == "ok"]
        rejected = [b for b, status in results if status == "rejected"]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(rejected), workers - 1)
        self.assertEqual(self.db.held_micro(self.run1), 1000)
        self.assertEqual(self.db.exposure_count(), 1)
        self.assertTrue(self.db.read(lambda r: covered(r, PT, winners[0], active=True)))
        for loser in rejected:
            self.assertFalse(self.db.read(lambda r, loser=loser: covered(r, PT, loser, active=False)))

        # Concurrent duplicate (owner, batch) across two runs rolls back losers cleanly.
        self.db.provision(
            run_id=self.run2,
            authority=self.auth1,
            owner=self.owner2,
            limit_micro=1000,
            per_item_maximum=100,
            opens=self.opens,
            expires=self.expires,
        )
        self.db.provision(
            run_id=self.run3,
            authority=self.auth1,
            owner=self.owner2,
            limit_micro=1000,
            per_item_maximum=100,
            opens=self.opens,
            expires=self.expires,
        )
        dup_workers = 8
        dup_barrier = threading.Barrier(dup_workers)
        dup_budgets = [
            Budget(self.run2 if i % 2 == 0 else self.run3, self.auth1, self.owner2, self.batch1, 1, 100)
            for i in range(dup_workers)
        ]

        def _try_dup(b: Budget) -> str:
            dup_barrier.wait()
            try:
                self.db.run_in_transaction(lambda tx: reserve(tx, PT, b))
                return "ok"
            except sqlite3.IntegrityError:
                return "dup"

        with ThreadPoolExecutor(max_workers=dup_workers) as pool:
            dup_results = list(pool.map(_try_dup, dup_budgets))

        self.assertEqual(dup_results.count("ok"), 1)
        self.assertEqual(dup_results.count("dup"), dup_workers - 1)
        self.assertEqual(self.db.held_micro(self.run2) + self.db.held_micro(self.run3), 100)

    def test_malformed_rows_and_uncaught_db_errors(self) -> None:
        b = Budget(self.run1, self.auth1, self.owner1, self.batch1, 2, 100)
        valid_row = (
            self.run1,
            self.auth1,
            self.owner1,
            500,
            100,
            200,
            True,
            self.opens,
            self.expires,
            self.owner1,
            self.batch1,
            self.run1,
            self.auth1,
            2,
            100,
        )

        class _StaticReader:
            def __init__(self, rows) -> None:
                self._rows = rows

            def execute_sql(self, sql, params=None, param_types=None):
                return iter(self._rows)

        self.assertTrue(covered(_StaticReader([valid_row]), PT, b, active=True))
        self.assertTrue(covered(_StaticReader([valid_row]), PT, b, active=False))

        malformed_sets = [
            [],
            [valid_row, valid_row],
            [valid_row[:-1]],
            [valid_row[:5] + (199,) + valid_row[6:]],  # held_micro < exposure
            [valid_row[:5] + (501,) + valid_row[6:]],  # held_micro > limit_micro
            [valid_row[:3] + (0,) + valid_row[4:]],  # limit_micro < 1
            [valid_row[:6] + (2,) + valid_row[7:]],  # invalid enabled
            [valid_row[:6] + (None,) + valid_row[7:]],  # null enabled
            [valid_row[:7] + (self.expires, self.opens) + valid_row[9:]],  # opens > expires
            [valid_row[:7] + ("not-a-timestamp", self.expires) + valid_row[9:]],
            [valid_row[:7] + (self.opens.replace(tzinfo=None), self.expires) + valid_row[9:]],
            [valid_row[:7] + (self.opens.replace(tzinfo=None), self.expires.replace(tzinfo=None)) + valid_row[9:]],
            [valid_row[:13] + (3,) + valid_row[14:]],  # mismatched count
        ]
        for rows in malformed_sets:
            self.assertFalse(covered(_StaticReader(rows), PT, b, active=True))
            self.assertFalse(covered(_StaticReader(rows), PT, b, active=False))

        disabled_row = valid_row[:6] + (False,) + valid_row[7:]
        self.assertFalse(covered(_StaticReader([disabled_row]), PT, b, active=True))
        self.assertTrue(covered(_StaticReader([disabled_row]), PT, b, active=False))

        class _BadAffectedTx:
            def __init__(self, results: list[object]) -> None:
                self._results = iter(results)

            def execute_update(self, dml, params=None, param_types=None):
                return next(self._results)

        for seq in ([0], [2], [True], [1, 0], [1, 2], [1, True]):
            with self.assertRaises(BudgetError):
                reserve(_BadAffectedTx(seq), PT, b)

        class _BoomClient:
            def execute_update(self, dml, params=None, param_types=None):
                raise RuntimeError("db failure")

            def execute_sql(self, sql, params=None, param_types=None):
                raise RuntimeError("db failure")

        with self.assertRaisesRegex(RuntimeError, "db failure"):
            reserve(_BoomClient(), PT, b)
        with self.assertRaisesRegex(RuntimeError, "db failure"):
            covered(_BoomClient(), PT, b, active=True)
