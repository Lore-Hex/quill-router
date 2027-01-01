"""Tencent Cloud API 3.0 TokenHub model list: first-party international prices.

``DescribeModelList`` (service ``tokenhub``, version ``2026-03-22``) returns
each model's ``ModelChargingInfo`` with per-dimension prices and a localized
price unit. Called on the international endpoint with ``X-TC-Language: en-US``
it is the same tariff the international documentation tables publish, without
the documentation site's bot challenge. It needs a CAM SecretId/SecretKey
(TC3-HMAC-SHA256); the TokenHub inference API key cannot sign it.

Every response is parsed fail-closed: a non-USD or non-per-million-token unit
rejects the whole response, and a model whose charging shape the runtime
cannot bill (separate thinking, image or search charges, unknown tiers, a
peak price that no one has reviewed) is left unpriced. So is a model that TR
does not sell yet with a rate of zero or a cache rate above its input rate; at
a model on sale such a rate rejects the response. The log names unpriced models.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from scripts.pricing.base import PROVIDER_FETCH_UA, ModelPrice, PriceTier, _provider_client
from trusted_router.provider_contracts import (
    TENCENT_KIMI_CACHE_MODELS,
    TENCENT_KINFRA_DIMENSIONS,
    TENCENT_KINFRA_VL,
)

log = logging.getLogger("pricing")

HOST = "tokenhub.intl.tencentcloudapi.com"
ENDPOINT = f"https://{HOST}/"
SERVICE = "tokenhub"
VERSION = "2026-03-22"
ACTION = "DescribeModelList"
REGION = "ap-singapore"
SITE = "international"
SOURCE_URL = f"{ENDPOINT}?Action={ACTION}&Version={VERSION}"
SECRET_ID_ENV = "TENCENTCLOUD_SECRET_ID"  # noqa: S105 - environment variable name
SECRET_KEY_ENV = "TENCENTCLOUD_SECRET_KEY"  # noqa: S105 - environment variable name
PAGE_LIMIT = 100
MAX_PAGES = 20
# Tencent notice 101622: from Nov 24, billing tiers (not model limits) use SI units.
PRICE_TIER_K = 1_000
# The names that the API has had for the two price levels of a model, without
# spaces. Both pairs say that a prompt of exactly 512k is a short one.
_LONG_PROMPTS = re.compile(r"Input(length)?([0-9.]+[km]\+|>[0-9.]+[km])", re.I)
_SHORT_PROMPTS = re.compile(r"Input(length)?([(\[]0,[0-9.]+[km]\]|≤[0-9.]+[km])", re.I)

# Byte-for-byte the official tencentcloud-sdk-python-common signing.
_SIGNED_HEADERS = "content-type;host"
_CONTENT_TYPE = "application/json"
# "USD/million tokens", "USD / 1M tokens", "$/1M Tokens", "美元/百万tokens".
_USD_PER_MILLION_TOKENS = re.compile(
    r"(?:usd|us\$|\$|美元)\s*/\s*(?:1\s*m|1,000,000|1000000|million|百万|m)\s*(?:tokens?|词元)",
    re.IGNORECASE,
)
_BILLED_PRICE_NAMES = ("Input", "Output", "Cache")
# Batch prices apply only to Tencent's batch API, which TR does not use.
_IGNORED_PRICE_NAMES = frozenset({"BatchInput", "BatchOutput", "BatchCache"})
_EMPTY_PRICES = frozenset({"", "-", "0", "0.0", "0.00"})


class UnusablePrice(ValueError):
    """A rate of zero, or a cache rate above the input rate."""


Post = Callable[[dict[str, str], bytes], Any]


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def tc3_headers(
    *, secret_id: str, secret_key: str, payload: bytes, timestamp: int, action: str = ACTION,
) -> dict[str, str]:
    """Signed request headers per Tencent Cloud's TC3-HMAC-SHA256 scheme."""
    date = datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d")
    canonical_request = "\n".join([
        "POST", "/", "",
        f"content-type:{_CONTENT_TYPE}\nhost:{HOST}\n",
        _SIGNED_HEADERS, hashlib.sha256(payload).hexdigest(),
    ])
    scope = f"{date}/{SERVICE}/tc3_request"
    string_to_sign = "\n".join([
        "TC3-HMAC-SHA256", str(timestamp), scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])
    signing_key = _hmac(_hmac(_hmac(f"TC3{secret_key}".encode(), date), SERVICE), "tc3_request")
    signature = hmac.new(signing_key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        "Authorization": (
            f"TC3-HMAC-SHA256 Credential={secret_id}/{scope}, "
            f"SignedHeaders={_SIGNED_HEADERS}, Signature={signature}"
        ),
        "Content-Type": _CONTENT_TYPE,
        "Host": HOST,
        "X-TC-Action": action,
        "X-TC-Timestamp": str(timestamp),
        "X-TC-Version": VERSION,
        "X-TC-Region": REGION,
        "X-TC-Language": "en-US",
    }


