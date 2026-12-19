"""What each thread has spent in timed waits: the time that a test's clocks share.

A test's clock stands still and a caller waits for as long as its worker takes,
so that a busy machine decides nothing. Production still gives the code under
test a budget, and a wait added to it must not go unseen, whichever clock the
test has and whoever waits. So each wait that ran out counts here for the
seconds it asked for, not for those that the machine took: time.sleep(), a
timed wait on a condition (so on an event, a semaphore or a queue), a timed
join, an event loop's timers, and what a FakeClock is asked to sleep. A thread
starts with the waits of the one that starts it, a pool's takes those of the one
that submits its work, and one that joins a thread or takes a result is as late.

Two threads that wait at once, each for a clock of its own, are not told from
two that wait in turn: once one has joined the other, a clock may be later by
both, and is never earlier than by the longer. And a plain event, a queue or a
lock that one thread ends another's wait on hands on none of its waits: a test
that needs those has a PatientEvent.

tests/conftest.py imports this before the application, which keeps references
of its own to time.sleep.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import inspect
import itertools
import queue
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple

from anyio._backends._asyncio import CancelScope

_SLEEP = time.sleep
_COND_WAIT = threading.Condition.wait
_START = threading.Thread.start
_JOIN = threading.Thread.join
_LOOP_TIME = asyncio.BaseEventLoop.time
_CALL_AT = asyncio.BaseEventLoop.call_at
_FUTURE = concurrent.futures.Future
_FUTURE_INIT = _FUTURE.__init__
_FUTURE_RUN = _FUTURE.set_running_or_notify_cancel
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
    """The calling thread's, the latest first."""
    return list(_since(_thread().get("metered_last"), moment))


def catch_up(waits: list[Wait], moment: int) -> None:
    """The calling thread has waited for one that made these waits since then: it
    is as late as that one now."""
    ahead = spent_since(moment)
    for wait in reversed(waits):
        passed = min(ahead, wait.seconds)
        ahead -= passed
        if wait.seconds > passed:
            own = _thread()
            own["metered_last"] = Wait(next(_ORDER), wait.seconds - passed, wait.counted, own.get("metered_last"))
            tell(wait.seconds - passed, wait.counted)


def _unheard(seconds: float, counted: tuple[int, ...]) -> None:
    del seconds, counted


# Told of each wait that blocked the calling thread for real, its own or one of
# another thread that it waited for, and of the clocks that have moved by it.
tell: Callable[[float, tuple[int, ...]], None] = _unheard


def _blocked(seconds: float) -> None:
    spend(seconds)
    tell(seconds, ())


def _ran_out(seconds: float, began: int) -> None:
    """The calling thread has waited so long since then, if it had not yet."""
    left = seconds - spent_since(began)
    if left > 0:
        spend(left)


def _in_full(wait: Callable[..., Any], *ran_out: type[Exception]) -> Callable[..., Any]:
    """One that works out again, by the machine's clock, what is left of its
    timeout each time that it is woken: once it has run out, it was all of it."""
    signature = inspect.signature(wait)

    @functools.wraps(wait)
    def waits(*args: Any, **kwargs: Any) -> Any:
        began = mark()

        def spend_the_rest() -> None:
            asked = signature.bind(*args, **kwargs).arguments
            timeout = asked.get("timeout") if asked.get("block", True) else None
            if timeout is not None:
                _ran_out(timeout, began)

        try:
            answer = wait(*args, **kwargs)
        except ran_out:
            spend_the_rest()
            raise
        if not answer and not ran_out:
            spend_the_rest()
        return answer

    return waits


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
    if sum(wait.seconds for wait in _since(work.submitted, started)) > spent_since(started):
        # It had nothing to do: it goes on as a thread that was started now.
        own["metered_last"] = work.submitted
    return _FUTURE_RUN(self)


