"""Tests for the exchange database restore fence."""

from __future__ import annotations

import logging
import os
import random
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg_pool import ConnectionPool

from tests.patience import HANG
from trusted_router.storage import InMemoryStore
from trusted_router.token_auction.book import AuctionBook, BookStopped, RuleError
from trusted_router.token_auction.fence import (
    STOP_REASON_OPERATOR,
    STOP_REASON_RESTORED,
    VERIFIED_MAX_AGE_SECONDS,
    BookFence,
    BookMarkStore,
    BookMarkUnavailable,
    ClearRefused,
    FenceOutcome,
    FenceReport,
)


class _ErrorTypeException(Exception):
    """Test error exposing a fixed ``error_type`` attribute."""

    def __init__(self, error_type: str, message: str = "sensitive detail") -> None:
        self.error_type = error_type
        super().__init__(message)


class _WrappedMarks:
    """Credit-store wrapper that counts calls and runs optional hooks."""

    def __init__(
        self,
        inner: BookMarkStore,
        *,
        on_get: Callable[[str, Callable[[str], int | None]], Any] | None = None,
        on_put: Callable[[str, int, Callable[[str, int], None]], None] | None = None,
        on_get_pause: Callable[[Callable[[], bool]], Any] | None = None,
        on_put_pause: Callable[[bool, Callable[[bool], None]], None] | None = None,
    ) -> None:
        self._inner = inner
        self.on_get = on_get
        self.on_put = on_put
        self.on_get_pause = on_get_pause
        self.on_put_pause = on_put_pause
        self.get_calls = 0
        self.put_calls = 0
        self.get_pause_calls = 0
        self.put_pause_calls = 0

    def get_pool_book_mark(self, book_id: str) -> Any:
        self.get_calls += 1
        if self.on_get is not None:
            return self.on_get(book_id, self._inner.get_pool_book_mark)
        return self._inner.get_pool_book_mark(book_id)

    def put_pool_book_mark(self, book_id: str, mark: int) -> None:
        self.put_calls += 1
        if self.on_put is not None:
            self.on_put(book_id, mark, self._inner.put_pool_book_mark)
            return
        self._inner.put_pool_book_mark(book_id, mark)

    def get_pool_rounds_paused(self) -> Any:
        self.get_pause_calls += 1
        if self.on_get_pause is not None:
            return self.on_get_pause(self._inner.get_pool_rounds_paused)
        return self._inner.get_pool_rounds_paused()

    def put_pool_rounds_paused(self, paused: bool) -> None:
        self.put_pause_calls += 1
        if self.on_put_pause is not None:
            self.on_put_pause(paused, self._inner.put_pool_rounds_paused)
            return
        self._inner.put_pool_rounds_paused(paused)


class _HookedPool:
    """Pool wrapper invoking a hook before each connection checkout."""

    def __init__(
        self,
        pool: ConnectionPool[Any],
        *,
        before_connection: Callable[[int], None] | None = None,
    ) -> None:
        self._pool = pool
        self._before_connection = before_connection
        self._checkouts = 0

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection[Any]]:
        self._checkouts += 1
        if self._before_connection is not None:
            self._before_connection(self._checkouts)
        with self._pool.connection() as conn:
            yield conn


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test the fence against PostgreSQL")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@contextmanager
def _scratch_book(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    *,
    apply_schema: bool = True,
    max_size: int = 4,
) -> Iterator[tuple[ConnectionPool[Any], AuctionBook, str]]:
    schema = f"auction_fence_test_{uuid.uuid4().hex}"
    admin_conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    set_path = sql.SQL("SET search_path = {}").format(sql.Identifier(schema))

    def configure(conn: psycopg.Connection[Any]) -> None:
        with conn.transaction():
            conn.execute(set_path)

    pool: ConnectionPool[Any] = ConnectionPool(
        conninfo=pg_dsn,
        min_size=1,
        max_size=max_size,
        open=True,
        configure=configure,
    )
    book = AuctionBook(pool)
    try:
        if apply_schema:
            book.apply_schema()
        yield pool, book, schema
    finally:
        pool.close()
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def _simulate_restore(
    pool: ConnectionPool[Any],
    *,
    mark: int,
    clear_stop: bool = False,
    clear_verified: bool = False,
) -> None:
    """Lower ``auction_fence.mark`` to mimic restoring the database from backup."""
    with pool.connection() as conn, conn.transaction():
        conn.execute(
            "ALTER TABLE auction_fence DISABLE TRIGGER auction_fence_mark_never_goes_down"
        )
        try:
            if clear_stop and clear_verified:
                conn.execute(
                    """
                    UPDATE auction_fence
                    SET mark = %s,
                        verified_at = NULL,
                        stopped_at = NULL,
                        stop_reason = '',
                        stop_ledger_mark = NULL
                    WHERE singleton
                    """,
                    [mark],
                )
            elif clear_stop:
                conn.execute(
                    """
                    UPDATE auction_fence
                    SET mark = %s,
                        stopped_at = NULL,
                        stop_reason = '',
                        stop_ledger_mark = NULL
                    WHERE singleton
                    """,
                    [mark],
                )
            elif clear_verified:
                conn.execute(
                    """
                    UPDATE auction_fence
                    SET mark = %s,
                        verified_at = NULL
                    WHERE singleton
                    """,
                    [mark],
                )
            else:
                conn.execute(
                    "UPDATE auction_fence SET mark = %s WHERE singleton",
                    [mark],
                )
        finally:
            conn.execute(
                "ALTER TABLE auction_fence ENABLE TRIGGER auction_fence_mark_never_goes_down"
            )


def _fence_events(pool: ConnectionPool[Any]) -> list[tuple[str, str, dict[str, Any]]]:
    with pool.connection() as conn, conn.transaction():
        rows = conn.execute(
            """
            SELECT kind, grade, detail
            FROM auction_events
            WHERE kind IN ('book_stopped', 'book_cleared')
            ORDER BY event_id
            """
        ).fetchall()
    return [(str(kind), str(grade), dict(detail)) for kind, grade, detail in rows]


def _fence_log_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "trusted_router.token_auction.fence"
    ]


def test_in_memory_store_malformed_book_mark_body_raises() -> None:
    store = InMemoryStore()
    book_id = "0123456789ab"
    malformed_bodies: list[Any] = [
        {},
        {"updated_at": "2026-12-08T00:00:00Z"},
        {"mark": -1, "updated_at": "2026-12-08T00:00:00Z"},
        {"mark": True, "updated_at": "2026-12-08T00:00:00Z"},
        {"mark": False, "updated_at": "2026-12-08T00:00:00Z"},
        {"mark": 1.5, "updated_at": "2026-12-08T00:00:00Z"},
        {"mark": "1", "updated_at": "2026-12-08T00:00:00Z"},
        {"mark": None, "updated_at": "2026-12-08T00:00:00Z"},
        "not-a-dict",
        123,
        None,
    ]
    for body in malformed_bodies:
        store.pool_book_marks[book_id] = body
        with pytest.raises(ValueError):
            store.get_pool_book_mark(book_id)


def test_first_run_on_new_book_opens_and_sets_mark_one(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    store = InMemoryStore()
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, store, book_id=book.book_id)
        initial = fence.state()
        assert initial.mark == 0
        assert initial.verified_at is None
        assert initial.stopped_at is None
        assert initial.stop_reason == ""
        assert initial.stop_ledger_mark is None
        assert fence.ledger_mark() is None

        report = fence.check()
        assert report == FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1)

        after = fence.state()
        assert after.mark == 1
        assert after.verified_at is not None
        assert after.verified_at.tzinfo == UTC
        assert after.stopped_at is None
        assert after.stop_reason == ""
        assert after.stop_ledger_mark is None
        assert fence.ledger_mark() == 1


