"""Tariffs for qualified DeepInfra native endpoints outside its chat feed."""
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from trusted_router.provider_contracts import (
    DEEPINFRA_DECISIONS,
    DEEPINFRA_RERANK_ADDITIONS,
    DREX_MAX_V2,
    NEMOTRON_DECISION,
)

RERANK_NATIVE = frozenset({
    "Qwen/Qwen3-Reranker-0.6B", "Qwen/Qwen3-Reranker-8B", *DEEPINFRA_RERANK_ADDITIONS.values(),
})
EMBED_NATIVE = frozenset({
    "BAAI/bge-m3-multi",
    "BAAI/bge-m3-multi-8k",
    "google/embeddinggemma-2",
    "intfloat/multilingual-e5-large-instruct",
    "nvidia/llama-nemotron-embed-vl-1b-v2",
    "nvidia/Nemotron-3-Embed-1B-NVFP4",
    "nvidia/Nemotron-3.5-Embed-1B-BF16",
    "nvidia/Nemotron-3.5-Embed-8B-BF16",
    "sentence-transformers/clip-ViT-B-32",
    "sentence-transformers/clip-ViT-B-32-multilingual-v1",
})


def decision_row(mid: str, row: dict[str, Any], observed: datetime) -> dict[str, Any] | None:
    """Renew only the reviewed live offer. The numeric rate already includes the discount."""
    native = DEEPINFRA_DECISIONS.get(mid)
    if native is None or row.get("model_name") != native:
        return None
    price = row.get("pricing")
    expected: tuple[str, float | None, int]
    if mid == NEMOTRON_DECISION:
        display = "NVIDIA Nemotron 3.5 Decision 8B"
        expected = ("$0.042 / 1M tokens", None, 42_000)
    elif mid == DREX_MAX_V2:
        display, expected = "DREX Max V2", ("$0.06 / 1M tokens", None, 60_000)
    else:
        display = "Drex Max Finance" if mid.endswith("-finance") else "Drex Max"
        expected = ("$0.12 / 1M tokens", 0.5, 120_000)
    if (row.get("type") != "decision"
            or any(row.get(k) for k in ("private", "deprecated", "replaced_by"))
            or not isinstance(price, dict) or price.get("type") != "tokens"
            or price.get("short") != expected[0] or price.get("discount") != expected[1]
            or price.get("discount_ends_at") is not None or price.get("table") is not None
            or price.get("rate_per_input_token_cached") != (None if mid == NEMOTRON_DECISION else 1)
            or row.get("max_tokens") != (131072 if mid == NEMOTRON_DECISION else 262144)):
        return None
    try:
        rate = Decimal(str(price.get("cents_per_input_token"))) * 10_000_000_000
        output = Decimal(str(price.get("cents_per_output_token")))
    except InvalidOperation:
        return None
    if not rate.is_finite() or not output.is_finite() or rate != expected[2] or output != 0:
        return None
    # This is our own freshness ceiling, not a claim about the provider's end date.
    # Bucket checks to avoid a release on every hourly refresh.
    deadline = observed.replace(hour=observed.hour // 12 * 12, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return {
        "id": mid, "upstream_id": native, "display_name": display,
        "model_type": "decision", "input_modalities": ["text"], "output_modalities": ["decision"],
        "endpoints": ["decide"], "context_length": row["max_tokens"],
        "supported_sampling_parameters": [], "supported_features": [],
        "input_token_price_per_m": int(rate), "output_token_price_per_m": 0,
        "pricing_valid_until": deadline.isoformat(), "pricing_source": "https://api.deepinfra.com/models/list",
    }


def tariff(row: dict[str, Any], *, audio: bool, embedding: bool = False) -> int:
    price = row.get("pricing")
    if audio and embedding:
        raise ValueError("Ambiguous DeepInfra native tariff")
    kind, unit, field, scale = (
        ("automatic-speech-recognition", "input_length", "cents_per_input_sec", 600_000)
        if audio else ("reranker", "input_tokens", "cents_per_input_token", 10_000_000_000)
    )
    if embedding:
        kind = "embeddings"
    # The embedding gateway only accepts strings, even for vision encoders.
    if (row.get("type") != kind or not isinstance(price, dict) or price.get("type") != unit
            or any(row.get(k) for k in ("private", "deprecated", "replaced_by"))
            or any(price.get(k) for k in ("discount", "table"))
            or (not embedding and price.get("cents_per_image_token"))):
        raise ValueError("Unsupported DeepInfra native tariff")
    try:
        amount = Decimal(str(price.get(field))) * scale
    except (ValueError, InvalidOperation) as exc:
        raise ValueError("Invalid DeepInfra native rate") from exc
    if not amount.is_finite() or amount < 1:
        raise ValueError("Invalid DeepInfra native rate")
    return int(amount.to_integral_value(rounding=ROUND_HALF_UP))
