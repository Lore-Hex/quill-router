"""Tencent TokenHub Singapore catalog, joined to its regional USD prices."""

from __future__ import annotations

import json
import math
import os
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from bs4 import BeautifulSoup, Tag

from scripts.pricing.base import ModelPrice, PriceTier, ProviderPricingResult, fetch_html
from scripts.pricing.manifest import apply_canary_results, models_requiring_canary
from scripts.pricing.model_ids import canonicalize_unqualified_model_id
from scripts.pricing.providers import tencent_cloud_api
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec
from trusted_router import refreshed_data, tencent_media
from trusted_router.image_generation import (
    HY_IMAGE_NATIVE,
    TENCENT_IMAGE_PRICES,
    TENCENT_IMAGES,
)
from trusted_router.provider_contracts import (
    TENCENT_KIMI_CACHE_MODELS,
    TENCENT_KINFRA_DIMENSIONS,
    TENCENT_KINFRA_VL,
)
from trusted_router.provider_lifecycle import (
    TENCENT_HY4_LIST_PRICE,
    TENCENT_HY4_PROMOTION_END_AT,
    TENCENT_HY4_PROMOTION_PRICE,
    TENCENT_HY4_PROMOTION_START_AT,
    TENCENT_OFF_PEAK_PRICES,
    provider_retirements,
)

SLUG = "tencent"
BASE_URL = "https://tokenhub-intl.tencentcloudmaas.com/v1"
URL = f"{BASE_URL}/models"
# The international documentation mirror served the first-party tables without
# the main site's JavaScript challenge until 2026-11-19, when it began to 301
# to www.tencentcloud.com, which answers with that challenge instead of the
# document. Region tabs must stay separate.
PRICING_URL = "https://intl.cloud.tencent.com/document/product/1300/78937"
MODELS_DOC_URL = "https://intl.cloud.tencent.com/document/product/1300/78934"
# Marker sets of the EdgeOne bot-challenge variants served in place of a
# document: the 2026-11-19 cookie script, and from 2026-11-30 the
# EOJsChallengeSDK interstitial (no tables, no cookie names). A response is a
# challenge only when it has no table and carries every marker of one variant.
# Never solve or evade it: name it so the hold says why, and keep the committed
# manifest until it expires.
_BOT_CHALLENGE_MARKER_SETS = (
    ("__tst_status", "EO_Bot_Ssid"),
    ("TEOJsChallengeSdk", "EOJsChallengeSDK"),
)
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "tencent.json"
MANIFEST_STALE_FALLBACK = True
_METADATA: dict[str, dict[str, Any]] = {}
_MODEL_NAMES: dict[str, str] = {}
# Prices from the signed TokenHub API, keyed by native ID, when this refresh
# has a Tencent Cloud API credential; None means the documentation path.
_API_PRICES: dict[str, ModelPrice] | None = None
_EXPLICIT_MAP: dict[str, str] = {}
_SCHEDULED_NAMES = {"deepseek-v4.1-flash", "deepseek-v4.1-flash-1214", "deepseek-v4-flash 0731 ga", "deepseek-v4-pro 0813 ga"}
_UNSUPPORTED_PRICE_NAMES = {
    # Unreviewed schedule; do not inherit a similarly named DeepSeek tariff.
    "deepseek-v4.1-flash-1017",
    # TokenHub classifies this input-only decision meter as Text. Not chat.
    "hy-decision-v0.1-flash",
}
# The Singapore table labels these "Vendor Direct"; DescribeModelList omits
# that label on their display names. Never borrow a Tencent-hosted tariff.
_VENDOR_DIRECT_IDS = frozenset({
    "deepseek/deepseek-flash", "deepseek-v4-pro-202606", "deepseek-v4-flash-202605",
    "deepseek/deepseek-v4-flash-vision-exp",
})
_PRICE_HEADERS = [
    "Model Name", "Condition (token)", "Peak/Off-Peak Billing",
    "Input Tokens (USD / million tokens)", "Output Tokens (USD / million tokens)",
    "Cache (USD / million tokens)",
]
_API_PARAMETER_HEADER = "Model (API Parameter)"
_CACHE_WRITE_HEADERS = [
    "Cache Write - 5min (USD / million tokens)", "Cache Write - 1h (USD / million tokens)",
]
_HY4_DISCOUNT_NOTICE = (
    "Hy4 Limited-Time Discount Notes: From the date of this notice until 23:59:59 "
    "on December 31, 2026 (Beijing Time), Hy4 model inference fees are settled at "
    "50% of the list price. The discount applies only to usage actually incurred "
    "during the above period. After the period expires, the model fees will be "
    "settled at the list price again."
)


