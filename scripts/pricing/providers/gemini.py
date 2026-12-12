"""Google Gemini — human-only provider config.

Google's official pricing page is server-rendered and is fetched directly.
An earlier implementation depended on a Jina mirror, but that endpoint began
returning HTTP 401 while the official page remained available. Keeping the
official source as the fetch target removes that unnecessary failure mode.

The Gemini docs pricing page has explicit context-tier breakdowns
(e.g. "$1.25, prompts <= 200k tokens / $2.50, prompts > 200k tokens"
for Gemini 2.5 Pro) which the parser converts into PriceTier objects
for tier-aware billing.

This adapter owns only Google AI Studio. Vertex has independent native
discovery, authenticated admission probes and prices in google_vertex.py.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from bs4 import BeautifulSoup

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_UA,
    ModelPrice,
    ProviderPricingResult,
    apply_required_model_price_aliases,
    fetch_html,
    fetch_json,
    fetch_provider,
    guard_manifest_prune,
    reconcile_manifest_tombstones,
    validate,
)
from scripts.pricing.gemini_prices import current_price_source
from scripts.pricing.manifest import apply_canary_results, models_requiring_canary
from trusted_router.provider_contracts import GEMINI_1K_IMAGES, GEMINI_PREVIEW_SPEECH
from trusted_router.speech import SPEECH_MODELS
from trusted_router.transcription import TRANSCRIPTION_MODELS

SLUG = "gemini"
URL = "https://ai.google.dev/gemini-api/docs/pricing"
MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
DECISION_ID = "google/gemini-decision-1"
NANO_ID = "google/gemini-nano-banana-3"
PREVIEW_SPEECH_IDS = {f"google/{native}": mid for mid, native in GEMINI_PREVIEW_SPEECH.items()}
NANO_PRICE_URL = "https://aistudio.google.com/docs/models/gemini-nano-banana-3.md"
DECISION_PRICE_URL = "https://aistudio.google.com/docs/models/gemini-decision-1.md"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "google-ai-studio.json"
)

EXPECTED_MODELS = [
    "google/gemini-2.5-pro",
    "google/gemini-2.5-flash",
    "google/gemini-2.5-flash-lite",
    "google/gemini-3.5-flash",
    "google/gemini-3.6-flash",
    "google/gemini-3.7-flash",
]
# Google AI Studio ids that Google bills at another model's published rate.
# Each entry needs a Google source; the provider owns this map so the
# rewriteable parser cannot invent pricing relationships.
#
# - customtools: the pricing page's "Gemini 3.1 Pro Preview" section names both
#   gemini-3.1-pro-preview and gemini-3.1-pro-preview-customtools.
# - "-latest": Google's release notes record the targets. 2026-01-21:
#   gemini-pro-latest -> gemini-3-pro-preview and gemini-flash-latest ->
#   gemini-3-flash-preview. 2026-03-09: gemini-3-pro-preview now points to
#   gemini-3.1-pro-preview. Google hot-swaps a "-latest" target with two weeks'
#   email notice (https://ai.google.dev/gemini-api/docs/changelog); update this
#   map when the release notes announce a switch. gemini-flash-lite-latest has
#   no published target and stays unpriced.
PRICE_ALIASES: dict[str, str] = {
    "google/gemini-3.1-pro-preview-customtools": "google/gemini-3.1-pro-preview",
    "google/gemini-pro-latest": "google/gemini-3.1-pro-preview",
    "google/gemini-flash-latest": "google/gemini-3-flash-preview",
}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}
_STANDARD_TEXT_MODEL_RE = re.compile(
    r"^google/gemini-\d+(?:\.\d+)?-(?:pro|flash|flash-lite|argon|carbon)$"
)


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _live_model_rows() -> dict[str, dict[str, Any]]:
    headers: dict[str, str] = {}
    api_key = os.environ.get("GEMINI_API_KEY")
    if api_key:
        headers["x-goog-api-key"] = api_key
    rows: dict[str, dict[str, Any]] = {}
    page_token: str | None = None
    seen_tokens: set[str] = set()
    for page_index in range(10):
        params = {"pageSize": "1000"}
        if page_token is not None:
            params["pageToken"] = page_token
        payload = fetch_json(
            f"{MODELS_URL}?{urlencode(params)}",
            extra_headers=headers,
        )
        raw_rows = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(raw_rows, list):
            raise RuntimeError("gemini: /v1beta/models response has no models list")

        for source_row in raw_rows:
            if not isinstance(source_row, dict):
                continue
            raw_name = source_row.get("name")
            if not isinstance(raw_name, str):
                continue
            native_id = raw_name.removeprefix("models/").strip()
            methods = source_row.get("supportedGenerationMethods")
            is_native_decision = isinstance(methods, list) and "createDecision" in methods
            if native_id == "gemini-decision-1" or (is_native_decision and "generateContent" not in methods):
                if not isinstance(methods, list) or "createDecision" not in methods:
                    continue
                if not re.fullmatch(r"[a-z][a-z0-9.-]*", native_id):
                    raise ValueError("gemini: invalid Decisions model ID")
                window = _positive_int(source_row.get("inputTokenLimit"))
                if window is None:
                    raise ValueError("gemini: missing decision input limit")
                public_id = f"google/{native_id}"
                rows[public_id] = {
                    "id": public_id, "upstream_id": native_id,
                    "display_name": "Gemini Decision 1" if public_id == DECISION_ID else native_id,
                    "context_length": window, "model_type": "decision", "endpoints": ["decide"],
                    "input_modalities": ["text"], "output_modalities": ["decision"],
                }
                if public_id != DECISION_ID:
                    rows[public_id].update(routable=False, routable_reason="unreviewed-decision-model")
                continue
            if not native_id.casefold().startswith("gemini-"):
                continue

            if isinstance(methods, list) and "generateContent" not in methods:
                continue
            model_id = f"google/{native_id.casefold()}"
            row: dict[str, Any] = {"id": model_id, "upstream_id": native_id}
            display_name = source_row.get("displayName")
            if isinstance(display_name, str) and display_name:
                row["display_name"] = display_name
            context_length = _positive_int(source_row.get("inputTokenLimit"))
            if context_length is not None:
                row["context_length"] = context_length
            max_output_tokens = _positive_int(source_row.get("outputTokenLimit"))
            if max_output_tokens is not None:
                row["max_output_tokens"] = max_output_tokens
            rows[model_id] = row

        next_token = payload.get("nextPageToken") if isinstance(payload, dict) else None
        if not next_token:
            break
        if not isinstance(next_token, str) or next_token in seen_tokens:
            raise RuntimeError("gemini: /v1beta/models pagination token did not advance")
        seen_tokens.add(next_token)
        page_token = next_token
        if page_index == 9:
            raise RuntimeError("gemini: /v1beta/models exceeded 10 pages")
    if not rows:
        raise RuntimeError("gemini: /v1beta/models returned no chat-capable Gemini rows")
    return rows


def _known_manifest_model_ids() -> set[str]:
    if not MANIFEST_PATH.exists():
        return set()
    try:
        raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    rows = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return set()
    return {
        model_id
        for row in rows
        if isinstance(row, dict) and isinstance((model_id := row.get("id")), str) and model_id
    }


def _new_required_price_ids(live_rows: dict[str, dict[str, Any]]) -> frozenset[str]:
    """Require prices for newly launched stable Gemini text SKUs.

    Google's model feed also contains aliases, TTS, image-output, robotics,
    and experimental rows that do not correspond one-to-one with a token
    pricing section.  Stable Pro, Flash, and Flash Lite release IDs do.  A new
    stable release therefore triggers parser self-heal immediately, even when
    OpenRouter has not listed it yet.
    """

    known = _known_manifest_model_ids()
    return frozenset(
        model_id
        for model_id in live_rows
        if model_id not in known and _STANDARD_TEXT_MODEL_RE.fullmatch(model_id)
    )


def _probe_generate_content(*, api_key: str | None, native_id: str) -> bool:
    """Run a minimal paid-path Gemini canary without retaining its content."""

    if not api_key:
        return False
    try:
        response = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{native_id}:generateContent",
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
                "User-Agent": PROVIDER_FETCH_UA,
            },
            json={
                "contents": [
                    {
                        "role": "user",
                        "parts": [{"text": "Reply exactly PONG"}],
                    }
                ],
                "generationConfig": {"maxOutputTokens": 64},
            },
            timeout=PROVIDER_FETCH_TIMEOUT,
        )
    except httpx.HTTPError:
        return False
    if response.status_code != 200:
        return False
    try:
        payload = response.json()
    except (TypeError, ValueError):
        return False
    candidates = payload.get("candidates") if isinstance(payload, dict) else None
    if not isinstance(candidates, list) or not candidates:
        return False
    first = candidates[0]
    content = first.get("content") if isinstance(first, dict) else None
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        return False
    visible = "".join(
        str(part.get("text") or "")
        for part in parts
        if isinstance(part, dict) and part.get("thought") is not True
    )
    return visible.strip() == "PONG"


def _refresh_price(row: dict[str, Any], result: ProviderPricingResult, model_id: str) -> bool:
    transcription = TRANSCRIPTION_MODELS.get(model_id)
    if transcription is not None and transcription.provider == "google-ai-studio":
        row.update(model_type="audio", input_modalities=["audio"], output_modalities=["transcription"],
                   endpoints=["audio/transcriptions"], billing_unit="tokens",
                   input_token_price_per_m=transcription.input_token_cost,
                   output_token_price_per_m=transcription.output_token_cost)
        return True
    speech = SPEECH_MODELS.get(PREVIEW_SPEECH_IDS.get(model_id, model_id))
    if speech is not None and speech.provider == "google-ai-studio":
        # These live, explicitly implemented routes use the separate audio tariff
        # parser, never the text-only generateContent pricing/canary path.
        row.update(model_type="speech", input_modalities=["text"],
                   output_modalities=["speech"], endpoints=["audio/speech"],
                   input_token_price_per_m=speech.input_token_cost,
                   output_token_price_per_m=speech.output_token_cost)
        return True
    price = result.prices.get(model_id)
    if price is None:
        return False
    # A parser losing cache evidence must not silently raise the cache-hit rate.
    # Validate before mutating the row so a failed refresh leaves it intact.
    previous_prices = [row, *row.get("price_tiers", [])]
    if any(previous.get("cached_input_token_price_per_m") is not None
           for previous in previous_prices) and any(
        tier.prompt_cached_micro_per_m is None for tier in price.tiers
    ):
        raise ValueError(f"gemini: {model_id}: previously published cached price is missing")
    # A changed context boundary needs explicit review, not a flat-price fallback.
    previous_boundaries = [previous["max_prompt_tokens"]
                           for previous in row.get("price_tiers", [])
                           if previous.get("max_prompt_tokens") is not None]
    new_boundaries = [tier.max_prompt_tokens for tier in price.tiers
                      if tier.max_prompt_tokens is not None]
    if previous_boundaries and previous_boundaries != new_boundaries:
        raise ValueError(f"gemini: {model_id}: previously published context tier boundaries changed")
    tier = price.tiers[0]
    row["input_token_price_per_m"] = tier.prompt_micro_per_m
    row["output_token_price_per_m"] = tier.completion_micro_per_m
    if len(price.tiers) > 1:
        row["price_tiers"] = [
            {
                "max_prompt_tokens": price_tier.max_prompt_tokens,
                "input_token_price_per_m": price_tier.prompt_micro_per_m,
                "output_token_price_per_m": price_tier.completion_micro_per_m,
                **({"cached_input_token_price_per_m": price_tier.prompt_cached_micro_per_m}
                   if price_tier.prompt_cached_micro_per_m is not None else {}),
            }
            for price_tier in price.tiers
        ]
        row.pop("cached_input_token_price_per_m", None)
    elif tier.prompt_cached_micro_per_m is not None:
        row["cached_input_token_price_per_m"] = tier.prompt_cached_micro_per_m
        row.pop("price_tiers", None)
    else:
        row.pop("cached_input_token_price_per_m", None)
        row.pop("price_tiers", None)
    return True


def _standard_table(source: str) -> str:
    section = re.search(r'(?ms)^## Pricing\b(?:(?!^## ).)*?{% tab title="Standard" %}\s*{% table %}(.*?){% /table %}', source)
    if section is None:
        raise ValueError("gemini: missing Standard pricing")
    return section[1]


def _square_image_price(source: str, model_id: str) -> ModelPrice:
    # Google serves either raw Markdoc or a document with an escaped copy
    # inside noscript. Never scan scripts or combine multiple price sources.
    if re.search(r"<(?:!doctype\s+html|html|noscript)\b", source, re.I):
        blocks = BeautifulSoup(source, "html.parser").select("noscript > pre")
        if len(blocks) != 1:
            raise ValueError("gemini: missing or ambiguous pricing document")
        source = blocks[0].get_text()
    native = model_id.removeprefix("google/")
    anchor = re.compile(r'\{%\s*id="' + re.escape(native) + r'"\s*%\}\s*$')
    sections = [s for s in re.split(r"(?m)^## ", source)[1:] if anchor.search(s.partition("\n")[0])]
    if model_id not in GEMINI_1K_IMAGES or len(sections) != 1:
        raise ValueError(f"gemini: missing or ambiguous image tariff: {model_id}")
    section = sections[0]
    if section.count('{% tab title="Standard" %}') != 1:
        raise ValueError(f"gemini: missing or ambiguous Standard image tab: {model_id}")
    table = _standard_table("## Pricing\n" + section)
    if ("Paid Tier, per 1M tokens in USD" not in table
            or not re.search(r"(?:1K|1024x1024px)[^.]{0,120}consume 1120\s+tokens\b", section)):
        raise ValueError(f"gemini: unexpected image meter: {model_id}")
    inputs = re.findall(r"\* Input price\s+\* Not available\s+\* \$([\d.]+) \(text/image(?:/video)?\)", table)
    outputs = re.findall(r"\$([\d.]+) \(images\)", table)
    if len(inputs) != 1 or len(outputs) != 1:
        raise ValueError(f"gemini: ambiguous image prices: {model_id}")
    prompt, image = (Decimal(value) * 1_000_000 for value in (inputs[0], outputs[0]))
    if any(p <= 0 or p != int(p) for p in (prompt, image)):
        raise ValueError("gemini: invalid image prices")
    return ModelPrice(prompt_micro_per_m=int(prompt), completion_micro_per_m=int(image))


def _nano_price(source: str) -> ModelPrice:
    # The first output rate is for thoughts, not images. Check both sizes
    # against the enclave meter before publishing any change to the tariff.
    table = _standard_table(source)
    if (not re.search(r"(?m)^# Gemini Nano Banana 3\s*$", source)
            or "Paid Tier, per 1M tokens in USD" not in table):
        raise ValueError("gemini: unexpected Nano Banana model or currency")
    inputs = re.findall(r"\* Input price\s+\* Not available\s+\* \$([\d.]+) \(text/image/video\)", table)
    outputs = re.findall(r"\$([\d.]+) \(images\)", table)
    if len(inputs) != 1 or len(outputs) != 1:
        raise ValueError("gemini: missing or ambiguous Nano Banana rates")
    prompt, image = Decimal(inputs[0]), Decimal(outputs[0])
    for size, tokens in (("1K", 1120), ("2K", 1680)):
        rates = re.findall(rf"\$([\d.]+) per {size} image\b", table)
        if len(rates) != 1 or Decimal(rates[0]) * 1_000_000 != image * tokens:
            raise ValueError(f"gemini: Nano Banana {size} tariff disagrees with image meter")
    if any(p <= 0 or p * 1_000_000 != int(p * 1_000_000) for p in (prompt, image)):
        raise ValueError("gemini: invalid Nano Banana rates")
    return ModelPrice(prompt_micro_per_m=int(prompt * 1_000_000), completion_micro_per_m=int(image * 1_000_000))


def _decision_price(source: str) -> ModelPrice:
    cells = [[line.strip()[2:] for line in block.splitlines() if line.strip().startswith("* ")]
             for block in re.split(r"(?m)^\s*---\s*$", _standard_table(source))]
    if cells[0] != ["Feature", "Free Tier", "Paid Tier, per 1M tokens in USD"]:
        raise ValueError("gemini: unknown Decisions tariff units")
    inputs = [r[2] for r in cells if len(r) == 3 and r[0] == "Input price (text, image, video, audio, PDF)"]
    outputs = [r[2] for r in cells if len(r) == 3 and r[0] == "Output price"]
    if (len(inputs) != 1 or not re.fullmatch(r"\$[0-9]+(?:\.[0-9]{1,6})?", inputs[0])
            or outputs != ["Not applicable (0 output tokens)"]):
        raise ValueError("gemini: unrecognized input-only Decisions tariff")
    price = int(Decimal(inputs[0][1:]) * 1_000_000)
    if price <= 0:
        raise ValueError("gemini: expected a paid Decisions input rate")
    return ModelPrice(prompt_micro_per_m=price, completion_micro_per_m=0)


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    _DISCOVERED_MANIFEST_ROWS = {}
    live_rows = _live_model_rows()
    required_price_ids = _new_required_price_ids(live_rows)
    result = fetch_provider(
        slug=SLUG,
        url=URL,
        expected_models=EXPECTED_MODELS,
        required_models=required_price_ids,
        source_transform=current_price_source,
    )
    result.prices = {
        model_id: price for model_id, price in result.prices.items()
        if model_id in live_rows and model_id not in SPEECH_MODELS and model_id not in PREVIEW_SPEECH_IDS
        and model_id not in TRANSCRIPTION_MODELS and live_rows[model_id].get("model_type") != "decision"
    }
    if DECISION_ID in live_rows:
        result.prices[DECISION_ID] = _decision_price(fetch_html(DECISION_PRICE_URL))
    if NANO_ID in live_rows:
        result.prices[NANO_ID] = _nano_price(fetch_html(NANO_PRICE_URL))
    if square_images := set(GEMINI_1K_IMAGES).intersection(live_rows):
        source = fetch_html(URL)
        for mid in square_images:
            result.prices[mid] = _square_image_price(source, mid)
    unreviewed = sorted(mid for mid, row in live_rows.items() if row.get("routable_reason") == "unreviewed-decision-model")
    if unreviewed:
        result.notes.append("Decisions models awaiting native pricing and adapter review: " + ", ".join(unreviewed))
    result.prices, applied_aliases = apply_required_model_price_aliases(
        result.prices,
        frozenset(model_id for model_id in PRICE_ALIASES if model_id in live_rows),
        PRICE_ALIASES,
    )
    if applied_aliases:
        result.notes.append("applied approved price aliases: " + ", ".join(applied_aliases))
    errors = validate(result.prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    api_key = os.environ.get("GEMINI_API_KEY")
    checked = models_requiring_canary(MANIFEST_PATH, result.prices) - {DECISION_ID, NANO_ID, *GEMINI_1K_IMAGES}
    healthy = {
        model_id
        for model_id in checked
        if _probe_generate_content(
            api_key=api_key,
            native_id=str(live_rows[model_id]["upstream_id"]),
        )
    }
    apply_canary_results(
        live_rows,
        checked_model_ids=checked,
        healthy_model_ids=healthy,
    )
    _DISCOVERED_MANIFEST_ROWS = live_rows
    if result.source != "stale_snapshot":
        # The manifest's availability view came from a complete live API feed;
        # use that freshness marker for consecutive-miss accounting.
        result.source = "api"
    result.notes.append(
        f"canaried {len(checked)} new/held routes ({len(healthy)} healthy)"
    )
    return result


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    """Rebuild Gemini supplemental routes from Google's live models feed."""

    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    rows = raw.get("models")
    if not isinstance(rows, list):
        raise RuntimeError("gemini manifest has no models list")

    if not _DISCOVERED_MANIFEST_ROWS:
        guarded = guard_manifest_prune(rows, [], provider_slug=SLUG)
        if guarded is rows:
            return ["gemini: kept old manifest (mass-prune guard)"]
        raise RuntimeError("gemini discovery returned no supported model rows")

    existing_by_id = {
        row["id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    present_rows: dict[str, dict[str, Any]] = {}
    updated: list[str] = []
    appended: list[str] = []
    for model_id, discovered in sorted(_DISCOVERED_MANIFEST_ROWS.items()):
        existing = existing_by_id.get(model_id)
        if existing is None:
            row: dict[str, Any] = {
                "display_name": str(discovered.get("display_name") or model_id),
                "title": model_id,
                "model_type": "chat",
                "features": [],
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "endpoints": ["chat/completions"],
                "status": 1,
            }
            appended.append(model_id)
        else:
            # Preserve human annotations and routable:false on known rows.
            row = dict(existing)
        row.update(discovered)
        if model_id in {NANO_ID, *GEMINI_1K_IMAGES}:
            # Like the other Gemini image models this is token-priced, not fixed.
            row.update(model_type="chat", features=["image-generation"], endpoints=["images"],
                       input_modalities=["text"], output_modalities=["image"])
            if (existing is None or existing.get("endpoints") != ["images"]
                    or existing.get("routable") is False or model_id not in result.prices
                    or row.get("upstream_id") != model_id.removeprefix("google/")):
                row.update(routable=False, routable_reason="image-native-probe-required")
        if model_id == DECISION_ID:
            # A chat canary is not a Decisions qualification. New or held
            # entries need their own native release evidence before activation.
            if existing is None or existing.get("model_type") != "decision" or existing.get("routable") is False:
                reason = row.get("routable_reason")
                if not reason or reason in {"delisted-upstream", "awaiting-price", "price-unavailable", "provider-canary-failed"}:
                    reason = "decision-native-probe-required"
                row.update(routable=False, routable_reason=reason)
            row.pop("max_output_tokens", None)
        if _refresh_price(row, result, model_id):
            updated.append(model_id)
        elif existing is None:
            row["routable"] = False
        present_rows[model_id] = row

    rebuilt = reconcile_manifest_tombstones(
        rows,
        present_rows,
        priced_ids=set(result.prices) | {
            mid for mid in present_rows if mid in PREVIEW_SPEECH_IDS
        } | {
            mid for mid in present_rows if mid in SPEECH_MODELS
            and SPEECH_MODELS[mid].provider == "google-ai-studio"
        } | {
            mid for mid in present_rows if mid in TRANSCRIPTION_MODELS
            and TRANSCRIPTION_MODELS[mid].provider == "google-ai-studio"
        },
        source=result.source,
    )
    guarded = guard_manifest_prune(rows, rebuilt, provider_slug=SLUG)
    if guarded is rows:
        return ["gemini: kept old manifest (mass-prune guard)"]

    rebuilt_by_id = {
        row["id"]: row
        for row in rebuilt
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    tombstoned = sorted(
        model_id
        for model_id, old_row in existing_by_id.items()
        if old_row.get("routable") is not False
        and rebuilt_by_id.get(model_id, {}).get("routable") is False
    )
    raw["models"] = rebuilt
    raw["provider"] = "google-ai-studio"
    raw["source"] = MODELS_URL
    raw["pricing_source"] = URL
    raw["generated_at"] = (
        datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    raw["model_count"] = len(rebuilt)
    MANIFEST_PATH.write_text(
        json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    changes: list[str] = []
    if appended:
        changes.append(f"appended {len(appended)}")
    if tombstoned:
        changes.append(f"tombstoned {len(tombstoned)} unavailable")
    suffix = f", {', '.join(changes)}" if changes else ""
    return [f"gemini: refreshed Google AI Studio manifest ({len(updated)} priced rows{suffix})"]
