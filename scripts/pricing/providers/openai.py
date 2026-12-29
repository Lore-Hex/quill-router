"""OpenAI authenticated availability plus official token pricing."""

from __future__ import annotations

import os
import re
from decimal import Decimal
from typing import Any

import httpx

from scripts.pricing.base import (
    ModelPrice,
    PriceTier,
    ProviderPricingResult,
    emit_workflow_warning,
    fetch_provider,
    runtime_required_models,
    validate,
)
from scripts.pricing.base import (
    fetch_catalog_json as fetch_json,
)
from scripts.pricing.manifest import (
    apply_canary_results,
    models_requiring_canary,
    write_discovered_chat_manifest,
)
from scripts.pricing.openai_catalog import (
    discover_available_priced_chat_catalog,
    probe_openai_chat,
)
from trusted_router import refreshed_data
from trusted_router.image_generation import OPENAI_IMAGE_MODEL_IDS
from trusted_router.provider_contracts import OPENAI_ULTRAFAST_BASE_MODELS
from trusted_router.provider_lifecycle import provider_model_retired

SLUG = "openai"
URL = "https://developers.openai.com/api/docs/pricing.md"
BASE_URL = "https://api.openai.com/v1"
MODELS_URL = f"{BASE_URL}/models"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "openai.json"

EXPECTED_MODELS = [
    "openai/gpt-6-astra",
    "openai/gpt-5.6-sol",
    "openai/gpt-5.6-terra",
    "openai/gpt-5.6-luna",
    "openai/gpt-5.5",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
]

# Only admit tested, explicitly selectable versions. Pricing is published by
# family, but routing and canaries must use the exact authenticated model ID.
_PINNED_CHAT_SNAPSHOTS = {
    "gpt-5.5-2026-04-23": "gpt-5.5",
    "gpt-5.4-mini-2026-03-17": "gpt-5.4-mini",
    "gpt-5.4-nano-2026-03-17": "gpt-5.4-nano",
    "gpt-5.4-2026-03-05": "gpt-5.4",
    "gpt-5.2-2025-12-11": "gpt-5.2",
    "gpt-5.1-2025-11-13": "gpt-5.1",
    "gpt-4.1-2025-04-14": "gpt-4.1",
    "gpt-4.1-mini-2025-04-14": "gpt-4.1-mini",
    "gpt-4o-2024-08-06": "gpt-4o",
    "gpt-4o-2024-11-20": "gpt-4o",
    "gpt-4o-mini-2024-07-18": "gpt-4o-mini",
}


def _chat_metadata(model: str) -> dict[str, Any]:
    # The Models API supplies availability, not these model-card limits.
    family = _PINNED_CHAT_SNAPSHOTS.get(model, model)
    features = ["function-calling", "structured-output"]
    if family in {"gpt-4o", "gpt-4o-mini"}:
        context, output = 128_000, 16_384
    elif family in {"gpt-4.1", "gpt-4.1-mini"}:
        context, output = 1_047_576, 32_768
    elif family in {"gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.2", "gpt-5.1"}:
        context, output = 400_000, 128_000
    else:
        context, output = 1_050_000, 128_000
    if not family.startswith("gpt-4"):
        features.insert(1, "reasoning-effort")
    return {
        "context_length": context,
        "max_output_tokens": output,
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "supported_features": features,
    }


_MODEL_METADATA_OVERRIDES: dict[str, dict[str, Any]] = {
    f"openai/{model}": _chat_metadata(model)
    for model in (
        "gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra",
        *_PINNED_CHAT_SNAPSHOTS,
    )
}

_NON_CHAT_MARKERS = (
    "audio",
    "realtime",
    "transcribe",
    "tts",
    "image",
    "instruct",
    "embedding",
    "moderation",
    "search-preview",
    "deep-research",
    "computer-use",
)
_DATED_MODEL_RE = re.compile(r"-(?:20\d{2}-\d{2}-\d{2}|20\d{6})$")
UPSTREAM_ID_MAP: dict[str, str] = {}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}


def probe_openai_image(*, api_key: str, model: str) -> bool:
    """One low-quality canary only for new or previously held image routes."""
    try:
        response = httpx.post(
            f"{BASE_URL}/images/generations",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"model": model, "prompt": "A red square on white.", "size": "1024x1024", "quality": "low", "n": 1},
            timeout=180,
        )
        response.raise_for_status()
        data = response.json()
        usage = data.get("usage", {})
        images = data.get("data")
        return (
            isinstance(images, list) and len(images) == 1
            and isinstance(images[0], dict)
            and isinstance(images[0].get("b64_json"), str)
            and bool(images[0]["b64_json"])
            and all(
            type(usage.get(field)) is int and usage[field] > 0
            for field in ("input_tokens", "output_tokens", "total_tokens")
            )
            and usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"]
        )
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return False


