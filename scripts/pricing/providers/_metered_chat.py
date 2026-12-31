"""Text-only, default-tier chat on providers quoting USD per token."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from scripts.pricing.base import PROVIDER_FETCH_TIMEOUT
from scripts.pricing.model_ids import (
    canonicalize_native_model_id,
    canonicalize_unqualified_model_id,
)
from scripts.pricing.openai_catalog import ProviderCanaryRateLimited
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec
from trusted_router import refreshed_data

Row = dict[str, Any]
_NATIVE = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/)?[A-Za-z0-9][A-Za-z0-9_.-]{0,159}")
_RATES = {"prompt", "completion", "input_cache_read"}


def public_id(slug: str, native: str) -> str | None:
    if not _NATIVE.fullmatch(native) or ".." in native:
        return None
    if slug == "liquid":
        return f"liquid/{native}" if re.fullmatch(r"lfm[0-9][a-z0-9.-]*", native) else None
    if slug == "particle":
        if native == "deepseek-ai/deepseek-v41-flash-1017":
            return "deepseek/deepseek-v4.1-flash-1017"
        return canonicalize_native_model_id(native)
    if slug == "primalabs":
        if not native.startswith("primalabs-ai/"):
            return None
        native = native.split("/")[1]
        if native.casefold() == "ergo":
            return "amazon/ergo"
        if native.startswith("Nemotron-"):
            return "nvidia/" + native.removesuffix("-NVFP4").casefold()
    if slug == "inference-net":
        if native == "ergo-1.0":
            return "amazon/ergo"
        # The bare SKU and moonshotai/kimi-k3-fast have different tariffs.
        if native == "kimi-k3-fast":
            return "inference-net/kimi-k3-fast"
    return (canonicalize_native_model_id(native) or canonicalize_unqualified_model_id(native)
            or f"{slug}/{native.casefold()}")


def _tokens(limit: Row) -> int:
    if limit.get("unit") != "token" or type(limit.get("value")) is not int:
        raise ValueError("particle: missing token limit")
    return int(limit["value"])


def particle_text(row: Row) -> Row | None:
    # Flex duplicates the default ID. Only the unqualified, ready offer is served.
    if row.get("service_tier") is not None or row.get("is_ready") is not True:
        return None
    inp, out = ([m for m in row[k] if m["type"] == "text"]
                for k in ("input_modalities", "output_modalities"))
    if not inp or not out or out[0].get("streaming") is not True:
        return None
    if len(inp) != 1 or len(out) != 1 or any(
        p.get("type") != "web_search" or p.get("unit") != "search" for p in row.get("pricing", [])
    ):
        raise ValueError("particle: ambiguous tariff")
    rates: Row = {}
    for side, allowed in ((inp[0], ("prompt", "cached_prompt")), (out[0], ("completion",))):
        for price in side["pricing"]:
            kind = price["type"]
            field = "input_cache_read" if kind == "cached_prompt" else kind
            if kind not in allowed or price["unit"] != "token" or field in rates:
                raise ValueError("particle: unexpected token charge")
            rates[field] = price["cost_usd"]
    return {"pricing": rates, "id": row["id"], "input_modalities": ["text"],
            "output_modalities": ["text"], "context_length": _tokens(inp[0]["supported_inputs"]["max_context_length"]),
            "max_output_tokens": _tokens(out[0]["max_length"])}


def eligible(slug: str, row: Row) -> bool:
    if slug == "particle":
        return row.get("is_ready") is True and row.get("service_tier") is None
    if slug == "liquid":
        return True
    if slug == "primalabs" and "/v1/chat/completions" not in row.get("supported_endpoints", []):
        return False
    if slug == "inference-net" and "chat" not in row.get("supported_endpoints", []):
        return False
    return "text" in (row.get("input_modalities") or []) and "text" in (row.get("output_modalities") or [])


def normalize(slug: str, rows: list[Row]) -> list[Row]:
    seen: set[str] = set()
    result: list[Row] = []
    for source in rows:
        if not eligible(slug, source):
            continue
        row = particle_text(source) if slug == "particle" else source
        if row is None:
            continue
        native = row["id"]
        model = public_id(slug, native)
        if not model:
            continue
        if model in seen:
            raise ValueError(f"{slug}: ambiguous model identity")
        seen.add(model)
        ctx, out = row.get("context_length"), row.get("max_output_tokens", row.get("max_output_length"))
        if ctx is None or out is None:
            continue  # Keep incomplete listings visible to the independent coverage check.
        if type(ctx) is not int or type(out) is not int or not 0 < out <= ctx:
            raise ValueError(f"{slug}: invalid context or output bound for {model}")
        try:
            prices = {k: Decimal(str(v)) for k, v in row["pricing"].items()}
            if (any(not v.is_finite() or v < 0 or (k not in _RATES and v != 0)
                    or v.scaleb(12) != v.scaleb(12).to_integral_value() for k, v in prices.items())
                    or prices["prompt"] <= 0 or prices["completion"] <= 0
                    or prices.get("input_cache_read", 0) > prices["prompt"]):
                raise ValueError
        except (KeyError, ValueError, InvalidOperation, AttributeError) as exc:
            raise ValueError(f"{slug}: incomplete or unsupported tariff for {model}") from exc
        result.append({
            "id": native, "name": row.get("name") or native,
            "pricing": {k: str(v) for k, v in prices.items() if k in _RATES},
            "context_length": ctx, "max_output_tokens": out,
            "input_modalities": ["text"], "output_modalities": ["text"],
            "supported_sampling_parameters": ["max_tokens"],
        })
    return result


def verified_stream(
    lines: list[str], model: str, *, exact_edition: bool = False, incremental: bool = False,
) -> bool:
    seen = stopped = metered = False
    previous: tuple[int, int] | None = None
    text = ""
    for line in lines:
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            return False
        data = line[5:].strip()
        if data == "[DONE]":
            return seen and stopped and metered and text.strip() == "PONG"
        event = json.loads(data)
        if not isinstance(event, dict) or "error" in event:
            return False
        if exact_edition and any(
            not isinstance(obj, dict) or obj.get("usage_estimated", False) is not False
            for obj in (event, event.get("ou") or {}, event.get("usage") or {})
        ):
            return False
        if exact_edition and event.get("model") != model:
            if not (stopped and "model" not in event and not event.get("choices") and event.get("usage")):
                return False
        if event.get("model"):
            if event["model"] != model:
                return False
            seen = True
        if event.get("usage"):
            usage = event["usage"]
            counts = [usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")]
            if not all(type(n) is int and n >= 0 for n in counts) or sum(counts[:2]) != counts[2]:
                return False
            if not counts[0] or (not counts[1] and not incremental):
                return False
            cache = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
            if type(cache) is not int or not 0 <= cache <= counts[0]:
                return False
            if incremental:
                # Lebrel reports cumulative usage starting at zero output.
                # Require a positive final meter at or after the stop event.
                if previous and (previous[0] != counts[0] or previous[1] > counts[1]):
                    return False
                previous = (counts[0], counts[1])
                metered = counts[1] > 0 and (stopped or any(
                    choice.get("finish_reason") == "stop" for choice in event.get("choices", [])
                ))
            else:
                metered = True
        for choice in event.get("choices", []):
            if choice.get("index", 0) != 0 or stopped:
                return False
            text += choice.get("delta", {}).get("content") or ""
            if choice.get("finish_reason") is not None:
                if choice["finish_reason"] != "stop":
                    return False
                stopped = True
    return False


def stream_check(base_url: str, key: str, native: str, limit: int, *, prompt: str) -> bool:
    try:
        response = httpx.post(
            base_url + "/chat/completions", headers={"Authorization": f"Bearer {key}"},
            json={"model": native, "messages": [{"role": "user", "content": prompt}],
                  "stream": True, "stream_options": {"include_usage": True}, "max_tokens": limit},
            timeout=PROVIDER_FETCH_TIMEOUT, follow_redirects=False,
        )
        if response.status_code == 429:
            raise ProviderCanaryRateLimited()
        return response.status_code == 200 and verified_stream(response.text.splitlines(), native)
    except (httpx.HTTPError, AttributeError, TypeError, ValueError):
        return False


def catalog(slug: str, url: str, key: str, *, pricing_url: str | None = None,
            enrich: Callable[[list[Row]], list[Row]] | None = None,
            catalog_url: str | None = None, prompt: str = "Reply with only PONG.") -> DirectOpenAIProvider:
    return DirectOpenAIProvider(DirectOpenAIProviderSpec(
        slug=slug, base_url=url, api_key_env=key, explicit_model_map={},
        catalog_url=catalog_url, pricing_source_url=pricing_url,
        model_id_resolver=lambda mid: public_id(slug, mid),
        normalize_rows=lambda rows: normalize(slug, enrich(rows) if enrich else rows),
        canary_max_tokens=256, canary_prompt=prompt, canary_expected_content="PONG",
        canary_require_usage=True, canary_require_message=True, canary_require_model_match=True,
        canary_batch_limit=8,
        stream_check=lambda url, token, mid, limit: stream_check(url, token, mid, limit, prompt=prompt),
    ), manifest_path=refreshed_data.PROVIDER_MODELS / f"{slug}.json")