def _http_post(headers: dict[str, str], payload: bytes) -> Any:
    with _provider_client(follow_redirects=False) as client:
        response = client.post(ENDPOINT, content=payload, headers={**headers, "User-Agent": PROVIDER_FETCH_UA})
        response.raise_for_status()
        return response.json()


def fetch_model_list(
    secret_id: str, secret_key: str, *, post: Post = _http_post,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[dict[str, Any]]:
    """Every page of DescribeModelList from the international endpoint."""
    models: list[dict[str, Any]] = []
    for page in range(MAX_PAGES):
        payload = json.dumps({"Limit": PAGE_LIMIT, "Offset": page * PAGE_LIMIT}, separators=(",", ":")).encode()
        headers = tc3_headers(
            secret_id=secret_id, secret_key=secret_key, payload=payload,
            timestamp=int(clock().timestamp()),
        )
        body = post(headers, payload)
        response = body.get("Response") if isinstance(body, dict) else None
        if not isinstance(response, dict):
            raise ValueError("tencent: TokenHub API returned no Response object")
        error = response.get("Error")
        if isinstance(error, dict):
            # The code names the cause (AuthFailure.*, UnauthorizedOperation);
            # never echo the message, which can quote request material.
            raise ValueError(f"tencent: TokenHub API {ACTION} failed: {error.get('Code', 'unknown')}")
        page_models = response.get("ModelSet")
        total = response.get("TotalCount")
        if not isinstance(page_models, list) or not isinstance(total, int):
            raise ValueError("tencent: TokenHub API response has no ModelSet/TotalCount")
        models.extend(row for row in page_models if isinstance(row, dict))
        if not page_models or len(models) >= total:
            if len(models) != total:
                raise ValueError("tencent: TokenHub API model count does not match TotalCount")
            if not models:
                raise ValueError("tencent: TokenHub API returned no models")
            return models
    raise ValueError("tencent: TokenHub API pagination did not terminate")


def tokens(value: object) -> int | None:
    """Tencent writes sizes like ``128k`` and ``1M`` in binary units."""
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([km]?)", str(value or "").strip().lower())
    if match is None:
        return None
    return int(Decimal(match[1]) * {"": 1, "k": 1024, "m": 1024 * 1024}[match[2]])


def _micro(value: object, *, unit: object) -> int:
    if not isinstance(unit, str) or _USD_PER_MILLION_TOKENS.fullmatch(unit.strip()) is None:
        # A CNY unit means the domestic site answered; any other unit means
        # the tariff changed shape. Neither may become a USD price.
        raise ValueError(f"tencent: TokenHub API price unit is not USD per million tokens: {unit!r}")
    try:
        micro = Decimal(str(value).strip()) * 1_000_000
    except InvalidOperation as exc:
        raise ValueError("tencent: TokenHub API price is not a number") from exc
    if micro != micro.to_integral_value() or micro < 0:
        raise ValueError("tencent: TokenHub API price is not a whole microdollar amount")
    return int(micro)


def _international(model: Mapping[str, Any]) -> bool:
    access = model.get("ModelAccessInfo")
    regions = access.get("ModelSiteRegions") if isinstance(access, dict) else None
    return isinstance(regions, list) and any(
        isinstance(entry, dict) and entry.get("Site") == SITE
        and REGION in (entry.get("Regions") or [])
        for entry in regions
    )


def _charged(item: Mapping[str, Any], key: str) -> bool:
    return str(item.get(key) or "").strip() not in _EMPTY_PRICES


def _tier(
    info: Mapping[str, Any], *, scheduled: bool, max_prompt_tokens: int | None,
) -> PriceTier | None:
    """One charging block, or None when the runtime cannot bill its shape."""
    if info.get("ChargeUnit") != "TOKEN":
        return None
    items: dict[str, Mapping[str, Any]] = {}
    for item in info.get("ChargingItems") or []:
        if not isinstance(item, dict):
            raise ValueError("tencent: malformed TokenHub API charging item")
        name = str(item.get("PriceName", ""))
        if name in _IGNORED_PRICE_NAMES:
            continue
        if name not in _BILLED_PRICE_NAMES:
            if _charged(item, "Price") or _charged(item, "PeakPrice"):
                return None  # e.g. a separate Thinking, image or search charge
            continue
        if name in items:
            raise ValueError(f"tencent: duplicate TokenHub API {name} price")
        items[name] = item
    if "Input" not in items or "Output" not in items:
        return None
    off_peak = {name: _micro(item.get("Price"), unit=item.get("PriceUnit")) for name, item in items.items()}
    peak = {
        name: _micro(item.get("PeakPrice"), unit=item.get("PriceUnit"))
        for name, item in items.items() if _charged(item, "PeakPrice")
    }
    if scheduled:
        # The runtime bills these at 2x during Beijing peak hours; the manifest
        # carries the off-peak rate. Any other relationship needs review.
        if peak != {name: value * 2 for name, value in off_peak.items()}:
            raise ValueError("tencent: scheduled pricing format changed; review runtime billing")
    elif peak:
        return None  # The runtime bills a schedule only for reviewed models.
    prompt, completion, cached = off_peak["Input"], off_peak["Output"], off_peak.get("Cache")
    if min(prompt, completion) <= 0 or cached is not None and not 0 <= cached <= prompt:
        raise UnusablePrice("tencent: invalid token price")
    return PriceTier(max_prompt_tokens, prompt, completion, cached)


def _tier_bounds(name: object) -> list[int]:
    return [
        int(Decimal(number) * {"k": PRICE_TIER_K, "m": PRICE_TIER_K ** 2}[unit.lower()])
        for number, unit in re.findall(r"([0-9]+(?:\.[0-9]+)?)\s*([kKmM])", str(name or ""))
    ]


def _kimi_price(info: Mapping[str, Any]) -> ModelPrice | None:
    """Require exactly the cache-write multipliers the frozen billing snapshot uses."""
    items = info.get("ChargingItems")
    if not isinstance(items, list) or len(items) != 5 or not all(isinstance(i, dict) for i in items):
        return None
    by_name = {i.get("PriceName"): i for i in items}
    if set(by_name) != {"Input", "Output", "Cache", "WriteCache5Min", "WriteCache1Hour"}:
        return None
    if any(_charged(i, "PeakPrice") for i in items):
        return None
    base = {**info, "ChargingItems": [by_name[name] for name in _BILLED_PRICE_NAMES]}
    tier = _tier(base, scheduled=False, max_prompt_tokens=None)
    if tier is None:
        return None
    for name, factor in (("WriteCache5Min", 1), ("WriteCache1Hour", 2)):
        item = by_name[name]
        if _micro(item.get("Price"), unit=item.get("PriceUnit")) != tier.prompt_micro_per_m * factor:
            return None
    return ModelPrice(tiers=[tier])


def qualified_media_tariff(model: Mapping[str, Any]) -> bool:
    """The vendor meter, not a per-second or per-image estimate, is authoritative."""
    from trusted_router import tencent_media

    mid = f"tencent/{model.get('ModelId')}"
    music = mid == tencent_media.MUREKA
    if (not music and mid not in tencent_media.METERED) or not _international(model):
        return False
    if model.get("Status") != "online" or model.get("ModelType") != ("Speech" if music else "Vision"):
        return False
    infos = model.get("ModelChargingInfo")
    if not isinstance(infos, list) or len(infos) != 1 or not isinstance(infos[0], dict):
        return False
    info = infos[0]
    items = info.get("ChargingItems")
    if (info.get("ChargeUnit") != "TOKEN" or info.get("Type") != "Uniform" or info.get("Scenario")
            or not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items)):
        return False
    if items[0].get("PriceName") != "Token" or any(i.get("PriceName") != "" for i in items[1:]):
        return False
    if any(_charged(i, "PeakPrice") or _micro(i.get("Price"), unit=i.get("PriceUnit")) != tencent_media.RATE for i in items):
        return False
    if music:
        return [i.get("Usage") for i in items if i.get("Specification") == "bgm generation"] == ["93750 tokens/song"]
    return True