def test_repeated_runs_raise_both_sides_by_one(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    store = InMemoryStore()
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, store, book_id=book.book_id)
        for expected in range(1, 6):
            report = fence.check()
            assert report == FenceReport(
                outcome=FenceOutcome.OPEN,
                book_mark=expected,
                ledger_mark=expected,
            )
            assert fence.state().mark == expected
            assert fence.ledger_mark() == expected


def test_write_failure_is_unverified_and_next_run_recovers(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    mode = {"action": "ok"}

    def on_put(book_id: str, mark: int, real_put: Callable[[str, int], None]) -> None:
        if mode["action"] == "fail":
            raise RuntimeError("secret-write-failure")
        if mode["action"] == "land_and_fail":
            real_put(book_id, mark)
            raise RuntimeError("secret-landed-failure")
        real_put(book_id, mark)

    wrapped = _WrappedMarks(store, on_put=on_put)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)
        assert fence.check().outcome is FenceOutcome.OPEN
        verified_after_first = fence.state().verified_at
        assert verified_after_first is not None

        caplog.clear()
        caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.fence")
        mode["action"] = "fail"
        failed = fence.check()
        assert failed == FenceReport(
            outcome=FenceOutcome.UNVERIFIED,
            book_mark=2,
            ledger_mark=1,
            error_type="RuntimeError",
        )
        assert fence.state().mark == 2
        assert fence.state().verified_at == verified_after_first
        assert fence.ledger_mark() == 1
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        assert "auction_fence.unverified step=write_mark error_type=RuntimeError where=" in records[0].getMessage()
        assert "secret-write-failure" not in records[0].getMessage()

        mode["action"] = "ok"
        recovered = fence.check()
        assert recovered == FenceReport(outcome=FenceOutcome.OPEN, book_mark=3, ledger_mark=3)
        assert fence.state().mark == 3
        assert fence.ledger_mark() == 3
        verified_after_recovery = fence.state().verified_at
        assert verified_after_recovery is not None
        assert verified_after_recovery >= verified_after_first

        mode["action"] = "fail"
        for expected_book_mark in (4, 5, 6):
            rep = fence.check()
            assert rep == FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                book_mark=expected_book_mark,
                ledger_mark=3,
                error_type="RuntimeError",
            )
            assert fence.state().verified_at == verified_after_recovery
        assert fence.ledger_mark() == 3

        mode["action"] = "ok"
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=7, ledger_mark=7)
        assert fence.state().mark == 7
        assert fence.ledger_mark() == 7
        verified_before_land_fail = fence.state().verified_at

        mode["action"] = "land_and_fail"
        landed_fail = fence.check()
        assert landed_fail == FenceReport(
            outcome=FenceOutcome.UNVERIFIED,
            book_mark=8,
            ledger_mark=7,
            error_type="RuntimeError",
        )
        assert fence.state().mark == 8
        assert fence.ledger_mark() == 8
        assert fence.state().verified_at == verified_before_land_fail

        mode["action"] = "ok"
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=9, ledger_mark=9)
        assert fence.state().mark == 9
        assert fence.ledger_mark() == 9


def test_read_failure_is_unverified_and_leaves_book_mark_unchanged(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    fail_exc: list[BaseException | None] = [None]

    def on_get(book_id: str, real_get: Callable[[str], int | None]) -> int | None:
        if fail_exc[0] is not None:
            raise fail_exc[0]
        return real_get(book_id)

    wrapped = _WrappedMarks(store, on_get=on_get)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1)

        caplog.clear()
        caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.fence")
        fail_exc[0] = RuntimeError("secret-read-error")
        report = fence.check()
        assert report == FenceReport(
            outcome=FenceOutcome.UNVERIFIED,
            book_mark=None,
            ledger_mark=None,
            error_type="RuntimeError",
        )
        assert fence.state().mark == 1
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert "auction_fence.unverified step=read_mark error_type=RuntimeError where=" in records[0].getMessage()
        assert "secret-read-error" not in records[0].getMessage()

        caplog.clear()
        fail_exc[0] = _ErrorTypeException("StoreUnavailable", "secret-store-text")
        tagged = fence.check()
        assert tagged == FenceReport(
            outcome=FenceOutcome.UNVERIFIED,
            book_mark=None,
            ledger_mark=None,
            error_type="StoreUnavailable",
        )
        assert fence.state().mark == 1
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert "auction_fence.unverified step=read_mark error_type=StoreUnavailable where=" in records[0].getMessage()
        assert "secret-store-text" not in records[0].getMessage()

        fail_exc[0] = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            fence.check()
        assert fence.state().mark == 1


def test_restore_by_one_and_by_many_stops_book_once_without_writing_store(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    wrapped = _WrappedMarks(store)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)
        for _ in range(5):
            assert fence.check().outcome is FenceOutcome.OPEN

        _simulate_restore(pool, mark=4)
        wrapped.put_calls = 0
        caplog.clear()
        caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.fence")

        stopped = fence.check()
        assert stopped == FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=4,
            ledger_mark=5,
            stop_reason=STOP_REASON_RESTORED,
        )
        assert wrapped.put_calls == 0
        state = fence.state()
        assert state.mark == 4
        assert state.stopped_at is not None
        assert state.stop_reason == STOP_REASON_RESTORED
        assert state.stop_ledger_mark == 5
        assert _fence_events(pool) == [
            ("book_stopped", "", {"reason": STOP_REASON_RESTORED, "mark": 4, "ledger_mark": 5})
        ]
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        assert records[0].getMessage() == "auction_fence.stopped reason=restored book_mark=4 ledger_mark=5"

        caplog.clear()
        again = fence.check()
        assert again == stopped
        assert wrapped.put_calls == 0
        assert len(_fence_events(pool)) == 1
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].getMessage() == "auction_fence.stopped reason=restored book_mark=4 ledger_mark=5"

    wrapped_many = _WrappedMarks(store)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped_many, book_id=book.book_id)
        for _ in range(8):
            assert fence.check().outcome is FenceOutcome.OPEN

        _simulate_restore(pool, mark=2)
        wrapped_many.put_calls = 0
        stopped_many = fence.check()
        assert stopped_many == FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=2,
            ledger_mark=8,
            stop_reason=STOP_REASON_RESTORED,
        )
        assert wrapped_many.put_calls == 0
        assert _fence_events(pool) == [
            ("book_stopped", "", {"reason": STOP_REASON_RESTORED, "mark": 2, "ledger_mark": 8})
        ]
        assert fence.check() == stopped_many
        assert wrapped_many.put_calls == 0
        assert len(_fence_events(pool)) == 1


