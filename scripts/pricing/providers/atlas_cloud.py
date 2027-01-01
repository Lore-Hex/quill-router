"""Atlas Cloud chat catalog and separately quoted Youchuan image jobs."""

from __future__ import annotations

import os
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_TRANSPORT_RETRIES,
    PROVIDER_FETCH_UA,
    ModelPrice,
    PriceTier,
    ProviderPricingResult,
    fetch_catalog_json,
    validate,
)
from scripts.pricing.catalog_pages import catalog_get
from scripts.pricing.manifest import (
    apply_canary_results,
    guard_fixed_output_prices,
    models_requiring_canary,
    write_discovered_chat_manifest,
)
from scripts.pricing.openai_catalog import (
    discover_openai_chat_catalog,
    dollars_per_token_to_micro_per_m,
    openai_model_price,
    positive_int,
    probe_openai_chat,
)
from trusted_router import refreshed_data
from trusted_router.image_generation import ATLAS_JOB_PRICES
from trusted_router.provider_contracts import ATLAS_IMAGES, DEEPSEEK_FLASH_1214

SLUG = "atlas-cloud"
URL = "https://api.atlascloud.ai/v1/models"
TARIFF_URL = "https://api.atlascloud.ai/api/v1/models"
QUOTE_URL = "https://api.atlascloud.ai/api/v1/model/calculate"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "atlas-cloud.json"
EXPECTED_MODELS = [
    "z-ai/glm-5.2",
    "moonshotai/kimi-k2.7-code",
    "deepseek/deepseek-v4-flash",
    "minimax/minimax-m3",
]
_NATIVE_TO_MODEL_ID = {
    "deepseek-ai/deepseek-v3.2": "deepseek/deepseek-v3.2",
    "deepseek-ai/deepseek-v4-flash": "deepseek/deepseek-v4-flash",
    "deepseek-ai/deepseek-v4.1-flash-1214": DEEPSEEK_FLASH_1214,
    "deepseek-ai/deepseek-v4-pro": "deepseek/deepseek-v4-pro",
    "minimaxai/minimax-m2.5": "minimax/minimax-m2.5",
    "minimaxai/minimax-m2.7": "minimax/minimax-m2.7",
    "minimaxai/minimax-m3": "minimax/minimax-m3",
    "moonshotai/kimi-k2.5": "moonshotai/kimi-k2.5",
    "moonshotai/kimi-k2.6": "moonshotai/kimi-k2.6",
    "moonshotai/kimi-k2.7-code": "moonshotai/kimi-k2.7-code",
    "zai-org/glm-4.7": "z-ai/glm-4.7",
    "zai-org/glm-5": "z-ai/glm-5",
    "zai-org/glm-5.1": "z-ai/glm-5.1",
    "zai-org/glm-5.2": "z-ai/glm-5.2",
    "Qwen/Qwen3-235B-A22B-Instruct-2507": "qwen/qwen3-235b-a22b-2507",
}
UPSTREAM_ID_MAP = {
    model_id: native_id for native_id, model_id in _NATIVE_TO_MODEL_ID.items()
}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}
# Since December 29, 2026 Atlas refuses this model with "invalid request params"
# when max_tokens is small (2048 is refused, 8192 is not). Every refresh sends it a
# small request: three refusals in a row end its sale, one answer resumes it.
QWEN_35_27B = "qwen/qwen3.5-27b"


# Atlas's /v1/models rows carry long-context rates as
#   "pricing": {"prompt": ..., "completion": ..., "input_cache_read": ...,
#               "overrides": [{"prompt": ..., "completion": ...,
#                              "input_cache_read": ..., "min_context": 272000}]}
# On 2026-11-19, 56 rows had exactly one override (thresholds from 32768 to
# 272000, for example 200000 on Claude and 272000 on GPT 6). Atlas's own
# pricing page shows the same thresholds as
# "input≤{threshold}k" for the base rate and "{threshold}k<input" for the
# override, so the base tier covers prompts up to and including min_context.
_OVERRIDE_FIELDS = frozenset({"prompt", "completion", "input_cache_read", "min_context"})
# The base cache-read field names openai_model_price accepts, in its order.
_BASE_CACHE_FIELDS = ("input_cache_read", "input_cache_reads", "cache_read")