def qualified_image_tariff(model: Mapping[str, Any]) -> bool:
    """Only the exact signed USD schedules for the tested single 1K PNG contracts."""
    native = model.get("ModelId")
    if (native not in ("hy-image-v3.5", "seedream-image-v5.0-flash", "seedream-image-v5.5") or model.get("Status") != "online"
            or model.get("ModelType") != "Vision" or not _international(model)):
        return False
    infos = model.get("ModelChargingInfo")
    if not isinstance(infos, list) or len(infos) != 1 or not isinstance(infos[0], dict):
        return False
    info = infos[0]
    items = info.get("ChargingItems")
    if (info.get("ChargeUnit") != "TOKEN" or info.get("Type") != "Uniform" or info.get("Scenario")
            or not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items)):
        return False
    if any(_charged(i, "PeakPrice") or _micro(i.get("Price"), unit=i.get("PriceUnit")) != 1_600_000 for i in items):
        return False
    if items[0].get("PriceName") != "Token" or any(i.get("PriceName") != "" for i in items[1:]):
        return False
    if native == "hy-image-v3.5":
        return len(items) == 1
    # Normalize full-width punctuation from the signed Singapore pricing rows.
    schedule = [(i.get("Specification", ""), str(i.get("Usage", "")).replace("\uff1a", ":").replace("\uff1b", ";"))
                for i in items[1:]]
    if native == "seedream-image-v5.0-flash":
        return schedule == [("", "11250 tokens/ image")]
    return schedule == [
        ("92.1w\u2264 Output image resolution \u2264 261w", "Input image:5000 tokens/image; Output image:12500 tokens/image"),
        ("261w\uff1cOutput image resolution \u2264 463w", "Input image:5000 tokens/image; Output image:21875 tokens/image"),
    ]


