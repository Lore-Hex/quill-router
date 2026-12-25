"""Tinfoil — human-only provider config.

Tinfoil's `/v1/models` endpoint at inference.tinfoil.sh returns full
JSON with per-model pricing inline:

    {"id": "kimi-k2-6", "pricing": {"inputTokenPricePer1M": 1.5,
                                    "outputTokenPricePer1M": 5.25, ...}}

So we bypass the parser tier entirely (same shape as the Together
adapter) and translate native ids → OR-canonical inline.

OpenAI-compatible chat completions at inference.tinfoil.sh/v1.
"""

from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from scripts.pricing.base import (
    ModelPrice,
    ProviderPricingResult,
    validate,
)
from scripts.pricing.base import (
    fetch_catalog_json as fetch_json,
)
from scripts.pricing.catalog_pages import lists_endpoint
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.model_ids import mapped_or_canonical_model_id, remember_upstream_id
from scripts.pricing.tinfoil_audio import VOXTRAL_HOLD, VOXTRAL_ID, token_prices
from trusted_router.provider_contracts import (
    DEEPSEEK_FLASH_1214,
    TINFOIL_DECISIONS,
    TINFOIL_FLASH_1214_NATIVE,
)
from trusted_router.provider_lifecycle import provider_model_retired

SLUG = "tinfoil"
URL = "https://inference.tinfoil.sh/v1/models"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "tinfoil.json"
)

EXPECTED_MODELS = [
    "deepseek/deepseek-v4-flash",
    "deepseek/deepseek-v4.1-flash",
    "moonshotai/kimi-k3",
    "z-ai/glm-5.2",
    "z-ai/glm-5.3",
    "z-ai/glm-5.3-flash",
    "google/gemma-4-31b-it",
]

# Tinfoil-native id → TR-canonical id. Most are renamings to align
# with OR's `vendor/model-name` convention. Tinfoil also wraps each
# model in their TEE attestation pipeline, but the underlying weights
# match the upstream model.
_NATIVE_TO_OR_ID = {
    "inkling-2-small": "thinkingmachines/inkling-2-small",
    "kimi-k2-6": "moonshotai/kimi-k2.6",
    "kimi-k2-7-code": "moonshotai/kimi-k2.7-code",
    # Kimi K3 launched on Tinfoil's public API on 2026-08-20. Keeping the
    # native ID explicit prevents a future generic-id normalization change
    # from silently dropping this confidential route.
    "kimi-k3": "moonshotai/kimi-k3",
    # Tinfoil's November 5 notice names kimi-k3-1-pro as kimi-k3's
    # replacement (kimi-k3 retires 2026-11-12). Tinfoil spells the version
    # with dashes, so the generic normalization cannot map it.
    "kimi-k3-1-pro": "moonshotai/kimi-k3.1-pro",
    "glm-5-1": "z-ai/glm-5.1",
    "glm-5-2": "z-ai/glm-5.2",
    "glm-5-3": "z-ai/glm-5.3",
    "glm-5-3-flash": "z-ai/glm-5.3-flash",
    "deepseek-v4-flash": "deepseek/deepseek-v4-flash",
    "deepseek-v4-1-flash": "deepseek/deepseek-v4.1-flash",
    TINFOIL_FLASH_1214_NATIVE: DEEPSEEK_FLASH_1214,
    "deepseek-v4-pro": "deepseek/deepseek-v4-pro",
    "gemma4-31b": "google/gemma-4-31b-it",
    "qwen3-vl-30b": "qwen/qwen3-vl-30b-a3b-instruct",
    "llama3-3-70b": "meta-llama/llama-3.3-70b-instruct",
    "gpt-oss-120b": "openai/gpt-oss-120b",
    "gpt-oss-safeguard-120b": "openai/gpt-oss-safeguard-120b",
    "voxtral-small-24b": "mistralai/voxtral-small-24b",
    "whisper-large-v3-turbo": "openai/whisper-large-v3-turbo",
    "qwen3-tts": "qwen/qwen3-tts",
    "voxtral-tts": "mistralai/voxtral-4b-tts-2603",
    "voxtral-mini-4b-realtime": "mistralai/voxtral-mini-4b-realtime-2602",
    "nomic-embed-text": "nomic-ai/nomic-embed-text",
    # Qwen3-Embedding-0.6B in Tinfoil's attested enclave. It gets its own ID,
    # not qwen/qwen3-embedding-0.6b: that ID routes to non-confidential hosts
    # whose serving stack is not verifiably the same, and embedding routing
    # falls back across every host of one ID unless a request sets a privacy
    # floor, so a single index could silently mix vectors from both.
    "qwen-embed-text": "qwen/qwen3-embedding-0.6b-tinfoil",
    **{mid.removeprefix("tinfoil/"): mid for mid in TINFOIL_DECISIONS},
}
UPSTREAM_ID_MAP = {or_id: native_id for native_id, or_id in _NATIVE_TO_OR_ID.items()}
# Tinfoil's own name for this model matches the non-confidential route's.
_DISPLAY_NAMES = {"qwen-embed-text": "Qwen3 Embedding 0.6B (Tinfoil)"}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}

