"""Tariffs for qualified DeepInfra native endpoints outside its chat feed."""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

RERANK_NATIVE = frozenset({"Qwen/Qwen3-Reranker-0.6B", "Qwen/Qwen3-Reranker-8B"})


def tariff(row: dict[str, Any], *, audio: bool) -> int:
    price = row.get("pricing")
    kind, unit, field, scale = (
        ("automatic-speech-recognition", "input_length", "cents_per_input_sec", 600_000)
        if audio else ("reranker", "input_tokens", "cents_per_input_token", 10_000_000_000)
    )
    if (row.get("type") != kind or not isinstance(price, dict) or price.get("type") != unit
            or any(row.get(k) for k in ("private", "deprecated", "replaced_by"))
            or any(price.get(k) for k in ("discount", "table", "cents_per_image_token"))):
        raise ValueError("Unsupported DeepInfra native tariff")
    try:
        amount = Decimal(str(price.get(field))) * scale
    except (ValueError, InvalidOperation) as exc:
        raise ValueError("Invalid DeepInfra native rate") from exc
    if not amount.is_finite() or amount < 1:
        raise ValueError("Invalid DeepInfra native rate")
    return int(amount.to_integral_value(rounding=ROUND_HALF_UP))
