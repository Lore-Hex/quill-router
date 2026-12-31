"""Step 1 of docs/design/fast-admission-terminals.md: the kinds of settle
and heartbeat production sends, counted by kind and written once a minute.

A signature is a class, never a request, and counting never fails its
caller. Both are checked here on the module alone and at the routes that
count: the older wire's settle, `async-v1`'s terminal and the heartbeat.
"""

from __future__ import annotations

import asyncio
import contextvars
import errno
import json
import logging
import os
import queue
import re
import select
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from hypothesis import given, settings
from hypothesis import strategies as st

from tests import test_async_settle_handler as async_harness
from tests import test_fastpath_heartbeat as beat
from tests import test_fastpath_pilot_route as pilot
from tests.patience import HANG, HOLD
from tests.test_async_settle_handler import env  # noqa: F401 - the async harness's fixture
from tests.test_fastpath_pilot_route import door  # noqa: F401 - the pilot harness's fixture
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import shape_counts
from trusted_router.services.shape_counts import MinuteCounts

LOGGER = "trusted_router.services.shape_counts"
CLASSES = "[-ntf01smlp]"
# The route names a signature may carry, written out here and not read from
# the module: the gateway's and the control plane's own, the four families
# names are composed under, a fixed word for each route that names whose it
# is, and the two words for none and for anything else.
ROUTE_WORDS = (
    "none", "other", "fusion", "subagent", "advisor", "combo", "select",
    "partner", "partner.top_level", "partner.internal",
    "chat.completions", "responses", "messages", "embeddings", "rerank", "images", "videos", "designs",
    "audio.speech", "audio.transcriptions", "decide", "tools.fetch", "responses.input_tokens",
    "batch", "batch.native.chat.completions", "batch.native.embeddings",
    "responses.web_search", "responses.web_search.planner", "responses.web_search.final",
    "chat.completions.web_search", "chat.completions.web_search.planner", "chat.completions.web_search.final",
)
ROUTE_WORD = "(" + "|".join(re.escape(word) for word in ROUTE_WORDS) + ")"
# Everything a signature may be: fixed words, a listed route name, and one
# class character a field. No digit outside a class character, so no id,
# count or price can be in one, and no text the request chose.
OLDER = re.compile(
    r"wire=older kind=(settle|refund) again=[01] endpoint=(first|other|none) "
    rf"route={ROUTE_WORD} fields={CLASSES}{{40}} extra=[01]"
)
ASYNC = re.compile(
    r"wire=async-v1 kind=(settle|refund) mode=(sync|async) candidates=[1s] "
    rf"route=(chat\.completions|responses|messages|decide) stream=[tf] raw={CLASSES}{{5}} usage={CLASSES}{{6}} "
    rf"charge=[01sml] observed={CLASSES}{{22}}"
)
VERDICT = re.compile(
    r"accepted|replay|leased\.accepted|leased\.replay|leased\.owner_unavailable"
    r"|refused\.python\.(other|unknown_authorization|boot_not_accepted|already_terminal|out_of_cohort"
    r"|stale_seq|endpoint_mismatch|usage_regression|usage_exceeds_cap)"
    r"|refused\.owner\.(other|already_terminal|out_of_cohort|stale_seq|endpoint_mismatch|usage_regression)"
    r"|not_taken\.(other|disabled|bad_started_at|bad_usage)"
)


ROOT = Path(__file__).resolve().parents[1]


class _Clock:
    def __init__(self, at: float = 1_000.0) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at


def _records(written: list[str], metric: str) -> list[tuple[int, dict[str, int]]]:
    """Each written line of a metric, as (more, counts)."""
    out = []
    for text in written:
        if not text.startswith(f"INFO {LOGGER} metric={metric} "):
            continue
        match = re.fullmatch(
            rf"INFO {re.escape(LOGGER)} metric={metric} more=([01]) counts=(\{{.*\}})\n",
            text,
        )
        assert match is not None, text
        out.append((int(match.group(1)), json.loads(match.group(2))))
    return out


def _lines(written: list[str], metric: str) -> list[dict[str, int]]:
    """Each written line's counts dict for a metric."""
    return [counts for _more, counts in _records(written, metric)]


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the tallies write, in place of the process's standard error."""
    written: list[str] = []

    def record(text: str) -> int:
        written.append(text)
        return len(text.encode("ascii", "backslashreplace"))

    monkeypatch.setattr(shape_counts, "emit", record)
    return written


def _full_pipe(*, nonblocking: bool = True) -> tuple[int, int]:
    """A pipe nobody is reading, with no room left in it."""
    reader, writer = os.pipe()
    os.set_blocking(writer, False)
    try:
        while True:
            os.write(writer, b"x" * 65_536)
    except BlockingIOError:
        pass
    if not nonblocking:
        os.set_blocking(writer, True)
    return reader, writer


def _drain(fd: int) -> bytes:
    os.set_blocking(fd, False)
    chunks: list[bytes] = []
    try:
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
    except BlockingIOError:
        pass
    return b"".join(chunks)


def _read_line_timeout(fd: int) -> bytes:
    """Read one newline-terminated line from `fd`, but do not hang."""
    import time as _time

    deadline = _time.monotonic() + HANG
    buf = bytearray()
    while True:
        remaining = deadline - _time.monotonic()
        assert remaining > 0, f"timed out reading line from fd {fd}; got {bytes(buf)!r}"
        ready, _, _ = select.select([fd], [], [], remaining)
        assert ready, f"timed out waiting for fd {fd}; got {bytes(buf)!r}"
        chunk = os.read(fd, 1)
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        if chunk == b"\n":
            return bytes(buf)


def _read_all_timeout(fd: int) -> bytes:
    """Read all bytes until EOF from `fd`, but do not hang."""
    import time as _time

    deadline = _time.monotonic() + HANG
    chunks: list[bytes] = []
    while True:
        remaining = deadline - _time.monotonic()
        assert remaining > 0, f"timed out reading EOF from fd {fd}"
        ready, _, _ = select.select([fd], [], [], remaining)
        assert ready, f"timed out waiting for EOF on fd {fd}"
        chunk = os.read(fd, 65_536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _subprocess_env() -> dict[str, str]:
    environ = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("TR_", "UVICORN_", "AXIOM_", "SENTRY_"))
    }
    environ.update({
        "PYTHONPATH": str(ROOT / "src"),
        "TR_STORAGE_BACKEND": "memory",
        "TR_ENVIRONMENT": "test",
    })
    return environ


def _wake_flusher(flusher: shape_counts.Flusher) -> None:
    passes = flusher._passes
    assert passes is not None
    with passes.cond:
        passes.cond.notify_all()


# -- the minute's counts -----------------------------------------------------


def test_a_count_only_counts_and_a_flush_writes_the_line(logs: list[str]) -> None:
    counts = MinuteCounts("things")
    counts.add("b")
    counts.add("a")
    counts.add("b")
    assert _lines(logs, "things") == [] and counts.pending() == {"b": 2, "a": 1}
    counts.flush()
    assert _records(logs, "things") == [(0, {"b": 2, "a": 1})]
    assert counts.pending() == {}
    # Preserves insertion order (not sorted), compact JSON, one write.
    assert logs == [f'INFO {LOGGER} metric=things more=0 counts={{"b":2,"a":1}}\n']


def test_flush_logs_what_is_counted_and_nothing_when_nothing_is(logs: list[str]) -> None:
    counts = MinuteCounts("things")
    counts.flush()
    assert _lines(logs, "things") == []
    counts.add("a")
    counts.flush()
    assert _records(logs, "things") == [(0, {"a": 1})]
    assert counts.pending() == {}
    counts.flush()
    assert len(_lines(logs, "things")) == 1


def test_clear_forgets_without_a_line(logs: list[str]) -> None:
    counts = MinuteCounts("things")
    counts.add("a")
    counts.clear()
    counts.flush()
    assert counts.pending() == {} and _lines(logs, "things") == []


def test_a_line_names_only_so_many_kinds_and_the_rest_are_other(logs: list[str]) -> None:
    counts = MinuteCounts("things", max_names=3)
    for name in ("a", "b", "c", "d", "e", "a", "d"):
        counts.add(name)
    # A kind already named keeps counting under its name. Three names and
    # "other": four entries at most, however many kinds there were.
    assert counts.pending() == {"a": 2, "b": 1, "c": 1, "other": 3}
    for index in range(1_000):
        counts.add(f"k{index}")
    assert len(counts.pending()) == 4


def test_counts_from_many_threads_are_all_counted_once(logs: list[str]) -> None:
    counts = MinuteCounts("things")
    start = threading.Barrier(8)
    done_adding = threading.Event()

    def adder(index: int) -> None:
        start.wait(HANG)
        for _ in range(500):
            counts.add(f"k{index % 3}")

    def writer() -> None:
        start.wait(HANG)
        while not done_adding.is_set():
            counts.flush()
        counts.flush()

    adders = [threading.Thread(target=adder, args=(index,)) for index in range(7)]
    flusher_thread = threading.Thread(target=writer)
    for thread in adders:
        thread.start()
    flusher_thread.start()
    try:
        for thread in adders:
            thread.join(HANG)
            assert not thread.is_alive()
    finally:
        done_adding.set()
        flusher_thread.join(HANG)
    assert not flusher_thread.is_alive()
    counts.flush()
    assert counts.pending() == {}
    total: dict[str, int] = {}
    for line_counts in _lines(logs, "things"):
        for name, count in line_counts.items():
            total[name] = total.get(name, 0) + count
    assert total == {"k0": 1_500, "k1": 1_000, "k2": 1_000}


def test_the_tallies_are_named_as_the_log_filters_read_them() -> None:
    assert [counts.metric for counts in shape_counts.ALL] == ["settle_shapes", "heartbeat_verdicts", "leased_wire"]
    assert [tally.metric for tally in shape_counts.FLUSHER._tallies()] == [
        "settle_shapes", "heartbeat_verdicts", "leased_wire", "heartbeat_rules", "settle_held_back",
    ]


def test_totals_by_the_hour_keep_their_last_names_and_the_others_keep_all() -> None:
    """A tally whose names end in a time would grow for as long as its process
    lives: it keeps the last so many by their text, and drops the others."""
    totals = shape_counts.RunningTotals("by_hour", keep=3)
    for name in ("t=02", "t=03", "t=01", "t=04", "t=04"):
        totals.add(name)
    assert totals.totals() == {"t=02": 1, "t=03": 1, "t=04": 2}
    # One from before all that are kept is dropped as it is counted.
    assert totals.add("t=00") == 1 and totals.totals() == {"t=02": 1, "t=03": 1, "t=04": 2}
    assert totals.add("t=05") == 1 and totals.totals() == {"t=03": 1, "t=04": 2, "t=05": 1}
    every = shape_counts.RunningTotals("every")
    for number in range(200):
        every.add(f"n={number}")
    assert len(every.totals()) == 200 and every.keep is None
    assert shape_counts.HEARTBEAT_RULES.keep is None and shape_counts.HELD_BACK.keep == 48


def test_the_numbers_are_the_ones_the_runbook_states() -> None:
    """docs/runbooks/fastpath-terminal-counts.md: at most one line per tally a
    minute, at most 500 kinds plus `other`, each line under 3,500 bytes, under
    17,500 bytes a minute, at most 2 shutdown passes (under 35,000 bytes), and
    a completed shutdown wait of half a second."""
    assert shape_counts.INTERVAL_SECONDS == 60 and shape_counts.FLUSHER._interval == 60
    assert shape_counts.MAX_NAMES == 500 and all(counts._max_names == 500 for counts in shape_counts.ALL)
    assert shape_counts.LINE_BYTES == 3_500 and shape_counts.SHUTDOWN_SECONDS == 0.5
    assert shape_counts.SHUTDOWN_PASSES == 2 and shape_counts.FLUSHER._shutdown_passes == 2
    assert shape_counts.PASS_BYTES == 17_500 == len(list(shape_counts.FLUSHER._tallies())) * shape_counts.LINE_BYTES
    assert shape_counts.SHUTDOWN_BYTES == 35_000 == shape_counts.SHUTDOWN_PASSES * shape_counts.PASS_BYTES
    assert shape_counts.OLDER_NOT_ADMITTED == "wire=older kind=settle admission=limited"
    assert shape_counts.PREFIX == f"INFO {LOGGER} "


def test_every_tally_is_logged_when_the_flusher_runs(logs: list[str]) -> None:
    for counts in shape_counts.ALL:
        counts.add("other")
    shape_counts.FLUSHER.flush()
    for counts in shape_counts.ALL:
        assert _records(logs, counts.metric) == [(0, {"other": 1})]
        assert counts.pending() == {}


# -- the thread that writes the lines ----------------------------------------


def test_the_module_tallies_start_no_thread_in_a_test() -> None:
    # tests/conftest.py turns the flusher off for the session: no test's
    # startup or count keeps the daemon running.
    assert shape_counts.FLUSHER.enabled is False
    before = threading.active_count()
    shape_counts.SETTLES.add("a")
    shape_counts.HEARTBEATS.add("a")
    shape_counts.LEASED.add("a")
    assert threading.active_count() == before
    assert not [thread for thread in threading.enumerate() if thread.name == "minute-counts"]


class _Gated(MinuteCounts):
    """A tally whose flush waits for the test, so a test says when a line is
    written and never waits on a wall clock."""

    def __init__(self, metric: str, **kwargs: Any) -> None:
        super().__init__(metric, **kwargs)
        self.gate = threading.Semaphore(0)
        self.entered = threading.Semaphore(0)
        self.flushed = threading.Semaphore(0)
        self.threads: list[int | None] = []

    def flush(self) -> None:
        self.entered.release()
        assert self.gate.acquire(timeout=HANG)
        self.threads.append(threading.get_ident())
        super().flush()
        self.flushed.release()


def test_the_flusher_writes_from_its_own_thread_and_never_from_a_count(logs: list[str]) -> None:
    clock = _Clock(1_000.0)
    tallies: list[MinuteCounts] = []
    flusher = shape_counts.Flusher(lambda: tallies, interval=60.0, clock=clock)
    counts = _Gated("things")
    tallies.append(counts)
    flusher.start()
    thread = flusher._thread
    assert thread is not None and thread.name == "minute-counts" and thread.daemon
    try:
        counts.add("a")
        assert logs == []
        clock.at = 1_060.0
        _wake_flusher(flusher)
        assert counts.entered.acquire(timeout=HANG)
        counts.gate.release()
        assert counts.flushed.acquire(timeout=HANG)
        assert _lines(logs, "things") == [{"a": 1}]
        assert counts.threads == [thread.ident] and thread.ident != threading.get_ident()

        # A second start() call does nothing and keeps the same thread.
        flusher.start()
        assert flusher._thread is thread
        counts.add("b")
        counts.add("b")
        clock.at = 1_120.0
        _wake_flusher(flusher)
        assert counts.entered.acquire(timeout=HANG)
        counts.gate.release()
        assert counts.flushed.acquire(timeout=HANG)
        assert _lines(logs, "things") == [{"a": 1}, {"b": 2}]
        assert counts.threads == [thread.ident] * 2

        # A quiet minute's flush writes nothing.
        clock.at = 1_180.0
        _wake_flusher(flusher)
        assert counts.entered.acquire(timeout=HANG)
        counts.gate.release()
        assert counts.flushed.acquire(timeout=HANG)
        assert len(logs) == 2
    finally:
        counts.gate.release()
        flusher.stop(timeout=120.0)
    assert not thread.is_alive()


def test_a_flusher_that_never_started_stops_without_complaint() -> None:
    flusher = shape_counts.Flusher(lambda: [], interval=3_600)
    flusher.stop()
    assert flusher._thread is None


def test_stopping_waits_for_the_thread_and_a_later_start_starts_another(logs: list[str]) -> None:
    clock = _Clock(1_000.0)
    tallies: list[MinuteCounts] = []
    flusher = shape_counts.Flusher(lambda: tallies, interval=60.0, clock=clock)
    counts = _Gated("things")
    tallies.append(counts)
    flusher.start()
    first = flusher._thread
    assert first is not None
    counts.add("a")
    clock.at = 1_060.0
    _wake_flusher(flusher)
    assert counts.entered.acquire(timeout=HANG)
    counts.gate.release()
    assert counts.flushed.acquire(timeout=HANG)
    # Trigger a second pass and hold the thread inside flush while stop() joins.
    clock.at = 1_120.0
    _wake_flusher(flusher)
    assert counts.entered.acquire(timeout=HANG)
    joining = threading.Event()
    stopped = threading.Event()
    join_timeouts: list[float | None] = []
    real_join = first.join

    def tracked_join(timeout: float | None = None) -> None:
        join_timeouts.append(timeout)
        joining.set()
        real_join(timeout)

    first.join = tracked_join  # type: ignore[method-assign]
    stopper = threading.Thread(target=lambda: (flusher.stop(timeout=HANG), stopped.set()))
    stopper.start()
    try:
        assert joining.wait(HANG)
        assert not stopped.is_set() and first.is_alive()
        counts.gate.release()
        assert stopped.wait(HANG)
    finally:
        counts.gate.release()
        stopper.join(HANG)
    assert not first.is_alive() and join_timeouts == [HANG]
    assert counts.flushed.acquire(timeout=HANG)

    # Stopped is not turned off: an explicit start() starts a fresh thread.
    flusher.start()
    second = flusher._thread
    default_timeouts: list[float | None] = []
    try:
        assert second is not None and second is not first and second.is_alive()
        counts.add("b")
        clock.at = 1_180.0
        _wake_flusher(flusher)
        assert counts.entered.acquire(timeout=HANG)
        counts.gate.release()
        assert counts.flushed.acquire(timeout=HANG)
        assert _lines(logs, "things")[-1] == {"b": 1}
        assert second.is_alive()
        real_second_join = second.join

        def record_default_join(timeout: float | None = None) -> None:
            default_timeouts.append(timeout)
            real_second_join(timeout)

        second.join = record_default_join  # type: ignore[method-assign]
    finally:
        for _ in range(3):
            counts.gate.release()
        flusher.stop()
        if second is not None:
            second.join(HANG)
    assert second is not None and not second.is_alive()
    assert default_timeouts[:1] == [5.0]


def test_a_flusher_turned_off_starts_nothing() -> None:
    flusher = shape_counts.Flusher(lambda: [], interval=60.0)
    flusher.enabled = False
    before = threading.active_count()
    flusher.start()
    assert threading.active_count() == before and flusher._thread is None