# Tinfoil upgraded this stable native ID in place. Publish the dated model
# only while its authoritative catalog explicitly identifies the revision.
_DEEPSEEK_1017_ID = "deepseek/deepseek-v4.1-flash-1017"
_DEEPSEEK_1017_DESCRIPTION = re.compile(r"^DeepSeek V4\.1 Flash \(1017\)(?:,|$)")

# Only variants whose canonical spelling is stable may bypass manual review.
# Quantization/build suffixes (for example ``-fp8`` or a date) can describe a
# deployment rather than a distinct public model and must stay review-gated.
_GLM_NATIVE_ID_RE = re.compile(r"^glm-(\d+)-(\d+)(?:-(flash|air|fast|turbo))?$")
_ANNOUNCED_FEED_REMOVALS = (("z-ai/glm-5.2", "glm-5-2"),)
_PRESERVED_MANIFEST_FIELDS = frozenset(
    {
        "id",
        "upstream_id",
        "display_name",
        "title",
        "model_type",
        "features",
        "input_modalities",
        "output_modalities",
        "endpoints",
        "status",
        "context_length",
        "max_output_tokens",
        # A model may have been held by a canary or operator after the last
        # successful discovery. Preserving a delisted-but-announced route must
        # never clear that safety state on the next refresh.
        "routable",
        "routable_reason",
        "unresolved_since",
    }
)


def _canonical_model_id(native_id: str) -> str | None:
    """Map reviewed IDs and safely recognize future Tinfoil GLM releases."""

    normalized = native_id.strip().casefold()
    explicit = _NATIVE_TO_OR_ID.get(normalized)
    if explicit is not None:
        return explicit
    match = _GLM_NATIVE_ID_RE.fullmatch(normalized)
    if match is not None:
        major, minor, variant = match.groups()
        suffix = f"-{variant}" if variant else ""
        return f"z-ai/glm-{major}.{minor}{suffix}"
    return mapped_or_canonical_model_id(native_id, _NATIVE_TO_OR_ID)


