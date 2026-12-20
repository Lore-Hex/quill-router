"""By what lines a comparison is known to have left nothing out
(docs/design/fast-admission-terminals.md, section 8.1).

Each request that a comparison could be of has two lines: one as it arrives,
before anything is decided, and one as it ends, which says what it came to.
Both give the request's number in this process's count, from 1. So a number
with one of the two lines, or with none while a later one has its own, is a
request that was not compared, and counts by what they came to would not show it.
A line that could not be written stops no request, and is counted
(`owner_rules.line_lost`). They are written where they are said, as every line of
the app's is.

    fastpath.comparison_arrived of=heartbeat process=<hex> number=<n>
    fastpath.comparison_ended of=heartbeat process=<hex> number=<n> arrived_ms=<epoch>
        authorization_id=<id> seq=<n> end=<word>
"""

from __future__ import annotations

import itertools
import logging
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from trusted_router.services import shape_counts

logger = logging.getLogger(__name__)

PROCESS = secrets.token_hex(8)
_heartbeats = itertools.count(1)


@dataclass
class Compared:
    """What a request's comparison came to, for its last line. `failed` is one that
    ended before it was said."""

    authorization_id: str = "-"
    seq: int = 0
    end: str = "failed"


def say(write: Callable[..., None], line: str, *args: object) -> None:
    """Write a line about a heartbeat's comparison, by a logger's method."""
    try:
        write(line, *args)
    except Exception:  # noqa: BLE001 - what a comparison has to say stops no heartbeat
        shape_counts.comparison_line_lost()


@contextmanager
def heartbeat(*, on: bool, seq: int) -> Iterator[Compared]:
    """The lines of the heartbeat `seq` of a stream, or none of them unless its
    comparison is `on`."""
    one = Compared(seq=seq)
    if not on:
        yield one
        return
    number, arrived_ms = next(_heartbeats), time.time_ns() // 1_000_000
    say(logger.info, "fastpath.comparison_arrived of=heartbeat process=%s number=%d", PROCESS, number)
    try:
        yield one
    finally:
        say(
            logger.info,
            "fastpath.comparison_ended of=heartbeat process=%s number=%d arrived_ms=%d "
            "authorization_id=%s seq=%d end=%s",
            PROCESS, number, arrived_ms, one.authorization_id, one.seq, one.end,
        )
