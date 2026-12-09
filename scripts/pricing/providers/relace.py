"""Relace first-party open-model pricing table and paid route canaries."""

from __future__ import annotations

import json
import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_TRANSPORT_RETRIES,
    PROVIDER_FETCH_UA,
    ModelPrice,
    ProviderPricingResult,
    validate,
)
from scripts.pricing.manifest import (
    apply_canary_results,
    models_requiring_canary,
    write_discovered_chat_manifest,
)
from scripts.pricing.model_ids import remember_upstream_id
from scripts.pricing.openai_catalog import probe_openai_chat

SLUG = "relace"
BASE_URL = "https://models.relace.ai/v1"
URL = "https://docs.relace.ai/docs/open-models/quickstart.md"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "relace.json"
)
EXPLICIT_MODEL_MAP = {
    "deepseek-ai/DeepSeek-V4-Flash-0731": "deepseek/deepseek-v4-flash-0731",
    "moonshotai/kimi-k3": "moonshotai/kimi-k3",
}
EXPECTED_MODELS = list(EXPLICIT_MODEL_MAP.values())
SPECIALIZED = {"relace-apply-3", "relace-search"}
MODELS_URL = BASE_URL + "/models"
UPSTREAM_ID_MAP: dict[str, str] = {}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}
MANIFEST_STALE_FALLBACK = True

_TABLE_ROW = re.compile(
    r"^\|\s*([^|]+?)\s*\|\s*`([^`]+)`\s*\|\s*([^|]+?)\s*\|"
    r"\s*\\?\$([0-9.]+)\s*/\s*M\s*\|\s*\\?\$([0-9.]+)\s*/\s*M\s*\|"
    r"\s*\\?\$([0-9.]+)\s*/\s*M\s*\|\s*$"
)


def _micro_per_m(raw: str) -> int:
    return int(Decimal(raw) * Decimal(1_000_000))


def _context_tokens(raw: str) -> int:
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([KkMm])\s*", raw)
    if match is None:
        raise RuntimeError(f"relace: unsupported context value {raw!r}")
    multiplier = 1_000 if match.group(2).casefold() == "k" else 1_000_000
    return int(Decimal(match.group(1)) * multiplier)


def _parse_quickstart(
    markdown: str,
) -> tuple[dict[str, ModelPrice], dict[str, dict[str, Any]]]:
    prices: dict[str, ModelPrice] = {}
    rows: dict[str, dict[str, Any]] = {}
    for line in markdown.splitlines():
        match = _TABLE_ROW.match(line)
        if match is None:
            continue
        display_name, native_id, context, prompt, completion, cached = match.groups()
        model_id = EXPLICIT_MODEL_MAP.get(native_id)
        if model_id is None:
            # The first-party table is allowed to grow only after a human has
            # selected a stable public TrustedRouter ID for the new route.
            continue
        remember_upstream_id(UPSTREAM_ID_MAP, model_id, native_id)
        prices[model_id] = ModelPrice(
            prompt_micro_per_m=_micro_per_m(prompt),
            completion_micro_per_m=_micro_per_m(completion),
            prompt_cached_micro_per_m=_micro_per_m(cached),
        )
        rows[model_id] = {
            "id": model_id,
            "upstream_id": native_id,
            "display_name": display_name.strip(),
            "model_type": "chat",
            "context_length": _context_tokens(context),
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "endpoints": ["chat/completions"],
            "supported_features": [
                "chat",
                "completion",
                "tools",
                "json_mode",
                "structured_outputs",
                "prompt_caching",
            ],
            "status": 1,
        }
    return prices, rows


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    api_key = os.environ.get("RELACE_API_KEY")
    if not api_key:
        raise RuntimeError("relace: RELACE_API_KEY is required for route canaries")
    transport = httpx.HTTPTransport(retries=PROVIDER_FETCH_TRANSPORT_RETRIES)
    with httpx.Client(
        timeout=PROVIDER_FETCH_TIMEOUT,
        follow_redirects=True,
        transport=transport,
    ) as client:
        response = client.get(URL, headers={"User-Agent": PROVIDER_FETCH_UA})
        response.raise_for_status()
        markdown = response.text
        native = client.get(
            MODELS_URL, headers={"Authorization": f"Bearer {api_key}"}, follow_redirects=False
        )
        native.raise_for_status()

    prices, discovered = _parse_quickstart(markdown)
    api_prices, api_rows = _specialized_catalog(native.json())
    prices.update(api_prices)
    discovered.update(api_rows)
    checked = models_requiring_canary(MANIFEST_PATH, discovered)
    healthy = {
        model_id
        for model_id in checked
        if (
            _specialized_canary(api_key, UPSTREAM_ID_MAP[model_id])
            if model_id in api_rows
            else probe_openai_chat(
                base_url=BASE_URL,
                api_key=api_key,
                model=UPSTREAM_ID_MAP[model_id],
                expected_content="PONG",
                max_tokens=256,
            )
        )
    }
    apply_canary_results(
        discovered,
        checked_model_ids=checked,
        healthy_model_ids=healthy,
    )
    _DISCOVERED_MANIFEST_ROWS = discovered
    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=URL,
        notes=[
            f"parsed {len(discovered) - len(api_rows)} hosted open models and {len(api_rows)} models from {MODELS_URL}",
            f"canaried {len(checked)} new or unhealthy routes; {len(healthy)} passed",
        ],
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=URL,
        pricing_source_url=URL,
    )


