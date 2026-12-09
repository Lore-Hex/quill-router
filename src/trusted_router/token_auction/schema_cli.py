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
    return argparse.ArgumentParser(description=__doc__)


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    service: Any | None = None,
    settings_factory: Callable[[], Settings] = Settings,
    service_factory: Callable[..., Any] = build_auction_service,
) -> int:
    logging.basicConfig(level=logging.INFO)
    _parser().parse_args(argv)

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