def atlas_model_price(row: dict[str, Any]) -> ModelPrice | None:
    """The row's flat rate, plus its long-context tier when Atlas publishes one.

    Fails closed (RuntimeError, which holds the provider) on two rates for the
    same tokens, which nothing here could choose between, and on any override shape
    not seen and reviewed: more than one override, an unknown field, a missing
    or non-positive threshold, a missing price, cached input on only one tier,
    or a long-context rate below the base rate.
    """

    base = openai_model_price(row)
    pricing = row.get("pricing")
    model = row.get("id")
    stated = pricing if isinstance(pricing, dict) else {}
    for kind, fields in (("prompt", ("prompt", "input")), ("completion", ("completion", "output")),
                         ("cache", _BASE_CACHE_FIELDS)):
        named = [field for field in fields if stated.get(field) is not None]
        if len(named) > 1:
            raise RuntimeError(f"atlas-cloud: {model}: more than one base {kind} rate {named}")
    # Read the base cache rate from the same fields the shared parser accepts,
    # but strictly: its fallback chain turns an invalid value, or a numeric 0,
    # into "absent".
    cache_field = next((field for field in _BASE_CACHE_FIELDS if stated.get(field) is not None), None)
    base_cached = None if cache_field is None else dollars_per_token_to_micro_per_m(stated[cache_field])
    if base is not None and cache_field is not None and base_cached is None:
        raise RuntimeError(f"atlas-cloud: {model}: invalid cached-input base rate")
    overrides = stated.get("overrides")
    if overrides in (None, []):
        return None if base is None else ModelPrice(
            base.tiers[0].prompt_micro_per_m, base.tiers[0].completion_micro_per_m, prompt_cached_micro_per_m=base_cached)
    if base is None:
        # Returning None would drop a still-listed model and, on the next
        # refresh, tombstone it; a tiered row with no valid base is unreviewed.
        raise RuntimeError(f"atlas-cloud: {model}: pricing override without a valid base rate")
    if not isinstance(overrides, list) or len(overrides) != 1 or not isinstance(overrides[0], dict):
        raise RuntimeError(f"atlas-cloud: {model}: expected exactly one pricing override")
    override = overrides[0]
    unknown = sorted(set(override) - _OVERRIDE_FIELDS)
    if unknown:
        raise RuntimeError(f"atlas-cloud: {model}: unreviewed pricing override field(s) {unknown}")
    threshold = positive_int(override.get("min_context"))
    prompt = dollars_per_token_to_micro_per_m(override.get("prompt"))
    completion = dollars_per_token_to_micro_per_m(override.get("completion"))
    if threshold is None or prompt is None or completion is None:
        raise RuntimeError(f"atlas-cloud: {model}: incomplete pricing override")
    has_cached = override.get("input_cache_read") is not None
    cached = dollars_per_token_to_micro_per_m(override.get("input_cache_read")) if has_cached else None
    flat = base.tiers[0]
    if flat.prompt_micro_per_m == 0 or flat.completion_micro_per_m == 0:
        # Discovery drops an all-zero headline as free, and catalog ingestion
        # refuses a tier with a zero token price, so either would silently
        # remove a route whose long-context tier is paid.
        raise RuntimeError(f"atlas-cloud: {model}: zero base rate with a paid override")
    if has_cached and cached is None:
        raise RuntimeError(f"atlas-cloud: {model}: invalid cached-input override")
    if (cached is None) != (base_cached is None):
        raise RuntimeError(f"atlas-cloud: {model}: cached input priced on only one tier")
    if prompt < flat.prompt_micro_per_m or completion < flat.completion_micro_per_m or (
        cached is not None and base_cached is not None and cached < base_cached
    ):
        raise RuntimeError(f"atlas-cloud: {model}: long-context rate below the base rate")
    return ModelPrice(tiers=[
        PriceTier(
            max_prompt_tokens=threshold,
            prompt_micro_per_m=flat.prompt_micro_per_m,
            completion_micro_per_m=flat.completion_micro_per_m,
            prompt_cached_micro_per_m=base_cached,
        ),
        PriceTier(
            max_prompt_tokens=None,
            prompt_micro_per_m=prompt,
            completion_micro_per_m=completion,
            prompt_cached_micro_per_m=cached,
        ),
    ])


