"""Content-free, bounded samples shared by the four-hour job and the public page."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import threading
import time
from collections import defaultdict
from typing import Any, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from trusted_router.synthetic import long_output as bench

TARGET = 20
WINDOW = dt.timedelta(days=30)
MAX_ATTEMPTS = 30
MAX_BUDGET = 50_000_000  # microdollars over WINDOW, including abandoned reservations
MAX_ROUND = 1_700_000
BRANCH = "ultrafast-measurements"
FILE = "long-output.json"
PUBLIC_URL = f"https://raw.githubusercontent.com/Lore-Hex/quill-router/{BRANCH}/{FILE}"
Route = tuple[str, str]


class Sample(BaseModel):
    """Allow only known route names, fixed enums, timestamps and numeric measurements."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    provider: str
    model: str
    run: int = Field(ge=10, le=100_000_000)
    started: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
    reserved: int = Field(gt=0, le=MAX_ROUND)
    outcome: Literal["pending", "complete", "short", "capped", "no_text", "timeout", "error"] = "pending"
    reasoning_effort: Literal["none", "low"] | None = None
    http_status: int | None = Field(default=None, ge=100, le=599)
    failure: Literal["receipt", "usage", "stream", "route", "http", "other"] | None = None
    input: int = Field(default=0, ge=0, le=100_000)
    output: int = Field(default=0, ge=0, le=bench.CAP)
    elapsed_ms: int = Field(default=0, ge=0, le=600_000)
    first_ms: int | None = Field(default=None, gt=0)
    stream_tokens: int | None = Field(default=None, gt=0, le=150_000)
    stream_ms: int | None = Field(default=None, gt=0)
    first_generated_ms: int | None = Field(default=None, gt=0)
    generated_tokens: int | None = Field(default=None, gt=0, le=150_000)
    generated_ms: int | None = Field(default=None, gt=0)
    reasoning_chunks: int = Field(default=0, ge=0, le=150_000)

    @property
    def route(self) -> Route:
        return self.provider, self.model

    @property
    def timestamp(self) -> dt.datetime:
        return dt.datetime.fromisoformat(self.started)

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.route not in bench.ROUTES or self.reasoning_effort != bench.EFFORTS.get(self.route):
            raise ValueError("unreviewed route or effort")
        if self.timestamp.tzinfo != dt.UTC:
            raise ValueError("invalid sample time")
        valid = self.outcome in ("complete", "short", "capped", "no_text")
        if self.failure and self.outcome != "error":
            raise ValueError("unexpected failure code")
        if valid and (not self.input or not self.output or not self.elapsed_ms or self.http_status is not None):
            raise ValueError("missing usage or unexpected status")
        for first, ms, tokens in (
            (self.first_ms, self.stream_ms, self.stream_tokens),
            (self.first_generated_ms, self.generated_ms, self.generated_tokens),
        ):
            if (ms is None) != (tokens is None) or (
                ms and (not first or not valid or first + ms > self.elapsed_ms + 1)
            ):
                raise ValueError("invalid stream timing")
        if self.outcome == "no_text" and self.first_ms:
            raise ValueError("unexpected answer")
        return self

    def qualifies(self) -> bool:
        return bench.sustained_speed(self.model_dump(), generation=True) is not None


def decode(raw: bytes, now: dt.datetime) -> list[Sample]:
    if len(raw) > 800_000:
        raise ValueError("oversize benchmark")
    samples = TypeAdapter(list[Sample]).validate_json(raw)
    if len(samples) > len(bench.ROUTES) * (MAX_ATTEMPTS + 1):
        raise ValueError("too many samples")
    if len({(s.route, s.run) for s in samples}) != len(samples):
        raise ValueError("duplicate attempt")
    if any(s.timestamp > now + dt.timedelta(minutes=5) for s in samples):
        raise ValueError("future measurement")
    return [s for s in samples if s.timestamp > now - WINDOW]


_refresh = threading.Lock()
_last_good: tuple[Sample, ...] = ()
_next_fetch = 0.0


def public_samples() -> list[dict[str, Any]]:
    """Read only the fixed data file off-loop, never on an inference request."""
    global _last_good, _next_fetch
    now = dt.datetime.now(dt.UTC)
    if time.monotonic() >= _next_fetch and _refresh.acquire(blocking=False):
        try:
            _next_fetch = time.monotonic() + 300
            data = bytearray()
            with httpx.stream("GET", PUBLIC_URL, timeout=2, follow_redirects=False) as response:
                response.raise_for_status()
                for chunk in response.iter_bytes():
                    if len(data) + len(chunk) > 800_000:
                        raise ValueError("oversize snapshot")
                    data.extend(chunk)
            _last_good = tuple(decode(bytes(data), now))
        except (httpx.HTTPError, ValueError):
            logging.getLogger(__name__).warning("Long-output snapshot unavailable; using prior measurements")
        finally:
            _refresh.release()
    return [s.model_dump(exclude_none=True) for s in _last_good if s.outcome != "pending" and s.timestamp > now - WINDOW]


