from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from trusted_router.provider_types import ProviderStreamState


def stream_openai_chunks(
    *,
    request_id: str,
    model_id: str,
    text: str,
    finish_reason: str,
) -> AsyncIterator[bytes]:
    async def iterator() -> AsyncIterator[bytes]:
        created = int(time.time())
        role = {
            "id": request_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_id,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
        }
        yield f"data: {json_dumps(role)}\n\n".encode()
        for token in chunk_text(text):
            chunk = {
                "id": request_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model_id,
                "choices": [{"index": 0, "delta": {"content": token}, "finish_reason": None}],
            }
            yield f"data: {json_dumps(chunk)}\n\n".encode()
        done = {
            "id": request_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        }
        yield f"data: {json_dumps(done)}\n\n".encode()
        yield b"data: [DONE]\n\n"

    return iterator()


def openai_stream_chunk(
    *,
    request_id: str,
    model_id: str,
    created: int,
    delta: dict[str, Any],
    finish_reason: str | None,
) -> bytes:
    return (
        "data: "
        + json_dumps(
            {
                "id": request_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model_id,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }
        )
        + "\n\n"
    ).encode()


def anthropic_sse(event: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json_dumps(payload)}\n\n".encode()


def chunk_text(text: str) -> list[str]:
    words = text.split(" ")
    if len(words) <= 1:
        return [text]
    return [word + (" " if i < len(words) - 1 else "") for i, word in enumerate(words)]


def json_dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def safe_error_message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.reason_phrase or "provider error"
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("type") or error.get("code")
            if message:
                return str(message)[:240]
        if "message" in data:
            return str(data["message"])[:240]
    return resp.reason_phrase or "provider error"


async def safe_stream_error_message(resp: httpx.Response) -> str:
    body = await resp.aread()
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return resp.reason_phrase or "provider error"
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("type") or error.get("code")
            if message:
                return str(message)[:240]
        if "message" in data:
            return str(data["message"])[:240]
    return resp.reason_phrase or "provider error"


def record_openai_stream_payload(state: ProviderStreamState, payload: dict[str, Any]) -> None:
    if payload.get("id"):
        state.request_id = str(payload["id"])
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0]
        if isinstance(choice, dict):
            delta = choice.get("delta")
            if isinstance(delta, dict):
                content = delta.get("content")
                if isinstance(content, str):
                    state.record_text(content)
                _record_openai_tool_call_deltas(state, delta.get("tool_calls"))
            finish_reason = choice.get("finish_reason")
            if finish_reason:
                state.finish_reason = str(finish_reason)
    usage = payload.get("usage")
    if isinstance(usage, dict):
        # OpenAI exposes cache hits via `prompt_tokens_details.cached_tokens`.
        # We also accept the legacy top-level `cached_tokens` field that
        # some compatible servers send.
        details = usage.get("prompt_tokens_details")
        cached_raw = (
            details.get("cached_tokens")
            if isinstance(details, dict) and details.get("cached_tokens") is not None
            else usage.get("cached_tokens")
        )
        completion_details = usage.get("completion_tokens_details")
        reasoning_raw = (
            completion_details.get("reasoning_tokens")
            if isinstance(completion_details, dict)
            and completion_details.get("reasoning_tokens") is not None
            else usage.get("reasoning_tokens")
        )
        has_usage = (
            usage.get("prompt_tokens") is not None
            or usage.get("completion_tokens") is not None
            or cached_raw is not None
            or reasoning_raw is not None
        )
        if has_usage:
            if usage.get("prompt_tokens") is not None:
                state.input_tokens = max(int(usage["prompt_tokens"]), 0)
                state.input_tokens_reported = True
            elif not state.input_tokens_reported:
                # Drop the prompt estimate when usage omits input tokens, matching gateway settle.
                state.input_tokens = 0
            if usage.get("completion_tokens") is not None:
                state.output_tokens = max(int(usage["completion_tokens"]), 0)
                state.output_tokens_reported = True
            if cached_raw is not None:
                state.cached_input_tokens = max(int(cached_raw), 0)
            if reasoning_raw is not None:
                state.reasoning_tokens = max(int(reasoning_raw), 0)
            state.usage_estimated = False


def _record_openai_tool_call_deltas(state: ProviderStreamState, value: Any) -> None:
    if not isinstance(value, list):
        return
    tool_calls = state.tool_calls
    if tool_calls is None:
        tool_calls = []
        state.tool_calls = tool_calls
    for fallback_index, item in enumerate(value):
        if not isinstance(item, dict):
            continue
        index = _tool_call_index(item.get("index"), fallback_index)
        while len(tool_calls) <= index:
            tool_calls.append({})
        _merge_openai_tool_call_delta(tool_calls[index], item)


def _tool_call_index(value: Any, fallback: int) -> int:
    try:
        index = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(index, 0)


def _merge_openai_tool_call_delta(target: dict[str, Any], delta: dict[Any, Any]) -> None:
    for key, value in delta.items():
        if key == "index" or value is None:
            continue
        if key == "function" and isinstance(value, dict):
            function_target = target.get("function")
            if not isinstance(function_target, dict):
                function_target = {}
                target["function"] = function_target
            _merge_openai_function_delta(function_target, value)
            continue
        target[str(key)] = value


def _merge_openai_function_delta(target: dict[Any, Any], delta: dict[Any, Any]) -> None:
    for key, value in delta.items():
        if value is None:
            continue
        normalized_key = str(key)
        if normalized_key in {"arguments", "name"} and isinstance(value, str):
            existing = target.get(normalized_key)
            if isinstance(existing, str):
                target[normalized_key] = existing + value
            else:
                target[normalized_key] = value
            continue
        target[normalized_key] = value


