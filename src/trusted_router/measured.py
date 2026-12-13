"""Bounded public measurements. Only tests aggregate the daily samples locally."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from threading import Lock
from typing import Any

from trusted_router.benchmark_samples import (
    PUBLIC_BENCHMARK_RECENT_MINUTES,
    PUBLIC_BENCHMARK_SAMPLE_LIMIT,
    public_benchmark_samples,
)
from trusted_router.public_analytics_snapshots import current_public_analytics_snapshot
from trusted_router.storage import STORE
from trusted_router.storage_models import utcnow
from trusted_router.synthetic.leaderboard import aggregate_leaderboard

_TTL_SECONDS = 300
logger = logging.getLogger(__name__)


def _empty_snapshot() -> dict[str, Any]:
    payload = aggregate_leaderboard([], min_samples=1)
    payload["generated_at"] = utcnow().isoformat().replace("+00:00", "Z")
    return payload


@dataclass(frozen=True)
class _Snapshot:
    cached_at: float
    payload: dict[str, Any]
    refreshed: bool  # False for a stale payload or a cold-start placeholder.


class _SnapshotCache:
    def __init__(self, name: str) -> None:
        self.name = name
        self.lock = Lock()
        self.entry: _Snapshot | None = None

    def get(self) -> _Snapshot:
        cached = self.entry
        if cached and time.monotonic() - cached.cached_at < _TTL_SECONDS:
            return cached

        with self.lock:
            now = time.monotonic()
            cached = self.entry
            if cached and now - cached.cached_at < _TTL_SECONDS:
                return cached

            payload = None
            try:
                reader = getattr(STORE, "public_analytics_snapshot", None)
                if callable(reader):
                    payload = current_public_analytics_snapshot(self.name, reader=reader)
            except Exception as exc:
                logger.warning(
                    "Measured analytics refresh failed for %s; serving %s snapshot (%s)",
                    self.name,
                    "stale" if cached else "empty",
                    type(exc).__name__,
                )

            # Cache failures too so an outage cannot turn page traffic into retries.
            if payload is not None:
                if self.name == "leaderboard_evidence":
                    payload = {**payload, "window": "7d"}
                self.entry = _Snapshot(now, payload, True)
            else:
                self.entry = _Snapshot(now, cached.payload if cached else self.empty(), False)
            return self.entry

    def empty(self) -> dict[str, Any]:
        payload = _empty_snapshot()
        if self.name == "leaderboard_evidence":
            payload.update(
                window="7d",
                sample_limit=PUBLIC_BENCHMARK_SAMPLE_LIMIT,
                sample_window_count=0,
                window_label="7-day evidence sample, awaiting publication",
            )
        return payload


_CACHE = _SnapshotCache("leaderboard")
_EVIDENCE_CACHE = _SnapshotCache("leaderboard_evidence")


def measured_snapshot(*, test_mode: bool = False) -> dict[str, Any]:
    if not test_mode:
        return _CACHE.get().payload
    # Bypass the cache so each test sees its own seeded samples.
    samples = public_benchmark_samples(
        limit=PUBLIC_BENCHMARK_SAMPLE_LIMIT,
        recent_minutes=PUBLIC_BENCHMARK_RECENT_MINUTES,
    )
    payload = aggregate_leaderboard(samples, min_samples=1)
    payload["generated_at"] = utcnow().isoformat().replace("+00:00", "Z")
    return payload


def leaderboard_evidence_snapshot(*, test_mode: bool = False) -> dict[str, Any]:
    """The weekly leaderboard can serve stale data or a warming notice."""
    return _EVIDENCE_CACHE.empty() if test_mode else _EVIDENCE_CACHE.get().payload


def performance_snapshot(*, test_mode: bool = False) -> tuple[dict[str, Any], str]:
    """Select one complete window, even if it has no rows for a given model."""
    if not test_mode:
        cached = _EVIDENCE_CACHE.get()
        if cached.refreshed:
            # A snapshot near the age limit can expire before the cache TTL.
            weekly = current_public_analytics_snapshot(
                "leaderboard_evidence", reader=lambda _: cached.payload
            )
            if weekly is not None:
                return weekly, "7d"
    return measured_snapshot(test_mode=test_mode), "24h"


def measured_for_model(model_id: str, *, test_mode: bool = False) -> list[dict[str, Any]]:
    snapshot = measured_snapshot(test_mode=test_mode)
    return [row for row in snapshot["models"] if row["model"] == model_id]


def measured_for_provider(provider: str, *, test_mode: bool = False) -> dict[str, Any]:
    snapshot = measured_snapshot(test_mode=test_mode)
    provider_row = next(
        (row for row in snapshot["providers"] if row["provider"] == provider), None
    )
    models = [row for row in snapshot["models"] if row["provider"] == provider]
    return {"provider_row": provider_row, "models": models}
