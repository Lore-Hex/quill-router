#!/usr/bin/env python3
"""Apply the token-auction PostgreSQL schema and seed configured grades."""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Callable
from typing import Any

from trusted_router.config import Settings
from trusted_router.job_exit import run_job
from trusted_router.sentry_config import init_sentry
from trusted_router.token_auction.service import (
    _innermost_frame_location,
    build_auction_service,
)

# Name the logger literally so running this module with python -m does not log under __main__.
logger = logging.getLogger("trusted_router.token_auction.schema_cli")


class _UnusedCreditStore:
    """CreditStore stand-in for schema_cli, which never connects to the credit store."""

    def debit_workspace_guarded(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        remember_refusal: bool = False,
    ) -> str:
        _ = (workspace_id, amount_microdollars, event_id, kind, remember_refusal)
        raise RuntimeError("schema_cli does not use a credit store")

    def credit_workspace_once(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool:
        _ = (workspace_id, amount_microdollars, event_id)
        raise RuntimeError("schema_cli does not use a credit store")

    def get_pool_book_mark(self, book_id: str) -> int | None:
        _ = book_id
        raise RuntimeError("schema_cli does not use a credit store")

    def put_pool_book_mark(self, book_id: str, mark: int) -> None:
        _ = (book_id, mark)
        raise RuntimeError("schema_cli does not use a credit store")

    def get_pool_rounds_paused(self) -> bool:
        raise RuntimeError("schema_cli does not use a credit store")

    def put_pool_rounds_paused(self, paused: bool) -> None:
        _ = paused
        raise RuntimeError("schema_cli does not use a credit store")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--minute-tape-index-only", action="store_true",
                        help="Build only the public history indexes, without blocking auction writes.")
    modes.add_argument("--provider-cooldowns-only", action="store_true",
                       help="Enable timed Pool holds after the compatible readers are deployed.")
    return parser


def _build_minute_tape_index(service: Any) -> None:
    # This one-shot job owns its pool; the session is discarded at exit. A
    # concurrent index build cannot run inside a PostgreSQL transaction.
    with service.book_pool.connection() as conn:
        conn.autocommit = True
        conn.execute("SET lock_timeout = '2s'")
        conn.execute("SET statement_timeout = '180s'")
        conn.execute(
            """CREATE INDEX CONCURRENTLY IF NOT EXISTS auction_events_minute_tape
               ON auction_events (grade, at DESC) INCLUDE (clear_id)
               WHERE kind = 'round_cleared' AND NOT (detail ? 'solo')"""
        )
        conn.execute(
            """CREATE INDEX CONCURRENTLY IF NOT EXISTS auction_events_matched_minute
               ON auction_events (grade, at DESC) INCLUDE (clear_id)
               WHERE kind = 'round_cleared' AND NOT (detail ? 'solo') AND NOT (detail @> '{"volume":0}')"""
        )
        for name in ("auction_events_minute_tape", "auction_events_matched_minute"):
            ready = conn.execute(
                """SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)
                   AND indrelid = to_regclass('auction_events')""", [name]
            ).fetchone()
            if not ready or not ready[0]:
                raise RuntimeError(f"minute tape index {name} is invalid")


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    service: Any | None = None,
    settings_factory: Callable[[], Settings] = Settings,
    service_factory: Callable[..., Any] = build_auction_service,
) -> int:
    logging.basicConfig(level=logging.INFO)
    args = _parser().parse_args(argv)

    if settings is None:
        try:
            active_settings = settings_factory()
        except Exception as exc:
            logger.error("auction_schema.settings_error error_type=%s", type(exc).__name__)
            return 1
    else:
        active_settings = settings

    try:
        if not active_settings.auction_enabled:
            logger.error(
                "auction_schema.disabled TR_AUCTION_ENABLED must be true to apply the exchange schema"
            )
            return 1
        if not (active_settings.auction_database_url or "").strip():
            logger.error("auction_schema.config_error reason=missing_database_url")
            return 1
        init_sentry(active_settings)
    except Exception as exc:
        logger.error(
            "auction_schema.failed error_type=%s where=%s",
            type(exc).__name__,
            _innermost_frame_location(exc),
        )
        return 1

    if service is None:
        try:
            active_service = service_factory(active_settings, store=_UnusedCreditStore())
        except Exception as exc:
            logger.error(
                "auction_schema.init_failed error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            return 1
    else:
        active_service = service

    exit_code = 0
    try:
        if args.minute_tape_index_only:
            _build_minute_tape_index(active_service)
            logger.info("auction_schema.minute_tape_index_ready")
        elif args.provider_cooldowns_only:
            with active_service.book_pool.connection() as conn:
                conn.autocommit = True
                conn.execute("SET lock_timeout = '2s'")
                conn.execute("SET statement_timeout = '180s'")
                conn.execute("ALTER TABLE auction_overload_pauses ADD COLUMN IF NOT EXISTS cooldown_until timestamptz")
                conn.execute(
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS auction_pool_cooldown_until "
                    "ON auction_overload_pauses (cooldown_until) WHERE cooldown_until IS NOT NULL"
                )
                valid = conn.execute(
                    """SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass('auction_pool_cooldown_until')
                       AND indrelid = to_regclass('auction_overload_pauses')"""
                ).fetchone()
                if not valid or not valid[0]:
                    raise RuntimeError("provider cooldown index is invalid")
            logger.info("auction_schema.provider_cooldowns_ready")
        else:
            result = active_service.apply_schema()
            payload = json.dumps(
                {
                    "added_grades": list(result.added_grades),
                    "book_id": result.book_id,
                    "configured_grades": list(active_service.grades),
                    "schema": result.schema,
                    "schema_created": result.schema_created,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            logger.info("auction_schema.applied %s", payload)
    except Exception as exc:
        logger.error(
            "auction_schema.failed error_type=%s where=%s",
            type(exc).__name__,
            _innermost_frame_location(exc),
        )
        exit_code = 1
    finally:
        try:
            active_service.close()
        except Exception as exc:
            logger.error(
                "auction_schema.close_failed error_type=%s where=%s",
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            exit_code = 1
    return exit_code


if __name__ == "__main__":  # pragma: no cover - module entry point
    run_job(main)
