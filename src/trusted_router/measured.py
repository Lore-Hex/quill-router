"""Bounded public measurements. Only tests aggregate the daily samples locally."""

from __future__ import annotations

import logging
import math
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from threading import Lock
from typing import Any

from trusted_router.benchmark_samples import (
    PUBLIC_BENCHMARK_RECENT_MINUTES,
    PUBLIC_BENCHMARK_SAMPLE_LIMIT,
    public_benchmark_samples,
)
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214
from trusted_router.public_analytics_snapshots import (
    current_public_analytics_snapshot,
    log_public_analytics_snapshot_read_failure,
)
from trusted_router.storage import STORE
from trusted_router.storage_models import utcnow
from trusted_router.synthetic.leaderboard import (
    PUBLIC_THROUGHPUT_MIN_TOKENS,
    aggregate_leaderboard,
    current_leaderboard_samples,
)

_TTL_SECONDS = 300
_EVIDENCE_RETRY_SECONDS = 60
logger = logging.getLogger(__name__)
TASK_OUTPUT_TOKENS = 1_000

# Exact catalog relationships, not prefix matches: different releases and
# models with "fast" in their names must not silently join a comparison.
_SPEED_TIERS = {
    DEEPSEEK_FLASH_1214: ("fast", "ultrafast", "ultra", "ultra-chat", "us"),
    "deepseek/deepseek-v4.1-flash": ("fast",),
    "deepseek/deepseek-v4.1-flash-1017": ("fast",),
    "deepseek/deepseek-v4-flash-0731": ("fast",),
    "google/gemma-4-31b-it": ("turbo", "ultra"),
    "meta-llama/llama-3.3-70b-instruct": ("turbo", "fp8-fast"),
    "moonshotai/kimi-k3": ("fast",),
    "moonshotai/kimi-k3.1-pro": ("ultra", "ultrafast", "us"),
    "openai/gpt-6-astra": ("ultrafast",),
    "openai/gpt-6.2-astra": ("ultrafast",),
    "openai/gpt-oss-120b": ("ultra",),
    "z-ai/glm-5.2": ("fast",),
    "z-ai/glm-5.3": ("fast", "ultra-chat"),
    "z-ai/glm-5.3-flash": ("ultra", "ultra-chat"),
}
_TIER_NAMES = {"us": "US", "fp8-fast": "FP8 Fast", "ultra-chat": "Ultra Chat"}
SPEED_VARIANTS = {
    f"{base}-{tier}": (base, _TIER_NAMES.get(tier, tier.title()))
    for base, tiers in _SPEED_TIERS.items() for tier in tiers
}
SPEED_VARIANTS["deepseek/deepseek-v4-1-flash-1017-ultrafast"] = ("deepseek/deepseek-v4.1-flash-1017", "Ultrafast")

# Some historical catalog labels omit the size or revision being compared.
SPEED_MODEL_LABELS = {
    "cerebras/gpt-oss-120b": "GPT-OSS 120B",
    "openai/gpt-oss-120b-ultra": "GPT-OSS 120B Ultra",
    "google/gemma-4-31b-it-ultra": "Gemma 4 31B IT Ultra",
    "deepseek/deepseek-v4.1-flash-1214-ultra-chat": "DeepSeek V4.1 Flash 1214 Ultra Chat",
    "deepseek/deepseek-v4.1-flash-1214-ultra": "DeepSeek V4.1 Flash 1214 Ultra",
    "deepseek/deepseek-v4.1-flash-1214-ultrafast": "DeepSeek V4.1 Flash 1214 Ultra-fast",
    "nvidia/nemotron-3.5-super-vl-120b-a12b": "Nemotron 3.5 Super VL 120B A12B",
}


@dataclass(frozen=True)
class RouteTiming:
    ttft_ms: int | None
    estimated_ttlt_ms: int | None
    tokens_per_second: float | None