@pytest.mark.parametrize("entry", ["instance", "module"])
def test_concurrent_starts_start_one_thread(
    entry: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if entry == "instance":
        flusher = shape_counts.Flusher(lambda: [], interval=3_600)
        start = flusher.start
    else:
        flusher = shape_counts.FLUSHER
        flusher.stop(120.0)
        shape_counts.OUT.close()
        flusher.enabled = True
        start = shape_counts.start

    runs: list[threading.Thread] = []
    created: list[threading.Thread] = []
    ran = threading.Event()
    stop_runs = threading.Event()

    class _TrackedThread(threading.Thread):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            created.append(self)

    def run(_passes: shape_counts._Passes) -> None:
        runs.append(threading.current_thread())
        ran.set()
        stop_runs.wait(HOLD)

    class _BarrierLock:
        def __init__(self, inner: threading.Lock, barrier: threading.Barrier) -> None:
            self._inner = inner
            self._barrier = barrier

        def __enter__(self) -> None:
            self._barrier.wait(HANG)
            self._inner.acquire()

        def __exit__(self, *args: Any) -> None:
            self._inner.release()

    monkeypatch.setattr(flusher, "_run", run)
    real_lock = flusher._lock
    flusher._lock = _BarrierLock(real_lock, threading.Barrier(8))  # type: ignore[assignment]
    callers = [threading.Thread(target=start) for _ in range(8)]
    monkeypatch.setattr(shape_counts.threading, "Thread", _TrackedThread)
    try:
        for caller in callers:
            caller.start()
        for caller in callers:
            caller.join(HANG)
            assert not caller.is_alive()
        assert ran.wait(HANG)
        assert len(created) == 1 and runs == created
    finally:
        flusher._lock = real_lock
        stop_runs.set()
        flusher.stop()
        for thread in created:
            if thread.is_alive():
                thread.join(HANG)
        if entry == "module":
            shape_counts.OUT.close()
            flusher.enabled = False


def test_the_flusher_starts_its_thread_in_an_empty_context(monkeypatch: pytest.MonkeyPatch) -> None:
    caller_var: contextvars.ContextVar[str] = contextvars.ContextVar("caller_var", default="default-value")
    seen_in_start: list[str] = []
    real_start = threading.Thread.start

    def wrapped_start(self: threading.Thread) -> None:
        if self.name == "minute-counts":
            seen_in_start.append(caller_var.get())
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", wrapped_start)
    flusher = shape_counts.Flusher(lambda: [], interval=3_600)
    token = caller_var.set("request-scoped-value")
    try:
        assert caller_var.get() == "request-scoped-value"
        flusher.start()
        assert seen_in_start == ["default-value"]
        assert caller_var.get() == "request-scoped-value"
    finally:
        caller_var.reset(token)
        flusher.stop()


def test_one_tallys_failed_line_does_not_cost_anothers(logs: list[str]) -> None:
    broken = MinuteCounts("broken")
    broken.flush = lambda: (_ for _ in ()).throw(OSError("closed"))  # type: ignore[method-assign]
    fine = MinuteCounts("fine")
    fine.add("a")
    shape_counts.Flusher(lambda: [broken, fine]).flush()
    assert _lines(logs, "fine") == [{"a": 1}]


def test_ask_returns_false_without_starting_a_thread_when_not_started() -> None:
    flusher = shape_counts.Flusher(lambda: [], interval=3_600)
    assert flusher.ask(0.5) is False
    assert flusher._thread is None


def test_the_servers_shutdown_flush_fails_no_shutdown_and_loads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router import serve

    monkeypatch.setattr(shape_counts, "ask_for_lines", lambda: (_ for _ in ()).throw(OSError("closed")))
    monkeypatch.setattr(shape_counts, "last_lines", lambda: (_ for _ in ()).throw(OSError("closed")))
    serve._minute_counts("ask_for_lines")  # raises nothing
    serve._minute_counts("last_lines")
    monkeypatch.delitem(sys.modules, "trusted_router.services.shape_counts")
    serve._minute_counts("ask_for_lines")
    serve._minute_counts("last_lines")
    assert "trusted_router.services.shape_counts" not in sys.modules  # looked up, not imported


def test_a_line_goes_to_standard_error_in_one_write_and_through_no_logger(
    capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    was_blocking = os.get_blocking(2)
    write_sizes: list[int] = []
    real_write = os.write

    def count_writes(fd: int, data: bytes) -> int:
        write_sizes.append(len(data))
        return real_write(fd, data)

    out = shape_counts._Out()
    out.open()
    try:
        monkeypatch.setattr(shape_counts.os, "write", count_writes)
        with caplog.at_level(logging.DEBUG):
            line1 = "INFO x metric=things more=0 counts={}\n"
            line2 = "second \u00e9\n"
            assert out(line1) == len(line1.encode("ascii"))
            assert out(line2) == len(b"second \\xe9\n")
        captured = capfd.readouterr()
        assert captured.err == "INFO x metric=things more=0 counts={}\nsecond \\xe9\n" and captured.out == ""
        assert caplog.records == []
        assert write_sizes == [len(line1.encode("ascii")), len(b"second \\xe9\n")]
        opened = out._fd
        out.open()
        assert out._fd == opened  # duplicated once
        assert out._fd is not None and out._fd not in (1, 2)
        assert os.fstat(out._fd).st_ino == os.fstat(2).st_ino
        assert os.get_blocking(2) is was_blocking
    finally:
        out.close()


def test_the_module_writes_through_its_own_file() -> None:
    assert isinstance(shape_counts.OUT, shape_counts._Out)
    written: list[str] = []

    def record(text: str) -> int:
        written.append(text)
        return len(text)

    real, shape_counts.OUT = shape_counts.OUT, record  # type: ignore[assignment]
    try:
        assert shape_counts.emit("a line\n") == len("a line\n")
    finally:
        shape_counts.OUT = real
    assert written == ["a line\n"]


# -- a line's names and its length ---------------------------------------------


def test_a_line_is_written_only_from_its_tallys_names_and_whole_numbers() -> None:
    pattern = re.compile("a|b b")

    def names(name: str) -> bool:
        return pattern.fullmatch(name) is not None

    counts = {
        "a": 2, "b b": 1, "gwa-4d2e9a17": 3, "ws-31337": 4, 7: 5, None: 6, "a ": 1,
        "zero": 0, "minus": -3, "text": "ws-31337", "half": 1.5, "true": True,
    }
    packed = shape_counts.line("things", counts, names)
    assert packed is not None
    text, taken = packed
    assert text == f'INFO {LOGGER} metric=things more=0 counts={{"a":2,"b b":1,"invalid":19}}\n'
    assert taken == {"a": 2, "b b": 1, "gwa-4d2e9a17": 3, "ws-31337": 4, 7: 5, None: 6, "a ": 1}
    assert shape_counts.line("things", {}, names) is None
    assert shape_counts.line("things", {"zero": 0}, names) is None
    # With no pattern (a test's own tally) a name is written as it is.
    packed_plain = shape_counts.line("things", {"anything": 1}, None)
    assert packed_plain == (
        f'INFO {LOGGER} metric=things more=0 counts={{"anything":1}}\n',
        {"anything": 1},
    )
    # An allowed name too long to fit a line alone is folded into "invalid".
    oversized = "x" * shape_counts.LINE_BYTES
    packed_big = shape_counts.line("things", {oversized: 3, "ok": 1}, None)
    assert packed_big == (
        f'INFO {LOGGER} metric=things more=0 counts={{"invalid":3,"ok":1}}\n',
        {oversized: 3, "ok": 1},
    )


def test_a_line_holds_what_fits_under_its_limit_to_the_byte() -> None:
    head = len(f"INFO {LOGGER} metric=things more=0 counts=")
    limit = shape_counts.LINE_BYTES

    def entry(name: str) -> int:  # "<name>":1
        return len(name) + 4

    # Single entry 1 byte under limit fits; 1 byte longer folds to "invalid".
    alone_fits = "a" * (limit - 1 - head - 3 - 4)
    packed_alone = shape_counts.line("things", {alone_fits: 1}, None)
    assert packed_alone is not None and len(packed_alone[0]) == limit - 1
    assert "more=0" in packed_alone[0] and alone_fits in packed_alone[0]
    packed_over = shape_counts.line("things", {alone_fits + "a": 1}, None)
    assert packed_over == (
        f'INFO {LOGGER} metric=things more=0 counts={{"invalid":1}}\n',
        {alone_fits + "a": 1},
    )

    # Two entries 1 byte under limit fit on one line (more=0); 1 byte more
    # stops at the second entry (more=1).
    first = "a" * 1_000
    fits = "b" * (limit - 1 - head - 3 - entry(first) - 1 - 4)
    packed_pair = shape_counts.line("things", {first: 1, fits: 1}, None)
    assert packed_pair is not None and len(packed_pair[0]) == limit - 1
    assert "more=0" in packed_pair[0] and packed_pair[1] == {first: 1, fits: 1}

    packed_split = shape_counts.line("things", {first: 1, fits + "b": 1, "tiny": 1}, None)
    assert packed_split is not None
    assert len(packed_split[0]) == head + 3 + entry(first)
    # Stops at the first entry that does not fit; does not jump ahead to "tiny".
    assert "more=1" in packed_split[0] and packed_split[1] == {first: 1}

    # A count's digits are part of what is measured.
    packed_wide = shape_counts.line("things", {first: 1, fits[:-2]: 123}, None)
    assert packed_wide is not None and len(packed_wide[0]) == limit - 1 and "more=0" in packed_wide[0]
    packed_too_wide = shape_counts.line("things", {first: 1, fits[:-2]: 1234}, None)
    assert packed_too_wide is not None and "more=1" in packed_too_wide[0] and packed_too_wide[1] == {first: 1}


# -- Round 5 required tests (DESIGN_RULING.md section E) ---------------------


# -- Test 1: M1.2 residual (Linux-only exact pipe capacity) ------------------


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="requires Linux pipe capacity control (F_GETPIPE_SZ) and Linux PIPE_BUF semantics",
)
def test_m1_2_residual_count_line_can_fill_shared_stderr_pipe_for_request_log() -> None:
    """Test 1 (DESIGN_RULING.md E.1): pins the accepted residual on a real
    Linux stderr pipe with the real application StreamHandler. With one page
    (4,096 bytes) free, a request log alone succeeds; after a count line
    consumes part of that room, the same request log blocks until the reader
    drains the pipe, and then both lines arrive intact."""
    import array
    import fcntl
    import termios

    f_getpipe_sz = getattr(fcntl, "F_GETPIPE_SZ", 1032)
    err_r, err_w = os.pipe()
    ctrl_r, ctrl_w = os.pipe()
    ack_r, ack_w = os.pipe()
    script = r'''
import json, logging, os, sys, threading, time
from trusted_router import main
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.services import shape_counts

ctrl_fd = int(sys.argv[1])
ack_fd = int(sys.argv[2])

app_logger = logging.getLogger("trusted_router")
handlers = [h for h in app_logger.handlers if getattr(h, main._APP_CONSOLE_HANDLER_MARKER, False)]
assert len(handlers) == 1 and isinstance(handlers[0], logging.StreamHandler)
handler = handlers[0]
assert handler.stream is sys.stderr
assert shape_counts.FLUSHER._thread is None
shape_counts.start()
assert shape_counts.FLUSHER._thread is not None and shape_counts.FLUSHER._thread.is_alive()

in_emit = threading.Event()
real_format = handler.formatter.format

def tracked_format(record):
    out = real_format(record)
    if "m1_2_probe" in out:
        in_emit.set()
    return out

handler.formatter.format = tracked_format
req_logger = logging.getLogger("trusted_router.m1_2_probe")
req_msg = "m1_2_probe " + "r" * 2400

longest_route = max(shape_counts.ROUTES, key=len)
values = (None, 0, 1, 2, 1_000, 100_000)
sigs = []
for a in values:
    for b in values:
        if len(sigs) == 18:
            break
        body = GatewaySettleRequest.model_validate({
            "authorization_id": "gwa-1", "route_type": longest_route,
            "selected_endpoint": "ep/a@v", "actual_input_tokens": a,
            "actual_output_tokens": b, "extra_unknown": 1,
        })
        sigs.append(shape_counts.older_settle_signature(
            body, type("Row", (), {"endpoint_id": "ep/b@v", "settled": True})(), success=False,
        ))
    if len(sigs) == 18:
        break
packed = shape_counts.line("settle_shapes", {s: 1 for s in sigs}, shape_counts.SETTLES.names())
assert packed is not None
count_bytes = len(packed[0].encode("ascii"))
req_bytes = len(f"INFO trusted_router.m1_2_probe {req_msg}\n".encode("ascii"))
assert 2_100 < count_bytes < shape_counts.LINE_BYTES < 4_096
assert 2_100 < req_bytes < 4_096
assert count_bytes + req_bytes > 4_096
os.write(ack_fd, (json.dumps({"c": count_bytes, "l": req_bytes}) + "\n").encode())

ctrl = os.fdopen(ctrl_fd, "r", buffering=1)
req_thread = None
for cmd in ctrl:
    cmd = cmd.strip()
    if cmd == "log_only":
        req_logger.info(req_msg)
        os.write(ack_fd, b"logged\n")
    elif cmd == "count_then_log":
        for sig in sigs:
            shape_counts.SETTLES.add(sig)
        assert shape_counts.FLUSHER.ask(120.0) is True
        os.write(ack_fd, b"count_done\n")
        in_emit.clear()
        tid_ready = threading.Event()
        req_done = threading.Event()
        tid_box = []

        def do_log():
            tid_box.append(threading.get_native_id())
            tid_ready.set()
            req_logger.info(req_msg)
            req_done.set()
            os.write(ack_fd, b"req_done\n")

        req_thread = threading.Thread(target=do_log, daemon=True)
        req_thread.start()
        assert tid_ready.wait(120.0) and in_emit.wait(120.0)
        stat_path = f"/proc/self/task/{tid_box[0]}/stat"
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            state = open(stat_path).read().rsplit(")", 1)[1].split()[0]
            if state == "S":
                break
            os.sched_yield()
        assert state == "S", f"expected sleeping in write, saw {state!r}"
        assert not req_done.is_set()
        acquired = handler.lock.acquire(blocking=False)
        if acquired:
            handler.lock.release()
        assert not acquired, "request thread already released handler.lock"
        os.write(ack_fd, b"req_blocked\n")
    elif cmd == "quit":
        break

if req_thread is not None:
    req_thread.join(120.0)
    assert not req_thread.is_alive()
shape_counts.FLUSHER.stop(120.0)
'''
    proc = subprocess.Popen(  # noqa: S603 - fixed local test program
        [sys.executable, "-c", script, str(ctrl_r), str(ack_w)],
        env=_subprocess_env(),
        stdout=subprocess.DEVNULL,
        stderr=err_w,
        pass_fds=(ctrl_r, ack_w),
    )
    os.close(ctrl_r)
    os.close(ack_w)

    def fill_leaving_one_page(capacity: int) -> int:
        to_fill = capacity - 4_096
        written_total = 0
        while written_total < to_fill:
            chunk = b"f" * min(4_096, to_fill - written_total)
            written_total += os.write(err_w, chunk)
        return written_total

    def queued_bytes(fd: int) -> int:
        buf = array.array("i", [0])
        fcntl.ioctl(fd, termios.FIONREAD, buf)
        return int(buf[0])

    try:
        sizes = json.loads(_read_line_timeout(ack_r).decode())
        count_bytes = int(sizes["c"])
        # Drain any import-time stderr output before filling the pipe.
        _drain(err_r)
        os.set_blocking(err_r, True)

        capacity = fcntl.fcntl(err_w, f_getpipe_sz)
        assert capacity >= 8_192

        # Phase 1: request log alone fits in the 4,096-byte headroom.
        fill_leaving_one_page(capacity)
        os.write(ctrl_w, b"log_only\n")
        assert _read_line_timeout(ack_r) == b"logged\n"
        phase1_data = _drain(err_r)
        os.set_blocking(err_r, True)
        assert b"m1_2_probe " in phase1_data

        # Phase 2: count line consumes room; request log waits until drained.
        filled = fill_leaving_one_page(capacity)
        os.write(ctrl_w, b"count_then_log\n")
        assert _read_line_timeout(ack_r) == b"count_done\n"
        assert _read_line_timeout(ack_r) == b"req_blocked\n"
        assert queued_bytes(err_r) == filled + count_bytes
        ready_ack, _, _ = select.select([ack_r], [], [], 0.0)
        assert ready_ack == [], "request log completed before pipe was drained"

        # Drain the pipe so the blocked StreamHandler write completes.
        phase2_chunks = [_drain(err_r)]
        assert _read_line_timeout(ack_r) == b"req_done\n"
        os.write(ctrl_w, b"quit\n")
        os.close(err_w)
        err_w = -1
        os.set_blocking(err_r, True)
        phase2_chunks.append(_read_all_timeout(err_r))
        proc.wait(timeout=HANG)
        assert proc.returncode == 0
        phase2_data = b"".join(phase2_chunks)
        assert b"metric=settle_shapes more=0 counts=" in phase2_data
        assert b"m1_2_probe " in phase2_data
    finally:
        for fd in (err_r, err_w, ctrl_w, ack_r):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=HANG)


# -- Test 2: Blocked daemon --------------------------------------------------


def test_blocked_daemon_leaves_additions_locks_and_pre_drain_ask_unblocked_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 2 (DESIGN_RULING.md E.2): while the daemon is blocked inside
    os.write on a real full blocking pipe, concurrent first and subsequent
    additions complete, tally locks stay free, pre-drain ask returns at once,
    and draining the pipe recovers cleanly."""
    reader, writer = _full_pipe(nonblocking=False)
    out = shape_counts._Out(writer)
    out.open()
    in_write = threading.Event()
    real_write = os.write

    def tracked_write(fd: int, data: bytes) -> int:
        if fd == out._fd and not in_write.is_set():
            in_write.set()
        return real_write(fd, data)

    monkeypatch.setattr(shape_counts, "OUT", out)
    monkeypatch.setattr(shape_counts.os, "write", tracked_write)

    t1 = MinuteCounts("first_tally")
    t2 = MinuteCounts("second_tally")
    clock = _Clock(1_000.0)
    clock_observed = threading.Event()

    def observed_clock() -> float:
        now = clock()
        clock_observed.set()
        return now

    flusher = shape_counts.Flusher(lambda: (t1, t2), interval=60.0, clock=observed_clock)
    flusher.start()
    try:
        assert clock_observed.wait(HANG), "daemon never observed initial clock"
        t1.add("initial")
        # Trigger an ordinary tick so the daemon enters os.write on the full pipe.
        clock.at = 1_060.0
        _wake_flusher(flusher)
        assert in_write.wait(HANG), "daemon never entered blocking os.write"

        # Tally locks are not held during os.write.
        assert t1._lock.acquire(blocking=False)
        t1._lock.release()
        assert t2._lock.acquire(blocking=False)
        t2._lock.release()

        # Concurrent first addition to t2 and subsequent addition to t1 complete.
        added = threading.Event()

        def concurrent_adds() -> None:
            t1.add("subsequent")
            t2.add("brand_new")
            added.set()

        adder = threading.Thread(target=concurrent_adds)
        adder.start()
        adder.join(HANG)
        assert not adder.is_alive() and added.is_set()

        # Pre-drain non-waiting ask returns immediately while daemon is blocked.
        asked_results: list[bool] = []
        asker = threading.Thread(target=lambda: asked_results.append(flusher.ask()))
        asker.start()
        asker.join(HANG)
        assert not asker.is_alive() and asked_results == [False]

        # Drain the pipe so the blocked write finishes and the asked pass runs.
        collected = bytearray(_drain(reader))
        # Request completion of a final pass to verify full recovery.
        wait_done = threading.Event()
        wait_ok: list[bool] = []

        def finish_wait() -> None:
            wait_ok.append(flusher.ask(120.0))
            wait_done.set()

        waiter = threading.Thread(target=finish_wait)
        waiter.start()
        import time as _time

        deadline = _time.monotonic() + 120.0
        while not wait_done.is_set():
            remaining = deadline - _time.monotonic()
            assert remaining > 0, "daemon did not recover after pipe drained"
            ready, _, _ = select.select([reader], [], [], min(0.05, remaining))
            if ready:
                collected.extend(_drain(reader))
        waiter.join(HANG)
        assert not waiter.is_alive() and wait_ok == [True]
        collected.extend(_drain(reader))

        # Strip filler bytes before the first INFO line.
        payload = bytes(collected).lstrip(b"x").decode("ascii")
        emitted = [line + "\n" for line in payload.splitlines()]
        first_counts: dict[str, int] = {}
        for part in _lines(emitted, "first_tally"):
            for k, v in part.items():
                first_counts[k] = first_counts.get(k, 0) + v
        second_counts: dict[str, int] = {}
        for part in _lines(emitted, "second_tally"):
            for k, v in part.items():
                second_counts[k] = second_counts.get(k, 0) + v
        assert first_counts == {"initial": 1, "subsequent": 1}
        assert second_counts == {"brand_new": 1}
        assert t1.pending() == {} and t2.pending() == {}
    finally:
        # Release the reader before joining the daemon so cleanup can never hang.
        os.close(reader)
        flusher.stop(timeout=120.0)
        out.close()
        os.close(writer)


# -- Test 3: Actual console independence -------------------------------------


def test_actual_console_handler_writes_to_stderr_while_daemon_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 3 (DESIGN_RULING.md E.3): hold the daemon inside os.write on the
    real _Out duplicate descriptor while stderr has room, send a real
    application console record through the configured StreamHandler, and
    assert its bytes reach the stderr pipe before releasing the daemon."""
    from trusted_router import main

    reader, writer = os.pipe()
    stderr_stream = os.fdopen(os.dup(writer), "w", encoding="utf-8", closefd=True)
    app_logger = logging.getLogger("trusted_router")
    monkeypatch.setattr(app_logger, "handlers", [])
    monkeypatch.setattr(sys, "stderr", stderr_stream)
    main._configure_application_logging()
    assert any(getattr(h, main._APP_CONSOLE_HANDLER_MARKER, False) for h in app_logger.handlers)

    out = shape_counts._Out(fd=writer)
    out.open()
    monkeypatch.setattr(shape_counts, "OUT", out)

    in_write = threading.Event()
    release = threading.Event()
    real_write = os.write

    def paused_write(fd: int, data: bytes) -> int:
        if fd == out._fd:
            in_write.set()
            assert release.wait(HOLD)
        return real_write(fd, data)

    monkeypatch.setattr(shape_counts.os, "write", paused_write)
    tally = MinuteCounts("things")
    flusher = shape_counts.Flusher(lambda: (tally,), interval=3_600.0)
    flusher.start()
    log_done = threading.Event()
    log_thread: threading.Thread | None = None
    try:
        tally.add("held_kind")
        flusher.ask()
        assert in_write.wait(HANG), "daemon never entered os.write on duplicate fd"
        assert not release.is_set()

        # Emit a real application record through the configured console handler
        # from a helper thread so a console-handler lock taken inside _Out fails
        # fast instead of deadlocking the test runner.
        def emit_console_record() -> None:
            logging.getLogger("trusted_router.services.async_settle_handler").info("console_record_live")
            log_done.set()

        log_thread = threading.Thread(target=emit_console_record, daemon=True)
        log_thread.start()
        assert log_done.wait(HANG), "console handler blocked behind daemon _Out write"
        arrived = _read_line_timeout(reader)
        assert not release.is_set(), "daemon was released before console record arrived"
        assert arrived == b"INFO trusted_router.services.async_settle_handler console_record_live\n"

        release.set()
        count_line = _read_line_timeout(reader).decode("ascii")
        assert _lines([count_line], "things") == [{"held_kind": 1}]
    finally:
        release.set()
        if log_thread is not None:
            log_thread.join(HANG)
        flusher.stop(timeout=120.0)
        out.close()
        stderr_stream.close()
        os.close(reader)
        os.close(writer)


