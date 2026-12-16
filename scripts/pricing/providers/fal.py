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
from trusted_router.provider_contracts import FAL_JPEG_IMAGES, FAL_KONTEXT_IMAGES, FAL_SQUARE_IMAGES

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


def _price_for_1024_square(
    payload: object, endpoint: str = UPSTREAM_ID, units: Decimal = Decimal("1.048576"),
) -> int:
    # Schnell uses literal megapixels. Other endpoints meter the same
    # 1024px square differently, as confirmed by X-Fal-Billable-Units.
    if endpoint in {"ideogram/v4", "ideogram/v4/fast", "ideogram/v4/instant"}:
        unit = "units"
    elif endpoint in {FAL_SQUARE_IMAGES[mid][0] for mid in FAL_KONTEXT_IMAGES}:
        unit = "images"
    else:
        unit = "megapixels"
    microdollars = _unit_price(payload, endpoint, unit) * units * 1_000_000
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


def _valid_canary_image(payload: object, image_format: str = "png") -> bool:
    if not isinstance(payload, dict):
        return False
    images = payload.get("images")
    nsfw = payload.get("has_nsfw_concepts")
    if not isinstance(images, list) or len(images) != 1 or not isinstance(nsfw, list) or len(nsfw) != 1 or nsfw[0] is not False:
        return False
    image = images[0]
    if not isinstance(image, dict) or image.get("width") != 1024 or image.get("height") != 1024:
        return False
    if image_format not in {"png", "jpeg"} or image.get("content_type") != f"image/{image_format}":
        return False
    url = image.get("url")
    prefix = f"data:image/{image_format};base64,"
    if not isinstance(url, str) or not url.startswith(prefix):
        return False
    try:
        raw = base64.b64decode(url[len(prefix) :], validate=True)
        with Image.open(BytesIO(raw)) as decoded:
            if decoded.format != image_format.upper() or decoded.size != (1024, 1024):
                return False
            decoded.load()
            return True
    except (binascii.Error, OSError, ValueError):
        return False


def _square_prices(client: httpx.Client, api_key: str) -> dict[str, int]:
    endpoints = [spec[0] for spec in FAL_SQUARE_IMAGES.values()]
    headers = _headers(api_key)
    url = str(httpx.URL(CATALOG_URL, params={"endpoint_id": endpoints}))
    catalog = catalog_get(client, url, headers=headers).raise_for_status().json()
    prices = client.get(
        f"{CATALOG_URL}/pricing", params={"endpoint_id": ",".join(endpoints)}, headers=headers,
    ).raise_for_status().json()
    result: dict[str, int] = {}
    for mid, (native, _, units, expected) in FAL_SQUARE_IMAGES.items():
        if not _catalog_has_route(catalog, native):
            raise RuntimeError(f"fal: {native} not active in provider catalog")
        price = _price_for_1024_square(prices, native, Decimal(units))
        if price != expected:
            raise RuntimeError(f"fal: {native} price differs from attested gateway")
        result[mid] = price
    return result


def _probe_generation(api_key: str, mid: str = MODEL_ID) -> bool:
    body: dict[str, Any] = {
        "prompt": "A single black dot centered on a white background",
        "image_size": {"width": 1024, "height": 1024},
        "num_images": 1, "enable_safety_checker": True, "output_format": "png", "sync_mode": True,
    }
    url = RUN_URL
    if mid == MODEL_ID:
        body.update(num_inference_steps=4, acceleration="none")
    else:
        url = f"https://fal.run/{FAL_SQUARE_IMAGES[mid][0]}"
        if mid == "krea/krea-3":
            del body["num_images"]
        if mid in FAL_JPEG_IMAGES:
            del body["enable_safety_checker"]
            body.update(safety_tolerance="1", output_format="jpeg")
        if mid in FAL_KONTEXT_IMAGES:
            del body["image_size"]
            body["aspect_ratio"] = "1:1"
    try:
        response = httpx.post(
            url,
            headers={**_headers(api_key), "X-Fal-Store-IO": "0", "X-App-Fal-Disable-Fallback": "true"},
            json=body,
            timeout=90,
            follow_redirects=False,
        )
        if mid != MODEL_ID:
            units = response.headers.get_list("X-Fal-Billable-Units")
            if len(units) != 1 or Decimal(units[0]) != Decimal(FAL_SQUARE_IMAGES[mid][2]):
                return False
        return response.status_code == 200 and _valid_canary_image(response.json(), body["output_format"])
    except (httpx.HTTPError, InvalidOperation, TypeError, ValueError):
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
        squares = _square_prices(client, api_key)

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
    for mid, price in squares.items():
        native, label, _, _ = FAL_SQUARE_IMAGES[mid]
        rows[mid] = {
            **rows[MODEL_ID], "id": mid, "upstream_id": native, "display_name": f"{label} on fal",
            "pricing_source": f"{CATALOG_URL}/pricing?endpoint_id={native}",
            "fixed_output_price_microdollars": {"1k": price},
        }
    checked = models_requiring_canary(MANIFEST_PATH, rows)
    healthy: set[str] = set()
    for mid in sorted(checked - {H3_MAX_MODEL_ID, MAGI_MODEL_ID}):
        if _probe_generation(api_key, mid):
            healthy.add(mid)
    # Initial paid canaries verified the video queue/result contracts. Use the
    # authenticated catalogs above, not additional paid generations every hour.
    healthy.update({H3_MAX_MODEL_ID, MAGI_MODEL_ID}.intersection(checked))
    apply_canary_results(rows, checked_model_ids=checked, healthy_model_ids=healthy)
    guard_fixed_output_prices(MANIFEST_PATH, rows)
    _DISCOVERED_ROWS = rows

    prices = {mid: ModelPrice(0, 0) for mid in rows}
    errors = validate(
        prices, [MODEL_ID, H3_MAX_MODEL_ID, MAGI_MODEL_ID, *FAL_SQUARE_IMAGES], allow_all_zero=True,
    )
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