def test_restore_after_failed_credit_store_write_cases(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    """Clarifies what is detected when a restore follows a failed mark write.

    Case 1 (write raised without landing): the credit store still holds the
    earlier mark 5 while the book committed mark 6. Restoring the book to 5 is
    not noticed because the credit store never learned of 6; restoring the book
    below 5 (to 4) is noticed because the credit store holds 5.

    Case 2 (write landed in the credit store although it raised): the credit
    store holds 6. Restoring the book to 5 is noticed because the credit store
    is already ahead at 6.
    """
    store = InMemoryStore()
    mode = {"action": "ok"}

    def on_put(book_id: str, mark: int, real_put: Callable[[str, int], None]) -> None:
        if mode["action"] == "fail":
            raise RuntimeError("write did not land")
        if mode["action"] == "land_and_fail":
            real_put(book_id, mark)
            raise RuntimeError("write landed then raised")
        real_put(book_id, mark)

    wrapped = _WrappedMarks(store, on_put=on_put)

    # Case 1a: failed write did not land; restoring to the last landed mark is not noticed.
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)
        for _ in range(5):
            assert fence.check().outcome is FenceOutcome.OPEN
        mode["action"] = "fail"
        assert fence.check().outcome is FenceOutcome.UNVERIFIED
        assert fence.state().mark == 6
        assert fence.ledger_mark() == 5

        _simulate_restore(pool, mark=5)
        mode["action"] = "ok"
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=6, ledger_mark=6)

        # Case 1b: failed write did not land (book 7, store 6); restoring below 6 is noticed.
        mode["action"] = "fail"
        assert fence.check().outcome is FenceOutcome.UNVERIFIED
        assert fence.state().mark == 7
        assert fence.ledger_mark() == 6

        _simulate_restore(pool, mark=5)
        mode["action"] = "ok"
        assert fence.check() == FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=5,
            ledger_mark=6,
            stop_reason=STOP_REASON_RESTORED,
        )

    # Case 2: write landed although it raised (book 6, store 6); restoring to 5 is noticed.
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)
        for _ in range(5):
            assert fence.check().outcome is FenceOutcome.OPEN
        mode["action"] = "land_and_fail"
        assert fence.check().outcome is FenceOutcome.UNVERIFIED
        assert fence.state().mark == 6
        assert fence.ledger_mark() == 6

        _simulate_restore(pool, mark=5)
        mode["action"] = "ok"
        assert fence.check() == FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=5,
            ledger_mark=6,
            stop_reason=STOP_REASON_RESTORED,
        )


