"""Nonblocking stack dumps and an opt-in early stall sampler that holds the GIL.

The router's C faulthandler timer remains the exit backstop. Before it fires,
the sampler reports a loop that has gone 5 s and 15 s without a tick.

Stacks are read only while holding the GIL: a Python thread of the serving
process calls ``faulthandler.dump_traceback``. Earlier, a helper process
requested them with a signal that faulthandler's C handler answered by walking
every thread's frames without the GIL. CPython describes that walk as unsafe
by design while other threads run (python/cpython#116008, still so in 3.12): a
thread that returns from a call frees frame memory under the reader. One such
sample ended a serving process with SIGSEGV, long before the exit timer was
due, and failed the requests it was holding. A sample is a diagnostic, so it
must never be able to end the process.

A separate, small Python process still watches from outside, because a native
call that holds the GIL stops every Python thread, the sampling thread
included. It reports that state (``python_progress=stalled``) without stacks:
nothing can read them safely then, and the exit timer still writes them when
it ends the process. Only timestamps and fixed phase codes cross the pipe,
never request data. Importing this module has no watchdog or startup side
effects.
"""
from __future__ import annotations

import _thread
import faulthandler
import os
import select
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import CodeType

DIAGNOSTIC_FAILURES = 0
DROPPED_DIAGNOSTIC_FAILURES = 0
_owner_lock = threading.Lock()
_owner: LoopStallDiagnostics | None = None

SAMPLE_SECONDS = (5.0, 15.0)
PULSE_SECONDS = 1.0
_BEAT = struct.Struct("!cd")


def _write(fd: int, data: bytes) -> bool:
    try:
        return os.write(fd, data) == len(data)
    except OSError:
        return False


def diagnostic_failure(fd: int) -> None:
    """No logging handlers, exception text, or writes to a blocking descriptor."""
    global DIAGNOSTIC_FAILURES, DROPPED_DIAGNOSTIC_FAILURES
    DIAGNOSTIC_FAILURES += 1
    try:
        if not os.get_blocking(fd) and _write(fd, b"serve.stall_diagnostics_unavailable\n"):
            return
    except OSError:
        pass
    DROPPED_DIAGNOSTIC_FAILURES += 1


