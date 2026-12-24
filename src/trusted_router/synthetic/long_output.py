"""Long writing benchmark. Never log completions or retry an inference."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any, Protocol

import httpx

from trusted_router.storage_models import ProviderBenchmarkSample, UsageType

SOURCE = "synthetic_long_output"
CAP = 15_000
MIN_OUTPUT = 7_000
MIN_STREAM_TOKENS = 2_048
MIN_STREAM_MS = 1_000
# One public ID per distinct operator + upstream deployment. Do not expand
# the paid set on discovery.
ROUTES = (
    ("baseten", "deepseek/deepseek-v4.1-flash-1017-fast"),
    ("cerebras", "cerebras/gpt-oss-120b"),
    ("cerebras", "cerebras/qwen-3.8-27b"),
    ("deepinfra", "google/gemma-4-31b-it-ultra"),
    ("deepinfra", "openai/gpt-oss-120b-ultra"),
    ("fireworks", "deepseek/deepseek-v4-1-flash-1017-ultrafast"),
    ("fireworks", "deepseek/deepseek-v4.1-flash-1214-ultrafast"),
    ("fireworks", "moonshotai/kimi-k3.1-pro-ultrafast"),
    ("fireworks", "z-ai/glm-5.3-flash-ultrafast"),
    ("lithosai", "deepseek/deepseek-v4.1-flash-1214-ultra"),
    ("lithosai", "deepseek/deepseek-v4.1-flash-1214-ultra-chat"),
    ("lithosai", "moonshotai/kimi-k3.1-pro-ultra"),
    ("lithosai", "z-ai/glm-5.3-flash"),
    ("lithosai", "z-ai/glm-5.3-flash-ultra"),
    ("lithosai", "z-ai/glm-5.3-flash-ultra-chat"),
    ("lithosai", "z-ai/glm-5.3-ultra-chat"),
    ("nebius", "deepseek/deepseek-v4.1-flash-1017-fast"),
    ("primalabs", "nvidia/nemotron-3.5-lightning"),
    ("wafer", "qwen/qwen3.8-27b"),
    ("wandb", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
)

# Only Kimi accepted this alternate configuration in the December 24 runs.
# It is a separate experiment, never a retry of a capped request.
REASONING_OFF_ROUTE = ("fireworks", "moonshotai/kimi-k3.1-pro-ultrafast")


def sustained_speed(sample: dict[str, Any]) -> float | None:
    """Only receipt-verified streams with a meaningful text window compete."""
    if sample["outcome"] not in {"complete", "short", "capped"}:
        return None
    tokens, ms, first = sample.get("stream_tokens"), sample.get("stream_ms"), sample.get("first_ms")
    if type(tokens) is not int or type(ms) is not int or type(first) is not int:
        return None
    if tokens < MIN_STREAM_TOKENS or ms < MIN_STREAM_MS or first < 1:
        return None
    # The interval and first-text timestamp are rounded independently.
    if first + ms > sample["elapsed_ms"] + 1:
        return None
    return 1000 * tokens / ms


def published_results() -> list[dict[str, Any]]:
    """A dated snapshot, independent of availability and short-probe samples."""
    from trusted_router.catalog import MODELS, PROVIDERS, is_publicly_listed
    from trusted_router.public_catalog_aliases import canonical_public_model_id

    data = Path(__file__).parents[1] / "data"
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for snapshot in ("ultrafast-2026-12-21.json", "ultrafast-2026-12-22.json", "ultrafast-2026-12-24.json"):
        for sample in json.loads((data / snapshot).read_text(encoding="utf-8")):
            route = sample["provider"], sample["model"]
            if route not in ROUTES:
                continue
            if sample["outcome"] == "complete":
                sample["speed"] = 1000 * sample["output"] / sample["elapsed_ms"]
            if (rate := sustained_speed(sample)) is not None:
                sample["stream_speed"] = rate
            grouped.setdefault(route, []).append(sample)
    rows = []
    for (slug, model), samples in grouped.items():
        speeds = [s["speed"] for s in samples if "speed" in s]
        qualified = [s for s in samples if "stream_speed" in s]
        streams = [s["stream_speed"] for s in qualified]
        canonical = canonical_public_model_id(model, MODELS)
        listed = canonical in MODELS and is_publicly_listed(MODELS[canonical])
        rows.append({
            "provider": slug, "name": PROVIDERS[slug].name if slug in PROVIDERS else slug,
            "model": model, "href": f"/models/{canonical}" if listed else None,
            "samples": samples, "count": len(speeds), "best": max(speeds, default=None),
            "median": median(speeds) if len(speeds) >= 2 else None,
            "stream_count": len(streams),
            "reasoning_off": bool(qualified) and all(s.get("reasoning_effort") == "none" for s in qualified),
            "stream_median": median(streams) if len(streams) >= 2 else None,
            "stream_min": min(streams, default=None), "stream_max": max(streams, default=None),
        })
    return sorted(rows, key=lambda r: (
        -(r["stream_median"] or 0), -r["stream_count"], r["model"], r["provider"],
    ))


def writing_task(edition: int) -> str:
    topics = (
        "shelving", "book repairs", "story time", "room bookings", "large print",
        "local history", "returns", "new arrivals", "digital loans", "the welcome desk",
    )
    situations = (
        "a busy morning", "a training shift", "an unexpected delay", "a school visit",
        "a quiet afternoon", "a handover", "a local festival", "a rainy evening",
        "a volunteer shortage", "the last hour before closing",
    )
    lines = [
        f"Library handbook edition {edition}. Write all 100 entries in order. For each write its "
        "number followed by one original paragraph of 75 English words, roughly 100 tokens. "
        "Target 10,000 output tokens in total. Do not abbreviate, skip entries or summarize. "
        "Use concrete examples, no tables, no introduction. Start directly with entry 1."
    ]
    for i in range(100):
        topic = topics[(i + edition) % 10]
        situation = situations[(i // 10 + edition) % 10]
        lines.append(
            f"{i+1}. Cover {topic} during {situation}. Describe a likely problem, give the volunteer "
            "two practical actions and end with a specific way to check the result. "
            "Include a short example of helpful wording."
        )
    return "\n".join(lines)


def projected_cost(provider: str, model: str) -> int | None:
    """Refuse changed eligibility, unsupported limits or unbounded tariffs."""
    from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, effective_endpoint
    from trusted_router.money import token_cost_microdollars

    item = MODEL_ENDPOINTS.get(f"{model}@{provider}/prepaid")
    if not item or not item.catalog_is_current() or item.usage_type != "Credits":
        return None
    e = effective_endpoint(item)
    if (e.max_completion_tokens or MODELS[model].max_completion_tokens or CAP) < CAP:
        return None
    if e.effective_context_length(MODELS[model]) < CAP + 6000 or "max_tokens" not in e.supported_parameters:
        return None
    rates = [e.prompt_price_microdollars_per_million_tokens, e.completion_price_microdollars_per_million_tokens]
    for tier in e.price_tiers:
        rates[0] = max(rates[0], tier.prompt_price_microdollars_per_million_tokens)
        rates[1] = max(rates[1], tier.completion_price_microdollars_per_million_tokens)
        if tier.max_prompt_tokens is None or tier.max_prompt_tokens >= 6000:
            break
    if min(rates) <= 0:
        return None
    return max(MODELS[model].minimum_charge_microdollars, e.request_price_microdollars
               + token_cost_microdollars(6000, rates[0]) + token_cost_microdollars(CAP, rates[1]))


class ReferenceEncoder(Protocol):
    name: str

    def encode_ordinary(self, text: str, /) -> list[int]: ...


@dataclass
class LongOutputSample(ProviderBenchmarkSample):
    stream_tokens: int | None = None
    stream_ms: int | None = None
    reasoning_tokens: int | None = None
    gateway_cap: bool = False


async def measure(client: httpx.AsyncClient, *, provider: str, model: str, key: str,
                  edition: int, region: str, encoder: ReferenceEncoder,
                  disable_reasoning: bool = False) -> LongOutputSample:
    """Supply tiktoken.get_encoding("o200k_base") from the offline benchmark runner."""
    if encoder.name != "o200k_base":
        raise ValueError("The long-output benchmark requires o200k_base")
    sample = LongOutputSample(
        id="long-" + uuid.uuid4().hex, model=model, provider=provider, provider_name=provider,
        status="error", usage_type=UsageType.CREDITS, streamed=True, source=SOURCE, region=region,
    )
    route = provider, model
    if (
        route not in ROUTES
        or (disable_reasoning and route != REASONING_OFF_ROUTE)
        or not projected_cost(provider, model)
    ):
        sample.error_type = "ineligible"
        return sample
    body = {
        "model": model, "messages": [{"role": "user", "content": writing_task(edition)}],
        "provider": {"only": [provider], "usage": "credits", "allow_fallbacks": False},
        "stream": True, "stream_options": {"include_usage": True}, "max_tokens": CAP,
        "metadata": {"trustedrouter_synthetic": "true", "trustedrouter_probe": "long_output"},
    }
    if disable_reasoning:
        body["reasoning_effort"] = "none"
    headers = {"Authorization": "Bearer " + key, "X-OpenRouter-Metadata": "enabled"}
    started = time.perf_counter()

    def elapsed() -> int:
        return max(1, round((time.perf_counter() - started) * 1000))

    expected = {
        "selected_model": model, "selected_provider": provider,
        "selected_endpoint": f"{model}@{provider}/prepaid",
        "upstream_attempt_count": 1, "fallback_attempt_count": 0,
    }
    receipt: dict[str, object] = {}
    done = False
    reasoning = None
    first_text = last_text = 0.0
    fragments: list[str] = []
    gateway_stop = False
    try:
        async with asyncio.timeout(210), client.stream(
            "POST", "https://api.trustedrouter.com/v1/chat/completions",
            json=body, headers=headers, follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                sample.error_status = response.status_code
                sample.error_type = "http_error"
                return sample
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if raw == "[DONE]":
                    done = True
                    break
                event = json.loads(raw)
                if "error" in event:
                    sample.error_type = "stream_error"
                    return sample
                if event.get("tr_finish_reason") == "cap_reached":
                    sample.gateway_cap = True
                elif event.get("tr_finish_reason"):
                    gateway_stop = True
                for choice in event.get("choices") or []:
                    content = (choice.get("delta") or {}).get("content")
                    if isinstance(content, str) and content:
                        if first_text:
                            last_text = time.perf_counter()
                            fragments.append(content)
                        elif content.strip():
                            first_text = time.perf_counter()
                            sample.first_token_milliseconds = max(1, round(1000 * (first_text - started)))
                    reason = choice.get("finish_reason")
                    if reason:
                        sample.finish_reason = reason if reason in {"stop", "length"} else "other"
                usage = event.get("usage") or {}
                metadata = usage.get("provider_usage") or {}
                if any(metadata[k] != v for k, v in expected.items() if k in metadata):
                    sample.error_type = "wrong_route"
                    return sample
                receipt.update(metadata)
                if type(usage.get("prompt_tokens")) is int:
                    sample.input_tokens = usage["prompt_tokens"]
                if type(usage.get("completion_tokens")) is int:
                    sample.output_tokens = usage["completion_tokens"]
                if type(usage.get("cost_microdollars")) is int:
                    sample.total_cost_microdollars = usage["cost_microdollars"]
                reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", reasoning)
    except (ValueError, TypeError, AttributeError, TimeoutError, httpx.HTTPError) as exc:
        sample.error_type = type(exc).__name__
        return sample
    finally:
        sample.elapsed_milliseconds = elapsed()
    if type(reasoning) is int and reasoning >= 0:
        sample.reasoning_tokens = reasoning
    if not done or gateway_stop or sample.finish_reason not in ("length", "stop"):
        sample.error_type = "incomplete"
    elif sample.gateway_cap and sample.finish_reason != "length":
        sample.error_type = "incomplete"
    elif not expected.items() <= receipt.items():
        sample.error_type = "missing_receipt"
    elif not sample.first_token_milliseconds or sample.input_tokens <= 0 or sample.output_tokens <= 0:
        sample.error_type = "missing_usage_or_content"
    elif sample.output_tokens > CAP or (reasoning is not None and (
        sample.reasoning_tokens is None or sample.reasoning_tokens > sample.output_tokens
    )):
        sample.error_type = "invalid_usage"
    else:
        # Count after timing, across chunk boundaries. Never retain text on the sample.
        if fragments and (duration := round(1000 * (last_text - first_text))) > 0:
            sample.stream_tokens = len(encoder.encode_ordinary("".join(fragments)))
            sample.stream_ms = duration
        if sample.finish_reason == "length":
            sample.error_type = "truncated"
        elif sample.output_tokens - (sample.reasoning_tokens or 0) < MIN_OUTPUT:
            sample.error_type = "short_output"
        else:
            sample.status = "success"
            sample.speed_tokens_per_second = round(1000 * sample.output_tokens / sample.elapsed_milliseconds, 3)
    return sample
