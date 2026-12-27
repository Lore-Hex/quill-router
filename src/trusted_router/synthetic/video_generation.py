from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx

from trusted_router.catalog import endpoints_for_model
from trusted_router.config import get_settings
from trusted_router.media_discovery import (
    VIDEO_MODEL_IDS,
    media_discovery,
    video_maker_provider,
)
from trusted_router.synthetic.internal_auth import synthetic_observer_token
from trusted_router.synthetic.media_probes import media_file, source_frame
from trusted_router.synthetic.media_routes import MediaRoute, prepaid_media_routes
from trusted_router.synthetic.probes import (
    SyntheticTarget,
    video_generation_probe,
)


@dataclass(frozen=True)
class DailyVideoProfile:
    model: str
    provider: str
    duration_seconds: int
    resolution: str
    # None when the price is only known once the provider quotes or meters it.
    expected_cost_microdollars: int | None = None
    generate_audio: bool = False
    # None for a model that edits a video: its shape follows the source.
    aspect_ratio: str | None = "16:9"
    edits_video: bool = False
    requires_frame: bool = False


def daily_video_profiles() -> list[DailyVideoProfile]:
    """The cheapest valid request for every video model on sale.

    Read from the catalog and the published request limits, so a new model
    joins the rotation and a held or retired one leaves it by itself: probing a
    held route would only report the hold as an outage.
    """
    return [
        _cheapest_profile(route)
        for route in prepaid_media_routes(VIDEO_MODEL_IDS, prefer=video_maker_provider)
    ]


def _cheapest_profile(route: MediaRoute) -> DailyVideoProfile:
    media = media_discovery(route.model, endpoints_for_model(route.model), {})
    if media is None:
        raise RuntimeError(f"{route.model} has no published video request limits")
    parameters = media["parameters"]
    # Listed from smallest to largest.
    resolution = parameters["resolution"]["values"][0]
    least = parameters["resolution"].get("requires_duration_seconds", {}).get(resolution, 0)
    duration = parameters["duration"]
    seconds = (
        min(value for value in duration["values"] if value >= least)
        if "values" in duration else max(duration["min"], least)
    )
    shapes = parameters.get("aspect_ratio", {}).get("values", [None])
    # Sound is off wherever the model allows that; some always make it.
    audio = parameters.get("generate_audio", {}).get("values") == [True]
    per_second = [
        example["usd_per_second"]
        for example in media["pricing"]["routes"][route.provider].get("examples", ())
        if example["resolution"] == resolution
        and example["generate_audio"] == audio
        and example.get("usd_per_second")
    ]
    references = parameters.get("input_references", {})
    return DailyVideoProfile(
        route.model,
        route.provider,
        seconds,
        resolution,
        round(Decimal(per_second[0]) * seconds * 1_000_000) if per_second else None,
        audio,
        aspect_ratio="16:9" if "16:9" in shapes else shapes[0],
        edits_video=references.get("required_reference_type") == "video",
        requires_frame=parameters.get("frame_images", {}).get("required", False),
    )


def daily_video_profile(day: date) -> DailyVideoProfile:
    """One model a day, each in turn. The day alone decides, so a retry of the
    same day repeats the same request instead of paying for a second video."""
    profiles = daily_video_profiles()
    if not profiles:
        raise RuntimeError("No video model is on sale for the daily canary")
    return profiles[day.toordinal() % len(profiles)]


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
    run_day = datetime.now(UTC).date()
    profile = daily_video_profile(run_day)
    timeout_seconds = float(os.environ.get("TR_SYNTHETIC_VIDEO_TIMEOUT_SECONDS", "900"))
    poll_interval_seconds = max(
        0.0,
        float(os.environ.get("TR_SYNTHETIC_VIDEO_POLL_INTERVAL_SECONDS", "5")),
    )
    control_plane = os.environ.get(
        "TR_SYNTHETIC_CONTROL_PLANE_URL",
        "https://trustedrouter.com",
    )
    ingest_url = os.environ.get(
        "TR_SYNTHETIC_INGEST_URL",
        f"{control_plane.rstrip('/')}/v1/internal/synthetic/samples",
    )
    idempotency_prefix = os.environ.get(
        "TR_SYNTHETIC_VIDEO_IDEMPOTENCY_PREFIX",
        "trustedrouter-daily-video",
    )
    idempotency_key = f"{idempotency_prefix}-{run_day:%Y-%m-%d}"
    target = SyntheticTarget("canonical", settings.api_base_url, settings.primary_region)

    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
        sample = await video_generation_probe(
            client,
            target,
            monitor_region=monitor_region,
            api_key=api_key,
            idempotency_key=idempotency_key,
            model=profile.model,
            provider=profile.provider,
            duration_seconds=profile.duration_seconds,
            resolution=profile.resolution,
            generate_audio=profile.generate_audio,
            aspect_ratio=profile.aspect_ratio,
            input_video=media_file("square.mp4") if profile.edits_video else None,
            first_frame=source_frame() if profile.requires_frame else None,
            poll_interval_seconds=poll_interval_seconds,
            total_timeout_seconds=timeout_seconds,
        )
        response = await client.post(
            ingest_url,
            headers={"x-trustedrouter-internal-token": internal_token},
            json={"samples": [sample.public_dict()]},
        )

    print(
        json.dumps(
            {
                "probe_type": sample.probe_type,
                "status": sample.status,
                "http_status": sample.http_status,
                "error_type": sample.error_type,
                "model": sample.model,
                "provider": sample.selected_provider or sample.provider,
                "expected_cost_microdollars": profile.expected_cost_microdollars,
                "generation_id": sample.generation_id,
                "cost_microdollars": sample.cost_microdollars,
                "ingest_status": response.status_code,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    return 0 if sample.status == "up" and response.status_code == 200 else 1


def main() -> int:
    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
