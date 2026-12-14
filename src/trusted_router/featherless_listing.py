"""Offline validation shared by the directory export and live detail lookup."""
from __future__ import annotations

import re
from decimal import Decimal, DecimalException
from typing import Any

_COMPONENT = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}"
_NATIVE = re.compile(rf"{_COMPONENT}/{_COMPONENT}")
_CREDENTIAL_SHAPED = re.compile(r"(?:^|/)(?:hf_|sk-|gh[pors]_|AIza|AKIA)[A-Za-z0-9_-]{20,}")


def valid_native(native: str) -> bool:
    return bool(
        _NATIVE.fullmatch(native) and ".." not in native and "./" not in native
        and not native.endswith(".") and not _CREDENTIAL_SHAPED.search(native)
    )


def _rate(raw: Any) -> int:
    # API prompt/completion = USD/token; our costs = micro-USD per million.
    amount = Decimal(str(raw))
    if not amount.is_finite() or not Decimal("1e-12") <= amount <= Decimal("0.0001"):
        raise ValueError("missing or out-of-range token price")
    scaled = amount * 10**12
    if scaled != scaled.to_integral_value():
        raise ValueError("unsupported price precision")
    return int(scaled)


def listing_rates(row: dict[str, Any]) -> tuple[int, int, int | None] | None:
    """Fields shared by the plan list and the mandatory live detail check.

    The list has no task or deployment fields. Never authorize on this alone.
    """
    pricing, features = row.get("pricing"), row.get("features", {})
    context, limit = row.get("context_length"), row.get("max_completion_tokens")
    if (
        row.get("is_gated") is not False
        or not isinstance(pricing, dict) or not isinstance(features, dict) or features.get("audio_output")
        or type(context) is not int or not 0 < context <= 2**24
        or (limit is not None and (type(limit) is not int or not 0 < limit <= context))
    ):
        return None
    try:
        prompt, completion = _rate(pricing.get("prompt")), _rate(pricing.get("completion"))
        cached = None
        for key, value in pricing.items():
            if key in {"prompt", "completion"} or (value is None and key in {
                "image", "request", "input_cache_read", "input_cache_reads", "cache_read",
            }):
                continue
            if key in {"input", "output"}:
                expected = prompt if key == "input" else completion
                if Decimal(str(value)) != Decimal(expected) / 10**6:
                    return None
            elif key in {"input_cache_read", "input_cache_reads", "cache_read"}:
                if cached is not None:
                    return None
                cached = _rate(value)
                if cached > prompt:
                    return None
            elif Decimal(str(value)) != 0:
                return None  # An unrecognized charge cannot be safely billed.
    except (DecimalException, ValueError):
        return None
    return prompt, completion, cached