def _specialized_catalog(payload: dict) -> tuple[dict[str, ModelPrice], dict[str, dict[str, Any]]]:
    """The proprietary models publish prices per token in the authenticated list."""
    prices: dict[str, ModelPrice] = {}
    rows: dict[str, dict[str, Any]] = {}
    if not isinstance(payload.get("data"), list):
        raise ValueError("relace: expected a native data array")
    for item in payload["data"]:
        if not isinstance(item, dict) or item.get("id") not in SPECIALIZED:
            continue
        native = item["id"]
        model = "relace/" + native
        if model in rows or item.get("owned_by") != "relace":
            raise ValueError(f"relace: ambiguous native model {native}")
        rates = []
        parts = []
        for side, billable in (("input", "prompt"), ("output", "completion")):
            modalities = item.get(side + "_modalities")
            if (
                not isinstance(modalities, list)
                or len(modalities) != 1
                or modalities[0].get("type") != "text"
            ):
                raise ValueError(f"relace: unexpected {side} modality for {model}")
            part = modalities[0]
            parts.append(part)
            entries = part.get("pricing", [])
            if (
                len(entries) != 1
                or entries[0].get("type") != billable
                or entries[0].get("unit") != "token"
            ):
                raise ValueError(f"relace: missing or ambiguous {billable} tariff for {model}")
            micros = Decimal(str(entries[0]["cost_usd"])) * 1_000_000_000_000
            if not micros.is_finite() or micros <= 0 or micros != int(micros):
                raise ValueError(f"relace: invalid per-token price for {model}")
            rates.append(int(micros))
        context = parts[0]["supported_inputs"]["max_context_length"]
        output = parts[1]["max_length"]
        if (
            any(
                x.get("unit") != "token" or type(x.get("value")) is not int or x["value"] <= 0
                for x in (context, output)
            )
            or output["value"] > context["value"]
        ):
            raise ValueError(f"relace: invalid token limits for {model}")
        if native == "relace-search" and "tools" not in parts[1].get("supported_parameters", {}):
            raise ValueError("relace: search model does not advertise tools")
        remember_upstream_id(UPSTREAM_ID_MAP, model, native)
        prices[model] = ModelPrice(prompt_micro_per_m=rates[0], completion_micro_per_m=rates[1])
        rows[model] = {
            "id": model,
            "upstream_id": native,
            "display_name": item["name"],
            "model_type": "chat",
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "endpoints": ["chat/completions"],
            "context_length": context["value"],
            "max_output_tokens": output["value"],
            "status": 1,
            "supported_features": ["chat", "tools"] if native == "relace-search" else ["chat"],
            "documentation": {
                "description": "Applies a proposed edit to original code.",
                "input_format": "Wrap the original code in <code> and the edit in <update>.",
                "output_format": "The merged source text.",
                "example_input": "<code>x = 1</code><update>x = 2</update>",
                "example_output": "x = 2",
            } if native == "relace-apply-3" else {
                "description": "Locates relevant code with client-supplied search tools.",
                "input_format": "Send a question and search tools. Execute tool calls in your client.",
                "output_format": "Search tool calls or a report of the relevant file and lines.",
                "example_input": "Where does colors.py define BLUE?",
                "example_output": "A report_back tool call identifying colors.py.",
            },
        }
    return prices, rows


def _specialized_canary(key: str, native: str) -> bool:
    if native not in SPECIALIZED:
        return False
    apply = native == "relace-apply-3"
    body: dict[str, Any] = {"model": native, "max_tokens": 96 if apply else 240}
    if apply:
        body["messages"] = [
            {
                "role": "user",
                "content": "<code>def color():\n    return 'red'\n</code>\n<update>def color():\n    return 'blue'\n</update>",
            }
        ]
    else:
        body["messages"] = [
            {
                "role": "system",
                "content": "Locate code in a synthetic repository. Report only through the supplied report_back function.",
            },
            {
                "role": "user",
                "content": "The only file colors.py defines BLUE on line 1. Report where BLUE is defined.",
            },
        ]
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": "report_back",
                    "description": "Report the file defining the requested color.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            }
        ]
    try:
        r = httpx.post(
            BASE_URL + "/chat/completions",
            headers={"Authorization": "Bearer " + key},
            json=body,
            timeout=45,
            follow_redirects=False,
        )
        r.raise_for_status()
        d = r.json()
        usage = d["usage"]
        if (
            d["model"] != native
            or any(
                type(usage.get(f)) is not int or usage[f] <= 0
                for f in ("prompt_tokens", "completion_tokens")
            )
            or usage["total_tokens"] != usage["prompt_tokens"] + usage["completion_tokens"]
        ):
            return False
        message = d["choices"][0]["message"]
        if apply:
            code = message.get("content", "")
            return "def color()" in code and "blue" in code and "red" not in code
        return any(
            x["function"]["name"] == "report_back"
            and json.loads(x["function"]["arguments"]).get("path") == "colors.py"
            for x in message.get("tool_calls", [])
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return False