def _name(value: str) -> str:
    return " ".join(value.casefold().split())


def _document(url: str) -> str:
    html = fetch_html(url)
    if "<table" not in html and any(
        all(marker in html for marker in markers) for markers in _BOT_CHALLENGE_MARKER_SETS
    ):
        raise ValueError("tencent: documentation host served a JavaScript bot challenge, not the document")
    return html


def canonical_model_id(native_id: str) -> str | None:
    if native_id in TENCENT_KIMI_CACHE_MODELS:
        return TENCENT_KIMI_CACHE_MODELS[native_id]
    if native_id.startswith("hy"):
        return f"tencent/{native_id.lower()}"
    if native_id.startswith("step-"):
        return f"stepfun/{native_id.lower()}"
    return canonicalize_unqualified_model_id(native_id)


def _rows(table: Tag) -> list[list[str]]:
    """Expand real HTML rowspans, including Tencent's zero-span placeholders."""
    result: list[list[str]] = []
    pending: dict[int, tuple[str, int]] = {}
    for tr in table.find_all("tr"):
        values: list[str] = []
        cells = iter(tr.find_all(["th", "td"], recursive=False))
        cell = next(cells, None)
        while cell is not None or len(values) in pending:
            col = len(values)
            if col in pending:
                value, remaining = pending.pop(col)
                values.append(value)
                if remaining > 1:
                    pending[col] = (value, remaining - 1)
                if cell is not None and cell.get("rowspan") == "0":
                    cell = next(cells, None)
                continue
            assert cell is not None
            if cell.get("rowspan") == "0" or int(str(cell.get("colspan", 1))) != 1:
                raise ValueError("tencent: ambiguous price table span")
            value = cell.get_text(" ", strip=True).replace("\ufeff", "").strip()
            span = int(str(cell.get("rowspan", 1)))
            if span > 1:
                pending[col] = (value, span - 1)
            values.append(value)
            cell = next(cells, None)
        result.append(values)
    if pending:
        raise ValueError("tencent: incomplete table rowspan")
    return result


def _tokens(value: str) -> int | None:
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([km]?)", value.lower())
    if match is None:
        return None
    return int(Decimal(match[1]) * {"": 1, "k": 1024, "m": 1024 * 1024}[match[2]])


