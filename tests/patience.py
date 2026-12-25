"""The one real-time limit a test may give anything.

A busy CI runner stops a whole test process for seconds at a time. A test that
gives a healthy thread, request or child process 5 seconds fails there now and
then, on somebody else's pull request, for no reason anyone can find.

So a test waits for the thing itself (an event, a reply, a line of output), and
says how long to wait only so that a real hang ends the test:

    assert done.wait(HANG), "the worker never answered"

HANG costs nothing when the test passes and is never tuned. Where there is no
event to wait for, until() and async_until() look again until it is so. To show
that something does NOT happen, or happens after a while, do not wait: give the
code a clock of its own and move it. tests/test_no_real_time.py refuses new
short limits and sleeps.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

HANG = 120.0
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
