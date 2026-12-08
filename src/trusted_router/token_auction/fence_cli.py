#!/usr/bin/env python3
"""Inspect, stop, clear, pause, or resume the token-auction exchange fence.

Runs one operator sub-command (``status``, ``stop``, ``clear --ledger-mark N``,
``pause``, or ``resume``) against the exchange database and credit store. Never
runs a market tick, never records a heartbeat, and never sends email.
"""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from trusted_router.config import Settings
from trusted_router.job_exit import run_job
from trusted_router.sentry_config import init_sentry
from trusted_router.token_auction.book import BookStopped, RestingOrders
from trusted_router.token_auction.fence import (
    BookMarkUnavailable,
    ClearRefused,
    FenceState,
    _error_type_name,
)
from trusted_router.token_auction.service import (
    _innermost_frame_location,
    _UnavailableCreditStore,
    build_auction_service,
)

# Name the logger literally so running this module with python -m does not log under __main__.
logger = logging.getLogger("trusted_router.token_auction.fence_cli")


def _parse_ledger_mark(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a non-negative whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError("must be a non-negative whole number")
    return value


def _rfc3339_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    utc_value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return utc_value.isoformat().replace("+00:00", "Z")


def status_payload(
    *,
    book_id: str,
    state: FenceState,
    ledger_mark: int | None,
    resting: tuple[RestingOrders, ...] | None,
    rounds_paused: bool | None = None,
) -> dict[str, Any]:
    """Build the JSON object logged by ``auction_fence.status``."""
    return {
        "book_id": book_id,
        "book_mark": state.mark,
        "ledger_mark": ledger_mark,
        "rounds_paused": rounds_paused,
        "verified_at": _rfc3339_utc(state.verified_at),
        "stopped_at": _rfc3339_utc(state.stopped_at),
        "stop_reason": state.stop_reason or None,
        "stop_ledger_mark": state.stop_ledger_mark,
        "resting": (
            None
            if resting is None
            else [
                {
                    "grade": entry.grade,
                    "open_orders": entry.open_orders,
                    "open_quantity": entry.open_quantity,
                    "pending_orders": entry.pending_orders,
                }
                for entry in resting
            ]
        ),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status", help="Print the current fence state and resting counts.")
    subparsers.add_parser(
        "stop",
        help="Stop the exchange book and place the credit store mark ahead of it.",
    )
    clear_parser = subparsers.add_parser(
        "clear",
        help="Clear a stop after reconciliation by naming the stop's credit store mark.",
    )
    clear_parser.add_argument(
        "--ledger-mark",
        type=_parse_ledger_mark,
        required=True,
        help="The stop_ledger_mark recorded on the stopped book.",
    )
    subparsers.add_parser(
        "pause",
        help="Pause Pool rounds in the credit store.",
    )
    subparsers.add_parser(
        "resume",
        help="Resume Pool rounds in the credit store.",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    store: Any | None = None,
    service: Any | None = None,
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
            logger.error("auction_fence.settings_error error_type=%s", type(exc).__name__)
            return 1
    else:
        active_settings = settings

    try:
        if not active_settings.auction_enabled:
            logger.error(
                "auction_fence.disabled TR_AUCTION_ENABLED must be true to inspect or change the fence"
            )
            return 1
        if not (active_settings.auction_database_url or "").strip():
            logger.error("auction_fence.config_error reason=missing_database_url")
            return 1
        init_sentry(active_settings)
    except Exception as exc:
        logger.error(
            "auction_fence.failed error_type=%s where=%s",
            type(exc).__name__,
            _innermost_frame_location(exc),
        )
        return 1

    built_store: Any | None = None
    if service is None:
        if store is None:
            try:
                from trusted_router.storage import create_store

                resolved_store_factory = create_store if store_factory is None else store_factory
                built_store = resolved_store_factory(active_settings, initialize_schema=False)
                active_store: Any = built_store
            except Exception as exc:
                store_error_type = type(exc).__name__
                logger.error(
                    "auction_fence.credit_store_unavailable error_type=%s",
                    store_error_type,
                )
                active_store = _UnavailableCreditStore(store_error_type)
        else:
            active_store = store
        try:
            active_service = service_factory(active_settings, store=active_store)
        except Exception as exc:
            logger.error(
                "auction_fence.init_failed error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            close_store = getattr(built_store, "close", None)
            if callable(close_store):
                try:
                    close_store()
                except Exception as close_exc:
                    logger.error(
                        "auction_fence.store_close_failed error_type=%s where=%s",
                        type(close_exc).__name__,
                        _innermost_frame_location(close_exc),
                    )
            return 1
    else:
        active_service = service

    exit_code = 0
    switch_written = False
    try:
        fence = active_service.fence
        mark_error_logged = False

        if args.command == "stop":
            try:
                fence.stop()
            except BookMarkUnavailable as exc:
                logger.error("auction_fence.mark_unavailable error_type=%s", exc.error_type)
                mark_error_logged = True
                exit_code = 1
        elif args.command == "clear":
            try:
                fence.clear(ledger_mark=args.ledger_mark)
            except ClearRefused as exc:
                logger.error("auction_fence.clear_refused reason=%s", exc.reason)
                exit_code = 1
            except BookMarkUnavailable as exc:
                logger.error("auction_fence.mark_unavailable error_type=%s", exc.error_type)
                mark_error_logged = True
                exit_code = 1
        elif args.command == "pause":
            try:
                fence.set_paused(True)
            except BookMarkUnavailable as exc:
                logger.error("auction_fence.mark_unavailable error_type=%s", exc.error_type)
                mark_error_logged = True
                exit_code = 1
            else:
                switch_written = True
                logger.info("auction_fence.rounds_paused")
        elif args.command == "resume":
            try:
                fence.set_paused(False)
            except BookMarkUnavailable as exc:
                logger.error("auction_fence.mark_unavailable error_type=%s", exc.error_type)
                mark_error_logged = True
                exit_code = 1
            else:
                switch_written = True
                logger.info("auction_fence.rounds_resumed")

        state = fence.state()
        book = active_service.book
        book_id = book.book_id()
        try:
            ledger_mark = fence.ledger_mark()
        except Exception as exc:
            ledger_mark = None
            if not switch_written:
                exit_code = 1
            if not mark_error_logged:
                logger.error(
                    "auction_fence.mark_unavailable error_type=%s",
                    _error_type_name(exc),
                )
                mark_error_logged = True
        try:
            rounds_paused: bool | None = fence.paused()
        except Exception as exc:
            rounds_paused = None
            if not switch_written:
                exit_code = 1
            if not mark_error_logged:
                logger.error(
                    "auction_fence.mark_unavailable error_type=%s",
                    _error_type_name(exc),
                )
                mark_error_logged = True
        try:
            resting: tuple[RestingOrders, ...] | None = book.resting_orders()
        except Exception as exc:
            resting = None
            if not switch_written:
                exit_code = 1
            logger.error(
                "auction_fence.resting_unavailable error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )

        payload = json.dumps(
            status_payload(
                book_id=book_id,
                state=state,
                ledger_mark=ledger_mark,
                resting=resting,
                rounds_paused=rounds_paused,
            ),
            sort_keys=True,
            separators=(",", ":"),
        )
        logger.info("auction_fence.status %s", payload)
    except BookStopped as exc:
        if exc.reason != "missing":
            logger.error(
                "auction_fence.failed error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
        if not switch_written:
            exit_code = 1
    except Exception as exc:
        logger.error(
            "auction_fence.failed error_type=%s where=%s",
            type(exc).__name__,
            _innermost_frame_location(exc),
        )
        if not switch_written:
            exit_code = 1
    finally:
        try:
            active_service.close()
        except Exception as exc:
            logger.error(
                "auction_fence.close_failed error_type=%s where=%s",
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
                    "auction_fence.store_close_failed error_type=%s where=%s",
                    type(exc).__name__,
                    _innermost_frame_location(exc),
                )
                exit_code = 1
    return exit_code


if __name__ == "__main__":  # pragma: no cover - module entry point
    run_job(main)
