"""The videos sold through Venice, and which of them Venice stopped listing.

The hourly price refresh reads Venice's public video list and counts, in
venice.json, the rounds in a row that a video we sell was not on it
(scripts/pricing/providers/venice.py). After three the catalog drops the route,
so it leaves sale and the daily video check; it returns once it is listed again.
Imported by the refresh: keep the catalog out of here.
"""

from __future__ import annotations

import json

from trusted_router import refreshed_data

# Model id to Venice's id for its text-to-video form.
VIDEO_UPSTREAM_IDS = {
    "bytedance/seedance-2.5": "seedance-2-5-text-to-video-basic",
    "bytedance/seedance-2.0": "seedance-2-0-text-to-video",
    "bytedance/seedance-2.0-fast": "seedance-2-0-fast-text-to-video",
    "lightricks/ltx-2.3": "ltx-2-v2-3-full-text-to-video",
    "lightricks/ltx-2.3-fast": "ltx-2-v2-3-fast-text-to-video",
    "google/gemini-omni-flash": "gemini-omni-flash-text-to-video",
    "minimax/hailuo-3": "minimax-h3-text-to-video",
    "google/veo-3.1": "veo3.1-full-text-to-video",
    "google/veo-3.1-fast": "veo3.1-fast-text-to-video",
    "openai/sora-2": "sora-2-text-to-video",
    "openai/sora-2-pro": "sora-2-pro-text-to-video",
    "runway/gen-4.5": "runway-gen4-5-text",
    "kling/v3-pro": "kling-v3-pro-text-to-video",
    "kling/o3-pro": "kling-o3-pro-text-to-video",
    "alibaba/wan-2.7": "wan-2-7-text-to-video",
    "shengshu/vidu-q3": "vidu-q3-text-to-video",
    "pixverse/c1": "pixverse-c1-text-to-video",
}

MANIFEST_KEY = "unlisted_video_rounds"
# A provider's list can be wrong for a moment, so one round proves nothing.
UNLISTED_ROUNDS = 3


def unlisted_videos() -> frozenset[str]:
    manifest = json.loads((refreshed_data.PROVIDER_MODELS / "venice.json").read_text(encoding="utf-8"))
    rounds = manifest.get(MANIFEST_KEY, {})
    return frozenset(upstream_id for upstream_id, count in rounds.items() if count >= UNLISTED_ROUNDS)
