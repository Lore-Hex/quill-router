"""Container entry point: uvicorn with a listener that outlives SIGTERM briefly.

Cloud Run retires an instance by sending SIGTERM and then, ten seconds later,
SIGKILL. Stock uvicorn closes its listening socket the instant SIGTERM
arrives and only then drains in-flight connections, so a request the Cloud
Run front end has already dispatched to the instance is refused and logged as
a 500 with zero latency and no container output. The enclave's settle and
authorize calls hit that window at every rollout (five "billing path 5xx"
alerts in the week to 2026-09-25, all at rollouts).

This runner keeps accepting for ``TR_SHUTDOWN_DRAIN_SECONDS`` after the first
SIGTERM (default and maximum 3 s) and only then hands over to uvicorn's own
shutdown, which closes the socket and waits for in-flight requests without a
request timeout. Cloud Run's SIGKILL is the only hard deadline; neither request
completion nor process exit before it is guaranteed. A second SIGTERM, or any
SIGINT, starts ordinary graceful shutdown without waiting for the drain window.

It also exits a process whose event loop has stopped. On 2026-10-28 two
europe-west4 instances went silent for one and two minutes with CPU and memory
flat; every request routed to them hung for up to two minutes and failed
(two "billing path 5xx" alerts), and nothing said where the process was
waiting. With ``TR_LOOP_STALL_EXIT_SECONDS`` set, the first uvicorn tick each
second re-arms ``faulthandler``'s watchdog, a C thread that needs neither the loop nor
the GIL. If the loop goes that long without a tick, the watchdog writes every
thread's stack to stderr and exits the process, so Cloud Run replaces it and
the stacks name the call it was blocked in. The watchdog writes the stacks
before it exits, so it writes them through a non-blocking descriptor of its
own (``stall_dump_fd``): a backed-up stderr then costs the stacks, never the
exit. (No signal can be the backstop: the process is the container's PID 1,
which a signal's default action does not end.) Only set it for a service whose CPU stays allocated between requests
(``--no-cpu-throttling``): a throttled idle instance sees no ticks and would
exit when CPU returns.

Early diagnostics: after 5 s and 15 s without a tick, a thread of this process
writes every thread's stack while holding the GIL, which is what makes reading
them safe while the other threads run. An isolated helper process reports the
case that thread cannot, a native call holding the GIL, in a line without
stacks. The headers distinguish a stopped loop from a stopped Python heartbeat
and identify whether the last tick entered watchdog re-arming. These samples
install no signal handler and do not replace or reset the C exit timer. Only
that timer ends the process. See ``stall_dump.LoopStallDiagnostics``.

Usage: ``python -m trusted_router.serve`` (host 0.0.0.0, port from ``PORT``).
"""

from __future__ import annotations

from trusted_router import launch_descriptor_state

if __name__ == "__main__":
    launch_descriptor_state.claim()

import faulthandler
import logging
import math
import os
import signal
import sys
from time import monotonic
from types import FrameType
from typing import Any

import uvicorn
from uvicorn.lifespan.on import LifespanOn, LifespanReceiveMessage, LifespanSendMessage

from trusted_router.stall_dump import LoopStallDiagnostics, diagnostic_failure, stall_dump_fd

APP = "trusted_router.main:app"
DEFAULT_PORT = 8080
DRAIN_SECONDS_ENV = "TR_SHUTDOWN_DRAIN_SECONDS"
DEFAULT_DRAIN_SECONDS = 3.0
# Cloud Run sends SIGKILL 10 s after SIGTERM; leave room for the graceful
# shutdown that follows the drain.
MAX_DRAIN_SECONDS = 3.0
LOOP_STALL_ENV = "TR_LOOP_STALL_EXIT_SECONDS"
# Re-arming starts a new watchdog thread, so it happens on the first tick a
# second after the last arm (by the clock, not a tick count: a slow loop still
# ticking must not run out the budget). A stall budget must exceed that second.
_REARM_SECONDS = 1.0
MIN_LOOP_STALL_SECONDS = 2.0

# Named explicitly: the container runs this module as `python -m`, where
# `__name__` is "__main__" and a `__name__`-based logger would sit outside the
# "trusted_router" package logger that carries the console handler, so the
# drain lines would never reach Cloud Logging (they did not, on 2026-09-25).
logger = logging.getLogger("trusted_router.serve")


