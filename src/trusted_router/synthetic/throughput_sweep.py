"""Operator-only two-pass measurement on the existing regional throughput job."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable

import httpx

from trusted_router.config import get_settings
from trusted_router.money import token_cost_microdollars
from trusted_router.storage_models import ProviderBenchmarkSample
from trusted_router.synthetic.cli import post_benchmarks, probe_throughput_route
from trusted_router.synthetic.internal_auth import synthetic_observer_token
from trusted_router.synthetic.throughput import (
    THROUGHPUT_SWEEP_LIMIT,
    credits_endpoint_prices,
    throughput_batch,
    throughput_candidates,
)

Route = tuple[str, str]
_REGION = "us-central1"
_CAP = 2_000
_BUDGET = 15_000_000  # microdollars across both passes
_CONCURRENCY = 8
_UPLOAD_INTERVAL = 2.5  # leave most of the shared 60 posts/minute to scheduled monitors


def plan(only: list[str] | None = None) -> tuple[list[Route], int, str]:
    # Freeze the normal rotation for both passes, including its current tail.
    inventory = throughput_candidates(limit=None)
    ticks = THROUGHPUT_SWEEP_LIMIT // 2
    start = int(time.time() // (300 * ticks)) * ticks
    routes = [
        route
        for tick in range(start, start + ticks)
        for route in throughput_batch(
            inventory, limit=THROUGHPUT_SWEEP_LIMIT, batch_size=2,
            interval_seconds=300, now_epoch_seconds=tick * 300,
        )
    ]
    if len(routes) != THROUGHPUT_SWEEP_LIMIT or len(set(routes)) != len(routes):
        raise ValueError("expected one complete distinct sweep")
    if only is not None:
        # Intersect with the normal sweep; never accept arbitrary destinations.
        requested = set(only)
        routes = [route for route in routes if ":".join(route) in requested]
        if not routes or len(routes) != len(only):
            raise ValueError("expected distinct provider:model pairs from the current sweep")
    projected = 0
    for route in routes:
        prices = credits_endpoint_prices(*route)
        if prices is None:
            raise ValueError("unpriced route in throughput sweep")
        projected += 2 * (
            token_cost_microdollars(160, prices[0]) + token_cost_microdollars(_CAP, prices[1])
        )
    if not 0 < projected <= _BUDGET:
        raise ValueError("two-pass projection outside approved budget")
    fingerprint = hashlib.sha256(json.dumps([routes, projected]).encode()).hexdigest()
    return routes, projected, fingerprint


async def measure(
    routes: list[Route],
    probe: Callable[[str, str], Awaitable[ProviderBenchmarkSample]],
    record: Callable[[list[ProviderBenchmarkSample]], Awaitable[None]],
) -> None:
    # One coroutine per provider keeps siblings serial without occupying
    # another provider's slot while it waits. Round two starts after round one.
    hosts: dict[str, list[str]] = defaultdict(list)
    for provider, model in routes:
        hosts[provider].append(model)
    slots = asyncio.Semaphore(_CONCURRENCY)
    spent = recorded = mismatches = 0
    counts: Counter[Route] = Counter()
    lengths: list[int] = []
    pending: list[ProviderBenchmarkSample] = []
    lock = asyncio.Lock()
    next_post = 0.0

    async def flush() -> None:
        nonlocal next_post
        if pending:
            await asyncio.sleep(max(0, next_post - time.monotonic()))
            await record(pending.copy())
            pending.clear()
            next_post = time.monotonic() + _UPLOAD_INTERVAL

    async def visit(provider: str, models: list[str]) -> None:
        nonlocal spent, recorded, mismatches
        for model in models:
            async with slots:
                started = time.monotonic()
                sample = await probe(provider, model)
                # Ingest the actual served identity, never credit a different
                # route with a successful measurement of this target.
                async with lock:
                    pending.append(sample)
                    if len(pending) == _CONCURRENCY:
                        await flush()
                spent += sample.total_cost_microdollars or 0
                recorded += 1
                if (sample.provider, sample.model) != (provider, model):
                    mismatches += 1
                elif sample.status == "success":
                    counts[provider, model] += 1
                    lengths.append(sample.output_tokens)
                if spent > _BUDGET or (recorded >= 32 and not lengths):
                    raise RuntimeError("stopping sweep: budget or availability guard")
                if recorded % 40 == 0:
                    print(f"recorded={recorded} accepted={len(lengths)} microdollars={spent}", flush=True)
                # Bound the rate even if providers immediately reject requests.
                await asyncio.sleep(max(0, 1.0 - (time.monotonic() - started)))

    for _ in range(2):
        async with asyncio.TaskGroup() as group:
            for provider, models in hosts.items():
                group.create_task(visit(provider, models))
        await flush()
        print(f"routes_measured={len(counts)} paired={sum(n == 2 for n in counts.values())} "
              f"mismatches={mismatches} median_tokens={statistics.median(lengths) if lengths else 0}", flush=True)


async def run(confirm: str | None, only: list[str] | None = None) -> None:
    routes, projected, fingerprint = plan(only)
    print(f"routes={len(routes)} rounds=2 projected_microdollars={projected} sha256={fingerprint}", flush=True)
    if confirm is None:
        return
    if not confirm or confirm != fingerprint:
        raise ValueError("sweep plan changed; preview again")
    required = {
        "CLOUD_RUN_JOB": f"trusted-router-throughput-{_REGION}",
        "CLOUD_RUN_TASK_COUNT": "1",
        "CLOUD_RUN_TASK_INDEX": "0",
        "CLOUD_RUN_TASK_ATTEMPT": "0",
        "TR_SYNTHETIC_MONITOR_REGION": _REGION,
        "TR_SYNTHETIC_THROUGHPUT_ONLY": "true",
        "TR_SYNTHETIC_THROUGHPUT_ENABLED": "true",
        "TR_SYNTHETIC_THROUGHPUT_MAX_TOKENS": str(_CAP),
    }
    if any(os.getenv(key) != value for key, value in required.items()):
        raise RuntimeError("expected the single-task, first-attempt regional throughput job")
    settings = get_settings()
    key = settings.synthetic_monitor_api_key
    observer = synthetic_observer_token(settings)
    url = os.environ["TR_SYNTHETIC_BENCHMARK_INGEST_URL"]
    if not key or not observer:
        raise RuntimeError("missing synthetic monitor configuration")

    async def probe(provider: str, model: str) -> ProviderBenchmarkSample:
        return await probe_throughput_route(
            provider, model, settings=settings, monitor_region=_REGION, api_key=key,
            max_tokens=_CAP, timeout_seconds=90, timeout_ceiling_seconds=210,
        )

    async with httpx.AsyncClient(timeout=30) as client:
        async def record(samples: list[ProviderBenchmarkSample]) -> None:
            response = await post_benchmarks(client, url, observer, samples)
            # Only retry a pre-admission refusal, never an ambiguous write.
            if response.status_code == 429:
                await asyncio.sleep(65)
                response = await post_benchmarks(client, url, observer, samples)
            if response.status_code != 200 or response.json()["data"]["recorded"] != len(samples):
                raise RuntimeError("benchmark ingestion did not confirm the sample")

        await measure(routes, probe, record)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route", action="append", metavar="PROVIDER:MODEL", help="restrict both passes to these exact scheduled routes (repeatable)")
    parser.add_argument("--confirm", help="exact printed plan checksum; omit for a no-I/O preview")
    args = parser.parse_args()
    asyncio.run(run(args.confirm, args.route))