def test_concurrent_runs_interleaved_at_each_boundary_never_stop(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    store = InMemoryStore()
    with _scratch_book(pg_dsn, admin_conn, max_size=4) as (pool, book, _schema):
        plain = BookFence(pool, store, book_id=book.book_id)

        # (a) Run 2 completes between Run 1's read and Run 1's advance transaction.
        nested_a: list[FenceReport] = []

        def after_get(book_id: str, real_get: Callable[[str], int | None]) -> int | None:
            mark = real_get(book_id)
            nested_a.append(plain.check())
            return mark

        r1_a = BookFence(pool, _WrappedMarks(store, on_get=after_get), book_id=book.book_id).check()
        assert len(nested_a) == 1
        assert nested_a[0].outcome is FenceOutcome.OPEN
        assert r1_a.outcome is FenceOutcome.OPEN

        # (b) Run 2 completes between Run 1's advance transaction and Run 1's mark write.
        nested_b: list[FenceReport] = []

        def before_put(book_id: str, mark: int, real_put: Callable[[str, int], None]) -> None:
            nested_b.append(plain.check())
            real_put(book_id, mark)

        r1_b = BookFence(pool, _WrappedMarks(store, on_put=before_put), book_id=book.book_id).check()
        assert len(nested_b) == 1
        assert nested_b[0].outcome is FenceOutcome.OPEN
        assert r1_b.outcome is FenceOutcome.OPEN

        # (c) Run 2 completes between Run 1's mark write and Run 1's confirm transaction.
        nested_c: list[FenceReport] = []

        def after_put(book_id: str, mark: int, real_put: Callable[[str, int], None]) -> None:
            real_put(book_id, mark)
            nested_c.append(plain.check())

        r1_c = BookFence(pool, _WrappedMarks(store, on_put=after_put), book_id=book.book_id).check()
        assert len(nested_c) == 1
        assert nested_c[0].outcome is FenceOutcome.OPEN
        assert r1_c.outcome is FenceOutcome.OPEN

        # A subsequent run still opens cleanly.
        assert plain.check().outcome is FenceOutcome.OPEN

        # An operator stop between write and confirm makes Run 1 report STOPPED
        # without updating verified_at.
        with pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE auction_fence SET verified_at = NULL WHERE singleton")

        def stop_after_put(book_id: str, mark: int, real_put: Callable[[str, int], None]) -> None:
            real_put(book_id, mark)
            plain.stop()

        stopped_in_confirm = BookFence(
            pool,
            _WrappedMarks(store, on_put=stop_after_put),
            book_id=book.book_id,
        ).check()
        assert stopped_in_confirm.outcome is FenceOutcome.STOPPED
        assert stopped_in_confirm.stop_reason == STOP_REASON_OPERATOR
        assert plain.state().verified_at is None


class _SteppedRun:
    """Runs one ``BookFence.check`` one externally scheduled step at a time."""

    def __init__(
        self,
        pool: ConnectionPool[Any],
        store: BookMarkStore,
        *,
        book_id: Callable[[], str],
        rng: random.Random,
        read_fail_prob: float,
        write_fail_prob: float,
        land_and_fail_prob: float,
    ) -> None:
        self._go = threading.Event()
        self._paused = threading.Event()
        self.done = False
        self.report: FenceReport | None = None
        self.error: BaseException | None = None
        self.read_succeeded = False
        self._rng = rng
        self._read_fail_prob = read_fail_prob
        self._write_fail_prob = write_fail_prob
        self._land_and_fail_prob = land_and_fail_prob

        def wait_turn() -> None:
            self._paused.set()
            self._go.wait()
            self._go.clear()

        def on_get(bid: str, real_get: Callable[[str], int | None]) -> int | None:
            wait_turn()
            if self._rng.random() < self._read_fail_prob:
                raise RuntimeError("injected read failure")
            value = real_get(bid)
            self.read_succeeded = True
            return value

        def on_put(bid: str, mark: int, real_put: Callable[[str, int], None]) -> None:
            wait_turn()
            roll = self._rng.random()
            if roll < self._write_fail_prob:
                raise RuntimeError("injected write failure")
            if roll < self._write_fail_prob + self._land_and_fail_prob:
                real_put(bid, mark)
                raise RuntimeError("injected landed write failure")
            real_put(bid, mark)

        def before_conn(_checkout_index: int) -> None:
            wait_turn()

        wrapped_marks = _WrappedMarks(store, on_get=on_get, on_put=on_put)
        hooked_pool = _HookedPool(pool, before_connection=before_conn)
        self._fence = BookFence(hooked_pool, wrapped_marks, book_id=book_id)  # type: ignore[arg-type]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._paused.wait()
        self._paused.clear()

    def _run(self) -> None:
        try:
            self.report = self._fence.check()
        except BaseException as exc:  # pragma: no cover - defensive
            self.error = exc
        finally:
            self.done = True
            self._paused.set()

    def step(self) -> None:
        assert not self.done
        self._go.set()
        self._paused.wait()
        self._paused.clear()
        if self.done:
            self._thread.join(timeout=HANG)
            if self.error is not None:
                raise self.error


def test_runs_in_real_threads_each_raise_the_mark_by_one(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    """Overlapping runs queue on the fence row: every one opens, and no two get the same mark."""
    runs_each, threads = 30, 4
    with _scratch_book(pg_dsn, admin_conn, max_size=threads + 1) as (pool, book, _schema):
        store = InMemoryStore()
        fence = BookFence(pool, store, book_id=book.book_id)
        reports: list[FenceReport] = []
        start = threading.Barrier(threads)

        def run() -> None:
            start.wait(timeout=HANG)
            for _ in range(runs_each):
                reports.append(fence.check())

        workers = [threading.Thread(target=run, daemon=True) for _ in range(threads)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=60)
            assert not worker.is_alive()

        assert {report.outcome for report in reports} == {FenceOutcome.OPEN}
        total = runs_each * threads
        assert sorted(report.book_mark or 0 for report in reports) == list(range(1, total + 1))
        assert fence.state().mark == total
        # The copies are not written in order, so the last one may be an earlier run's.
        copy = store.get_pool_book_mark(book.book_id())
        assert copy is not None and 1 <= copy <= total
        assert fence.check().outcome is FenceOutcome.OPEN
        assert store.get_pool_book_mark(book.book_id()) == total + 1


def test_seeded_random_interleaving_never_stops_until_restore(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    seeds = (11, 23, 37, 41)
    total_steps = 0
    for seed in seeds:
        rng = random.Random(seed)  # noqa: S311 - deterministic test scheduler
        store = InMemoryStore()
        with _scratch_book(pg_dsn, admin_conn, max_size=6) as (pool, book, _schema):
            book_id = book.book_id()
            plain = BookFence(pool, store, book_id=lambda bid=book_id: bid)

            active: list[_SteppedRun] = [
                _SteppedRun(
                    pool,
                    store,
                    book_id=lambda bid=book_id: bid,
                    rng=rng,
                    read_fail_prob=0.15,
                    write_fail_prob=0.15,
                    land_and_fail_prob=0.15,
                )
                for _ in range(3)
            ]

            for _ in range(100):
                run = rng.choice(active)
                run.step()
                total_steps += 1
                if run.done:
                    assert run.report is not None
                    assert run.report.outcome is not FenceOutcome.STOPPED
                    active.remove(run)
                    active.append(
                        _SteppedRun(
                            pool,
                            store,
                            book_id=lambda bid=book_id: bid,
                            rng=rng,
                            read_fail_prob=0.15,
                            write_fail_prob=0.15,
                            land_and_fail_prob=0.15,
                        )
                    )

            # Finish all runs started before the restore.
            while active:
                run = rng.choice(active)
                run.step()
                total_steps += 1
                if run.done:
                    assert run.report is not None
                    assert run.report.outcome is not FenceOutcome.STOPPED
                    active.remove(run)

            # Ensure the credit store holds a positive mark before restoring below it.
            if (store.get_pool_book_mark(book_id) or 0) < 1:
                assert plain.check().outcome is FenceOutcome.OPEN
            store_mark = store.get_pool_book_mark(book_id)
            assert store_mark is not None and store_mark >= 1

            restored_mark = rng.randint(0, store_mark - 1)
            _simulate_restore(pool, mark=restored_mark, clear_verified=True)

            post_restore = [
                _SteppedRun(
                    pool,
                    store,
                    book_id=lambda bid=book_id: bid,
                    rng=rng,
                    read_fail_prob=0.25,
                    write_fail_prob=0.0,
                    land_and_fail_prob=0.0,
                )
                for _ in range(4)
            ]
            completed_after_restore: list[_SteppedRun] = []
            while post_restore:
                run = rng.choice(post_restore)
                run.step()
                total_steps += 1
                if run.done:
                    post_restore.remove(run)
                    completed_after_restore.append(run)

            # Ensure at least one run succeeded at reading even if all four random reads failed.
            if not any(r.read_succeeded for r in completed_after_restore):
                extra = _SteppedRun(
                    pool,
                    store,
                    book_id=lambda bid=book_id: bid,
                    rng=rng,
                    read_fail_prob=0.0,
                    write_fail_prob=0.0,
                    land_and_fail_prob=0.0,
                )
                while not extra.done:
                    extra.step()
                completed_after_restore.append(extra)

            succeeded_reads = [r for r in completed_after_restore if r.read_succeeded]
            assert succeeded_reads
            for run in completed_after_restore:
                assert run.report is not None
                if run.read_succeeded:
                    assert run.report.outcome is FenceOutcome.STOPPED
                    assert run.report.stop_reason == STOP_REASON_RESTORED
                else:
                    assert run.report.outcome is FenceOutcome.UNVERIFIED
            assert store.get_pool_book_mark(book_id) == store_mark
            assert plain.state().stop_reason == STOP_REASON_RESTORED
            assert len(_fence_events(pool)) == 1

    assert total_steps >= 400


def test_new_database_with_same_credit_store_starts_fresh_without_touching_old_book(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    store = InMemoryStore()
    with (
        _scratch_book(pg_dsn, admin_conn) as (pool_one, book_one, _s1),
        _scratch_book(pg_dsn, admin_conn) as (pool_two, book_two, _s2),
    ):
        id_one = book_one.book_id()
        id_two = book_two.book_id()
        assert id_one != id_two

        fence_one = BookFence(pool_one, store, book_id=book_one.book_id)
        for _ in range(3):
            assert fence_one.check().outcome is FenceOutcome.OPEN
        assert store.get_pool_book_mark(id_one) == 3

        fence_two = BookFence(pool_two, store, book_id=book_two.book_id)
        first = fence_two.check()
        assert first == FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1)
        assert store.get_pool_book_mark(id_two) == 1
        assert store.get_pool_book_mark(id_one) == 3


def test_invalid_or_unreadable_store_mark_is_unverified_never_stopped_or_open(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    store = InMemoryStore()
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        book_id = book.book_id()
        fence = BookFence(pool, store, book_id=book.book_id)
        assert fence.check().outcome is FenceOutcome.OPEN

        store.pool_book_marks[book_id] = {"mark": "corrupt"}
        unreadable = fence.check()
        assert unreadable.outcome is FenceOutcome.UNVERIFIED
        assert unreadable.error_type == "ValueError"
        assert fence.state().mark == 1
        assert fence.state().stopped_at is None

        bad_values: list[Any] = [-1, -50, True, False, 1.5, "5", object()]
        for bad in bad_values:
            bad_marks = _WrappedMarks(store, on_get=lambda _bid, _fn, v=bad: v)
            bad_fence = BookFence(pool, bad_marks, book_id=book.book_id)
            report = bad_fence.check()
            assert report.outcome is FenceOutcome.UNVERIFIED
            assert report.error_type == "ValueError"
            assert bad_fence.state().mark == 1
            assert bad_fence.state().stopped_at is None


def test_require_verified_boundaries_and_refusals(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, store, book_id=book.book_id)

        # Never verified.
        caplog.clear()
        caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.fence")
        with pytest.raises(BookStopped) as never_err:
            fence.require_verified()
        assert never_err.value.reason == "unverified"
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert records[0].getMessage() == "auction_fence.refused reason=unverified"

        # Just verified.
        assert fence.check().outcome is FenceOutcome.OPEN
        caplog.clear()
        fence.require_verified()
        assert _fence_log_records(caplog) == []

        # Just inside the verification window on the database clock.
        with pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE auction_fence
                SET verified_at = clock_timestamp() - make_interval(secs => %s)
                WHERE singleton
                """,
                [VERIFIED_MAX_AGE_SECONDS - 5],
            )
        fence.require_verified()

        # Just outside the verification window on the database clock.
        with pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE auction_fence
                SET verified_at = clock_timestamp() - make_interval(secs => %s)
                WHERE singleton
                """,
                [VERIFIED_MAX_AGE_SECONDS + 5],
            )
        caplog.clear()
        with pytest.raises(BookStopped) as stale_err:
            fence.require_verified()
        assert stale_err.value.reason == "unverified"
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert records[0].getMessage() == "auction_fence.refused reason=unverified"

        # Stopped takes precedence even with a fresh verified_at.
        with pool.connection() as conn, conn.transaction():
            conn.execute(
                "UPDATE auction_fence SET verified_at = clock_timestamp() WHERE singleton"
            )
        fence.stop()
        caplog.clear()
        with pytest.raises(BookStopped) as stopped_err:
            fence.require_verified()
        assert stopped_err.value.reason == "stopped"
        assert _fence_log_records(caplog) == []

        # Missing row.
        with pool.connection() as conn, conn.transaction():
            conn.execute("ALTER TABLE auction_fence DISABLE TRIGGER auction_fence_never_removed")
            conn.execute("DELETE FROM auction_fence")
            conn.execute("ALTER TABLE auction_fence ENABLE TRIGGER auction_fence_never_removed")
        caplog.clear()
        with pytest.raises(BookStopped) as missing_row_err:
            fence.require_verified()
        assert missing_row_err.value.reason == "missing"
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        assert records[0].getMessage() == "auction_fence.missing"

        # Missing table.
        with pool.connection() as conn, conn.transaction():
            conn.execute("DROP TABLE auction_fence")
        caplog.clear()
        with pytest.raises(BookStopped) as missing_table_err:
            fence.require_verified()
        assert missing_table_err.value.reason == "missing"
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        assert records[0].getMessage() == "auction_fence.missing"

        caplog.clear()
        with pytest.raises(BookStopped) as state_missing_err:
            fence.state()
        assert state_missing_err.value.reason == "missing"
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].getMessage() == "auction_fence.missing"


def test_missing_table_and_missing_row_for_check_log_once(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()

    # Whole schema missing: book.book_id() raises UndefinedTable.
    with _scratch_book(pg_dsn, admin_conn, apply_schema=False) as (pool, book, _schema):
        fence = BookFence(pool, store, book_id=book.book_id)
        caplog.clear()
        caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.fence")
        report = fence.check()
        assert report == FenceReport(
            outcome=FenceOutcome.UNVERIFIED,
            error_type="UndefinedTable",
        )
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        assert records[0].getMessage() == "auction_fence.missing"

    # Only auction_fence missing: advance transaction raises UndefinedTable.
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, store, book_id=book.book_id)
        with pool.connection() as conn, conn.transaction():
            conn.execute("ALTER TABLE auction_fence DISABLE TRIGGER auction_fence_never_removed")
            conn.execute("DELETE FROM auction_fence")
            conn.execute("ALTER TABLE auction_fence ENABLE TRIGGER auction_fence_never_removed")

        caplog.clear()
        caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.fence")
        missing_row = fence.check()
        assert missing_row == FenceReport(
            outcome=FenceOutcome.UNVERIFIED,
            error_type="BookStopped",
        )
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        assert records[0].getMessage() == "auction_fence.missing"

        with pool.connection() as conn, conn.transaction():
            conn.execute("DROP TABLE auction_fence")

        caplog.clear()
        missing_table = fence.check()
        assert missing_table == FenceReport(
            outcome=FenceOutcome.UNVERIFIED,
            error_type="UndefinedTable",
        )
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        assert records[0].getMessage() == "auction_fence.missing"


def test_stop_behavior_failures_and_restore_protection(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Running book: stop once, stop twice, check afterwards, and restore to before stop.
    store = InMemoryStore()
    wrapped = _WrappedMarks(store)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)
        for _ in range(3):
            assert fence.check().outcome is FenceOutcome.OPEN

        wrapped.put_calls = 0
        stopped = fence.stop()
        assert stopped.mark == 3
        assert stopped.stopped_at is not None
        assert stopped.stop_reason == STOP_REASON_OPERATOR
        assert stopped.stop_ledger_mark == 4
        assert fence.ledger_mark() == 4
        assert wrapped.put_calls == 1
        assert _fence_events(pool) == [
            ("book_stopped", "", {"reason": STOP_REASON_OPERATOR, "mark": 3, "ledger_mark": 4})
        ]

        # Stopping a second time changes nothing and writes nothing.
        wrapped.put_calls = 0
        stopped_again = fence.stop()
        assert stopped_again == stopped
        assert wrapped.put_calls == 0
        assert len(_fence_events(pool)) == 1

        # A check after stop reports STOPPED and never writes to the credit store.
        wrapped.put_calls = 0
        assert fence.check() == FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=3,
            ledger_mark=4,
            stop_reason=STOP_REASON_OPERATOR,
        )
        assert wrapped.put_calls == 0

        # Restoring to the moment just before stop() is caught as reason='restored'.
        _simulate_restore(pool, mark=3, clear_stop=True)
        restored_check = fence.check()
        assert restored_check == FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=3,
            ledger_mark=4,
            stop_reason=STOP_REASON_RESTORED,
        )

    # 2. Credit store read failure during stop(): book stops anyway, second call finishes.
    store_read_fail = InMemoryStore()
    fail_read = {"on": False}

    def maybe_fail_get(bid: str, real_get: Callable[[str], int | None]) -> int | None:
        if fail_read["on"]:
            raise RuntimeError("secret-stop-read-error")
        return real_get(bid)

    wrapped_read = _WrappedMarks(store_read_fail, on_get=maybe_fail_get)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped_read, book_id=book.book_id)
        assert fence.check().outcome is FenceOutcome.OPEN
        assert fence.check().outcome is FenceOutcome.OPEN

        fail_read["on"] = True
        with pytest.raises(BookMarkUnavailable) as read_err:
            fence.stop()
        assert read_err.value.error_type == "RuntimeError"
        assert read_err.value.__cause__ is None
        assert read_err.value.__context__ is None
        assert "secret-stop-read-error" not in str(read_err.value)
        state = fence.state()
        assert state.stopped_at is not None
        assert state.stop_reason == STOP_REASON_OPERATOR
        assert state.stop_ledger_mark == 3
        assert store_read_fail.get_pool_book_mark(book.book_id()) == 2

        fail_read["on"] = False
        finished = fence.stop()
        assert finished == state
        assert fence.ledger_mark() == 3
        assert len(_fence_events(pool)) == 1

    # 3. Credit store write failure during stop(): book stops anyway, second call finishes.
    store_write_fail = InMemoryStore()
    fail_write = {"on": True}

    def maybe_fail_put(bid: str, mark: int, real_put: Callable[[str, int], None]) -> None:
        if fail_write["on"]:
            raise _ErrorTypeException("StoreUnavailable", "secret-stop-write-error")
        real_put(bid, mark)

    wrapped_write = _WrappedMarks(store_write_fail, on_put=maybe_fail_put)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped_write, book_id=book.book_id)
        with pytest.raises(BookMarkUnavailable) as write_err:
            fence.stop()
        assert write_err.value.error_type == "StoreUnavailable"
        assert write_err.value.__cause__ is None
        assert write_err.value.__context__ is None
        assert "secret-stop-write-error" not in str(write_err.value)
        state = fence.state()
        assert state.stopped_at is not None
        assert state.stop_reason == STOP_REASON_OPERATOR
        assert state.stop_ledger_mark == 1
        assert fence.ledger_mark() is None

        # Check while credit store still holds no mark logs ledger_mark=none.
        caplog.clear()
        caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.fence")
        assert fence.check() == FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=0,
            ledger_mark=None,
            stop_reason=STOP_REASON_OPERATOR,
        )
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].getMessage() == "auction_fence.stopped reason=operator book_mark=0 ledger_mark=none"

        fail_write["on"] = False
        finished = fence.stop()
        assert finished == state
        assert fence.ledger_mark() == 1
        assert len(_fence_events(pool)) == 1


