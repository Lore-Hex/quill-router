#!/usr/bin/env python3
"""Run one scheduled minute tick of the token auction ("Pool").

Exit and heartbeat behaviour:

* When ``TR_AUCTION_ENABLED`` is false, log once and exit 0 without opening
  connections or recording a heartbeat.
* When the tick succeeds or only some parts fail, log the JSON report
  (at INFO when error-free, at ERROR when any part failed), record the
  ``job:auction-tick`` heartbeat, and exit 0. When only the ledger part fails
  (the credit store or the worker), the rounds and the sweep still ran, so
  the job exits 0 and logs the report at ERROR. It records the heartbeat
  too, unless the credit store itself could not be opened (last point).
* The heartbeat is withheld when every part of the tick failed
  (``report.all_failed``), which is what happens when the exchange database
  is down: the job exits 1 without recording a heartbeat so the staleness
  alert fires.
* The heartbeat is written through the credit store. If it cannot be
  written, because the write fails or because that store could not be
  opened, the job logs ``auction_tick.heartbeat_failed`` with the
  exception's type name and a code location (no exception text) and keeps
  exit code 0. No heartbeat reaches the store, so the staleness alert fires.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from trusted_router.config import Settings
from trusted_router.job_exit import run_job
from trusted_router.sentry_config import init_sentry
from trusted_router.synthetic.fleet import write_heartbeat
from trusted_router.token_auction.ledger import CreditStore
from trusted_router.token_auction.service import (
    TickReport,
    _innermost_frame_location,
    _UnavailableCreditStore,
    build_auction_service,
)

logger = logging.getLogger(__name__)

HEARTBEAT_TARGET = "job:auction-tick"
EARLY_START_WINDOW_SECONDS = 5.0
DEFAULT_BUDGET_SECONDS = 40.0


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

    built_store: Any | None = None
    store_failure: tuple[str, str] | None = None
    if service is None:
        if store is None:
            try:
                from trusted_router.storage import configure_store, create_store

                resolved_store_factory = create_store if store_factory is None else store_factory
                built_store = resolved_store_factory(active_settings, initialize_schema=False)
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
            active_service = service_factory(active_settings, store=active_store)
        except Exception as exc:
            logger.error(
                "auction_tick.init_failed error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            close_store = getattr(built_store, "close", None)
            if callable(close_store):
                try:
                    close_store()
                except Exception as close_exc:
                    logger.error(
                        "auction_tick.store_close_failed error_type=%s where=%s",
                        type(close_exc).__name__,
                        _innermost_frame_location(close_exc),
                    )
            return 1
    else:
        active_service = service

    exit_code = 0
    try:
        if not args.no_align:
            wall_now = (now or (lambda: datetime.now(UTC)))()
            wait = align_wait_seconds(wall_now)
            if wait > 0.0:
                sleep(wait)

        report: TickReport = active_service.tick(
            budget_seconds=args.budget_seconds,
            clock=clock,
        )
        payload = json.dumps(report.as_dict(), sort_keys=True, separators=(",", ":"))
        if report.has_errors:
            logger.error("auction_tick.report %s", payload)
        else:
            logger.info("auction_tick.report %s", payload)

        if report.all_failed:
            exit_code = 1
        elif store_failure is not None:
            # The heartbeat is written through the credit store. That store
            # could not be opened, so the module-level store was never bound
            # to it: a write now would go to the process's default in-memory
            # store and be lost without an error.
            logger.error(
                "auction_tick.heartbeat_failed error_type=%s where=%s",
                store_failure[0],
                store_failure[1],
            )
        else:
            try:
                heartbeat(HEARTBEAT_TARGET, settings=active_settings)
            except Exception as exc:
                logger.error(
                    "auction_tick.heartbeat_failed error_type=%s where=%s",
                    type(exc).__name__,
                    _innermost_frame_location(exc),
                )
    except Exception as exc:
        logger.error(
            "auction_tick.failed error_type=%s where=%s",
            type(exc).__name__,
            _innermost_frame_location(exc),
        )
        exit_code = 1
    finally:
        try:
            active_service.close()
        except Exception as exc:
            logger.error(
                "auction_tick.close_failed error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            exit_code = 1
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
                exit_code = 1
    return exit_code


if __name__ == "__main__":  # pragma: no cover - module entry point
    run_job(main)
