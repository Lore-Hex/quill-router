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
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from trusted_router.config import Settings
from trusted_router.job_exit import run_job
from trusted_router.sentry_config import init_sentry
from trusted_router.storage import configure_store, create_store
from trusted_router.synthetic.fleet import record_heartbeat
from trusted_router.token_auction.ledger import CreditStore
from trusted_router.token_auction.service import TickReport, build_auction_service

logger = logging.getLogger(__name__)

HEARTBEAT_TARGET = "job:auction-tick"
MAX_ALIGN_WAIT_SECONDS = 55.0
DEFAULT_BUDGET_SECONDS = 40.0


def align_wait_seconds(now: datetime) -> float:
    """Seconds to sleep until the next whole UTC minute, or 0.0 to run at once.

    Returns 0.0 when already at second 0 or when waiting would exceed 55 seconds
    (meaning the process started fewer than 5 seconds after the minute boundary).
    """
    utc_now = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    elapsed = utc_now.second + utc_now.microsecond / 1_000_000.0
    if elapsed == 0.0:
        return 0.0
    wait = 60.0 - elapsed
    if wait > MAX_ALIGN_WAIT_SECONDS:
        return 0.0
    return wait


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-align",
        action="store_true",
        help="Run immediately without waiting for the top of the next UTC minute.",
    )
    parser.add_argument(
        "--budget-seconds",
        type=float,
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
    store_factory: Callable[[Settings], Any] = create_store,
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

    init_sentry(active_settings)

    if not active_settings.auction_enabled:
        logger.info("auction_tick.disabled")
        return 0

    if service is None:
        try:
            if store is None:
                built_store = store_factory(active_settings)
                configure_store(built_store)
                active_store: Any = built_store
            else:
                active_store = store
            active_service = service_factory(active_settings, store=active_store)
        except Exception as exc:
            logger.error("auction_tick.init_failed error_type=%s", type(exc).__name__)
            return 1
    else:
        active_service = service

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
            return 1

        heartbeat(HEARTBEAT_TARGET, settings=active_settings)
        return 0
    finally:
        active_service.close()


if __name__ == "__main__":  # pragma: no cover - module entry point
    run_job(main)
