"""Reviewed Toolcall contract, separate from ScaleDown's four native task tariffs."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import httpx

from scripts.pricing.base import ModelPrice, ProviderPricingResult, fetch_html
from scripts.pricing.manifest import write_discovered_chat_manifest

MODEL = "scaledown/toolcall"
SLUG = "scaledown"
MANIFEST_PROVIDER = SLUG
EXPECTED_MODELS = [MODEL]
UPSTREAM_ID_MAP = {MODEL: "toolcall"}
INCLUDE_IN_PRICE_INDEX = False
MANIFEST_STALE_FALLBACK = True
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/scaledown_toolcall.json"
PRICING_URL = "https://docs.scaledown.ai/api-reference/toolcall-overview.md"
API_URL = "https://api.scaledown.ai/v1/chat/completions"
REVIEWED_OVERVIEW = "191a4bfbe6eb7a4e5325bd34697e1710fd5e1bcc02586aba0d5a50dbd5d4a143"
# This optional documentation-search header is not part of the tariff. Match
# it literally: an unknown front matter field could qualify the quoted rate.
SEARCH_HEADER = (
    "---\nagent:\n"
    "  instructions: Use this search API to find relevant content across this site "
    "with keywords or natural-language queries, instead of crawling individual pages. "
    "Results are returned in Markdown.\n"
    "  endpoint: https://docs.scaledown.ai/.well-known/search?q={query}\n"
    "  method: GET\n"
    "  documentation: https://developers.cloudflare.com/ai-search/how-to/search-for-agents/\n"
    "---\n"
)
RATE = "$0.05 per 1M input tokens and $0 per 1M output tokens"
PROBE = {
    "model": "toolcall",
    "messages": [{"role": "user", "content": "Select the label blue."}],
    "tools": [{
        "type": "function", "function": {
            "name": "select_label", "description": "Select a label",
            "parameters": {
                "type": "object", "properties": {"label": {"type": "string", "enum": ["blue"]}},
                "required": ["label"],
            },
        },
    }],
    "tool_choice": "required",
}


def reviewed_price(document: str) -> ModelPrice | None:
    # The provider has no structured SKU tariff. Do not reuse an old rate
    # if a new qualifier, fee, or unit appears elsewhere on this page.
    body = document.strip().removeprefix(SEARCH_HEADER).strip()
    if hashlib.sha256(body.encode()).hexdigest() != REVIEWED_OVERVIEW or body.count(RATE) != 1:
        return None
    return ModelPrice(50_000, 0)


def row() -> dict:
    return {
        "id": MODEL, "upstream_id": "toolcall", "display_name": "ScaleDown Toolcall",
        "context_length": 1_000_000, "input_modalities": ["text"], "output_modalities": ["text"],
        "endpoints": ["chat/completions"], "supported_parameters": ["tools", "tool_choice"],
        "pricing_source_url": PRICING_URL,
        "documentation": {
            "description": "Select one function and return its arguments. Only input tokens are billed.",
            "input_format": "Text chat and 1 to 64 unique function tools. Use a non-streaming request.",
            "output_format": "One tool call, no prose. The caller executes the tool. Output token counts are reported but free.",
            "example_input": json.dumps({**PROBE, "model": MODEL}, indent=2),
            "example_output": json.dumps({"type": "function", "function": {
                "name": "select_label", "arguments": json.dumps({"label": "blue"}),
            }}),
        },
    }


def healthy(client: httpx.Client, key: str) -> bool:
    try:
        response = client.post(API_URL, headers={"x-api-key": key}, json=PROBE)
        if response.status_code != 200:
            return False
        data = response.json()
        choice, = data["choices"]
        message = choice["message"]
        call, = message["tool_calls"]
        usage = data["usage"]
        counts = [usage[name] for name in ("prompt_tokens", "completion_tokens", "total_tokens")]
        return (
            data["model"] == "toolcall" and choice["finish_reason"] == "tool_calls"
            and message["role"] == "assistant" and message["content"] is None
            and call["type"] == "function" and isinstance(call["id"], str) and bool(call["id"].strip())
            and call["function"]["name"] == "select_label"
            and isinstance(call["function"]["arguments"], str)
            and json.loads(call["function"]["arguments"]) == {"label": "blue"}
            and all(type(n) is int and 0 <= n <= 1 << 30 for n in counts)
            and counts[0] > 0 and counts[0] + counts[1] == counts[2]
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
        return False


def fetch() -> ProviderPricingResult:
    key = os.environ.get("SCALEDOWN_API_KEY")
    if not key:
        raise RuntimeError("scaledown/toolcall: missing managed canary credential")
    price = reviewed_price(fetch_html(PRICING_URL))
    result = ProviderPricingResult(
        slug=SLUG, prices={MODEL: price} if price else {}, source="api",
        fetched_url=PRICING_URL, include_in_price_index=INCLUDE_IN_PRICE_INDEX,
    )
    if price is None:
        result.price_holds[MODEL] = "price-unavailable"
    else:
        with httpx.Client(timeout=30, follow_redirects=False) as client:
            if not healthy(client, key):
                result.price_holds[MODEL] = "provider-canary-failed"
    return result


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    if result.source != "api" or result.slug != SLUG or result.fetched_url != PRICING_URL:
        raise ValueError("Toolcall manifest requires a fresh direct result")
    reason = result.price_holds.get(MODEL)
    data = {**row(), "routable": reason is None and MODEL in result.prices}
    if reason is not None:
        data["routable_reason"] = reason
    return write_discovered_chat_manifest(
        result, manifest_path=MANIFEST_PATH, discovered_rows={MODEL: data},
        source_url=API_URL, pricing_source_url=PRICING_URL,
        confirmed_disabled_ids=confirmed_manifest_quarantines(result, [], [data]),
    )


def confirmed_manifest_quarantines(result: ProviderPricingResult, before_rows: list, after_rows: list) -> frozenset[str]:
    # The prune guard may retain a single disabled row, never remove it or
    # accept a stale result as evidence of a failed canary.
    reason = result.price_holds.get(MODEL)
    if (result.source == "api" and result.slug == SLUG and result.fetched_url == PRICING_URL
            and reason in {"price-unavailable", "provider-canary-failed"} and len(after_rows) == 1):
        item = after_rows[0]
        if (isinstance(item, dict) and item.get("id") == MODEL and item.get("upstream_id") == "toolcall"
                and item.get("routable") is False and item.get("routable_reason") == reason):
            return frozenset({MODEL})
    return frozenset()
