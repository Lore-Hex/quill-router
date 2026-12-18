"""What a thread that a caller waits for spends in timed waits of its own.

A test's clock stands still and its caller waits for as long as its worker
takes, so that a busy machine decides nothing. Production still gives that
worker a budget, and a sleep added to it must not go unseen: each time.sleep()
and each timed wait on a condition (so on an event or a semaphore) that ran out
counts for the seconds it asked for, not for those that the machine took.

tests/conftest.py imports this before the application, which keeps references
of its own to time.sleep.
"""

from __future__ import annotations

import functools
import itertools
import threading
import time

_SLEEP = time.sleep
_COND_WAIT = threading.Condition.wait
_ORDER = itertools.count()
_THREAD = threading.local()


def mark() -> int:
    """This moment, for spent_since()."""
    return next(_ORDER)


def _spend(seconds: float) -> None:
    _THREAD.__dict__.setdefault("waits", []).append((next(_ORDER), seconds))


def spent_since(moment: int) -> float:
    """The seconds of the calling thread's own timed waits since then."""
    latest = itertools.takewhile(lambda wait: wait[0] > moment, reversed(_THREAD.__dict__.get("waits", [])))
    return sum(seconds for _, seconds in latest)


@functools.wraps(_SLEEP)
def _sleep(seconds: float, /) -> None:
    _SLEEP(seconds)
    _spend(seconds)


@functools.wraps(_COND_WAIT)
def _cond_wait(self: threading.Condition, timeout: float | None = None) -> bool:
    notified = _COND_WAIT(self, timeout)
    if not notified and timeout is not None and timeout > 0:
        _spend(timeout)
    return notified


time.sleep = _sleep
threading.Condition.wait = _cond_wait  # type: ignore[method-assign]