def drain_seconds_from_env(environ: dict[str, str] | None = None) -> float:
    env = os.environ if environ is None else environ
    if env.get("TR_SERVICE_SURFACE") == "settle-drain":
        return 0.0  # No router traffic to drain; stop new claims promptly.
    raw = env.get(DRAIN_SECONDS_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_DRAIN_SECONDS
    try:
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError("drain seconds must be finite")
    except ValueError:
        logger.warning("serve.invalid_drain_seconds value=%r using default", raw)
        return DEFAULT_DRAIN_SECONDS
    if value < 0:
        return 0.0
    return min(value, MAX_DRAIN_SECONDS)


def loop_stall_seconds_from_env(environ: dict[str, str] | None = None) -> float | None:
    """The stall budget, or None (no watchdog) when unset or invalid."""
    env = os.environ if environ is None else environ
    raw = env.get(LOOP_STALL_ENV, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and value >= MIN_LOOP_STALL_SECONDS):
        logger.warning("serve.invalid_loop_stall_seconds value=%r watchdog off", raw)
        return None
    return value


class DrainingServer(uvicorn.Server):
    """uvicorn.Server that keeps its listener open for a drain window after SIGTERM."""

    def __init__(
        self, config: uvicorn.Config, *, drain_seconds: float, stall_seconds: float | None = None,
    ) -> None:
        super().__init__(config)
        self.drain_seconds = max(0.0, min(drain_seconds, MAX_DRAIN_SECONDS))
        self.drain_deadline: float | None = None
        self.stall_seconds = stall_seconds
        self._stall_dump_fd: int | None = None
        self._stall_armed_at: float | None = None
        self._stall_diagnostics: LoopStallDiagnostics | None = None
        self._stall_diagnostics_started = False
        self._tasks_drained = False
        self._lifespan_shutdown_received = False
        self._lifespan_shutdown_acknowledged = False

    @property
    def lifespan(self) -> Any:
        if "_lifespan" not in self.__dict__:
            raise AttributeError("lifespan")
        return self._lifespan

    @lifespan.setter
    def lifespan(self, value: Any) -> None:
        self._lifespan = value
        self._lifespan_shutdown_received = False
        self._lifespan_shutdown_acknowledged = False
        if isinstance(value, LifespanOn):
            self._watch_lifespan(value)

    def _watch_lifespan(self, lifespan: LifespanOn) -> None:
        original_receive = lifespan.receive
        original_send = lifespan.send

        async def _receive() -> LifespanReceiveMessage:
            message = await original_receive()
            if (
                message["type"] == "lifespan.shutdown"
                and self.__dict__.get("_lifespan") is lifespan
            ):
                self._lifespan_shutdown_received = True
            return message

        async def _send(message: LifespanSendMessage) -> None:
            await original_send(message)
            if (
                message["type"] == "lifespan.shutdown.complete"
                and self._lifespan_shutdown_received
                and self.__dict__.get("_lifespan") is lifespan
            ):
                self._lifespan_shutdown_acknowledged = True

        lifespan.receive = _receive  # type: ignore[method-assign]
        lifespan.send = _send  # type: ignore[method-assign]

    async def startup(self, sockets: list | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            try:
                from trusted_router.services.async_settle_shadow_startup_harness import (
                    listener_started,
                    serving_application,
                )
                listener_started(serving_application(self))
            except Exception:
                # Startup records must not interrupt ordinary serving.
                return

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if sig == signal.SIGTERM and self.drain_deadline is None and self.drain_seconds > 0:
            # Keep accepting: the front end may still dispatch a request that
            # it queued before it learned this instance is going away.
            self.drain_deadline = monotonic() + self.drain_seconds
            self._captured_signals.append(sig)
            logger.info(
                "serve.sigterm_drain_started drain_seconds=%.1f", self.drain_seconds
            )
            return
        super().handle_exit(sig, frame)

    async def on_tick(self, counter: int) -> bool:
        now = monotonic()
        if self.stall_seconds is not None and (
            self._stall_armed_at is None or now - self._stall_armed_at >= _REARM_SECONDS
        ):
            if self._stall_dump_fd is None:
                self._stall_dump_fd = stall_dump_fd(sys.stderr.fileno())
            # The existing backstop must precede ALL optional diagnostic work.
            self._arm_stall_watchdog()
            self._stall_armed_at = now
            if not self._stall_diagnostics_started:
                self._stall_diagnostics_started = True
                try:
                    self._stall_diagnostics = LoopStallDiagnostics(
                        self._stall_dump_fd, self.stall_seconds,
                        watchdog_code=DrainingServer._arm_stall_watchdog.__code__,
                    )
                except Exception:
                    diagnostic_failure(self._stall_dump_fd)
        if self._stall_diagnostics is not None:
            self._stall_diagnostics.beat()
        if self.drain_deadline is not None and not self.should_exit:
            if monotonic() >= self.drain_deadline:
                logger.info("serve.sigterm_drain_complete")
                self.should_exit = True
        return await super().on_tick(counter)

    def _arm_stall_watchdog(self) -> None:
        # A fixed frame lets the background pulse classify a blocked re-arm
        # without placing diagnostic IO or callbacks before the C timer.
        assert self.stall_seconds is not None and self._stall_dump_fd is not None
        faulthandler.dump_traceback_later(self.stall_seconds, exit=True, file=self._stall_dump_fd)

    async def _wait_tasks_to_complete(self) -> None:
        await super()._wait_tasks_to_complete()
        if (
            not self.force_exit
            and not self.server_state.connections
            and not self.server_state.tasks
        ):
            self._tasks_drained = True

    def _drain_completed(self) -> bool:
        return (
            not self.force_exit
            and self._tasks_drained
            and not self.server_state.connections
            and not self.server_state.tasks
            and _lifespan_shutdown_completed(
                getattr(self, "lifespan", None),
                acknowledged=self._lifespan_shutdown_acknowledged,
            )
            and _dedicated_workers_finished()
        )

    async def shutdown(self, sockets: list | None = None) -> None:
        # Ticks stop here while shutdown waits on in-flight requests; Cloud
        # Run's SIGKILL bounds that wait instead.
        if self.stall_seconds is not None:
            faulthandler.cancel_dump_traceback_later()
            if self._stall_diagnostics is not None:
                self._stall_diagnostics.stop()
        # Ask the daemon for the minute's counts before draining, without
        # waiting (this thread still answers requests in flight). Wait for
        # what arrived during the drain only with positive evidence that the
        # drain completed cleanly: connections and tasks finished without
        # force_exit or graceful-timeout cancellation, lifespan shutdown was
        # received and explicitly acknowledged without failure, and every
        # dedicated drain worker finished.
        self._tasks_drained = False
        self._lifespan_shutdown_received = False
        self._lifespan_shutdown_acknowledged = False
        _minute_counts("ask_for_lines")
        await super().shutdown(sockets=sockets)
        if self._drain_completed():
            _minute_counts("last_lines")


def _lifespan_shutdown_completed(lifespan: object, *, acknowledged: bool) -> bool:
    return (
        acknowledged
        and isinstance(lifespan, LifespanOn)
        and lifespan.startup_event.is_set()
        and lifespan.shutdown_event.is_set()
        and not lifespan.startup_failed
        and not lifespan.shutdown_failed
        and not lifespan.error_occurred
        and not lifespan.should_exit
    )


def _dedicated_workers_finished() -> bool:
    worker = sys.modules.get("trusted_router.services.settle_outbox_worker")
    if worker is None:
        return True
    try:
        return bool(worker.all_workers_finished())
    except Exception:  # noqa: BLE001 - unconfirmed worker state skips waiting flush
        return False


def _minute_counts(ask: str) -> None:
    """Ask services/shape_counts to run a pass when it is loaded and started.
    Looked up in sys.modules rather than imported so processes that never
    loaded it do not import it during shutdown; when it is loaded without a
    started flusher, ask is a no-op. Its own daemon thread writes the lines,
    never this one."""
    counts = sys.modules.get("trusted_router.services.shape_counts")
    if counts is None:
        return
    try:
        getattr(counts, ask)()
    except Exception:  # noqa: BLE001, S110 - a count's line never holds up a shutdown
        pass


def build_config(environ: dict[str, str] | None = None) -> uvicorn.Config:
    env = os.environ if environ is None else environ
    for name in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        raw_workers = env.get(name, "").strip()
        if raw_workers and raw_workers != "1":
            raise ValueError(f"{name}={raw_workers!r}: drain runner requires one worker (no supervisor)")
    raw_proxy_headers = env.get("UVICORN_PROXY_HEADERS", "true").strip().lower()
    if raw_proxy_headers not in {"1", "true", "t", "yes", "y", "on", "0", "false", "f", "no", "n", "off"}:
        raise ValueError(f"Invalid UVICORN_PROXY_HEADERS={raw_proxy_headers!r}: expected a boolean")
    raw_port = env.get("PORT", "").strip()
    port = int(raw_port) if raw_port.isdigit() else DEFAULT_PORT
    return uvicorn.Config(
        APP,
        host="0.0.0.0",  # noqa: S104 - container listener
        port=port,
        workers=1,
        timeout_keep_alive=int(env.get("UVICORN_TIMEOUT_KEEP_ALIVE", "5")),
        proxy_headers=raw_proxy_headers in {"1", "true", "t", "yes", "y", "on"},
        forwarded_allow_ips=env.get(
            "UVICORN_FORWARDED_ALLOW_IPS", env.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
        ),
    )


def main() -> int:
    try:
        config = build_config()
        server = DrainingServer(
            config, drain_seconds=drain_seconds_from_env(), stall_seconds=loop_stall_seconds_from_env(),
        )
        server.run()
        return 0
    finally:
        launch_descriptor_state.close()


if __name__ == "__main__":  # pragma: no cover - module entry point
    sys.exit(main())
