"""A settle that states no timing records none.

An async-v1 settle's body carries no elapsed time. Read as a millisecond, it
recorded a thousand times the request's output tokens as its speed.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
from typing import Any

import pytest

from clickhouse.benchmark_rows import normalise
from clickhouse.ingest_operational_outbox import OperationalOutboxRow, normalise_operational_event
from clickhouse.operational_fingerprint import canonical_fingerprint
from trusted_router.analytics_sink import _row_from_sample
from trusted_router.services.broadcast_adapters import _posthog_properties, _span_times_ns
from trusted_router.storage_models import (
    GatewayAuthorization,
    Generation,
    ProviderBenchmarkSample,
)
from trusted_router.storage_operational_analytics import activity_payload
from trusted_router.types import UsageType


def generation(body: dict[str, Any]) -> Generation:
    return Generation.from_settle_body(
        authorization=GatewayAuthorization(
            id="auth-timing", workspace_id="ws-timing", key_hash="key-timing",
            model_id="deepseek/deepseek-v4.1-flash", provider="deepinfra",
            usage_type=UsageType.CREDITS, estimated_microdollars=100,
        ),
        provider_name="DeepInfra", provider="deepinfra", body=body,
        input_tokens=20, output_tokens=500, actual_cost_microdollars=42,
    )


def posthog(settled: Generation) -> dict[str, Any]:
    return _posthog_properties(settled, settle_body={}, input_messages=None, output_choices=None)


@pytest.mark.parametrize("stated", [None, 0.0, "0", -1.0, math.nan, math.inf])
def test_no_stated_time_is_unknown(stated: Any) -> None:
    settled = generation({"elapsed_seconds": stated})
    assert settled == dataclasses.replace(generation({}), created_at=settled.created_at)
    assert settled.elapsed_milliseconds is None
    assert settled.speed_tokens_per_second == 0.0
    assert settled.to_openrouter_generation()["generation_time"] == 0

    sample = ProviderBenchmarkSample.from_generation(settled)
    assert sample.elapsed_milliseconds is None
    # Not 0: a median of speeds would count it.
    assert sample.speed_tokens_per_second is None

    benchmark = normalise(dataclasses.asdict(sample))
    assert benchmark is not None
    assert benchmark["elapsed_milliseconds"] is None
    assert benchmark["speed_tokens_per_second"] is None
    assert _row_from_sample(sample)["speed_tokens_per_second"] is None
    [activity] = normalise_operational_event(OperationalOutboxRow(
        shard=0, commit_ts=dt.datetime.now(dt.UTC), event_kind="activity",
        event_id=settled.id, payload=json.dumps(activity_payload(settled)),
    ))
    assert activity.row["elapsed_milliseconds"] is None
    assert activity.row["speed_tokens_per_second"] == 0.0
    # ClickHouse answers the 0.0 as 0; the delivery check must not call it a loss.
    assert canonical_fingerprint(activity.row, surface="activity") == canonical_fingerprint(
        {**activity.row, "speed_tokens_per_second": 0}, surface="activity")

    assert "$ai_latency" not in posthog(settled)
    start, end = _span_times_ns(settled)
    assert start == end > 0


def test_a_speed_without_a_time_is_kept() -> None:
    known = dataclasses.replace(generation({}), speed_tokens_per_second=40.0)
    assert ProviderBenchmarkSample.from_generation(known).speed_tokens_per_second == 40.0


def test_a_stated_time_is_kept() -> None:
    settled = generation({"elapsed_seconds": 2.5})
    assert settled.elapsed_milliseconds == 2500
    assert settled.speed_tokens_per_second == 200.0

    sample = ProviderBenchmarkSample.from_generation(settled)
    assert sample.elapsed_milliseconds == 2500
    assert sample.speed_tokens_per_second == 200.0

    assert posthog(settled)["$ai_latency"] == 2.5
    start, end = _span_times_ns(settled)
    assert end - start == 2_500_000_000
