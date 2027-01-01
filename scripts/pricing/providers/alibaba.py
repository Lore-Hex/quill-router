"""Alibaba Cloud Model Studio — provider-native model catalog.

The workspace endpoint publishes an OpenAI-compatible `/models` list but not
pricing. Prices below are Alibaba Cloud Model Studio's published international
per-million-token rates for the relevant model families. Unknown families are
intentionally skipped instead of published at a guessed or zero price.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from bs4 import BeautifulSoup

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_TRANSPORT_RETRIES,
    PROVIDER_FETCH_UA,
    ModelPrice,
    PriceTier,
    ProviderPricingResult,
    fetch_html,
    guard_manifest_prune,
    reconcile_manifest_tombstones,
    validate,
)
from scripts.pricing.catalog_pages import catalog_get
from scripts.pricing.manifest import apply_canary_results, models_requiring_canary, published_prices
from scripts.pricing.model_ids import remember_upstream_id
from scripts.pricing.openai_catalog import probe_openai_chat
from trusted_router import refreshed_data
from trusted_router.image_generation import ALIBABA_IMAGES
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214
from trusted_router.provider_lifecycle import (
    ALIBABA_FLASH_1214_PRICES,
    ALIBABA_OCTOBER_2026_RETIREMENT_AT,
    provider_model_retired,
)

log = logging.getLogger("pricing")

SLUG = "alibaba"
TURBO_ID = "qwen/qwen-image-2.1-turbo"
TURBO_URL = "https://www.alibabacloud.com/help/en/model-studio/qwen-image-2-1-turbo.md"
OMNI_ID = "qwen/qwen3.8-omni-flash"
OMNI_URL = "https://www.alibabacloud.com/help/en/model-studio/model-pricing.md"
# All rates of DeepSeek V4.1 Flash and its snapshots, cached input too. The page
# about the context cache stopped stating that one on 2026-12-31.
FLASH_URL = "https://www.alibabacloud.com/help/en/model-studio/deepseek-v4-1-flash.md"
FLASH_NATIVE = DEEPSEEK_FLASH_1214.removeprefix("deepseek/")
FRANKFURT = "https://ws-el6e4bpnggpx7g88.eu-central-1.maas.aliyuncs.com/compatible-mode/v1"
URL = (os.environ.get("ALIBABA_BASE_URL") or FRANKFURT) + "/models"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "alibaba.json"
# Several older families have hand-verified prices by prompt length in the
# manifest, while _price() has only the first of them.
TIERS_KEPT_BY_HAND = True

EXPECTED_MODELS = [
    "z-ai/glm-5.2",
    "moonshotai/kimi-k2.7-code",
    "deepseek/deepseek-v4-flash-0731",
    "deepseek/deepseek-v4-pro",
    "qwen/qwen3.7-flash",
    "qwen/qwen3.7-max",
    "qwen/qwen3.7-plus",
]

_DEEPSEEK_V4_FLASH_REPLACEMENTS = {
    "deepseek-v4-flash": "deepseek/deepseek-v4-flash-0731",
    "deepseek-v4-flash-us": "deepseek/deepseek-v4-flash-0731-us",
}
_DEEPSEEK_V4_FLASH_FAMILY = frozenset(
    {
        *_DEEPSEEK_V4_FLASH_REPLACEMENTS,
        "deepseek-v4-flash-0731",
        "deepseek-v4-flash-0731-us",
    }
)


def _micro(dollars_per_million: float) -> int:
    return int(round(dollars_per_million * 1_000_000))


def _canonical_model_id(native_id: str) -> str | None:
    value = native_id.strip()
    if not value:
        return None
    lowered = value.lower()
    for public, (native, _) in ALIBABA_IMAGES.items():
        if lowered == native:
            return public
    if lowered.startswith("glm-"):
        return f"z-ai/{lowered}"
    if lowered.startswith("kimi-"):
        return f"moonshotai/{lowered}"
    if lowered.startswith("deepseek-"):
        return f"deepseek/{lowered}"
    if lowered.startswith("qwen") or lowered.startswith("qwq"):
        return f"qwen/{lowered}"
    if lowered.startswith("minimax-"):
        return f"minimax/{lowered}"
    # Keep every model returned by Alibaba's authenticated OpenAI-compatible
    # catalog visible to the refresh system. Unknown families are namespaced
    # to Alibaba and enter the manifest as non-routable ``awaiting-price``
    # rows until a reviewed price rule exists; they must never be silently
    # ignored or accidentally exposed as zero-cost routes.
    if "/" in lowered:
        return lowered
    return f"alibaba/{lowered}"


def _price(native_id: str) -> ModelPrice | None:
    model = native_id.lower()
    if model.startswith("qwen3.7-flash"):
        return ModelPrice(
            tiers=[
                PriceTier(
                    max_prompt_tokens=32_000,
                    prompt_micro_per_m=_micro(0.03),
                    completion_micro_per_m=_micro(0.13),
                    prompt_cached_micro_per_m=_micro(0.006),
                ),
                PriceTier(
                    max_prompt_tokens=256_000,
                    prompt_micro_per_m=_micro(0.10),
                    completion_micro_per_m=_micro(0.40),
                    prompt_cached_micro_per_m=_micro(0.02),
                ),
                PriceTier(
                    max_prompt_tokens=None,
                    prompt_micro_per_m=_micro(0.20),
                    completion_micro_per_m=_micro(0.80),
                    prompt_cached_micro_per_m=_micro(0.04),
                ),
            ]
        )
    if model.startswith("qwen3.7-plus"):
        return ModelPrice(
            tiers=[
                PriceTier(
                    max_prompt_tokens=256_000,
                    prompt_micro_per_m=_micro(0.40),
                    completion_micro_per_m=_micro(1.60),
                    prompt_cached_micro_per_m=_micro(0.04),
                ),
                PriceTier(
                    max_prompt_tokens=None,
                    prompt_micro_per_m=_micro(1.20),
                    completion_micro_per_m=_micro(4.80),
                    prompt_cached_micro_per_m=_micro(0.12),
                ),
            ]
        )
    prompt = completion = cached = None
    if model == "qwen4-max":
        # model-pricing, Qwen-Max > Germany (Frankfurt) > Global:
        # one rate through 1M input tokens; cached is a hit, not cache creation.
        # https://www.alibabacloud.com/help/en/model-studio/model-pricing
        prompt, completion, cached = 1.413, 4.24, 0.071
    elif model == "qwen4-35b-a3b":
        # Germany (Frankfurt), Global: https://www.alibabacloud.com/help/en/model-studio/qwen4-35b-a3b
        prompt, completion, cached = 0.057, 0.339, 0.003
    elif model.startswith("glm-5."):
        prompt, completion, cached = 1.40, 4.40, 0.26
    elif model == "kimi-k2.7-code":
        prompt, completion, cached = 0.894, 3.713, 0.18
    elif model.startswith("kimi-k2."):
        prompt, completion, cached = 0.574, 3.011, 0.115
    elif model in _DEEPSEEK_V4_FLASH_FAMILY:
        prompt, completion, cached = 0.138, 0.275, 0.028
    elif model == "deepseek-v4-pro":
        prompt, completion, cached = 2.40, 4.80, 0.24
    elif model.startswith("qwen3.7-max"):
        prompt, completion, cached = 2.50, 7.50, 0.25
    elif model.startswith("qwen3.6-plus"):
        prompt, completion, cached = 0.50, 3.00, 0.05
    elif model.startswith("qwen3.6-flash"):
        prompt, completion, cached = 0.25, 1.50, 0.025
    elif model == "qwen3.6-35b-a3b":
        prompt, completion, cached = 0.375, 2.25, 0.0375
    elif model == "qwen3.6-27b":
        prompt, completion, cached = 0.60, 3.60, 0.06
    elif model.startswith("qwen3.5-flash"):
        prompt, completion, cached = 0.10, 0.40, 0.01
    elif model == "qwen3.5-397b-a17b":
        prompt, completion, cached = 0.60, 3.60, 0.06
    elif model == "qwen3.5-122b-a10b":
        prompt, completion, cached = 0.40, 3.20, 0.04
    elif model == "qwen3.5-35b-a3b":
        prompt, completion, cached = 0.25, 2.00, 0.025
    elif model == "qwen3.5-27b":
        prompt, completion, cached = 0.30, 2.40, 0.03
    elif model.startswith("qwen3.5-plus"):
        prompt, completion, cached = 0.40, 2.40, 0.04
    elif model.startswith("qwen3-vl-plus"):
        prompt, completion, cached = 0.20, 1.60, 0.02
    elif model.startswith("qwen3-vl-flash") or model.startswith("qwen3-vl-8b"):
        prompt, completion, cached = 0.05, 0.40, 0.005
    elif model.startswith("qwen-vl-ocr"):
        prompt, completion, cached = 0.07, 0.16, 0.007
    elif model.startswith("qwen3-coder-plus"):
        prompt, completion, cached = 1.00, 5.00, 0.10
    elif model.startswith("qwen3-coder-flash") or model == "qwen3-coder-next":
        prompt, completion, cached = 0.30, 1.50, 0.03
    elif model == "qwen3-coder-480b-a35b-instruct":
        prompt, completion, cached = 1.50, 7.50, 0.15
    elif model == "qwen3-coder-30b-a3b-instruct":
        prompt, completion, cached = 0.45, 2.25, 0.045
    elif model.startswith("qwen3-next-80b-a3b"):
        prompt, completion, cached = 0.15, 1.20, 0.015
    elif model == "qwen3-235b-a22b-thinking-2507":
        prompt, completion, cached = 0.23, 2.30, 0.023
    elif model == "qwen3-235b-a22b-instruct-2507":
        prompt, completion, cached = 0.23, 0.92, 0.023
    elif model == "qwen3-30b-a3b-thinking-2507":
        prompt, completion, cached = 0.20, 2.40, 0.02
    elif model == "qwen3-30b-a3b-instruct-2507":
        prompt, completion, cached = 0.20, 0.80, 0.02
    elif model == "qwen3-235b-a22b" or model.startswith("qwen3-vl-235b"):
        prompt, completion, cached = 0.70, 8.40, 0.07
    elif model == "qwen3-32b":
        prompt, completion, cached = 0.16, 0.64, 0.016
    elif model == "qwen3-30b-a3b" or model.startswith("qwen3-vl-30b") or model.startswith("qwen3-vl-32b"):
        prompt, completion, cached = 0.20, 2.40, 0.02
    elif model == "qwen3-14b":
        prompt, completion, cached = 0.35, 4.20, 0.035
    elif model == "qwen3-8b":
        prompt, completion, cached = 0.18, 2.10, 0.018
    elif model.startswith("qwen3-max"):
        prompt, completion, cached = 1.20, 6.00, 0.12
    elif model.startswith("qwen-plus"):
        prompt, completion, cached = 0.40, 4.00, 0.04
    elif model.startswith("qwen-flash") or model.startswith("qwen-mt-"):
        prompt, completion, cached = 0.05, 0.40, 0.005
    if prompt is None or completion is None:
        return None
    return ModelPrice(
        prompt_micro_per_m=_micro(prompt),
        completion_micro_per_m=_micro(completion),
        prompt_cached_micro_per_m=_micro(cached or 0),
    )


UPSTREAM_ID_MAP: dict[str, str] = {}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}


def _manifest_row(
    *,
    model_id: str,
    native_id: str,
    source_row: dict[str, Any],
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": model_id,
        "upstream_id": native_id,
        "display_name": native_id.replace("-", " ").title(),
        "title": native_id,
        "model_type": "chat",
        "endpoints": ["chat/completions"],
    }
    created = source_row.get("created")
    if isinstance(created, int) and not isinstance(created, bool) and created > 0:
        row["created"] = created
    if native_id.startswith("qwen3.7-"):
        row["context_length"] = 1_048_576
    if native_id == "qwen4-35b-a3b":
        row.update(context_length=1_000_000, max_output_tokens=131_072,
                   input_modalities=["text", "image"], output_modalities=["text"])
    if model_id == OMNI_ID:
        row.update(context_length=1_000_000, max_output_tokens=131_072,
                   input_modalities=["text"], output_modalities=["text"])
    if native_id.startswith("qwen3.7-flash"):
        row["input_modalities"] = ["text", "image"]
        row["output_modalities"] = ["text"]
    if native_id.startswith("deepseek-v4-flash"):
        row["context_length"] = 1_000_000
        row["input_modalities"] = ["text"]
        row["output_modalities"] = ["text"]
    replacement = _DEEPSEEK_V4_FLASH_REPLACEMENTS.get(native_id.lower())
    if replacement is not None:
        row["retirement_at"] = (
            ALIBABA_OCTOBER_2026_RETIREMENT_AT.isoformat().replace("+00:00", "Z")
        )
        row["replacement_model_id"] = replacement
    return row


def _turbo_price(source: str) -> ModelPrice:
    # The billed unit is compiled into the gateway. A different region or
    # unit cannot be substituted by an automatic price refresh.
    section = re.search(r"(?ms)^## Pricing\b(.*?)(?:^## |\Z)", source)
    tabs = re.findall(r'(?s)<Tab title="Germany \(Frankfurt\)">(.*?)</Tab>', section[1] if section else "")
    if (not re.search(r"(?m)^# qwen-image-2\.1-turbo\s*$", source)
            or len(tabs) != 1 or "Scope: Global" not in tabs[0]):
        raise ValueError("alibaba: missing Frankfurt Turbo pricing")
    rows = [[cell.get_text(strip=True) for cell in row.find_all(["th", "td"])]
            for row in BeautifulSoup(tabs[0], "html.parser").select("table tr")]
    rate = f"{ALIBABA_IMAGES[TURBO_ID][1] / 1_000_000:.6f}"
    if rows != [["Billing Item", "Price (USD)", "Unit"], ["Image Generation", rate, "Per image"]]:
        raise ValueError("alibaba: Frankfurt Turbo tariff differs from gateway")
    return ModelPrice(0, 0)


def _omni_price(source: str) -> ModelPrice:
    header = ["Model ID", "Service Deployment Scope", "Input unit price (per million tokens)",
              "Cache hit input unit price (per million tokens)", "Output unit price (per million tokens)"]
    rates: list[list[str]] = []
    for tab in re.findall(r'(?s)<Tab title="Germany \(Frankfurt\)">(.*?)</Tab>', source):
        fields: list[str] = []
        for line in tab.splitlines():
            if not line.strip().startswith("|"):
                continue
            cells = [cell.strip().strip("*`") for cell in line.strip().strip("|").split("|")]
            if cells[0] == "Model ID":
                fields = cells
            if cells[:2] == ["qwen3.8-omni-flash", "Global"]:
                if fields != header or len(cells) != 5:
                    raise ValueError("alibaba: unrecognized Frankfurt Omni units")
                rates.append([cell.replace(r"\$", "$") for cell in cells[2:]])
    if len(rates) != 1 or not all(re.fullmatch(r"\$\d+(?:\.\d{1,6})?", rate) for rate in rates[0]):
        raise ValueError("alibaba: missing or ambiguous Frankfurt Omni pricing")
    prompt, cached, completion = [int(Decimal(rate[1:]) * 1_000_000) for rate in rates[0]]
    if not (0 < cached <= prompt and completion > 0):
        raise ValueError("alibaba: invalid Frankfurt Omni prices")
    return ModelPrice(prompt_micro_per_m=prompt, prompt_cached_micro_per_m=cached, completion_micro_per_m=completion)


# The hours that provider_lifecycle bills by (_tencent_period), as Model Studio
# states them. It keeps no calendar of the public holidays.
_FLASH_PEAK_HOURS = (
    "Peak hours are 9:00\u201312:00 and 14:00\u201318:00, Monday to Friday (UTC+8); all other times are off-peak "
    "hours. Weekends (including makeup workdays) and Chinese public holidays are off-peak all day."
)


def _flash_tariff(source: str) -> ModelPrice:
    """Verify both sides of the runtime schedule; snapshot the off-peak base."""
    sections = [part for part in re.split(r"(?m)^ {0,3}(?=#{1,3} )", source) if part.startswith(f"### `{FLASH_NATIVE}`")]
    prices = [part for part in re.split(r"(?m)^ {0,3}(?=#### )", "".join(sections)) if part.startswith("#### Model Price")]
    if len(sections) != 1 or len(prices) != 1:
        raise ValueError("alibaba: missing or ambiguous Flash 1214 section")
    # The hours stand above the tabs of the regions, so they hold for each.
    if _FLASH_PEAK_HOURS not in prices[0].partition("<Tab ")[0]:
        raise ValueError("alibaba: unexpected Flash 1214 price schedule")
    tabs = re.findall(r'(?s)<Tab title="Germany \(Frankfurt\)">(.*?)</Tab>', prices[0])
    lines = [line.strip() for line in "\n".join(tabs).splitlines() if line.strip()]
    if len(tabs) != 1 or [line for line in lines if "|" not in line] != ["Deployment scope: Global"]:
        raise ValueError("alibaba: unexpected Frankfurt Flash 1214 scope or terms")
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines if "|" in line]
    peak = ALIBABA_FLASH_1214_PRICES["peak"]
    base = ALIBABA_FLASH_1214_PRICES["off_peak"]
    expected = {
        "Input (off-peak)": base.prompt_microdollars_per_million_tokens,
        "Input (peak)": peak.prompt_microdollars_per_million_tokens,
        "Output (off-peak)": base.completion_microdollars_per_million_tokens,
        "Output (peak)": peak.completion_microdollars_per_million_tokens,
        "Input (cache hit, off-peak)": base.prompt_cached_microdollars_per_million_tokens,
        "Input (cache hit, peak)": peak.prompt_cached_microdollars_per_million_tokens,
    }
    if (rows[:1] != [["Billing item", "Price (USD)", "Unit"]]
            or any(len(row) != 3 or any(set(cell) != {"-"} for cell in row) for row in rows[1:2])
            or rows[2:] != [[item, str(Decimal(rate or 0) / 1_000_000), "per million tokens"] for item, rate in expected.items()]):
        raise ValueError("alibaba: missing, changed or ambiguous Frankfurt Flash 1214 tariff")
    return ModelPrice(prompt_micro_per_m=base.prompt_microdollars_per_million_tokens,
                      completion_micro_per_m=base.completion_microdollars_per_million_tokens,
                      prompt_cached_micro_per_m=base.prompt_cached_microdollars_per_million_tokens)


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    api_key = (
        os.environ.get("ALIBABA_API_KEY")
        or os.environ.get("DASHSCOPE_API_KEY")
        or os.environ.get("ALIYUN_API_KEY")
    )
    headers = {"User-Agent": PROVIDER_FETCH_UA, "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    transport = httpx.HTTPTransport(retries=PROVIDER_FETCH_TRANSPORT_RETRIES)
    with httpx.Client(
        timeout=PROVIDER_FETCH_TIMEOUT,
        follow_redirects=True,
        transport=transport,
    ) as client:
        response = catalog_get(client, URL, headers=headers)
        response.raise_for_status()
        payload = response.json()

    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        rows = []

    prices: dict[str, ModelPrice] = {}
    manifest_rows: dict[str, dict[str, Any]] = {}
    UPSTREAM_ID_MAP.clear()
    for row in rows:
        if not isinstance(row, dict):
            continue
        native_id = row.get("id")
        if not isinstance(native_id, str):
            continue
        model_id = _canonical_model_id(native_id)
        if model_id is None:
            continue
        if provider_model_retired(SLUG, model_id, native_id):
            continue
        if model_id == DEEPSEEK_FLASH_1214:
            if native_id != FLASH_NATIVE or model_id in manifest_rows or URL != FRANKFURT + "/models":
                raise ValueError("alibaba: ambiguous Flash 1214 identity or region")
            # /models currently exposes identity only. Never override a new
            # upstream rate shape with a document from another billing scope.
            if any(k in row for k in ("pricing", "price", "billing")):
                raise ValueError("alibaba: review new Flash 1214 API rates before using document fallback")
        manifest_rows[model_id] = _manifest_row(
            model_id=model_id,
            native_id=native_id,
            source_row=row,
        )
        price = _price(native_id)
        if price is None:
            continue
        remember_upstream_id(UPSTREAM_ID_MAP, model_id, native_id)
        prices[model_id] = price

    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    # The compatible-mode listing omits two directly qualified Frankfurt
    # SKUs. A public price alone must not introduce an unreviewed route.
    known = {r["id"]: r for r in json.loads(MANIFEST_PATH.read_text())["models"]}
    on_sale = published_prices(MANIFEST_PATH, on_sale=True)
    holds: dict[str, str] = {}

    def stated(mid: str, url: str, read: Callable[[str], ModelPrice]) -> ModelPrice | None:
        """The price on a model's own page, which must not stop the other models.

        On 2026-12-31 one page lost one price, and all of Alibaba's stood still.
        A model on sale keeps its price, another one counts as not listed, and
        the review list names it.
        """
        try:
            return read(fetch_html(url))
        except Exception as exc:
            log.warning("pricing.model_page_unread slug=%s model=%s err=%s message=%r",
                        SLUG, mid, type(exc).__name__, str(exc)[:300])
            kept = f"kept the price of {mid}" if mid in on_sale else f"kept {mid} off sale"
            holds[mid] = f"{kept}: its price page cannot be read, or does not state the price that we bill"
            if mid not in on_sale:
                manifest_rows.pop(mid, None)
            return on_sale.get(mid)

    for mid in (TURBO_ID, OMNI_ID):
        native = mid.removeprefix("qwen/")
        if mid not in manifest_rows and known.get(mid, {}).get("upstream_id") != native:
            continue
        if provider_model_retired(SLUG, mid, native):
            continue
        price = stated(mid, TURBO_URL, _turbo_price) if mid == TURBO_ID else stated(mid, OMNI_URL, _omni_price)
        if price is None:
            continue
        if mid == OMNI_ID:  # An image has no token price to publish.
            prices[mid] = price
            remember_upstream_id(UPSTREAM_ID_MAP, mid, native)
        manifest_rows.setdefault(mid, _manifest_row(model_id=mid, native_id=native, source_row={}))
    flash = stated(DEEPSEEK_FLASH_1214, FLASH_URL, _flash_tariff) if DEEPSEEK_FLASH_1214 in manifest_rows else None
    if flash is not None:
        prices[DEEPSEEK_FLASH_1214] = flash
        if DEEPSEEK_FLASH_1214 not in holds:
            manifest_rows[DEEPSEEK_FLASH_1214]["pricing_source"] = FLASH_URL
        remember_upstream_id(UPSTREAM_ID_MAP, DEEPSEEK_FLASH_1214, FLASH_NATIVE)
        checked = models_requiring_canary(MANIFEST_PATH, {DEEPSEEK_FLASH_1214})
        if checked:
            healthy = probe_openai_chat(
                base_url=FRANKFURT, api_key=api_key, model=FLASH_NATIVE, max_tokens=128,
                extra_body={"enable_thinking": False}, require_model_match=True,
                require_visible_content=True, require_usage=True,
            )
            apply_canary_results(manifest_rows, checked_model_ids=checked, healthy_model_ids=checked if healthy else set())
            if not healthy:
                holds[DEEPSEEK_FLASH_1214] = "provider-canary-failed"
    _DISCOVERED_MANIFEST_ROWS = manifest_rows
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        price_holds=holds,
        source="api",
        fetched_url=URL,
        notes=["Alibaba /models does not include prices; family rates come from published Model Studio pricing."],
    )


def _apply_price(row: dict[str, Any], price: ModelPrice) -> None:
    first = price.tiers[0]
    row["input_token_price_per_m"] = first.prompt_micro_per_m
    row["output_token_price_per_m"] = first.completion_micro_per_m
    if first.prompt_cached_micro_per_m is not None:
        row["cached_input_token_price_per_m"] = first.prompt_cached_micro_per_m
    else:
        row.pop("cached_input_token_price_per_m", None)

    if len(price.tiers) == 1:
        row.pop("price_tiers", None)
        return
    row["price_tiers"] = [
        {
            "max_prompt_tokens": tier.max_prompt_tokens,
            "input_token_price_per_m": tier.prompt_micro_per_m,
            "output_token_price_per_m": tier.completion_micro_per_m,
            **(
                {"cached_input_token_price_per_m": tier.prompt_cached_micro_per_m}
                if tier.prompt_cached_micro_per_m is not None
                else {}
            ),
        }
        for tier in price.tiers
    ]


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    """Refresh Alibaba routes from the workspace's authoritative model feed."""

    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    rows = raw.get("models")
    if not isinstance(rows, list):
        raise RuntimeError("alibaba manifest has no models list")
    if not _DISCOVERED_MANIFEST_ROWS:
        guarded = guard_manifest_prune(rows, [], provider_slug=SLUG)
        if guarded is rows:
            return ["alibaba: kept old manifest (mass-prune guard)"]
        raise RuntimeError("alibaba discovery returned no supported model rows")

    existing_by_id = {
        row["id"]: row
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    present_rows: dict[str, dict[str, Any]] = {}
    updated: list[str] = []
    for model_id, discovered in sorted(_DISCOVERED_MANIFEST_ROWS.items()):
        existing = existing_by_id.get(model_id)
        if existing is None:
            row = dict(discovered)
        else:
            # The live /models feed carries only id/object/created. Preserve
            # richer curated metadata while refreshing route identity and
            # availability from the authoritative feed.
            row = dict(existing)
            row["id"] = discovered["id"]
            row["upstream_id"] = discovered["upstream_id"]
            if "created" in discovered:
                row["created"] = discovered["created"]
        if model_id in ALIBABA_IMAGES and discovered["upstream_id"] == ALIBABA_IMAGES[model_id][0]:
            row.update(model_type="image", endpoints=["images"], input_modalities=["text"],
                       output_modalities=["image"], supported_features=["image-generation"],
                       fixed_output_price_microdollars={"1k": ALIBABA_IMAGES[model_id][1]},
                       input_token_price_per_m=0, output_token_price_per_m=0)
        if model_id == DEEPSEEK_FLASH_1214:
            row.update(context_length=1_000_000, max_output_tokens=384_000, input_modalities=["text"],
                       output_modalities=["text"])
            if "pricing_source" in discovered:
                row["pricing_source"] = discovered["pricing_source"]
                row.pop("cache_pricing_source", None)
            if "routable" in discovered:
                row.pop("routable_reason", None)
                row.pop("unresolved_since", None)
                row.update(discovered)
        price = result.prices.get(model_id)
        if price is not None:
            _apply_price(row, price)
            updated.append(model_id)
        present_rows[model_id] = row

    refreshed_rows = reconcile_manifest_tombstones(
        rows,
        present_rows,
        priced_ids=set(result.prices) | {mid for mid in ALIBABA_IMAGES if mid in present_rows
                                         and present_rows[mid].get("upstream_id") == ALIBABA_IMAGES[mid][0]},
        source=result.source,
    )
    guarded = guard_manifest_prune(rows, refreshed_rows, provider_slug=SLUG)
    if guarded is rows:
        return ["alibaba: kept old manifest (mass-prune guard)"]

    previous_ids = set(existing_by_id)
    current_ids = {
        row["id"]
        for row in guarded
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    appended = sorted(current_ids - previous_ids)
    raw["models"] = guarded
    raw["source"] = URL
    raw["price_source"] = "https://www.alibabacloud.com/help/en/model-studio/model-pricing"
    raw["generated_at"] = (
        datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    raw["model_count"] = len(guarded)
    MANIFEST_PATH.write_text(
        json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    suffix = f", appended {len(appended)}" if appended else ""
    return [
        f"alibaba: refreshed provider_models/alibaba.json "
        f"({len(updated)} priced rows{suffix})"
    ]