def anthropic_cache_creation_1h_tokens(usage: dict[str, Any]) -> int | None:
    """Read the 1-hour cache-write count from an Anthropic usage object."""
    cache_creation = usage.get("cache_creation")
    if (
        isinstance(cache_creation, dict)
        and cache_creation.get("ephemeral_1h_input_tokens") is not None
    ):
        return max(int(cache_creation["ephemeral_1h_input_tokens"]), 0)
    if usage.get("cache_creation_1h_input_tokens") is not None:
        return max(int(usage["cache_creation_1h_input_tokens"]), 0)
    return None


def _record_anthropic_usage(state: ProviderStreamState, usage: dict[str, Any]) -> None:
    cache_creation_1h = anthropic_cache_creation_1h_tokens(usage)
    has_usage = (
        usage.get("input_tokens") is not None
        or usage.get("output_tokens") is not None
        or usage.get("cache_read_input_tokens") is not None
        or usage.get("cache_creation_input_tokens") is not None
        or cache_creation_1h is not None
    )
    if not has_usage:
        return
    if usage.get("input_tokens") is not None:
        state.input_tokens = max(int(usage["input_tokens"]), 0)
        state.input_tokens_reported = True
    elif not state.input_tokens_reported:
        # Drop the prompt estimate when usage omits input tokens, matching gateway settle.
        state.input_tokens = 0
    if usage.get("output_tokens") is not None:
        state.output_tokens = max(int(usage["output_tokens"]), 0)
        state.output_tokens_reported = True
    if usage.get("cache_read_input_tokens") is not None:
        state.cached_input_tokens = max(int(usage["cache_read_input_tokens"]), 0)
    if usage.get("cache_creation_input_tokens") is not None:
        state.cache_creation_input_tokens = max(int(usage["cache_creation_input_tokens"]), 0)
    if cache_creation_1h is not None:
        # Defer clamping to to_result() so a 1-hour subset arriving before the aggregate is preserved.
        state.cache_creation_1h_input_tokens = cache_creation_1h
    state.usage_estimated = False


def record_anthropic_stream_payload(state: ProviderStreamState, payload: dict[str, Any]) -> str | None:
    payload_type = payload.get("type")
    if payload_type == "message_start":
        message = payload.get("message")
        if isinstance(message, dict):
            if message.get("id"):
                state.request_id = str(message["id"])
            usage = message.get("usage")
            if isinstance(usage, dict):
                _record_anthropic_usage(state, usage)
    elif payload_type == "content_block_delta":
        delta = payload.get("delta")
        if isinstance(delta, dict) and delta.get("type") == "text_delta":
            text = delta.get("text")
            if isinstance(text, str):
                state.record_text(text)
                return text
    elif payload_type == "message_delta":
        delta = payload.get("delta")
        if isinstance(delta, dict) and delta.get("stop_reason"):
            state.finish_reason = str(delta["stop_reason"])
        usage = payload.get("usage")
        if isinstance(usage, dict):
            _record_anthropic_usage(state, usage)
    elif payload_type == "error":
        error = payload.get("error")
        if isinstance(error, dict):
            state.finish_reason = str(error.get("type") or "error")
    return None


def record_gemini_stream_payload(state: ProviderStreamState, payload: dict[str, Any]) -> str | None:
    if payload.get("responseId"):
        state.request_id = str(payload["responseId"])
    text_parts: list[str] = []
    candidates = payload.get("candidates")
    if isinstance(candidates, list):
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            content = candidate.get("content")
            if isinstance(content, dict):
                parts = content.get("parts")
                if isinstance(parts, list):
                    for part in parts:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            text_parts.append(part["text"])
            finish_reason = candidate.get("finishReason")
            if finish_reason:
                state.finish_reason = gemini_finish_reason(str(finish_reason))
    usage = payload.get("usageMetadata")
    if isinstance(usage, dict):
        previous_reasoning_tokens = state.reasoning_tokens
        thoughts_tokens = (
            max(int(usage["thoughtsTokenCount"]), 0)
            if usage.get("thoughtsTokenCount") is not None
            else None
        )
        has_usage = (
            usage.get("promptTokenCount") is not None
            or usage.get("candidatesTokenCount") is not None
            or thoughts_tokens is not None
            or usage.get("cachedContentTokenCount") is not None
        )
        if has_usage:
            if usage.get("promptTokenCount") is not None:
                state.input_tokens = max(int(usage["promptTokenCount"]), 0)
                state.input_tokens_reported = True
            elif not state.input_tokens_reported:
                state.input_tokens = 0
            if thoughts_tokens is not None:
                state.reasoning_tokens = thoughts_tokens
            if usage.get("candidatesTokenCount") is not None:
                state.output_tokens = max(int(usage["candidatesTokenCount"]), 0) + (
                    thoughts_tokens if thoughts_tokens is not None else state.reasoning_tokens
                )
                state.output_tokens_reported = True
            elif thoughts_tokens is not None and (
                state.output_tokens_reported or state.output_tokens
            ):
                state.output_tokens = max(
                    state.output_tokens + thoughts_tokens - previous_reasoning_tokens, 0
                )
            # Gemini exposes cache hits via `cachedContentTokenCount`.
            if usage.get("cachedContentTokenCount") is not None:
                state.cached_input_tokens = max(int(usage["cachedContentTokenCount"]), 0)
            state.usage_estimated = False
    text = "".join(text_parts)
    if text:
        state.record_text(text)
        return text
    return None


def gemini_finish_reason(reason: str) -> str:
    normalized = reason.upper()
    if normalized in {"STOP", "FINISH_REASON_UNSPECIFIED"}:
        return "stop"
    if normalized == "MAX_TOKENS":
        return "length"
    if normalized in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}:
        return "content_filter"
    return "stop"
