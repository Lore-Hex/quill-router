"""Anonymous minute-auction tape. The static market page needs no exchange credentials."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from trusted_router.config import Settings

Book = Literal["advanced", "professional", "efficient", "advanced-open", "professional-open", "efficient-open"]


def _snapshot(settings: Settings, book: Book, end: datetime) -> JSONResponse:
    from trusted_router import pool_portal

    rows = pool_portal.pool_exchange(settings).views.minute_history(book, end=end)
    # One slot per completed UTC minute, oldest first. Never fill a missing
    # round with today's index (or with the index of a neighbouring round).
    start = end - timedelta(days=1)
    indexes: list[int | None] = [None] * 1440
    for row in rows:
        slot = (row.cleared_at - start) // timedelta(minutes=1)
        if 0 <= slot < len(indexes):
            indexes[slot] = row.index_level
    return JSONResponse(
        {
            "book": book,
            "end_exclusive": pool_portal.format_iso_utc(end),
            "window_minutes": 1440,
            "index_by_minute": indexes,
            "price_unit": "microdollars_per_billion_weighted_tokens",
            "rounds_recorded": len(rows),
            "latest_round_at": pool_portal.format_iso_utc(rows[0].cleared_at) if rows else None,
            "trades": [
                {
                    "at": pool_portal.format_iso_utc(row.cleared_at),
                    "price": row.price,
                    "index": row.index_level,
                }
                for row in rows if row.volume > 0 and row.price is not None
            ],
        },
        headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=30"},
    )


def register_pool_prices(app: FastAPI, settings: Settings) -> None:
    # Single flight per book per instance; arbitrary URLs cannot grow the cache.
    lock = threading.Lock()
    cache: dict[Book, tuple[datetime, float, JSONResponse]] = {}
    unavailable = JSONResponse(
        {"detail": "Pool price history is temporarily unavailable"}, status_code=503,
        headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store", "Retry-After": "10"},
    )

    @app.get("/v1/pool/prices")
    def pool_prices(book: Book = "advanced") -> JSONResponse:
        """Scheduled clearing prices and their contemporaneous grade indexes, newest first."""
        if not settings.auction_enabled or book not in settings.auction_grade_list:
            return unavailable

        from trusted_router import pool_portal

        # A stalled exchange must not occupy the whole web thread pool with
        # readers waiting to refresh the same public snapshot.
        if not lock.acquire(timeout=0.25):
            return unavailable
        try:
            end = datetime.now(UTC).replace(second=0, microsecond=0)
            cached = cache.get(book)
            if cached and cached[0] == end and time.monotonic() < cached[1]:
                return cached[2]
            try:
                result = pool_portal.call_exchange(lambda: _snapshot(settings, book, end))
            except pool_portal.PoolUnavailableError:
                result = unavailable
            cache[book] = (end, time.monotonic() + (10 if result is unavailable else 60), result)
            return result
        finally:
            lock.release()
