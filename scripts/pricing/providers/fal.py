"""fal media discovery with guarded fixed image and video pricing."""

from __future__ import annotations

import base64
import binascii
import html as html_lib
import os
import re
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from PIL import Image

from scripts.pricing.base import ModelPrice, ProviderPricingResult, validate
from scripts.pricing.catalog_pages import catalog_get
from scripts.pricing.manifest import (
    apply_canary_results,
    guard_fixed_output_prices,
    models_requiring_canary,
    write_discovered_chat_manifest,
)

SLUG = "fal"
API_BASE = "https://api.fal.ai/v1"
RUN_URL = "https://fal.run/fal-ai/flux/schnell"
MODEL_ID = "fal/flux-1-schnell"
UPSTREAM_ID = "fal-ai/flux/schnell"
H3_MAX_MODEL_ID = "minimax/h3-max"
H3_MAX_TEXT_UPSTREAM_ID = "minimax/h3-max/text-to-video"
H3_MAX_IMAGE_UPSTREAM_ID = "minimax/h3-max/image-to-video"
MAGI_MODEL_ID = "sand-ai/magi-2"
MAGI_ENDPOINTS = tuple(f"{MAGI_MODEL_ID}/{mode}-to-video" for mode in ("text", "image", "reference"))
CATALOG_URL = f"{API_BASE}/models"
FLUX_CATALOG_URL = f"{CATALOG_URL}?endpoint_id=fal-ai%2Fflux%2Fschnell"
H3_MAX_TEXT_CATALOG_URL = f"{CATALOG_URL}?endpoint_id=minimax%2Fh3-max%2Ftext-to-video"
H3_MAX_IMAGE_CATALOG_URL = f"{CATALOG_URL}?endpoint_id=minimax%2Fh3-max%2Fimage-to-video"
PRICING_URL = f"{API_BASE}/models/pricing?endpoint_id=fal-ai%2Fflux%2Fschnell"
H3_MAX_PRICING_URL = "https://fal.ai/models/minimax/h3-max/text-to-video"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/fal.json"
)
INCLUDE_IN_PRICE_INDEX = False
MANIFEST_STALE_FALLBACK = True
_DISCOVERED_ROWS: dict[str, dict[str, Any]] = {}


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Key {api_key}", "Accept": "application/json"}