class LoopStallDiagnostics:
    """Off-loop setup, pulse and cleanup; the serving loop only publishes a tuple.

    A native daemon bootstrap has no Thread.start() handshake on the loop.
    It owns partial allocations until the pulse thread starts, then transfers
    them to that thread. stop() only sets an event, including during Popen.

    The pulse thread takes the samples. Each time it wakes it reads the newest
    tick, so a loop that has already recovered is not sampled, and it wakes
    when a threshold falls due. It reads every thread's stack in one hold of
    the GIL; the header line before it is an ordinary write. Both go to a
    descriptor that does not block, which the sampler refuses to start
    without: a dump waiting on a full pipe would hold every Python thread.
    No signal handler is installed and no signal is sent. One sampler runs
    per process: a second one finishes unstarted and cannot affect the first.
    """

    def __init__(
        self, fd: int, stall_seconds: float, *, watchdog_code: CodeType | None = None,
    ) -> None:
        self._dump_fd = fd
        self._stall_seconds = stall_seconds
        self._watchdog_code = watchdog_code
        self._loop_thread = threading.get_ident()
        self._last_tick = (b"T", time.monotonic())
        self._thresholds: tuple[float, ...] = ()
        self._stopped = threading.Event()
        self._ready = threading.Event()
        self._startup_finished = threading.Event()
        self._finished = threading.Event()
        self._process: subprocess.Popen[bytes] | None = None
        self._fd: int | None = None
        self._thread: threading.Thread | None = None
        self.dropped_records = 0
        # Unlike Thread.start(), this does not wait for Python thread bootstrap.
        _thread.start_new_thread(self._start, ())

    def beat(self, phase: bytes = b"T") -> None:
        if not self._stopped.is_set():
            self._last_tick = (phase, time.monotonic())

    def stop(self) -> None:
        self._stopped.set()

    def _claim(self) -> None:
        # Every way a sampler ends sets _finished, which frees the claim.
        global _owner
        with _owner_lock:
            if _owner is not None and not _owner._finished.is_set():
                raise RuntimeError("a stall sampler is already running")
            _owner = self

    def _close(self, fd: int | None) -> None:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                diagnostic_failure(self._dump_fd)

    def _reap(self) -> None:
        if self._process is not None:
            try:
                try:
                    self._process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait()
            except BaseException:
                # This thread must never invoke threading.excepthook/stderr.
                diagnostic_failure(self._dump_fd)

    def _start(self) -> None:
        read_fd = pulse_fd = None
        transferred = False
        try:
            if self._stopped.is_set():
                return
            thresholds = [value for value in SAMPLE_SECONDS if value < self._stall_seconds]
            if not thresholds or os.get_blocking(self._dump_fd):
                raise ValueError("no safe early sampling destination or threshold")
            self._thresholds = tuple(sorted(thresholds))
            read_fd, self._fd = os.pipe()
            os.set_blocking(self._fd, False)
            pulse_fd = os.dup(self._fd)
            self._claim()
            if self._stopped.is_set():
                return
            self._process = subprocess.Popen(  # noqa: S603 - fixed isolated helper, no shell
                [sys.executable, "-I", str(Path(__file__).resolve()),
                 str(os.getpid()), str(PULSE_SECONDS), *(str(value) for value in thresholds)],
                stdin=read_fd, stdout=subprocess.DEVNULL, stderr=self._dump_fd,
                close_fds=True,
            )
            if self._stopped.is_set():
                return
            self._thread = threading.Thread(
                target=self._pulse, args=(pulse_fd,), name="loop-stall-pulse", daemon=True,
            )
            self._thread.start()
            transferred = True
            self._ready.set()
        except BaseException:
            diagnostic_failure(self._dump_fd)
        finally:
            self._close(read_fd)
            if not transferred:
                self._close(pulse_fd)
                self._close(self._fd)
                self._reap()
            self._startup_finished.set()
            if not transferred:
                self._finished.set()

    def _phase(self, fallback: bytes) -> bytes:
        # Observe the fixed watchdog wrapper off-loop. No pre-arm diagnostic
        # call is needed, and no locals/source/request data are read or sent.
        frame = sys._current_frames().get(self._loop_thread)
        try:
            while frame is not None:
                if frame.f_code is self._watchdog_code:
                    return b"A"
                frame = frame.f_back
            return fallback
        finally:
            del frame

    def _sample(self, threshold: float, age: float, phase: bytes, python_age: float) -> None:
        # Holding the GIL is the whole safety argument: until dump_traceback
        # returns, no other thread can push, pop or free a frame or end. This
        # is faulthandler as CPython's maintainers recommend it for a process
        # that is to keep running. The descriptor does not block, so a
        # backed-up stderr costs the stacks rather than holding the GIL.
        _write(self._dump_fd, _sample_line(threshold, age, phase, python_age, "running", os.getpid()))
        faulthandler.dump_traceback(file=self._dump_fd, all_threads=True)

    def _pulse(self, fd: int) -> None:
        try:
            assert self._process is not None and self._fd is not None
            sampled_tick: float | None = None
            sampled = 0.0
            last_pulse = time.monotonic()
            while not self._stopped.is_set() and self._process.poll() is None:
                phase, timestamp = self._last_tick
                phase = self._phase(phase)
                now = time.monotonic()
                age = now - timestamp
                if timestamp != sampled_tick:
                    sampled_tick, sampled = timestamp, 0.0
                due = [value for value in self._thresholds if sampled < value <= age]
                if due:
                    # One sample for the newest threshold passed. After a pause
                    # of this thread the earlier ones would show the same stacks.
                    sampled = due[-1]
                    self._sample(sampled, age, phase, now - last_pulse)
                if not _write(self._fd, _BEAT.pack(phase, timestamp)):
                    self.dropped_records += 1
                last_pulse = time.monotonic()
                if not _write(fd, _BEAT.pack(b"P", last_pulse)):
                    self.dropped_records += 1
                # Wake for the next threshold rather than up to a pulse late.
                waits = [value - age for value in self._thresholds if value > age]
                self._stopped.wait(min([PULSE_SECONDS, *waits]))
        except BaseException:
            diagnostic_failure(self._dump_fd)
        finally:
            self._close(fd)
            self._close(self._fd)
            self._reap()
            self._startup_finished.wait()
            self._finished.set()


