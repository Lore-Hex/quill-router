#!/usr/bin/env python3
"""Long-lived worker that runs one Pool auction pass at the start of each UTC minute.

Starts a standard-library HTTP health listener on ``0.0.0.0:$PORT`` before
loading settings or opening any store. The health endpoint answers 503 until
this process has held a round itself or found none to hold (the rounds paused,
the book stopped, the market switched off), and 200 from then on. A
``faulthandler`` watchdog bounds waits, builds, runs, and shutdown after
SIGTERM or SIGINT.
"""

from __future__ import annotations

import faulthandler
import http.server
import logging
import os
import signal
import sys
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from types import FrameType
from typing import Any

from trusted_router.config import Settings
from trusted_router.job_exit import run_job
from trusted_router.sentry_config import init_sentry
from trusted_router.stall_dump import stall_dump_fd
from trusted_router.synthetic.fleet import write_heartbeat
from trusted_router.token_auction import tick_cli
from trusted_router.token_auction.fence import FenceOutcome
from trusted_router.token_auction.service import (
    RoundOutcome,
    RoundRefusedReason,
    _innermost_frame_location,
    build_auction_service,
)

# Name the logger literally so running this module with python -m does not log under __main__.
logger = logging.getLogger("trusted_router.token_auction.round_worker")

DEFAULT_PORT = 8080
START_DELAY_SECONDS = 0.5
# A process that has not yet held a round starts a little sooner. The revision
# it is about to replace is still running, and would otherwise often hold the
# minute's rounds first and leave none to prove this one with.
FIRST_START_DELAY_SECONDS = 0.25
MAX_FAILED_RUNS = 5
RUN_LIMIT_SECONDS = 150.0
WAIT_WATCHDOG_MARGIN_SECONDS = 30.0
STOP_LIMIT_SECONDS = 6.0
# Fence outcomes that leave a run with no rounds to hold, which is no failure.
NO_ROUNDS_DUE = (FenceOutcome.STOPPED, FenceOutcome.PAUSED)
# Round outcomes that say that this run held the grade's round.
ROUND_HELD = (RoundOutcome.CLEARED, RoundOutcome.NO_TRADE, RoundOutcome.HALTED)
# Cloud Run sends SIGKILL ten seconds after SIGTERM; keep post-main exit waits
# within the margin left after STOP_LIMIT_SECONDS.
EXIT_JOIN_SECONDS = 1.0
EXIT_HANDLER_SECONDS = 2.0


def _error_fields(exc: Exception) -> tuple[str, str]:
    return type(exc).__name__, _innermost_frame_location(exc)


def health_port_from_env(environ: Mapping[str, str] | None = None) -> int:
    """Read the listening port from ``PORT``, falling back to ``DEFAULT_PORT``."""
    raw = (os.environ if environ is None else environ).get("PORT", "").strip()
    return int(raw) if raw.isdigit() and 0 <= int(raw) <= 65535 else DEFAULT_PORT


class HealthServer:
    """Listen on a background thread and answer ``GET /health`` requests."""

    def __init__(self, *, host: str = "0.0.0.0", port: int | None = None) -> None:  # noqa: S104
        self._status = "starting"
        owner = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                if self.path != "/health":
                    code, body = 404, b'{"error":"not_found"}'
                elif owner._status in ("ok", "idle"):
                    code, body = 200, f'{{"status":"{owner._status}"}}'.encode()
                else:
                    code, body = 503, b'{"status":"starting"}'
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        resolved_port = health_port_from_env() if port is None else port
        self._httpd = http.server.ThreadingHTTPServer((host, resolved_port), _Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self._closed = False
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.1},
            name="auction-rounds-health", daemon=True,
        )
        self._thread.start()

    def set_status(self, status: str) -> None:
        self._status = status

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._httpd.shutdown()
            finally:
                self._httpd.server_close()
                self._thread.join(timeout=1.0)


class _FaultHandlerWatchdog:
    """End the process with a stack dump if a wait, build, run, or shutdown stalls."""

    def __init__(self) -> None:
        try:
            self._stderr_fd: int | None = sys.stderr.fileno()
        except Exception:
            self._stderr_fd = None
        self._dump_fd = None if self._stderr_fd is None else stall_dump_fd(self._stderr_fd)

    def arm(self, seconds: float) -> None:
        if self._dump_fd is not None:
            faulthandler.dump_traceback_later(seconds, exit=True, file=self._dump_fd)

    def close(self) -> None:
        faulthandler.cancel_dump_traceback_later()
        if self._dump_fd is not None and self._dump_fd != self._stderr_fd:
            try:
                os.close(self._dump_fd)
            except OSError:
                pass
        self._dump_fd = self._stderr_fd = None


def next_run_wait_seconds(
    now: datetime, last_minute: datetime | None, delay_seconds: float = START_DELAY_SECONDS,
) -> tuple[float, datetime]:
    """Return how long to wait for this process's next run, and the UTC minute ``now`` is in.

    A run starts ``delay_seconds`` after its minute begins, because the exchange
    database's clock decides which minute a round belongs to. A minute in which
    this process has not run yet is due at once when that moment has passed.
    """
    minute = now.replace(second=0, microsecond=0)
    start = minute + timedelta(seconds=delay_seconds)
    if minute == last_minute:
        start += timedelta(minutes=1)
    return max(0.0, (start - now).total_seconds()), minute