def text_embedding_price(model: Mapping[str, Any]) -> ModelPrice | None:
    """Only the text meter: the gateway sends no media and rejects non-text usage."""
    native = model.get("ModelId")
    if native not in TENCENT_KINFRA_DIMENSIONS:
        return None
    infos = model.get("ModelChargingInfo")
    if not isinstance(infos, list) or len(infos) != 1 or not isinstance(infos[0], dict):
        return None
    info = infos[0]
    items = info.get("ChargingItems")
    if (info.get("ChargeUnit") != "TOKEN" or info.get("Type") != "Uniform" or info.get("Scenario")
            or not isinstance(items, list) or not all(isinstance(i, dict) for i in items)):
        return None
    expected = {"TextInput", "ImageInput", "VideoInput"} if native in TENCENT_KINFRA_VL else {"TextInput"}
    by_name = {i.get("PriceName"): i for i in items}
    if len(items) != len(expected) or set(by_name) != expected or any(_charged(i, "PeakPrice") for i in items):
        return None
    item = by_name["TextInput"]
    price = _micro(item.get("Price"), unit=item.get("PriceUnit"))
    if price <= 0:
        raise UnusablePrice("tencent: invalid token price")
    return ModelPrice(price, 0)


def model_price(model: Mapping[str, Any], *, scheduled: bool) -> ModelPrice | None:
    infos = [info for info in model.get("ModelChargingInfo") or [] if isinstance(info, dict)]
    if not infos or len({info.get("Scenario") or "" for info in infos}) != 1:
        return None
    if model.get("ModelId") in TENCENT_KIMI_CACHE_MODELS:
        if (scheduled or len(infos) != 1 or infos != model.get("ModelChargingInfo")
                or infos[0].get("Type") != "Uniform" or infos[0].get("Scenario")):
            return None
        return _kimi_price(infos[0])
    if len(infos) == 1 and infos[0].get("Type") == "Uniform":
        tier = _tier(infos[0], scheduled=scheduled, max_prompt_tokens=None)
        return None if tier is None else ModelPrice(tiers=[tier])
    if len(infos) == 2 and all(info.get("Type") == "Tiered" for info in infos) and not scheduled:
        # e.g. "Input length (0, 512k]" then "Input length 512k+": the first
        # block's upper bound must be the only size the second names. Since
        # 2026-12-31 the API sends "Input>512k" and then "Input≤512k".
        names = [str(info.get("Name") or "") for info in infos]
        log.info("pricing.tiers slug=tencent model=%s names=%s", model.get("ModelId"), names)
        first, second = (re.sub(r"\s", "", name) for name in names)
        if _LONG_PROMPTS.fullmatch(first) and _SHORT_PROMPTS.fullmatch(second):
            infos = infos[::-1]
        low_bounds, high_bounds = _tier_bounds(infos[0].get("Name")), _tier_bounds(infos[1].get("Name"))
        if not low_bounds or set(high_bounds) != {max(low_bounds)}:
            return None
        low = _tier(infos[0], scheduled=False, max_prompt_tokens=max(low_bounds))
        high = _tier(infos[1], scheduled=False, max_prompt_tokens=None)
        return None if low is None or high is None else ModelPrice(tiers=[low, high])
    return None