def route_timing(measured: Mapping[str, object]) -> RouteTiming:
    """Use the same sample floors and answer length for the picker and provider table."""
    def median(key: str, count: str) -> float | None:
        value = measured.get(key)
        samples = measured.get(count)
        if (
            not isinstance(samples, int)
            or samples < 2
            or isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
            or value <= 0
        ):
            return None
        return float(value)

    ttft = median("p50_ttft_ms", "ttft_sample_count")
    if ttft is None:
        ttft = median("p50_probe_ttft_ms", "probe_ttft_sample_count")
    speed = median("p50_tokens_per_second", "throughput_sample_count")
    # The effective long-probe rate already includes startup. Do not add TTFT.
    estimate = 1000 * TASK_OUTPUT_TOKENS / speed if speed else None
    return RouteTiming(
        ttft_ms=round(ttft) if ttft else None,
        estimated_ttlt_ms=round(estimate) if estimate and math.isfinite(estimate) and estimate >= (ttft or 0) else None,
        tokens_per_second=speed,
    )


def _empty_snapshot() -> dict[str, Any]:
    payload = aggregate_leaderboard([], min_samples=1)
    payload["generated_at"] = utcnow().isoformat().replace("+00:00", "Z")
    return payload


@dataclass(frozen=True)
class _Snapshot:
    expires_at: float
    payload: dict[str, Any]
    refreshed: bool  # False for a placeholder. Published data still needs an age check.


class _SnapshotCache:
    def __init__(self, name: str) -> None:
        self.name = name
        self.window = {"leaderboard_evidence": "7d", "leaderboard_month": "30d"}.get(name)
        self.lock = Lock()
        self.entry: _Snapshot | None = None

    def get(self) -> _Snapshot:
        cached = self.entry
        if cached and time.monotonic() < cached.expires_at:
            return cached

        with self.lock:
            now = time.monotonic()
            cached = self.entry
            if cached and now < cached.expires_at:
                return cached

            expires_at = now + _TTL_SECONDS
            payload = None
            # Only read errors may reuse a historical payload.
            fallback = None if self.window else cached
            try:
                reader = getattr(STORE, "public_analytics_snapshot", None)
                if callable(reader):
                    payload = current_public_analytics_snapshot(self.name, reader=reader)
            except Exception as exc:
                log_public_analytics_snapshot_read_failure(logger, self.name, exc)
                if self.window:
                    fallback = cached
                    expires_at = time.monotonic() + _EVIDENCE_RETRY_SECONDS

            if payload is not None:
                if self.window:
                    payload = {**payload, "window": self.window}
                self.entry = _Snapshot(expires_at, payload, True)
            elif fallback:
                self.entry = _Snapshot(expires_at, fallback.payload, fallback.refreshed)
            else:
                self.entry = _Snapshot(expires_at, self.empty(), False)
            return self.entry

    def empty(self) -> dict[str, Any]:
        payload = _empty_snapshot()
        if self.window:
            payload.update(
                window=self.window,
                data_unavailable=True,
                sample_window_count=0,
                window_label=f"{self.window[:-1]}-day window, awaiting publication",
            )
        return payload


_CACHE = _SnapshotCache("leaderboard")
_EVIDENCE_CACHE = _SnapshotCache("leaderboard_evidence")
_MONTH_CACHE = _SnapshotCache("leaderboard_month")


def measured_snapshot(*, test_mode: bool = False) -> dict[str, Any]:
    if not test_mode:
        return _CACHE.get().payload
    # Bypass the cache so each test sees its own seeded samples.
    try:
        samples = public_benchmark_samples(
            limit=PUBLIC_BENCHMARK_SAMPLE_LIMIT,
            recent_minutes=PUBLIC_BENCHMARK_RECENT_MINUTES,
        )
        payload = aggregate_leaderboard(
            current_leaderboard_samples(samples), min_samples=1, min_throughput_tokens=PUBLIC_THROUGHPUT_MIN_TOKENS,
        )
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


def leaderboard_month_snapshot() -> dict[str, Any]:
    return _MONTH_CACHE.get().payload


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
    return {"provider_row": provider_row, "models": _model_rows(snapshot, provider=provider)}
