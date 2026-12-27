from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime

import httpx

from trusted_router.config import get_settings
from trusted_router.storage_models import SyntheticProbeSample
from trusted_router.synthetic.internal_auth import synthetic_observer_token
from trusted_router.synthetic.media_rotation import run_media_rotation
from trusted_router.synthetic.probes import (
    IMAGE_GENERATION_MODEL,
    IMAGE_GENERATION_PROVIDER,
    SyntheticTarget,
    image_generation_probe,
)

_INGEST_ATTEMPTS = 6


def _retry_after_seconds(response: httpx.Response) -> float:
    try:
        return min(60.0, max(0.0, float(response.headers["retry-after"])))
    except (KeyError, ValueError):
        return 1.0


async def run() -> int:
    settings = get_settings()
    api_key = settings.synthetic_monitor_api_key
    internal_token = synthetic_observer_token(settings)
    if not api_key:
        print("TR_SYNTHETIC_MONITOR_API_KEY is required", file=sys.stderr)
        return 2
    if not internal_token:
        print("TR_OBSERVER_INTERNAL_TOKEN is required", file=sys.stderr)
        return 2

    monitor_region = os.environ.get("TR_SYNTHETIC_MONITOR_REGION", "us-central1")
    model = os.environ.get("TR_SYNTHETIC_IMAGE_MODEL", IMAGE_GENERATION_MODEL)
    provider = os.environ.get("TR_SYNTHETIC_IMAGE_PROVIDER", IMAGE_GENERATION_PROVIDER)
    timeout_seconds = float(os.environ.get("TR_SYNTHETIC_IMAGE_TIMEOUT_SECONDS", "120"))
    confirmation_delay_seconds = max(
        0.0,
        float(
            os.environ.get(
                "TR_SYNTHETIC_IMAGE_CONFIRMATION_DELAY_SECONDS",
                "2",
            )
        ),
    )
    control_plane = os.environ.get(
        "TR_SYNTHETIC_CONTROL_PLANE_URL",
        "https://trustedrouter.com",
    )
    ingest_url = os.environ.get(
        "TR_SYNTHETIC_INGEST_URL",
        f"{control_plane.rstrip('/')}/v1/internal/synthetic/samples",
    )
    target = SyntheticTarget("canonical", settings.api_base_url, settings.primary_region)
    timeout = httpx.Timeout(timeout_seconds)

    async with httpx.AsyncClient(timeout=timeout) as client:

        async def ingest(items: list[SyntheticProbeSample]) -> int:
            for _ in range(_INGEST_ATTEMPTS - 1):
                response = await post_samples(items)
                # The control plane takes two batches at a time, and the
                # every-minute monitors post there too.
                if response.status_code != 429:
                    return response.status_code
                await asyncio.sleep(_retry_after_seconds(response))
            return (await post_samples(items)).status_code

        async def post_samples(items: list[SyntheticProbeSample]) -> httpx.Response:
            return await client.post(
                ingest_url,
                headers={"x-trustedrouter-internal-token": internal_token},
                json={"samples": [item.public_dict() for item in items]},
            )

        async def check_fixed_model() -> tuple[list[SyntheticProbeSample], int]:
            """The one result behind the public "Image Generation" status row."""
            samples: list[SyntheticProbeSample] = []
            while len(samples) < 2 and (not samples or samples[-1].status != "up"):
                if samples and confirmation_delay_seconds:
                    await asyncio.sleep(confirmation_delay_seconds)
                samples.append(
                    await image_generation_probe(
                        client,
                        target,
                        monitor_region=monitor_region,
                        api_key=api_key,
                        model=model,
                        provider=provider,
                    )
                )
            return samples, await ingest(samples)

        # Side by side: a slow provider in the rotation cannot delay the
        # public row's result, and an error in one does not stop the other.
        fixed, rotation = await asyncio.gather(
            check_fixed_model(),
            run_media_rotation(
                client,
                target,
                now=datetime.now(UTC),
                fixed_image_model=model,
                monitor_region=monitor_region,
                api_key=api_key,
                ingest=ingest,
            ),
            return_exceptions=True,
        )
    if isinstance(fixed, BaseException):
        raise fixed
    samples, ingest_status = fixed
    sample = samples[-1]

    print(
        json.dumps(
            {
                "probe_type": sample.probe_type,
                "status": sample.status,
                "http_status": sample.http_status,
                "error_type": sample.error_type,
                "model": sample.model,
                "provider": sample.selected_provider or sample.provider,
                "generation_id": sample.generation_id,
                "cost_microdollars": sample.cost_microdollars,
                "attempts": len(samples),
                "total_cost_microdollars": sum(item.cost_microdollars or 0 for item in samples),
                "ingest_status": ingest_status,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    if isinstance(rotation, BaseException):
        raise rotation
    return 0 if sample.status == "up" and ingest_status == 200 and rotation else 1


def main() -> int:
    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
