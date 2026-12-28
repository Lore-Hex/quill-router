from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any


@dataclass
class ProviderResult:
    text: str
    input_tokens: int
    output_tokens: int
    finish_reason: str
    provider_name: str
    request_id: str
    usage_estimated: bool = True
    elapsed_seconds: float = 0.001
    first_token_seconds: float | None = None
    # Number of input tokens upstream reported as cache hits. Inclusive
    # providers count these inside `input_tokens`; cache-exclusive providers
    # such as Anthropic report them beside `input_tokens` until normalized.
    cached_input_tokens: int = 0
    # Number of output tokens upstream reported as hidden reasoning/thinking.
    # This is a subset of `output_tokens` when the upstream reports total
    # completion tokens, and 0 when the upstream does not expose it.
    reasoning_tokens: int = 0
    tool_calls: list[dict[str, Any]] | None = None
    # Prompt-cache write tokens and the subset billed at the 1-hour lifetime.
    cache_creation_input_tokens: int = 0
    cache_creation_1h_input_tokens: int = 0

    def __post_init__(self) -> None:
        self.cache_creation_input_tokens = max(self.cache_creation_input_tokens, 0)
        self.cache_creation_1h_input_tokens = min(
            max(self.cache_creation_1h_input_tokens, 0),
            self.cache_creation_input_tokens,
        )


@dataclass
class ProviderStreamState:
    provider_name: str
    request_id: str
    input_tokens: int
    output_tokens: int = 0
    finish_reason: str = "stop"
    usage_estimated: bool = True
    elapsed_seconds: float = 0.001
    first_token_seconds: float | None = None
    started_at: float = 0.0
    text_parts: list[str] | None = None
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    tool_calls: list[dict[str, Any]] | None = None
    cache_creation_input_tokens: int = 0
    cache_creation_1h_input_tokens: int = 0
    input_tokens_reported: bool = False
    output_tokens_reported: bool = False

    def __post_init__(self) -> None:
        if self.text_parts is None:
            self.text_parts = []
        if self.started_at == 0.0:
            self.started_at = time.monotonic()
        self.cache_creation_input_tokens = max(self.cache_creation_input_tokens, 0)
        # Keep the reported 1-hour subset unclamped until to_result() builds the final usage.
        self.cache_creation_1h_input_tokens = max(self.cache_creation_1h_input_tokens, 0)

    def record_text(self, text: str) -> None:
        if text:
            if self.first_token_seconds is None:
                self.first_token_seconds = max(time.monotonic() - self.started_at, 0.001)
            assert self.text_parts is not None
            self.text_parts.append(text)

    def to_result(self) -> ProviderResult:
        assert self.text_parts is not None
        text = "".join(self.text_parts)
        if self.output_tokens_reported or self.output_tokens:
            output_tokens = max(self.output_tokens, 0)
        else:
            output_tokens = estimate_tokens_from_text(text)
            if self.reasoning_tokens:
                output_tokens += self.reasoning_tokens
        cache_creation_tokens = max(self.cache_creation_input_tokens, 0)
        cache_creation_1h_tokens = min(
            max(self.cache_creation_1h_input_tokens, 0),
            cache_creation_tokens,
        )
        return ProviderResult(
            text=text,
            input_tokens=self.input_tokens,
            output_tokens=output_tokens,
            finish_reason=self.finish_reason,
            provider_name=self.provider_name,
            request_id=self.request_id,
            usage_estimated=self.usage_estimated,
            elapsed_seconds=max(time.monotonic() - self.started_at, 0.001),
            first_token_seconds=self.first_token_seconds,
            cached_input_tokens=self.cached_input_tokens,
            reasoning_tokens=self.reasoning_tokens,
            tool_calls=self.tool_calls,
            cache_creation_input_tokens=cache_creation_tokens,
            cache_creation_1h_input_tokens=cache_creation_1h_tokens,
        )


class ProviderError(RuntimeError):
    def __init__(self, provider: str, status_code: int, message: str) -> None:
        super().__init__(f"{provider} http {status_code}: {message}")
        self.provider = provider
        self.status_code = status_code
        self.message = message


def estimate_tokens_from_messages(messages: list[dict[str, Any]]) -> int:
    chars = 0
    for message in messages:
        content = message.get("content", "")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            chars += len(str(content))
    return max(1, chars // 4)


def estimate_tokens_from_text(text: str) -> int:
    return max(1, len(text) // 4)


def mock_text(model_id: str) -> str:
    return f"TrustedRouter response from {model_id}."