def test_clear_refusals_recovery_and_late_write(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    store = InMemoryStore()
    fail_read = {"on": False}

    def maybe_fail_get(bid: str, real_get: Callable[[str], int | None]) -> int | None:
        if fail_read["on"]:
            raise RuntimeError("secret-clear-read-error")
        return real_get(bid)

    wrapped = _WrappedMarks(store, on_get=maybe_fail_get)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)

        # Bad ledger_mark types are refused before touching the credit store.
        wrapped.get_calls = 0
        for bad in (True, False, "1", 1.0, None):
            with pytest.raises(RuleError):
                fence.clear(ledger_mark=bad)  # type: ignore[arg-type]
        assert wrapped.get_calls == 0

        # Refuses a running book.
        for _ in range(5):
            assert fence.check().outcome is FenceOutcome.OPEN
        with pytest.raises(ClearRefused) as not_stopped:
            fence.clear(ledger_mark=5)
        assert not_stopped.value.reason == "not_stopped"

        # Restore to mark 3 so check() stops the book with stop_ledger_mark = 5.
        _simulate_restore(pool, mark=3)
        assert fence.check() == FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=3,
            ledger_mark=5,
            stop_reason=STOP_REASON_RESTORED,
        )

        # Failed credit store read raises BookMarkUnavailable and leaves stop intact.
        fail_read["on"] = True
        with pytest.raises(BookMarkUnavailable) as read_err:
            fence.clear(ledger_mark=5)
        assert read_err.value.error_type == "RuntimeError"
        assert read_err.value.__cause__ is None
        assert read_err.value.__context__ is None
        assert fence.state().stopped_at is not None
        fail_read["on"] = False

        # Wrong mark is refused without modifying the stop.
        with pytest.raises(ClearRefused) as other_mark:
            fence.clear(ledger_mark=4)
        assert other_mark.value.reason == "other_mark"
        assert fence.state().stopped_at is not None

        # Clearing a restored stop takes both marks past 5 and clears the stop and verified_at.
        wrapped.put_calls = 0
        cleared = fence.clear(ledger_mark=5)
        assert wrapped.put_calls == 1
        assert cleared.mark == 6
        assert store.get_pool_book_mark(book.book_id()) == 6
        assert cleared.verified_at is None
        assert cleared.stopped_at is None
        assert cleared.stop_reason == ""
        assert cleared.stop_ledger_mark is None
        assert _fence_events(pool)[-1] == (
            "book_cleared",
            "",
            {"mark": 6, "ledger_mark": 5},
        )

        # verified_at is empty after clear, so require_verified refuses until a check runs.
        with pytest.raises(BookStopped) as unverified_err:
            fence.require_verified()
        assert unverified_err.value.reason == "unverified"

        # Next two runs open cleanly and re-verify the book.
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=7, ledger_mark=7)
        fence.require_verified()
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=8, ledger_mark=8)

        # Clearing an operator stop, followed by a late credit-store write of stop_ledger_mark.
        op_stopped = fence.stop()
        assert op_stopped.stop_ledger_mark == 9
        op_cleared = fence.clear(ledger_mark=9)
        assert op_cleared.mark == 10
        assert op_cleared.verified_at is None
        assert op_cleared.stopped_at is None

        # Simulate a late write of stop_ledger_mark arriving after clear.
        store.put_pool_book_mark(book.book_id(), 9)
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=11, ledger_mark=11)
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=12, ledger_mark=12)


