"""Every image model and every audio model on sale, one at a time.

An image model has its turn every six hours, a speech or transcription model
every four, so each image model is tried about every two weeks and each audio
model about every nine days.

The image turns also feed the public "Image Generation" status row. One small
provider's bad day must not turn that row red, so when a model fails twice,
another provider's model is tried and the row takes that result. A first try
that failed and then worked never reaches the row. Audio feeds no row.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime

import httpx

from trusted_router.speech import SPEECH_MODELS
from trusted_router.storage_models import SyntheticProbeSample
from trusted_router.synthetic.media_probes import (
    image_route_probe,
    speech_route_probe,
    transcription_route_probe,
)
from trusted_router.synthetic.media_routes import MediaRoute, audio_routes, image_routes
from trusted_router.synthetic.probes import SyntheticTarget

# The job's schedule (MEDIA_CHECK_SCHEDULE in scripts/deploy/_lib.sh) starts it
# in every hour of the day (UTC) that either of these divides.
IMAGE_EVERY_HOURS = 6
AUDIO_EVERY_HOURS = 4
_TIMEOUT_SECONDS = {"image": 120.0, "speech": 60.0, "transcription": 30.0}
# Long enough to outlast a momentary overload at the provider.
_RETRY_DELAY_SECONDS = 20.0


def in_turn(routes: list[MediaRoute], now: datetime, *, every_hours: int) -> list[MediaRoute]:
    """The list starting with the route whose turn it is; empty when none is due."""
    if not routes or now.astimezone(UTC).hour % every_hours:
        return []
    first = int(now.timestamp() // (every_hours * 3600)) % len(routes)
    return routes[first:] + routes[:first]


async def run_media_rotation(
    client: httpx.AsyncClient,
    target: SyntheticTarget,
    *,
    now: datetime,
    monitor_region: str,
    api_key: str,
    ingest: Callable[[list[SyntheticProbeSample]], Awaitable[int]],
    retry_delay_seconds: float = _RETRY_DELAY_SECONDS,
) -> bool:
    """Check what is due in this hour. True when every result was stored; a
    broken route is reported by its stored result, not by this return value."""
    probes: dict[str, Callable[..., Awaitable[SyntheticProbeSample]]] = {
        "image": image_route_probe,
        "speech": speech_route_probe,
        "transcription": transcription_route_probe,
    }

    async def check(kind: str, route: MediaRoute) -> list[SyntheticProbeSample]:
        """Try a route, and a second time after a pause when it failed."""

        async def attempt() -> SyntheticProbeSample:
            return await probes[kind](
                client=client, target=target, route=route, monitor_region=monitor_region,
                api_key=api_key, timeout_seconds=_TIMEOUT_SECONDS[kind],
            )

        samples = [await attempt()]
        if samples[0].status != "up":
            await asyncio.sleep(retry_delay_seconds)
            samples.append(await attempt())
        return samples

    async def check_image() -> list[list[SyntheticProbeSample]]:
        routes = in_turn(image_routes(), now, every_hours=IMAGE_EVERY_HOURS)
        if not routes:
            return []
        checked = [await check("image", routes[0])]
        other = next((route for route in routes if route.provider != routes[0].provider), None)
        if checked[0][-1].status != "up" and other is not None:
            checked.append(await check("image", other))
        worked = checked[-1][-1].status == "up"
        checked[-1] = [
            replace(sample, probe_type="image_generation")
            if sample.status == "up" or not worked else sample
            for sample in checked[-1]
        ]
        return checked

    async def check_audio() -> list[list[SyntheticProbeSample]]:
        routes = in_turn(audio_routes(), now, every_hours=AUDIO_EVERY_HOURS)
        if not routes:
            return []
        kind = "speech" if routes[0].model in SPEECH_MODELS else "transcription"
        return [await check(kind, routes[0])]

    checked = [tries for part in await asyncio.gather(check_image(), check_audio()) for tries in part]
    if not checked:
        print(json.dumps({"media_check": "nothing due in this hour"}))
        return True
    ingest_status = await ingest([sample for tries in checked for sample in tries])
    for tries in checked:
        last = tries[-1]
        print(
            json.dumps(
                {
                    "probe_type": last.probe_type,
                    "provider": last.provider,
                    "model": last.model,
                    "status": last.status,
                    "http_status": last.http_status,
                    "error_type": last.error_type,
                    "generation_id": last.generation_id,
                    "attempts": len(tries),
                    "total_cost_microdollars": sum(sample.cost_microdollars or 0 for sample in tries),
                    "ingest_status": ingest_status,
                },
                separators=(",", ":"),
                sort_keys=True,
            )
        )
    return ingest_status == 200