def _text_side(modalities: list[dict[str, Any]]) -> dict[str, Any]:
    text_rows = [item for item in modalities if item.get("type") == "text"]
    if len(text_rows) != 1:
        raise ValueError("atlas-cloud: expected one text modality")
    return text_rows[0]


def _token_limit(limit: dict[str, Any]) -> int:
    if limit.get("unit") != "token" or type(limit.get("value")) is not int or limit["value"] <= 0:
        raise ValueError("atlas-cloud: invalid token limit")
    return int(limit["value"])


def _discounted_quotes(rows: list[dict[str, Any]]) -> None:
    # V2.4 quotes list cost per token. Atlas's own catalog publishes the
    # effective rounded USD/M amount, including cache, for discounted SKUs.
    pending = {r["id"]: r for r in rows if r.get("discount_to_user") not in (None, 0)}
    if not pending:
        return
    public = fetch_catalog_json(TARIFF_URL, follow_redirects=False)
    if public.get("code") != "200" or not isinstance(public.get("data"), list):
        raise ValueError("atlas-cloud: missing public API tariffs")
    quotes = {}
    for item in public["data"]:
        native = item["model"]
        if native not in pending:
            continue
        if native in quotes or item["type"] != "Text" or "openai.chat.completions" not in item["supported_protocols"]:
            raise ValueError("atlas-cloud: ambiguous discount identity")
        quotes[native] = item["price"]
    if pending.keys() != quotes.keys():
        raise ValueError("atlas-cloud: missing discounted tariff")
    for native, row in pending.items():
        price = quotes[native]
        retained = 1 - Decimal(str(row["discount_to_user"]))
        if (not 0 < retained < 1 or retained * 100 != Decimal(str(price["discount"]))
                or row["pricing"].get("overrides") or price.get("tiered_price")
                or any(price[k]["type"] != "flat" or price[k].get("prompt_thresholds") for k in ("origin", "actual"))):
            raise ValueError("atlas-cloud: inconsistent or tiered discount")
        for token, field in (("prompt", "input_price"), ("completion", "output_price"), ("input_cache_read", "cache_price")):
            original = Decimal(price["origin"][field])
            actual = Decimal(price["actual"][field])
            if (original != Decimal(row["pricing"][token]) * 1_000_000
                    or not 0 < actual <= original or abs(actual - retained * original) > Decimal("0.0005")):
                raise ValueError("atlas-cloud: account and published API rates disagree")
            row["pricing"][token] = str(actual / 1_000_000)


