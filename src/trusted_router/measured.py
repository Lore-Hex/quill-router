"""Bounded public measurements. Only tests aggregate the daily samples locally."""

from __future__ import annotations

import logging
import sys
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
    refreshed: bool  # False for a placeholder. Published data still needs an age check.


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
            fallback = cached
            try:
                reader = getattr(STORE, "public_analytics_snapshot", None)
                if callable(reader):
                    payload = current_public_analytics_snapshot(self.name, reader=reader)
                # A successful read without current evidence means publication
                # is warming. Only read errors may reuse the weekly payload.
                if self.name == "leaderboard_evidence":
                    fallback = None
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
            elif fallback:
                self.entry = _Snapshot(now, fallback.payload, fallback.refreshed)
            else:
                self.entry = _Snapshot(now, self.empty(), False)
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
    try:
        samples = public_benchmark_samples(
            limit=PUBLIC_BENCHMARK_SAMPLE_LIMIT,
            recent_minutes=PUBLIC_BENCHMARK_RECENT_MINUTES,
        )
        payload = aggregate_leaderboard(samples, min_samples=1)
    except Exception as exc:
        cached = _CACHE.entry
        logger.warning(
            "Measured analytics refresh failed; serving %s snapshot (%s)",
            "stale" if cached else "empty", type(exc).__name__,
        )
        return cached.payload if cached else _empty_snapshot()
    payload["generated_at"] = utcnow().isoformat().replace("+00:00", "Z")
    return payload


def leaderboard_evidence_snapshot(*, test_mode: bool = False) -> dict[str, Any]:
    """The weekly leaderboard can serve stale data or a warming notice."""
    return _EVIDENCE_CACHE.empty() if test_mode else _EVIDENCE_CACHE.get().payload


def _valid_model_row(row: dict[str, Any]) -> bool:
    for key in ("model", "provider"):
        if not isinstance(row.get(key), str) or not row[key].strip():
            return False
    for key in ("sample_count", "throughput_sample_count", "ttft_sample_count", "excluded_count"):
        count = row.get(key, 0)
        if type(count) is not int or count < 0:
            return False
    for key in (
        "p50_tokens_per_second",
        "p50_completion_ms",
        "p95_completion_ms",
        "p50_completion_output_tokens",
        "p50_ttft_ms",
        "p95_ttft_ms",
        "uptime",
        "completion_rate",
        "provider_availability",
        "availability_within_deadline",
        "capacity_acceptance_rate",
    ):
        value = row.get(key)
        if value is None:
            continue
        # Chart arithmetic must be able to represent the value as a finite float.
        if type(value) not in (int, float) or not 0 <= value <= sys.float_info.max:
            return False
    return all(isinstance(row.get(key, {}), dict) for key in ("errors", "failure_owners", "excluded_reasons"))


def _model_rows(
    snapshot: dict[str, Any], *, model: str | None = None, provider: str | None = None,
) -> list[dict[str, Any]]:
    rows = snapshot.get("models")
    if not isinstance(rows, list):
        return []
    return [
        row for row in rows
        if isinstance(row, dict)
        and (model is None or row.get("model") == model)
        and (provider is None or row.get("provider") == provider)
        and _valid_model_row(row)
    ]


def validated_model_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Ignore broken model rows without mutating a shared leaderboard payload."""
    rows = _model_rows(snapshot)
    return snapshot if rows == snapshot.get("models") else {**snapshot, "models": rows}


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
                return validated_model_snapshot(weekly), "7d"
    return validated_model_snapshot(measured_snapshot(test_mode=test_mode)), "24h"


def measured_for_model(model_id: str, *, test_mode: bool = False) -> list[dict[str, Any]]:
    snapshot = measured_snapshot(test_mode=test_mode)
    return _model_rows(snapshot, model=model_id)


def measured_for_provider(provider: str, *, test_mode: bool = False) -> dict[str, Any]:
    snapshot = measured_snapshot(test_mode=test_mode)
    provider_row = next(
        (row for row in snapshot["providers"] if row["provider"] == provider), None
    )
    models = _model_rows(snapshot, provider=provider)
    return {"provider_row": provider_row, "models": models}
