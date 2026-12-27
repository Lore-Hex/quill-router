"""The scheduled job that checks image and audio routes (media_rotation.py)."""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime

import httpx

from trusted_router.config import get_settings
from trusted_router.storage_models import SyntheticProbeSample
from trusted_router.synthetic.internal_auth import synthetic_observer_token
from trusted_router.synthetic.media_rotation import run_media_rotation
from trusted_router.synthetic.probes import SyntheticTarget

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
    control_plane = os.environ.get(
        "TR_SYNTHETIC_CONTROL_PLANE_URL",
        "https://trustedrouter.com",
    )
    ingest_url = os.environ.get(
        "TR_SYNTHETIC_INGEST_URL",
        f"{control_plane.rstrip('/')}/v1/internal/synthetic/samples",
    )
    target = SyntheticTarget("canonical", settings.api_base_url, settings.primary_region)

    async with httpx.AsyncClient(timeout=httpx.Timeout(120)) as client:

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

        stored = await run_media_rotation(
            client,
            target,
            now=datetime.now(UTC),
            monitor_region=monitor_region,
            api_key=api_key,
            ingest=ingest,
        )
    return 0 if stored else 1


def main() -> int:
    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
