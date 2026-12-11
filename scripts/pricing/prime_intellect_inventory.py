"""Read-only Prime Inference inventory. Discovery does not authorize a customer route."""

from __future__ import annotations

import argparse
import json
import os
import re
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from scripts.pricing.catalog_pages import catalog_get

URL = "https://api.pinference.ai/api/v1/models"
_MODEL = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.:-]+")
_RATES = ("input_usd_per_mtok", "output_usd_per_mtok", "cache_read_usd_per_mtok", "cache_write_usd_per_mtok")
_TASKS = {"text": "chat", "embeddings": "embeddings", "rerank": "rerank",
          "transcription": "transcription", "decisions": "decisions"}


def _prices(pricing: Any) -> dict[str, str]:
    if not isinstance(pricing, dict) or pricing.keys() - {*_RATES, "effective_at"}:
        raise ValueError("unexpected Prime pricing contract")
    result: dict[str, str] = {}
    for i, field in enumerate(_RATES):
        value = pricing.get(field)
        if value is None and i >= 2:
            continue
        try:
            rate = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"invalid Prime price: {field}") from exc
        if not rate.is_finite() or rate < 0:
            raise ValueError(f"invalid Prime price: {field}")
        result[field] = str(rate)
    return result


def parse_inventory(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or payload.get("object") != "list" or not isinstance(payload.get("data"), list):
        raise ValueError("unexpected Prime model list")
    inventory = []
    seen: set[str] = set()
    for row in payload["data"]:
        if not isinstance(row, dict) or row.get("object") != "model":
            raise ValueError("unexpected Prime model entry")
        native = row.get("id")
        if not isinstance(native, str) or not _MODEL.fullmatch(native) or native.casefold() in seen:
            raise ValueError("ambiguous Prime model identity")
        seen.add(native.casefold())
        serving = row.get("serving")
        if serving not in ("hosted", "gateway"):
            raise ValueError("unknown Prime serving class")
        specs = row.get("specs")
        if specs is not None and not isinstance(specs, dict):
            raise ValueError("invalid Prime model specs")
        modalities = (specs or {}).get("modalities") or {}
        if not isinstance(modalities, dict):
            raise ValueError("invalid Prime modalities")
        declared = modalities.get("output")
        top_level = row.get("output_modalities")
        if declared is not None and top_level is not None and declared != top_level:
            raise ValueError("conflicting Prime output modalities")
        outputs = declared if declared is not None else top_level
        if outputs is not None and (not isinstance(outputs, list) or not all(isinstance(s, str) for s in outputs)):
            raise ValueError("invalid Prime output modalities")
        task = _TASKS.get(outputs[0], "unknown") if outputs and len(outputs) == 1 else "unknown"
        inventory.append({"native_id": native, "serving": serving, "task": task,
                          "pricing": _prices(row.get("pricing"))})
    if not inventory:
        raise ValueError("empty Prime inventory")
    return sorted(inventory, key=lambda item: item["native_id"])


def _team_headers(api_key: str, team_id: str) -> dict[str, str]:
    if not re.fullmatch(r"[!-~]+", api_key) or not re.fullmatch(r"[A-Za-z0-9_-]+", team_id):
        raise ValueError("team mode requires a Prime API key and a team ID")
    return {"Authorization": f"Bearer {api_key}", "X-Prime-Team-ID": team_id}


def discover(client: httpx.Client, *, api_key: str | None = None, team_id: str | None = None) -> list[dict[str, Any]]:
    # Key-only requests use the personal wallet, even for a key created in the team dashboard.
    headers = {} if api_key is None and team_id is None else _team_headers(api_key or "", team_id or "")
    response = catalog_get(client, URL, follow_redirects=False, headers=headers)
    response.raise_for_status()
    return parse_inventory(response.json())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--team", action="store_true", help="read the authenticated team catalog")
    args = parser.parse_args()
    with httpx.Client(trust_env=False, timeout=20.0) as client:
        inventory = discover(client, api_key=os.getenv("PRIME_INTELLECT_API_KEY", ""),
                             team_id=os.getenv("PRIME_TEAM_ID", "")) if args.team else discover(client)
        print(json.dumps(inventory, indent=2))