def _is_stable_chat_model(row: dict[str, Any]) -> bool:
    native_id = row.get("id")
    if not isinstance(native_id, str):
        return False
    value = native_id.casefold()
    if provider_model_retired(SLUG, f"openai/{value}", native_id):
        return False
    if value.startswith("ft:") or (_DATED_MODEL_RE.search(value) and value not in _PINNED_CHAT_SNAPSHOTS):
        return False
    if any(marker in value for marker in _NON_CHAT_MARKERS):
        return False
    return value.startswith(("gpt-", "o1", "o3", "o4", "chat-latest"))


def _ultrafast_prices(document: str) -> dict[str, ModelPrice]:
    """The Ultrafast rates of the reviewed models, read by column name.

    Nothing is guessed: a table that moved, lost a column or repeats a model
    gives no price, and the route goes off sale instead of on at a wrong one."""
    tables = re.findall(
        r"^### Ultrafast pricing data\s*\n((?:\|[^\n]*(?:\n|$))+)", document, re.M,
    )
    if len(tables) != 1:
        return {}
    lines = [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in tables[0].splitlines()]
    header = [cell.casefold() for cell in lines[0]]
    columns = [f"{context} context {kind}" for context in ("short", "long")
               for kind in ("input", "output", "cached input", "30m write")]
    if len(set(header)) != len(header) or not {"model", *columns} <= set(header):
        return {}
    prices: dict[str, ModelPrice] = {}
    for model_id, base in OPENAI_ULTRAFAST_BASE_MODELS.items():
        rows = [cells for cells in lines[1:] if cells[0] == base.removeprefix("openai/")]
        if len(rows) != 1 or len(rows[0]) != len(header):
            continue
        row = dict(zip(header, rows[0], strict=True))
        if not all(re.fullmatch(r"\$[0-9]+(?:\.[0-9]+)?", row[column]) for column in columns):
            continue
        rates = [int(Decimal(row[column][1:]) * 1_000_000) for column in columns]
        if min(rates) <= 0:
            continue
        # A cache write is charged at 1.25 times the input rate, which the page
        # must still say, and a read never costs more than the input.
        short, long = rates[:4], rates[4:]
        if any(4 * write != 5 * prompt or cached > prompt for prompt, _, cached, write in (short, long)):
            continue
        price = ModelPrice(tiers=[
            PriceTier(max_prompt_tokens=limit, prompt_micro_per_m=prompt,
                      completion_micro_per_m=completion, prompt_cached_micro_per_m=cached)
            for limit, (prompt, completion, cached, _) in ((272_000, short), (None, long))
        ])
        # The shared check of every other price: these are read after it ran.
        if not validate({model_id: price}, []):
            prices[model_id] = price
    return prices


def probe_openai_ultrafast(*, api_key: str, model: str) -> bool:
    """One small call at the tier itself. OpenAI answers a request it does not
    serve at Ultrafast at another tier, and says so in the response."""
    try:
        response = httpx.post(
            f"{BASE_URL}/responses",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"model": model, "input": "Reply PONG", "service_tier": "ultrafast",
                  "max_output_tokens": 500, "store": False},
            timeout=60,
        )
        response.raise_for_status()
        data = response.json()
        usage = data.get("usage") or {}
        return (
            data.get("status") == "completed" and data.get("service_tier") == "ultrafast"
            and re.fullmatch(re.escape(model) + r"(-\d{4}-\d{2}-\d{2})?", str(data.get("model"))) is not None
            and any(
                part.get("type") == "output_text" and part.get("text", "").strip()
                for item in data.get("output") or [] if item.get("type") == "message"
                for part in item.get("content") or []
            )
            and all(type(usage.get(name)) is int and usage[name] > 0 for name in ("input_tokens", "output_tokens"))
        )
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return False


