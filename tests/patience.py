"""The one real-time limit a test may give anything.

A busy CI runner stops a whole test process for seconds at a time. A test that
gives a healthy thread, request or child process 5 seconds fails there now and
then, on somebody else's pull request, for no reason anyone can find.

So a test waits for the thing itself (an event, a reply, a line of output), and
says how long to wait only so that a real hang ends the test:

    assert done.wait(HANG), "the worker never answered"

HANG costs nothing when the test passes and is never tuned. Where there is no
event to wait for, until() and async_until() look again until it is so. To show
that a call returns at once, make it under no_waiting(). To show that something
does NOT happen, or happens after a while, do not wait: give the code a clock of
its own and move it. tests/test_no_real_time.py refuses new
short limits and sleeps.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

HANG = 120.0
# For the side that holds something back until the test lets go of it:
#     assert release.wait(HOLD)
# It outlasts everyone who waits for it. If both gave up after HANG, the end of
# the hold could let code through that should never have waited, and the test
# would pass.
HOLD = 3 * HANG
_LOOK_AGAIN_SECONDS = 0.005


def until(condition: Callable[[], object], never: str = "it never became true") -> None:
    deadline = time.monotonic() + HANG
    while not condition():
        assert time.monotonic() < deadline, never
        time.sleep(_LOOK_AGAIN_SECONDS)


async def async_until(condition: Callable[[], object], never: str = "it never became true") -> None:
    deadline = time.monotonic() + HANG
    while not condition():
        assert time.monotonic() < deadline, never
        await asyncio.sleep(_LOOK_AGAIN_SECONDS)


@contextmanager
def no_waiting() -> Iterator[None]:
    """Fail if this thread sleeps or waits: for an event, a queue, a condition or
    another thread, also when the code under test swallows the error. (A plain
    lock is out of reach: give the code one that looks at how it is acquired.)"""
    here = threading.get_ident()
    waited: list[str] = []

    def refusing(name: str, wait: Callable[..., Any]) -> Callable[..., Any]:
        def called(*args: Any, **kwargs: Any) -> Any:
            if threading.get_ident() == here:
                waited.append(f"{name}{args[args[:1] != () and name != 'sleep':]}{kwargs or ''}")
                raise AssertionError(f"it waited: {waited[-1]}")
            return wait(*args, **kwargs)

        return called

    waits = [(threading.Condition, "wait"), (threading.Thread, "join"), (time, "sleep")]
    originals = [(owner, name, getattr(owner, name)) for owner, name in waits]
    try:
        for owner, name, original in originals:
            setattr(owner, name, refusing(name, original))
        yield
    finally:
        for owner, name, original in originals:
            setattr(owner, name, original)
    assert not waited, f"it waited: {', '.join(waited)}"
