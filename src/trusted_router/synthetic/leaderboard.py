"""Aggregate ProviderBenchmarkSamples into leaderboard statistics.

Pure, store-agnostic aggregation: given a window of samples (organic
production traffic + synthetic rotation-probe samples, combined — the `source`
field is internal-only and intentionally NOT surfaced here), compute per-model
and per-provider performance: p50/p95 TTFT and TTFB, median throughput,
uptime %, error rate, and sample counts.

This is the data layer behind the public ``/leaderboard`` page and the per-model
performance subpages. The page builds it from a recent window of samples behind
the same short cache the status page uses, so there is no per-view store read.
(A future scale optimization can precompute these as ClickHouse rollups; the
aggregation here is the reusable core either way.)
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from trusted_router.provider_contracts import PEANUT_ID
from trusted_router.provider_reliability import (
    FailureOwner,
    classify_provider_failure,
    model_deadlines,
    public_failure_label,
)
from trusted_router.public_analytics_snapshots import snapshot_time_utc
from trusted_router.storage_models import ProviderBenchmarkSample

# Match the minimum output already required to use a timed probe in the picker.
PUBLIC_THROUGHPUT_MIN_TOKENS = 128

# GCP release 51795894404 finished restoring canonical traffic at this point.
# The earlier two-RPC path is not comparable to the combined opening.
PEANUT_CUTOVER = datetime(2026, 12, 25, 16, 33, 38, tzinfo=UTC)


def current_leaderboard_samples(samples: Iterable[ProviderBenchmarkSample]) -> list[ProviderBenchmarkSample]:
    """Scope both public windows to the serving generation, never the outcome."""
    current = []
    for sample in samples:
        if sample.model == PEANUT_ID and sample.provider in {"hixtube", "trustedrouter"}:
            observed = snapshot_time_utc(sample.created_at)
            if observed is None or observed < PEANUT_CUTOVER:
                continue
        current.append(sample)
    return current


def _public_reasons(reasons: Counter[str]) -> Counter[str]:
    # Published as-is on /leaderboard; a provider-account funding type
    # becomes the neutral account label (provider_reliability).
    public: Counter[str] = Counter()
    for label, count in reasons.items():
        public[public_failure_label(label)] += count
    return public


def _percentile(values: Sequence[int], percentile: int) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    # Nearest-rank: smallest value at or above the percentile position.
    rank = max(1, -(-percentile * len(ordered) // 100))  # ceil(p*n/100)
    return ordered[min(rank, len(ordered)) - 1]


def _median_float(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def _effective_throughput(sample: ProviderBenchmarkSample) -> tuple[float | None, int | None]:
    """Return the output rate and the elapsed time used to compute it.

    Rows written before the metric correction stored post-first-chunk delivery
    speed, which can be wildly inflated when an upstream buffers SSE events.
    Only rates derived from reported tokens and total time at read time
    qualify for completion statistics. Keep stored speeds for legacy rows.
    """
    if (
        sample.output_tokens > 0
        and sample.elapsed_milliseconds is not None
        and sample.elapsed_milliseconds > 0
    ):
        return sample.output_tokens * 1000 / sample.elapsed_milliseconds, sample.elapsed_milliseconds
    if sample.speed_tokens_per_second is not None and sample.speed_tokens_per_second > 0:
        return sample.speed_tokens_per_second, None
    return None, None


@dataclass
class ProviderModelStats:
    provider: str
    model: str
    sample_count: int = 0
    success_count: int = 0
    error_count: int = 0
    effective_attempt_count: int = 0
    effective_success_count: int = 0
    excluded_count: int = 0
    provider_sample_count: int = 0
    provider_success_count: int = 0
    deadline_sample_count: int = 0
    within_deadline_count: int = 0
    capacity_attempt_count: int = 0
    capacity_rejection_count: int = 0
    ttft_sample_count: int = 0
    throughput_sample_count: int = 0
    short_throughput_sample_count: int = 0
    rank: int | None = None
    rank_eligible: bool = False
    p50_ttft_ms: int | None = None
    p95_ttft_ms: int | None = None
    p50_ttfb_ms: int | None = None
    p95_ttfb_ms: int | None = None
    p50_tokens_per_second: float | None = None
    p50_completion_ms: float | None = None
    p95_completion_ms: int | None = None
    p50_completion_output_tokens: float | None = None
    last_seen: str | None = None
    errors: Counter[str] = field(default_factory=Counter)
    excluded_reasons: Counter[str] = field(default_factory=Counter)
    failure_owners: Counter[str] = field(default_factory=Counter)
    failure_classes: Counter[str] = field(default_factory=Counter)

    @property
    def uptime(self) -> float:
        return self.success_count / self.sample_count if self.sample_count else 0.0

    @property
    def error_rate(self) -> float:
        return self.error_count / self.sample_count if self.sample_count else 0.0

    @property
    def provider_availability(self) -> float:
        return (
            self.provider_success_count / self.provider_sample_count
            if self.provider_sample_count
            else 0.0
        )

    @property
    def completion_rate(self) -> float:
        return (
            self.effective_success_count / self.effective_attempt_count
            if self.effective_attempt_count
            else 0.0
        )

    @property
    def availability_within_deadline(self) -> float:
        return (
            self.within_deadline_count / self.deadline_sample_count
            if self.deadline_sample_count
            else 0.0
        )

    @property
    def capacity_acceptance_rate(self) -> float:
        return (
            1 - self.capacity_rejection_count / self.capacity_attempt_count
            if self.capacity_attempt_count
            else 0.0
        )

    @property
    def top_error(self) -> str | None:
        common = self.errors.most_common(1)
        return common[0][0] if common else None

    @property
    def top_excluded(self) -> str | None:
        common = _public_reasons(self.excluded_reasons).most_common(1)
        return common[0][0] if common else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "sample_count": self.sample_count,
            "uptime": round(self.uptime, 4) if self.sample_count else None,
            "error_rate": round(self.error_rate, 4),
            "effective_attempt_count": self.effective_attempt_count,
            "completion_rate": (
                round(self.completion_rate, 4) if self.effective_attempt_count else None
            ),
            "provider_sample_count": self.provider_sample_count,
            "provider_availability": (
                round(self.provider_availability, 4) if self.provider_sample_count else None
            ),
            "deadline_sample_count": self.deadline_sample_count,
            "availability_within_deadline": (
                round(self.availability_within_deadline, 4) if self.deadline_sample_count else None
            ),
            "first_token_deadline_ms": int(
                model_deadlines(self.model, provider=self.provider).first_token_seconds * 1000
            ),
            "capacity_attempt_count": self.capacity_attempt_count,
            "capacity_acceptance_rate": (
                round(self.capacity_acceptance_rate, 4) if self.capacity_attempt_count else None
            ),
            "excluded_count": self.excluded_count,
            "ttft_sample_count": self.ttft_sample_count,
            "throughput_sample_count": self.throughput_sample_count,
            "short_throughput_sample_count": self.short_throughput_sample_count,
            "rank": self.rank,
            "rank_eligible": self.rank_eligible,
            "top_error": self.top_error,
            "top_excluded": self.top_excluded,
            "errors": dict(self.errors),
            "excluded_reasons": dict(_public_reasons(self.excluded_reasons)),
            "failure_owners": dict(self.failure_owners),
            "failure_classes": dict(self.failure_classes),
            "p50_ttft_ms": self.p50_ttft_ms,
            "p95_ttft_ms": self.p95_ttft_ms,
            "p50_ttfb_ms": self.p50_ttfb_ms,
            "p95_ttfb_ms": self.p95_ttfb_ms,
            "p50_completion_ms": self.p50_completion_ms,
            "p95_completion_ms": self.p95_completion_ms,
            "p50_completion_output_tokens": self.p50_completion_output_tokens,
            "p50_tokens_per_second": (
                round(self.p50_tokens_per_second, 2)
                if self.p50_tokens_per_second is not None
                else None
            ),
            "last_seen": self.last_seen,
        }


@dataclass
class ProviderStats:
    provider: str
    model_count: int = 0
    sample_count: int = 0
    success_count: int = 0
    error_count: int = 0
    effective_attempt_count: int = 0
    effective_success_count: int = 0
    excluded_count: int = 0
    provider_sample_count: int = 0
    provider_success_count: int = 0
    deadline_sample_count: int = 0
    within_deadline_count: int = 0
    capacity_attempt_count: int = 0
    capacity_rejection_count: int = 0
    ttft_sample_count: int = 0
    throughput_sample_count: int = 0
    short_throughput_sample_count: int = 0
    rank: int | None = None
    rank_eligible: bool = False
    p50_ttft_ms: int | None = None
    p95_ttft_ms: int | None = None
    p50_ttfb_ms: int | None = None
    p95_ttfb_ms: int | None = None
    p50_tokens_per_second: float | None = None
    errors: Counter[str] = field(default_factory=Counter)
    excluded_reasons: Counter[str] = field(default_factory=Counter)
    failure_owners: Counter[str] = field(default_factory=Counter)
    failure_classes: Counter[str] = field(default_factory=Counter)

    @property
    def uptime(self) -> float:
        return self.success_count / self.sample_count if self.sample_count else 0.0

    @property
    def error_rate(self) -> float:
        return self.error_count / self.sample_count if self.sample_count else 0.0

    @property
    def provider_availability(self) -> float:
        return (
            self.provider_success_count / self.provider_sample_count
            if self.provider_sample_count
            else 0.0
        )

    @property
    def completion_rate(self) -> float:
        return (
            self.effective_success_count / self.effective_attempt_count
            if self.effective_attempt_count
            else 0.0
        )

    @property
    def availability_within_deadline(self) -> float:
        return (
            self.within_deadline_count / self.deadline_sample_count
            if self.deadline_sample_count
            else 0.0
        )

    @property
    def capacity_acceptance_rate(self) -> float:
        return (
            1 - self.capacity_rejection_count / self.capacity_attempt_count
            if self.capacity_attempt_count
            else 0.0
        )

    @property
    def top_error(self) -> str | None:
        common = self.errors.most_common(1)
        return common[0][0] if common else None

    @property
    def top_excluded(self) -> str | None:
        common = _public_reasons(self.excluded_reasons).most_common(1)
        return common[0][0] if common else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model_count": self.model_count,
            "sample_count": self.sample_count,
            "uptime": round(self.uptime, 4) if self.sample_count else None,
            "error_rate": round(self.error_rate, 4),
            "effective_attempt_count": self.effective_attempt_count,
            "completion_rate": (
                round(self.completion_rate, 4) if self.effective_attempt_count else None
            ),
            "provider_sample_count": self.provider_sample_count,
            "provider_availability": (
                round(self.provider_availability, 4) if self.provider_sample_count else None
            ),
            "deadline_sample_count": self.deadline_sample_count,
            "availability_within_deadline": (
                round(self.availability_within_deadline, 4) if self.deadline_sample_count else None
            ),
            "capacity_attempt_count": self.capacity_attempt_count,
            "capacity_acceptance_rate": (
                round(self.capacity_acceptance_rate, 4) if self.capacity_attempt_count else None
            ),
            "excluded_count": self.excluded_count,
            "ttft_sample_count": self.ttft_sample_count,
            "throughput_sample_count": self.throughput_sample_count,
            "short_throughput_sample_count": self.short_throughput_sample_count,
            "rank": self.rank,
            "rank_eligible": self.rank_eligible,
            "top_error": self.top_error,
            "top_excluded": self.top_excluded,
            "errors": dict(self.errors),
            "excluded_reasons": dict(_public_reasons(self.excluded_reasons)),
            "failure_owners": dict(self.failure_owners),
            "failure_classes": dict(self.failure_classes),
            "p50_ttft_ms": self.p50_ttft_ms,
            "p95_ttft_ms": self.p95_ttft_ms,
            "p50_ttfb_ms": self.p50_ttfb_ms,
            "p95_ttfb_ms": self.p95_ttfb_ms,
            "p50_tokens_per_second": (
                round(self.p50_tokens_per_second, 2)
                if self.p50_tokens_per_second is not None
                else None
            ),
        }


def _sort_key(p50_ttft_ms: int | None) -> tuple[int, int]:
    # Fastest measured TTFT first; un-measured (None) sinks to the bottom.
    return (0 if p50_ttft_ms is not None else 1, p50_ttft_ms or 0)


@dataclass(frozen=True)
class SuccessfulStarts:
    """Ordinary successes for one route, never sustained probes or failures."""

    provider: str
    model: str
    created_at: str
    ordinary_successes: int
    ttft: list[int]
    ttfb: list[int]


def aggregate_leaderboard(
    samples: Iterable[ProviderBenchmarkSample | SuccessfulStarts],
    *,
    min_samples: int = 1,
    model_rank_min_samples: int = 1,
    provider_rank_min_samples: int = 1,
    rank_min_ttft_samples: int = 1,
    min_throughput_tokens: int = 0,
) -> dict[str, Any]:
    """Aggregate samples into ranked per-model and per-provider stats.

    Models/providers with fewer than ``min_samples`` are excluded from the
    ranked lists (callers surface a "limited data" note for thin coverage).
    A positive output floor requires timed completions. Keep shorter replies
    visible without mixing their startup costs into sustained throughput.
    """
    by_model: dict[tuple[str, str], ProviderModelStats] = {}
    ttft: dict[tuple[str, str], list[int]] = {}
    ttfb: dict[tuple[str, str], list[int]] = {}
    sustained_tps: dict[tuple[str, str], list[float]] = {}
    completion_ms: dict[tuple[str, str], list[int]] = {}
    completion_output_tokens: dict[tuple[str, str], list[float]] = {}
    provider_ttft: dict[str, list[int]] = {}
    provider_ttfb: dict[str, list[int]] = {}

    for sample in samples:
        key = (sample.provider, sample.model)
        stats = by_model.get(key)
        if stats is None:
            stats = ProviderModelStats(provider=sample.provider, model=sample.model)
            by_model[key] = stats
            ttft[key] = []
            ttfb[key] = []
            sustained_tps[key] = []
            completion_ms[key] = []
            completion_output_tokens[key] = []
            provider_ttft.setdefault(sample.provider, [])
            provider_ttfb.setdefault(sample.provider, [])
        if stats.last_seen is None or sample.created_at > stats.last_seen:
            stats.last_seen = sample.created_at
        if isinstance(sample, SuccessfulStarts):
            stats.sample_count += sample.ordinary_successes
            stats.success_count += sample.ordinary_successes
            stats.effective_attempt_count += sample.ordinary_successes
            stats.effective_success_count += sample.ordinary_successes
            stats.provider_sample_count += sample.ordinary_successes
            stats.provider_success_count += sample.ordinary_successes
            stats.capacity_attempt_count += sample.ordinary_successes
            stats.deadline_sample_count += len(sample.ttft)
            deadline = model_deadlines(sample.model, provider=sample.provider).first_token_seconds * 1000
            stats.within_deadline_count += sum(t <= deadline for t in sample.ttft)
            ttft[key].extend(sample.ttft)
            ttfb[key].extend(sample.ttfb)
            provider_ttft[sample.provider].extend(sample.ttft)
            provider_ttfb[sample.provider].extend(sample.ttfb)
            continue
        if sample.source == "synthetic_throughput":
            effective_tps, elapsed = _effective_throughput(sample)
            if sample.status == "success" and effective_tps is not None:
                if min_throughput_tokens > 0:
                    if elapsed is None:
                        continue
                    if sample.output_tokens < min_throughput_tokens:
                        stats.short_throughput_sample_count += 1
                        continue
                sustained_tps[key].append(effective_tps)
                stats.throughput_sample_count += 1
                if elapsed is not None:
                    completion_ms[key].append(elapsed)
                    completion_output_tokens[key].append(sample.output_tokens)
            # Long probes are intentionally excluded from availability and
            # TTFT. The short PONG probe already measures both without making a
            # slow 512-token completion look like provider downtime.
            continue
        label = sample.error_type or (
            f"http_{sample.error_status}" if sample.error_status else "error"
        )
        attribution = classify_provider_failure(
            status=sample.status,
            error_type=sample.error_type,
            error_status=sample.error_status,
            error_message=sample.error_message,
            usage_type=getattr(sample, "usage_type", None),
        )
        if attribution.owner not in {FailureOwner.NONE, FailureOwner.CONFIGURATION}:
            stats.failure_owners[attribution.owner.value] += 1
            stats.failure_classes[attribution.failure_class.value] += 1
        if attribution.owner not in {FailureOwner.CONFIGURATION, FailureOwner.CUSTOMER}:
            stats.effective_attempt_count += 1
            if sample.status == "success":
                stats.effective_success_count += 1
        if _excluded_from_uptime(sample):
            stats.excluded_count += 1
            stats.excluded_reasons[label] += 1
            continue
        stats.sample_count += 1
        if sample.status == "success":
            stats.success_count += 1
        else:
            stats.error_count += 1
            stats.errors[label] += 1
        if attribution.counts_toward_provider_availability:
            stats.provider_sample_count += 1
            stats.capacity_attempt_count += 1
            if sample.status == "success":
                stats.provider_success_count += 1
            if attribution.capacity_rejected:
                stats.capacity_rejection_count += 1
            # Failed provider attempts missed the first-token deadline even
            # when no byte arrived. Successful non-streaming observations may
            # not carry TTFT at all; excluding those unmeasured successes keeps
            # the denominator honest instead of reporting them as late.
            if sample.status != "success" or sample.first_token_milliseconds is not None:
                stats.deadline_sample_count += 1
        if sample.first_token_milliseconds is not None:
            ttft[key].append(sample.first_token_milliseconds)
            provider_ttft[sample.provider].append(sample.first_token_milliseconds)
            if attribution.counts_toward_provider_availability:
                deadline_ms = (
                    model_deadlines(sample.model, provider=sample.provider).first_token_seconds
                    * 1000
                )
                if sample.status == "success" and sample.first_token_milliseconds <= deadline_ms:
                    stats.within_deadline_count += 1
        if sample.ttfb_milliseconds is not None:
            ttfb[key].append(sample.ttfb_milliseconds)
            provider_ttfb[sample.provider].append(sample.ttfb_milliseconds)
    for key, stats in by_model.items():
        stats.ttft_sample_count = len(ttft[key])
        stats.p50_ttft_ms = _percentile(ttft[key], 50)
        stats.p95_ttft_ms = _percentile(ttft[key], 95)
        stats.p50_ttfb_ms = _percentile(ttfb[key], 50)
        stats.p95_ttfb_ms = _percentile(ttfb[key], 95)
        stats.p50_tokens_per_second = _median_float(sustained_tps[key])
        # Legacy speed-only rows still count toward throughput. Publish TTLT
        # only for the same complete sample set, so its shared evidence count
        # cannot overstate the number of timed completions.
        if len(completion_ms[key]) == stats.throughput_sample_count:
            stats.p50_completion_ms = _median_float(completion_ms[key])
            stats.p95_completion_ms = _percentile(completion_ms[key], 95)
            stats.p50_completion_output_tokens = _median_float(completion_output_tokens[key])
        stats.rank_eligible = (
            stats.sample_count >= model_rank_min_samples
            and stats.ttft_sample_count >= rank_min_ttft_samples
        )

    models = [
        stats
        for stats in by_model.values()
        if stats.sample_count >= min_samples
        or stats.throughput_sample_count + stats.short_throughput_sample_count >= min_samples
        or stats.excluded_count > 0
    ]
    models.sort(
        key=lambda stats: (
            0 if stats.rank_eligible else 1,
            *_sort_key(stats.p50_ttft_ms),
            -stats.provider_availability,
            stats.model,
            stats.provider,
        )
    )
    next_rank = 1
    for stats in models:
        if stats.rank_eligible:
            stats.rank = next_rank
            next_rank += 1

    providers = _aggregate_providers(
        models,
        provider_rank_min_samples=provider_rank_min_samples,
        rank_min_ttft_samples=rank_min_ttft_samples,
        provider_ttft=provider_ttft,
        provider_ttfb=provider_ttfb,
    )
    return {
        "models": [s.as_dict() for s in models],
        "providers": [s.as_dict() for s in providers],
        "model_count": len(models),
        "provider_count": len(providers),
        "total_samples": sum(s.sample_count for s in models),
        "total_throughput_samples": sum(s.throughput_sample_count for s in models),
        "excluded_samples": sum(s.excluded_count for s in by_model.values()),
    }


def _aggregate_providers(
    model_stats: list[ProviderModelStats],
    *,
    provider_rank_min_samples: int,
    rank_min_ttft_samples: int,
    provider_ttft: dict[str, list[int]],
    provider_ttfb: dict[str, list[int]],
) -> list[ProviderStats]:
    by_provider: dict[str, ProviderStats] = {}
    ttft: dict[str, list[int]] = {}
    tps: dict[str, list[float]] = {}
    for model_stat in model_stats:
        agg = by_provider.get(model_stat.provider)
        if agg is None:
            agg = ProviderStats(provider=model_stat.provider)
            by_provider[model_stat.provider] = agg
            ttft[model_stat.provider] = []
            tps[model_stat.provider] = []
        agg.model_count += 1
        agg.sample_count += model_stat.sample_count
        agg.success_count += model_stat.success_count
        agg.error_count += model_stat.error_count
        agg.effective_attempt_count += model_stat.effective_attempt_count
        agg.effective_success_count += model_stat.effective_success_count
        agg.excluded_count += model_stat.excluded_count
        agg.provider_sample_count += model_stat.provider_sample_count
        agg.provider_success_count += model_stat.provider_success_count
        agg.deadline_sample_count += model_stat.deadline_sample_count
        agg.within_deadline_count += model_stat.within_deadline_count
        agg.capacity_attempt_count += model_stat.capacity_attempt_count
        agg.capacity_rejection_count += model_stat.capacity_rejection_count
        agg.ttft_sample_count += model_stat.ttft_sample_count
        agg.throughput_sample_count += model_stat.throughput_sample_count
        agg.short_throughput_sample_count += model_stat.short_throughput_sample_count
        agg.errors.update(model_stat.errors)
        agg.excluded_reasons.update(model_stat.excluded_reasons)
        agg.failure_owners.update(model_stat.failure_owners)
        agg.failure_classes.update(model_stat.failure_classes)
        # Weight each model's p50 by its sample count for the provider median.
        if model_stat.p50_ttft_ms is not None:
            ttft[model_stat.provider].extend([model_stat.p50_ttft_ms] * model_stat.sample_count)
        if model_stat.p50_tokens_per_second is not None:
            weight = model_stat.throughput_sample_count
            tps[model_stat.provider].extend([model_stat.p50_tokens_per_second] * weight)
    providers = list(by_provider.values())
    for agg in providers:
        agg.p50_ttft_ms = _percentile(ttft[agg.provider], 50)
        agg.p95_ttft_ms = _percentile(provider_ttft.get(agg.provider, []), 95)
        agg.p50_ttfb_ms = _percentile(provider_ttfb.get(agg.provider, []), 50)
        agg.p95_ttfb_ms = _percentile(provider_ttfb.get(agg.provider, []), 95)
        agg.p50_tokens_per_second = _median_float(tps[agg.provider])
        agg.rank_eligible = (
            agg.sample_count >= provider_rank_min_samples
            and agg.ttft_sample_count >= rank_min_ttft_samples
        )
    providers.sort(
        key=lambda stats: (
            0 if stats.rank_eligible else 1,
            *_sort_key(stats.p50_ttft_ms),
            -stats.provider_availability,
            stats.provider,
        )
    )
    next_rank = 1
    for provider_stat in providers:
        if provider_stat.rank_eligible:
            provider_stat.rank = next_rank
            next_rank += 1
    return providers


def _excluded_from_uptime(sample: ProviderBenchmarkSample) -> bool:
    attribution = classify_provider_failure(
        status=sample.status,
        error_type=sample.error_type,
        error_status=sample.error_status,
        error_message=sample.error_message,
        usage_type=getattr(sample, "usage_type", None),
    )
    return attribution.owner in {
        FailureOwner.CONFIGURATION,
        FailureOwner.CUSTOMER,
        FailureOwner.TRUSTEDROUTER,
    }
