"""Public image-generation capability metadata shared by catalog and routing.

Keep this module data-only.  The control plane must describe exactly the
capabilities the attested gateway enforces; duplicating these values in route
handlers makes capability discovery drift into a security bug (callers can no
longer tell whether a parameter was honored).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Final

from trusted_router import tencent_media
from trusted_router.pricing import customer_fixed_price_microdollars
from trusted_router.provider_contracts import (
    ATLAS_IMAGES,
    FAL_JPEG_IMAGES,
    FAL_SQUARE_IMAGES,
    GEMINI_1K_IMAGES,
    OPENAI_IMAGE_26,
)

# These variants are priced per indivisible four-image job, not per PNG.
ATLAS_JOB_PRICES: Final = {"1k": 85_714}
IMAGE_JOB_COUNTS: Final = {model: 4 for model in ATLAS_IMAGES}

XAI_IMAGINE_2: Final = "x-ai/grok-imagine-image-2.0"
HY_IMAGE_NATIVE: Final = "hy-image-v3.5-preview"
NANO_BANANA_3: Final = "google/gemini-nano-banana-3"
GOOGLE_SQUARE_IMAGES: Final = (NANO_BANANA_3, *GEMINI_1K_IMAGES)
HY_IMAGE: Final = f"tencent/{HY_IMAGE_NATIVE}"
HY_IMAGE_GA_NATIVE: Final = "hy-image-v3.5"
HY_IMAGE_GA: Final = f"tencent/{HY_IMAGE_GA_NATIVE}"
HY_IMAGES: Final = {HY_IMAGE: HY_IMAGE_NATIVE, HY_IMAGE_GA: HY_IMAGE_GA_NATIVE}
# Tencent international image table: 15,000 tokens at $1.60/M, 1K only.
HY_IMAGE_PRICES: Final = {"1k": 24_000}
TENCENT_IMAGE_PRICES: Final = {
    **dict.fromkeys(HY_IMAGES, HY_IMAGE_PRICES),
    "tencent/seedream-image-v5.0-flash": {"1k": 18_000},
    "tencent/seedream-image-v5.5": {"1k": 20_000},
}
TENCENT_IMAGES: Final = {mid: mid.removeprefix("tencent/") for mid in TENCENT_IMAGE_PRICES}
# Variants implemented by the enclave. xAI's 1.5K and image-edit tariffs
# are deliberately not advertised until both request validation and billing support them.
XAI_IMAGE_PRICES: Final = {"low_1k": 40_000, "low_2k": 60_000, "medium_1k": 60_000, "medium_2k": 80_000}
# Frankfurt workspace (Global serving scope), single square 1024px output.
# Native IDs retain the provider's ".0"; public IDs follow the model family.
ALIBABA_IMAGES: Final = {
    "qwen/qwen-image-3": ("qwen-image-3.0", 24_754),
    "qwen/qwen-image-3-pro": ("qwen-image-3.0-pro", 34_380),
    "qwen/qwen-image-2.1-pro": ("qwen-image-2.1-pro", 35_333),
    "qwen/qwen-image-2.1-turbo": ("qwen-image-2.1-turbo", 14_133),
}

IMAGE_MODEL_IDS: Final[tuple[str, ...]] = (
    *ATLAS_IMAGES,
    *OPENAI_IMAGE_26,
    *ALIBABA_IMAGES,
    *GOOGLE_SQUARE_IMAGES,
    *TENCENT_IMAGES,
    *tencent_media.IMAGE,
    XAI_IMAGINE_2,
    "openai/gpt-image-2.5-flare",
    "openai/gpt-image-2.5-sunburst",
    "google/gemini-3.1-flash-image",
    "google/gemini-3.1-flash-image-preview",
    "recraft/recraftv4_1_pro",
    "recraft/recraftv4_1_utility_pro",
    "recraft/recraftv4_1",
    "recraft/recraftv4_1_utility",
    "recraft/recraftv4_pro",
    "recraft/recraftv4",
    "recraft/recraftv3",
    "recraft/recraftv2",
    "black-forest-labs/flux-2-klein-4b",
    "black-forest-labs/flux-2-klein-9b",
    "black-forest-labs/flux-2-pro",
    "black-forest-labs/flux-2-max",
    "black-forest-labs/flux-2-flex",
    "black-forest-labs/flux-3-image-klein",
    "black-forest-labs/flux-3-image",
    "black-forest-labs/flux-3-1-image",
    "black-forest-labs/flux.1-schnell",
    "decart/lucy-image-2",
    "krea/krea-2-medium",
    "krea/krea-2-large",
    "krea/krea-2-medium-turbo",
    "recraft/recraft-v4.1-flash-v2",
    "bytedance-seed/seedream-4.5",
    "bytedance-seed/seedream-5-0-flash",
    "bytedance-seed/seedream-5-0-pro",
    "fal/flux-1-schnell",
    *FAL_SQUARE_IMAGES,
)
IMAGE_MODEL_ID_SET: Final[frozenset[str]] = frozenset(IMAGE_MODEL_IDS)

# Text-to-image only until edit input modalities are priced separately.
OPENAI_IMAGE_MODEL_IDS: Final[frozenset[str]] = frozenset({
    *OPENAI_IMAGE_26,
    "openai/gpt-image-2.5-flare", "openai/gpt-image-2.5-sunburst",
})
OPENAI_IMAGE_NATIVE_SIZES: Final[tuple[str, ...]] = (
    "1024x1024", "1536x1024", "1024x1536", "1536x1152", "1152x1536",
    "1536x864", "864x1536", "1536x672",
)

GEMINI_IMAGE_MODEL_IDS: Final[frozenset[str]] = frozenset(
    {
        "google/gemini-3.1-flash-image",
        "google/gemini-3.1-flash-image-preview",
    }
)

FIXED_IMAGE_PRICES_MICRODOLLARS: Final[dict[str, dict[str, int]]] = {
    **{model: ATLAS_JOB_PRICES for model in ATLAS_IMAGES},
    XAI_IMAGINE_2: XAI_IMAGE_PRICES,
    **TENCENT_IMAGE_PRICES,
    **{model: {"1k": price} for model, (_, price) in ALIBABA_IMAGES.items()},
    "recraft/recraftv4_1_pro": {"2k": 210_000},
    "recraft/recraftv4_1_utility_pro": {"2k": 210_000},
    "recraft/recraftv4_1": {"1k": 35_000},
    "recraft/recraftv4_1_utility": {"1k": 35_000},
    "recraft/recraftv4_pro": {"2k": 250_000},
    "recraft/recraftv4": {"1k": 40_000},
    "recraft/recraftv3": {"1k": 40_000},
    "recraft/recraftv2": {"1k": 22_000},
    "black-forest-labs/flux-2-klein-4b": {"1k": 14_000},
    "black-forest-labs/flux-2-klein-9b": {"1k": 15_000},
    "black-forest-labs/flux-2-pro": {"1k": 30_000},
    "black-forest-labs/flux-2-max": {"1k": 70_000},
    "black-forest-labs/flux-2-flex": {"1k": 50_000},
    "black-forest-labs/flux-3-image-klein": {"1k": 9_000},
    "black-forest-labs/flux-3-image": {"1k": 48_000},
    "black-forest-labs/flux-3-1-image": {"1k": 30_000},
    "black-forest-labs/flux.1-schnell": {"1k": 1_364},
    "decart/lucy-image-2": {"480p": 10_000, "720p": 20_000},
    "krea/krea-2-medium": {"1k": 30_000},
    "krea/krea-2-large": {"1k": 60_000},
    "krea/krea-2-medium-turbo": {"1k": 15_000},
    "recraft/recraft-v4.1-flash-v2": {"1k": 7_000},
    "bytedance-seed/seedream-4.5": {"2k": 40_000},
    "bytedance-seed/seedream-5-0-flash": {"2k": 18_000},
    "bytedance-seed/seedream-5-0-pro": {"2k": 90_000},
    "fal/flux-1-schnell": {"1k": 3_146},
    **{mid: {"1k": spec[3]} for mid, spec in FAL_SQUARE_IMAGES.items()},
}

IMAGE_RESOLUTIONS: Final[tuple[str, ...]] = ("512", "1K", "2K", "4K")
IMAGE_ASPECT_RATIOS: Final[tuple[str, ...]] = (
    "1:1",
    "1:4",
    "1:8",
    "2:3",
    "3:2",
    "3:4",
    "4:1",
    "4:3",
    "4:5",
    "5:4",
    "8:1",
    "9:16",
    "16:9",
    "21:9",
)

# Gemini bills generated pixels as image-output tokens.  These are the
# provider-published token counts and therefore the same values the gateway
# reserves before the request and settles from the provider usage afterwards.
IMAGE_OUTPUT_TOKENS: Final[dict[str, int]] = {
    "512": 747,
    "1K": 1120,
    "2K": 1680,
    "4K": 2520,
}

# Native dimensions accepted by the normalized ``size`` parameter.  Explicit
# sizes are intentionally limited to provider-native outputs: silently scaling
# an image inside the privacy boundary would make cost and output semantics
# differ from capability discovery.
IMAGE_NATIVE_SIZES: Final[dict[str, tuple[str, str]]] = {
    "512x512": ("512", "1:1"),
    "256x1024": ("512", "1:4"),
    "192x1536": ("512", "1:8"),
    "424x632": ("512", "2:3"),
    "632x424": ("512", "3:2"),
    "448x600": ("512", "3:4"),
    "1024x256": ("512", "4:1"),
    "600x448": ("512", "4:3"),
    "464x576": ("512", "4:5"),
    "576x464": ("512", "5:4"),
    "1536x192": ("512", "8:1"),
    "384x688": ("512", "9:16"),
    "688x384": ("512", "16:9"),
    "792x168": ("512", "21:9"),
    "1024x1024": ("1K", "1:1"),
    "512x2048": ("1K", "1:4"),
    "384x3072": ("1K", "1:8"),
    "848x1264": ("1K", "2:3"),
    "1264x848": ("1K", "3:2"),
    "896x1200": ("1K", "3:4"),
    "2048x512": ("1K", "4:1"),
    "1200x896": ("1K", "4:3"),
    "928x1152": ("1K", "4:5"),
    "1152x928": ("1K", "5:4"),
    "3072x384": ("1K", "8:1"),
    "768x1376": ("1K", "9:16"),
    "1376x768": ("1K", "16:9"),
    "1584x672": ("1K", "21:9"),
    "2048x2048": ("2K", "1:1"),
    "1024x4096": ("2K", "1:4"),
    "768x6144": ("2K", "1:8"),
    "1696x2528": ("2K", "2:3"),
    "2528x1696": ("2K", "3:2"),
    "1792x2400": ("2K", "3:4"),
    "4096x1024": ("2K", "4:1"),
    "2400x1792": ("2K", "4:3"),
    "1856x2304": ("2K", "4:5"),
    "2304x1856": ("2K", "5:4"),
    "6144x768": ("2K", "8:1"),
    "1536x2752": ("2K", "9:16"),
    "2752x1536": ("2K", "16:9"),
    "3168x1344": ("2K", "21:9"),
    "4096x4096": ("4K", "1:1"),
    "2048x8192": ("4K", "1:4"),
    "1536x12288": ("4K", "1:8"),
    "3392x5056": ("4K", "2:3"),
    "5056x3392": ("4K", "3:2"),
    "3584x4800": ("4K", "3:4"),
    "8192x2048": ("4K", "4:1"),
    "4800x3584": ("4K", "4:3"),
    "3712x4608": ("4K", "4:5"),
    "4608x3712": ("4K", "5:4"),
    "12288x1536": ("4K", "8:1"),
    "3072x5504": ("4K", "9:16"),
    "5504x3072": ("4K", "16:9"),
    "6336x2688": ("4K", "21:9"),
}


def image_supported_parameters(model_id: str) -> dict[str, dict[str, object]]:
    """OpenRouter-compatible machine-readable capability descriptors."""

    n = IMAGE_JOB_COUNTS.get(model_id, 1)
    parameters: dict[str, dict[str, object]] = {
        "n": {"type": "range", "min": n, "max": n, "default": n},
    }
    if product := tencent_media.IMAGE.get(model_id):
        refs = int(product.source_image)
        fmt = "jpeg" if model_id == "tencent/wand-vega-image-2.0-flash" else "png"
        parameters.update({
            "resolution": {"type": "enum", "values": [product.resolution], "default": product.resolution},
            "output_format": {"type": "enum", "values": [fmt], "default": fmt},
            "input_references": {"type": "range", "min": refs, "max": refs},
        })
        if model_id != tencent_media.KLING_LONG:
            parameters["aspect_ratio"] = {"type": "enum", "values": ["1:1"], "default": "1:1"}
    elif model_id in OPENAI_IMAGE_26:
        parameters.update({
            "size": {"type": "enum", "values": ["1024x1024"], "default": "1024x1024"},
            "aspect_ratio": {"type": "enum", "values": ["1:1"], "default": "1:1"},
            "quality": {"type": "enum", "values": ["low"], "default": "low"},
            "output_format": {"type": "enum", "values": ["png"], "default": "png"},
            "background": {"type": "enum", "values": ["auto"], "default": "auto"},
            "input_references": {"type": "range", "min": 0, "max": 0},
        })
    elif model_id in OPENAI_IMAGE_MODEL_IDS:
        parameters.update({
            "size": {"type": "enum", "values": list(OPENAI_IMAGE_NATIVE_SIZES)},
            "aspect_ratio": {"type": "enum", "values": ["1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "21:9", "auto"], "default": "auto"},
            "quality": {"type": "enum", "values": ["auto", "low", "medium", "high", "xhigh", "max"], "default": "auto"},
            "background": {"type": "enum", "values": ["auto", "transparent", "opaque"], "default": "auto"},
            "output_format": {"type": "enum", "values": ["png", "jpeg", "webp"], "default": "png"},
            "output_compression": {"type": "range", "min": 0, "max": 100, "default": 100},
            "input_references": {"type": "range", "min": 0, "max": 0},
        })
    elif model_id == XAI_IMAGINE_2:
        parameters.update({
            "resolution": {"type": "enum", "values": ["1K", "2K"], "default": "1K"},
            "quality": {"type": "enum", "values": ["low", "medium"], "default": "medium"},
            "aspect_ratio": {"type": "enum", "values": ["1:1", "3:4", "4:3", "9:16", "16:9", "2:3", "3:2", "9:19.5", "19.5:9", "9:20", "20:9", "1:2", "2:1", "auto"], "default": "auto"},
            "input_references": {"type": "range", "min": 0, "max": 0},
        })
    elif model_id in GOOGLE_SQUARE_IMAGES:
        resolutions = ["1K", "2K"] if model_id == NANO_BANANA_3 else ["1K"]
        sizes = ["1024x1024", "2048x2048"] if model_id == NANO_BANANA_3 else ["1024x1024"]
        parameters.update({
            "resolution": {"type": "enum", "values": resolutions, "default": "1K"},
            "aspect_ratio": {"type": "enum", "values": ["1:1"], "default": "1:1"},
            "size": {"type": "enum", "values": sizes, "default": "1024x1024"},
            "input_references": {"type": "range", "min": 0, "max": 0},
        })
    elif model_id in GEMINI_IMAGE_MODEL_IDS:
        parameters.update(
            {
                "resolution": {
                    "type": "enum",
                    "values": list(IMAGE_RESOLUTIONS),
                    "default": "1K",
                },
                "aspect_ratio": {
                    "type": "enum",
                    "values": list(IMAGE_ASPECT_RATIOS),
                    "default": "1:1",
                },
                "size": {
                    "type": "enum",
                    "values": list(IMAGE_NATIVE_SIZES),
                    "default": "1024x1024",
                },
                "input_references": {"type": "range", "min": 0, "max": 14},
            }
        )
    elif model_id == "decart/lucy-image-2":
        parameters.update(
            {
                "resolution": {
                    "type": "enum",
                    "values": ["480p", "720p"],
                    "default": "720p",
                },
                "input_references": {"type": "range", "min": 1, "max": 2},
            }
        )
    else:
        fixed_prices = FIXED_IMAGE_PRICES_MICRODOLLARS.get(model_id)
        if not fixed_prices:
            raise ValueError(f"missing fixed image pricing for {model_id}")
        resolutions = [variant.upper() for variant in fixed_prices]
        parameters.update(
            {
                "resolution": {
                    "type": "enum",
                    "values": resolutions,
                    "default": resolutions[0],
                },
                "aspect_ratio": {
                    "type": "enum",
                    "values": ["1:1"],
                    "default": "1:1",
                },
                "input_references": {"type": "range", "min": 0, "max": 0},
            }
        )
    if model_id in FAL_JPEG_IMAGES:
        parameters.update({
            "size": {"type": "enum", "values": ["1024x1024"], "default": "1024x1024"},
            "output_format": {"type": "enum", "values": ["jpeg"], "default": "jpeg"},
        })
    if model_id in ATLAS_IMAGES:
        parameters.update({
            "size": {"type": "enum", "values": ["1024x1024"], "default": "1024x1024"},
            "output_format": {"type": "enum", "values": ["png"], "default": "png"},
        })
    return parameters


def image_input_modalities(model_id: str) -> list[str]:
    if model_id in {"decart/lucy-image-2", tencent_media.HIDREAM_EDIT} or model_id in GEMINI_IMAGE_MODEL_IDS:
        return ["text", "image"]
    return ["text"]


def image_pricing_by_resolution(
    model_id: str,
    prompt_price_microdollars_per_million_tokens: int,
    completion_price_microdollars_per_million_tokens: int,
    cached_price_microdollars_per_million_tokens: int | None = None,
) -> list[dict[str, object]]:
    """Return input-token and exact resolution-tier output prices."""

    if model_id in tencent_media.IMAGE:
        return [{"billable": "output_image", "unit": "token",
                 "cost_usd": completion_price_microdollars_per_million_tokens / 1_000_000_000_000}]
    if model_id in OPENAI_IMAGE_MODEL_IDS:
        rates = [
            ("input_text", prompt_price_microdollars_per_million_tokens),
            ("output_image", completion_price_microdollars_per_million_tokens),
        ]
        if cached_price_microdollars_per_million_tokens is not None:
            rates.append(("input_text_cache_read", cached_price_microdollars_per_million_tokens))
        return [{"billable": kind, "unit": "token", "cost_usd": rate / 1_000_000_000_000} for kind, rate in rates]

    fixed = FIXED_IMAGE_PRICES_MICRODOLLARS.get(model_id)
    if fixed is not None:
        return [
            {
                "billable": "output_image",
                "unit": "request" if model_id in IMAGE_JOB_COUNTS else "image",
                "variant": variant,
                "cost_usd": customer_fixed_price_microdollars(cost) / 1_000_000,
            }
            for variant, cost in fixed.items()
        ]

    input_price_per_token = Decimal(prompt_price_microdollars_per_million_tokens) / Decimal(
        1_000_000_000_000
    )
    price_per_token = Decimal(completion_price_microdollars_per_million_tokens) / Decimal(
        1_000_000_000_000
    )
    return [
        {
            "billable": billable,
            "unit": "token",
            "cost_usd": float(input_price_per_token),
        }
        for billable in (("input_text",) if model_id in GOOGLE_SQUARE_IMAGES else ("input_text", "input_image"))
    ] + [
        {
            "billable": "output_image",
            "unit": "image",
            "variant": resolution.lower(),
            "cost_usd": float(price_per_token * token_count),
        }
        for resolution, token_count in IMAGE_OUTPUT_TOKENS.items()
        if model_id != NANO_BANANA_3 or resolution in {"1K", "2K"}
        if model_id not in GEMINI_1K_IMAGES or resolution == "1K"
    ]