def test_a_clear_command_cannot_be_used_for_a_later_stop(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    """Restored, cleared, and restored again before any run: the second stop has its own number."""
    store = InMemoryStore()
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, store, book_id=book.book_id)
        for _ in range(10):
            assert fence.check().outcome is FenceOutcome.OPEN
        _simulate_restore(pool, mark=5)
        assert fence.check().outcome is FenceOutcome.STOPPED
        assert fence.clear(ledger_mark=10).mark == 11

        _simulate_restore(pool, mark=5)
        assert fence.check().outcome is FenceOutcome.STOPPED
        assert fence.state().stop_ledger_mark == 11
        with pytest.raises(ClearRefused) as refused:
            fence.clear(ledger_mark=10)
        assert refused.value.reason == "other_mark"
        assert fence.state().stopped_at is not None


@pytest.mark.parametrize("written", [False, True])
def test_clear_that_cannot_write_the_credit_store_leaves_the_book_stopped(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    written: bool,
) -> None:
    """Whether the failed write took effect or not, its number cannot clear a stop after another restore."""
    store = InMemoryStore()
    fail_write = {"on": False}

    def maybe_fail_put(bid: str, mark: int, real_put: Callable[[str, int], None]) -> None:
        if not fail_write["on"] or written:
            real_put(bid, mark)
        if fail_write["on"]:
            raise _ErrorTypeException("StoreUnavailable", "secret-clear-write-error")

    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, _WrappedMarks(store, on_put=maybe_fail_put), book_id=book.book_id)
        for _ in range(10):
            assert fence.check().outcome is FenceOutcome.OPEN
        _simulate_restore(pool, mark=5)
        assert fence.check().outcome is FenceOutcome.STOPPED
        stopped = fence.state()
        events = _fence_events(pool)
        assert stopped.stop_ledger_mark == 10

        fail_write["on"] = True
        with pytest.raises(BookMarkUnavailable) as unavailable:
            fence.clear(ledger_mark=10)
        assert unavailable.value.error_type == "StoreUnavailable"
        assert unavailable.value.__cause__ is None
        assert unavailable.value.__context__ is None
        assert fence.state() == stopped
        assert _fence_events(pool) == events
        fail_write["on"] = False
        assert fence.check().outcome is FenceOutcome.STOPPED

        if written:
            with pytest.raises(ClearRefused) as moved:
                fence.clear(ledger_mark=10)
            assert moved.value.reason == "mark_moved"
            assert fence.state() == stopped
            assert fence.stop().stop_ledger_mark == 11
            assert fence.clear(ledger_mark=11).mark == 12
        else:
            assert fence.clear(ledger_mark=10).mark == 11
        assert store.get_pool_book_mark(book.book_id()) == fence.state().mark

        _simulate_restore(pool, mark=5)
        assert fence.check().outcome is FenceOutcome.STOPPED
        with pytest.raises(ClearRefused) as refused:
            fence.clear(ledger_mark=10)
        assert refused.value.reason == "other_mark"
        assert fence.state().stopped_at is not None


def test_clear_is_refused_if_the_stop_changes_while_it_writes_the_credit_store(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    """A `stop` that records a new number between the two halves of a `clear` wins."""
    store = InMemoryStore()
    meanwhile: list[Callable[[], object]] = []

    def put_then(bid: str, mark: int, real_put: Callable[[str, int], None]) -> None:
        real_put(bid, mark)
        if meanwhile:
            meanwhile.pop()()

    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, _WrappedMarks(store, on_put=put_then), book_id=book.book_id)
        other = BookFence(pool, store, book_id=book.book_id)
        assert fence.check().outcome is FenceOutcome.OPEN
        assert fence.stop().stop_ledger_mark == 2

        meanwhile.append(other.stop)
        with pytest.raises(ClearRefused) as changed:
            fence.clear(ledger_mark=2)
        assert changed.value.reason == "other_mark"
        assert (fence.state().stopped_at is None, fence.state().stop_ledger_mark) == (False, 3)

        meanwhile.append(lambda: other.stop() and other.clear(ledger_mark=4))
        with pytest.raises(ClearRefused) as cleared:
            fence.clear(ledger_mark=3)
        assert cleared.value.reason == "not_stopped"
        assert fence.state().mark == store.get_pool_book_mark(book.book_id()) == 5


@pytest.mark.parametrize("restored_to", [0, 9, 10])
def test_a_book_put_back_while_a_run_checks_it_is_stopped_and_not_verified(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    restored_to: int,
) -> None:
    """The run's own mark is gone when it comes to confirm it."""
    store = InMemoryStore()
    restore_now = {"on": False}

    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):

        def put_then_restore(bid: str, mark: int, real_put: Callable[[str, int], None]) -> None:
            real_put(bid, mark)
            if restore_now["on"]:
                _simulate_restore(pool, mark=restored_to, clear_verified=True)

        fence = BookFence(
            pool, _WrappedMarks(store, on_put=put_then_restore), book_id=book.book_id
        )
        for _ in range(10):
            assert fence.check().outcome is FenceOutcome.OPEN
        restore_now["on"] = True
        assert fence.check() == FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=restored_to,
            ledger_mark=11,
            stop_reason=STOP_REASON_RESTORED,
        )
        state = fence.state()
        assert state.stopped_at is not None
        assert state.verified_at is None
        assert (state.mark, state.stop_ledger_mark) == (restored_to, 11)
        assert _fence_events(pool) == [
            (
                "book_stopped",
                "",
                {"reason": STOP_REASON_RESTORED, "mark": restored_to, "ledger_mark": 11},
            )
        ]


