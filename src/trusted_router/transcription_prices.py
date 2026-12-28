"""Prepaid transcription rates projected from the public model catalog."""
from __future__ import annotations

from decimal import Decimal
from typing import Any


def _usd(value: Decimal) -> str:
    return format(value.normalize(), "f")


def public_transcription_prices() -> dict[str, Any]:
    from trusted_router.routes.catalog import public_model_shapes

    rows = []
    for model in public_model_shapes():
        tr = model["trustedrouter"]
        spec = tr.get("transcription")
        if not spec or not tr.get("prepaid_available") or tr.get("internal_only"):
            continue
        rates = spec["pricing"]
        hourly = None
        if "input_audio_hour" in rates:
            hourly = _usd(Decimal(rates["input_audio_hour"]))
        elif "input_audio_minute" in rates:
            hourly = _usd(Decimal(rates["input_audio_minute"]) * 60)
        rows.append({
            "id": model["id"], "name": model["name"], "provider": tr["provider"],
            "billing_unit": spec["billing_unit"], "pricing": rates,
            "usd_per_audio_hour": hourly, "source": spec["pricing_source"],
        })
    return {"schema_version": 1, "currency": "USD", "basis": "prepaid",
            "data": sorted(rows, key=lambda row: row["id"])}


def transcription_chart() -> dict[str, Any]:
    rows = public_transcription_prices()["data"]
    duration = sorted((row for row in rows if row["usd_per_audio_hour"] is not None),
                      key=lambda row: (Decimal(row["usd_per_audio_hour"]), row["id"]))
    other = []
    for row in rows:
        rates = row["pricing"]
        if "request" in rates:
            other.append((row, "$" + rates["request"] + " / request"))
        elif "prompt" in rates and "completion" in rates:
            inp, out = (_usd(Decimal(rates[k]) * 1_000_000) for k in ("prompt", "completion"))
            other.append((row, f"${inp} input / ${out} output per million tokens"))
    return {"duration": duration, "maximum": duration[-1]["usd_per_audio_hour"] if duration else "1",
            "other": other}
