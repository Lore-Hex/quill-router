"""The other image models and the audio models, one at a time on a schedule.

The image job starts every six hours. Each run draws with the next image model
in turn; every second run (twelve hours apart) also tries the next speech or
transcription model. So every image model gets its turn in about two weeks and
every audio model in about four.

These results feed no public status row. The image job's own fixed model does
that; one small provider's bad day must not turn that row red until the next run.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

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

RUN_INTERVAL = timedelta(hours=6)
AUDIO_EVERY_RUNS = 2
_TIMEOUT_SECONDS = {"image": 120.0, "speech": 60.0, "transcription": 30.0}
# Long enough to outlast a momentary overload at the provider.
_RETRY_DELAY_SECONDS = 20.0


def routes_due(now: datetime, *, fixed_image_model: str) -> dict[str, MediaRoute]:
    """The routes whose turn it is in this six-hour slot, by kind."""
    run = int(now.timestamp() // RUN_INTERVAL.total_seconds())
    due = {}
    # The fixed check already covers its model on every run.
    images = [route for route in image_routes() if route.model != fixed_image_model]
    if images:
        due["image"] = images[run % len(images)]
    audio = audio_routes()
    if audio and run % AUDIO_EVERY_RUNS == 0:
        route = audio[run // AUDIO_EVERY_RUNS % len(audio)]
        due["speech" if route.model in SPEECH_MODELS else "transcription"] = route
    return due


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
    """Check what this slot owes, a failed route a second time after a pause.
    True when every result was stored; a broken route is reported by its stored
    result, not by this return value."""
    probes: dict[str, Callable[..., Awaitable[SyntheticProbeSample]]] = {
        "image": image_route_probe,
        "speech": speech_route_probe,
        "transcription": transcription_route_probe,
    }

    async def check(kind: str, route: MediaRoute) -> list[SyntheticProbeSample]:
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

    due = routes_due(now, fixed_image_model=fixed_image_model)
    if not due:
        return True
    checked = await asyncio.gather(*(check(kind, route) for kind, route in due.items()))
    ingest_status = await ingest([sample for samples in checked for sample in samples])
    for kind, samples in zip(due, checked, strict=True):
        print(
            json.dumps(
                {
                    "rotation": kind,
                    "provider": samples[-1].provider,
                    "model": samples[-1].model,
                    "status": samples[-1].status,
                    "error_type": samples[-1].error_type,
                    "attempts": len(samples),
                    "total_cost_microdollars": sum(s.cost_microdollars or 0 for s in samples),
                    "ingest_status": ingest_status,
                },
                separators=(",", ":"),
                sort_keys=True,
            )
        )
    return ingest_status == 200
