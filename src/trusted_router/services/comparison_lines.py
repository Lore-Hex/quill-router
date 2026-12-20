"""By what lines a comparison is known to have left nothing out
(docs/design/fast-admission-terminals.md, section 8.1).

Each request that a comparison could be of has two lines: one as it arrives,
before anything is decided, and one as it ends, which says what it came to.
Both give the request's number in this process's count, from 1. So a number
with one of the two lines, or with none while a later one has its own, is a
request that was not compared, and counts by what they came to would not show it.
They are written by a thread of their own, so that no request waits for what a
comparison has to say, and one that could not be written is counted
(`owner_rules.line_lost`).

    fastpath.comparison_arrived of=heartbeat process=<hex> number=<n>
    fastpath.comparison_ended of=heartbeat process=<hex> number=<n> arrived_ms=<epoch>
        authorization_id=<id> seq=<n> end=<word>
"""

from __future__ import annotations

import atexit
import itertools
import logging
import queue
import secrets
import threading
import time
from collections.abc import Iterator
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


class Writer:
    """Writes lines by a thread, of which at most `most` wait."""

    def __init__(self, most: int) -> None:
        self._lines: queue.Queue[tuple[int, str, tuple[object, ...]] | None] = queue.Queue(most)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def say(self, level: int, line: str, *args: object) -> None:
        try:
            self._start()
            self._lines.put_nowait((level, line, args))
        except Exception:  # noqa: BLE001 - what a comparison has to say stops no heartbeat
            shape_counts.comparison_line_lost()

    def written(self) -> None:
        """Wait until every line that was said is written, or lost."""
        self._lines.join()

    def _start(self) -> None:
        with self._lock:
            if self._thread is None:
                thread = threading.Thread(target=self._write, name="comparison-lines", daemon=True)
                thread.start()
                self._thread = thread
                atexit.register(self._stop, thread)

    def _stop(self, thread: threading.Thread) -> None:
        """The process ends: its last lines are written, if that does not take long."""
        try:
            self._lines.put(None, timeout=1)
        except queue.Full:
            return
        thread.join(timeout=3)

    def _write(self) -> None:
        while (said := self._lines.get()) is not None:
            level, line, args = said
            try:
                logger.log(level, line, *args)
            except Exception:  # noqa: BLE001 - one lost line is not the next one's end
                shape_counts.comparison_line_lost()
            self._lines.task_done()


# Some minutes' lines at today's rate, in a few megabytes.
_writer = Writer(10_000)
say = _writer.say
written = _writer.written


@contextmanager
def heartbeat(*, on: bool, seq: int) -> Iterator[Compared]:
    """The lines of the heartbeat `seq` of a stream, or none of them unless its
    comparison is `on`."""
    one = Compared(seq=seq)
    if not on:
        yield one
        return
    number, arrived_ms = next(_heartbeats), time.time_ns() // 1_000_000
    say(logging.INFO, "fastpath.comparison_arrived of=heartbeat process=%s number=%d", PROCESS, number)
    try:
        yield one
    finally:
        say(
            logging.INFO,
            "fastpath.comparison_ended of=heartbeat process=%s number=%d arrived_ms=%d "
            "authorization_id=%s seq=%d end=%s",
            PROCESS, number, arrived_ms, one.authorization_id, one.seq, one.end,
        )