def test_application_console_logging_is_idempotent_and_filters_child_debug(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    from trusted_router import main

    buf = io.StringIO()
    app_logger = logging.getLogger("trusted_router")
    child = logging.getLogger("trusted_router.shape_counts_debug_probe")
    original = (app_logger.level, app_logger.propagate, app_logger.disabled, child.level)
    monkeypatch.setattr(app_logger, "handlers", [])
    monkeypatch.setattr(sys, "stderr", buf)
    try:
        main._configure_application_logging()
        main._configure_application_logging()
        child.setLevel(logging.DEBUG)
        child.debug("hidden_debug")
        child.info("visible_info")
    finally:
        app_logger.setLevel(original[0])
        app_logger.propagate = original[1]
        app_logger.disabled = original[2]
        child.setLevel(original[3])
    out = buf.getvalue()
    assert "hidden_debug" not in out
    assert out.count("visible_info") == 1


# -- Test 4: Output budget ---------------------------------------------------


def test_output_budget_caps_ordinary_missed_failed_and_shutdown_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 4 (DESIGN_RULING.md E.4): with a fake monotonic clock synchronized
    at every daemon clock observation, full tallies, missed ticks, failed
    writes, and repeated asks, enforce the exact 60 s interval, line/byte
    limits, and 2-pass shutdown allowance."""
    clock = _Clock(1_000.0)
    tallies = (
        MinuteCounts("settle_shapes"),
        MinuteCounts("heartbeat_verdicts"),
        MinuteCounts("leased_wire"),
    )
    for tally in tallies:
        for idx in range(shape_counts.MAX_NAMES + 5):
            tally.add(f"{tally.metric}-kind-{idx:03d}-" + "x" * 110)
        assert len(tally.pending()) == shape_counts.MAX_NAMES + 1

    pass_finished = threading.Semaphore(0)
    daemon_waiting = threading.Semaphore(0)
    waited_timeouts: list[float | None] = []
    install_done = threading.Event()
    first_clock_call = [True]
    fail_mode = [False]
    advance_in_emit = [0.0]
    emitted: list[str] = []
    attempts_per_pass: list[int] = []
    current_attempts = [0]

    def sync_clock() -> float:
        if first_clock_call[0]:
            first_clock_call[0] = False
            assert install_done.wait(HANG)
        return clock()

    def fake_emit(text: str) -> int:
        current_attempts[0] += 1
        if advance_in_emit[0]:
            clock.at += advance_in_emit[0]
            advance_in_emit[0] = 0.0
        if fail_mode[0]:
            return 0
        emitted.append(text)
        return len(text.encode("ascii", "backslashreplace"))

    monkeypatch.setattr(shape_counts, "emit", fake_emit)

    class _ObservedFlusher(shape_counts.Flusher):
        def flush(self) -> None:
            current_attempts[0] = 0
            super().flush()
            attempts_per_pass.append(current_attempts[0])
            pass_finished.release()

    flusher = _ObservedFlusher(lambda: tallies, interval=shape_counts.INTERVAL_SECONDS, clock=sync_clock)
    flusher.start()
    passes = flusher._passes
    daemon = flusher._thread
    assert passes is not None and daemon is not None
    real_wait = passes.cond.wait

    def tracked_wait(timeout: float | None = None) -> bool:
        if threading.current_thread() is daemon:
            waited_timeouts.append(timeout)
            daemon_waiting.release()
            return real_wait(None)
        # The waiting caller does not give up after the real 0.5 s; separate
        # deadline tests check the bound.
        return real_wait(HANG)

    passes.cond.wait = tracked_wait  # type: ignore[method-assign]
    install_done.set()

    def probe(at: float, *, expected_passes: int, expected_remaining: float) -> None:
        with passes.cond:
            clock.at = at
            passes.cond.notify_all()
        assert daemon_waiting.acquire(timeout=HANG)
        assert len(attempts_per_pass) == expected_passes
        assert waited_timeouts[-1] == pytest.approx(expected_remaining)

    try:
        # Initial observation at t=1_000.0 waits the full 60 s interval.
        assert daemon_waiting.acquire(timeout=HANG)
        assert waited_timeouts[-1] == pytest.approx(60.0)

        # Before 60 s elapses (including at 30 s), waking the daemon causes 0 passes.
        probe(1_030.0, expected_passes=0, expected_remaining=30.0)
        probe(1_059.9, expected_passes=0, expected_remaining=0.1)

        # Advance to 1_060.0 -> exactly 1 ordinary pass (<= 3 lines, < 10,500 bytes).
        with passes.cond:
            clock.at = 1_060.0
            passes.cond.notify_all()
        assert pass_finished.acquire(timeout=HANG)
        assert daemon_waiting.acquire(timeout=HANG)
        assert len(attempts_per_pass) == 1 and attempts_per_pass[0] == 3
        assert len(emitted) == 3
        assert all(len(t.encode("ascii")) < shape_counts.LINE_BYTES for t in emitted)
        assert sum(len(t.encode("ascii")) for t in emitted) < shape_counts.PASS_BYTES
        # Next ordinary pass must be scheduled 60 s after completion (1_120.0), not 30 s.
        assert waited_timeouts[-1] == pytest.approx(60.0)
        probe(1_090.0, expected_passes=1, expected_remaining=30.0)
        probe(1_119.9, expected_passes=1, expected_remaining=0.1)

        # Missed ticks: next ordinary pass blocks for 5 minutes (+300 s -> t=1_420).
        advance_in_emit[0] = 300.0
        with passes.cond:
            clock.at = 1_120.0
            passes.cond.notify_all()
        assert pass_finished.acquire(timeout=HANG)
        assert daemon_waiting.acquire(timeout=HANG)
        assert len(attempts_per_pass) == 2 and len(emitted) == 6
        assert waited_timeouts[-1] == pytest.approx(60.0)
        # Next ordinary pass is scheduled at 1_420 + 60 = 1_480, NOT 1_450 or 5 catch-up passes.
        for probe_t in (1_420.0, 1_450.0, 1_479.9):
            probe(probe_t, expected_passes=2, expected_remaining=1_480.0 - probe_t)

        with passes.cond:
            clock.at = 1_480.0
            passes.cond.notify_all()
        assert pass_finished.acquire(timeout=HANG)
        assert daemon_waiting.acquire(timeout=HANG)
        assert len(attempts_per_pass) == 3 and len(emitted) == 9
        assert waited_timeouts[-1] == pytest.approx(60.0)

        # Failed writes: each tally is attempted once with no retry loop.
        fail_mode[0] = True
        with passes.cond:
            clock.at = 1_540.0
            passes.cond.notify_all()
        assert pass_finished.acquire(timeout=HANG)
        assert daemon_waiting.acquire(timeout=HANG)
        assert len(attempts_per_pass) == 4 and attempts_per_pass[-1] == 3
        assert len(emitted) == 9  # nothing written on failed pass
        assert waited_timeouts[-1] == pytest.approx(60.0)
        probe(1_570.0, expected_passes=4, expected_remaining=30.0)
        fail_mode[0] = False

        # Shutdown allowance: pre-drain (pass 1) + post-drain (pass 2) = 2 passes max.
        before_shutdown = len(emitted)
        assert flusher.ask() is False  # pre-drain ask (no wait) -> shutdown pass 1
        assert pass_finished.acquire(timeout=HANG)
        assert daemon_waiting.acquire(timeout=HANG)
        assert passes.asked == 1 and passes.done == 1

        assert flusher.ask(shape_counts.SHUTDOWN_SECONDS) is True  # post-drain -> shutdown pass 2
        assert pass_finished.acquire(timeout=HANG)
        assert daemon_waiting.acquire(timeout=HANG)
        assert passes.asked == shape_counts.SHUTDOWN_PASSES == 2 and passes.done == 2

        # Further asks (both waiting and non-waiting) must be refused without
        # incrementing passes.asked or running a third pass.
        assert flusher.ask(shape_counts.SHUTDOWN_SECONDS) is False
        assert passes.asked == shape_counts.SHUTDOWN_PASSES
        assert flusher.ask() is False
        assert passes.asked == shape_counts.SHUTDOWN_PASSES
        probe(1_570.0, expected_passes=6, expected_remaining=60.0)
        assert passes.done == shape_counts.SHUTDOWN_PASSES
        assert len(attempts_per_pass) == 6

        shutdown_lines = emitted[before_shutdown:]
        assert len(shutdown_lines) == 6 == shape_counts.SHUTDOWN_PASSES * len(tallies)
        assert all(len(t.encode("ascii")) < shape_counts.LINE_BYTES for t in shutdown_lines)
        assert sum(len(t.encode("ascii")) for t in shutdown_lines) < shape_counts.SHUTDOWN_BYTES
    finally:
        install_done.set()
        flusher.stop(timeout=120.0)

    # Also verify a non-waiting third ask directly when the first two asks had no wait.
    second_tally = MinuteCounts("settle_shapes")
    for idx in range(5):
        second_tally.add(f"k-{idx}")
    second_done = threading.Semaphore(0)
    second_passes_ran = [0]

    class _CountingFlusher(shape_counts.Flusher):
        def flush(self) -> None:
            second_passes_ran[0] += 1
            super().flush()
            second_done.release()

    flusher2 = _CountingFlusher(lambda: (second_tally,), interval=3_600.0, clock=_Clock(2_000.0))
    flusher2.start()
    passes2 = flusher2._passes
    assert passes2 is not None
    try:
        assert flusher2.ask() is False
        assert second_done.acquire(timeout=HANG)
        assert flusher2.ask() is False
        assert second_done.acquire(timeout=HANG)
        with passes2.cond:
            assert passes2.cond.wait_for(lambda: passes2.done == 2, timeout=HANG)
        # Third non-waiting ask must not be accepted.
        assert flusher2.ask() is False
        assert passes2.asked == shape_counts.SHUTDOWN_PASSES == 2
        assert passes2.done == 2 and second_passes_ran[0] == 2
    finally:
        flusher2.stop(timeout=120.0)


# -- Test 5: Fair carry-over -------------------------------------------------


def test_fair_carry_over_drains_500_long_names_under_continuous_hot_additions(
    logs: list[str],
) -> None:
    """Test 5 (DESIGN_RULING.md E.5): fill a tally with 500 valid long settle
    signatures and re-add more than a full line of lexicographically smallest
    hot names every minute. Assert the exact oldest-outstanding prefix is
    written on each pass, every original name drains in bounded passes, every
    line parses independently, and written + remaining always equals total
    additions."""
    base_names = _longest_older_signatures(shape_counts.MAX_NAMES)
    assert len(set(base_names)) == shape_counts.MAX_NAMES
    ordered_alpha = sorted(base_names)
    # 30 lexicographically smallest names exceed one full ~22-name line, so
    # sorting the tally starves the remaining 470 names permanently.
    hot = ordered_alpha[:30]
    cold = ordered_alpha[30:]
    # Insertion order is neither sorted nor reverse-sorted.
    names = list(hot[15:]) + list(cold[:15]) + list(hot[:15]) + list(reversed(cold[15:]))
    assert len(names) == shape_counts.MAX_NAMES and len(set(names)) == shape_counts.MAX_NAMES
    assert names != ordered_alpha and names != list(reversed(ordered_alpha))

    tally = MinuteCounts("settle_shapes", names=shape_counts.SETTLES.names)
    additions: dict[str, int] = {}
    expected_order: list[str] = []
    for name in names:
        tally.add(name)
        additions[name] = 1
        expected_order.append(name)

    emitted_totals: dict[str, int] = {}
    seen_original: set[str] = set()
    passes = 0
    while len(seen_original) < len(names):
        passes += 1
        assert passes <= 35, f"starvation: only {len(seen_original)}/{len(names)} seen after {passes} passes"
        before = len(logs)
        tally.flush()
        assert len(logs) == before + 1
        text = logs[-1]
        assert len(text.encode("ascii")) < shape_counts.LINE_BYTES
        ((more, part),) = _records([text], "settle_shapes")
        if passes == 1:
            assert len(part) < len(hot), "hot set must exceed one full line"
        # Exact oldest-outstanding prefix in insertion order.
        assert list(part.keys()) == expected_order[:len(part)]
        expected_order = expected_order[len(part):]
        assert shape_counts.INVALID not in part
        assert shape_counts.SETTLES.names is not None
        allowed = shape_counts.SETTLES.names()
        assert all(allowed(k) is True for k in part)
        for k, v in part.items():
            emitted_totals[k] = emitted_totals.get(k, 0) + v
            if k in additions:
                seen_original.add(k)
        # Conservation invariant after every single pass.
        remaining = tally.pending()
        assert more == (1 if remaining else 0)
        assert list(remaining.keys()) == expected_order
        combined = dict(emitted_totals)
        for k, v in remaining.items():
            combined[k] = combined.get(k, 0) + v
        assert combined == additions
        # Keep hammering the full-line-plus hot set every minute.
        for name in hot:
            tally.add(name)
            additions[name] += 1
            if name not in expected_order:
                expected_order.append(name)
        assert list(tally.pending().keys()) == expected_order

    assert seen_original == set(names)
    # Stop adding hot names and drain the remainder cleanly to more=0.
    while tally.pending():
        tally.flush()
        ((more, part),) = _records([logs[-1]], "settle_shapes")
        assert list(part.keys()) == expected_order[:len(part)]
        expected_order = expected_order[len(part):]
        for k, v in part.items():
            emitted_totals[k] = emitted_totals.get(k, 0) + v
        assert more == (1 if tally.pending() else 0)
    assert expected_order == []
    assert emitted_totals == additions


# -- Test 6: Concurrent additions --------------------------------------------


def test_concurrent_additions_during_write_preserve_counts_order_and_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 6 (DESIGN_RULING.md E.6): pause output after snapshotting; add to
    selected, unselected, and new names at capacity; assert no lost counts,
    no double counts, bounded storage, fair re-queuing behind unsent names,
    and proper `other` handling."""
    tally = MinuteCounts("things", max_names=26)
    names = [f"k{idx:02d}-" + "x" * 140 for idx in range(26)]
    additions: dict[str, int] = {}
    for name in names:
        tally.add(name)
        additions[name] = 1

    in_emit = threading.Event()
    release_emit = threading.Event()
    written: list[str] = []

    def paused_emit(text: str) -> int:
        written.append(text)
        in_emit.set()
        assert release_emit.wait(HOLD)
        return len(text)

    monkeypatch.setattr(shape_counts, "emit", paused_emit)
    flusher = threading.Thread(target=tally.flush)
    flusher.start()
    try:
        assert in_emit.wait(HANG)
        ((more, selected),) = _records(written, "things")
        assert more == 1
        selected_names = list(selected)
        unselected_names = [n for n in names if n not in selected]
        assert selected_names and unselected_names

        # Add to a selected name, an unselected name, and new names at capacity.
        hot_selected = selected_names[0]
        hot_unselected = unselected_names[0]
        tally.add(hot_selected)
        additions[hot_selected] += 1
        tally.add(hot_unselected)
        additions[hot_unselected] += 1
        for extra in ("brand-new-1", "brand-new-2", "brand-new-3"):
            tally.add(extra)
            additions[shape_counts.OTHER] = additions.get(shape_counts.OTHER, 0) + 1
        # Storage never exceeds max_names + 1 even while write is in flight.
        assert len(tally.pending()) == 27 == tally._max_names + 1
    finally:
        release_emit.set()
        flusher.join(HANG)
    assert not flusher.is_alive()

    remaining = tally.pending()
    assert len(remaining) <= tally._max_names + 1
    # Hot selected name moved behind all older unselected names and "other".
    remaining_keys = list(remaining)
    assert remaining_keys[-1] == hot_selected
    assert remaining[hot_selected] == 1
    assert remaining[hot_unselected] == 2
    assert remaining[shape_counts.OTHER] == 3
    for name in selected_names[1:]:
        assert name not in remaining

    # Conservation: written + remaining == additions.
    combined = dict(selected)
    for k, v in remaining.items():
        combined[k] = combined.get(k, 0) + v
    assert combined == additions

    # Also verify concurrent additions to `other` when `other` itself is selected.
    written.clear()
    in_emit.clear()
    release_emit.clear()
    other_tally = MinuteCounts("things", max_names=2)
    for name in ("a", "b", "c", "d"):  # c, d -> other: 2
        other_tally.add(name)
    flusher2 = threading.Thread(target=other_tally.flush)
    flusher2.start()
    try:
        assert in_emit.wait(HANG)
        other_tally.add("e")  # folds into `other` while `other` is in flight
    finally:
        release_emit.set()
        flusher2.join(HANG)
    assert not flusher2.is_alive()
    assert _lines(written, "things") == [{"a": 1, "b": 1, "other": 2}]
    assert other_tally.pending() == {"other": 1}


# -- Test 7: Write outcomes --------------------------------------------------


def test_write_outcomes_complete_zero_error_short_and_permanent_epipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 7 (DESIGN_RULING.md E.7): complete write retires counts; zero
    return and zero-progress errors retain counts with no retry loop; short
    positive write retires counts with no suffix loop and no owed newline;
    permanent EPIPE retains counts and leaves unaffected tallies working."""
    reader, writer = os.pipe()
    out = shape_counts._Out(writer)
    out.open()
    real_write = os.write
    monkeypatch.setattr(shape_counts, "OUT", out)
    try:
        # 1. Complete write retires counts in one os.write.
        calls: list[bytes] = []

        def complete_write(fd: int, data: bytes) -> int:
            calls.append(data)
            return real_write(fd, data)

        monkeypatch.setattr(shape_counts.os, "write", complete_write)
        tally = MinuteCounts("things")
        tally.add("alpha")
        tally.flush()
        assert len(calls) == 1 and tally.pending() == {}
        assert _drain(reader) == calls[0]

        # 2. Zero return retains counts and does not retry.
        zero_calls: list[int] = []
        monkeypatch.setattr(shape_counts.os, "write", lambda _fd, data: (zero_calls.append(len(data)), 0)[1])
        tally.add("zero_case")
        tally.flush()
        assert len(zero_calls) == 1 and tally.pending() == {"zero_case": 1}

        # 3. Zero-progress errors (EAGAIN, EINTR, EIO) retain counts with no retry.
        for err in (BlockingIOError(errno.EAGAIN, "again"), InterruptedError(errno.EINTR, "intr"), OSError(errno.EIO, "io")):
            err_calls: list[int] = []

            def fail_write(_fd: int, data: bytes, _err: OSError = err, _calls: list[int] = err_calls) -> int:
                _calls.append(len(data))
                raise _err

            monkeypatch.setattr(shape_counts.os, "write", fail_write)
            tally.flush()
            assert len(err_calls) == 1 and tally.pending() == {"zero_case": 1}

        # 4. Positive short write retires counts, makes 1 call, owes no newline.
        short_calls: list[int] = []

        def short_write(fd: int, data: bytes) -> int:
            short_calls.append(len(data))
            return real_write(fd, data[:1])

        monkeypatch.setattr(shape_counts.os, "write", short_write)
        tally.flush()
        assert len(short_calls) == 1
        assert tally.pending() == {}  # retired, lost, never replayed
        # Next full write has NO leading owed newline prepended.
        monkeypatch.setattr(shape_counts.os, "write", real_write)
        tally.add("after_short")
        tally.flush()
        raw = _drain(reader)
        expected_next = f'INFO {LOGGER} metric=things more=0 counts={{"after_short":1}}\n'.encode("ascii")
        assert raw == f"INFO {LOGGER}"[:1].encode("ascii") + expected_next
        assert tally.pending() == {}
    finally:
        out.close()
        os.close(reader)
        os.close(writer)

    # 5. Permanent EPIPE (real closed-reader pipe) retains counts and does not
    # stop unaffected tallies in the same pass.
    dead_r, dead_w = os.pipe()
    os.close(dead_r)
    dead_out = shape_counts._Out(dead_w)
    dead_out.open()
    healthy_written: list[str] = []

    class _MixedOut:
        def __call__(self, text: str) -> int:
            if "metric=dead " in text:
                return dead_out(text)
            healthy_written.append(text)
            return len(text)

    monkeypatch.setattr(shape_counts, "OUT", _MixedOut())
    try:
        dead_tally = MinuteCounts("dead")
        ok_tally = MinuteCounts("healthy")
        dead_tally.add("stuck")
        ok_tally.add("good")
        shape_counts.Flusher(lambda: (dead_tally, ok_tally)).flush()
        assert dead_tally.pending() == {"stuck": 1}
        assert ok_tally.pending() == {}
        assert _lines(healthy_written, "healthy") == [{"good": 1}]
        # Second pass on permanent EPIPE still raises nothing and keeps count bounded.
        epipe_flusher = shape_counts.Flusher(lambda: (dead_tally,), interval=3_600.0)
        epipe_flusher.start()
        try:
            # ask() returns True when the pass completed, even though emit wrote 0 bytes.
            assert epipe_flusher.ask(120.0) is True
        finally:
            epipe_flusher.stop(timeout=120.0)
        assert dead_tally.pending() == {"stuck": 1}
    finally:
        dead_out.close()
        os.close(dead_w)


def test_folded_invalid_entry_uses_digit_delta_at_line_limit() -> None:
    empty_bytes = len(f"{shape_counts.PREFIX}metric=things more=0 counts={{}}\n".encode("ascii"))
    # Pad so adding the first folded "invalid" entry (,"invalid":1, 12 bytes)
    # leaves 5 bytes under LINE_BYTES; a second folded entry has delta 0.
    pad_len = shape_counts.LINE_BYTES - empty_bytes - 12 - 5 - 4
    pad_name = "ok_" + "a" * (pad_len - 3)
    counts = {pad_name: 1, "bad1": 1, "bad2": 1}
    packed = shape_counts.line("things", counts, lambda name: name.startswith("ok_"))
    assert packed is not None
    text, taken = packed
    assert len(text.encode("ascii")) < shape_counts.LINE_BYTES
    assert "more=0 " in text
    assert taken == {pad_name: 1, "bad1": 1, "bad2": 1}
    assert _records([text], "things") == [(0, {pad_name: 1, "invalid": 2})]


def test_flush_overlong_metric_and_concurrent_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Non-empty tally whose non-ASCII metric exceeds LINE_BYTES writes nothing and does not raise.
    overlong = MinuteCounts("é" * shape_counts.LINE_BYTES)
    overlong.add("a")
    overlong.flush()
    assert overlong.pending() == {"a": 1}

    # clear() racing with emit() leaves subtraction clean without TypeError.
    racing = MinuteCounts("things")
    racing.add("gone")

    def clear_during_emit(text: str) -> int:
        racing.clear()
        return len(text.encode("ascii"))

    monkeypatch.setattr(shape_counts, "emit", clear_during_emit)
    racing.flush()
    assert racing.pending() == {}


# -- Test 8: Descriptor behavior ---------------------------------------------


def test_descriptor_behavior_regular_file_flags_dup2_closed_reader_and_failed_dup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 8 (DESIGN_RULING.md E.8): regular file without O_APPEND shares
    offset without overwrite (S8); source flags stay unchanged; replacing
    fd 2 after duplication keeps count lines pinned to the original
    destination; closed reader returns 0; failed dup leaves counting in memory."""
    # 1. Interleaved ordinary and count writes to a regular file without O_APPEND.
    log_file = tmp_path / "stderr.log"
    fd = os.open(log_file, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    out = shape_counts._Out(fd)
    try:
        out.open()
        assert out._fd is not None and out._fd != fd
        os.write(fd, b"ordinary-1\n")
        assert out("count-1\n") == len(b"count-1\n")
        os.write(fd, b"ordinary-2\n")
        assert out("count-2\n") == len(b"count-2\n")
    finally:
        out.close()
        os.close(fd)
    assert log_file.read_bytes() == b"ordinary-1\ncount-1\nordinary-2\ncount-2\n"

    # 2. Source blocking flags remain unchanged for both blocking and nonblocking pipes.
    for blocking in (True, False):
        r, w = os.pipe()
        os.set_blocking(w, blocking)
        pipe_out = shape_counts._Out(w)
        try:
            pipe_out.open()
            assert pipe_out._fd is not None and pipe_out._fd != w
            assert os.get_blocking(w) is blocking
            assert os.get_blocking(pipe_out._fd) is blocking
        finally:
            pipe_out.close()
            os.close(r)
            os.close(w)

    # 3. Replacing descriptor 2 via dup2 after startup leaves count lines on the
    # original destination while ordinary stderr moves to the new destination.
    orig_r, orig_w = os.pipe()
    new_r, new_w = os.pipe()
    script = (
        "import os, sys\n"
        "from trusted_router.services import shape_counts\n"
        "new_fd = int(sys.argv[1])\n"
        "shape_counts.start()\n"
        "os.dup2(new_fd, 2)\n"
        "os.write(2, b'after-dup2-ordinary\\n')\n"
        "shape_counts.SETTLES.add(shape_counts.OLDER_NOT_ADMITTED)\n"
        "assert shape_counts.FLUSHER.ask(120.0) is True\n"
        "shape_counts.FLUSHER.stop(120.0)\n"
        "shape_counts.OUT.close()\n"
    )
    proc = subprocess.Popen(  # noqa: S603 - fixed local test program
        [sys.executable, "-c", script, str(new_w)],
        env=_subprocess_env(),
        stdout=subprocess.DEVNULL,
        stderr=orig_w,
        pass_fds=(new_w,),
    )
    os.close(orig_w)
    os.close(new_w)
    try:
        proc.wait(timeout=HANG)
        assert proc.returncode == 0
        orig_data = _read_all_timeout(orig_r).decode("ascii")
        new_data = _read_all_timeout(new_r).decode("ascii")
        assert "metric=settle_shapes more=0" in orig_data
        assert "after-dup2-ordinary" not in orig_data
        assert new_data == "after-dup2-ordinary\n"
    finally:
        os.close(orig_r)
        os.close(new_r)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=HANG)

    # 4. Closed reader returns 0 and raises nothing.
    dead_r, dead_w = os.pipe()
    os.close(dead_r)
    dead_out = shape_counts._Out(dead_w)
    try:
        dead_out.open()
        assert dead_out("nobody\n") == 0
    finally:
        dead_out.close()
        os.close(dead_w)

    # 5. Failed duplication leaves _fd None and writes return 0 without raising.
    bad_out = shape_counts._Out()
    monkeypatch.setattr(shape_counts.os, "dup", lambda _fd: (_ for _ in ()).throw(OSError("bad fd")))
    with pytest.raises(OSError):
        bad_out.open()
    assert bad_out._fd is None
    assert bad_out("unopened\n") == 0


# -- Test 9: Startup and S7 --------------------------------------------------


@pytest.mark.parametrize("surface", ["combined", "internal", "settle-drain"])
def test_startup_prepares_validators_and_single_daemon_on_counting_surfaces(
    surface: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 9 (DESIGN_RULING.md E.9): actual startup on combined, internal,
    and enabled settle-drain builds all three validators, duplicates fd 2, and
    starts exactly one daemon in that order before work begins. Invoking
    thread creation or validator construction from add() fails loudly."""
    from fastapi.testclient import TestClient

    from trusted_router.config import Settings
    from trusted_router.main import create_app
    from trusted_router.services import settle_outbox_worker as worker

    order: list[str] = []
    built: list[str] = []
    real_dup = os.dup
    real_thread_start = threading.Thread.start

    def make_tracked(label: str, builder: Any) -> Any:
        def wrapped() -> Any:
            order.append(f"validator:{label}")
            built.append(label)
            return builder()
        return shape_counts._once(wrapped)

    def tracked_dup(fd: int) -> int:
        order.append("dup")
        return real_dup(fd)

    def tracked_thread_start(self: threading.Thread) -> None:
        if self.name == "minute-counts":
            order.append("thread")
        real_thread_start(self)

    monkeypatch.setattr(shape_counts.SETTLES, "names", make_tracked("settles", shape_counts.settle_names))
    monkeypatch.setattr(shape_counts.HEARTBEATS, "names", make_tracked("heartbeats", shape_counts.heartbeat_names))
    monkeypatch.setattr(shape_counts.LEASED, "names", make_tracked("leased", shape_counts.leased_names))
    monkeypatch.setattr(shape_counts.os, "dup", tracked_dup)
    monkeypatch.setattr(threading.Thread, "start", tracked_thread_start)

    worker_saw_ready: list[bool] = []
    worker_started = threading.Event()
    if surface == "settle-drain":
        def fake_run_worker(_settings: Any, stop: threading.Event, **_kw: Any) -> None:
            daemons = [t for t in threading.enumerate() if t.name == "minute-counts"]
            worker_saw_ready.append(len(daemons) == 1 and daemons[0].is_alive() and len(built) == 3)
            worker_started.set()
            stop.wait(HOLD)
        monkeypatch.setattr(worker, "run_worker", fake_run_worker)

    extra_cfg: dict[str, Any] = {}
    if surface == "settle-drain":
        extra_cfg.update({
            "settle_outbox_fast_drain_enabled": True,
            "settle_outbox_poll_interval_seconds": 1,
            "settle_outbox_pass_budget_seconds": 2,
            "settle_outbox_lease_seconds": 30,
            "settle_outbox_worker_concurrency": 4,
            "settle_outbox_claim_batch": 4,
            "settle_outbox_health_publish_interval_seconds": 1,
        })
    cfg = Settings(
        environment="test",
        service_surface=surface,  # type: ignore[arg-type]
        **extra_cfg,
    )
    shape_counts.FLUSHER.stop(120.0)
    shape_counts.OUT.close()
    shape_counts.FLUSHER.enabled = True
    try:
        app = create_app(cfg, configure_store_arg=False, init_observability=False)
        # Factory construction alone (no serving lifecycle) starts nothing.
        assert order == []
        assert shape_counts.OUT._fd is None
        assert [t for t in threading.enumerate() if t.name == "minute-counts"] == []

        # Entering the serving lifecycle prepares all 3 validators, duplicates
        # fd 2, and starts exactly 1 daemon in that order before work begins.
        with TestClient(app) as client:
            assert order == ["validator:settles", "validator:heartbeats", "validator:leased", "dup", "thread"]
            assert shape_counts.OUT._fd is not None
            daemons = [t for t in threading.enumerate() if t.name == "minute-counts"]
            assert len(daemons) == 1 and daemons[0].is_alive() and daemons[0].daemon
            first_daemon = daemons[0]

            # A second start() call does nothing.
            shape_counts.start()
            assert order == ["validator:settles", "validator:heartbeats", "validator:leased", "dup", "thread"]
            assert shape_counts.FLUSHER._thread is first_daemon

            if surface == "settle-drain":
                assert worker_started.wait(HANG)
            else:
                assert client.get("/health").status_code == 200
                assert shape_counts.FLUSHER._thread is first_daemon

        if surface == "settle-drain":
            assert worker_saw_ready == [True]

        # Make thread creation and validator construction fail loudly if add() touches them.
        def forbidden(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("add() must never construct a thread or validator")

        monkeypatch.setattr(shape_counts.threading, "Thread", forbidden)
        monkeypatch.setattr(shape_counts, "settle_names", forbidden)
        monkeypatch.setattr(shape_counts, "heartbeat_names", forbidden)
        monkeypatch.setattr(shape_counts, "leased_names", forbidden)
        shape_counts.SETTLES.add(shape_counts.OLDER_NOT_ADMITTED)
        shape_counts.HEARTBEATS.add("accepted")
        shape_counts.LEASED.add("authorize async=ticket")

        # S7: validators are already warm, so flushing all three tallies needs
        # zero lazy imports and completes cleanly within the shutdown wait.
        written: list[str] = []
        monkeypatch.setattr(shape_counts, "emit", lambda text: (written.append(text), len(text))[1])
        asked = _give_callers_time(monkeypatch)
        assert shape_counts.FLUSHER.ask(shape_counts.SHUTDOWN_SECONDS) is True
        assert all(timeout is not None and timeout <= shape_counts.SHUTDOWN_SECONDS for timeout in asked)
        assert _lines(written, "settle_shapes") == [{shape_counts.OLDER_NOT_ADMITTED: 1}]
        assert _lines(written, "heartbeat_verdicts") == [{"accepted": 1}]
        assert _lines(written, "leased_wire") == [{"authorize async=ticket": 1}]
    finally:
        shape_counts.FLUSHER.stop(120.0)
        shape_counts.OUT.close()
        shape_counts.FLUSHER.enabled = False


def _give_callers_time(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """A busy machine may take longer for a pass than its caller waits. Let the
    callers of the started flusher wait on; what they ask for is in the list."""
    passes, daemon = shape_counts.FLUSHER._passes, shape_counts.FLUSHER._thread
    assert passes is not None and daemon is not None
    real_wait = passes.cond.wait
    asked: list[float | None] = []

    def wait(timeout: float | None = None) -> bool:
        if threading.get_ident() != daemon.ident:
            asked.append(timeout)
            timeout = HANG
        return real_wait(timeout)

    monkeypatch.setattr(passes.cond, "wait", wait)
    return asked


def _serving_subprocess_env(surface: str, *, fast_drain: bool = False) -> dict[str, str]:
    environ = _subprocess_env()
    environ.update({
        "TR_SERVICE_SURFACE": surface,
        "TR_SYNTHETIC_SCHEDULER_INTERVAL_SECONDS": "0",
        "TR_ACTIVATION_REMINDER_INTERVAL_SECONDS": "0",
        "TR_REMEDIATOR_IN_PROCESS_ENABLED": "false",
        "TR_SETTLE_OUTBOX_ENABLED": "false",
        "TR_FEDERATION_DEFERRED_SETTLEMENT_ENABLED": "false",
    })
    if fast_drain:
        environ.update({
            "TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED": "true",
            "TR_SETTLE_OUTBOX_POLL_INTERVAL_SECONDS": "1",
            "TR_SETTLE_OUTBOX_PASS_BUDGET_SECONDS": "2",
            "TR_SETTLE_OUTBOX_LEASE_SECONDS": "30",
            "TR_SETTLE_OUTBOX_WORKER_CONCURRENCY": "1",
            "TR_SETTLE_OUTBOX_CLAIM_BATCH": "1",
            "TR_SETTLE_OUTBOX_HEALTH_PUBLISH_INTERVAL_SECONDS": "1",
        })
    return environ


@pytest.mark.parametrize(
    ("mode", "surface", "fast_drain"),
    [
        ("import_only", "combined", False),
        ("factory_only", "combined", False),
        ("factory_only", "internal", False),
        ("factory_only", "settle-drain", True),
        ("serve", "public", False),
        ("serve", "actions", False),
        ("serve", "observer", False),
        ("serve", "control", False),
        ("serve", "settle-drain", False),
    ],
)
def test_non_counting_surfaces_and_factory_imports_start_no_flusher_or_dup_in_subprocess(
    mode: str, surface: str, fast_drain: bool,
) -> None:
    """S1 (fresh subprocesses): importing main or calling create_app without
    serving, or serving any non-counting surface (public, actions, observer,
    control, disabled settle-drain), starts no minute-counts thread and
    duplicates no descriptor."""
    script = """
import asyncio, os, sys, threading
import uvicorn

mode = sys.argv[1]
dup_calls = []
real_dup = os.dup

def tracked_dup(fd):
    out = real_dup(fd)
    dup_calls.append((fd, out))
    return out

os.dup = tracked_dup

from trusted_router import main
from trusted_router.config import get_settings

if mode == "factory_only":
    main.create_app(get_settings(), configure_store_arg=False, init_observability=False)
elif mode == "serve":
    async def run_lifespan():
        config = uvicorn.Config(main.app)
        config.load()
        lifespan = config.lifespan_class(config)
        await lifespan.startup()
        assert not lifespan.startup_failed
        daemons = [t for t in threading.enumerate() if t.name == "minute-counts"]
        assert daemons == [], daemons
        assert dup_calls == [], dup_calls
        sc = sys.modules.get("trusted_router.services.shape_counts")
        if sc is not None:
            assert sc.FLUSHER._started is False
            assert sc.FLUSHER._thread is None
            assert sc.OUT._fd is None
        await lifespan.shutdown()
        assert not lifespan.shutdown_failed

    asyncio.run(run_lifespan())

daemons = [t for t in threading.enumerate() if t.name == "minute-counts"]
assert daemons == [], daemons
assert dup_calls == [], dup_calls
sc = sys.modules.get("trusted_router.services.shape_counts")
if sc is not None:
    assert sc.FLUSHER._started is False
    assert sc.FLUSHER._thread is None
    assert sc.OUT._fd is None
"""
    proc = subprocess.run(  # noqa: S603 - fixed local test program
        [sys.executable, "-c", script, mode],
        env=_serving_subprocess_env(surface, fast_drain=fast_drain),
        capture_output=True,
        text=True,
        timeout=HANG,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.parametrize(
    ("surface", "fast_drain"),
    [
        ("combined", False),
        ("internal", False),
        ("settle-drain", True),
    ],
)
def test_counting_surfaces_start_exactly_one_flusher_and_dup_in_serving_lifecycle_subprocess(
    surface: str, fast_drain: bool,
) -> None:
    """S1 (fresh subprocesses): each counting surface (combined, internal,
    enabled settle-drain) starts zero threads and duplicates no descriptor on
    import or factory creation, then starts exactly one daemon thread and
    duplicates descriptor 2 once in its serving lifecycle before requests or
    worker work begin."""
    script = """
import asyncio, os, sys, threading
import uvicorn

surface = sys.argv[1]
dup_calls = []
real_dup = os.dup

def tracked_dup(fd):
    out = real_dup(fd)
    dup_calls.append((fd, out))
    return out

os.dup = tracked_dup

from trusted_router import main
from trusted_router.services import shape_counts

# Module import and app construction alone must not start the flusher or dup fd 2.
assert [t for t in threading.enumerate() if t.name == "minute-counts"] == []
assert dup_calls == []
assert shape_counts.FLUSHER._started is False
assert shape_counts.FLUSHER._thread is None
assert shape_counts.OUT._fd is None

worker_saw_ready = []
worker_started = threading.Event()
if surface == "settle-drain":
    from trusted_router.services import settle_outbox_worker as worker

    def fake_run_worker(_settings, stop, **_kw):
        daemons = [t for t in threading.enumerate() if t.name == "minute-counts"]
        worker_saw_ready.append(
            len(daemons) == 1
            and daemons[0].is_alive()
            and shape_counts.OUT._fd is not None
            and len(dup_calls) == 1
        )
        worker_started.set()
        stop.wait(120.0)

    worker.run_worker = fake_run_worker

async def run_lifespan():
    config = uvicorn.Config(main.app)
    config.load()
    lifespan = config.lifespan_class(config)
    await lifespan.startup()
    assert not lifespan.startup_failed

    daemons = [t for t in threading.enumerate() if t.name == "minute-counts"]
    assert len(daemons) == 1 and daemons[0].is_alive() and daemons[0].daemon
    first_daemon = daemons[0]
    assert len(dup_calls) == 1 and dup_calls[0][0] == 2
    assert shape_counts.OUT._fd == dup_calls[0][1]
    assert os.fstat(shape_counts.OUT._fd).st_ino == os.fstat(2).st_ino

    if surface == "settle-drain":
        assert worker_started.wait(120.0)
        assert worker_saw_ready == [True]

    # Repeated start() does not add another thread or duplicate another descriptor.
    shape_counts.start()
    daemons_after = [t for t in threading.enumerate() if t.name == "minute-counts"]
    assert daemons_after == [first_daemon]
    assert len(dup_calls) == 1

    await lifespan.shutdown()
    assert not lifespan.shutdown_failed

try:
    asyncio.run(run_lifespan())
finally:
    shape_counts.FLUSHER.stop(120.0)
    shape_counts.OUT.close()
"""
    proc = subprocess.run(  # noqa: S603 - fixed local test program
        [sys.executable, "-c", script, surface],
        env=_serving_subprocess_env(surface, fast_drain=fast_drain),
        capture_output=True,
        text=True,
        timeout=HANG,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_absent_startup_counts_bounded_in_memory_without_thread_or_validators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 9 (absent startup): with FLUSHER enabled and genuinely
    uninitialized (start() not called), add() counts bounded in memory and
    never starts the flusher, creates a thread, duplicates fd 2, or builds a
    validator; ask returns False."""
    called: list[str] = []

    def make_forbidden(label: str) -> Any:
        def forbidden(*_a: Any, **_kw: Any) -> Any:
            called.append(label)
            raise AssertionError(f"{label} must not run without start()")
        return forbidden

    shape_counts.FLUSHER.stop(120.0)
    shape_counts.OUT.close()
    shape_counts.FLUSHER.enabled = True
    try:
        monkeypatch.setattr(shape_counts.threading, "Thread", make_forbidden("Thread"))
        monkeypatch.setattr(shape_counts.os, "dup", make_forbidden("dup"))
        monkeypatch.setattr(shape_counts.SETTLES, "names", make_forbidden("settle_names"))
        monkeypatch.setattr(shape_counts.HEARTBEATS, "names", make_forbidden("heartbeat_names"))
        monkeypatch.setattr(shape_counts.LEASED, "names", make_forbidden("leased_names"))
        assert shape_counts.FLUSHER._started is False
        assert shape_counts.FLUSHER._thread is None and shape_counts.OUT._fd is None

        for idx in range(shape_counts.MAX_NAMES + 25):
            shape_counts.SETTLES.add(f"name-{idx}")
        shape_counts.HEARTBEATS.add("accepted")
        shape_counts.LEASED.add("authorize async=ticket")
        assert called == []
        assert shape_counts.FLUSHER._started is False
        assert shape_counts.FLUSHER._thread is None and shape_counts.OUT._fd is None
        assert len(shape_counts.SETTLES.pending()) == shape_counts.MAX_NAMES + 1
        assert shape_counts.SETTLES.pending()[shape_counts.OTHER] == 25
        assert shape_counts.FLUSHER.ask(0.5) is False
        assert shape_counts.FLUSHER._started is False
        assert shape_counts.FLUSHER._thread is None
    finally:
        shape_counts.FLUSHER.stop(120.0)
        shape_counts.OUT.close()
        shape_counts.FLUSHER.enabled = False


@pytest.mark.parametrize("stage", ["validator", "dup", "thread"])
def test_failed_startup_leaves_serving_and_bounded_counting_untouched(
    stage: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 9 (failed startup): failure in validator build, os.dup, or thread
    start never raises, cleans up partial state, is not retried on a second
    start(), and leaves bounded in-memory counting operational."""
    attempts: list[str] = []
    if stage == "validator":
        def broken_validator() -> Any:
            attempts.append("validator")
            raise RuntimeError("schema unavailable")

        monkeypatch.setattr(shape_counts.SETTLES, "names", broken_validator)
        monkeypatch.setattr(shape_counts.os, "dup", lambda _fd: (_ for _ in ()).throw(AssertionError("dup ran")))
    elif stage == "dup":
        def broken_dup(_fd: int) -> int:
            attempts.append("dup")
            raise OSError("EMFILE")

        monkeypatch.setattr(shape_counts.os, "dup", broken_dup)
    else:
        class _BrokenThread:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def start(self) -> None:
                attempts.append("thread")
                raise RuntimeError("can't start new thread")

        monkeypatch.setattr(shape_counts.threading, "Thread", _BrokenThread)

    shape_counts.FLUSHER.stop(120.0)
    shape_counts.OUT.close()
    shape_counts.FLUSHER.enabled = True
    try:
        shape_counts.start()
        shape_counts.start()  # second call does nothing
        assert attempts == [stage]
        assert shape_counts.OUT._fd is None
        assert shape_counts.FLUSHER._thread is None
        for idx in range(shape_counts.MAX_NAMES + 10):
            shape_counts.SETTLES.add(f"k-{idx}")
        assert len(shape_counts.SETTLES.pending()) == shape_counts.MAX_NAMES + 1
    finally:
        shape_counts.FLUSHER.stop(120.0)
        shape_counts.OUT.close()
        shape_counts.FLUSHER.enabled = False


@pytest.mark.parametrize("entry", ["instance", "module"])
def test_second_start_returns_immediately_while_first_start_is_in_flight(
    entry: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if entry == "instance":
        flusher = shape_counts.Flusher(lambda: (), interval=3_600.0)
        start = flusher.start
    else:
        flusher = shape_counts.FLUSHER
        flusher.stop(120.0)
        shape_counts.OUT.close()
        flusher.enabled = True
        start = shape_counts.start

    paused = threading.Event()
    release = threading.Event()
    second_started = threading.Event()
    real_start = threading.Thread.start

    def pause_daemon_launch(self: threading.Thread) -> None:
        if self.name == "minute-counts":
            paused.set()
            release.wait()
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", pause_daemon_launch)
    asked: queue.Queue[bool] = queue.Queue()

    def call_second() -> None:
        second_started.set()
        start()
        asked.put(flusher.ask())

    first = threading.Thread(target=start)
    second = threading.Thread(target=call_second)
    started_threads: list[threading.Thread] = []
    try:
        first.start()
        started_threads.append(first)
        assert paused.wait(HANG)
        second.start()
        started_threads.append(second)
        assert second_started.wait(HANG)
        assert asked.get(timeout=HANG) is False
        assert flusher._passes is not None and flusher._passes.asked == 0
    finally:
        release.set()
        for thread in started_threads:
            thread.join(HANG)
        flusher.stop(120.0)
        if entry == "module":
            shape_counts.OUT.close()
            flusher.enabled = False
    assert not first.is_alive() and not second.is_alive()


def test_module_start_accepts_tally_without_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shape_counts, "ALL", (MinuteCounts("things"),))
    shape_counts.FLUSHER.stop(120.0)
    shape_counts.OUT.close()
    shape_counts.FLUSHER.enabled = True
    try:
        shape_counts.start()
        assert shape_counts.FLUSHER.ask(120.0) is True
    finally:
        shape_counts.FLUSHER.stop(120.0)
        shape_counts.OUT.close()
        shape_counts.FLUSHER.enabled = False


# -- Test 10: Shutdown and finalization --------------------------------------


def _test_server() -> Any:
    import uvicorn
    from fastapi import FastAPI

    from trusted_router import serve

    return serve.DrainingServer(uvicorn.Config(FastAPI()), drain_seconds=0.0, stall_seconds=None)


async def _attach_completed_lifespan(server: Any) -> None:
    import uvicorn
    from fastapi import FastAPI
    from uvicorn.lifespan.on import LifespanOn

    config = uvicorn.Config(FastAPI())
    config.load()
    lifespan = LifespanOn(config)
    server.lifespan = lifespan
    lifespan.startup_event.set()
    await lifespan.receive_queue.put({"type": "lifespan.shutdown"})
    assert (await lifespan.receive())["type"] == "lifespan.shutdown"
    await lifespan.send({"type": "lifespan.shutdown.complete"})


def test_shutdown_successful_drain_writes_pre_and_during_drain_counts_from_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 10 (successful drain): pre-drain ask wakes daemon without waiting,
    additions during the drain are captured by post-drain last_lines, and
    every write happens on the daemon thread."""
    import uvicorn
    from fastapi import FastAPI

    from trusted_router import serve

    written: list[str] = []
    writers: list[int | None] = []
    first_in_write = threading.Event()
    release_first = threading.Event()

    def slow_emit(text: str) -> int:
        writers.append(threading.get_ident())
        if not first_in_write.is_set():
            first_in_write.set()
            assert release_first.wait(HOLD)
        written.append(text)
        return len(text)

    monkeypatch.setattr(shape_counts, "emit", slow_emit)
    seen_during_drain: list[tuple[bool, list[str]]] = []

    app = FastAPI()

    @app.on_event("shutdown")
    async def _during_drain() -> None:
        assert await asyncio.to_thread(first_in_write.wait, HANG)
        seen_during_drain.append((release_first.is_set(), list(written)))
        shape_counts.SETTLES.add("other")
        release_first.set()

    async def run() -> None:
        config = uvicorn.Config(app)
        config.load()
        server = serve.DrainingServer(config, drain_seconds=0.0, stall_seconds=None)
        server.lifespan = config.lifespan_class(config)
        server.servers = []
        await server.lifespan.startup()
        shape_counts.SETTLES.add(shape_counts.OLDER_NOT_ADMITTED)
        await server.shutdown()

    shape_counts.FLUSHER.stop(120.0)
    shape_counts.OUT.close()
    shape_counts.FLUSHER.enabled = True
    try:
        shape_counts.start()
        daemon = shape_counts.FLUSHER._thread
        assert daemon is not None and daemon.is_alive()
        asked = _give_callers_time(monkeypatch)
        asyncio.run(run())
        assert asked and all(timeout is not None and timeout <= shape_counts.SHUTDOWN_SECONDS for timeout in asked)
    finally:
        release_first.set()
        shape_counts.FLUSHER.stop(120.0)
        shape_counts.OUT.close()
        shape_counts.FLUSHER.enabled = False
    assert seen_during_drain == [(False, [])]
    assert _lines(written, "settle_shapes") == [
        {shape_counts.OLDER_NOT_ADMITTED: 1},
        {"other": 1},
    ]
    assert set(writers) == {daemon.ident} and daemon.ident != threading.get_ident()


@pytest.mark.parametrize(
    "case",
    ["raises", "cancelled", "force_exit", "outstanding_connection", "outstanding_task", "missing_lifespan"],
)
def test_shutdown_skips_last_lines_on_raise_cancel_force_exit_and_incomplete_drain(
    case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 10 (abnormal or incomplete drains): ask_for_lines runs before
    draining, and waiting last_lines is skipped whenever shutdown raises, is
    cancelled, has force_exit set, lacks a completed LifespanOn, or returns
    with connections or tasks left."""
    import uvicorn

    calls: list[str] = []
    monkeypatch.setattr(shape_counts, "ask_for_lines", lambda: calls.append("ask_for_lines"))
    monkeypatch.setattr(shape_counts, "last_lines", lambda: calls.append("last_lines"))

    server = _test_server()

    async def fake_shutdown(self: Any, sockets: Any = None) -> None:
        # Establish every other positive-evidence condition so each case tests
        # its own guard independently.
        self._tasks_drained = True
        if case != "missing_lifespan":
            await _attach_completed_lifespan(self)
            assert self._drain_completed()
        if case == "raises":
            raise RuntimeError("drain failed")
        if case == "cancelled":
            raise asyncio.CancelledError
        if case == "force_exit":
            self.force_exit = True
        elif case == "outstanding_connection":
            self.server_state.connections.add(object())
        elif case == "outstanding_task":
            self.server_state.tasks.add(object())

    monkeypatch.setattr(uvicorn.Server, "shutdown", fake_shutdown)
    if case == "raises":
        with pytest.raises(RuntimeError, match="drain failed"):
            asyncio.run(server.shutdown())
    elif case == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(server.shutdown())
    else:
        asyncio.run(server.shutdown())
    assert calls == ["ask_for_lines"]


def test_shutdown_skips_last_lines_after_real_uvicorn_graceful_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 10 (real pinned Uvicorn timeout): when Uvicorn's own
    timeout_graceful_shutdown expires with a task still unwinding in
    server_state.tasks, DrainingServer.shutdown skips last_lines()."""
    import uvicorn
    from fastapi import FastAPI

    from trusted_router import serve

    calls: list[str] = []
    monkeypatch.setattr(shape_counts, "ask_for_lines", lambda: calls.append("ask_for_lines"))
    monkeypatch.setattr(shape_counts, "last_lines", lambda: calls.append("last_lines"))

    async def run() -> None:
        config = uvicorn.Config(FastAPI(), timeout_graceful_shutdown=0.01)
        config.load()
        server = serve.DrainingServer(config, drain_seconds=0.0, stall_seconds=None)
        server.lifespan = config.lifespan_class(config)
        server.servers = []
        await server.lifespan.startup()
        release_task = asyncio.Event()

        async def stuck_handler() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release_task.wait()

        task = asyncio.create_task(stuck_handler())
        server.server_state.tasks.add(task)
        task.add_done_callback(server.server_state.tasks.discard)
        try:
            await server.shutdown()
            assert task in server.server_state.tasks
        finally:
            release_task.set()
            await asyncio.wait_for(task, timeout=HANG)

    asyncio.run(run())
    assert calls == ["ask_for_lines"]


def test_shutdown_skips_last_lines_when_lifespan_shutdown_hook_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1 regression (case 1): when an application shutdown hook raises,
    Uvicorn's LifespanOn records shutdown_failed and returns normally;
    DrainingServer.shutdown must still skip last_lines()."""
    import uvicorn
    from fastapi import FastAPI
    from uvicorn.lifespan.on import LifespanOn

    from trusted_router import serve

    calls: list[str] = []
    monkeypatch.setattr(shape_counts, "ask_for_lines", lambda: calls.append("ask_for_lines"))
    monkeypatch.setattr(shape_counts, "last_lines", lambda: calls.append("last_lines"))

    app = FastAPI()

    @app.on_event("shutdown")
    async def _raise_on_shutdown() -> None:
        raise RuntimeError("shutdown hook failed")

    async def run() -> None:
        config = uvicorn.Config(app)
        config.load()
        server = serve.DrainingServer(config, drain_seconds=0.0, stall_seconds=None)
        server.lifespan = config.lifespan_class(config)
        server.servers = []
        await server.lifespan.startup()
        await server.shutdown()
        assert isinstance(server.lifespan, LifespanOn)
        assert server.lifespan.shutdown_failed is True
        assert not server.force_exit
        assert not server.server_state.connections
        assert not server.server_state.tasks

    asyncio.run(run())
    assert calls == ["ask_for_lines"]


def test_shutdown_skips_last_lines_when_lifespan_returns_without_shutdown_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S7 regression: when an ASGI lifespan application acknowledges startup
    and returns without sending lifespan.shutdown.complete, LifespanOn's
    finally block still sets shutdown_event with no failure flags; with a
    blocked count daemon, DrainingServer.shutdown must run only the pre-drain
    ask and skip last_lines()."""
    import uvicorn
    from uvicorn.lifespan.on import LifespanOn

    from trusted_router import serve

    reader, writer = _full_pipe(nonblocking=False)
    out = shape_counts._Out(writer)
    in_write = threading.Event()
    real_write = os.write

    def tracked_write(fd: int, data: bytes) -> int:
        if fd == out._fd and not in_write.is_set():
            in_write.set()
        return real_write(fd, data)

    monkeypatch.setattr(shape_counts, "OUT", out)
    monkeypatch.setattr(shape_counts.os, "write", tracked_write)

    calls: list[str] = []
    real_ask = shape_counts.ask_for_lines
    real_last = shape_counts.last_lines

    def spy_ask() -> None:
        calls.append("ask_for_lines")
        real_ask()

    def spy_last() -> None:
        calls.append("last_lines")
        real_last()

    monkeypatch.setattr(shape_counts, "ask_for_lines", spy_ask)
    monkeypatch.setattr(shape_counts, "last_lines", spy_last)

    clock = _Clock(1_000.0)
    clock_observed = threading.Event()

    def observed_clock() -> float:
        now = clock()
        clock_observed.set()
        return now

    async def premature_return_app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            message = await receive()
            assert message["type"] == "lifespan.startup"
            await send({"type": "lifespan.startup.complete"})
            return

    real_clock = shape_counts.FLUSHER._clock
    shape_counts.FLUSHER.stop(120.0)
    shape_counts.FLUSHER._clock = observed_clock
    shape_counts.FLUSHER.enabled = True
    try:
        shape_counts.start()
        passes = shape_counts.FLUSHER._passes
        assert passes is not None
        assert clock_observed.wait(HANG), "daemon never observed initial clock"

        # Block the real count daemon on the full pipe before shutdown.
        shape_counts.SETTLES.add(shape_counts.OLDER_NOT_ADMITTED)
        clock.at = 1_060.0
        _wake_flusher(shape_counts.FLUSHER)
        assert in_write.wait(HANG), "daemon never entered blocking os.write"
        assert passes.asked == 0 and passes.deadline is None

        async def run() -> None:
            config = uvicorn.Config(premature_return_app)
            config.load()
            server = serve.DrainingServer(config, drain_seconds=0.0, stall_seconds=None)
            server.lifespan = config.lifespan_class(config)
            server.servers = []
            await server.lifespan.startup()
            assert isinstance(server.lifespan, LifespanOn)
            # Wait until LifespanOn.main()'s finally block has set shutdown_event.
            await asyncio.wait_for(server.lifespan.shutdown_event.wait(), timeout=HANG)
            assert server.lifespan.startup_event.is_set()
            assert server.lifespan.shutdown_event.is_set()
            await server.shutdown()
            assert not server.lifespan.startup_failed
            assert not server.lifespan.shutdown_failed
            assert not server.lifespan.error_occurred
            assert not server.lifespan.should_exit
            assert server.lifespan.receive_queue.qsize() == 1
            assert not server.force_exit
            assert not server.server_state.connections
            assert not server.server_state.tasks

        asyncio.run(run())
        assert calls == ["ask_for_lines"]
        assert passes.asked == 1
        assert passes.deadline is None
    finally:
        os.close(reader)
        shape_counts.FLUSHER.stop(120.0)
        out.close()
        shape_counts.FLUSHER._clock = real_clock
        shape_counts.FLUSHER.enabled = False
        os.close(writer)


def test_shutdown_skips_last_lines_when_lifespan_completes_before_shutdown_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S7 ordering regression: when an ASGI lifespan application acknowledges
    startup, yields once, sends lifespan.shutdown.complete before uvicorn asks
    it to shut down, and returns without reading lifespan.shutdown, uvicorn
    accepts the send with no failure flags; DrainingServer.shutdown must run
    only the pre-drain ask and skip last_lines()."""
    import uvicorn
    from uvicorn.lifespan.on import LifespanOn

    from trusted_router import serve

    reader, writer = _full_pipe(nonblocking=False)
    out = shape_counts._Out(writer)
    in_write = threading.Event()
    real_write = os.write

    def tracked_write(fd: int, data: bytes) -> int:
        if fd == out._fd and not in_write.is_set():
            in_write.set()
        return real_write(fd, data)

    monkeypatch.setattr(shape_counts, "OUT", out)
    monkeypatch.setattr(shape_counts.os, "write", tracked_write)

    calls: list[str] = []
    events: list[str] = []
    real_ask = shape_counts.ask_for_lines
    real_last = shape_counts.last_lines

    def spy_ask() -> None:
        calls.append("ask_for_lines")
        events.append("ask_for_lines")
        real_ask()

    def spy_last() -> None:
        calls.append("last_lines")
        events.append("last_lines")
        real_last()

    monkeypatch.setattr(shape_counts, "ask_for_lines", spy_ask)
    monkeypatch.setattr(shape_counts, "last_lines", spy_last)

    clock = _Clock(1_000.0)
    clock_observed = threading.Event()

    def observed_clock() -> float:
        now = clock()
        clock_observed.set()
        return now

    async def premature_complete_app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            message = await receive()
            assert message["type"] == "lifespan.startup"
            await send({"type": "lifespan.startup.complete"})
            await asyncio.sleep(0)
            events.append("send_shutdown_complete")
            await send({"type": "lifespan.shutdown.complete"})
            return

    real_clock = shape_counts.FLUSHER._clock
    shape_counts.FLUSHER.stop(120.0)
    shape_counts.FLUSHER._clock = observed_clock
    shape_counts.FLUSHER.enabled = True
    try:
        shape_counts.start()
        passes = shape_counts.FLUSHER._passes
        assert passes is not None
        assert clock_observed.wait(HANG), "daemon never observed initial clock"

        # Block the real count daemon on the full pipe before shutdown.
        shape_counts.SETTLES.add(shape_counts.OLDER_NOT_ADMITTED)
        clock.at = 1_060.0
        _wake_flusher(shape_counts.FLUSHER)
        assert in_write.wait(HANG), "daemon never entered blocking os.write"
        assert passes.asked == 0 and passes.deadline is None

        async def run() -> None:
            config = uvicorn.Config(premature_complete_app)
            config.load()
            server = serve.DrainingServer(config, drain_seconds=0.0, stall_seconds=None)
            server.lifespan = config.lifespan_class(config)
            server.servers = []
            await server.lifespan.startup()
            assert isinstance(server.lifespan, LifespanOn)
            assert server.lifespan.startup_event.is_set()
            assert not server.lifespan.shutdown_event.is_set()
            await server.shutdown()
            assert server.lifespan.shutdown_event.is_set()
            assert not server.lifespan.startup_failed
            assert not server.lifespan.shutdown_failed
            assert not server.lifespan.error_occurred
            assert not server.lifespan.should_exit
            assert server.lifespan.receive_queue.qsize() == 1
            assert not server.force_exit
            assert not server.server_state.connections
            assert not server.server_state.tasks

        asyncio.run(run())
        assert events == ["ask_for_lines", "send_shutdown_complete"]
        assert calls == ["ask_for_lines"]
        assert passes.asked == 1
        assert passes.deadline is None
    finally:
        os.close(reader)
        shape_counts.FLUSHER.stop(120.0)
        out.close()
        shape_counts.FLUSHER._clock = real_clock
        shape_counts.FLUSHER.enabled = False
        os.close(writer)


def test_shutdown_runs_last_lines_for_normal_lifespan_after_shutdown_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S7 positive control: a normal ASGI lifespan application that receives
    lifespan.shutdown and then sends lifespan.shutdown.complete gets both
    pre-drain ask_for_lines and post-drain last_lines."""
    import uvicorn
    from uvicorn.lifespan.on import LifespanOn

    from trusted_router import serve

    calls: list[str] = []
    monkeypatch.setattr(shape_counts, "ask_for_lines", lambda: calls.append("ask_for_lines"))
    monkeypatch.setattr(shape_counts, "last_lines", lambda: calls.append("last_lines"))

    async def normal_lifespan_app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            message = await receive()
            assert message["type"] == "lifespan.startup"
            await send({"type": "lifespan.startup.complete"})
            message = await receive()
            assert message["type"] == "lifespan.shutdown"
            await send({"type": "lifespan.shutdown.complete"})

    async def run() -> None:
        config = uvicorn.Config(normal_lifespan_app)
        config.load()
        server = serve.DrainingServer(config, drain_seconds=0.0, stall_seconds=None)
        server.lifespan = config.lifespan_class(config)
        server.servers = []
        await server.lifespan.startup()
        assert isinstance(server.lifespan, LifespanOn)
        await server.shutdown()
        assert server.lifespan.receive_queue.empty()

    asyncio.run(run())
    assert calls == ["ask_for_lines", "last_lines"]


def test_shutdown_skips_last_lines_when_graceful_timeout_cancelled_task_unwinds_during_lifespan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1 regression (case 2): when Uvicorn's timeout_graceful_shutdown cancels
    a request task that finishes unwinding during lifespan shutdown, the task
    set is empty when super().shutdown() returns, yet DrainingServer.shutdown
    must skip last_lines()."""
    import uvicorn
    from fastapi import FastAPI
    from uvicorn.lifespan.on import LifespanOn

    from trusted_router import serve

    calls: list[str] = []
    monkeypatch.setattr(shape_counts, "ask_for_lines", lambda: calls.append("ask_for_lines"))
    monkeypatch.setattr(shape_counts, "last_lines", lambda: calls.append("last_lines"))

    async def run() -> None:
        clean_config = uvicorn.Config(FastAPI())
        clean_config.load()
        server = serve.DrainingServer(clean_config, drain_seconds=0.0, stall_seconds=None)
        server.lifespan = clean_config.lifespan_class(clean_config)
        server.servers = []
        await server.lifespan.startup()
        await server.shutdown()
        assert calls == ["ask_for_lines", "last_lines"]
        calls.clear()

        task_cancelled = asyncio.Event()
        task_unwound = asyncio.Event()
        app = FastAPI()

        @app.on_event("shutdown")
        async def _wait_for_cancelled_task_to_unwind() -> None:
            await asyncio.wait_for(task_cancelled.wait(), timeout=HANG)
            await asyncio.wait_for(task_unwound.wait(), timeout=HANG)

        config = uvicorn.Config(app, timeout_graceful_shutdown=0.05)
        config.load()
        server.config = config
        server.lifespan = config.lifespan_class(config)
        server.servers = []
        await server.lifespan.startup()

        async def in_flight_request() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                task_cancelled.set()
                raise

        task = asyncio.create_task(in_flight_request())
        server.server_state.tasks.add(task)

        def _on_done(done: asyncio.Task[None]) -> None:
            server.server_state.tasks.discard(done)
            task_unwound.set()

        task.add_done_callback(_on_done)

        await server.shutdown()
        assert task.cancelled()
        assert not server.force_exit
        assert not server.server_state.connections
        assert not server.server_state.tasks
        assert isinstance(server.lifespan, LifespanOn)
        assert server.lifespan.shutdown_event.is_set()
        assert not server.lifespan.shutdown_failed
        assert not server.lifespan.error_occurred

    asyncio.run(run())
    assert calls == ["ask_for_lines"]


def test_shutdown_skips_last_lines_when_dedicated_settle_worker_outlives_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1 regression (case 3): when the dedicated settle drain worker outlives
    its shutdown join and adds a count afterwards, LifespanOn completes cleanly
    with no tasks in server_state, yet DrainingServer.shutdown must skip
    last_lines()."""
    import uvicorn
    from uvicorn.lifespan.on import LifespanOn

    from trusted_router import serve
    from trusted_router.config import Settings
    from trusted_router.services import settle_outbox_worker as worker

    calls: list[str] = []
    monkeypatch.setattr(shape_counts, "ask_for_lines", lambda: calls.append("ask_for_lines"))
    monkeypatch.setattr(shape_counts, "last_lines", lambda: calls.append("last_lines"))

    entered = threading.Event()
    release = threading.Event()
    added_after = threading.Event()
    worker_threads: list[threading.Thread] = []

    def stuck_worker(settings: Any, stop: threading.Event, *, cadence: Any = None) -> None:
        worker_threads.append(threading.current_thread())
        entered.set()
        assert release.wait(HOLD)
        shape_counts.LEASED.add("settle wire=async-v1 age=live seq=1")
        added_after.set()

    monkeypatch.setattr(worker, "run_worker", stuck_worker)
    monkeypatch.setattr(worker, "SHUTDOWN_JOIN_SECONDS", 0.0)

    settings = Settings(
        service_surface="settle-drain",
        settle_outbox_fast_drain_enabled=True,
        settle_outbox_lease_seconds=30,
        settle_outbox_pass_budget_seconds=10,
        settle_outbox_worker_concurrency=1,
        settle_outbox_claim_batch=1,
        settle_outbox_poll_interval_seconds=0.01,
        settle_outbox_stall_seconds=30.0,
    )
    app = worker.create_worker_app(settings)

    async def run() -> None:
        config = uvicorn.Config(app)
        config.load()
        server = serve.DrainingServer(config, drain_seconds=0.0, stall_seconds=None)
        server.lifespan = config.lifespan_class(config)
        server.servers = []
        await server.lifespan.startup()
        assert entered.wait(HANG)
        await server.shutdown()
        assert not server.force_exit
        assert not server.server_state.connections
        assert not server.server_state.tasks
        assert isinstance(server.lifespan, LifespanOn)
        assert server.lifespan.shutdown_event.is_set()
        assert not server.lifespan.shutdown_failed
        assert not server.lifespan.error_occurred
        assert len(worker_threads) == 1 and worker_threads[0].is_alive()

    try:
        asyncio.run(run())
        assert calls == ["ask_for_lines"]
        release.set()
        assert added_after.wait(HANG)
        assert shape_counts.LEASED.pending() == {"settle wire=async-v1 age=live seq=1": 1}
    finally:
        release.set()
        for t in worker_threads:
            t.join(HANG)
            assert not t.is_alive()
    assert worker.all_workers_finished() is True


def test_shutdown_runs_last_lines_when_dedicated_settle_worker_finishes_within_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1 positive control (case 3): when the dedicated settle drain worker
    exits cleanly on stop within its shutdown join, DrainingServer.shutdown
    runs last_lines()."""
    import uvicorn

    from trusted_router import serve
    from trusted_router.config import Settings
    from trusted_router.services import settle_outbox_worker as worker

    calls: list[str] = []
    monkeypatch.setattr(shape_counts, "ask_for_lines", lambda: calls.append("ask_for_lines"))
    monkeypatch.setattr(shape_counts, "last_lines", lambda: calls.append("last_lines"))

    entered = threading.Event()

    def responsive_worker(settings: Any, stop: threading.Event, *, cadence: Any = None) -> None:
        entered.set()
        stop.wait(HOLD)

    monkeypatch.setattr(worker, "run_worker", responsive_worker)

    settings = Settings(
        service_surface="settle-drain",
        settle_outbox_fast_drain_enabled=True,
        settle_outbox_lease_seconds=30,
        settle_outbox_pass_budget_seconds=10,
        settle_outbox_worker_concurrency=1,
        settle_outbox_claim_batch=1,
        settle_outbox_poll_interval_seconds=0.01,
        settle_outbox_stall_seconds=30.0,
    )
    app = worker.create_worker_app(settings)

    async def run() -> None:
        config = uvicorn.Config(app)
        config.load()
        server = serve.DrainingServer(config, drain_seconds=0.0, stall_seconds=None)
        server.lifespan = config.lifespan_class(config)
        server.servers = []
        await server.lifespan.startup()
        assert entered.wait(HANG)
        assert worker.all_workers_finished() is False
        await server.shutdown()

    asyncio.run(run())
    assert worker.all_workers_finished() is True
    assert calls == ["ask_for_lines", "last_lines"]


def test_shutdown_skips_last_lines_when_late_connection_closes_during_lifespan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn
    from fastapi import FastAPI

    from trusted_router import serve

    calls: list[str] = []
    monkeypatch.setattr(shape_counts, "ask_for_lines", lambda: calls.append("ask_for_lines"))
    monkeypatch.setattr(shape_counts, "last_lines", lambda: calls.append("last_lines"))

    async def run() -> None:
        late_conn = object()
        app = FastAPI()

        @app.on_event("shutdown")
        async def _clear_late_conn() -> None:
            server.server_state.connections.discard(late_conn)

        class _LateConnServer:
            def close(self) -> None:
                pass

            async def wait_closed(self) -> None:
                server.server_state.connections.add(late_conn)

        config = uvicorn.Config(app)
        config.load()
        server = serve.DrainingServer(config, drain_seconds=0.0, stall_seconds=None)
        server.lifespan = config.lifespan_class(config)
        server.servers = [_LateConnServer()]  # type: ignore[list-item]
        await server.lifespan.startup()
        await server.shutdown()
        assert not server.server_state.connections

    asyncio.run(run())
    assert calls == ["ask_for_lines"]


def test_shutdown_dedicated_worker_lookup_unloaded_and_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn
    from fastapi import FastAPI

    from trusted_router import serve

    calls: list[str] = []
    monkeypatch.setattr(shape_counts, "ask_for_lines", lambda: calls.append("ask_for_lines"))
    monkeypatch.setattr(shape_counts, "last_lines", lambda: calls.append("last_lines"))

    async def clean_shutdown() -> None:
        config = uvicorn.Config(FastAPI())
        config.load()
        server = serve.DrainingServer(config, drain_seconds=0.0, stall_seconds=None)
        server.lifespan = config.lifespan_class(config)
        server.servers = []
        await server.lifespan.startup()
        await server.shutdown()

    # Worker module not loaded: clean shutdown runs last_lines() without importing it.
    monkeypatch.delitem(sys.modules, "trusted_router.services.settle_outbox_worker", raising=False)
    asyncio.run(clean_shutdown())
    assert calls == ["ask_for_lines", "last_lines"]
    assert "trusted_router.services.settle_outbox_worker" not in sys.modules

    # Worker check raises: unconfirmed worker state skips last_lines().
    calls.clear()
    broken_worker = SimpleNamespace(
        all_workers_finished=lambda: (_ for _ in ()).throw(RuntimeError("worker probe failed"))
    )
    monkeypatch.setitem(sys.modules, "trusted_router.services.settle_outbox_worker", broken_worker)
    asyncio.run(clean_shutdown())
    assert calls == ["ask_for_lines"]


def test_shutdown_waiting_calls_share_one_absolute_deadline_and_no_atexit_hook(
    logs: list[str],
) -> None:
    """Test 10 (shared absolute deadline, daemon-only writes, no atexit):
    non-waiting ask does not start the deadline; waiting calls share one
    deadline; calls after the deadline wait 0; and no atexit handler is
    registered for shape_counts."""
    # No atexit handler is registered when shape_counts is imported.
    check_atexit = subprocess.run(  # noqa: S603 - fixed local test program
        [
            sys.executable, "-c",
            "import atexit\n"
            "seen = []\n"
            "real_reg = atexit.register\n"
            "atexit.register = lambda fn, *a, **kw: (seen.append(fn), real_reg(fn, *a, **kw))[1]\n"
            "from trusted_router.services import shape_counts\n"
            "assert seen == [], seen\n",
        ],
        env=_subprocess_env(), capture_output=True, text=True, timeout=HANG, check=True,
    )
    assert check_atexit.returncode == 0

    clock = _Clock(100.0)
    tallies: list[MinuteCounts] = []
    flusher = shape_counts.Flusher(lambda: tallies, interval=3_600.0, clock=clock, shutdown_passes=5)
    counts = _Gated("things")
    tallies.append(counts)
    waits_seen: list[float | None] = []
    caller = threading.get_ident()
    flusher.start()
    thread = flusher._thread
    passes = flusher._passes
    assert thread is not None and passes is not None
    try:
        counts.add("a")
        # Non-waiting ask does not set the deadline, even if time advances.
        assert flusher.ask() is False
        assert counts.entered.acquire(timeout=HANG)
        assert passes.deadline is None
        clock.at = 200.0
        counts.gate.release()
        assert counts.flushed.acquire(timeout=HANG)
        with passes.cond:
            assert passes.cond.wait_for(lambda: passes.done >= 1, HANG)

        real_wait = passes.cond.wait

        def call1_finishes(_timeout: float | None) -> bool:
            counts.gate.release()
            clock.at = 200.3
            return real_wait(HANG)

        def call2_early_wakeup(_timeout: float | None) -> bool:
            clock.at = 200.4
            return True

        def call2_times_out(_timeout: float | None) -> bool:
            clock.at = 200.5
            return False

        actions: list[Any] = [call1_finishes, call2_early_wakeup, call2_times_out]

        def fake_wait(timeout: float | None = None) -> bool:
            if threading.get_ident() != caller:
                return real_wait(timeout)
            waits_seen.append(timeout)
            return bool(actions.pop(0)(timeout))

        passes.cond.wait = fake_wait  # type: ignore[method-assign]

        # Call 1 sets deadline = 200.5 and completes at 200.3.
        assert flusher.ask(0.5) is True
        assert passes.deadline == pytest.approx(200.5)
        assert counts.entered.acquire(timeout=HANG) and counts.flushed.acquire(timeout=HANG)

        # Call 2 at 200.35 waits 0.15, wakes at 200.4, waits 0.10, times out at 200.5.
        clock.at = 200.35
        assert flusher.ask(0.5) is False

        # Call 3 at 200.5 and Call 4 at 201.0 wait nothing.
        assert flusher.ask(0.5) is False
        clock.at = 201.0
        assert flusher.ask(0.5) is False
        assert actions == []
        # All flushes ran exclusively on the daemon thread.
        assert set(counts.threads) == {thread.ident} and thread.ident != caller
    finally:
        flusher.stop(timeout=0)
        for _ in range(5):
            counts.gate.release()
        thread.join(HANG)
    assert not thread.is_alive()
    assert waits_seen == [pytest.approx(0.5), pytest.approx(0.15), pytest.approx(0.1)]


def test_flusher_start_failure_ask_and_timeout_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Failed thread.start() clears _thread/_passes so ask() returns False and stop() is clean.
    flusher = shape_counts.Flusher(lambda: (), interval=3_600.0)
    with monkeypatch.context() as mp:
        mp.setattr(
            threading.Thread,
            "start",
            lambda _self: (_ for _ in ()).throw(RuntimeError("start failed")),
        )
        with pytest.raises(RuntimeError, match="start failed"):
            flusher.start()
    assert flusher.ask() is False
    flusher.stop()

    # 2. Failed Thread() leaves _passes set with _thread None; ask() returns False cleanly.
    flusher2 = shape_counts.Flusher(lambda: (), interval=3_600.0)
    with monkeypatch.context() as mp:
        mp.setattr(
            shape_counts.threading,
            "Thread",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("ctor failed")),
        )
        with pytest.raises(RuntimeError, match="ctor failed"):
            flusher2.start()
    assert flusher2.ask(0.5) is False
    flusher2.stop()

    # 3. Early wakeup keeps waiting; timeout returning False when passes.done == asked returns True.
    caller = threading.get_ident()
    caller_times = iter((100.0, 100.1))

    def clock() -> float:
        return next(caller_times, 100.5) if threading.get_ident() == caller else 100.0

    counts = _Gated("things")
    flusher3 = shape_counts.Flusher(lambda: (counts,), interval=3_600.0, clock=clock)
    flusher3.start()
    passes3 = flusher3._passes
    assert passes3 is not None
    real_wait = passes3.cond.wait
    wait_calls = 0

    def fake_wait(timeout: float | None = None) -> bool:
        nonlocal wait_calls
        if threading.get_ident() != caller:
            return real_wait(timeout)
        wait_calls += 1
        if wait_calls == 1:
            return True
        counts.gate.release()
        while passes3.done < 1:
            assert real_wait(HANG)
        return False

    passes3.cond.wait = fake_wait  # type: ignore[method-assign]
    try:
        counts.add("a")
        assert flusher3.ask(0.5) is True
        assert wait_calls == 2
        assert counts.flushed.acquire(timeout=HANG)
    finally:
        counts.gate.release()
        flusher3.stop()


def test_production_last_lines_wrapper_waits_at_most_shutdown_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2: exercise the production ask_for_lines() and last_lines() wrappers
    on the global FLUSHER with an injected clock and a blocked daemon,
    verifying ask_for_lines() sets no deadline and last_lines() waits at most
    SHUTDOWN_SECONDS (0.5 s), not 5 s."""
    clock = _Clock(500.0)
    in_write = threading.Event()
    release = threading.Event()
    written: list[str] = []

    def gated_emit(text: str) -> int:
        in_write.set()
        assert release.wait(HOLD)
        written.append(text)
        return len(text)

    monkeypatch.setattr(shape_counts, "emit", gated_emit)
    real_clock = shape_counts.FLUSHER._clock
    shape_counts.FLUSHER.stop(120.0)
    shape_counts.OUT.close()
    shape_counts.FLUSHER._clock = clock
    shape_counts.FLUSHER.enabled = True
    waits_seen: list[float | None] = []
    caller = threading.get_ident()
    try:
        shape_counts.start()
        passes = shape_counts.FLUSHER._passes
        assert passes is not None

        # Pre-drain production ask_for_lines() wakes the daemon without waiting
        # and does not start the shutdown deadline.
        shape_counts.SETTLES.add(shape_counts.OLDER_NOT_ADMITTED)
        shape_counts.ask_for_lines()
        assert in_write.wait(HANG)
        assert passes.asked == 1 and passes.deadline is None
        release.set()
        with passes.cond:
            assert passes.cond.wait_for(lambda: passes.done == 1, timeout=HANG)

        # Post-drain production last_lines() with daemon held in emit must wait
        # exactly SHUTDOWN_SECONDS (0.5 s) and return without waiting longer.
        in_write.clear()
        release.clear()
        shape_counts.SETTLES.add("other")
        real_wait = passes.cond.wait

        def tracked_caller_wait(timeout: float | None = None) -> bool:
            if threading.get_ident() != caller:
                return real_wait(timeout)
            waits_seen.append(timeout)
            if timeout is not None:
                clock.at += timeout
            return False

        passes.cond.wait = tracked_caller_wait  # type: ignore[method-assign]
        shape_counts.last_lines()
        assert in_write.wait(HANG)
        assert not release.is_set()
        assert passes.asked == 2
        assert passes.deadline == pytest.approx(500.0 + shape_counts.SHUTDOWN_SECONDS)
        assert waits_seen == [pytest.approx(shape_counts.SHUTDOWN_SECONDS)]
        assert clock.at == pytest.approx(500.0 + shape_counts.SHUTDOWN_SECONDS)
    finally:
        release.set()
        shape_counts.FLUSHER.stop(120.0)
        shape_counts.OUT.close()
        shape_counts.FLUSHER._clock = real_clock
        shape_counts.FLUSHER.enabled = False
    assert _lines(written, "settle_shapes") == [
        {shape_counts.OLDER_NOT_ADMITTED: 1},
        {"other": 1},
    ]


def test_subprocess_exits_cleanly_with_daemon_blocked_on_full_pipe() -> None:
    """Test 10 (subprocess finalization): a real subprocess whose daemon is
    blocked inside os.write on a full stderr pipe exits cleanly and promptly
    without draining the pipe and with no fatal interpreter-shutdown error."""
    err_r, err_w = _full_pipe(nonblocking=False)
    ack_r, ack_w = os.pipe()
    go_r, go_w = os.pipe()
    script = (
        "import os, sys, threading\n"
        "from trusted_router.services import shape_counts\n"
        "ack_fd, go_fd = int(sys.argv[1]), int(sys.argv[2])\n"
        "real_write = os.write\n"
        "def tracked_write(fd, data):\n"
        "    if fd == shape_counts.OUT._fd:\n"
        "        real_write(ack_fd, b'entering_write\\n')\n"
        "    return real_write(fd, data)\n"
        "shape_counts.os.write = tracked_write\n"
        "shape_counts.start()\n"
        "shape_counts.SETTLES.add(shape_counts.OLDER_NOT_ADMITTED)\n"
        "shape_counts.ask_for_lines()\n"
        "assert os.read(go_fd, 5) == b'exit\\n'\n"
    )
    proc = subprocess.Popen(  # noqa: S603 - fixed local test program
        [sys.executable, "-c", script, str(ack_w), str(go_r)],
        env=_subprocess_env(),
        stdout=subprocess.PIPE,
        stderr=err_w,
        pass_fds=(ack_w, go_r),
    )
    os.close(ack_w)
    os.close(go_r)
    try:
        assert _read_line_timeout(ack_r) == b"entering_write\n"
        os.write(go_w, b"exit\n")
        # Wait for subprocess exit WITHOUT draining err_r.
        proc.wait(timeout=HANG)
        assert proc.returncode == 0
        os.close(err_w)
        err_w = -1
        tail = _drain(err_r)
        assert b"Fatal Python error" not in tail and b"Traceback" not in tail
        assert proc.stdout is not None and proc.stdout.read() == b""
    finally:
        for fd in (err_r, err_w, ack_r, go_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=HANG)


# -- Test 11: Reader and validation ------------------------------------------


_READER_RE = re.compile(
    rf"INFO {re.escape(LOGGER)} metric=(settle_shapes|heartbeat_verdicts|leased_wire) "
    r"more=([01]) counts=(\{[^\n]*\})\n"
)


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key: {key!r}")
        out[key] = value
    return out


_METRIC_VALIDATORS = {counts.metric: counts.names for counts in shape_counts.ALL}


def _strict_parse_line(raw: str) -> tuple[str, int, dict[str, int]] | None:
    """Reference reader per docs/runbooks/fastpath-terminal-counts.md:
    accepts one complete valid line under LINE_BYTES with unique JSON keys and
    metric-valid names (retaining 'invalid' as a recognized evidence
    limitation), and refuses any malformed, truncated, over-length, or
    concatenated record whole."""
    try:
        encoded = raw.encode("ascii")
    except UnicodeEncodeError:
        return None
    if len(encoded) >= shape_counts.LINE_BYTES:
        return None
    match = _READER_RE.fullmatch(raw)
    if match is None:
        return None
    metric, more_str, payload = match.groups()
    validator_factory = _METRIC_VALIDATORS.get(metric)
    if validator_factory is None:
        return None
    try:
        counts = json.loads(payload, object_pairs_hook=_reject_duplicate_json_keys)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(counts, dict) or not counts:
        return None
    allowed = validator_factory()
    for k, v in counts.items():
        if type(k) is not str or type(v) is not int or v <= 0:
            return None
        if k != shape_counts.INVALID and not allowed(k):
            return None
    return metric, int(more_str), counts


def test_strict_reader_rejects_malformed_and_concatenated_lines_and_keeps_valid_ones() -> None:
    """Test 11 (DESIGN_RULING.md E.11 / S5): strict reader rejects truncated,
    malformed, duplicate-key, over-length, cross-metric, impossible-signature,
    and concatenated records, preserves 'invalid' as an evidence limitation,
    and keeps independent valid lines usable."""
    valid_1 = f'INFO {LOGGER} metric=heartbeat_verdicts more=1 counts={{"accepted":2,"replay":1}}\n'
    valid_2 = f'INFO {LOGGER} metric=heartbeat_verdicts more=0 counts={{"accepted":3,"leased.accepted":4}}\n'
    short_prefix = f'INFO {LOGGER} metric=heartbeat_verdicts more=0 counts={{"accepted":'

    # Impossible endpoint signature refused by the producer's settle validator:
    # endpoint field is sent as string ('p'), which makes endpoint=none impossible.
    older_names = [name for name in GatewaySettleRequest.model_fields if name not in shape_counts.OLDER_SKIPPED]
    chars = ["-"] * len(older_names)
    chars[older_names.index("endpoint")] = "p"
    impossible_endpoint = (
        f"wire=older kind=settle again=0 endpoint=none route=none fields={''.join(chars)} extra=0"
    )
    assert shape_counts.SETTLES.names is not None
    assert shape_counts.SETTLES.names()(impossible_endpoint) is False

    # Build a 3,608-byte (and an exact 3,500-byte) record from valid settle signatures.
    long_sigs = _longest_older_signatures(24)
    over_long_body: dict[str, int] = {}
    over_long_line = ""
    for sig in long_sigs:
        over_long_body[sig] = 1
        candidate = (
            f"INFO {LOGGER} metric=settle_shapes more=0 counts="
            + json.dumps(over_long_body, separators=(",", ":"))
            + "\n"
        )
        if len(candidate.encode("ascii")) >= 3_600:
            over_long_line = candidate
            break
    assert len(over_long_line.encode("ascii")) >= 3_600
    exact_limit_prefix = f'INFO {LOGGER} metric=heartbeat_verdicts more=0 counts={{"accepted":'
    exact_limit_digits = shape_counts.LINE_BYTES - len(exact_limit_prefix) - len("}\n")
    exact_limit_line = exact_limit_prefix + ("9" * exact_limit_digits) + "}\n"
    assert len(exact_limit_line.encode("ascii")) == shape_counts.LINE_BYTES
    one_under_line = exact_limit_prefix + ("9" * (exact_limit_digits - 1)) + "}\n"
    assert len(one_under_line.encode("ascii")) == shape_counts.LINE_BYTES - 1
    assert _strict_parse_line(one_under_line) is not None

    malformed = [
        short_prefix + "\n",                     # truncated JSON
        short_prefix + valid_2,                  # short-write fragment glued to next line
        valid_1.rstrip("\n"),                    # missing trailing newline
        valid_1 + "trailing\n",                  # trailing text
        valid_1 + valid_2,                       # two records without line split
        valid_1.replace("more=1", "more=2"),     # invalid more flag
        valid_1.replace("heartbeat_verdicts", "unknown_metric"),
        f'INFO {LOGGER} metric=heartbeat_verdicts more=0 counts={{}}\n',
        f'INFO {LOGGER} metric=heartbeat_verdicts more=0 counts={{"accepted":0}}\n',
        f'INFO {LOGGER} metric=heartbeat_verdicts more=0 counts={{"accepted":"1"}}\n',
        f'INFO {LOGGER} metric=heartbeat_verdicts more=0 counts={{"accepted":true}}\n',
        # S5: impossible endpoint signature refused by producer
        f'INFO {LOGGER} metric=settle_shapes more=0 counts={json.dumps({impossible_endpoint: 1}, separators=(",", ":"))}\n',
        # S5: duplicate JSON keys
        f'INFO {LOGGER} metric=heartbeat_verdicts more=0 counts={{"accepted":1,"accepted":2}}\n',
        f'INFO {LOGGER} metric=settle_shapes more=0 counts={{"invalid":1,"invalid":2}}\n',
        # S5: encoded length >= LINE_BYTES (exact 3,500 and > 3,600 bytes)
        exact_limit_line,
        over_long_line,
        # S5: cross-metric names
        f'INFO {LOGGER} metric=leased_wire more=0 counts={{"accepted":1}}\n',
        f'INFO {LOGGER} metric=leased_wire more=0 counts={{"leased.accepted":1}}\n',
        f'INFO {LOGGER} metric=heartbeat_verdicts more=0 counts={{"authorize async=ticket":1}}\n',
        f'INFO {LOGGER} metric=settle_shapes more=0 counts={{"accepted":1}}\n',
    ]
    for bad in malformed:
        assert _strict_parse_line(bad) is None, bad

    # "invalid" remains a recognized evidence limitation on every metric.
    for metric in ("settle_shapes", "heartbeat_verdicts", "leased_wire"):
        invalid_line = f'INFO {LOGGER} metric={metric} more=0 counts={{"invalid":2}}\n'
        assert _strict_parse_line(invalid_line) == (metric, 0, {"invalid": 2})

    # Stream with a missing line and a spoiled/concatenated line between two
    # independent valid lines: valid lines parse and sum cleanly.
    stream = [valid_1, short_prefix + valid_2, valid_2]
    totals: dict[str, int] = {}
    accepted_lines = 0
    for item in stream:
        parsed = _strict_parse_line(item)
        if parsed is None:
            continue
        metric, _more, counts = parsed
        assert metric == "heartbeat_verdicts"
        accepted_lines += 1
        for k, v in counts.items():
            totals[k] = totals.get(k, 0) + v
    assert accepted_lines == 2
    assert totals == {"accepted": 5, "replay": 1, "leased.accepted": 4}


def test_emitted_format_passes_sampling_rules_and_drain_logging_boundary(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 11 (sampling rules and drain boundary / S4): actual emitted lines
    written through the real _Out duplicate descriptor (without replacing emit)
    match zero Cloud Logging exclusions in infra/logging_sampling.tf, bypass
    the settle-drain WorkerLogFilter, and emit no application log records."""
    import io

    from tests import test_logging_sampling as sampling
    from trusted_router.services import settle_drain_observability as output

    # Produce real lines across all three tallies, including a more=1 settle line.
    for sig in _longest_older_signatures(30):
        shape_counts.SETTLES.add(sig)
    shape_counts.HEARTBEATS.add("leased.accepted")
    shape_counts.LEASED.add("settle wire=async-v1 age=live seq=0")

    reader, writer = os.pipe()
    out = shape_counts._Out(fd=writer)
    out.open()
    monkeypatch.setattr(shape_counts, "OUT", out)

    handler_stream = io.StringIO()
    console_handler = logging.StreamHandler(handler_stream)
    app_logger = logging.getLogger("trusted_router")
    app_logger.addHandler(console_handler)
    cleanup = output.install_logging()
    try:
        with caplog.at_level(logging.DEBUG):
            shape_counts.FLUSHER.flush()
    finally:
        cleanup()
        app_logger.removeHandler(console_handler)
        out.close()
        os.close(writer)
    raw = _read_all_timeout(reader).decode("ascii")
    os.close(reader)

    assert caplog.records == []
    assert handler_stream.getvalue() == ""
    emitted_lines = raw.splitlines(keepends=True)
    assert len(emitted_lines) == 3
    assert any("metric=settle_shapes more=1 " in text for text in emitted_lines)
    assert any("metric=heartbeat_verdicts more=0 " in text for text in emitted_lines)
    assert any("metric=leased_wire more=0 " in text for text in emitted_lines)
    assert all("logger=" not in text for text in emitted_lines)

    # Every emitted line is strictly parseable and matches NO exclusion rule.
    for text in emitted_lines:
        assert _strict_parse_line(text) is not None, text
        entry = sampling.run_line(text.rstrip("\n"))
        for name in sampling.EXCLUSIONS:
            rule = sampling._filter(name)
            assert not sampling.matches_either_way(rule, entry), (name, text)


def _longest_older_signatures(count: int) -> list[str]:
    longest_route = max(shape_counts.ROUTES, key=len)
    assert longest_route == "chat.completions.web_search.planner"
    values = (None, 0, 1, 2, 1_000, 100_000)
    names: list[str] = []
    for a in values:
        for b in values:
            for c in values:
                for d in values:
                    if len(names) == count:
                        return names
                    body = GatewaySettleRequest.model_validate({
                        "authorization_id": "gwa-1",
                        "route_type": longest_route,
                        "selected_endpoint": "other/ep@vendor",
                        "actual_input_tokens": a,
                        "actual_output_tokens": b,
                        "input_tokens": c,
                        "output_tokens": d,
                        "extra_unknown": 1,
                    })
                    names.append(shape_counts.older_settle_signature(body, _row(settled=True), success=False))
    return names


def _longest_async_v1_signatures(count: int) -> list[str]:
    raw_req = (0, 1, 2, 1_000, 100_000)
    raw_opt: tuple[int | None, ...] = (None, 0, 1, 2, 1_000, 100_000)
    names: list[str] = []
    base = json.loads(json.dumps(async_harness.WIRE))
    base["terminal"]["route_type"] = "chat.completions"
    base["terminal"]["streamed"] = True
    base["observed"] = {"route_type": "chat.completions", "streamed": True}
    for inp in raw_req:
        for out in raw_req:
            for cr in raw_opt:
                for cc in raw_opt:
                    if len(names) == count:
                        return names
                    wire = json.loads(json.dumps(base))
                    raw_usage: dict[str, int] = {"input_tokens": inp, "output_tokens": out}
                    if cr is not None:
                        raw_usage["cache_read_tokens"] = cr
                    if cc is not None:
                        raw_usage["cache_creation_tokens"] = cc
                    wire["raw_usage"] = raw_usage
                    parsed = handler.parse(json.dumps(wire).encode())
                    names.append(shape_counts.async_settle_signature(parsed, kind="settle", synchronous=False))
    return names


@pytest.mark.parametrize(
    ("wire_kind", "expected_len"),
    [("older", 143), ("async-v1", 145)],
)
def test_the_longest_older_and_async_v1_signatures_drain_under_line_bytes(
    wire_kind: str, expected_len: int,
) -> None:
    """Both the longest older-wire (143 chars) and longest async-v1 (145 chars)
    signatures pass validation, stay under LINE_BYTES, and drain completely
    across independent lines."""
    total = shape_counts.MAX_NAMES + 1
    names = _longest_older_signatures(total) if wire_kind == "older" else _longest_async_v1_signatures(total)
    assert len(set(names)) == total
    assert all(len(name) == expected_len for name in names)
    assert shape_counts.SETTLES.names is not None
    allowed = shape_counts.SETTLES.names()
    assert all(allowed(name) is True for name in names)

    remaining = {name: index + 1 for index, name in enumerate(names)}
    combined: dict[str, int] = {}
    emitted_lines: list[str] = []
    while remaining:
        packed = shape_counts.line("settle_shapes", remaining, allowed)
        assert packed is not None
        text, taken = packed
        assert len(text.encode("ascii")) < shape_counts.LINE_BYTES < 4_096
        match = re.fullmatch(
            rf"INFO {re.escape(LOGGER)} metric=settle_shapes more=([01]) counts=(\{{.*\}})\n",
            text,
        )
        assert match is not None, text
        more = int(match.group(1))
        part = json.loads(match.group(2))
        assert shape_counts.INVALID not in part
        assert not combined.keys() & part.keys()
        combined.update(part)
        for key in taken:
            del remaining[key]
        assert more == (1 if remaining else 0)
        emitted_lines.append(text)
    assert len(emitted_lines) >= 20
    assert combined == {name: index + 1 for index, name in enumerate(names)}


def test_a_tallys_pattern_is_made_once_and_only_when_a_line_is_written(logs: list[str]) -> None:
    made: list[int] = []

    def names() -> Any:
        made.append(1)
        pattern = re.compile("a")
        return lambda name: pattern.fullmatch(name) is not None

    counts = MinuteCounts("things", names=shape_counts._once(names))
    counts.flush()
    assert made == []  # nothing counted, nothing made
    counts.add("a")
    counts.add("b")
    assert made == []  # a count makes none
    counts.flush()
    counts.add("a")
    counts.flush()
    assert made == [1]
    assert _lines(logs, "things") == [{"a": 1, "invalid": 1}, {"a": 1}]


# -- a field's class ---------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [(-5, "0"), (0, "0"), (1, "1"), (2, "s"), (999, "s"), (1_000, "m"), (99_999, "m"), (100_000, "l"), (2**63, "l")],
)
def test_a_numbers_size_class(value: int, expected: str) -> None:
    assert shape_counts.size(value) == expected


@pytest.mark.parametrize(
    ("sent", "value", "expected"),
    [
        (False, 7, "-"), (True, None, "n"), (True, True, "t"), (True, False, "f"), (True, 0, "0"),
        (True, 1, "1"), (True, 500, "s"), (True, 1.5, "p"), (True, "gwa-1", "p"), (True, ["a"], "p"),
        (True, {"a": 1}, "p"),
    ],
)
def test_a_fields_class(sent: bool, value: Any, expected: str) -> None:
    assert shape_counts.field_class(sent, value) == expected


def test_a_models_fields_are_read_in_its_order_by_what_was_sent() -> None:
    body = GatewaySettleRequest.model_validate(
        {"authorization_id": "gwa-1", "actual_input_tokens": 0, "output_tokens": None, "streamed": True}
    )
    fields = shape_counts.fields_of(body, skip=shape_counts.OLDER_SKIPPED)
    names = [name for name in GatewaySettleRequest.model_fields if name not in shape_counts.OLDER_SKIPPED]
    assert len(fields) == len(names) == 40
    by_name = dict(zip(names, fields, strict=True))
    assert by_name["actual_input_tokens"] == "0"
    assert by_name["output_tokens"] == "n"  # sent as null
    assert by_name["input_tokens"] == "-"  # not sent, though it reads None too
    assert by_name["streamed"] == "t"
    assert set(fields) == {"0", "n", "-", "t"}


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ("chat.completions", "chat.completions"), ("responses.web_search.planner", "responses.web_search.planner"),
        ("tools.fetch", "tools.fetch"), (None, "none"), ("", "other"), ("x9", "other"),
        ("batch", "batch"), ("batch.native.chat.completions", "batch.native.chat.completions"),
        ("batch.native.embeddings", "batch.native.embeddings"), ("responses.input_tokens", "responses.input_tokens"),
        # A name composed under a family reads as its family, alone or whatever follows.
        ("fusion.final", "fusion"), ("fusion.team_blue", "fusion"), ("subagent.research", "subagent"),
        ("advisor.review.rescue", "advisor"), ("fusion", "fusion"), ("advisor", "advisor"), ("combo", "combo"),
        ("combo.panel", "combo"), ("fusionx.final", "other"), ("fusion_final", "other"),
        # A route that names whose it is reads as a fixed word.
        ("responses.polyphemus.select", "select"),
        ("partner.parasail.liberty-2.0.top_level", "partner.top_level"),
        ("partner.parasail.liberty-2.0.internal.advisor.worker", "partner.internal"),
        ("partner.someone-else.v9.top_level", "partner.top_level"), ("partner.someone.else", "partner"),
        ("partnership.top_level", "other"),
        # Well spelled, and not a name anything sends: the field is free
        # text on the older wire, and none of it is written.
        ("private.team_name", "other"), ("batch.native.images", "other"), ("images_generations", "other"),
        ("ws_123", "other"), ("Chat.Completions", "other"), ("a.b.c.d.e.f", "other"), ("a" * 33, "other"),
        ("chat completions", "other"), (7, "other"), (["chat.completions"], "other"),
        ("responses.polyphemus.select.x", "other"), ("deploy-smoke", "other"),
    ],
)
def test_a_route_type_is_one_of_the_listed_words_or_other(route: Any, expected: str) -> None:
    assert shape_counts._route(route) == expected
    assert re.fullmatch(ROUTE_WORD, shape_counts._route(route))


def test_the_route_names_are_the_ones_listed_here() -> None:
    assert {*shape_counts.ROUTES, *shape_counts.ROUTE_FAMILIES, *shape_counts.ROUTE_WORDS} == set(ROUTE_WORDS)
    # The control plane's own names for the routes it prices apart are among them.
    from trusted_router import (
        billing_snapshot,
        design_billing,
        partner_billing,
        polyphemus,
        web_fetch,
    )
    from trusted_router.authorize_candidates import ADDITIONAL_COST_ROUTE_TYPES

    assert {*ADDITIONAL_COST_ROUTE_TYPES, design_billing.ROUTE, web_fetch.FETCH_ROUTE_TYPE} <= shape_counts.ROUTES
    # The words for whose a route is are those modules' own.
    assert shape_counts.SELECT_ROUTE == polyphemus.SELECT_ROUTE_TYPE
    assert partner_billing.PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE.startswith(shape_counts.PARTNER_PREFIX)
    assert partner_billing.PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE.endswith(".top_level")
    assert partner_billing.PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX.startswith(shape_counts.PARTNER_PREFIX)
    assert partner_billing.PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX.endswith(".internal.")
    # And async-v1's are its schema's.
    import typing

    route = typing.get_type_hints(billing_snapshot.TerminalEnvelope)["route_type"]
    assert set(typing.get_args(route)) == set(shape_counts.ASYNC_ROUTES) <= shape_counts.ROUTES


# -- the older wire's signature ----------------------------------------------


def _older(**fields: Any) -> GatewaySettleRequest:
    return GatewaySettleRequest.model_validate({"authorization_id": "gwa-9f31c2", **fields})


def _row(*, endpoint: str = "anthropic/claude-haiku-4.5@anthropic", settled: bool = False) -> SimpleNamespace:
    return SimpleNamespace(endpoint_id=endpoint, settled=settled)


def test_the_older_wires_signature_is_pinned() -> None:
    body = _older(
        actual_input_tokens=90, actual_output_tokens=40, request_id="req-771", finish_reason="stop",
        status="success", streamed=False, elapsed_seconds=1.0, selected_model="anthropic/claude-haiku-4.5",
        selected_endpoint="anthropic/claude-haiku-4.5@anthropic", error_status=None, error_type=None,
        route_type="chat.completions",
    )
    signature = shape_counts.older_settle_signature(body, _row(), success=True)
    assert signature == (
        "wire=older kind=settle again=0 endpoint=first route=chat.completions "
        "fields=ss--------pppf-p-nn--p-p-------p-------- extra=0"
    )
    assert OLDER.fullmatch(signature)


@pytest.mark.parametrize(
    ("fields", "row", "success", "expected"),
    [
        ({}, {}, False, "kind=refund again=0 endpoint=none route=none"),
        ({"endpoint": "anthropic/claude-haiku-4.5@anthropic"}, {}, True, "kind=settle again=0 endpoint=first route=none"),
        ({"selected_endpoint": "openai/other@openai"}, {}, True, "kind=settle again=0 endpoint=other route=none"),
        # selected_endpoint is read before endpoint, as the settle reads them.
        (
            {"selected_endpoint": "openai/other@openai", "endpoint": "anthropic/claude-haiku-4.5@anthropic"},
            {}, True, "kind=settle again=0 endpoint=other route=none",
        ),
        ({}, {"settled": True}, True, "kind=settle again=1 endpoint=none route=none"),
        ({"route_type": "ws_123"}, {}, True, "kind=settle again=0 endpoint=none route=other"),
        ({"route_type": "private.team_name"}, {}, True, "kind=settle again=0 endpoint=none route=other"),
        ({"route_type": "fusion.final"}, {}, True, "kind=settle again=0 endpoint=none route=fusion"),
    ],
)
def test_the_older_wires_fixed_words(fields: dict[str, Any], row: dict[str, Any], success: bool, expected: str) -> None:
    signature = shape_counts.older_settle_signature(_older(**fields), _row(**row), success=success)
    assert signature.startswith("wire=older " + expected + " fields="), signature
    assert OLDER.fullmatch(signature)


def test_a_field_the_older_wire_does_not_name_is_counted_as_extra_and_never_named() -> None:
    plain = shape_counts.older_settle_signature(_older(), _row(), success=True)
    extra = shape_counts.older_settle_signature(_older(settlement_ticket="eyJ0aWNrZXQ"), _row(), success=True)
    assert plain.endswith(" extra=0") and extra.endswith(" extra=1")
    assert plain[: -len("0")] == extra[: -len("1")]  # nothing else changed


def test_who_a_settle_is_for_is_no_part_of_its_signature() -> None:
    one = _older(cache_affinity_key="ab" * 32, cache_affinity_explicit=True, actual_input_tokens=5)
    other = GatewaySettleRequest.model_validate({"authorization_id": "gwa-another", "actual_input_tokens": 7})
    assert shape_counts.older_settle_signature(one, _row(), success=True) == shape_counts.older_settle_signature(
        other, _row(), success=True,
    )


# What a request says of itself, none of which a signature may carry.
SECRETS = {
    "authorization_id": "gwa-4d2e9a17", "request_id": "req-88213", "selected_model": "vendorx/model-77",
    "selected_endpoint": "vendorx/model-77@vendorx", "user": "user-31337", "session_id": "sess-90210",
    "http_referer": "https://customer.example/app", "gateway_request_id": "gwr-55aa", "service_tier": "priority",
    "finish_reason": "stop", "error_type": "provider_error", "trace": {"trace_id": "trace-abc123"},
    "metadata": {"tenant": "acme-corp"}, "tags": {"team": "blue-team"}, "app": "AcmeChat",
    "client": {"name": "acme-sdk"}, "app_categories": ["finance"], "video_resolution": "1080p",
}
NUMBERS = {
    "actual_input_tokens": 48_213, "actual_output_tokens": 7_719, "cache_read_input_tokens": 31_337,
    "reasoning_tokens": 6_021, "error_status": 529, "additional_cost_microdollars": 884_422,
}


def _leaks(signature: str, said: dict[str, Any]) -> list[str]:
    found = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, inner in value.items():
                walk(key)
                walk(inner)
        elif isinstance(value, list):
            for inner in value:
                walk(inner)
        elif isinstance(value, bool) or value is None:
            return
        elif str(value) in signature:
            found.append(str(value))

    walk(said)
    return found


def test_an_older_settles_signature_carries_nothing_the_request_said() -> None:
    body = GatewaySettleRequest.model_validate({**SECRETS, **NUMBERS, "route_type": "chat.completions"})
    signature = shape_counts.older_settle_signature(body, _row(endpoint="vendorx/model-77@vendorx"), success=True)
    assert OLDER.fullmatch(signature), signature
    assert _leaks(signature, {**SECRETS, **NUMBERS}) == []
    # The numbers are there as classes only.
    assert "mm" in signature and not re.search(r"\d{2}", signature)


# -- async-v1's signature ----------------------------------------------------


def _async(*, observed: dict[str, Any] | None = None, **terminal: Any) -> Any:
    wire = json.loads(json.dumps(async_harness.WIRE))
    wire["terminal"].update(terminal)
    if observed is not None:
        wire["observed"].update(observed)
    return handler.parse(json.dumps(wire).encode())


def test_async_v1s_signature_is_pinned() -> None:
    signature = shape_counts.async_settle_signature(_async(), kind="settle", synchronous=False)
    assert signature == (
        "wire=async-v1 kind=settle mode=async candidates=1 route=chat.completions stream=f "
        "raw=11000 usage=111000 charge=s observed=----------------------"
    )
    assert ASYNC.fullmatch(signature)


def test_async_v1s_fixed_words() -> None:
    refund = shape_counts.async_settle_signature(_async(charge_micro=0), kind="refund", synchronous=True)
    assert refund.startswith("wire=async-v1 kind=refund mode=sync candidates=1 ") and " charge=0 " in refund
    other = shape_counts.async_settle_signature(
        _async(streamed=True, route_type="responses"), kind="settle", synchronous=False,
    )
    assert other.startswith("wire=async-v1 kind=settle mode=async candidates=1 route=responses stream=t ")
    assert ASYNC.fullmatch(refund) and ASYNC.fullmatch(other)


def test_async_v1_says_how_many_candidates_its_snapshot_has_not_which_was_first() -> None:
    wire = json.loads(json.dumps(async_harness.WIRE))
    second = dict(wire["billing_snapshot"]["candidates"][0], endpoint_id="openai/billing-v1@openai/second")
    wire["billing_snapshot"]["candidates"].append(second)
    several = handler.parse(json.dumps(wire).encode())
    assert len(several.snapshot.candidates) == 2
    signature = shape_counts.async_settle_signature(several, kind="settle", synchronous=False)
    assert " candidates=s " in signature and "endpoint=" not in signature and ASYNC.fullmatch(signature)


def test_async_v1s_signature_carries_nothing_the_request_said() -> None:
    wire = async_harness.WIRE
    signature = shape_counts.async_settle_signature(_async(), kind="settle", synchronous=False)
    said = {
        # The route type and the kind are the signature's own fixed words.
        "terminal": {
            name: value for name, value in wire["terminal"].items()
            if name not in ("route_type", "terminal_kind", "usage")
        },
        "ticket": wire["settlement_ticket"],
        "snapshot": wire["billing_snapshot"]["candidates"],
    }
    # A one-digit count is its own class character; nothing longer may show.
    leaks = [leak for leak in _leaks(signature, said) if len(leak) > 1]
    assert leaks == [], leaks


def test_what_a_settle_says_of_its_request_changes_no_signature() -> None:
    wire = json.loads(json.dumps(async_harness.WIRE))
    wire["activity"] = {
        "v": 1, "app": "Zebra App", "finish_reason": "zebra", "elapsed_ms": 7_431, "first_token_ms": 743,
        "user": "zebra", "session_id": "zebra", "http_referer": "https://zebra.example/", "app_categories": ["zebra"],
        "gateway_request_id": "rlog_" + "7431" * 8, "client": {"sdk": "openai-python", "attempt": 2, "stream": True},
    }
    told = handler.parse(json.dumps(wire).encode())
    assert told.activity is not None
    for kind, synchronous in (("settle", False), ("settle", True), ("refund", False)):
        assert shape_counts.async_settle_signature(told, kind=kind, synchronous=synchronous) == (
            shape_counts.async_settle_signature(_async(), kind=kind, synchronous=synchronous))


# -- counting never fails its caller -----------------------------------------


class _Raises:
    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(name)


@pytest.mark.parametrize(
    "bad", [None, object(), _Raises(), "a string", 7], ids=["none", "object", "raises", "string", "number"],
)
def test_a_settle_that_cannot_be_read_is_not_counted_and_raises_nothing(bad: Any) -> None:
    shape_counts.older_settle(bad, bad, success=True)
    shape_counts.async_settle(bad, kind="settle", synchronous=False)
    assert shape_counts.SETTLES.pending() == {}


def test_a_tally_that_fails_fails_no_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_name: str) -> None:
        raise RuntimeError("the tally is broken")

    monkeypatch.setattr(shape_counts.SETTLES, "add", broken)
    monkeypatch.setattr(shape_counts.HEARTBEATS, "add", broken)
    shape_counts.older_settle(_older(), _row(), success=True)
    shape_counts.async_settle(_async(), kind="settle", synchronous=False)
    shape_counts.heartbeat_accepted(leased=True, replay=False)
    shape_counts.heartbeat_refused("stale_seq", by="owner")
    shape_counts.heartbeat_owner_unavailable()
    shape_counts.heartbeat_not_taken("disabled")


def test_a_tally_failure_in_flush_is_swallowed_without_blocking_next_tally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[str] = []

    def flaky_emit(text: str) -> int:
        if "metric=settle_shapes " in text:
            raise OSError("closed")
        written.append(text)
        return len(text)

    shape_counts.SETTLES.add("other")
    shape_counts.LEASED.add("other")
    monkeypatch.setattr(shape_counts, "emit", flaky_emit)
    shape_counts.FLUSHER.flush()
    assert shape_counts.SETTLES.pending() == {"other": 1}
    assert shape_counts.LEASED.pending() == {}  # one tally's failure did not stop the next
    assert _lines(written, "leased_wire") == [{"other": 1}]


# -- a heartbeat's verdict ---------------------------------------------------


def test_heartbeat_verdicts_by_name() -> None:
    shape_counts.heartbeat_accepted(leased=False, replay=False)
    shape_counts.heartbeat_accepted(leased=False, replay=True)
    shape_counts.heartbeat_accepted(leased=True, replay=False)
    shape_counts.heartbeat_accepted(leased=True, replay=True)
    shape_counts.heartbeat_owner_unavailable()
    for reason in sorted(shape_counts.HEARTBEAT_REASONS):
        shape_counts.heartbeat_refused(reason, by="python")
    shape_counts.heartbeat_refused("stale_seq", by="owner")
    # Neither a reason nor a refuser outside the lists is named.
    shape_counts.heartbeat_refused("gwa-4d2e9a17 is unknown", by="owner")
    shape_counts.heartbeat_refused("stale_seq", by="ws-123")
    shape_counts.heartbeat_not_taken("disabled")
    shape_counts.heartbeat_not_taken("bad_started_at")
    shape_counts.heartbeat_not_taken("bad_usage")
    shape_counts.heartbeat_not_taken("gwa-4d2e9a17")
    pending = shape_counts.HEARTBEATS.pending()
    assert pending == {
        "accepted": 1, "replay": 1, "leased.accepted": 1, "leased.replay": 1, "leased.owner_unavailable": 1,
        **{f"refused.python.{reason}": 1 for reason in shape_counts.HEARTBEAT_REASONS},
        "refused.owner.stale_seq": 1, "refused.owner.other": 1,
        "refused.python.stale_seq": 2,
        "not_taken.disabled": 1, "not_taken.bad_started_at": 1, "not_taken.bad_usage": 1, "not_taken.other": 1,
    }
    assert all(VERDICT.fullmatch(name) for name in pending)
    assert shape_counts.HEARTBEATS.names is not None
    assert all(shape_counts.HEARTBEATS.names()(name) is True for name in pending)


def test_the_reasons_named_are_the_rows_and_the_routes() -> None:
    from typing import get_args

    from trusted_router.services import fastpath_heartbeat
    from trusted_router.storage_gcp_stage_d import HeartbeatReason

    told = set(get_args(HeartbeatReason)) | set(fastpath_heartbeat.REJECTION_REASONS.values())
    assert told | {"boot_not_accepted"} == shape_counts.HEARTBEAT_REASONS


# -- where a settle is counted -----------------------------------------------


def test_a_settle_on_the_older_wire_is_counted_once_as_it_arrives(door: Any) -> None:  # noqa: F811
    _store, _database, key = pilot._seed()
    authorized = gateway._authorize_gateway_sync(pilot._request(), pilot._body(key.hash), pilot._pilot())["data"]
    body = pilot._settle_body(authorized)

    gateway._settle_gateway_authorization(body, success=True, settings=pilot._pilot())
    (first,) = shape_counts.SETTLES.pending().items()
    signature, count = first
    assert count == 1 and OLDER.fullmatch(signature), signature
    assert signature.startswith("wire=older kind=settle again=0 endpoint=first route=none ")
    assert _leaks(signature, {"said": [authorized["authorization_id"], pilot.WORKSPACE, key.hash, pilot.MODEL]}) == []

    # Sent again, it is a kind of its own: the row was already settled.
    gateway._settle_gateway_authorization(body, success=True, settings=pilot._pilot())
    assert shape_counts.SETTLES.pending() == {signature: 1, signature.replace("again=0", "again=1"): 1}


def test_a_refund_on_the_older_wire_is_counted_as_one(door: Any) -> None:  # noqa: F811
    _store, _database, key = pilot._seed()
    authorized = gateway._authorize_gateway_sync(pilot._request(), pilot._body(key.hash), pilot._pilot())["data"]
    gateway._settle_gateway_authorization(pilot._settle_body(authorized, success=False), success=False, settings=pilot._pilot())
    (signature,) = shape_counts.SETTLES.pending()
    assert signature.startswith("wire=older kind=refund again=0 endpoint=first ") and OLDER.fullmatch(signature)


def test_a_route_type_the_gateway_does_not_send_is_never_logged(door: Any) -> None:  # noqa: F811
    """The older wire's route type is free text. Whatever it says, the
    signature carries a listed name or `other`."""
    _store, _database, key = pilot._seed()
    authorized = gateway._authorize_gateway_sync(pilot._request(), pilot._body(key.hash), pilot._pilot())["data"]
    body = pilot._settle_body(authorized)
    body = body.model_copy(update={"route_type": "private.team_name"})
    body.model_fields_set.add("route_type")
    gateway._settle_gateway_authorization(body, success=True, settings=pilot._pilot())
    (signature,) = shape_counts.SETTLES.pending()
    assert " route=other " in signature and "private" not in signature and "team" not in signature
    assert OLDER.fullmatch(signature) and shape_counts.SETTLES.names()(signature)


def test_a_settle_refused_at_its_keys_limit_is_counted_once_and_apart(
    door: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """The older wire answers 503 before the settle is tried when its key
    has its limit of settles in flight. That answer is counted as itself,
    with no shape: the retry is the one counted by shape."""
    import asyncio

    _store, _database, key = pilot._seed()
    authorized = gateway._authorize_gateway_sync(pilot._request(), pilot._body(key.hash), pilot._pilot())["data"]
    body = pilot._settle_body(authorized)
    admission = type(gateway._SETTLE_ADMISSION)
    with monkeypatch.context() as limited:
        limited.setattr(admission, "try_acquire", lambda *_args, **_kwargs: False)
        with pytest.raises(HTTPException) as raised:
            asyncio.run(gateway.settle_gateway(pilot._request(), body, pilot._pilot()))
        assert raised.value.status_code == 503
        assert shape_counts.SETTLES.pending() == {shape_counts.OLDER_NOT_ADMITTED: 1}
        # And a count that fails does not change the answer.
        limited.setattr(shape_counts.SETTLES, "add", lambda _name: (_ for _ in ()).throw(RuntimeError("full")))
        with pytest.raises(HTTPException) as raised:
            asyncio.run(gateway.settle_gateway(pilot._request(), body, pilot._pilot()))
        assert raised.value.status_code == 503
    asyncio.run(gateway.settle_gateway(pilot._request(), body, pilot._pilot()))
    pending = shape_counts.SETTLES.pending()
    assert pending.pop(shape_counts.OLDER_NOT_ADMITTED) == 1
    ((signature, count),) = pending.items()
    assert count == 1 and OLDER.fullmatch(signature) and " again=0 " in signature
    assert shape_counts.SETTLES.names()(shape_counts.OLDER_NOT_ADMITTED)


def test_a_settle_for_no_authorization_is_not_counted(door: Any) -> None:  # noqa: F811
    pilot._seed()
    body = GatewaySettleRequest.model_validate({"authorization_id": "gwa-missing", "actual_input_tokens": 1})
    with pytest.raises(HTTPException):
        gateway._settle_gateway_authorization(body, success=True, settings=pilot._pilot())
    assert shape_counts.SETTLES.pending() == {}


def test_a_count_that_fails_does_not_fail_the_settle(door: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    def broken(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("no signature")

    monkeypatch.setattr(shape_counts, "older_settle_signature", broken)
    store, _database, key = pilot._seed()
    authorized = gateway._authorize_gateway_sync(pilot._request(), pilot._body(key.hash), pilot._pilot())["data"]
    data = gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=pilot._pilot())["data"]
    assert data["settled"] is True and shape_counts.SETTLES.pending() == {}


def test_a_terminal_on_async_v1_is_counted_once_its_ticket_has_verified(env: Any) -> None:  # noqa: F811
    body, auth, key = async_harness.prepare(env)
    assert async_harness.call(env, body).status_code == 202
    (first,) = shape_counts.SETTLES.pending().items()
    signature, count = first
    assert count == 1 and ASYNC.fullmatch(signature), signature
    assert signature.startswith("wire=async-v1 kind=settle mode=async candidates=1 route=chat.completions ")
    assert _leaks(signature, {"said": [auth.id, auth.workspace_id, key.hash, body["settlement_ticket"]]}) == []

    # The gateway's second try, in the header's other mode, is its own kind.
    async_harness.call(env, body, synchronous=True)
    assert shape_counts.SETTLES.pending() == {signature: 1, signature.replace("mode=async", "mode=sync"): 1}


def test_a_terminal_whose_ticket_does_not_verify_is_not_counted(env: Any) -> None:  # noqa: F811
    body, _auth, _key = async_harness.prepare(env)
    body["settlement_ticket"] = body["settlement_ticket"][:-4] + "AAAA"
    with pytest.raises(HTTPException) as raised:
        async_harness.call(env, body)
    assert raised.value.status_code == 401
    assert shape_counts.SETTLES.pending() == {}


# -- where a heartbeat is counted --------------------------------------------


def test_an_accepted_heartbeat_and_its_replay_are_counted_by_whether_the_stream_is_leased(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db, private, boot = beat._store(leased=False)
    beat._use(monkeypatch, None)
    beat._beat(private, boot, beat._raw())
    beat._beat(private, boot, beat._raw())  # the same bytes again
    assert shape_counts.HEARTBEATS.pending() == {"accepted": 1, "replay": 1}

    shape_counts.HEARTBEATS.clear()
    _db, private, boot = beat._store(leased=True)
    beat._use(monkeypatch, beat._client(beat._Door(beat.ACCEPT, beat.ACCEPT)))
    beat._beat(private, boot, beat._raw())
    beat._beat(private, boot, beat._raw())
    assert shape_counts.HEARTBEATS.pending() == {"leased.accepted": 1, "leased.replay": 1}


def test_a_heartbeat_the_row_refuses_is_counted_as_pythons_by_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    _db, private, boot = beat._store(leased=True)
    door = beat._Door(beat.ACCEPT)  # noqa: F811
    beat._use(monkeypatch, beat._client(door))
    beat._beat(private, boot, beat._raw(1, output_tokens=20))
    with pytest.raises(HTTPException):
        beat._beat(private, boot, beat._raw(2, output_tokens=10))
    assert shape_counts.HEARTBEATS.pending() == {"leased.accepted": 1, "refused.python.usage_regression": 1}
    assert len(door.seen) == 1  # the owner was not asked


def test_a_heartbeat_the_owner_refuses_is_counted_as_the_owners(monkeypatch: pytest.MonkeyPatch) -> None:
    _db, private, boot = beat._store(leased=True)
    beat._use(monkeypatch, beat._client(beat._Door({"Status": "stale"})))
    with pytest.raises(HTTPException) as raised:
        beat._beat(private, boot, beat._raw())
    assert raised.value.status_code == 409
    # The row took it; only the owner's refusal is the verdict.
    assert shape_counts.HEARTBEATS.pending() == {"refused.owner.stale_seq": 1}


@pytest.mark.parametrize("answers", [None, ({"Status": "retry"}, {"Status": "retry"})])
def test_a_leased_heartbeat_no_owner_answers_is_counted_as_that(
    monkeypatch: pytest.MonkeyPatch, answers: tuple[dict[str, Any], ...] | None,
) -> None:
    _db, private, boot = beat._store(leased=True)
    beat._use(monkeypatch, None if answers is None else beat._client(beat._Door(*answers)))
    with pytest.raises(HTTPException) as raised:
        beat._beat(private, boot, beat._raw())
    assert raised.value.status_code == 503
    assert shape_counts.HEARTBEATS.pending() == {"leased.owner_unavailable": 1}


def test_a_heartbeat_answered_while_heartbeats_are_off_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from trusted_router.config import Settings
    from trusted_router.schemas import GatewayHeartbeatRequest

    _db, private, boot = beat._store(leased=True)
    beat._use(monkeypatch, beat._client(beat._Door(beat.ACCEPT)))
    raw = beat._raw()
    body = GatewayHeartbeatRequest.model_validate_json(raw)
    off = Settings(environment="test", stage_d_heartbeat_enabled=False)
    with pytest.raises(HTTPException) as raised:
        asyncio.run(gateway.heartbeat_gateway(beat._request(beat._boot_auth_header(private, boot, raw)), body, off))
    assert raised.value.status_code == 503
    assert shape_counts.HEARTBEATS.pending() == {"not_taken.disabled": 1}


def test_a_heartbeat_taken_while_heartbeats_are_on_is_counted_by_its_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    """The route itself, not the function it hands to: on is not counted as off."""
    import asyncio

    from starlette.requests import Request

    from trusted_router.config import Settings
    from trusted_router.schemas import GatewayHeartbeatRequest

    _db, private, boot = beat._store(leased=True)
    beat._use(monkeypatch, beat._client(beat._Door(beat.ACCEPT)))
    raw = beat._raw()
    body = GatewayHeartbeatRequest.model_validate_json(raw)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": raw, "more_body": False}

    request = Request(beat._request(beat._boot_auth_header(private, boot, raw)).scope, receive)
    on = Settings(environment="test")
    assert on.stage_d_heartbeat_enabled
    asyncio.run(gateway.heartbeat_gateway(request, body, on))
    assert shape_counts.HEARTBEATS.pending() == {"leased.accepted": 1}


def test_a_heartbeat_whose_start_is_no_time_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    _db, private, boot = beat._store(leased=True)
    beat._use(monkeypatch, beat._client(beat._Door(beat.ACCEPT)))
    body = json.loads(beat._raw())
    body["started_at_ms"] = 10**30
    with pytest.raises(HTTPException) as raised:
        beat._beat(private, boot, json.dumps(body, separators=(",", ":")).encode())
    assert raised.value.status_code == 400
    assert shape_counts.HEARTBEATS.pending() == {"not_taken.bad_started_at": 1}


def test_a_count_that_fails_does_not_fail_the_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_name: str) -> None:
        raise RuntimeError("the tally is broken")

    monkeypatch.setattr(shape_counts.HEARTBEATS, "add", broken)
    _db, private, boot = beat._store(leased=True)
    beat._use(monkeypatch, beat._client(beat._Door(beat.ACCEPT)))
    assert beat._beat(private, boot, beat._raw())["accepted"] is True
    with pytest.raises(HTTPException) as raised:
        beat._beat(private, boot, beat._raw(1, output_tokens=99))  # the same sequence, other bytes
    assert raised.value.status_code == 409


def test_the_routes_minute_lines_read_as_the_runbook_says(
    door: Any, logs: list[str],  # noqa: F811
) -> None:
    _store, _database, key = pilot._seed()
    authorized = gateway._authorize_gateway_sync(pilot._request(), pilot._body(key.hash), pilot._pilot())["data"]
    gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=pilot._pilot())
    shape_counts.heartbeat_accepted(leased=True, replay=False)
    shape_counts.SETTLES.flush()
    shape_counts.HEARTBEATS.flush()
    (settles,) = _lines(logs, "settle_shapes")
    (beats,) = _lines(logs, "heartbeat_verdicts")
    assert all(OLDER.fullmatch(signature) for signature in settles) and sum(settles.values()) == 1
    assert beats == {"leased.accepted": 1}


# -- a line's names, checked ---------------------------------------------------


def test_every_name_the_functions_make_is_one_its_tally_can_hold() -> None:
    assert shape_counts.SETTLES.names is not None
    settles = shape_counts.SETTLES.names()
    for name in (
        shape_counts.older_settle_signature(_older(), _row(), success=True),
        shape_counts.older_settle_signature(
            GatewaySettleRequest.model_validate({**SECRETS, **NUMBERS, "route_type": "fusion.final"}),
            _row(settled=True), success=False,
        ),
        shape_counts.async_settle_signature(_async(), kind="settle", synchronous=False),
        shape_counts.async_settle_signature(
            _async(terminal_kind="refund", charge_micro=0, streamed=True, observed={"streamed": True}),
            kind="refund", synchronous=True,
        ),
        shape_counts.OLDER_NOT_ADMITTED, "other",
    ):
        assert settles(name) is True, name
    # A name of one tally is not another's, and nothing a request chose is any tally's.
    for name in ("leased.accepted", "authorize async=ticket", "gwa-4d2e9a17", "settle wire=older age=live seq=7",
                 "invalid", ""):
        assert settles(name) is False, name
    for counts in shape_counts.ALL:
        assert counts.names is not None and counts.names()("invalid") is False
        assert counts.names() is counts.names()  # made once


def test_a_settles_pattern_is_its_schemas_fields_one_class_each() -> None:
    """What the validator allows is what the schema can send, field by field:
    as wide as the schema, and no class a field's type or bounds cannot give."""
    assert shape_counts.SETTLES.names is not None
    settles = shape_counts.SETTLES.names()
    good = shape_counts.older_settle_signature(_older(), _row(), success=True)
    fields = re.search(r"fields=(\S+)", good).group(1)  # type: ignore[union-attr]
    assert len(fields) == 40 and settles(good) is True
    for wrong in (fields[:-1], fields + "-", "sms", "p" * 40, "t" + fields[1:]):
        assert settles(good.replace(fields, wrong)) is False, wrong
    asynchronous = shape_counts.async_settle_signature(_async(), kind="settle", synchronous=False)
    assert settles(asynchronous) is True
    for part, wrong in (
        (r"raw=(\S+)", "p"), (r"raw=(\S+)", "p" * 5), (r"usage=(\S+)", "t"), (r"usage=(\S+)", "-" * 6),
        (r"observed=(\S+)", "p"), (r"observed=(\S+)", "l" * 22), (r"route=(\S+)", "videos"),
        (r"route=(\S+)", "fusion"), (r"route=(\S+)", "none"), (r"charge=(\S+)", "p"),
    ):
        found = re.search(part, asynchronous)
        assert found is not None
        changed = asynchronous[:found.start(1)] + wrong + asynchronous[found.end(1):]
        assert settles(changed) is False, changed
    # The widths are the schemas' own.
    from trusted_router import billing_snapshot as billing

    assert len(re.findall(r"\[", shape_counts.fields_pattern(billing.RawUsage))) == len(billing.RawUsage.model_fields) == 5
    assert len(re.findall(r"\[", shape_counts.fields_pattern(billing.NormalizedUsage))) == 6
    assert len(re.findall(r"\[", shape_counts.fields_pattern(billing.Eligibility))) == 22
    assert len(re.findall(r"\[", shape_counts.fields_pattern(
        GatewaySettleRequest, skip=shape_counts.OLDER_SKIPPED))) == 40


def test_bounded_int_fields_derive_allowed_classes_from_schema_bounds() -> None:
    from typing import Annotated

    from pydantic import BaseModel, Field

    class Bounded(BaseModel):
        http_code: int | None = Field(default=None, ge=100, le=599)
        short_clip: int | None = Field(default=None, ge=0, le=60)
        medium_only: int = Field(ge=1_000, le=5_000)
        open_bounds: int = Field(gt=0, lt=1_000)
        negative_only: int = Field(ge=-10, le=-1)
        annotated_union: Annotated[int, Field(ge=100, le=599)] | None = None

    assert shape_counts.fields_pattern(Bounded) == "[-ns][-n01s][m][1s][0][-ns]"
    assert shape_counts._field_classes(GatewaySettleRequest.model_fields["error_status"]) == "[-ns]"
    assert shape_counts._field_classes(GatewaySettleRequest.model_fields["video_duration_seconds"]) == "[-n01s]"


def test_size_class_boundaries_and_bounds_through_fields_pattern() -> None:
    """Pin every size-class boundary (0, 1, 2, 999, 1_000, 99_999, 100_000),
    strict-then-loose repeated bounds, lt=N-1 arithmetic, and contradictory
    bounds inside one size class, through the public fields_pattern()."""
    from typing import Annotated

    from pydantic import BaseModel, Field

    class Edges(BaseModel):
        at_neg: int = Field(ge=-1, le=-1)
        at_0: int = Field(ge=0, le=0)
        at_1: int = Field(ge=1, le=1)
        at_2: int = Field(ge=2, le=2)
        at_999: int = Field(ge=999, le=999)
        at_1000: int = Field(ge=1_000, le=1_000)
        at_99999: int = Field(ge=99_999, le=99_999)
        at_100000: int = Field(ge=100_000, le=100_000)
        lt_two: int = Field(ge=1, lt=2)
        lt_1001: int = Field(ge=0, lt=1_001)
        gt_1_lt_1000: int = Field(gt=1, lt=1_000)
        strict_then_loose_ge: Annotated[int, Field(ge=1_000), Field(ge=0)]
        strict_then_loose_gt: Annotated[int, Field(gt=999), Field(gt=0)]
        strict_then_loose_le: Annotated[int, Field(le=1), Field(le=100_000)]
        strict_then_loose_lt: Annotated[int, Field(lt=2), Field(lt=100_000)]
        impossible_in_class: int = Field(ge=50, le=10)

    expected = "[0][0][1][s][s][m][m][l][1][01sm][s][ml][ml][01][01][]"
    assert shape_counts.fields_pattern(Edges) == expected


def test_uint_range_boundaries_through_settle_names() -> None:
    """Pin every size-class boundary (0, 1, 2, 999, 1_000, 99_999, 100_000)
    in settle_names()'s NormalizedUsage interval check."""
    from trusted_router import billing_snapshot as billing

    settles = shape_counts.settle_names()
    obs = "-" * len(billing.Eligibility.model_fields)

    def sig(usage: str) -> str:
        return (
            "wire=async-v1 kind=settle mode=async candidates=1 route=chat.completions stream=f "
            f"raw=11000 usage={usage} charge=s observed={obs}"
        )

    # NormalizedUsage order: uncached, total, output, cache_read, cache_creation, reasoning.
    allowed_edges = [
        "000000",  # 0 + 0 + 0 = 0
        "110000",  # 1 + 0 + 0 = 1
        "1s0100",  # 1 + 1 + 0 = 2 (pins s.lo <= 2)
        "sm0100",  # 999 + 1 + 0 = 1_000 (pins s.hi >= 999 and m.lo <= 1_000)
        "ml0100",  # 99_999 + 1 + 0 = 100_000 (pins m.hi >= 99_999 and l.lo <= 100_000)
        "ss0000",  # [2, 999] = [2, 999]
        "mm0000",  # [1_000, 99_999] = [1_000, 99_999]
        "ll0000",  # [100_000, MAX_INT] = [100_000, MAX_INT]
    ]
    for usage in allowed_edges:
        assert settles(sig(usage)) is True, usage

    refused_edges = [
        "100000",  # 1 > 0
        "010000",  # 0 < 1
        "1s0000",  # 1 < 2 (pins s.lo >= 2)
        "s10000",  # 2 > 1 (pins s.lo >= 2 and 1.hi <= 1)
        "sm0000",  # 999 < 1_000 (pins s.hi <= 999 and m.lo >= 1_000)
        "ms0000",  # 1_000 > 999 (pins m.lo >= 1_000 and s.hi <= 999)
        "ml0000",  # 99_999 < 100_000 (pins m.hi <= 99_999 and l.lo >= 100_000)
        "lm0000",  # 100_000 > 99_999 (pins l.lo >= 100_000 and m.hi <= 99_999)
    ]
    for usage in refused_edges:
        assert settles(sig(usage)) is False, usage


def test_settle_names_derives_observed_stream_default_from_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """settle_names reads Eligibility.streamed's default from the schema."""
    from trusted_router import billing_snapshot as billing

    obs = "-" * len(billing.Eligibility.model_fields)
    monkeypatch.setattr(billing.Eligibility.model_fields["streamed"], "default", True)
    settles = shape_counts.settle_names()
    stream_t = (
        "wire=async-v1 kind=settle mode=async candidates=1 route=chat.completions stream=t "
        f"raw=11000 usage=111000 charge=s observed={obs}"
    )
    stream_f = stream_t.replace("stream=t", "stream=f")
    assert settles(stream_t) is True
    assert settles(stream_f) is False


def test_once_builds_once_under_contention_and_skips_lock_on_fast_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_once invokes make() once when threads race and avoids locking once built."""
    real_lock = threading.Lock
    acquires = 0
    waiting_second = threading.Event()
    in_make = threading.Event()
    release_make = threading.Event()
    calls = 0

    class _TrackedLock:
        def __init__(self) -> None:
            self._inner = real_lock()

        def __enter__(self) -> None:
            nonlocal acquires
            if not self._inner.acquire(blocking=False):
                waiting_second.set()
                self._inner.acquire()
            acquires += 1

        def __exit__(self, *args: Any) -> None:
            self._inner.release()

    def make() -> Any:
        nonlocal calls
        calls += 1
        in_make.set()
        assert release_make.wait(HOLD)
        return lambda name: name == "ok"

    with monkeypatch.context() as scoped:
        scoped.setattr(shape_counts.threading, "Lock", _TrackedLock)
        once = shape_counts._once(make)
    results: list[Any] = []
    first = threading.Thread(target=lambda: results.append(once()))
    second = threading.Thread(target=lambda: results.append(once()))
    first.start()
    try:
        assert in_make.wait(HANG)
        second.start()
        assert waiting_second.wait(HANG)
        release_make.set()
        first.join(HANG)
        second.join(HANG)
        assert not first.is_alive() and not second.is_alive()
    finally:
        release_make.set()
        first.join(HANG)
        second.join(HANG)

    assert calls == 1
    assert len(results) == 2 and results[0] is results[1]
    assert acquires == 2  # both racing threads entered the lock; only one built
    # Fast path after initialization must not acquire the lock again.
    assert once() is results[0]
    assert acquires == 2


def test_older_settle_endpoint_rules_all_three_rows() -> None:
    """S1: all three rows of (endpoint, selected_endpoint) vs endpoint=none/first/other."""
    assert shape_counts.SETTLES.names is not None
    settles = shape_counts.SETTLES.names()
    older_names = [name for name in GatewaySettleRequest.model_fields if name not in shape_counts.OLDER_SKIPPED]
    ep_idx = older_names.index("endpoint")
    sel_idx = older_names.index("selected_endpoint")

    def sig(endpoint: str, ep_ch: str, sel_ch: str) -> str:
        chars = ["-"] * len(older_names)
        chars[ep_idx] = ep_ch
        chars[sel_idx] = sel_ch
        return f"wire=older kind=settle again=0 endpoint={endpoint} route=none fields={''.join(chars)} extra=0"

    # Row 1: endpoint absent/null, selected_endpoint absent/null -> only endpoint=none.
    for ep_ch in ("-", "n"):
        for sel_ch in ("-", "n"):
            assert settles(sig("none", ep_ch, sel_ch)) is True
            assert settles(sig("first", ep_ch, sel_ch)) is False
            assert settles(sig("other", ep_ch, sel_ch)) is False

    # Row 2: endpoint absent/null, selected_endpoint string -> none (empty string), first, and other all allowed.
    for ep_ch in ("-", "n"):
        assert settles(sig("none", ep_ch, "p")) is True
        assert settles(sig("first", ep_ch, "p")) is True
        assert settles(sig("other", ep_ch, "p")) is True
    # Real producer case: selected_endpoint="" with endpoint absent or null gives endpoint=none.
    for extra_fields in ({"selected_endpoint": ""}, {"selected_endpoint": "", "endpoint": None}):
        produced = shape_counts.older_settle_signature(_older(**extra_fields), _row(), success=True)
        assert " endpoint=none " in produced and settles(produced) is True

    # Row 3: endpoint string, selected_endpoint any -> endpoint=none is impossible; first and other allowed.
    for sel_ch in ("-", "n", "p"):
        assert settles(sig("none", "p", sel_ch)) is False
        assert settles(sig("first", "p", sel_ch)) is True
        assert settles(sig("other", "p", sel_ch)) is True
    # Real producer cases: even empty endpoint="" produces "" (not None), never endpoint=none.
    for extra_fields in ({"endpoint": ""}, {"endpoint": "", "selected_endpoint": None}, {"endpoint": "", "selected_endpoint": ""}):
        produced = shape_counts.older_settle_signature(_older(**extra_fields), _row(endpoint="ep/a"), success=True)
        assert " endpoint=other " in produced and settles(produced) is True
        produced_first = shape_counts.older_settle_signature(_older(**extra_fields), _row(endpoint=""), success=True)
        assert " endpoint=first " in produced_first and settles(produced_first) is True


def test_impossible_settle_signatures_that_match_the_pattern_are_refused() -> None:
    """Every impossible combination from the wire schemas and pre-count checks
    is refused even when the bare character-class pattern would accept it."""
    from trusted_router import billing_snapshot as billing

    assert shape_counts.SETTLES.names is not None
    settles = shape_counts.SETTLES.names()
    older_names = [name for name in GatewaySettleRequest.model_fields if name not in shape_counts.OLDER_SKIPPED]
    error_idx = older_names.index("error_status")
    video_idx = older_names.index("video_duration_seconds")
    route_idx = older_names.index("route_type")
    endpoint_idx = older_names.index("endpoint")
    selected_endpoint_idx = older_names.index("selected_endpoint")

    def older_sig(*, endpoint: str = "none", route: str = "none", overrides: dict[int, str] | None = None) -> str:
        chars = ["-"] * len(older_names)
        for idx, ch in (overrides or {}).items():
            chars[idx] = ch
        return f"wire=older kind=settle again=0 endpoint={endpoint} route={route} fields={''.join(chars)} extra=0"

    obs_names = list(billing.Eligibility.model_fields)
    obs_route_idx = obs_names.index("route_type")
    obs_stream_idx = obs_names.index("streamed")

    def async_sig(
        *,
        kind: str = "settle",
        route: str = "chat.completions",
        stream: str = "f",
        usage: str = "111000",
        charge: str = "s",
        obs_overrides: dict[int, str] | None = None,
    ) -> str:
        obs = ["-"] * len(obs_names)
        for idx, ch in (obs_overrides or {}).items():
            obs[idx] = ch
        return (
            f"wire=async-v1 kind={kind} mode=async candidates=1 route={route} stream={stream} "
            f"raw=11000 usage={usage} charge={charge} observed={''.join(obs)}"
        )

    impossible_async = [
        # Refunds must have zero charge.
        async_sig(kind="refund", charge="1"),
        async_sig(kind="refund", charge="s"),
        async_sig(kind="refund", charge="m"),
        async_sig(kind="refund", charge="l"),
        # Decide is never streamed (even if observed agrees).
        async_sig(route="decide", stream="t", obs_overrides={obs_route_idx: "p", obs_stream_idx: "t"}),
        # NormalizedUsage total_prompt = uncached + cache_read + cache_creation.
        async_sig(usage="100000"),
        async_sig(usage="010000"),
        async_sig(usage="110100"),
        async_sig(usage="sl0ss0"),
        # NormalizedUsage reasoning <= output.
        async_sig(usage="000001"),
        async_sig(usage="00s00m"),
        # observed.streamed defaults to false and must agree with stream.
        async_sig(stream="t"),
        async_sig(stream="t", obs_overrides={obs_stream_idx: "f"}),
        async_sig(stream="f", obs_overrides={obs_stream_idx: "t"}),
        # observed.route_type defaults to chat.completions and must agree with route.
        async_sig(route="responses"),
        async_sig(route="decide"),
    ]
    for sig in impossible_async:
        assert ASYNC.fullmatch(sig), f"bare pattern should match: {sig}"
        assert settles(sig) is False, f"validator should refuse: {sig}"

    impossible_older = [
        # Route other than none needs route_type sent as a string (not absent or null).
        older_sig(route="videos"),
        older_sig(route="videos", overrides={route_idx: "n"}),
        # route_type sent as a string can never produce route=none.
        older_sig(route="none", overrides={route_idx: "p"}),
        # Endpoint other than none needs endpoint or selected_endpoint sent as a string.
        older_sig(endpoint="first"),
        older_sig(endpoint="other"),
        # S1: endpoint sent as a string can never produce endpoint=none.
        older_sig(endpoint="none", overrides={endpoint_idx: "p"}),
        older_sig(endpoint="none", overrides={endpoint_idx: "p", selected_endpoint_idx: "n"}),
        older_sig(endpoint="none", overrides={endpoint_idx: "p", selected_endpoint_idx: "p"}),
        # error_status is bounded to 100..599 (class s only).
        *(older_sig(overrides={error_idx: bad}) for bad in ("0", "1", "m", "l")),
        # video_duration_seconds is bounded to 0..60 (never m or l).
        *(older_sig(overrides={video_idx: bad}) for bad in ("m", "l")),
    ]
    for sig in impossible_older:
        assert OLDER.fullmatch(sig), f"bare pattern should match: {sig}"
        assert settles(sig) is False, f"validator should refuse: {sig}"


def _uint_up_to(limit: int) -> st.SearchStrategy[int]:
    branches: list[st.SearchStrategy[int]] = [st.just(0)]
    if limit >= 1:
        branches.append(st.just(1))
    if limit >= 2:
        branches.append(st.integers(min_value=2, max_value=min(999, limit)))
    if limit >= 1_000:
        branches.append(st.integers(min_value=1_000, max_value=min(99_999, limit)))
    if limit >= 100_000:
        branches.append(st.integers(min_value=100_000, max_value=limit))
    return st.one_of(*branches)


def _uint_by_class() -> st.SearchStrategy[int]:
    from trusted_router import billing_snapshot as billing

    return _uint_up_to(billing.MAX_INT)


def _older_payload_strategy() -> st.SearchStrategy[dict[str, Any]]:
    opt_uint = st.one_of(st.none(), _uint_by_class())
    route_strings = st.one_of(
        st.none(),
        st.sampled_from([
            "", "   ", "none", "other", "private.team",
            *sorted(shape_counts.ROUTES),
            "fusion", "fusion.final", "subagent.worker", "advisor.check", "combo.one",
            shape_counts.SELECT_ROUTE,
            "partner.vendor.v1.top_level", "partner.vendor.v1.internal.step", "partner.vendor.other",
        ]),
    )
    endpoint_strings = st.one_of(st.none(), st.sampled_from(["", "   ", "ep/a@p", "ep/b@p"]))
    fields: dict[str, st.SearchStrategy[Any]] = {
        "actual_input_tokens": opt_uint,
        "actual_output_tokens": opt_uint,
        "input_tokens": opt_uint,
        "output_tokens": opt_uint,
        "cache_read_input_tokens": opt_uint,
        "cache_creation_input_tokens": opt_uint,
        "cache_creation_1h_input_tokens": opt_uint,
        "price_tier_input_tokens": opt_uint,
        "reasoning_tokens": opt_uint,
        "service_tier": st.one_of(st.none(), st.sampled_from(["default", "priority"])),
        "request_id": st.one_of(st.none(), st.just("req-1")),
        "finish_reason": st.one_of(st.none(), st.just("stop")),
        "status": st.one_of(st.none(), st.just("success")),
        "streamed": st.booleans(),
        "usage_estimated": st.booleans(),
        "elapsed_seconds": st.one_of(st.none(), st.sampled_from([0.1, 1, 1.0, 42.5])),
        "first_token_seconds": st.one_of(st.none(), st.sampled_from([0.05, 1, 2.0])),
        "error_status": st.one_of(st.none(), st.integers(min_value=100, max_value=599)),
        "error_type": st.one_of(st.none(), st.just("upstream")),
        "app": st.one_of(st.none(), st.just("app")),
        "model": st.one_of(st.none(), st.just("m")),
        "selected_model": st.one_of(st.none(), st.just("m")),
        "endpoint": endpoint_strings,
        "selected_endpoint": endpoint_strings,
        "user": st.one_of(st.none(), st.just("u")),
        "session_id": st.one_of(st.none(), st.just("s")),
        "trace": st.one_of(st.none(), st.just({"k": "v"})),
        "metadata": st.one_of(st.none(), st.just({"k": "v"})),
        "tags": st.one_of(st.none(), st.just({"k": "v"})),
        "http_referer": st.one_of(st.none(), st.just("https://example.test")),
        "app_categories": st.one_of(st.none(), st.just(["cat"])),
        "route_type": route_strings,
        "client": st.one_of(st.none(), st.just({"v": 1})),
        "gateway_request_id": st.one_of(st.none(), st.just("gwr-1")),
        "additional_cost_microdollars": st.one_of(
            st.just(0), st.just(1), st.integers(2, 999), st.integers(1_000, 99_999), st.integers(100_000, 100_000_000),
        ),
        "video_input_mode": st.one_of(st.none(), st.sampled_from(["text", "image", "reference", "video"])),
        "video_duration_seconds": st.one_of(st.none(), st.integers(min_value=0, max_value=60)),
        "video_resolution": st.one_of(st.none(), st.just("1080p")),
        "video_aspect_ratio": st.one_of(st.none(), st.just("16:9")),
        "video_generate_audio": st.one_of(st.none(), st.booleans()),
        "cache_affinity_key": st.one_of(st.none(), st.just("a" * 64)),
        "cache_affinity_explicit": st.booleans(),
        "extra_field": st.just("extra"),
    }
    return st.fixed_dictionaries({"authorization_id": st.just("gwa-1")}, optional=fields)


@given(
    payload=_older_payload_strategy(),
    success=st.booleans(),
    settled=st.booleans(),
    auth_endpoint=st.sampled_from(["ep/a@p", "ep/b@p", ""]),
)
@settings(max_examples=200, deadline=None, database=None)
def test_every_validated_older_settle_body_is_allowed_by_the_validator(
    payload: dict[str, Any], success: bool, settled: bool, auth_endpoint: str,
) -> None:
    body = GatewaySettleRequest.model_validate(payload)
    signature = shape_counts.older_settle_signature(body, _row(endpoint=auth_endpoint, settled=settled), success=success)
    assert OLDER.fullmatch(signature), signature
    assert shape_counts.SETTLES.names is not None
    assert shape_counts.SETTLES.names()(signature) is True, signature


@st.composite
def _async_case_strategy(draw: st.DrawFn) -> tuple[dict[str, Any], str, bool]:
    from trusted_router import billing_snapshot as billing

    kind = draw(st.sampled_from(["settle", "refund"]))
    synchronous = draw(st.booleans())
    route_type = draw(st.sampled_from(list(shape_counts.ASYNC_ROUTES)))
    streamed = False if route_type == "decide" else draw(st.booleans())
    n_candidates = draw(st.sampled_from([1, 2]))

    # Valid NormalizedUsage spanning all five size classes, up to MAX_INT.
    uncached = draw(_uint_by_class())
    cache_read = draw(_uint_up_to(billing.MAX_INT - uncached))
    cache_creation = draw(_uint_up_to(billing.MAX_INT - uncached - cache_read))
    total_prompt = uncached + cache_read + cache_creation
    output_tokens = draw(_uint_by_class())
    reasoning_tokens = draw(st.integers(min_value=0, max_value=output_tokens))
    charge_micro = 0 if kind == "refund" else draw(_uint_by_class())

    raw_usage: dict[str, int] = {
        "input_tokens": draw(_uint_by_class()),
        "output_tokens": draw(_uint_by_class()),
    }
    for opt_name in ("cache_read_tokens", "cache_creation_tokens", "reasoning_tokens"):
        if draw(st.booleans()):
            raw_usage[opt_name] = draw(_uint_by_class())

    # Valid Eligibility, including ineligible values (exclusion runs after counting).
    observed: dict[str, Any] = {}
    if route_type != "chat.completions" or draw(st.booleans()):
        observed["route_type"] = route_type
    if streamed or draw(st.booleans()):
        observed["streamed"] = streamed
    if draw(st.booleans()):
        observed["typed"] = draw(st.booleans())
    if draw(st.booleans()):
        observed["usage_type"] = draw(st.sampled_from(["Credits", "Other"]))
    if draw(st.booleans()):
        observed["authority"] = draw(st.sampled_from(["local", "remote"]))
    if draw(st.booleans()):
        observed["service_tier"] = draw(st.sampled_from([None, "default", "priority"]))
    for fee in ("app_markup", "custom_markup", "receipt_fee", "request_fee"):
        if draw(st.booleans()):
            observed[fee] = draw(_uint_by_class())
    for flag in (
        "custom_model", "user_model", "tool_cost", "search_cost", "image_cost", "video_cost",
        "partner", "liberty", "native_batch", "fusion", "polyphemus", "private_tier_basis",
    ):
        if draw(st.booleans()):
            observed[flag] = draw(st.booleans())

    return (
        {
            "n_candidates": n_candidates,
            "route_type": route_type,
            "streamed": streamed,
            "usage": {
                "uncached_input_tokens": uncached,
                "total_prompt_tokens": total_prompt,
                "output_tokens": output_tokens,
                "cache_read_tokens": cache_read,
                "cache_creation_tokens": cache_creation,
                "reasoning_tokens": reasoning_tokens,
            },
            "charge_micro": charge_micro,
            "raw_usage": raw_usage,
            "observed": observed,
        },
        kind,
        synchronous,
    )


def _signed_async_runtime() -> tuple[Any, dict[str, Any], dict[int, tuple[dict[str, Any], str]]]:
    from tests import test_async_settle_ticket as ticket_harness
    from trusted_router import billing_snapshot as billing

    rt = ticket_harness.runtime()
    snap1 = json.loads(json.dumps(async_harness.WIRE["billing_snapshot"]))
    snap2 = json.loads(json.dumps(snap1))
    second = dict(snap2["candidates"][0], endpoint_id="openai/billing-v1@openai/second")
    snap2["candidates"].append(second)
    snaps = {
        1: (snap1, billing.canonical_hash(billing.parse_snapshot(json.dumps(snap1)))),
        2: (snap2, billing.canonical_hash(billing.parse_snapshot(json.dumps(snap2)))),
    }
    return rt, ticket_harness.CLAIMS, snaps


_ASYNC_RUNTIME = _signed_async_runtime()


@given(case=_async_case_strategy())
@settings(max_examples=200, deadline=None, database=None)
def test_every_validated_async_settle_value_is_allowed_by_the_validator(
    case: tuple[dict[str, Any], str, bool],
) -> None:
    spec, kind, synchronous = case
    rt, base_claims, snaps = _ASYNC_RUNTIME
    snapshot_dict, snap_hash = snaps[spec["n_candidates"]]
    claims = {
        **base_claims,
        "route_type": spec["route_type"],
        "streamed": spec["streamed"],
        "snapshot_hash": snap_hash,
    }
    ticket = rt.signer.sign(claims, claims["iat"])
    wire = json.loads(json.dumps(async_harness.WIRE))
    wire["billing_snapshot"] = snapshot_dict
    wire["settlement_ticket"] = ticket
    wire["raw_usage"] = spec["raw_usage"]
    wire["observed"] = spec["observed"]
    wire["terminal"].update({
        "terminal_kind": kind,
        "route_type": spec["route_type"],
        "streamed": spec["streamed"],
        "snapshot_hash": snap_hash,
        "usage": spec["usage"],
        "charge_micro": spec["charge_micro"],
    })
    value = handler.parse(json.dumps(wire).encode())
    handler.verify(value, rt, kind, claims["iat"])
    signature = shape_counts.async_settle_signature(value, kind=kind, synchronous=synchronous)
    assert ASYNC.fullmatch(signature), signature
    assert shape_counts.SETTLES.names is not None
    assert shape_counts.SETTLES.names()(signature) is True, signature


@pytest.mark.parametrize(
    ("annotation", "required", "expected"),
    [
        (int, True, "[01sml]"), (int, False, "[-01sml]"), (bool, True, "[tf]"), (str, False, "[-p]"),
        (float, True, "[p]"), ("int | None", False, "[-n01sml]"), ("bool | None", True, "[ntf]"),
        ("list[str] | None", False, "[-np]"), ("dict[str, int]", True, "[p]"),
        ("typing.Literal[1]", True, "[1]"), ("typing.Literal['a', 'b']", True, "[p]"),
        ("typing.Literal[0, 5, True, None]", True, "[nt0s]"),
        ("typing.Annotated[int, 'a bound']", True, "[01sml]"), ("typing.Optional[int]", True, "[n01sml]"),
        # Whatever a value of it may be: any class.
        ("typing.Any", True, "[ntf01smlp]"), ("SimpleNamespace", False, "[-ntf01smlp]"),
    ],
)
def test_a_fields_classes_are_what_its_type_can_be(annotation: Any, required: bool, expected: str) -> None:
    import typing

    if isinstance(annotation, str):
        annotation = eval(annotation, {"typing": typing, "SimpleNamespace": SimpleNamespace})  # noqa: S307 - fixed text
    field = SimpleNamespace(annotation=annotation, is_required=lambda: required)
    assert shape_counts._field_classes(field) == expected


def test_a_models_pattern_holds_what_its_fields_say_whatever_is_sent() -> None:
    """The pattern is made from the schema and the signature from a request:
    every request the schema takes makes a signature the pattern allows."""
    pattern = re.compile(shape_counts.fields_pattern(GatewaySettleRequest, skip=shape_counts.OLDER_SKIPPED))
    for body in (
        _older(), GatewaySettleRequest.model_validate({**SECRETS, **NUMBERS}),
        GatewaySettleRequest.model_validate({"authorization_id": "gwa-1"}),
        GatewaySettleRequest.model_validate({
            "authorization_id": "gwa-1", **{name: None for name, field in GatewaySettleRequest.model_fields.items()
                                           if not field.is_required() and type(None) in shape_counts._leaves(field.annotation)},
        }),
    ):
        assert pattern.fullmatch(shape_counts.fields_of(body, skip=shape_counts.OLDER_SKIPPED)), body


def test_the_owners_reasons_are_the_ones_the_forward_gives() -> None:
    from trusted_router.services import fastpath_heartbeat

    assert fastpath_heartbeat.OWNER_REASONS == shape_counts.OWNER_REASONS
    assert shape_counts.OWNER_REASONS <= shape_counts.HEARTBEAT_REASONS
    assert shape_counts.HEARTBEATS.names is not None
    beats = shape_counts.HEARTBEATS.names()
    assert beats("refused.owner.stale_seq") is True
    assert beats("refused.owner.endpoint_mismatch") is True
    assert beats("refused.owner.usage_regression") is True
    assert beats("refused.python.usage_exceeds_cap") is True
    # A reason only Python gives is not the owner's, in the count or the validator.
    assert beats("refused.owner.usage_exceeds_cap") is False
    shape_counts.heartbeat_refused("usage_exceeds_cap", by="owner")
    shape_counts.heartbeat_refused("usage_exceeds_cap", by="python")
    assert shape_counts.HEARTBEATS.pending() == {"refused.owner.other": 1, "refused.python.usage_exceeds_cap": 1}


def test_running_totals_are_written_whole_each_minute_and_once_more_at_the_end(
    logs: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A line that was lost costs nothing: the next one has what it had."""
    monkeypatch.setattr(shape_counts.time, "time_ns", lambda: 1_788_307_200_123_456_789)
    rules = shape_counts.HEARTBEAT_RULES
    head = f"{shape_counts.PREFIX}metric=heartbeat_rules process={shape_counts.PROCESS} "
    shape_counts.FLUSHER.flush()
    assert logs == []  # none while nothing is compared
    assert [rules.add(name) for name in ("arrived", "arrived", "same")] == [1, 2, 1]
    with monkeypatch.context() as broken:
        broken.setattr(shape_counts, "emit", lambda _text: 0)
        shape_counts.FLUSHER.flush()
    shape_counts.FLUSHER.flush()
    rules.add("failed")
    shape_counts.last_lines()  # the flusher is stopped in a test, so this writes nothing
    shape_counts.FLUSHER.flush()
    assert logs == [
        head + 'last=0 at_ms=1788307200123 totals={"arrived":2,"same":1}\n',
        head + 'last=1 at_ms=1788307200123 totals={"arrived":2,"same":1,"failed":1}\n',
    ]
    assert re.fullmatch("[0-9a-f]{16}", shape_counts.PROCESS)


def test_nothing_is_counted_between_a_lines_time_and_its_totals(
    logs: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A day's end falls between two lines. One counted after a line's time and in
    its totals would be taken out of the day that it is of."""
    rules = shape_counts.HEARTBEAT_RULES
    rules.add("arrived")
    held: list[bool] = []

    def now() -> int:
        # A count waits for the lock that the line's time is read under: one made
        # here would never come back.
        held.append(rules._lock.locked())
        return 1_788_307_200_123_456_789

    class CountsAsItIsLetGo:
        """The totals' lock, with one more counted the moment it is first let go."""

        def __init__(self) -> None:
            self.lock, self.counted = threading.Lock(), False

        def __enter__(self) -> None:
            self.lock.acquire()

        def __exit__(self, *_exc: object) -> None:
            self.lock.release()
            if not self.counted:
                self.counted = True
                rules.add("failed")

        def locked(self) -> bool:
            return self.lock.locked()

    monkeypatch.setattr(shape_counts.time, "time_ns", now)
    rules._lock = CountsAsItIsLetGo()  # type: ignore[assignment]
    rules.flush()
    assert held == [True] and not rules._lock.locked()
    # The one counted after the line's time is in the next line, not in this one.
    assert logs[0].endswith('at_ms=1788307200123 totals={"arrived":1}\n')
    assert rules.totals() == {"arrived": 1, "failed": 1}
    rules._lock = threading.Lock()


def test_a_process_that_compares_tells_of_itself_though_nothing_reached_it(logs: list[str]) -> None:
    """Without its lines, and its last, an idle one that drained would pass for one
    that was ended by force."""
    rules = shape_counts.HEARTBEAT_RULES
    rules.flush()
    assert logs == []  # the setting is off, and nothing is said
    rules.on = True
    rules.flush()
    shape_counts.last_lines()
    rules.flush()
    assert [line.split(" at_ms=")[0].split(" metric=")[1] for line in logs] == [
        f"heartbeat_rules process={shape_counts.PROCESS} last=0", f"heartbeat_rules process={shape_counts.PROCESS} last=1",
    ]
    assert all(line.endswith(" totals={}\n") for line in logs)
    rules.clear()
    assert not rules.on and not rules.last


def test_the_longest_totals_fit_their_line(logs: list[str]) -> None:
    rules = shape_counts.HEARTBEAT_RULES
    for name in ("arrived", "other", *shape_counts.HEARTBEAT_RULE_ENDS):
        rules._totals[name] = (1 << 63) - 1
    shape_counts.FLUSHER.flush()
    assert len(logs) == 1 and len(logs[0].encode("ascii")) < shape_counts.LINE_BYTES


def test_a_count_line_never_reaches_a_logger_or_the_drain_workers_filter(
    logs: list[str], caplog: pytest.LogCaptureFixture,
) -> None:
    """The dedicated worker scrubs every log record it does not know, and
    takes its filter away before the process ends. A count's line is no log
    record: it is written from the tally's own names, with the filter on or
    off."""
    from trusted_router.services import settle_drain_observability as output

    cleanup = output.install_logging()
    try:
        with caplog.at_level(logging.DEBUG):
            shape_counts.LEASED.add("settle wire=async-v1 age=live seq=0")
            shape_counts.LEASED.add("settle wire=async-v1 age=live seq=0")
            shape_counts.LEASED.add("gwa-4d2e9a17 ws-31337")
            shape_counts.FLUSHER.flush()
    finally:
        cleanup()
    shape_counts.LEASED.add("authorize async=ticket")
    with caplog.at_level(logging.DEBUG):
        shape_counts.FLUSHER.flush()
    assert caplog.records == []
    assert _lines(logs, "leased_wire") == [
        {"settle wire=async-v1 age=live seq=0": 2, "invalid": 1},
        {"authorize async=ticket": 1},
    ]
    assert not any("gwa-" in text or "ws-" in text for text in logs)


def test_step12_heartbeat_marked_end_and_leased_seq_lease(
    logs: list[str], caplog: pytest.LogCaptureFixture,
) -> None:
    """Step 12 adds heartbeat_marked to HEARTBEAT_RULE_ENDS (outside APART) and
    allows seq=lease in leased_names() alongside the numeric seq classes."""
    from trusted_router.services import fastpath_heartbeat

    assert "heartbeat_marked" in shape_counts.HEARTBEAT_RULE_ENDS
    assert "heartbeat_marked" not in fastpath_heartbeat.APART

    shape_counts.HEARTBEAT_RULES.clear()
    with caplog.at_level(logging.INFO, logger="trusted_router"):
        with shape_counts.heartbeat_compared(on=True) as compared:
            assert compared.came_to("heartbeat_marked") == 1
            assert compared.end == "heartbeat_marked"
    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, "heartbeat_marked": 1}
    assert "fastpath.heartbeat_rules_apart" not in caplog.text

    allowed = shape_counts.leased_names()
    for name in (
        "settle wire=older age=live seq=lease",
        "settle wire=async-v1 age=expired seq=lease",
        "settle_already_decided wire=older age=unknown seq=lease",
        "settle_already_decided wire=async-v1 age=live seq=lease",
    ):
        assert allowed(name) is True, name
    for bad in (
        "settle wire=older age=live seq=leased",
        "settle wire=older age=live seq=lease0",
        "settle wire=older age=live seq=",
    ):
        assert allowed(bad) is False, bad

    shape_counts.LEASED.clear()
    shape_counts.LEASED.add("settle wire=async-v1 age=live seq=lease")
    shape_counts.LEASED.flush()
    assert _lines(logs, "leased_wire") == [{"settle wire=async-v1 age=live seq=lease": 1}]


def test_running_totals_held_back_emits_only_when_nonzero_and_fits_line_budget(
    logs: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RunningTotals emits held_back={...} keyed by <word>@YYYY-MM-DDTHH only
    when a compared held-back count was added, keeps at most
    HEARTBEAT_HELD_BACK_HOURS admission hours, clears on clear(), and stays
    under LINE_BYTES even at max int64 counts across every kept hour."""
    monkeypatch.setattr(shape_counts.time, "time_ns", lambda: 1_788_307_200_123_456_789)
    rules = shape_counts.HEARTBEAT_RULES
    rules.clear()
    head = f"{shape_counts.PREFIX}metric=heartbeat_rules process={shape_counts.PROCESS} "

    with shape_counts.heartbeat_compared(on=True) as regular:
        regular.came_to("same")
    rules.flush()
    assert logs == [head + 'last=0 at_ms=1788307200123 totals={"arrived":1,"same":1}\n']
    assert rules.held_back() == {}

    logs.clear()
    with shape_counts.heartbeat_compared(on=True) as held:
        held.mark_held_back("2026-12-28T10")
        held.came_to("same")
    # Non-compared ends on a held-back stream stay in totals only, not held_back.
    with shape_counts.heartbeat_compared(on=True) as apart_held:
        apart_held.mark_held_back("2026-12-28T10")
        apart_held.came_to("not_asked")
    rules.flush()
    assert logs == [
        head
        + 'last=0 at_ms=1788307200123 totals={"arrived":3,"same":2,"not_asked":1} '
        + 'held_back={"same@2026-12-28T10":1}\n'
    ]
    assert rules.held_back() == {"same@2026-12-28T10": 1}

    # Worst-case line length with max int64 values in totals and across all 28 kept hours.
    logs.clear()
    for name in ("arrived", "other", *shape_counts.HEARTBEAT_RULE_ENDS):
        rules._totals[name] = (1 << 63) - 1
    rules._held_back.clear()
    for hour_idx in range(shape_counts.HEARTBEAT_HELD_BACK_HOURS):
        day = 28 + hour_idx // 24
        hour = hour_idx % 24
        stamp = f"2026-12-{day:02d}T{hour:02d}"
        for word in shape_counts.HEARTBEAT_HELD_BACK_ENDS:
            rules._held_back[f"{word}@{stamp}"] = (1 << 63) - 1
    rules.flush()
    assert len(logs) == 1 and len(logs[0].encode("ascii")) < shape_counts.LINE_BYTES

    rules.clear()
    assert rules.totals() == {} and rules.held_back() == {}

    # held_back_keep_hours evicts strictly older admission hours and refuses re-entry.
    hourly = shape_counts.RunningTotals("hourly", held_back_keep_hours=2)
    hourly.add("same", held_back_key="same@2026-12-28T10")
    hourly.add("differs", held_back_key="differs@2026-12-28T10")
    hourly.add("same", held_back_key="same@2026-12-28T11")
    hourly.add("same", held_back_key="same@2026-12-28T12")
    assert hourly.held_back() == {"same@2026-12-28T11": 1, "same@2026-12-28T12": 1}
    hourly.add("same", held_back_key="same@2026-12-28T09")
    assert hourly.held_back() == {"same@2026-12-28T11": 1, "same@2026-12-28T12": 1}

    # keep eviction still drops old keys from _totals.
    bounded = shape_counts.RunningTotals("bounded", keep=2)
    bounded.add("k1")
    bounded.add("k2")
    bounded.add("k3")
    assert bounded.totals() == {"k2": 1, "k3": 1}

    # Admission-hour eviction orders by hour first so step=17 is not dropped
    # ahead of older step=8 hours ('1' < '8' lexicographically).
    mixed = shape_counts.RunningTotals("mixed", keep=2)
    mixed.add("step=8 admitted=2026-12-20T00")
    mixed.add("step=8 admitted=2026-12-20T01")
    mixed.add("step=17 admitted=2026-12-20T01")
    assert mixed.totals() == {
        "step=8 admitted=2026-12-20T01": 1,
        "step=17 admitted=2026-12-20T01": 1,
    }