def _preserve_announced_feed_removals(
    prices: dict[str, ModelPrice],
    discovered: dict[str, dict[str, Any]],
    notes: list[str],
) -> None:
    """Keep announced, still-callable routes until their lifecycle cutoff.

    Tinfoil can remove a model from ``/v1/models`` before its stated API
    retirement. Preserve the committed, last-known-good price and metadata
    during that migration window; the shared lifecycle policy removes the
    route at the exact cutoff even if this manifest remains unchanged.
    """

    pending = [
        (model_id, upstream_id)
        for model_id, upstream_id in _ANNOUNCED_FEED_REMOVALS
        if model_id not in prices
        and not provider_model_retired(SLUG, model_id, upstream_id)
    ]
    if not pending:
        return
    try:
        payload = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError) as exc:
        notes.append(f"could not preserve announced feed removals: {type(exc).__name__}")
        return
    rows = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        notes.append("could not preserve announced feed removals: invalid manifest")
        return
    existing = {
        row.get("id"): row
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    for model_id, upstream_id in pending:
        row = existing.get(model_id)
        if not isinstance(row, dict):
            notes.append(f"announced feed removal missing from manifest: {model_id}")
            continue
        prompt = row.get("input_token_price_per_m")
        completion = row.get("output_token_price_per_m")
        cached = row.get("cached_input_token_price_per_m")
        if (
            not isinstance(prompt, int)
            or isinstance(prompt, bool)
            or not isinstance(completion, int)
            or isinstance(completion, bool)
            or (cached is not None and (not isinstance(cached, int) or isinstance(cached, bool)))
        ):
            notes.append(f"announced feed removal has invalid manifest price: {model_id}")
            continue
        prices[model_id] = ModelPrice(
            prompt_micro_per_m=prompt,
            completion_micro_per_m=completion,
            prompt_cached_micro_per_m=cached,
        )
        discovered[model_id] = {
            key: value for key, value in row.items() if key in _PRESERVED_MANIFEST_FIELDS
        }
        discovered[model_id]["upstream_id"] = upstream_id
        notes.append(
            f"preserved {model_id} with last-known-good manifest pricing "
            "until its announced retirement"
        )


def _microdollars_per_million(raw: object) -> int | None:
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not value.is_finite() or value < 0:
        return None
    return int((value * Decimal(1_000_000)).to_integral_value(ROUND_HALF_UP))


def _decision_price(row: dict[str, Any], model_id: str) -> ModelPrice | None:
    pricing = row.get("pricing")
    if (row.get("id") != model_id.removeprefix("tinfoil/")
            or row.get("hugging_face_id") != TINFOIL_DECISIONS[model_id]
            or row.get("type") != "decision" or row.get("multimodal") is not False
            or row.get("endpoints") != ["/v1/decisions"] or row.get("context_window") != 32_768
            or not isinstance(pricing, dict)
            or set(pricing) != {"inputTokenPricePer1M", "outputTokenPricePer1M", "requestPrice"}):
        return None
    try:
        if any(Decimal(str(pricing[k])) != 0 for k in ("outputTokenPricePer1M", "requestPrice")):
            return None
        rate = Decimal(str(pricing["inputTokenPricePer1M"])) * 1_000_000
        if not rate.is_finite() or rate <= 0 or rate != rate.to_integral_value():
            return None
    except InvalidOperation:
        return None
    return ModelPrice(int(rate), 0)


def _chat_manifest_row(
    source: dict[str, Any],
    *,
    model_id: str,
    upstream_id: str,
) -> dict[str, Any] | None:
    model_type = source.get("type")
    if model_type not in (None, "chat", "safety", "embedding"):
        return None
    raw_endpoints = source.get("endpoints")
    endpoint_names = (
        {str(endpoint) for endpoint in raw_endpoints} if isinstance(raw_endpoints, list) else set()
    )
    embedding = model_type == "embedding"
    expected_endpoint = "/v1/embeddings" if embedding else "/v1/chat/completions"
    if endpoint_names and expected_endpoint not in endpoint_names:
        return None

    endpoints = ["chat/completions"]
    if "/v1/responses" in endpoint_names:
        endpoints.append("responses")
    features: list[str] = []
    if source.get("reasoning") is True:
        features.append("reasoning")
    if source.get("tool_calling") is True:
        features.append("function-calling")
    multimodal = source.get("multimodal") is True
    if multimodal:
        features.append("multimodal")

    row: dict[str, Any] = {
        "id": model_id,
        "upstream_id": upstream_id,
        "display_name": _DISPLAY_NAMES.get(upstream_id) or str(source.get("name") or upstream_id),
        "title": model_id,
        "model_type": "embedding" if embedding else "chat",
        "features": features,
        "input_modalities": ["text", "image"] if multimodal else ["text"],
        "output_modalities": ["embeddings"] if embedding else ["text"],
        "endpoints": ["embeddings"] if embedding else endpoints,
        "status": 1,
    }
    context_window = source.get("context_window")
    if isinstance(context_window, int) and not isinstance(context_window, bool):
        if context_window > 0:
            row["context_length"] = context_window
    return row


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    payload = fetch_json(URL)
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise RuntimeError("tinfoil: /v1/models returned unexpected shape")
    voxtral_count = sum(isinstance(row, dict) and row.get("id") == VOXTRAL_ID for row in rows)
    prices: dict[str, ModelPrice] = {}
    discovered: dict[str, dict[str, Any]] = {}
    seen_decisions: set[str] = set()
    notes: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        native_id = row.get("id")
        if not isinstance(native_id, str):
            continue
        or_id = _canonical_model_id(native_id)
        if or_id is None:
            notes.append(f"unmapped native id: {native_id}")
            continue
        if or_id == DEEPSEEK_FLASH_1214 and (
            native_id != TINFOIL_FLASH_1214_NATIVE
            or row.get("hugging_face_id") != "deepseek-ai/DeepSeek-V4.1-Flash-1214"
        ):
            notes.append("held Tinfoil Flash 1214: unconfirmed checkpoint")
            continue
        if or_id in TINFOIL_DECISIONS:
            # Never republish a different checkpoint under an attested alias.
            if provider_model_retired(SLUG, or_id, native_id):
                continue
            decision_price = _decision_price(row, or_id)
            duplicate = or_id in seen_decisions
            seen_decisions.add(or_id)
            if decision_price is None or duplicate:
                prices.pop(or_id, None)
                discovered.pop(or_id, None)
                notes.append(f"held {or_id}: decision contract or tariff changed")
                continue
            prices[or_id] = decision_price
            discovered[or_id] = {
                "id": or_id, "upstream_id": native_id, "hugging_face_id": TINFOIL_DECISIONS[or_id],
                "display_name": str(row.get("name") or native_id),
                "model_type": "decision", "context_length": 32_768,
                "input_modalities": ["text"], "output_modalities": ["decision"],
                "endpoints": ["decide"], "features": [], "status": 1,
            }
            continue
        remember_upstream_id(UPSTREAM_ID_MAP, or_id, native_id)
        if provider_model_retired(SLUG, or_id, native_id):
            continue
        manifest_row = _chat_manifest_row(
            row,
            model_id=or_id,
            upstream_id=native_id,
        )
        if native_id == VOXTRAL_ID:
            discovered[or_id] = {
                "id": or_id, "upstream_id": native_id,
                "display_name": str(row.get("name") or native_id),
                "model_type": "audio", "input_modalities": ["audio"],
                "output_modalities": ["transcription"], "endpoints": ["audio/transcriptions"],
                "billing_unit": "tokens",
            }
            try:
                if voxtral_count != 1:
                    raise ValueError("Duplicate Tinfoil audio model")
                tariff = token_prices(row)
            except ValueError as exc:
                discovered[or_id].update(routable=False, routable_reason=VOXTRAL_HOLD)
                notes.append(f"held {native_id}: {exc}")
            else:
                prices[or_id] = ModelPrice(tariff["input"], tariff["output"])
                discovered[or_id].update(routable=True, input_token_price_per_m=tariff["input"],
                                         output_token_price_per_m=tariff["output"])
            continue
        pricing = row.get("pricing") or {}
        if not isinstance(pricing, dict):
            continue
        request_micro = _microdollars_per_million(pricing.get("requestPrice", 0))
        if (
            native_id == "whisper-large-v3-turbo"
            and row.get("type") == "audio"
            and lists_endpoint(row, "/v1/audio/transcriptions")
            and request_micro is not None and request_micro > 0
            and pricing.get("inputTokenPricePer1M") == 0
            and pricing.get("outputTokenPricePer1M") == 0
        ):
            discovered[or_id] = {
                "id": or_id, "upstream_id": native_id,
                "display_name": str(row.get("name") or native_id),
                "model_type": "audio", "input_modalities": ["audio"],
                "output_modalities": ["transcription"], "endpoints": ["audio/transcriptions"],
                "routable": True, "billing_unit": "request",
                "fixed_request_price_microdollars": request_micro,
            }
            continue
        if (
            native_id in {"qwen3-tts", "voxtral-tts"}
            and row.get("type") == "tts"
            and lists_endpoint(row, "/v1/audio/speech")
            and request_micro is not None and request_micro > 0
            and pricing.get("inputTokenPricePer1M") == 0
            and pricing.get("outputTokenPricePer1M") == 0
        ):
            # Tariffs are refreshed and guarded separately by pricing.speech.
            # Do not inject request prices into the token-price index.
            discovered[or_id] = {
                "id": or_id, "upstream_id": native_id,
                "display_name": str(row.get("name") or native_id),
                "model_type": "tts", "input_modalities": ["text"],
                "output_modalities": ["speech"], "endpoints": ["audio/speech"],
                "routable": True, "billing_unit": "request",
                "fixed_request_price_microdollars": request_micro,
            }
            continue
        if manifest_row is None or request_micro is None or request_micro != 0:
            kind = str(row.get("type") or "chat")
            raw_endpoints = row.get("endpoints")
            discovered[or_id] = {
                "id": or_id, "upstream_id": native_id,
                "display_name": str(row.get("name") or native_id),
                "model_type": kind,
                "input_modalities": ["audio"] if kind == "audio" else ["text"],
                "output_modalities": ["audio"] if kind == "tts" else ["text"],
                "endpoints": [str(path).removeprefix("/v1/") for path in raw_endpoints]
                if isinstance(raw_endpoints, list) else [],
                "routable": False,
                "routable_reason": "unsupported-endpoint-or-billing",
            }
            notes.append(f"held unsupported endpoint or request tariff: {native_id}")
            continue
        input_micro = _microdollars_per_million(pricing.get("inputTokenPricePer1M"))
        output_micro = _microdollars_per_million(pricing.get("outputTokenPricePer1M"))
        if input_micro is None or output_micro is None:
            continue
        cached_raw = pricing.get("cachedInputTokenPricePer1M")
        cached_input_micro = (
            _microdollars_per_million(cached_raw) if cached_raw is not None else None
        )
        if cached_raw is not None and cached_input_micro is None:
            notes.append(f"invalid cached-input price for {native_id}: {cached_raw!r}")
        prices[or_id] = ModelPrice(
            prompt_micro_per_m=input_micro,
            completion_micro_per_m=output_micro,
            prompt_cached_micro_per_m=cached_input_micro,
        )
        # Every explicitly reviewed native ID participates in discovery, not
        # only the handful of headline models in EXPECTED_MODELS.
        if (
            native_id.strip().casefold() in _NATIVE_TO_OR_ID
            or _GLM_NATIVE_ID_RE.fullmatch(native_id.strip().casefold()) is not None
        ):
            discovered[or_id] = manifest_row
            description = row.get("description")
            if (
                native_id == "deepseek-v4-1-flash"
                and isinstance(description, str)
                and _DEEPSEEK_1017_DESCRIPTION.match(description) is not None
            ):
                prices[_DEEPSEEK_1017_ID] = prices[or_id]
                discovered[_DEEPSEEK_1017_ID] = {
                    **manifest_row,
                    "id": _DEEPSEEK_1017_ID,
                    "title": _DEEPSEEK_1017_ID,
                    "display_name": "DeepSeek V4.1 Flash 1017",
                }
                remember_upstream_id(UPSTREAM_ID_MAP, _DEEPSEEK_1017_ID, native_id)

    _preserve_announced_feed_removals(prices, discovered, notes)
    _DISCOVERED_MANIFEST_ROWS = discovered

    active_expected_models = [
        model_id
        for model_id in EXPECTED_MODELS
        if not provider_model_retired(SLUG, model_id, UPSTREAM_ID_MAP.get(model_id))
    ]
    errors = validate(prices, active_expected_models)
    if errors:
        notes.append(f"validation notes: {errors}")
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=URL,
        notes=notes,
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    holds = {} if _DEEPSEEK_1017_ID in _DISCOVERED_MANIFEST_ROWS else {
        _DEEPSEEK_1017_ID: "upstream-revision-unconfirmed",
    }
    if DEEPSEEK_FLASH_1214 not in _DISCOVERED_MANIFEST_ROWS:
        holds[DEEPSEEK_FLASH_1214] = "upstream-revision-unconfirmed"
    # A mass-prune guard may keep previously healthy rows, but it must not
    # reactivate an explicit media route with an unbillable tariff.
    voxtral = _NATIVE_TO_OR_ID[VOXTRAL_ID]
    invalid_tariff = _DISCOVERED_MANIFEST_ROWS.get(voxtral, {}).get("routable_reason") == VOXTRAL_HOLD
    if invalid_tariff and MANIFEST_PATH.exists():
        old_rows = json.loads(MANIFEST_PATH.read_text())["models"]
        if any(isinstance(r, dict) and r.get("id") == voxtral and r.get("routable") is not False
               for r in old_rows):
            holds[voxtral] = VOXTRAL_HOLD
    disabled = {voxtral} if invalid_tariff else set()
    for model_id in TINFOIL_DECISIONS:
        if model_id not in result.prices:
            holds[model_id] = "decision-contract-changed"
            disabled.add(model_id)
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=URL,
        # Do not let tombstone grace periods keep a dated route callable after
        # its stable upstream ID stops identifying the promised revision.
        operator_hold_reasons=holds,
        confirmed_disabled_ids=disabled,
    )
