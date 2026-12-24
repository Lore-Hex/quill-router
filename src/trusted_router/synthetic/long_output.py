"""Long writing benchmark. Never log completions or retry an inference."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any, Literal, Protocol

import httpx

from trusted_router.storage_models import ProviderBenchmarkSample, UsageType

SOURCE = "synthetic_long_output"
CAP = 15_000
MIN_OUTPUT = 7_000
MIN_STREAM_TOKENS = 2_048
MIN_STREAM_MS = 1_000
# One public ID per distinct operator + upstream deployment. Do not expand
# the paid set on discovery.
ARCHIVE_ROUTES = (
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
ADDITIONAL_ROUTES = (
    ("fireworks", "moonshotai/kimi-k3-fast"),
    ("fireworks", "z-ai/glm-5.3-fast"),
    ("maple", "benthecarman/deepseek-v4.1-flash-1214-uncensored"),
    ("maple", "benthecarman/inkling-2-small-uncensored"),
    ("maple", "deepseek/deepseek-v4.1-flash-1214"),
    # The unsuffixed Tinfoil Flash slug serves the same native model as 1017.
    ("tinfoil", "deepseek/deepseek-v4.1-flash-1017"),
    ("tinfoil", "deepseek/deepseek-v4.1-flash-1214"),
    ("tinfoil", "google/gemma-4-31b-it"),
    ("tinfoil", "meta-llama/llama-3.3-70b-instruct"),
    ("tinfoil", "moonshotai/kimi-k3.1-pro"),
    ("tinfoil", "openai/gpt-oss-120b"),
    ("tinfoil", "openai/gpt-oss-safeguard-120b"),
    ("tinfoil", "thinkingmachines/inkling-2-small"),
    ("tinfoil", "z-ai/glm-5.3"),
)
ROUTES = ARCHIVE_ROUTES + ADDITIONAL_ROUTES
PRIVACY_FLOORS = {"maple": "confidential", "tinfoil": "trusted"}

# Fireworks GLM Flash is thinking-only. Low works; none returns HTTP 400.
REASONING_OFF_ROUTE = ("fireworks", "moonshotai/kimi-k3.1-pro-ultrafast")
REASONING_LOW_ROUTE = ("fireworks", "z-ai/glm-5.3-flash-ultrafast")
EFFORTS: dict[tuple[str, str], Literal["none", "low"]] = {
    REASONING_OFF_ROUTE: "none", REASONING_LOW_ROUTE: "low",
}


def sustained_speed(sample: dict[str, Any], *, generation: bool = False) -> float | None:
    """Only receipt-verified streams with a meaningful text window compete."""
    if sample["outcome"] not in {"complete", "short", "capped"} and not (generation and sample["outcome"] == "no_text"):
        return None
    prefix = "generated" if generation else "stream"
    tokens, ms = sample.get(prefix + "_tokens"), sample.get(prefix + "_ms")
    first = sample.get("first_generated_ms" if generation else "first_ms")
    if type(tokens) is not int or type(ms) is not int or type(first) is not int:
        return None
    if tokens < MIN_STREAM_TOKENS or ms < MIN_STREAM_MS or first < 1:
        return None
    # The interval and first-text timestamp are rounded independently.
    if first + ms > sample["elapsed_ms"] + 1:
        return None
    return 1000 * tokens / ms


def _archive() -> list[dict[str, Any]]:
    data = Path(__file__).parents[1] / "data"
    samples = []
    for snapshot in ("ultrafast-2026-12-21.json", "ultrafast-2026-12-22.json", "ultrafast-2026-12-24.json"):
        samples.extend(json.loads((data / snapshot).read_text(encoding="utf-8")))
    return samples


def published_results(
    records: list[dict[str, Any]] | None = None, *, generation: bool = False,
) -> list[dict[str, Any]]:
    """One timing protocol per ranking. The archive has no generation clock."""
    from trusted_router.catalog import MODELS, PROVIDERS, is_publicly_listed
    from trusted_router.public_catalog_aliases import canonical_public_model_id

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for record in _archive() if records is None else records:
        route = record["provider"], record["model"]
        if route not in ROUTES or record["outcome"] == "pending":
            continue
        sample = dict(record)
        if sample["outcome"] == "complete":
            sample["speed"] = 1000 * sample["output"] / sample["elapsed_ms"]
        if (rate := sustained_speed(sample, generation=generation)) is not None:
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
            "reasoning_low": bool(qualified) and all(s.get("reasoning_effort") == "low" for s in qualified),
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
    from trusted_router.catalog import (
        MODEL_ENDPOINTS,
        MODELS,
        PRIVACY_TIER_CONFIDENTIAL,
        PRIVACY_TIER_TRUSTED,
        effective_endpoint,
        endpoint_meets_privacy_requirement,
        is_publicly_listed,
    )
    from trusted_router.money import token_cost_microdollars

    item = MODEL_ENDPOINTS.get(f"{model}@{provider}/prepaid")
    if (not item or not item.catalog_is_current() or item.usage_type != "Credits"
            or not is_publicly_listed(MODELS[model])):
        return None
    e = effective_endpoint(item)
    if floor := PRIVACY_FLOORS.get(provider):
        privacy = PRIVACY_TIER_TRUSTED if floor == "trusted" else PRIVACY_TIER_CONFIDENTIAL
        if not endpoint_meets_privacy_requirement(e, privacy):
            return None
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
    first_generated_ms: int | None = None
    generated_ms: int | None = None
    generated_tokens: int | None = None
    reasoning_chunks: int = 0


def _reasoning(delta: dict[str, Any]) -> str:
    # The same text can be mirrored under all three names on the wire.
    for key in ("reasoning_content", "reasoning", "thinking"):
        value = delta.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


async def measure(client: httpx.AsyncClient, *, provider: str, model: str, key: str,
                  edition: int, region: str, encoder: ReferenceEncoder,
                  effort: str | None = None) -> LongOutputSample:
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
        or (effort is not None and EFFORTS.get(route) != effort)
        or not projected_cost(provider, model)
    ):
        sample.error_type = "ineligible"
        return sample
    pin: dict[str, Any] = {"only": [provider], "usage": "credits", "allow_fallbacks": False}
    if floor := PRIVACY_FLOORS.get(provider):
        pin.update(min_privacy=floor, data_collection="deny")
    body = {
        "model": model, "messages": [{"role": "user", "content": writing_task(edition)}],
        "provider": pin,
        "stream": True, "stream_options": {"include_usage": True}, "max_tokens": CAP,
        "metadata": {"trustedrouter_synthetic": "true", "trustedrouter_probe": "long_output"},
    }
    if effort:
        body["reasoning_effort"] = effort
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
    first_generated = last_generated = 0.0
    generated: list[str] = []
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
                choices = event.get("choices") or []
                if len(choices) > 1 or (choices and choices[0].get("index", 0) != 0):
                    sample.error_type = "invalid_choice"
                    return sample
                for choice in choices:
                    delta = choice.get("delta") or {}
                    content = delta.get("content") or ""
                    thought = _reasoning(delta)
                    if thought:
                        sample.reasoning_chunks += 1
                    if thought or content:
                        now = time.perf_counter()
                        if first_generated:
                            last_generated = now
                            generated.extend((thought, content))
                        elif thought.strip() or content.strip():
                            first_generated = now
                            sample.first_generated_ms = max(1, round(1000 * (now - started)))
                    if content:
                        if first_text:
                            last_text = now
                            fragments.append(content)
                        elif content.strip():
                            first_text = now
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
    elif sample.input_tokens <= 0 or sample.output_tokens <= 0 or sample.total_cost_microdollars <= 0:
        sample.error_type = "missing_usage_or_content"
    elif sample.output_tokens > CAP or (reasoning is not None and (
        sample.reasoning_tokens is None or sample.reasoning_tokens > sample.output_tokens
    )):
        sample.error_type = "invalid_usage"
    else:
        # Count after timing, across chunk boundaries. Never retain text on the sample.
        if generated and (duration := round(1000 * (last_generated - first_generated))) > 0:
            sample.generated_tokens = len(encoder.encode_ordinary("".join(generated)))
            sample.generated_ms = duration
        if fragments and (duration := round(1000 * (last_text - first_text))) > 0:
            sample.stream_tokens = len(encoder.encode_ordinary("".join(fragments)))
            sample.stream_ms = duration
        if not sample.first_token_milliseconds:
            sample.error_type = "missing_usage_or_content"
        elif sample.finish_reason == "length":
            sample.error_type = "truncated"
        elif sample.output_tokens - (sample.reasoning_tokens or 0) < MIN_OUTPUT:
            sample.error_type = "short_output"
        else:
            sample.status = "success"
            sample.speed_tokens_per_second = round(1000 * sample.output_tokens / sample.elapsed_milliseconds, 3)
    return sample
