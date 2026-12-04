"""End a batch job's process promptly, with its exit code, once ``main`` returns.

After ``main`` returns, Python's exit joins the non-daemon threads and the
thread pool workers, runs the ``atexit`` handlers, then finalizes the
interpreter. Each step can wait without limit, and a Cloud Run job that waits
is killed at its task timeout and counted as failed though its work is done.

The scheduled jobs that build the Spanner store hang in finalization, in
grpc. grpc closes a channel when the channel's call state is collected
(``grpc._channel._ChannelCallState.__del__``), and the close waits, with no
timeout, until no connectivity watch or call is outstanding on the channel.
The store's channel always has a watch outstanding, kept by the transport
watch's subscription, and the daemon thread that would complete it can no
longer run once finalization has begun. So when the channel is first collected
during finalization, the process never ends. A sleeping daemon thread that
refers to the channel, however indirectly, prevents that collection, since
daemon threads' frames are never cleared. Up to google-cloud-spanner 3.71 the
multiplexed session's maintenance thread did so for the life of the process,
through the session manager and its database. From 3.72 it lets go,
which leaves only the failover channel's stall check timer, and that timer
stops at the first one-second tick that finds no call in flight. A job whose
last call ends shortly before a tick, so that the tick comes while the
process is exiting, hangs.

:func:`run_job` does what Python's exit does, with every wait bounded, and
skips finalization:

1. it gives the thread pool workers and the non-daemon threads
   ``join_seconds`` in all, then names any still running and writes every
   thread's stack to stderr;
2. it runs the ``atexit`` handlers (Sentry's flush, logging's) under a
   watchdog that, after ``exit_handler_seconds``, writes every thread's stack
   to stderr and ends the process with the job's code;
3. it flushes stdout and stderr and ends the process with :func:`os._exit`.
"""

from __future__ import annotations

import atexit
import contextlib
import faulthandler
import gc
import logging
import os
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable
from typing import NoReturn

logger = logging.getLogger(__name__)

JOIN_SECONDS = 10.0
EXIT_HANDLER_SECONDS = 30.0
# faulthandler's own timer, after the watchdog's, for a hang that keeps the
# watchdog thread from running at all. It can only exit with status 1.
BACKSTOP_SECONDS = 10.0


def run_job(
    main: Callable[[], int | None],
    *,
    join_seconds: float | None = None,
    exit_handler_seconds: float | None = None,
) -> NoReturn:
    """``raise SystemExit(main())``, with a bounded exit. The bounds default
    to JOIN_SECONDS and EXIT_HANDLER_SECONDS."""
    exit_job(
        _run_main(main),
        join_seconds=join_seconds,
        exit_handler_seconds=exit_handler_seconds,
    )


def exit_job(
    code: int,
    *,
    join_seconds: float | None = None,
    exit_handler_seconds: float | None = None,
) -> NoReturn:
    """End the process with ``code`` after a bounded version of Python's exit."""
    # No collection from here on, so no finalizer (grpc's channel close among
    # them) runs while the process ends.
    gc.disable()
    try:
        _join_threads(JOIN_SECONDS if join_seconds is None else join_seconds)
        _run_exit_handlers(
            code, EXIT_HANDLER_SECONDS if exit_handler_seconds is None else exit_handler_seconds
        )
    except BaseException:  # noqa: BLE001 - the process ends whatever failed.
        traceback.print_exc()
    finally:
        _flush_stdio()
        os._exit(code)


def _run_main(main: Callable[[], int | None]) -> int:
    try:
        result = main()
    except SystemExit as exc:
        return _exit_code(exc.code)
    except BaseException:
        # What the interpreter does with an exception that ends the program:
        # the hook prints it, after Sentry's hook has reported it.
        sys.excepthook(*sys.exc_info())
        return 1
    return _exit_code(result)


def _exit_code(value: object) -> int:
    """``sys.exit``'s rule: None is 0, an int is the status, anything else is
    printed and is 1. The status is what the OS keeps of it, its low byte."""
    if value is None:
        return 0
    if isinstance(value, int):
        return value & 0xFF
    print(value, file=sys.stderr)
    return 1


def _join_threads(timeout: float) -> None:
    """What ``threading._shutdown`` does, in ``timeout`` seconds in all."""
    deadline = time.monotonic() + timeout
    lingering: list[str] = []
    # First the callbacks registered with threading._register_atexit:
    # concurrent.futures wakes its idle workers there and joins them all. On a
    # thread of their own, so the bound holds.
    callbacks = list(getattr(threading, "_threading_atexits", ()))
    if callbacks:
        runner = threading.Thread(
            target=_call_all,
            args=(reversed(callbacks),),
            name="job-exit-thread-pools",
            daemon=True,
        )
        runner.start()
        runner.join(max(0.0, deadline - time.monotonic()))
        if runner.is_alive():
            lingering.append(runner.name)
    current = threading.current_thread()
    for thread in threading.enumerate():
        if thread is current or thread.daemon:
            continue
        thread.join(max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            lingering.append(thread.name)
    if lingering:
        logger.warning(
            "job_exit.threads_still_running seconds=%g threads=%s",
            timeout,
            ",".join(sorted(lingering)),
        )
        _dump_stacks("threads still running")


def _call_all(callbacks: Iterable[Callable[[], object]]) -> None:
    for callback in callbacks:
        try:
            callback()
        except Exception:  # noqa: BLE001 - one failing callback skips no other.
            traceback.print_exc()


def _run_exit_handlers(code: int, timeout: float) -> None:
    done = threading.Event()
    threading.Thread(
        target=_watchdog,
        args=(done, code, timeout),
        name="job-exit-watchdog",
        daemon=True,
    ).start()
    backstop = _arm_backstop(timeout + BACKSTOP_SECONDS)
    try:
        atexit._run_exitfuncs()
    finally:
        done.set()
        if backstop:
            faulthandler.cancel_dump_traceback_later()


def _watchdog(done: threading.Event, code: int, timeout: float) -> None:
    if done.wait(timeout):
        return
    _dump_stacks(f"exit handlers still running after {timeout:g}s")
    _flush_stdio()
    os._exit(code)


def _arm_backstop(seconds: float) -> bool:
    try:
        faulthandler.dump_traceback_later(seconds, exit=True)
    except Exception:  # noqa: BLE001 - a stderr without a file descriptor.
        return False
    return True


def _dump_stacks(reason: str) -> None:
    """Every thread's stack, to stderr: code locations and lines, no values."""
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    lines = [f"job_exit.stacks reason={reason}"]
    for ident, frame in sys._current_frames().items():
        lines.append(f"Thread {names.get(ident, ident)} (most recent call last):")
        lines.extend(entry.rstrip("\n") for entry in traceback.format_stack(frame))
    with contextlib.suppress(Exception):
        sys.stderr.write("\n".join(lines) + "\n")
        sys.stderr.flush()


def _flush_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