def _future_end(end: Callable[..., None]) -> Callable[..., None]:
    @functools.wraps(end)
    def ended(self: _FUTURE[Any], *args: Any, **kwargs: Any) -> None:
        work: _Work = self.__dict__["metered"]
        own = _thread()
        # All that the thread has waited: the work waited for what it did before.
        work.began = own.get("metered_from", work.began)
        work.waits = list(_since(own.get("metered_last"), work.began))
        end(self, *args, **kwargs)

    return ended


def _future_outcome(get: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(get)
    def outcome(self: _FUTURE[Any], timeout: float | None = None) -> Any:
        try:
            return get(self, timeout)
        finally:
            work: _Work = self.__dict__["metered"]
            if self.done():
                catch_up(work.waits, work.began)

    return outcome


@functools.wraps(_LOOP_TIME)
def _loop_time(self: asyncio.BaseEventLoop) -> float:
    own = self.__dict__
    if "metered_read" not in own or not own.get("metered_held"):
        own["metered_read"] = _LOOP_TIME(self)
    return float(own["metered_read"])


def _at_the_time_read(start: Callable[..., None]) -> Callable[..., None]:
    """One that starts a timer for an instant, which its caller has worked out
    from the loop's time, and reads that again for itself: here it stands."""
    @functools.wraps(start)
    def starts(*args: Any) -> None:
        own = asyncio.get_running_loop().__dict__
        own["metered_held"] = True
        try:
            start(*args)
        finally:
            own["metered_held"] = False

    return starts


@functools.wraps(_CALL_AT)
def _call_at(
    self: asyncio.BaseEventLoop, when: float, callback: Callable[..., object], *args: Any, context: Any = None
) -> asyncio.TimerHandle:
    """Every timer of a loop: call_later(), a sleep, a timeout, and AnyIO's, but
    for the time that the machine took from its start to here."""
    if getattr(self, "spends_its_own_time", False):
        return _CALL_AT(self, when, callback, *args, context=context)
    if self.get_debug():
        self._check_callback(callback, "call_at")  # type: ignore[attr-defined]
    # An instant has lost some of what was added to make it: rounded, it is that.
    began, delay = mark(), round(when - self.__dict__.get("metered_read", when), 9)

    def ran_out(*args: Any) -> None:
        _ran_out(delay, began)  # Timers run side by side.
        callback(*args)

    return _CALL_AT(self, when, ran_out, *args, context=context)


time.sleep = _sleep
threading.Condition.wait = _cond_wait  # type: ignore[method-assign]
threading.Thread.start = _start  # type: ignore[method-assign]
threading.Thread.join = _join  # type: ignore[method-assign]
threading.Condition.wait_for = _in_full(threading.Condition.wait_for)  # type: ignore[method-assign]
threading.Semaphore.acquire = _in_full(threading.Semaphore.acquire)  # type: ignore[method-assign]
queue.Queue.get = _in_full(queue.Queue.get, queue.Empty)  # type: ignore[method-assign]
queue.Queue.put = _in_full(queue.Queue.put, queue.Full)  # type: ignore[method-assign]
asyncio.BaseEventLoop.time = _loop_time  # type: ignore[method-assign]
asyncio.BaseEventLoop.call_at = _call_at  # type: ignore[method-assign]
asyncio.Timeout.reschedule = _at_the_time_read(asyncio.Timeout.reschedule)  # type: ignore[method-assign]
CancelScope._timeout = _at_the_time_read(CancelScope._timeout)  # type: ignore[method-assign]
_FUTURE.__init__ = _future_init  # type: ignore[method-assign]
_FUTURE.set_running_or_notify_cancel = _future_run  # type: ignore[method-assign]
_FUTURE.set_result = _future_end(_FUTURE.set_result)  # type: ignore[method-assign]
_FUTURE.set_exception = _future_end(_FUTURE.set_exception)  # type: ignore[method-assign]
_FUTURE.result = _future_outcome(_FUTURE.result)  # type: ignore[method-assign]
_FUTURE.exception = _future_outcome(_FUTURE.exception)  # type: ignore[method-assign]