def test_clear_refuses_a_credit_store_that_moved_past_the_stop(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    """Another copy of the book that still runs rounds cannot slip past a reconciliation."""
    store = InMemoryStore()
    wrapped = _WrappedMarks(store)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)
        for _ in range(5):
            assert fence.check().outcome is FenceOutcome.OPEN
        _simulate_restore(pool, mark=3)
        assert fence.check().outcome is FenceOutcome.STOPPED
        assert fence.state().stop_ledger_mark == 5

        # The database this book was copied from runs two more rounds.
        store.put_pool_book_mark(book.book_id(), 7)
        before = fence.state()
        with pytest.raises(ClearRefused) as moved:
            fence.clear(ledger_mark=5)
        assert moved.value.reason == "mark_moved"
        assert fence.state() == before
        assert len(_fence_events(pool)) == 1

        # `stop` records where the credit store is now, keeping the first stop's
        # moment and reason, and writes nothing to the credit store.
        wrapped.put_calls = 0
        again = fence.stop()
        assert (again.stopped_at, again.stop_reason) == (before.stopped_at, STOP_REASON_RESTORED)
        assert (again.mark, again.stop_ledger_mark) == (3, 7)
        assert wrapped.put_calls == 0
        assert _fence_events(pool)[1:] == [
            ("book_stopped", "", {"reason": STOP_REASON_RESTORED, "mark": 3, "ledger_mark": 7})
        ]
        with pytest.raises(ClearRefused) as other:
            fence.clear(ledger_mark=5)
        assert other.value.reason == "other_mark"
        assert fence.clear(ledger_mark=7).mark == 8
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=9, ledger_mark=9)


def test_stop_of_a_restored_book_that_could_not_read_the_credit_store(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    """The mark a stop records is the credit store's once it can be read, so `clear` names it."""
    store = InMemoryStore()
    fail_read = {"on": False}

    def maybe_fail_get(bid: str, real_get: Callable[[str], int | None]) -> int | None:
        if fail_read["on"]:
            raise RuntimeError("the credit store is down")
        return real_get(bid)

    fence_marks = _WrappedMarks(store, on_get=maybe_fail_get)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, fence_marks, book_id=book.book_id)
        for _ in range(10):
            assert fence.check().outcome is FenceOutcome.OPEN
        _simulate_restore(pool, mark=5)
        fail_read["on"] = True
        with pytest.raises(BookMarkUnavailable):
            fence.stop()
        assert fence.state().stop_ledger_mark == 6
        fail_read["on"] = False
        with pytest.raises(ClearRefused) as moved:
            fence.clear(ledger_mark=6)
        assert moved.value.reason == "mark_moved"
        assert fence.stop().stop_ledger_mark == 10
        assert fence.ledger_mark() == 10
        assert fence.clear(ledger_mark=10).mark == 11


def test_check_store_call_counts_and_ledger_mark_passthrough(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    store = InMemoryStore()
    fail_mode = {"read": False, "write": False}

    def on_get(bid: str, real_get: Callable[[str], int | None]) -> int | None:
        if fail_mode["read"]:
            raise RuntimeError("boom-read")
        return real_get(bid)

    def on_put(bid: str, mark: int, real_put: Callable[[str, int], None]) -> None:
        if fail_mode["write"]:
            raise RuntimeError("boom-write")
        real_put(bid, mark)

    wrapped = _WrappedMarks(store, on_get=on_get, on_put=on_put)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)

        # Normal OPEN check: 1 read, 1 write.
        wrapped.get_calls = 0
        wrapped.put_calls = 0
        assert fence.check().outcome is FenceOutcome.OPEN
        assert (wrapped.get_calls, wrapped.put_calls) == (1, 1)

        # Failed read: 1 read, 0 writes.
        fail_mode["read"] = True
        wrapped.get_calls = 0
        wrapped.put_calls = 0
        assert fence.check().outcome is FenceOutcome.UNVERIFIED
        assert (wrapped.get_calls, wrapped.put_calls) == (1, 0)

        # ledger_mark() lets exceptions pass directly.
        with pytest.raises(RuntimeError, match="boom-read"):
            fence.ledger_mark()
        fail_mode["read"] = False
        assert fence.ledger_mark() == 1

        # Failed write: 1 read, 1 write.
        fail_mode["write"] = True
        wrapped.get_calls = 0
        wrapped.put_calls = 0
        assert fence.check().outcome is FenceOutcome.UNVERIFIED
        assert (wrapped.get_calls, wrapped.put_calls) == (1, 1)
        fail_mode["write"] = False

        # Restore -> STOPPED: 1 read, 0 writes.
        _simulate_restore(pool, mark=0)
        wrapped.get_calls = 0
        wrapped.put_calls = 0
        assert fence.check().outcome is FenceOutcome.STOPPED
        assert (wrapped.get_calls, wrapped.put_calls) == (1, 0)

        # Already stopped -> STOPPED: 1 read, 0 writes.
        wrapped.get_calls = 0
        wrapped.put_calls = 0
        assert fence.check().outcome is FenceOutcome.STOPPED
        assert (wrapped.get_calls, wrapped.put_calls) == (1, 0)


def test_store_pool_rounds_pause_malformed_rows_raise_across_backends() -> None:
    """Missing row reads False; any row without a boolean paused value raises ValueError."""
    import json

    from tests.fakes.postgres import postgres_store_on, sqlite_postgres_conn
    from tests.fakes.spanner import make_fake_store
    from trusted_router.storage_pool_book_marks import (
        POOL_ROUNDS_PAUSE_ID,
        POOL_ROUNDS_PAUSE_KIND,
    )

    malformed_dict_bodies: list[dict[str, Any]] = [
        {},
        {"updated_at": "2026-12-08T00:00:00Z"},
        {"paused": 0, "updated_at": "2026-12-08T00:00:00Z"},
        {"paused": 1, "updated_at": "2026-12-08T00:00:00Z"},
        {"paused": "true", "updated_at": "2026-12-08T00:00:00Z"},
        {"paused": "false", "updated_at": "2026-12-08T00:00:00Z"},
        {"paused": None, "updated_at": "2026-12-08T00:00:00Z"},
    ]

    # A pause outlives releases, so the key it is stored under must not change.
    assert (POOL_ROUNDS_PAUSE_KIND, POOL_ROUNDS_PAUSE_ID) == ("pool_rounds_pause", "pause")

    # 1. InMemoryStore: missing row is False, stored shape has paused and updated_at, malformed raises.
    mem = InMemoryStore()
    assert mem.get_pool_rounds_paused() is False
    mem.put_pool_rounds_paused(True)
    stored = mem.pool_rounds_pause[POOL_ROUNDS_PAUSE_ID]
    assert stored["paused"] is True
    assert isinstance(stored["updated_at"], str) and stored["updated_at"]
    for body in [*malformed_dict_bodies, "not-a-dict", 123, None]:
        mem.pool_rounds_pause[POOL_ROUNDS_PAUSE_ID] = body
        with pytest.raises(ValueError):
            mem.get_pool_rounds_paused()
    mem.reset()
    assert mem.get_pool_rounds_paused() is False

    # 2. SpannerStore (over fake): stored under kind='pool_rounds_pause', id='pause', malformed raises.
    spanner_store, spanner_db = make_fake_store()
    assert spanner_store.get_pool_rounds_paused() is False
    spanner_store.put_pool_rounds_paused(True)
    spanner_row = spanner_db.rows[(POOL_ROUNDS_PAUSE_KIND, POOL_ROUNDS_PAUSE_ID)]
    parsed_spanner = json.loads(spanner_row.body)
    assert parsed_spanner["paused"] is True
    assert isinstance(parsed_spanner["updated_at"], str) and parsed_spanner["updated_at"]
    for body in malformed_dict_bodies:
        spanner_row.body = json.dumps(body)
        with pytest.raises(ValueError):
            spanner_store.get_pool_rounds_paused()

    # 3. PostgresStore (over SQLite fake): stored under kind='pool_rounds_pause', id='pause', malformed raises.
    conn = sqlite_postgres_conn()
    try:
        pg_store = postgres_store_on(conn)
        assert pg_store.get_pool_rounds_paused() is False
        pg_store.put_pool_rounds_paused(True)
        assert pg_store.get_pool_rounds_paused() is True
        row = conn.execute(
            "SELECT body FROM tr_entities WHERE kind = %s AND id = %s",
            (POOL_ROUNDS_PAUSE_KIND, POOL_ROUNDS_PAUSE_ID),
        ).fetchone()
        assert row is not None
        parsed_pg = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        assert parsed_pg["paused"] is True
        assert isinstance(parsed_pg["updated_at"], str) and parsed_pg["updated_at"]
        for body in malformed_dict_bodies:
            conn.execute(
                "UPDATE tr_entities SET body = %s WHERE kind = %s AND id = %s",
                (json.dumps(body), POOL_ROUNDS_PAUSE_KIND, POOL_ROUNDS_PAUSE_ID),
            )
            with pytest.raises(ValueError):
                pg_store.get_pool_rounds_paused()
    finally:
        conn._raw.close()


