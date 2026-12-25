"""tests/spanner_races.py must let a test fail for each thing it promises."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from tests import spanner_races
from tests.fakes.spanner import make_fake_store
from tests.spanner_races import run_threads
from trusted_router import storage_gcp_io


def _fail() -> None:
    raise ValueError("lost")


def test_answers_come_back_in_the_order_of_the_targets() -> None:
    assert run_threads([lambda i=i: i for i in range(5)]) == [0, 1, 2, 3, 4]


def test_a_failure_in_any_worker_is_the_tests() -> None:
    with pytest.raises(ValueError, match="lost"):
        run_threads([lambda: None, _fail])


def test_the_workers_have_all_read_before_any_of_them_writes() -> None:
    _store, db = make_fake_store()
    read: list[int] = []
    seen: list[int] = []

    def race(index: int) -> None:
        def body(_transaction: Any) -> None:
            read.append(index)

        db.run_in_transaction(body)
        seen.append(len(read))

    run_threads([lambda i=i: race(i) for i in range(4)], db=db)
    assert seen == [4, 4, 4, 4]


@pytest.mark.parametrize(("other", "error", "said"), [
    (lambda: None, AssertionError, "never met"), (_fail, ValueError, "lost")])
def test_a_worker_that_does_not_come_fails_the_race_and_holds_nobody_up(
    other: Any, error: type[Exception], said: str,
) -> None:
    _store, db = make_fake_store()
    with pytest.raises(error, match=said):
        run_threads([lambda: db.run_in_transaction(lambda _transaction: None), other], db=db)
    assert db._ready_barrier is None


def test_workers_that_hang_share_one_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    now, given = [50.0], []

    class Hung:
        ident = 1

        def __init__(self, **_options: Any) -> None: ...
        def start(self) -> None: ...
        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float) -> None:
            given.append(timeout)
            now[0] += timeout

    with monkeypatch.context() as patch:
        patch.setattr(spanner_races.threading, "Thread", Hung)
        patch.setattr(spanner_races.time, "monotonic", lambda: now[0])
        with pytest.raises(AssertionError, match="3 of 3 workers hang"):
            run_threads([lambda: None] * 3)
    guard, cleanup = spanner_races.HANG_GUARD_SECONDS, spanner_races.CLEANUP_SECONDS
    assert given == [guard, 0, 0, cleanup, 0, 0]


def test_a_worker_that_waits_for_a_hung_one_ends_with_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    _store, db = make_fake_store()
    waiting, committed, release = threading.Event(), threading.Event(), threading.Event()
    workers: list[threading.Thread] = []
    real_join = threading.Thread.join

    def waits_for_the_other() -> None:
        db.run_in_transaction(lambda _transaction: waiting.set())
        committed.set()

    def join(self: threading.Thread, timeout: float) -> None:
        # The guard is over as soon as the one worker waits for the other.
        workers.append(self)
        assert waiting.wait(spanner_races.HANG_GUARD_SECONDS)
        real_join(self, min(timeout, 0.05))

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "join", join)
        try:
            with pytest.raises(AssertionError, match="2 of 2 workers hang"):
                run_threads([waits_for_the_other, release.wait], db=db)
            # Well before its own wait at the meeting would end.
            assert committed.wait(spanner_races.HANG_GUARD_SECONDS / 2)
        finally:
            release.set()
    for worker in workers:
        worker.join(spanner_races.HANG_GUARD_SECONDS)
        assert not worker.is_alive()


@pytest.mark.parametrize("on_the_database", [False, True])
def test_a_worker_that_cannot_start_leaves_nothing_behind(
    monkeypatch: pytest.MonkeyPatch, on_the_database: bool,
) -> None:
    _store, db = make_fake_store()
    started: list[threading.Thread] = []
    real_start = threading.Thread.start

    def start(self: threading.Thread) -> None:
        if started:
            raise RuntimeError("can't start new thread")
        started.append(self)
        real_start(self)

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", start)
        with pytest.raises(RuntimeError, match="can't start"):
            run_threads(
                [lambda: db.run_in_transaction(lambda _transaction: None)] * 2,
                db=db if on_the_database else None)
    assert not started[0].is_alive()
    assert db._ready_barrier is None
    # Without a database it had not begun; with one, it commits without the other.
    assert db.commits == int(on_the_database)


def test_the_transports_budget_stands_still_while_the_workers_meet() -> None:
    _store, db = make_fake_store()
    real = storage_gcp_io.time

    def reads_the_clock() -> bool:
        before = storage_gcp_io.time.monotonic()
        db.run_in_transaction(lambda _transaction: None)
        return storage_gcp_io.time is not real and storage_gcp_io.time.monotonic() == before

    assert run_threads([reads_the_clock] * 2, db=db) == [True, True]
    assert storage_gcp_io.time is real