def plan(history: list[Sample], now: dt.datetime, run: int, *, rotate: bool = False) -> list[Sample]:
    """Reserve the full quoted ceiling even on failure, timeout or job cancellation."""
    if any(s.run >= run for s in history):
        return []
    budget = min(MAX_ROUND, MAX_BUDGET - sum(s.reserved for s in history))
    by_route: dict[Route, list[Sample]] = defaultdict(list)
    for sample in history:
        by_route[sample.route].append(sample)
    selected = []
    # Prioritize gaps. Once covered, refresh one route per four-hour slot.
    refresh = bench.ROUTES[run % len(bench.ROUTES)] if rotate else None
    counts = {r: sum(s.qualifies() for s in by_route[r]) for r in bench.ROUTES}
    for route in sorted(bench.ROUTES, key=counts.__getitem__):
        prior = sorted(by_route[route], key=lambda s: s.started)
        if len(prior) >= MAX_ATTEMPTS:
            continue
        if route != refresh and counts[route] >= TARGET:
            continue
        if len(prior) >= 3 and not any(s.qualifies() for s in prior[-3:]):
            continue
        amount = bench.projected_cost(*route)
        if not amount or amount > budget:
            continue
        budget -= amount
        selected.append(Sample(
            provider=route[0], model=route[1], run=run, reserved=amount,
            started=now.strftime("%Y-%m-%dT%H:%M:%SZ"), reasoning_effort=bench.EFFORTS.get(route),
        ))
    return selected


def result(claim: Sample, sample: bench.LongOutputSample, start: dt.datetime) -> Sample:
    if (sample.provider, sample.model) != claim.route:
        raise ValueError("unexpected result")
    if sample.total_cost_microdollars > claim.reserved:
        raise ValueError("benchmark cost exceeded the checked quote")
    outcome = "complete" if sample.status == "success" else {
        "truncated": "capped", "short_output": "short", "TimeoutError": "timeout",
    }.get(sample.error_type or "", "error")
    if (sample.error_type == "missing_usage_or_content" and not sample.first_token_milliseconds
            and sample.input_tokens and sample.output_tokens and sample.total_cost_microdollars
            and sample.finish_reason in {"stop", "length"}):
        outcome = "no_text"
    values: dict[str, Any] = {
        **claim.model_dump(), "outcome": outcome, "started": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_ms": sample.elapsed_milliseconds or 0, "http_status": sample.error_status,
        "reasoning_chunks": sample.reasoning_chunks,
    }
    if outcome == "error":
        values["failure"] = {
            "missing_receipt": "receipt", "wrong_route": "receipt", "ineligible": "route",
            "invalid_usage": "usage", "missing_usage_or_content": "usage",
            "stream_error": "stream", "invalid_choice": "stream", "incomplete": "stream",
            "http_error": "http",
        }.get(sample.error_type or "", "other")
    if outcome not in {"error", "timeout"}:
        values.update(input=sample.input_tokens, output=sample.output_tokens, first_ms=sample.first_token_milliseconds,
                      first_generated_ms=sample.first_generated_ms, generated_ms=sample.generated_ms,
                      generated_tokens=sample.generated_tokens, stream_ms=sample.stream_ms,
                      stream_tokens=sample.stream_tokens)
    return Sample.model_validate(values)


async def collect(claims: list[Sample], key: str, encoder: bench.ReferenceEncoder) -> list[Sample]:
    if (not key or len({c.route for c in claims}) != len(claims)
            or sum(c.reserved for c in claims) > MAX_ROUND):
        raise ValueError("invalid reservations")
    for c in claims:
        if (c.outcome != "pending" or bench.projected_cost(*c.route) != c.reserved
                or len(encoder.encode_ordinary(bench.writing_task(c.run))) > 4500):
            raise ValueError("changed quote, prompt or claim")
    # Avoid concurrent probes to the same host, and limit pressure on the gateway.
    slots = asyncio.Semaphore(4)
    hosts: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
    async with httpx.AsyncClient(timeout=httpx.Timeout(205, connect=12), follow_redirects=False) as client:
        async def probe(c: Sample) -> Sample:
            async with hosts[c.provider], slots:
                start = dt.datetime.now(dt.UTC)
                sample = await bench.measure(
                    client, provider=c.provider, model=c.model, key=key, edition=c.run,
                    region="us", encoder=encoder, effort=c.reasoning_effort,
                )
                return result(c, sample, start)
        return list(await asyncio.gather(*(probe(c) for c in claims)))
