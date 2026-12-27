"""The token-only Voxtral contract supported by transcription admission."""

from decimal import Decimal
from typing import Any

VOXTRAL_ID = "voxtral-small-24b"
VOXTRAL_HOLD = "tinfoil-unsupported-transcription-tariff"


class UnbillableAudioTariff(ValueError):
    """Tinfoil also charges for each request, which our token billing cannot express."""


def token_prices(row: dict[str, Any]) -> dict[str, int]:
    price = row.get("pricing")
    endpoints = row.get("endpoints")
    if not (row.get("id") == VOXTRAL_ID and row.get("type") == "audio"
            and isinstance(endpoints, list) and "/v1/chat/completions" in endpoints
            and isinstance(price, dict)):
        raise ValueError("Changed Tinfoil audio endpoint or missing pricing")
    fee = price.get("requestPrice")
    if type(fee) not in (int, float, Decimal):
        raise ValueError("Voxtral token billing requires an explicit requestPrice")
    result = {}
    for kind, field in (("input", "inputTokenPricePer1M"), ("output", "outputTokenPricePer1M")):
        value = price.get(field)
        if type(value) not in (int, float, Decimal):
            raise ValueError("Invalid audio token price")
        micro = Decimal(str(value)) * 1_000_000
        if not micro.is_finite() or micro <= 0 or micro != micro.to_integral_value():
            raise ValueError("Invalid audio token price")
        result[kind] = int(micro)
    if not Decimal(str(fee)).is_finite() or fee < 0:
        raise ValueError("Invalid Voxtral requestPrice")
    if fee != 0:
        raise UnbillableAudioTariff("Voxtral token billing requires a zero requestPrice")
    return result
