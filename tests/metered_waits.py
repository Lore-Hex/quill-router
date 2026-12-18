"""What each thread has spent in timed waits: the time that a test's clocks share.

A test's clock stands still and a caller waits for as long as its worker takes,
so that a busy machine decides nothing. Production still gives the code under
test a budget, and a wait added to it must not go unseen, whichever clock the
test has and whoever waits. So each wait that ran out counts here for the
seconds it asked for, not for those that the machine took: time.sleep(), a
timed wait on a condition (so on an event or a semaphore), a timed join, an
event loop's sleep, timeout or call_later(), and what a FakeClock is asked to
sleep. A thread starts with the waits of the one that starts it, a pool's takes
those of the one that submits its work, and one that joins a thread or takes a
result is as late.

tests/conftest.py imports this before the application, which keeps references
of its own to time.sleep.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import itertools
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple

_SLEEP = time.sleep
_COND_WAIT = threading.Condition.wait
_START = threading.Thread.start
_JOIN = threading.Thread.join
_CALL_LATER = asyncio.BaseEventLoop.call_later
_TIMEOUT = asyncio.timeouts.timeout
_TIMED_OUT = asyncio.Timeout._on_timeout  # type: ignore[attr-defined]
_FUTURE = concurrent.futures.Future
_FUTURE_INIT = _FUTURE.__init__
_FUTURE_RUN = _FUTURE.set_running_or_notify_cancel
_FUTURE_RESULT = _FUTURE.result
_ORDER = itertools.count(1)


class Wait(NamedTuple):
    moment: int
    seconds: float
    # The id() of each clock that has moved by it already.
    counted: tuple[int, ...]
    before: Wait | None


def _thread() -> dict[str, Any]:
    return threading.current_thread().__dict__


def mark() -> int:
    """This moment, for spent_since()."""
    return next(_ORDER)


def _since(last: Wait | None, moment: int) -> Iterator[Wait]:
    while last is not None and last.moment > moment:
        yield last
        last = last.before


def spend(seconds: float, *counted: object) -> None:
    """The calling thread has waited so long, and these clocks have moved by it."""
    own = _thread()
    last = own.get("metered_last")
    now, ids = next(_ORDER), tuple(map(id, counted))
    if last is not None and last.moment == now - 1 and last.counted == ids:
        # No moment was marked since: one wait, so that many are soon added up.
        last, seconds = last.before, last.seconds + seconds
    own["metered_last"] = Wait(now, seconds, ids, last)


def spent_since(moment: int, *, unless_counted_by: object = None) -> float:
    """The seconds that the calling thread has waited since then."""
    clock = id(unless_counted_by)
    return sum(wait.seconds for wait in _since(_thread().get("metered_last"), moment) if clock not in wait.counted)


def waits_since(moment: int) -> list[Wait]:
    """The calling thread's, the latest first. A pool's thread that had nothing
    to do begins with its work, as late as the one that submitted it."""
    own = _thread()
    return list(_since(own.get("metered_last"), max(moment, own.get("metered_idle", 0))))


def catch_up(waits: list[Wait], moment: int) -> bool:
    """The calling thread goes on from what one that made these waits since then
    has done: it is as late as that one now. Whether it was not already."""
    was = _thread().get("metered_last")
    ahead = spent_since(moment)
    for wait in reversed(waits):
        passed = min(ahead, wait.seconds)
        ahead -= passed
        if wait.seconds > passed:
            now = next(_ORDER)
            own = _thread()
            own["metered_last"] = Wait(now, wait.seconds - passed, wait.counted, own.get("metered_last"))
    return _thread().get("metered_last") is not was


def _unheard(seconds: float) -> None:
    del seconds


# Told of each blocking wait that the calling thread made for real.
tell: Callable[[float], None] = _unheard


def _blocked(seconds: float) -> None:
    spend(seconds)
    tell(seconds)


@functools.wraps(_SLEEP)
def _sleep(seconds: float, /) -> None:
    _SLEEP(seconds)
    _blocked(seconds)


@functools.wraps(_COND_WAIT)
def _cond_wait(self: threading.Condition, timeout: float | None = None) -> bool:
    notified = _COND_WAIT(self, timeout)
    if not notified and timeout is not None and timeout > 0:
        _blocked(timeout)
    return notified


@functools.wraps(_START)
def _start(self: threading.Thread) -> None:
    self.__dict__.update(metered_last=_thread().get("metered_last"), metered_from=mark())
    _START(self)


@functools.wraps(_JOIN)
def _join(self: threading.Thread, timeout: float | None = None) -> None:
    _JOIN(self, timeout)
    if not self.is_alive():
        began = self.__dict__.get("metered_from", mark())
        catch_up(list(_since(self.__dict__.get("metered_last"), began)), began)
    elif timeout is not None and timeout > 0:
        _blocked(timeout)


class _Work:
    """What a future keeps for the thread that does its work, and of it."""

    def __init__(self) -> None:
        self.submitted = _thread().get("metered_last")
        self.began = mark()
        self.waits: list[Wait] = []


@functools.wraps(_FUTURE.__init__)
def _future_init(self: _FUTURE[Any]) -> None:
    _FUTURE_INIT(self)
    self.__dict__["metered"] = _Work()


@functools.wraps(_FUTURE.set_running_or_notify_cancel)
def _future_run(self: _FUTURE[Any]) -> bool:
    work: _Work = self.__dict__["metered"]
    own = _thread()
    started = own.get("metered_from", work.began)
    if catch_up(list(_since(work.submitted, started)), started):
        own["metered_idle"] = mark()
    return _FUTURE_RUN(self)


def _future_end(end: Callable[..., None]) -> Callable[..., None]:
    @functools.wraps(end)
    def ended(self: _FUTURE[Any], outcome: Any) -> None:
        work: _Work = self.__dict__["metered"]
        own = _thread()
        # All that the thread has waited: the work waited for what it did before.
        work.began = own.get("metered_from", work.began)
        work.waits = list(_since(own.get("metered_last"), work.began))
        end(self, outcome)

    return ended


@functools.wraps(_FUTURE.result)
def _future_result(self: _FUTURE[Any], timeout: float | None = None) -> Any:
    try:
        return _FUTURE_RESULT(self, timeout)
    finally:
        work: _Work = self.__dict__["metered"]
        if self.done():
            catch_up(work.waits, work.began)


def _timer_ran_out(delay: float, began: int) -> None:
    # Timers run side by side.
    left = delay - spent_since(began)
    if left > 0:
        spend(left)


@functools.wraps(_TIMEOUT)
def _timeout(delay: float | None) -> asyncio.Timeout:
    timeout = _TIMEOUT(delay)
    if delay is not None and not getattr(asyncio.get_running_loop(), "spends_its_own_time", False):
        timeout.__dict__["metered"] = (delay, mark())
    return timeout


def _timed_out(self: asyncio.Timeout) -> None:
    if "metered" in self.__dict__:
        _timer_ran_out(*self.__dict__["metered"])
    _TIMED_OUT(self)


@functools.wraps(_CALL_LATER)
def _call_later(
    self: asyncio.BaseEventLoop, delay: float, callback: Callable[..., object], *args: Any, context: Any = None
) -> asyncio.TimerHandle:
    if getattr(self, "spends_its_own_time", False):
        return _CALL_LATER(self, delay, callback, *args, context=context)
    began = mark()

    def ran_out(*args: Any) -> None:
        _timer_ran_out(delay, began)
        callback(*args)

    return _CALL_LATER(self, delay, ran_out, *args, context=context)


time.sleep = _sleep
threading.Condition.wait = _cond_wait  # type: ignore[method-assign]
threading.Thread.start = _start  # type: ignore[method-assign]
threading.Thread.join = _join  # type: ignore[method-assign]
asyncio.timeout = asyncio.timeouts.timeout = _timeout
asyncio.Timeout._on_timeout = _timed_out  # type: ignore[attr-defined]
asyncio.BaseEventLoop.call_later = _call_later  # type: ignore[method-assign]
_FUTURE.__init__ = _future_init  # type: ignore[method-assign]
_FUTURE.set_running_or_notify_cancel = _future_run  # type: ignore[method-assign]
_FUTURE.set_result = _future_end(_FUTURE.set_result)  # type: ignore[method-assign]
_FUTURE.set_exception = _future_end(_FUTURE.set_exception)  # type: ignore[method-assign]
_FUTURE.result = _future_result  # type: ignore[method-assign]
