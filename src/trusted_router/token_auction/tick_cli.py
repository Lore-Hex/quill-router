#!/usr/bin/env python3
"""Run one scheduled minute tick of the token auction ("Pool").

Exit and heartbeat behaviour:

* When ``TR_AUCTION_ENABLED`` is false, log once and exit 0 without opening
  connections or recording a heartbeat.
* When the tick succeeds or only some parts fail, log the JSON report, record
  the ``job:auction-tick`` heartbeat, and exit 0.
* When every part of the tick fails (``report.all_failed``), exit 1 and
  intentionally do NOT record the heartbeat so the staleness alert fires;
  recording a heartbeat on total failure would silence the alert when the
  exchange database or ledger worker is down.

After logging the tick report and recording the heartbeat (unless every part of
the tick failed), the job also tries unsent overload pause emails when the
credit store and email delivery are available, or logs an error with the count
of waiting pauses when they are not, without changing the exit status or
heartbeat.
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
from trusted_router.storage import STORE, configure_store, create_store
from trusted_router.synthetic.fleet import record_heartbeat
from trusted_router.token_auction.ledger import CreditStore
from trusted_router.token_auction.overload import (
    announce_for,
    email_delivery_available,
    watch_for,
)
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
ANNOUNCE_BUDGET_SECONDS = 20.0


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
    remaining until the minute boundary (at most 5.0 s). Otherwise returns 0.0
    so late starts run immediately for their scheduled minute.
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
        help="Soft budget in seconds for the grant sweep and ledger drain.",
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
    heartbeat: Callable[..., None] = record_heartbeat,
    settings_factory: Callable[[], Settings] = Settings,
    service_factory: Callable[..., Any] = build_auction_service,
    store_factory: Callable[..., Any] = create_store,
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

    built_store: Any | None = None
    if service is None:
        if store is None:
            try:
                built_store = store_factory(active_settings, initialize_schema=False)
                # record_heartbeat writes to trusted_router.storage.STORE; bind it to
                # the built store so heartbeats land in the real backing store.
                configure_store(built_store)
                active_store: Any = built_store
            except Exception as exc:
                store_error_type = type(exc).__name__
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
        active_store = store if store is not None else STORE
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
        else:
            heartbeat(HEARTBEAT_TARGET, settings=active_settings)

        try:
            if isinstance(active_store, _UnavailableCreditStore):
                unsent_reason: str | None = "credit_store_unavailable"
            elif not sender_available(active_settings):
                unsent_reason = "sender_disabled"
            else:
                unsent_reason = None

            if unsent_reason is None:
                announced = announce_pauses(
                    active_settings,
                    active_service,
                    store=active_store,
                    budget_seconds=ANNOUNCE_BUDGET_SECONDS,
                )
                if announced > 0:
                    logger.info("auction_tick.announced pauses=%d", announced)
            else:
                pending = pending_pauses(active_settings, active_service)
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
