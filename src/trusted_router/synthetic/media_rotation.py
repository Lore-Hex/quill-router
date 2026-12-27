"""The other image models and every audio model, checked on a schedule.

The image job starts every six hours. Each run draws with the next few image
models in turn; every second run (twelve hours apart) also tries every speech
and transcription model once, because all of them together cost only cents.

These results feed no public status row. The image job's own fixed model does
that; one small provider's bad day must not turn that row red until the next run.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import httpx

from trusted_router.storage_models import SyntheticProbeSample
from trusted_router.synthetic.media_probes import (
    image_route_probe,
    speech_route_probe,
    transcription_route_probe,
)
from trusted_router.synthetic.media_routes import (
    MediaRoute,
    image_routes,
    rotation_batch,
    speech_routes,
    transcription_routes,
)
from trusted_router.synthetic.probes import SyntheticTarget

RUN_INTERVAL = timedelta(hours=6)
AUDIO_EVERY_RUNS = 2
# At four a run, about sixty image models take turns in about four days.
IMAGE_ROUTES_PER_RUN = 4
_IMAGE_TIMEOUT_SECONDS = 120.0
_SPEECH_TIMEOUT_SECONDS = 60.0
_SPEECH_CONCURRENCY = 10
_TRANSCRIPTION_TIMEOUT_SECONDS = 30.0
# A gateway works on only a few recordings at a time and turns the rest away,
# so the check must not take a customer's place.
_TRANSCRIPTION_CONCURRENCY = 1
# Long enough to outlast a momentary overload at the provider.
_RETRY_DELAY_SECONDS = 20.0

RouteProbe = Callable[..., Awaitable[SyntheticProbeSample]]


def run_slot(now: datetime) -> int:
    return int(now.timestamp() // RUN_INTERVAL.total_seconds())


def image_routes_due(now: datetime, *, fixed_image_model: str) -> list[MediaRoute]:
    size = int(os.environ.get("TR_SYNTHETIC_IMAGE_ROUTES_PER_RUN", str(IMAGE_ROUTES_PER_RUN)))
    # The fixed check already covers its model on every run.
    routes = [route for route in image_routes() if route.model != fixed_image_model]
    return rotation_batch(routes, slot=run_slot(now), size=size)


def audio_due(now: datetime) -> bool:
    return run_slot(now) % AUDIO_EVERY_RUNS == 0


async def check_routes(
    probe: RouteProbe,
    routes: list[MediaRoute],
    *,
    concurrency: int,
    retry_delay_seconds: float = _RETRY_DELAY_SECONDS,
    **probe_args: Any,
) -> list[SyntheticProbeSample]:
    """Probe each route once, and a failed one a second time after a pause.
    Returns every attempt, each route's own in order."""
    limit = asyncio.Semaphore(concurrency)

    async def check(route: MediaRoute) -> list[SyntheticProbeSample]:
        async with limit:
            samples = [await probe(route=route, **probe_args)]
        if samples[0].status != "up":
            await asyncio.sleep(retry_delay_seconds)
            async with limit:
                samples.append(await probe(route=route, **probe_args))
        return samples

    results = await asyncio.gather(*(check(route) for route in routes))
    return [sample for samples in results for sample in samples]


async def run_media_rotation(
    client: httpx.AsyncClient,
    target: SyntheticTarget,
    *,
    now: datetime,
    fixed_image_model: str,
    monitor_region: str,
    api_key: str,
    ingest: Callable[[list[SyntheticProbeSample]], Awaitable[int]],
    retry_delay_seconds: float = _RETRY_DELAY_SECONDS,
) -> bool:
    """Run what this slot owes. True when every result was stored; a broken
    route is reported by its stored result, not by this return value."""
    shared: dict[str, Any] = {
        "client": client,
        "target": target,
        "monitor_region": monitor_region,
        "api_key": api_key,
        "retry_delay_seconds": retry_delay_seconds,
    }

    async def run(name: str, *checks: Awaitable[list[SyntheticProbeSample]]) -> bool:
        samples = [sample for part in await asyncio.gather(*checks) for sample in part]
        if not samples:
            return True
        ingest_status = await ingest(samples)
        latest = {(sample.probe_type, sample.model): sample for sample in samples}
        print(
            json.dumps(
                {
                    "rotation": name,
                    "routes": len(latest),
                    "failed": sorted(
                        f"{sample.provider}/{sample.model}: {sample.error_type}"
                        for sample in latest.values()
                        if sample.status != "up"
                    ),
                    "total_cost_microdollars": sum(s.cost_microdollars or 0 for s in samples),
                    "ingest_status": ingest_status,
                },
                separators=(",", ":"),
                sort_keys=True,
            )
        )
        return ingest_status == 200

    images = image_routes_due(now, fixed_image_model=fixed_image_model)
    with_audio = audio_due(now)
    stored = await asyncio.gather(
        run(
            "image",
            check_routes(
                image_route_probe, images,
                concurrency=max(1, len(images)), timeout_seconds=_IMAGE_TIMEOUT_SECONDS, **shared,
            ),
        ),
        # One batch, so a provider that is down for both kinds is one alert.
        run(
            "audio",
            check_routes(
                speech_route_probe, speech_routes() if with_audio else [],
                concurrency=_SPEECH_CONCURRENCY, timeout_seconds=_SPEECH_TIMEOUT_SECONDS, **shared,
            ),
            check_routes(
                transcription_route_probe, transcription_routes() if with_audio else [],
                concurrency=_TRANSCRIPTION_CONCURRENCY,
                timeout_seconds=_TRANSCRIPTION_TIMEOUT_SECONDS, **shared,
            ),
        ),
    )
    return all(stored)
