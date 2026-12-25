"""tests/spanner_races.py must let a test fail for each thing it promises."""

from __future__ import annotations

from typing import Any

import pytest

from tests import spanner_races
from tests.fakes.spanner import make_fake_store
from tests.spanner_races import run_threads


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
    assert given == [spanner_races.HANG_GUARD_SECONDS, 0, 0]