def main(
    *,
    settings: Settings | None = None,
    store: Any | None = None,
    service: Any | None = None,
    now: Callable[[], datetime] | None = None,
    stop_event: threading.Event | None = None,
    watchdog: Any | None = None,
    health_server: Any | None = None,
    health_server_factory: Callable[[], Any] = HealthServer,
    heartbeat: Callable[..., None] = write_heartbeat,
    settings_factory: Callable[[], Settings] = Settings,
    service_factory: Callable[..., Any] = build_auction_service,
    store_factory: Callable[..., Any] | None = None,
    pending_pauses: Callable[..., int] = tick_cli.count_unsent_pauses,
    sender_available: Callable[[Settings], bool] = tick_cli.email_delivery_available,
) -> int:
    logging.basicConfig(level=logging.INFO)
    stop = threading.Event() if stop_event is None else stop_event
    wall_clock = (lambda: datetime.now(UTC)) if now is None else now

    try:
        active_health = health_server_factory() if health_server is None else health_server
    except Exception as exc:
        logger.error("auction_rounds.failed error_type=%s where=%s", *_error_fields(exc))
        return 1

    active_watchdog: Any = _FaultHandlerWatchdog() if watchdog is None else watchdog
    prev_handlers: dict[signal.Signals, Any] = {}
    shutdown_watchdog_armed = False
    runner: tick_cli.TickRunner | None = None

    def _arm(seconds: float) -> None:
        if not stop.is_set():
            active_watchdog.arm(seconds)
            if stop.is_set():
                active_watchdog.arm(STOP_LIMIT_SECONDS)

    def _handle_stop_signal(_signum: int, _frame: FrameType | None) -> None:
        nonlocal shutdown_watchdog_armed
        # Arm the watchdog before setting the event: if this signal interrupts
        # the main thread while it holds the event's lock inside wait, setting
        # the event deadlocks and the armed watchdog ends the process.
        if not shutdown_watchdog_armed:
            shutdown_watchdog_armed = True
            active_watchdog.arm(STOP_LIMIT_SECONDS)
        stop.set()

    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                prev_handlers[sig] = signal.signal(sig, _handle_stop_signal)

        try:
            active_settings = settings_factory() if settings is None else settings
        except Exception as exc:
            logger.error("auction_rounds.settings_error error_type=%s", type(exc).__name__)
            return 1

        try:
            if not active_settings.auction_enabled:
                active_health.set_status("idle")
                logger.info("auction_rounds.idle")
                stop.wait()
                logger.info("auction_rounds.stopped")
                return 0
            if not (active_settings.auction_database_url or "").strip():
                logger.error("auction_rounds.config_error reason=missing_database_url")
                return 1
            init_sentry(active_settings)
        except Exception as exc:
            logger.error("auction_rounds.failed error_type=%s where=%s", *_error_fields(exc))
            return 1

        logger.info("auction_rounds.started")
        last_minute: datetime | None = None
        failed_runs = 0
        ready = False

        while not stop.is_set():
            wait_seconds, minute = next_run_wait_seconds(
                wall_clock(), last_minute,
                START_DELAY_SECONDS if ready else FIRST_START_DELAY_SECONDS,
            )
            if wait_seconds > 0.0:
                _arm(wait_seconds + WAIT_WATCHDOG_MARGIN_SECONDS)
                stop.wait(wait_seconds)
                continue

            _arm(RUN_LIMIT_SECONDS)
            if stop.is_set():
                break

            run_failed = proven = False
            if runner is None:
                try:
                    runner = tick_cli.build_tick_runner(
                        active_settings, store=store, service=service,
                        service_factory=service_factory, store_factory=store_factory,
                    )
                except Exception as exc:
                    logger.error("auction_rounds.run_failed error_type=%s where=%s", *_error_fields(exc))
                if runner is not None:
                    continue  # Building may have taken longer than the minute: look again.
                last_minute, run_failed = minute, True
            else:
                last_minute = minute
                try:
                    exit_code, report = runner.run_once(
                        heartbeat=heartbeat, pending_pauses=pending_pauses,
                        sender_available=sender_available,
                    )
                    rounds = report.rounds if report else ()
                    if report and report.fence and report.fence.outcome in NO_ROUNDS_DUE:
                        proven = True
                    else:
                        proven = any(r.outcome in ROUND_HELD for r in rounds)
                        already_held = any(
                            r.refused_reason is RoundRefusedReason.TOO_SOON for r in rounds
                        )
                        run_failed = exit_code != 0 or not (proven or already_held)
                except Exception as exc:
                    logger.error("auction_rounds.run_failed error_type=%s where=%s", *_error_fields(exc))
                    run_failed = True
                finally:
                    if runner.store_failure is not None:
                        stale, runner = runner, None
                        stale.close()

            if run_failed:
                failed_runs += 1
                if not stop.is_set() and failed_runs >= MAX_FAILED_RUNS:
                    logger.error("auction_rounds.giving_up failed_runs=%d", failed_runs)
                    return 1
                continue
            failed_runs = 0
            if proven and not ready:
                ready = True
                active_health.set_status("ok")

        logger.info("auction_rounds.stopped")
        return 0
    finally:
        if runner is not None:
            runner.close()
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)
        try:
            active_health.close()
        except Exception as exc:
            logger.error("auction_rounds.failed error_type=%s where=%s", *_error_fields(exc))
        active_watchdog.close()


if __name__ == "__main__":  # pragma: no cover - module entry point
    run_job(main, join_seconds=EXIT_JOIN_SECONDS, exit_handler_seconds=EXIT_HANDLER_SECONDS)