def _account_chat(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize the 2.4 account feed into the same tariff contract as the legacy API."""
    if row.get("schema_version") is None:
        return row
    if row["schema_version"] != "2.4" or row.get("pricing") or row.get("service_tier") is not None:
        raise ValueError("atlas-cloud: unreviewed model pricing schema")
    inp, out = _text_side(row["input_modalities"]), _text_side(row["output_modalities"])
    skus = {}
    for side, allowed in ((inp, {"prompt", "cached_prompt"}), (out, {"completion", "internal_reasoning"})):
        for sku in side["pricing"]:
            kind = sku["type"]
            if side is inp and kind == "cache_write" and sku.get("ttl_seconds"):
                # Explicit TTL writes are not cache reads or ordinary input.
                continue
            if (kind not in allowed or kind in skus or sku.get("unit") != "token"
                    or set(sku) - {"type", "unit", "cost_usd", "overrides"}):
                raise ValueError("atlas-cloud: unexpected token charge")
            skus[kind] = {k: v for k, v in sku.items() if k != "type"}
    if "internal_reasoning" in skus and skus.pop("internal_reasoning") != skus.get("completion"):
        raise ValueError("atlas-cloud: reasoning has a distinct price")
    pricing: dict[str, Any] = {}
    override: dict[str, Any] = {}
    for kind, sku in skus.items():
        field = "input_cache_read" if kind == "cached_prompt" else kind
        amount = dollars_per_token_to_micro_per_m(sku.get("cost_usd"))
        if amount is None or (not amount and kind != "cached_prompt"):
            raise ValueError("atlas-cloud: invalid account rate")
        pricing[field] = str(sku["cost_usd"])
        if not sku.get("overrides"):
            continue
        tier, = sku["overrides"]
        start = tier["when"]["prompt_tokens"]["gte"]
        if (type(start) is not int or start < 2 or tier["when"] != {"prompt_tokens": {"gte": start}}
                or set(tier) != {"when", "cost_usd"} or dollars_per_token_to_micro_per_m(tier["cost_usd"]) is None):
            raise ValueError("atlas-cloud: invalid account tier")
        # 2.4 states the inclusive lower bound, our price tier ends inclusively.
        if override.setdefault("min_context", start - 1) != start - 1:
            raise ValueError("atlas-cloud: mismatched tier boundaries")
        override[field] = str(tier["cost_usd"])
    if override:
        pricing["overrides"] = [override]
    normalized = {
        **row, "pricing": pricing,
        "context_length": _token_limit(inp["supported_inputs"]["max_context_length"]),
        "max_output_tokens": _token_limit(out["max_length"]),
        "input_modalities": [m["type"] for m in row["input_modalities"] if m["type"] in {"text", "image"}],
        "output_modalities": ["text"],
        "supported_sampling_parameters": sorted(out.get("supported_parameters", {})),
    }
    if not {"prompt", "completion"} <= skus.keys():
        raise ValueError("atlas-cloud: missing account input or output price")
    for modality in row["input_modalities"]:
        if modality["type"] == "image" and modality["pricing"] != [{"type": "prompt", **skus["prompt"]}]:
            raise ValueError("atlas-cloud: separate image pricing")
    price = atlas_model_price(normalized)
    if not price or any((t.prompt_cached_micro_per_m or 0) > t.prompt_micro_per_m for t in price.tiers):
        raise ValueError("atlas-cloud: incomplete or inconsistent account price")
    return normalized


def _supports_chat_completions(row: dict[str, Any]) -> bool:
    """Exclude Atlas image generators that its feed mislabels as text output."""

    model_id = row.get("id")
    return isinstance(model_id, str) and "image" not in model_id.casefold()


def _image_rows(client: httpx.Client, key: str) -> dict[str, dict[str, Any]]:
    """Use the non-generating media quote, not the unrelated chat feed."""
    rows: dict[str, dict[str, Any]] = {}
    for model_id, native in ATLAS_IMAGES.items():
        response = client.post(
            QUOTE_URL, headers={"Authorization": f"Bearer {key}"}, follow_redirects=False,
            json={"model": native, "prompt": "a paper boat", "aspect_ratio": "1:1", "enable_base64_output": True},
        )
        response.raise_for_status()
        payload = response.json()
        try:
            amount = Decimal(str(payload["data"]["price"]))
        except (KeyError, TypeError, InvalidOperation) as exc:
            raise RuntimeError(f"{SLUG}: invalid image quote for {native}") from exc
        if (payload.get("code") != 200 or not amount.is_finite()
                or amount != Decimal(ATLAS_JOB_PRICES["1k"]) / 1_000_000):
            raise RuntimeError(f"{SLUG}: {native} no longer matches the gateway job price")
        version = model_id.split("/")[1]
        name = "Niji 8" if version == "niji-8" else version.upper()
        rows[model_id] = {
            "id": model_id, "upstream_id": native,
            "title": native, "pricing_source": QUOTE_URL,
            "display_name": f"Midjourney {name} (Youchuan)",
            "model_type": "image", "input_modalities": ["text"], "output_modalities": ["image"],
            "endpoints": ["images"], "supported_features": ["image-generation"],
            "fixed_output_price_microdollars": ATLAS_JOB_PRICES,
            "status": 1,
        }
    guard_fixed_output_prices(MANIFEST_PATH, rows)
    return rows


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    api_key = os.environ.get("ATLAS_CLOUD_API_KEY")
    if not api_key:
        raise RuntimeError("ATLAS_CLOUD_API_KEY is required for model discovery")
    transport = httpx.HTTPTransport(retries=PROVIDER_FETCH_TRANSPORT_RETRIES)
    with httpx.Client(
        timeout=PROVIDER_FETCH_TIMEOUT,
        follow_redirects=False,
        transport=transport,
    ) as client:
        response = catalog_get(client,
            URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": PROVIDER_FETCH_UA,
            },
        )
        response.raise_for_status()
        payload = response.json()
        images = _image_rows(client, api_key)

    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("atlas-cloud: missing account model rows")
    source_rows = [_account_chat(row) for row in rows if isinstance(row, dict) and _supports_chat_completions(row)]
    inventory = {row["id"]: row for row in source_rows}
    if len(inventory) != len(source_rows):
        raise ValueError("atlas-cloud: duplicate inventory ID")
    _discounted_quotes(source_rows)
    prices, discovered = discover_openai_chat_catalog(
        source_rows,
        explicit_map=_NATIVE_TO_MODEL_ID,
        upstream_id_map=UPSTREAM_ID_MAP,
        include=_supports_chat_completions,
        price_of=atlas_model_price,
    )
    if ATLAS_IMAGES.keys() & prices.keys():
        raise RuntimeError("atlas-cloud: image route appeared in chat prices")
    # Apply the launch gate to new or returning 2.4 rows. A price update
    # alone must not grant a previously unavailable route traffic.
    accounts = {mid: inventory[discovered[mid]["upstream_id"]] for mid in prices}
    v2 = {mid for mid, row in accounts.items() if row.get("schema_version") == "2.4"} - {QWEN_35_27B}
    for mid, account in accounts.items():
        discovered[mid]["pricing_source"] = TARIFF_URL if account.get("discount_to_user") else URL
    new = models_requiring_canary(MANIFEST_PATH, v2)
    pending = {mid for mid in new if accounts[mid].get("is_ready") is not True}
    for mid in pending:
        discovered[mid].update(routable=False, routable_reason="awaiting-canary")
    checked = new - pending
    healthy = {mid for mid in checked if probe_openai_chat(
        base_url=URL.removesuffix("/models"), api_key=api_key, model=discovered[mid]["upstream_id"],
        max_tokens=128, require_model_match=True, require_usage=True, require_visible_content=True,
    )}
    apply_canary_results(discovered, checked_model_ids=checked, healthy_model_ids=healthy)
    if QWEN_35_27B in prices:
        # It reasons first, so 128 tokens may end before any visible text.
        answered = probe_openai_chat(
            base_url=URL.removesuffix("/models"), api_key=api_key, model=discovered[QWEN_35_27B]["upstream_id"],
            max_tokens=128, require_message=True, require_model_match=True, require_usage=True,
        )
        apply_canary_results(
            discovered, checked_model_ids={QWEN_35_27B}, healthy_model_ids={QWEN_35_27B} if answered else (),
        )
    _DISCOVERED_MANIFEST_ROWS = {**discovered, **images}
    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        price_holds={mid: discovered[mid]["routable_reason"] for mid in new - healthy},
        price_index_model_ids=frozenset(prices.keys() - (new - healthy)),
        fetched_url=URL,
        notes=[f"discovered {len(discovered)} priced text-chat models and {len(images)} image jobs"],
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=URL,
        qualified_fixed_image_prices=dict.fromkeys(ATLAS_IMAGES, ATLAS_JOB_PRICES),
    )