def parse_model_list(
    models: list[dict[str, Any]], *, scheduled_ids: frozenset[str], excluded_ids: frozenset[str] = frozenset(),
    pre_offline_ids: frozenset[str] = frozenset(), sold_ids: frozenset[str] = frozenset(),
) -> tuple[dict[str, dict[str, Any]], dict[str, ModelPrice]]:
    """Map native IDs (and their aliases) to model specs and USD prices.

    SOLD_IDS are the native IDs on sale. Left unpriced, one of them would stay on
    sale at its old price until the next refresh, so its unusable price is an error.
    """
    specs: dict[str, dict[str, Any]] = {}
    prices: dict[str, ModelPrice] = {}
    for model in models:
        model_id = model.get("ModelId")
        if not isinstance(model_id, str) or not _international(model):
            continue
        status = model.get("Status")
        if status != "online" and not (status == "pre-offline" and model_id in pre_offline_ids):
            continue
        names = f"{model.get('ModelName', '')} {model.get('DisplayName', '')}".casefold()
        # Vendor-direct aliases can have different prices and weights from
        # Tencent hosting. Do not collapse them into one canonical route.
        if "vendor direct" in names:
            continue
        if model.get("ModelType") not in {"Text", "Embedding"}:
            continue
        native_ids = [model_id, *(alias for alias in model.get("ExtraModelIds") or [] if isinstance(alias, str))]
        if model_id in TENCENT_KIMI_CACHE_MODELS and model.get("ModelType") != "Text":
            continue
        if model_id in TENCENT_KIMI_CACHE_MODELS or model.get("ModelType") == "Embedding":
            native_ids = [model_id]
        else:
            native_ids = [native for native in native_ids if native not in TENCENT_KIMI_CACHE_MODELS]
        if any(native_id in excluded_ids for native_id in native_ids):
            continue
        spec_source = model.get("ModelSpec")
        spec: dict[str, Any] = spec_source if isinstance(spec_source, dict) else {}
        row = {
            "context_length": tokens(spec.get("ContextLength")),
            "max_output_tokens": tokens(spec.get("MaxOutputToken")),
            "model_type": model.get("ModelType"),
        }
        scheduled = model_id in scheduled_ids
        try:
            price = (text_embedding_price(model) if model.get("ModelType") == "Embedding"
                     else model_price(model, scheduled=scheduled))
        except UnusablePrice as exc:
            if scheduled or not sold_ids.isdisjoint(native_ids):
                raise ValueError(f"{exc} for {model_id}") from exc
            price = None
        for native_id in native_ids:
            # Neither a price schedule nor a retirement exception transfers to aliases.
            if (scheduled and native_id not in scheduled_ids) or (status == "pre-offline" and native_id != model_id):
                continue
            specs[native_id] = row
            if price is not None:
                prices[native_id] = price
    if not prices:
        raise ValueError("tencent: TokenHub API returned no international USD token prices")
    unpriced = sorted(specs.keys() - prices.keys())
    if unpriced:
        log.info("pricing.unpriced slug=tencent models=%s", ",".join(unpriced))
    return specs, prices