def _audio_meter_notes(document: str, available: set[str]) -> list[str]:
    """Report native tariffs without treating four meters as two chat rates."""
    tables = re.findall(
        r"^Realtime & Audio\s+### Grouped Pricing Table data\s+"
        r"\| Model \| Modality \| Input \| Output \| Cached input \|\s*\n((?:\|[^\n]*\n?)+)",
        document, re.M,
    )
    rates: list[str] = []
    for model in sorted(available):
        if not isinstance(model, str) or not re.fullmatch(r"gpt-audio(?:-mini|-[0-9]+\.[0-9]+)?", model):
            continue
        axes: dict[str, str] = {}
        for line in tables[0].splitlines() if len(tables) == 1 else ():
            fields = [v.strip() for v in line.strip("|").split("|")]
            if fields[0] != model:
                continue
            if (len(fields) != 5 or fields[1] in axes or fields[4] != "-"
                    or not all(re.fullmatch(r"\$[0-9]+(?:\.[0-9]+)?", f) for f in fields[2:4])):
                axes.clear()
                break
            axes[fields[1]] = "/".join(fields[2:4])
        if set(axes) == {"Text", "Audio"}:
            rates.append(f"{model} text {axes['Text']}, audio {axes['Audio']}")
        else:
            rates.append(f"{model} tariff missing or ambiguous")
    return ["Held for separate text/audio metering (input/output USD per 1M): " + "; ".join(rates)] if rates else []


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    _DISCOVERED_MANIFEST_ROWS = {}
    documents: list[str] = []

    def capture_pricing(document: str) -> str:
        documents.append(document)
        return document

    result = fetch_provider(
        slug=SLUG,
        url=URL,
        expected_models=EXPECTED_MODELS,
        require_runtime_models=False,
        source_transform=capture_pricing,
    )
    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("CHATGPT_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is required for model discovery")
    payload = fetch_json(
        MODELS_URL,
        extra_headers={"Authorization": f"Bearer {api_key}"},
    )
    raw_rows = payload.get("data") if isinstance(payload, dict) else None
    rows = [row for row in raw_rows if isinstance(row, dict)] if isinstance(raw_rows, list) else []
    explicit_map = {
        str(row["id"]): f"openai/{str(row['id']).casefold()}"
        for row in rows
        if _is_stable_chat_model(row)
    }
    for native, family in _PINNED_CHAT_SNAPSHOTS.items():
        rate = result.prices.get(f"openai/{family}")
        if native in explicit_map and rate is not None:
            result.prices.setdefault(explicit_map[native], rate)
    unpriced = sorted(runtime_required_models(SLUG) - result.prices.keys())
    if unpriced:
        note = f"openai: no official price for discovered models; excluded from routing: {unpriced}"
        emit_workflow_warning(note)
        result.notes.append(note)
    discovered = discover_available_priced_chat_catalog(
        rows,
        prices=result.prices,
        explicit_map=explicit_map,
        upstream_id_map=UPSTREAM_ID_MAP,
        include=_is_stable_chat_model,
    )
    for model_id, metadata in _MODEL_METADATA_OVERRIDES.items():
        if row := discovered.get(model_id):
            row.update(metadata)

    ultrafast = _ultrafast_prices(documents[0]) if documents else {}
    for model_id, base in OPENAI_ULTRAFAST_BASE_MODELS.items():
        if base not in discovered:
            continue
        if model_id not in ultrafast:
            note = f"openai: no single Ultrafast price for {base}"
            emit_workflow_warning(note)
            result.notes.append(note)
            continue
        native_id = model_id.removeprefix("openai/")
        UPSTREAM_ID_MAP[model_id] = native_id
        result.prices[model_id] = ultrafast[model_id]
        # The tier is the same model: OpenAI's list has only the model's own name.
        discovered[model_id] = {
            **discovered[base], "id": model_id, "upstream_id": native_id, "display_name": native_id,
        }

    available = {row.get("id") for row in rows}
    if documents:
        result.notes[:0] = _audio_meter_notes(documents[0], {s for s in available if isinstance(s, str)})
    for model_id in sorted(OPENAI_IMAGE_MODEL_IDS):
        native_id = model_id.removeprefix("openai/")
        if native_id not in available:
            continue
        UPSTREAM_ID_MAP[model_id] = native_id
        discovered[model_id] = {
            "id": model_id, "upstream_id": native_id,
            "display_name": "GPT Image " + native_id.removeprefix("gpt-image-").replace("-", " ").title(),
            "model_type": "image", "endpoints": ["images"],
            "input_modalities": ["text"], "output_modalities": ["image"],
        }

    if not discovered:
        raise RuntimeError("openai: no supported models found in authenticated catalog")

    checked = models_requiring_canary(MANIFEST_PATH, discovered)

    def probe(model_id: str) -> bool:
        native = UPSTREAM_ID_MAP[model_id]
        if base := OPENAI_ULTRAFAST_BASE_MODELS.get(model_id):
            return probe_openai_ultrafast(api_key=api_key, model=base.removeprefix("openai/"))
        if model_id in OPENAI_IMAGE_MODEL_IDS:
            return probe_openai_image(api_key=api_key, model=native)
        if native in _PINNED_CHAT_SNAPSHOTS:
            return probe_openai_chat(
                base_url=BASE_URL, api_key=api_key, model=native,
                max_tokens_field="max_completion_tokens", max_tokens=180,
                extra_body=(
                    {"store": False} if native.startswith("gpt-4")
                    else {"reasoning_effort": "none", "store": False}
                ),
                require_model_match=True, require_visible_content=True, require_usage=True,
            )
        return probe_openai_chat(
            base_url=BASE_URL, api_key=api_key, model=native, max_tokens_field="max_completion_tokens",
        )

    healthy = {mid for mid in sorted(checked) if mid in result.prices and probe(mid)}
    apply_canary_results(
        discovered,
        checked_model_ids=checked,
        healthy_model_ids=healthy,
    )
    _DISCOVERED_MANIFEST_ROWS = discovered
    result.source = "api"
    result.fetched_url = MODELS_URL
    result.notes.extend(
        [
            f"intersected official pricing with {len(discovered)} authenticated models",
            f"canaried {len(checked)} new/held routes ({len(healthy)} healthy)",
        ]
    )
    return result


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=MODELS_URL,
        # Read off a page: long-context prices that a parser misses are not gone.
    )