def _unit_price(payload: object, endpoint_id: str, unit: str) -> Decimal:
    if not isinstance(payload, dict) or not isinstance(payload.get("prices"), list):
        raise RuntimeError("fal: pricing response has no prices list")
    matches = [
        row
        for row in payload["prices"]
        if isinstance(row, dict) and row.get("endpoint_id") == endpoint_id
    ]
    if len(matches) != 1:
        raise RuntimeError(f"fal: exact {endpoint_id} price is missing or ambiguous")
    row = matches[0]
    if row.get("unit") != unit or row.get("currency") != "USD":
        raise RuntimeError("fal: unsupported pricing unit")
    try:
        price = Decimal(str(row["unit_price"]))
    except (InvalidOperation, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("fal: invalid unit price") from exc
    if not price.is_finite() or price <= 0:
        raise RuntimeError("fal: invalid unit price")
    return price


def _price_for_1024_square(payload: object) -> int:
    dollars_per_megapixel = _unit_price(payload, UPSTREAM_ID, "megapixels")
    microdollars = dollars_per_megapixel * Decimal(1024 * 1024)
    return int(microdollars.to_integral_value(ROUND_CEILING))


def _catalog_has_route(payload: object, endpoint_id: str = UPSTREAM_ID) -> bool:
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        return False
    return any(
        isinstance(row, dict)
        and row.get("endpoint_id") == endpoint_id
        and isinstance(row.get("metadata"), dict)
        and row["metadata"].get("status") == "active"
        for row in payload["models"]
    )


def _magi_rate(client: httpx.Client, api_key: str) -> int:
    # All input modes share a single measured gateway quote. A price change on
    # just one of them must not silently change the customer contract.
    for endpoint in MAGI_ENDPOINTS:
        query = "?endpoint_id=" + quote(endpoint, safe="")
        catalog = catalog_get(client, CATALOG_URL + query, headers=_headers(api_key))
        catalog.raise_for_status()
        if not _catalog_has_route(catalog.json(), endpoint):
            raise RuntimeError(f"fal: inactive {endpoint}")
        response = client.get(CATALOG_URL + "/pricing" + query, headers=_headers(api_key))
        response.raise_for_status()
        if _unit_price(response.json(), endpoint, "seconds") != Decimal("0.10"):
            raise RuntimeError(f"fal: {endpoint} price differs from audited MAGI-2 tariff")
    return 100_000


def _h3_max_standard_rates(page: str) -> dict[str, int]:
    """Parse the rates that remain after fal's temporary launch promotion."""

    normalized = re.sub(r"<[^>]+>", " ", html_lib.unescape(page))
    # The pricing note is markdown inside the page payload: drop emphasis.
    normalized = re.sub(r"\s+", " ", normalized.replace("**", ""))
    post_promotion_matches = re.findall(
        r"after which\s+480p\s+is\s+\$(\d+(?:\.\d+)?)\s*/second\s*(?:,\s*(?:and\s+)?|and\s+)"
        r"768p\s+is\s+\$(\d+(?:\.\d+)?)\s*/second",
        normalized,
        flags=re.IGNORECASE,
    )
    # 2026-11 wording, beside two dated promotional rate sets: "From November
    # 16, 2026, standard rates are $0.05, $0.08, and $0.16 per second at 480p,
    # 768p, and 1080p, respectively."
    post_promotion_matches.extend(
        (rate_480, rate_768)
        for rate_480, rate_768, _rate_1080 in re.findall(
            r"standard rates are\s+\$(\d+(?:\.\d+)?)\s*,\s*\$(\d+(?:\.\d+)?)\s*,?\s*and\s+"
            r"\$(\d+(?:\.\d+)?)\s+per second at\s+480p\s*,\s*768p\s*,?\s*and\s+1080p",
            normalized,
            flags=re.IGNORECASE,
        )
    )
    if post_promotion_matches:
        matches = post_promotion_matches
    else:
        # Once the launch promotion is removed, fal should expose only the
        # ordinary rates. Never accept the displayed pair while promotional
        # wording remains: that could turn a temporary discount into an
        # undercharge when it expires.
        if re.search(r"\b(?:promotional|promotion|discount)\b", normalized, re.IGNORECASE):
            raise RuntimeError("fal: exact post-promotion H3 Max prices are missing or ambiguous")
        matches = re.findall(
            r"video costs\s+\$(\d+(?:\.\d+)?)\s+per second at\s+480p\s*,?\s*"
            r"(?:and\s+)?\$(\d+(?:\.\d+)?)\s+per second at\s+768p",
            normalized,
            flags=re.IGNORECASE,
        )
        matches.extend(
            re.findall(
                r"480p\s+is\s+\$(\d+(?:\.\d+)?)\s*/second\s*(?:,\s*(?:and\s+)?|and\s+)"
                r"768p\s+is\s+\$(\d+(?:\.\d+)?)\s*/second",
                normalized,
                flags=re.IGNORECASE,
            )
        )
    unique = {(Decimal(rate_480), Decimal(rate_768)) for rate_480, rate_768 in matches}
    if len(unique) != 1:
        raise RuntimeError("fal: exact post-promotion H3 Max prices are missing or ambiguous")
    rate_480, rate_768 = unique.pop()
    if rate_480 <= 0 or rate_768 <= 0 or rate_768 < rate_480:
        raise RuntimeError("fal: invalid post-promotion H3 Max prices")
    return {
        "480p": int((rate_480 * Decimal(1_000_000)).to_integral_value(ROUND_CEILING)),
        "768p": int((rate_768 * Decimal(1_000_000)).to_integral_value(ROUND_CEILING)),
    }


def _valid_canary_image(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    images = payload.get("images")
    nsfw = payload.get("has_nsfw_concepts")
    if not isinstance(images, list) or len(images) != 1 or nsfw != [False]:
        return False
    image = images[0]
    if not isinstance(image, dict) or image.get("width") != 1024 or image.get("height") != 1024:
        return False
    if image.get("content_type") != "image/png":
        return False
    url = image.get("url")
    prefix = "data:image/png;base64,"
    if not isinstance(url, str) or not url.startswith(prefix):
        return False
    try:
        raw = base64.b64decode(url[len(prefix) :], validate=True)
        with Image.open(BytesIO(raw)) as decoded:
            return decoded.format == "PNG" and decoded.size == (1024, 1024)
    except (binascii.Error, OSError, ValueError):
        return False


def _probe_generation(api_key: str) -> bool:
    try:
        response = httpx.post(
            RUN_URL,
            headers={**_headers(api_key), "Content-Type": "application/json"},
            json={
                "prompt": "A single black dot centered on a white background",
                "image_size": {"width": 1024, "height": 1024},
                "num_images": 1,
                "num_inference_steps": 4,
                "enable_safety_checker": True,
                "output_format": "png",
                "acceleration": "none",
                "sync_mode": True,
            },
            timeout=90,
            follow_redirects=False,
        )
        return response.status_code == 200 and _valid_canary_image(response.json())
    except (httpx.HTTPError, TypeError, ValueError):
        return False


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_ROWS  # noqa: PLW0603

    api_key = os.environ.get("FAL_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("fal: FAL_API_KEY is required")
    with httpx.Client(timeout=30, follow_redirects=False) as client:
        flux_catalog_response = catalog_get(client, FLUX_CATALOG_URL, headers=_headers(api_key))
        flux_catalog_response.raise_for_status()
        if not _catalog_has_route(flux_catalog_response.json()):
            raise RuntimeError("fal: FLUX.1 Schnell is not active in the provider catalog")
        for catalog_url, endpoint_id in (
            (H3_MAX_TEXT_CATALOG_URL, H3_MAX_TEXT_UPSTREAM_ID),
            (H3_MAX_IMAGE_CATALOG_URL, H3_MAX_IMAGE_UPSTREAM_ID),
        ):
            catalog_response = catalog_get(client, catalog_url, headers=_headers(api_key))
            catalog_response.raise_for_status()
            if not _catalog_has_route(catalog_response.json(), endpoint_id):
                raise RuntimeError(f"fal: {endpoint_id} is not active in the provider catalog")
        pricing_response = client.get(PRICING_URL, headers=_headers(api_key))
        pricing_response.raise_for_status()
        fixed_price = _price_for_1024_square(pricing_response.json())
        h3_pricing_response = client.get(H3_MAX_PRICING_URL)
        h3_pricing_response.raise_for_status()
        h3_rates = _h3_max_standard_rates(h3_pricing_response.text)
        magi_rate = _magi_rate(client, api_key)

    rows: dict[str, dict[str, Any]] = {
        MODEL_ID: {
            "id": MODEL_ID,
            "upstream_id": UPSTREAM_ID,
            "display_name": "FLUX.1 Schnell on FAL",
            "model_type": "image",
            "input_modalities": ["text"],
            "output_modalities": ["image"],
            "endpoints": ["images"],
            "supported_features": ["image-generation"],
            "fixed_output_price_microdollars": {"1k": fixed_price},
            "status": 1,
        },
        MAGI_MODEL_ID: {
            "id": MAGI_MODEL_ID,
            "upstream_id": MAGI_ENDPOINTS[0],
            "display_name": "Sand AI MAGI-2 on fal",
            "model_type": "video",
            "input_modalities": ["text", "image", "audio", "video"],
            "output_modalities": ["video"],
            "endpoints": ["videos"],
            "supported_features": ["video-generation", "image-to-video", "native-audio"],
            "fixed_output_price_per_second_microdollars": magi_rate,
            "fixed_output_price_per_second_microdollars_by_resolution": {"1080p": magi_rate},
            "pricing_source": f"https://fal.ai/models/{MAGI_ENDPOINTS[0]}",
            "status": 1,
        },
        H3_MAX_MODEL_ID: {
            "id": H3_MAX_MODEL_ID,
            "upstream_id": H3_MAX_TEXT_UPSTREAM_ID,
            "display_name": "MiniMax H3 Max on fal",
            "model_type": "video",
            "input_modalities": ["text", "image"],
            "output_modalities": ["video"],
            "endpoints": ["videos"],
            "supported_features": ["video-generation", "image-to-video", "native-audio"],
            "fixed_output_price_per_second_microdollars": h3_rates["768p"],
            "fixed_output_price_per_second_microdollars_by_resolution": h3_rates,
            "pricing_source": H3_MAX_PRICING_URL,
            "status": 1,
        },
    }
    checked = models_requiring_canary(MANIFEST_PATH, rows)
    healthy: set[str] = set()
    if MODEL_ID in checked and _probe_generation(api_key):
        healthy.add(MODEL_ID)
    # Initial paid canaries verified the video queue/result contracts. Use the
    # authenticated catalogs above, not additional paid generations every hour.
    healthy.update({H3_MAX_MODEL_ID, MAGI_MODEL_ID}.intersection(checked))
    apply_canary_results(rows, checked_model_ids=checked, healthy_model_ids=healthy)
    guard_fixed_output_prices(MANIFEST_PATH, rows)
    _DISCOVERED_ROWS = rows

    prices = {model: ModelPrice(0, 0) for model in rows}
    errors = validate(prices, [MODEL_ID, H3_MAX_MODEL_ID, MAGI_MODEL_ID], allow_all_zero=True)
    if errors:
        raise RuntimeError("; ".join(errors))
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=PRICING_URL,
        include_in_price_index=INCLUDE_IN_PRICE_INDEX,
        notes=[f"canaried {len(checked)} new or unhealthy routes; {len(healthy)} passed"],
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_ROWS,
        source_url=CATALOG_URL,
        # Video rows carry their own pricing source. Keep the provider-level
        # source pointed at the endpoint that prices the existing FLUX route.
        pricing_source_url=PRICING_URL,
    )