def parse_models(html: str) -> dict[str, dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    for table in soup.find_all("table"):
        rows = _rows(table)
        if not rows or len(rows[0]) != 6 or "Supported Capabilities" not in rows[0]:
            continue
        metadata: dict[str, dict[str, Any]] = {}
        for cells in rows[1:]:
            if len(cells) != 6:
                raise ValueError("tencent: malformed model capabilities row")
            name, native_ids, capabilities, context, _max_input, max_output = cells
            # Vendor-direct aliases can have different prices and weights from
            # Tencent hosting. Do not collapse them into one canonical route.
            if "Vendor Direct" in name or "discontinued" in name.lower():
                continue
            features = [feature for label, feature in (
                ("Function Calling", "function-calling"),
                ("Structured Output", "json-mode"),
                ("Deep Reasoning", "reasoning-effort"),
                ("Caching", "prompt-cache"),
            ) if label in capabilities]
            for native_id in native_ids.split():
                if canonical_model_id(native_id) is None:
                    continue
                row: dict[str, Any] = {
                    "price_name": _name(name), "supported_features": features,
                    "context_length": _tokens(context), "max_output_tokens": _tokens(max_output),
                    "input_modalities": ["text"], "output_modalities": ["text"],
                }
                if "Image" in capabilities or "Multimodal Understanding" in capabilities:
                    row["input_modalities"].append("image")
                metadata[native_id] = row
        if not metadata:
            raise ValueError("tencent: empty language model table")
        return metadata
    raise ValueError("tencent: missing language model capabilities table")


def _singapore_table(html: str) -> Tag:
    soup = BeautifulSoup(html, "html.parser")
    for tabs in soup.select(".tse-tabs"):
        labels = [label.get_text(" ", strip=True) for label in tabs.select(".tse-tabs__item-label")]
        panels = tabs.select(":scope > .tse-tabs__cont")
        if "Singapore" not in labels or len(labels) != len(panels):
            continue
        table = panels[labels.index("Singapore")].find("table")
        if table is not None and "Peak/Off-Peak Billing" in table.get_text():
            return table
    raise ValueError("tencent: missing Singapore language-model USD price table")


def parse_prices(html: str) -> dict[str, ModelPrice]:
    rows = _rows(_singapore_table(html))
    # Tencent added the API model parameter as the second column on
    # 2026-11-10. Rows stay keyed by display name, which the capability
    # table maps to native IDs; drop only that exact column.
    if rows and rows[0][:2] == ["Model Name", _API_PARAMETER_HEADER]:
        rows = [row[:1] + row[2:] for row in rows]
    if not rows or rows[0] not in (_PRICE_HEADERS, _PRICE_HEADERS + _CACHE_WRITE_HEADERS):
        raise ValueError("tencent: unexpected pricing columns, currency or units")
    grouped: dict[str, list[tuple[str, str, PriceTier]]] = {}
    unsupported_cache_writes: set[str] = set()
    for cells in rows[1:]:
        if len(cells) != len(rows[0]):
            raise ValueError("tencent: malformed pricing row")
        name, condition, period, prompt, completion, cache = cells[:6]
        if any(value != "-" for value in cells[6:]):
            # PriceTier cannot represent explicit cache-write charges. Exclude
            # the entire model, including any other tiers, until supported.
            unsupported_cache_writes.add(_name(name))
        values = [int(Decimal(value) * 1_000_000) for value in (prompt, completion)]
        cached = None if cache == "-" else int(Decimal(cache) * 1_000_000)
        if min(values) <= 0 or cached is not None and not 0 <= cached <= values[0]:
            raise ValueError("tencent: invalid token price")
        grouped.setdefault(_name(name), []).append((condition, period, PriceTier(None, *values, cached)))
    prices: dict[str, ModelPrice] = {}
    for name, entries in grouped.items():
        if "vendor direct" in name or name in unsupported_cache_writes or name in _UNSUPPORTED_PRICE_NAMES:
            continue
        if name in _SCHEDULED_NAMES and [e[1] for e in entries] != ["OFF-PEAK", "PEAK"]:
            raise ValueError("tencent: scheduled pricing format changed; review runtime billing")
        if len(entries) == 1 and entries[0][:2] == ("-", "-"):
            prices[name] = ModelPrice(tiers=[entries[0][2]])
        elif [e[1] for e in entries] == ["OFF-PEAK", "PEAK"] and all(e[0] == "-" for e in entries):
            if name not in _SCHEDULED_NAMES:
                continue  # Unpriced until the runtime can bill its schedule.
            low, high = (entry[2] for entry in entries)
            if (high.prompt_micro_per_m, high.completion_micro_per_m, high.prompt_cached_micro_per_m) != (
                low.prompt_micro_per_m * 2, low.completion_micro_per_m * 2,
                None if low.prompt_cached_micro_per_m is None else low.prompt_cached_micro_per_m * 2,
            ):
                raise ValueError("tencent: peak multiplier changed; review billing schedule")
            prices[name] = ModelPrice(tiers=[low])
        elif [e[0] for e in entries] == ["Input length (0, 512k]", "Input length 512k+"] and all(e[1] == "-" for e in entries):
            low, high = (entry[2] for entry in entries)
            prices[name] = ModelPrice(tiers=[PriceTier(512 * tencent_cloud_api.PRICE_TIER_K, low.prompt_micro_per_m, low.completion_micro_per_m, low.prompt_cached_micro_per_m), high])
        else:
            raise ValueError(f"tencent: unsupported pricing condition for {name}")
    if "hy4" in grouped:
        expected = TENCENT_HY4_LIST_PRICE
        price = prices.get("hy4")
        if price is None or price.tiers != [PriceTier(
            None, expected.prompt_microdollars_per_million_tokens,
            expected.completion_microdollars_per_million_tokens,
            expected.prompt_cached_microdollars_per_million_tokens,
        )]:
            raise ValueError("tencent: HY4 list tariff changed; review runtime billing")
        notice = " ".join(BeautifulSoup(html, "html.parser").get_text(" ", strip=True).split())
        if _HY4_DISCOUNT_NOTICE not in notice:
            raise ValueError("tencent: HY4 promotion changed; review runtime billing")
    return prices


def _api_credentials() -> tuple[str, str] | None:
    secret_id = os.environ.get(tencent_cloud_api.SECRET_ID_ENV, "").strip()
    secret_key = os.environ.get(tencent_cloud_api.SECRET_KEY_ENV, "").strip()
    return (secret_id, secret_key) if secret_id and secret_key else None


def _now() -> datetime:
    return datetime.now(UTC)


def _pre_offline_ids() -> frozenset[str]:
    """Native IDs TokenHub may list as pre-offline yet still serve: the announced
    retirements whose cutover has not come. An unannounced pre-offline row stays out."""
    now = _now()
    return frozenset(
        native_id for entry in provider_retirements()
        if entry.provider == SLUG and now < entry.effective_at
        for native_id in entry.upstream_ids
    )


def _hy4_list_price(price: ModelPrice) -> ModelPrice:
    """HY4's manifest price is its list tariff; the runtime applies the promotion."""
    expected = TENCENT_HY4_LIST_PRICE
    promotion = TENCENT_HY4_PROMOTION_PRICE
    tier = (price.tiers[0].prompt_micro_per_m, price.tiers[0].completion_micro_per_m,
            price.tiers[0].prompt_cached_micro_per_m) if len(price.tiers) == 1 else None
    list_tier = PriceTier(
        None, expected.prompt_microdollars_per_million_tokens,
        expected.completion_microdollars_per_million_tokens,
        expected.prompt_cached_microdollars_per_million_tokens,
    )
    if price.tiers == [list_tier]:
        return price
    # The API may quote the rate in force. Accept the reviewed promotion only
    # inside its window, and store the list tariff the runtime discounts.
    if TENCENT_HY4_PROMOTION_START_AT <= _now() < TENCENT_HY4_PROMOTION_END_AT and tier == (
        promotion.prompt_microdollars_per_million_tokens,
        promotion.completion_microdollars_per_million_tokens,
        promotion.prompt_cached_microdollars_per_million_tokens,
    ):
        return ModelPrice(tiers=[list_tier])
    raise ValueError("tencent: HY4 list tariff changed; review runtime billing")


def _committed_rows() -> dict[str, dict[str, Any]]:
    try:
        manifest = json.loads(MANIFEST_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return {
        str(row["upstream_id"]): row for row in manifest.get("models", [])
        if isinstance(row, dict) and row.get("upstream_id")
    }


def _api_models(credentials: tuple[str, str]) -> tuple[dict[str, dict[str, Any]], dict[str, ModelPrice]]:
    """Model metadata and prices from the signed TokenHub DescribeModelList."""
    scheduled = frozenset(
        native for native in (model_id.split("/", 1)[1] for model_id in TENCENT_OFF_PEAK_PRICES)
    )
    models = tencent_cloud_api.fetch_model_list(*credentials)
    specs, prices = tencent_cloud_api.parse_model_list(
        models,
        scheduled_ids=scheduled, excluded_ids=_VENDOR_DIRECT_IDS.union(_UNSUPPORTED_PRICE_NAMES),
        pre_offline_ids=_pre_offline_ids(),
        sold_ids=frozenset(native for native, row in _committed_rows().items() if row.get("routable") is not False),
    )
    if "hy4" in prices:
        prices["hy4"] = _hy4_list_price(prices["hy4"])
    # The API has no capability flags in the documented form. Keep each
    # model's reviewed features and modalities; new models start text-only.
    committed = _committed_rows()
    documented: dict[str, dict[str, Any]] = {}
    for mid in (*tencent_media.METERED, tencent_media.MUREKA):
        native = mid.removeprefix("tencent/")
        matches = [m for m in models if m.get("ModelId") == native]
        if len(matches) == 1 and tencent_cloud_api.qualified_media_tariff(matches[0]):
            documented[native] = _media_row(mid)
    for native in TENCENT_IMAGES.values():
        matches = [item for item in models if item.get("ModelId") == native]
        if len(matches) == 1 and tencent_cloud_api.qualified_image_tariff(matches[0]):
            documented[native] = {"model_type": "image"}
    for native_id, spec in specs.items():
        if spec["model_type"] == "Embedding":
            if native_id in TENCENT_KINFRA_DIMENSIONS and spec["context_length"] == 32768 and native_id in prices:
                family = "VL" if native_id in TENCENT_KINFRA_VL else "Text"
                documented[native_id] = {
                    "id": f"tencent/{native_id}", "upstream_id": native_id,
                    "display_name": f"Kinfra {family} Embedding " + native_id.split("-")[-1].upper(),
                    "model_type": "embedding", "context_length": spec["context_length"],
                    "endpoints": ["embeddings"], "input_modalities": ["text"],
                    "output_modalities": ["embeddings"], "status": 1,
                }
            continue
        known = committed.get(native_id, {})
        documented[native_id] = {
            "price_name": native_id,
            "supported_features": list(known.get("supported_features", [])),
            "context_length": spec["context_length"] or known.get("context_length"),
            "max_output_tokens": spec["max_output_tokens"] or known.get("max_output_tokens"),
            "input_modalities": list(known.get("input_modalities", ["text"])),
            "output_modalities": list(known.get("output_modalities", ["text"])),
        }
    return documented, prices


def _media_row(mid: str) -> dict[str, Any]:
    native = mid.removeprefix("tencent/")
    common: dict[str, Any] = {
        "id": mid, "upstream_id": native, "status": 1, "routable": True,
        "pricing_source": "https://www.tencentcloud.com/document/product/1300/78937",
    }
    if mid == tencent_media.MUREKA:
        return {**common, "display_name": "Mureka Music 9.5", "model_type": "music",
                "endpoints": ["audio/music"], "billing_unit": "request",
                "input_modalities": ["text"], "output_modalities": ["audio"],
                "fixed_request_price_microdollars": tencent_media.INSTRUMENTAL_MICROS}
    product = tencent_media.METERED[mid]
    video = mid in tencent_media.VIDEO
    kind = "video" if video else "image"
    return {
        **common, "display_name": product.name, "model_type": kind,
        "endpoints": [kind + "s"], "billing_unit": "output_tokens",
        "input_modalities": ["text", "image"] if product.source_image else ["text"],
        "output_modalities": [kind], "max_output_tokens": product.limit,
        **({"output_token_price_per_m_by_resolution": {product.resolution: tencent_media.RATE}} if video else {}),
    }


def _image_row(source: dict[str, Any]) -> dict[str, Any]:
    # Reviewed separately from DescribeModelList's chat tariffs. The enclave
    # requires one square 1K PNG and the exact meter for the chosen checkpoint.
    native = str(source.get("id", ""))
    if native not in TENCENT_IMAGES.values() or source.get("status") != "online":
        raise ValueError("tencent: image model is not available")
    return {
        "id": f"tencent/{native}", "upstream_id": native, "title": native,
        "display_name": {
            "seedream-image-v5.0-flash": "Seedream 5.0 Flash",
            "seedream-image-v5.5": "Seedream 5.5",
            "hy-image-v3.5-preview": "Hy-Image-3.5-preview",
            "hy-image-v3.5": "Hy-Image-3.5",
        }[native],
        "model_type": "image",
        "endpoints": ["images"], "input_modalities": ["text"], "output_modalities": ["image"],
        "supported_features": ["image-generation"], "status": 1, "routable": True,
        "fixed_output_price_microdollars": dict(TENCENT_IMAGE_PRICES[f"tencent/{native}"]),
        "pricing_source": "https://www.tencentcloud.com/document/product/1300/78937",
        **({"created": 1790035200} if native == HY_IMAGE_NATIVE else {}),
    }


def _normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    global _API_PRICES
    _METADATA.clear()
    _MODEL_NAMES.clear()
    _EXPLICIT_MAP.clear()
    _API_PRICES = None
    credentials = _api_credentials()
    if credentials is not None:
        documented, _API_PRICES = _api_models(credentials)
    else:
        documented = parse_models(_document(MODELS_DOC_URL))
    normalized: list[dict[str, Any]] = []
    pre_offline = _pre_offline_ids()
    for source in rows:
        native_id = str(source.get("id", ""))
        mid = f"tencent/{native_id}"
        if mid in tencent_media.METERED or mid == tencent_media.MUREKA:
            if source.get("status") == "online" and native_id in documented:
                if mid in _METADATA:
                    raise ValueError("tencent: duplicate media product")
                _METADATA[mid] = documented[native_id]
            continue
        if native_id in TENCENT_KINFRA_DIMENSIONS:
            embedding = documented.get(native_id)
            if source.get("status") == "online" and embedding and embedding.get("model_type") == "embedding":
                if embedding["id"] in _METADATA:
                    raise ValueError("tencent: duplicate text embedding")
                _METADATA[embedding["id"]] = embedding
            continue
        if native_id in TENCENT_IMAGES.values():
            if source.get("status") == "online" and (
                native_id == HY_IMAGE_NATIVE or documented.get(native_id, {}).get("model_type") == "image"
            ):
                _METADATA[f"tencent/{native_id}"] = _image_row(source)
            continue
        model_id = canonical_model_id(native_id)
        metadata = documented.get(native_id)
        available = source.get("status") == "online" or (source.get("status") == "pre-offline" and native_id in pre_offline)
        if not available or model_id is None or metadata is None:
            continue
        _EXPLICIT_MAP[native_id] = model_id
        _MODEL_NAMES[model_id] = metadata["price_name"]
        _METADATA[model_id] = {key: value for key, value in metadata.items() if key != "price_name" and value is not None}
        normalized.append({**source, **_METADATA[model_id]})
    return normalized


def _load_prices() -> dict[str, ModelPrice]:
    prices = _API_PRICES if _API_PRICES is not None else parse_prices(_document(PRICING_URL))
    result = {model_id: prices[name] for model_id, name in _MODEL_NAMES.items() if name in prices}
    for model_id, expected in TENCENT_OFF_PEAK_PRICES.items():
        price = result.get(model_id)
        if price is None:
            continue
        tier = price.tiers[0]
        if (tier.prompt_micro_per_m, tier.completion_micro_per_m, tier.prompt_cached_micro_per_m) != (
            expected.prompt_microdollars_per_million_tokens,
            expected.completion_microdollars_per_million_tokens,
            expected.prompt_cached_microdollars_per_million_tokens,
        ):
            raise ValueError(f"tencent: scheduled price changed for {model_id}; review runtime billing")
    return result


CATALOG = DirectOpenAIProvider(
    DirectOpenAIProviderSpec(
        slug=SLUG, base_url=BASE_URL, api_key_env="TENCENT_API_KEY",
        explicit_model_map=_EXPLICIT_MAP, normalize_rows=_normalize_rows,
        price_loader=_load_prices, pricing_source_url=PRICING_URL,
        # Published combo leaves have a pinned provider set in catalog_registry.
        operator_hold_reasons={"deepseek/deepseek-v4-pro-0813": "immutable-release-route-set"},
        canary_max_tokens=256, canary_expected_content="PONG",
        canary_require_usage=True, canary_require_model_match=True,
        canary_prompt="Reply exactly PONG",
        expected_models=("tencent/hy3", "z-ai/glm-5.3-flash"),
    ), manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map


def _probe_embedding(native: str, key: str) -> bool:
    vl = native in TENCENT_KINFRA_VL
    try:
        response = httpx.post(
            BASE_URL + ("/embeddings/multimodal" if vl else "/embeddings"),
            headers={"Authorization": "Bearer " + key},
            json={"model": native, "input": [{"type": "text", "text": "PONG"}] if vl else ["PONG"],
                  "encoding_format": "float"},
            follow_redirects=False, timeout=20,
        )
        if response.status_code != 200:
            return False
        body = response.json()
        row, = body["data"]
        vector = row["embedding"]
        count, total = body["usage"]["prompt_tokens"], body["usage"]["total_tokens"]
        details = body["usage"]["prompt_tokens_details"]
        return ("error" not in body and body["model"] == native and type(row["index"]) is int and row["index"] == 0
                and type(count) is int and type(total) is int and count == total and 0 < count <= 32768
                and isinstance(details, dict) and type(details.get("text_tokens")) is int
                and details["text_tokens"] == count and not details.get("image_tokens")
                and not details.get("video_tokens") and not body["usage"].get("completion_tokens")
                and isinstance(vector, list) and len(vector) == TENCENT_KINFRA_DIMENSIONS[native]
                and all(type(v) in (float, int) and math.isfinite(v) for v in vector))
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OverflowError):
        return False


def fetch() -> ProviderPricingResult:
    result = CATALOG.fetch()
    if _API_PRICES is not None:
        result.fetched_url = tencent_cloud_api.SOURCE_URL
        result.notes.append("Singapore model tariffs from signed TokenHub DescribeModelList")
        result.price_index_model_ids = frozenset(result.prices)
        embeddings = {mid: row for mid, row in _METADATA.items() if row.get("model_type") == "embedding"}
        for mid, row in embeddings.items():
            native = row["upstream_id"]
            result.prices[mid] = _API_PRICES[native]
            UPSTREAM_ID_MAP[mid] = native
        checked = models_requiring_canary(CATALOG.manifest_path, set(embeddings))
        key = os.environ["TENCENT_API_KEY"]
        healthy = {mid for mid in checked if _probe_embedding(embeddings[mid]["upstream_id"], key)}
        apply_canary_results(embeddings, checked_model_ids=checked, healthy_model_ids=healthy)
        CATALOG.discovered_rows.update(embeddings)
    for model_id, row in CATALOG.discovered_rows.items():
        row.update(_METADATA.get(model_id, {}))
    for mid in (*tencent_media.METERED, tencent_media.MUREKA):
        if mid not in _METADATA:
            continue
        if mid in result.prices or mid in CATALOG.discovered_rows:
            raise ValueError("tencent: conflicting media product")
        CATALOG.discovered_rows[mid] = _METADATA[mid]
        UPSTREAM_ID_MAP[mid] = _METADATA[mid]["upstream_id"]
        if mid != tencent_media.MUREKA:
            result.prices[mid] = ModelPrice(tiers=[PriceTier(None, 0, tencent_media.RATE, None)])
    for mid, native in TENCENT_IMAGES.items():
        if mid not in _METADATA:
            continue
        if mid in result.prices or mid in CATALOG.discovered_rows:
            raise ValueError("tencent: conflicting image chat route or tariff")
        CATALOG.discovered_rows[mid] = _METADATA[mid]
        UPSTREAM_ID_MAP[mid] = native
    return result


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    return CATALOG.write_provider_manifest(
        result, pricing_source_url=result.fetched_url,
        qualified_fixed_image_prices=TENCENT_IMAGE_PRICES,
    )