def test_check_when_rounds_paused_warns_and_writes_nothing(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A paused switch returns PAUSED, logs WARNING, and touches neither the mark nor the book."""
    store = InMemoryStore()
    wrapped = _WrappedMarks(store)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)

        # Paused before any mark exists in the credit store.
        fence.set_paused(True)
        wrapped.get_calls = 0
        wrapped.put_calls = 0
        wrapped.get_pause_calls = 0
        wrapped.put_pause_calls = 0
        caplog.clear()
        caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.fence")
        first_paused = fence.check()
        assert first_paused == FenceReport(outcome=FenceOutcome.PAUSED)
        assert (wrapped.get_calls, wrapped.get_pause_calls) == (0, 1)
        assert (wrapped.put_calls, wrapped.put_pause_calls) == (0, 0)
        assert fence.state().mark == 0
        assert fence.state().verified_at is None
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert records[0].getMessage() == "auction_fence.paused"

        # Resume, open once, then pause again: mark is not read and book state does not move.
        fence.set_paused(False)
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1)
        verified_before = fence.state().verified_at
        fence.set_paused(True)
        wrapped.get_calls = 0
        wrapped.put_calls = 0
        wrapped.get_pause_calls = 0
        wrapped.put_pause_calls = 0
        caplog.clear()
        paused_again = fence.check()
        assert paused_again == FenceReport(outcome=FenceOutcome.PAUSED)
        assert (wrapped.get_calls, wrapped.get_pause_calls) == (0, 1)
        assert (wrapped.put_calls, wrapped.put_pause_calls) == (0, 0)
        assert fence.state().mark == 1
        assert fence.state().verified_at == verified_before
        assert fence.ledger_mark() == 1
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert records[0].getMessage() == "auction_fence.paused"


def test_check_when_paused_never_touches_exchange_or_mark(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When paused, check() returns PAUSED even if pool, book_id, and mark reads raise."""

    class _DeadPool:
        def __getattr__(self, name: str) -> Any:
            raise psycopg.OperationalError(f"exchange down on {name}")

    def _dead_book_id() -> str:
        raise psycopg.OperationalError("exchange down on book_id")

    store = InMemoryStore()
    store.put_pool_rounds_paused(True)
    wrapped = _WrappedMarks(
        store,
        on_get=lambda _bid, _real: (_ for _ in ()).throw(RuntimeError("mark must not be read")),
    )
    fence = BookFence(_DeadPool(), wrapped, book_id=_dead_book_id)  # type: ignore[arg-type]

    caplog.clear()
    caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.fence")
    report = fence.check()
    assert report == FenceReport(outcome=FenceOutcome.PAUSED)
    assert (wrapped.get_calls, wrapped.get_pause_calls) == (0, 1)
    assert (wrapped.put_calls, wrapped.put_pause_calls) == (0, 0)
    records = _fence_log_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].getMessage() == "auction_fence.paused"


def test_check_pause_read_failure_or_invalid_value_is_unverified_in_read_pause(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing or non-boolean pause read fails closed as UNVERIFIED at step=read_pause."""
    store = InMemoryStore()
    pause_behavior: dict[str, Any] = {"mode": "ok", "value": False}

    def on_get_pause(real_get: Callable[[], bool]) -> Any:
        if pause_behavior["mode"] == "raise":
            raise pause_behavior["value"]
        if pause_behavior["mode"] == "return":
            return pause_behavior["value"]
        return real_get()

    wrapped = _WrappedMarks(store, on_get_pause=on_get_pause)
    with _scratch_book(pg_dsn, admin_conn) as (pool, book, _schema):
        fence = BookFence(pool, wrapped, book_id=book.book_id)
        assert fence.check() == FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1)

        caplog.clear()
        caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.fence")
        pause_behavior["mode"] = "raise"
        pause_behavior["value"] = RuntimeError("secret-pause-read-error")
        err_report = fence.check()
        assert err_report == FenceReport(
            outcome=FenceOutcome.UNVERIFIED,
            book_mark=None,
            ledger_mark=None,
            error_type="RuntimeError",
        )
        assert fence.state().mark == 1
        records = _fence_log_records(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        assert "auction_fence.unverified step=read_pause error_type=RuntimeError where=" in records[0].getMessage()
        assert "secret-pause-read-error" not in records[0].getMessage()

        pause_behavior["mode"] = "return"
        for bad in (None, 0, 1, "false", "true"):
            pause_behavior["value"] = bad
            bad_report = fence.check()
            assert bad_report == FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                book_mark=None,
                ledger_mark=None,
                error_type="ValueError",
            )
            assert fence.state().mark == 1


def test_fence_paused_and_set_paused_wrap_store_errors_without_touching_book() -> None:
    """paused() and set_paused() need no exchange database and wrap store failures in BookMarkUnavailable."""

    class _ForbiddenPool:
        def connection(self) -> Any:
            raise AssertionError("paused and set_paused must not touch the exchange database")

    def _forbidden_book_id() -> str:
        raise AssertionError("paused and set_paused must not read book_id")

    store = InMemoryStore()
    fail_state: dict[str, BaseException | None] = {"get": None, "put": None}

    def on_get_pause(real_get: Callable[[], bool]) -> bool:
        if fail_state["get"] is not None:
            raise fail_state["get"]
        return real_get()

    def on_put_pause(paused: bool, real_put: Callable[[bool], None]) -> None:
        if fail_state["put"] is not None:
            raise fail_state["put"]
        real_put(paused)

    wrapped = _WrappedMarks(store, on_get_pause=on_get_pause, on_put_pause=on_put_pause)
    fence = BookFence(_ForbiddenPool(), wrapped, book_id=_forbidden_book_id)  # type: ignore[arg-type]

    assert fence.paused() is False
    fence.set_paused(True)
    assert fence.paused() is True
    fence.set_paused(False)
    assert fence.paused() is False

    for bad in (0, 1, "true", None):
        with pytest.raises(ValueError):
            fence.set_paused(bad)  # type: ignore[arg-type]

    fail_state["get"] = _ErrorTypeException("StoreUnavailable", "secret-paused-get")
    with pytest.raises(BookMarkUnavailable) as get_err:
        fence.paused()
    assert get_err.value.error_type == "StoreUnavailable"
    assert get_err.value.__cause__ is None
    assert get_err.value.__context__ is None
    assert "secret-paused-get" not in str(get_err.value)

    fail_state["put"] = ConnectionError("secret-paused-put")
    with pytest.raises(BookMarkUnavailable) as put_err:
        fence.set_paused(True)
    assert put_err.value.error_type == "ConnectionError"
    assert put_err.value.__cause__ is None
    assert put_err.value.__context__ is None
    assert "secret-paused-put" not in str(put_err.value)
