#!/usr/bin/env python3
"""Run one scheduled minute tick of the token auction ("Pool").

Exit and heartbeat behaviour:

* When ``TR_AUCTION_ENABLED`` is false, log once and exit 0 without opening
  connections or recording a heartbeat.
* When rounds are paused in the credit store, the fence reports ``paused``:
  log the JSON report at INFO, skip the heartbeat and the email step, and
  exit 0.
* When the tick succeeds or only some parts fail (after the fence has opened
  the book), log the JSON report (at INFO when error-free, at ERROR when any
  part failed), record the ``job:auction-tick`` heartbeat, and exit 0.
* The heartbeat is withheld when every part of the tick failed
  (``report.all_failed``), which is what happens when the exchange database
  is down, when the book is stopped, or when the fence cannot verify the
  book (including when the credit store could not be opened): no round,
  sweep, or ledger drain runs, and the job exits 1 without recording a
  heartbeat so the staleness alert fires.
* The heartbeat is written through the credit store. If the write fails (or
  if a custom service factory returns a report with ``all_failed`` false
  even though the credit store could not be opened), the job logs
  ``auction_tick.heartbeat_failed`` with the exception's type name and a
  code location (no exception text) and keeps exit code 0. No heartbeat
  reaches the store, so the staleness alert fires.

Pause emails are off unless ``TR_AUCTION_PAUSE_EMAILS`` is true. With them on,
after logging the tick report and after the heartbeat step (whether the
heartbeat was recorded, withheld or could not be written), the job also tries
unsent overload pause emails when the credit store and email delivery are
available and the fence has opened the book, or logs an error with the count
of waiting pauses when not, without changing the exit status or heartbeat. (A
book that was put back may have lost the record of an email it has sent.)
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from trusted_router.config import Settings
from trusted_router.job_exit import run_job
from trusted_router.sentry_config import init_sentry
from trusted_router.synthetic.fleet import write_heartbeat
from trusted_router.token_auction.fence import FenceOutcome
from trusted_router.token_auction.ledger import CreditStore
from trusted_router.token_auction.service import (
    TickReport,
    _innermost_frame_location,
    _UnavailableCreditStore,
    build_auction_service,
)

# Name the logger literally so running this module with python -m does not log under __main__.
logger = logging.getLogger("trusted_router.token_auction.tick_cli")

HEARTBEAT_TARGET = "job:auction-tick"
EARLY_START_WINDOW_SECONDS = 5.0
DEFAULT_BUDGET_SECONDS = 40.0
ANNOUNCE_BUDGET_SECONDS = 20.0


def watch_for(settings: Settings, service: Any) -> Any:
    """The overload watch of ``service``.

    The overload module loads the email service and with it storage, so it is
    imported when the email step runs and not with this module: a tick that is
    switched off or has no database URL imports no storage.
    """
    from trusted_router.token_auction.overload import watch_for as overload_watch_for

    return overload_watch_for(settings, service)


def announce_for(settings: Settings, *, store: Any) -> Any:
    """The delivery callback of the overload module (imported late, see ``watch_for``)."""
    from trusted_router.token_auction.overload import announce_for as overload_announce_for

    return overload_announce_for(settings, store=store)


def email_delivery_available(settings: Settings) -> bool:
    """Whether this process can send the pause email (imported late, see ``watch_for``)."""
    from trusted_router.token_auction.overload import (
        email_delivery_available as overload_email_delivery_available,
    )

    return overload_email_delivery_available(settings)


def announce_unsent_pauses(
    settings: Settings,
    service: Any,
    *,
    store: Any,
    budget_seconds: float = ANNOUNCE_BUDGET_SECONDS,
) -> int:
    """Send any unsent overload pause emails when this process can send email."""
    if not email_delivery_available(settings):
        return 0
    open_service = getattr(service, "open", None)
    if callable(open_service):
        open_service()
    return watch_for(settings, service).announce_unsent(
        announce_for(settings, store=store),
        budget_seconds=budget_seconds,
    )


def count_unsent_pauses(settings: Settings, service: Any) -> int:
    """Return the number of overload pauses whose email is still owed."""
    open_service = getattr(service, "open", None)
    if callable(open_service):
        open_service()
    return watch_for(settings, service).pending_announcements()


def align_wait_seconds(now: datetime) -> float:
    """Seconds to sleep until the next whole UTC minute, or 0.0 to run at once.

    The scheduler fires once a minute and job starts are usually several seconds
    late, rarely slightly early. ``main`` samples ``now`` after settings loading
    and service construction: if ``now`` falls in the last
    ``EARLY_START_WINDOW_SECONDS`` (5.0 s) of a UTC minute, returns the time
    remaining until the minute boundary (at most 5.0 s). Otherwise returns 0.0,
    so a late start runs at once, in whatever UTC calendar minute it is by then.
    """
    utc_now = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    elapsed = utc_now.second + utc_now.microsecond / 1_000_000.0
    if elapsed == 0.0:
        return 0.0
    wait = 60.0 - elapsed
    if wait <= EARLY_START_WINDOW_SECONDS:
        return wait
    return 0.0


def _parse_budget_seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a finite number greater than zero") from None
    if not math.isfinite(value) or value <= 0.0:
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-align",
        action="store_true",
        help="Run immediately without waiting for the top of the next UTC minute.",
    )
    parser.add_argument(
        "--budget-seconds",
        type=_parse_budget_seconds,
        default=DEFAULT_BUDGET_SECONDS,
        help=(
            "Soft tick budget in seconds: it caps the grant sweep and the ledger drain; "
            "rounds always run, and their time counts against it."
        ),
    )
    return parser


def _close_built_store(built_store: Any | None) -> bool:
    close_store = getattr(built_store, "close", None)
    if callable(close_store):
        try:
            close_store()
        except Exception as exc:
            logger.error(
                "auction_tick.store_close_failed error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            return False
    return True


@dataclass(slots=True)
class TickRunner:
    """Holds the service and store needed to run one or more market ticks."""

    settings: Settings
    service: Any
    store: Any | None
    store_failure: tuple[str, str] | None = None
    built_store: Any | None = None

    def run_once(
        self,
        *,
        budget_seconds: float = DEFAULT_BUDGET_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        heartbeat: Callable[..., None] = write_heartbeat,
        announce_pauses: Callable[..., int] = announce_unsent_pauses,
        pending_pauses: Callable[..., int] = count_unsent_pauses,
        sender_available: Callable[[Settings], bool] = email_delivery_available,
    ) -> tuple[int, TickReport | None]:
        """Run one tick from ``service.tick`` through the email step.

        Catches every ``Exception`` that ``main`` catches and returns
        ``(exit_code, report)``, with ``report`` set to ``None`` if the tick
        step raised.
        """
        exit_code = 0
        try:
            report: TickReport = self.service.tick(
                budget_seconds=budget_seconds,
                clock=clock,
            )
            payload = json.dumps(report.as_dict(), sort_keys=True, separators=(",", ":"))
            if report.has_errors:
                logger.error("auction_tick.report %s", payload)
            else:
                logger.info("auction_tick.report %s", payload)

            if report.fence is not None and report.fence.outcome is FenceOutcome.PAUSED:
                return 0, report

            if report.all_failed:
                exit_code = 1
            elif self.store_failure is not None:
                # With the real service, a credit store that could not be opened
                # stops the run at the fence, so report.all_failed is true above.
                # This branch is reached only when a custom service factory returns
                # a report with all_failed false despite the store startup failure:
                # the module-level store was never bound to the credit store, so a
                # write now would go to the process's default in-memory store and
                # be lost without an error.
                logger.error(
                    "auction_tick.heartbeat_failed error_type=%s where=%s",
                    self.store_failure[0],
                    self.store_failure[1],
                )
            else:
                try:
                    heartbeat(HEARTBEAT_TARGET, settings=self.settings)
                except Exception as exc:
                    logger.error(
                        "auction_tick.heartbeat_failed error_type=%s where=%s",
                        type(exc).__name__,
                        _innermost_frame_location(exc),
                    )

            if not self.settings.auction_pause_emails:
                return exit_code, report

            try:
                active_store = self.store
                if active_store is None:
                    from trusted_router.storage import STORE

                    active_store = STORE
                if isinstance(active_store, _UnavailableCreditStore):
                    unsent_reason: str | None = "credit_store_unavailable"
                elif report.fence is None or report.fence.outcome is not FenceOutcome.OPEN:
                    unsent_reason = "book_not_open"
                elif not sender_available(self.settings):
                    unsent_reason = "sender_disabled"
                else:
                    unsent_reason = None

                if unsent_reason is None:
                    announced = announce_pauses(
                        self.settings,
                        self.service,
                        store=active_store,
                        budget_seconds=ANNOUNCE_BUDGET_SECONDS,
                    )
                    if announced > 0:
                        logger.info("auction_tick.announced pauses=%d", announced)
                else:
                    pending = pending_pauses(self.settings, self.service)
                    if pending > 0:
                        logger.error(
                            "auction_tick.announce_unsent pending=%d reason=%s",
                            pending,
                            unsent_reason,
                        )
            except Exception as exc:
                logger.error("auction_tick.announce_failed error_type=%s", type(exc).__name__)
        except Exception as exc:
            logger.error(
                "auction_tick.failed error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            return 1, None
        return exit_code, report

    def close(self) -> bool:
        """Close the service and then any store built by this runner.

        Returns True when both closed without error, False otherwise.
        """
        closed_ok = True
        try:
            self.service.close()
        except Exception as exc:
            logger.error(
                "auction_tick.close_failed error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            closed_ok = False
        if not _close_built_store(self.built_store):
            closed_ok = False
        return closed_ok


def build_tick_runner(
    settings: Settings,
    *,
    store: CreditStore | None = None,
    service: Any | None = None,
    service_factory: Callable[..., Any] = build_auction_service,
    store_factory: Callable[..., Any] | None = None,
) -> TickRunner | None:
    """Build the credit store and service needed to run market ticks.

    Returns None after logging ``auction_tick.init_failed`` and closing any
    store it built when ``service_factory`` fails.
    """
    built_store: Any | None = None
    store_failure: tuple[str, str] | None = None
    if service is None:
        if store is None:
            try:
                from trusted_router.storage import configure_store, create_store

                resolved_store_factory = create_store if store_factory is None else store_factory
                built_store = resolved_store_factory(settings, initialize_schema=False)
                # write_heartbeat writes to trusted_router.storage.STORE; bind it to
                # the built store so heartbeats land in the real backing store.
                configure_store(built_store)
                active_store: Any = built_store
            except Exception as exc:
                store_error_type = type(exc).__name__
                store_failure = (store_error_type, _innermost_frame_location(exc))
                logger.error(
                    "auction_tick.credit_store_unavailable error_type=%s",
                    store_error_type,
                )
                active_store = _UnavailableCreditStore(store_error_type)
        else:
            active_store = store
        try:
            active_service = service_factory(settings, store=active_store)
        except Exception as exc:
            logger.error(
                "auction_tick.init_failed error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            _close_built_store(built_store)
            return None
    else:
        # A caller that brings its own service and no store gets the process
        # store. It is resolved inside the guarded email step below, its only
        # user: nothing is imported here, before the tick and the heartbeat.
        active_store = store
        active_service = service

    return TickRunner(
        settings=settings,
        service=active_service,
        store=active_store,
        store_failure=store_failure,
        built_store=built_store,
    )


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    store: CreditStore | None = None,
    service: Any | None = None,
    now: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    heartbeat: Callable[..., None] = write_heartbeat,
    settings_factory: Callable[[], Settings] = Settings,
    service_factory: Callable[..., Any] = build_auction_service,
    store_factory: Callable[..., Any] | None = None,
    announce_pauses: Callable[..., int] = announce_unsent_pauses,
    pending_pauses: Callable[..., int] = count_unsent_pauses,
    sender_available: Callable[[Settings], bool] = email_delivery_available,
) -> int:
    logging.basicConfig(level=logging.INFO)
    args = _parser().parse_args(argv)

    if settings is None:
        try:
            active_settings = settings_factory()
        except Exception as exc:
            logger.error("auction_tick.settings_error error_type=%s", type(exc).__name__)
            return 1
    else:
        active_settings = settings

    try:
        if not active_settings.auction_enabled:
            logger.info("auction_tick.disabled")
            return 0
        if not (active_settings.auction_database_url or "").strip():
            logger.error("auction_tick.config_error reason=missing_database_url")
            return 1
        init_sentry(active_settings)
    except Exception as exc:
        logger.error(
            "auction_tick.failed error_type=%s where=%s",
            type(exc).__name__,
            _innermost_frame_location(exc),
        )
        return 1

    runner = build_tick_runner(
        active_settings,
        store=store,
        service=service,
        service_factory=service_factory,
        store_factory=store_factory,
    )
    if runner is None:
        return 1

    exit_code = 0
    try:
        if not args.no_align:
            wall_now = (now or (lambda: datetime.now(UTC)))()
            wait = align_wait_seconds(wall_now)
            if wait > 0.0:
                sleep(wait)

        exit_code, _report = runner.run_once(
            budget_seconds=args.budget_seconds,
            clock=clock,
            heartbeat=heartbeat,
            announce_pauses=announce_pauses,
            pending_pauses=pending_pauses,
            sender_available=sender_available,
        )
    except Exception as exc:
        logger.error(
            "auction_tick.failed error_type=%s where=%s",
            type(exc).__name__,
            _innermost_frame_location(exc),
        )
        exit_code = 1
    finally:
        if not runner.close():
            exit_code = 1
    return exit_code


if __name__ == "__main__":  # pragma: no cover - module entry point
    run_job(main)