def _main_wait(parent_pid: int) -> str:
    try:
        value = Path(f"/proc/{parent_pid}/wchan").read_text().strip()
        return value if value and all(c.isalnum() or c == "_" for c in value) else "unknown"
    except OSError:
        return "unavailable"


def _sample_line(
    threshold: float, age: float, phase: bytes, python_age: float, progress: str, pid: int,
) -> bytes:
    return (
        f"serve.loop_stall_sample threshold_seconds={threshold:g} "
        f"loop_age_seconds={age:.3f} loop_phase={'rearm' if phase == b'A' else 'tick'} "
        f"python_age_seconds={python_age:.3f} python_progress={progress} "
        f"pid={pid} main_wait={_main_wait(pid)}\n"
    ).encode("ascii")


def _sample_parent(parent_pid: int, pulse_seconds: float, thresholds: tuple[float, ...]) -> None:
    """Child entry: no app imports, Python logging, RPCs, or parent GIL needed.

    It speaks only while the parent's pulse has stopped, which is when the
    parent cannot sample itself, and it never signals the parent: with the
    GIL held elsewhere nothing can read the stacks safely.
    """
    pending = b""
    last_tick: float | None = None
    last_pulse = time.monotonic()
    phase = b"T"
    emitted: set[float] = set()
    while os.getppid() == parent_pid:
        readable, _, _ = select.select([0], [], [], 0.1)
        if readable:
            chunk = os.read(0, 4096)
            if not chunk:
                return
            pending += chunk
            while len(pending) >= _BEAT.size:
                kind, timestamp = _BEAT.unpack(pending[:_BEAT.size])
                pending = pending[_BEAT.size:]
                if kind == b"S":
                    return
                if kind == b"P":
                    last_pulse = timestamp
                else:
                    if timestamp != last_tick:
                        emitted.clear()
                    last_tick = timestamp
                    phase = kind
        if last_tick is None:
            continue
        now = time.monotonic()
        age = now - last_tick
        python_age = now - last_pulse
        # A pulse just after the last tick must not be called "running"
        # five seconds later. Allow scheduling jitter of three pulse periods.
        if python_age < 3 * pulse_seconds:
            continue  # Python is running: the parent samples itself, with stacks.
        for threshold in thresholds:
            if age < threshold or threshold in emitted:
                continue
            emitted.add(threshold)
            _write(2, _sample_line(threshold, age, phase, python_age, "stalled", parent_pid))
            break  # One line a pass keeps two overdue thresholds apart.


def stall_dump_fd(stderr_fd: int) -> int:
    """A descriptor on stderr whose writes fail rather than wait when it is full.

    Reopening the descriptor through /proc gives the same pipe or file a file
    description of its own, so it can be non-blocking (and appending) without
    changing how anything else writes to stderr. Where that is not possible,
    stderr itself. A failure is counted; it never logs to blocking stderr.
    """
    was_blocking = os.get_blocking(stderr_fd)
    try:
        fd = os.open(
            f"/proc/self/fd/{stderr_fd}",
            os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK | os.O_CLOEXEC,
        )
    except OSError:
        diagnostic_failure(stderr_fd)
        return stderr_fd
    if os.get_blocking(stderr_fd) != was_blocking:
        # One shared description after all: put stderr back as it was.
        os.close(fd)
        os.set_blocking(stderr_fd, was_blocking)
        diagnostic_failure(stderr_fd)
        return stderr_fd
    return fd


if __name__ == "__main__":  # isolated interpreter, launched only by the class above
    _sample_parent(int(sys.argv[1]), float(sys.argv[2]),
                   tuple(float(value) for value in sys.argv[3:]))
