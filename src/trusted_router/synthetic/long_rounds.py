"""Content-free measurements for the two-hour probe and public page."""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from collections import defaultdict
from statistics import median
from typing import Any, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from trusted_router.synthetic import fast_routes
from trusted_router.synthetic import long_output as bench

TARGET = 20
WINDOW = dt.timedelta(days=60)
SPEND_WINDOW = dt.timedelta(days=30)
MAX_ATTEMPTS = 30
MAX_BUDGET = 50_000_000  # microdollars over SPEND_WINDOW, including abandoned reservations
MAX_ROUND = fast_routes.MAX_CALL_COST  # USD 2 for the single permitted call, never a spending target.
BRANCH = "ultrafast-measurements"
FILE = "long-output.json"
PUBLIC_URL = f"https://raw.githubusercontent.com/Lore-Hex/quill-router/{BRANCH}/{FILE}"
Route = tuple[str, str]


class Sample(BaseModel):
    """Allow only known route names, fixed enums, timestamps and numeric measurements."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    provider: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    model: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}/[a-zA-Z0-9][a-zA-Z0-9._-]{0,159}$")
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
        # A historical route may have retired. Recheck live eligibility in collect.
        if (self.provider in fast_routes.EXCLUDED or self.reasoning_effort != bench.EFFORTS.get(self.route)
                or self.provider in bench.PRIVACY_FLOORS and self.route not in bench.ROUTES):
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
    if len(samples) > 1200:  # 720 scheduled slots plus the original measurements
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


def roster(history: list[Sample], pool: dict[Route, str], leaders: list[Route], run: int | None) -> list[Route]:
    """Keep the comparison set and one challenger slot; promote on long streams only."""
    trials: dict[Route, list[Sample]] = defaultdict(list)
    for sample in history:
        if sample.route not in bench.ROUTES and sample.route in pool:
            trials[sample.route].append(sample)
    ordered = fast_routes.nominees(pool, [*trials, *leaders])
    base = [r for r in ordered if r in bench.ROUTES]
    scores: dict[Route, float] = {}
    waiting = []
    for route in ordered:
        if route in bench.ROUTES:
            continue
        samples = trials[route]
        if len(samples) < fast_routes.TRIAL_SAMPLES:
            waiting.append(route)
            continue
        speeds = [rate for s in samples if (rate := bench.sustained_speed(s.model_dump(), generation=True))]
        if len(speeds) >= 2 and median(speeds) >= fast_routes.MIN_RATE:
            scores[route] = median(speeds)
    # At most one in six slots tests a challenger. Finish its three attempts
    # before picking another, even when the weekly evidence changes.
    winners = sorted(scores, key=lambda r: (-scores[r], r))
    active = (base + winners)[:fast_routes.ACTIVE_LIMIT - 1]
    if waiting and run is not None and run % 6 == 0:
        active.append(max(waiting, key=lambda r: len(trials[r])))
    return active


def plan(history: list[Sample], now: dt.datetime, run: int, *, routes: list[Route] | None = None) -> list[Sample]:
    """Reserve the full quoted ceiling even on failure, timeout or job cancellation."""
    if any(s.run >= run for s in history):
        return []
    spent = sum(s.reserved for s in history if s.timestamp > now - SPEND_WINDOW)
    budget = min(MAX_ROUND, MAX_BUDGET - spent)
    by_route: dict[Route, list[Sample]] = defaultdict(list)
    for sample in history:
        by_route[sample.route].append(sample)
    # Never let one underperforming endpoint monopolize the queue. Rotate
    # least recently tried first among routes still short of the target.
    def priority(route: Route) -> tuple[bool, bool, str]:
        rows = by_route[route]
        trial = route not in bench.ROUTES and len(rows) < fast_routes.TRIAL_SAMPLES
        return not trial, sum(s.qualifies() for s in rows) >= TARGET, max((s.started for s in rows), default="")

    for route in sorted(bench.ROUTES if routes is None else routes, key=priority):
        prior = sorted(by_route[route], key=lambda s: s.started)
        if len(prior) >= MAX_ATTEMPTS:
            continue
        if len(prior) >= 3 and not any(s.qualifies() for s in prior[-3:]):
            continue
        amount = bench.projected_cost(*route)
        if not amount or amount > budget:
            continue
        return [Sample(
            provider=route[0], model=route[1], run=run, reserved=amount,
            started=now.strftime("%Y-%m-%dT%H:%M:%SZ"), reasoning_effort=bench.EFFORTS.get(route),
        )]
    return []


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
    if not key or len(claims) != 1:
        raise ValueError("expected one reservation")
    c = claims[0]
    if (c.outcome != "pending" or c.route not in fast_routes.text_pool()
            or bench.projected_cost(*c.route) != c.reserved
            or len(encoder.encode_ordinary(bench.writing_task(c.run))) > 4500):
        raise ValueError("changed quote, prompt or claim")
    async with httpx.AsyncClient(timeout=httpx.Timeout(205, connect=12), follow_redirects=False) as client:
        start = dt.datetime.now(dt.UTC)
        sample = await bench.measure(
            client, provider=c.provider, model=c.model, key=key, edition=c.run,
            region="us", encoder=encoder, effort=c.reasoning_effort, discovered=c.route not in bench.ROUTES,
        )
        return [result(c, sample, start)]
