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
from trusted_router.storage import create_store
from trusted_router.token_auction.ledger import CreditStore
from trusted_router.token_auction.service import build_auction_service

logger = logging.getLogger(__name__)


def _parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(description=__doc__)


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    store: CreditStore | None = None,
    service: Any | None = None,
    settings_factory: Callable[[], Settings] = Settings,
    service_factory: Callable[..., Any] = build_auction_service,
    store_factory: Callable[..., Any] = create_store,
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

    init_sentry(active_settings)

    if not active_settings.auction_enabled:
        logger.error(
            "auction_schema.disabled TR_AUCTION_ENABLED must be true to apply the exchange schema"
        )
        return 1

    if service is None:
        try:
            active_store: Any = (
                store
                if store is not None
                else store_factory(active_settings, initialize_schema=False)
            )
            active_service = service_factory(active_settings, store=active_store)
        except Exception as exc:
            logger.error("auction_schema.init_failed error_type=%s", type(exc).__name__)
            return 1
    else:
        active_service = service

    try:
        result = active_service.apply_schema()
        payload = json.dumps(
            {
                "added_grades": list(result.added_grades),
                "configured_grades": list(active_service.grades),
                "schema": result.schema,
                "schema_created": result.schema_created,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        logger.info("auction_schema.applied %s", payload)
        return 0
    finally:
        active_service.close()


if __name__ == "__main__":  # pragma: no cover - module entry point
    run_job(main)
