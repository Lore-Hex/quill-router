"""tests/patience.py: what no_waiting() refuses, and what it leaves alone."""

from __future__ import annotations

import contextlib
import queue
import threading
import time
from collections.abc import Callable, Iterator

import pytest

from tests.patience import HANG, HOLD, no_waiting


@pytest.fixture
def running() -> Iterator[threading.Thread]:
    done = threading.Event()
    thread = threading.Thread(target=done.wait, daemon=True)
    thread.start()
    yield thread
    done.set()
    thread.join(HANG)


@pytest.mark.parametrize("wait", [
    lambda _: time.sleep(0), lambda _: threading.Event().wait(0), lambda _: queue.Queue().get(timeout=HANG),
    lambda running: running.join(HANG),
])
@pytest.mark.parametrize("swallowed", [False, True])
def test_a_wait_is_refused_also_when_the_code_swallows_the_error(
    running: threading.Thread, wait: Callable[[threading.Thread], object], swallowed: bool,
) -> None:
    with pytest.raises(AssertionError, match="^it waited: (sleep|wait|join)"):
        with no_waiting():
            with contextlib.suppress(Exception) if swallowed else contextlib.nullcontext():
                wait(running)


def test_other_threads_may_wait_and_everything_is_put_back() -> None:
    before = (threading.Condition.wait, threading.Thread.join, time.sleep)
    begin, release = threading.Event(), threading.Event()
    waiting: list[bool] = []
    released: list[bool] = []

    def other() -> None:
        begin.wait(HANG)
        waiting.append(True)
        released.append(release.wait(HOLD))

    thread = threading.Thread(target=other)
    thread.start()
    with no_waiting():
        begin.set()
        while not waiting:
            pass
        release.set()
    thread.join(HANG)
    assert released == [True]
    assert (threading.Condition.wait, threading.Thread.join, time.sleep) == before


def test_the_tests_own_failure_is_the_one_reported() -> None:
    with pytest.raises(ValueError, match="mine"):
        with no_waiting():
            with contextlib.suppress(AssertionError):
                time.sleep(0)
            raise ValueError("mine")
