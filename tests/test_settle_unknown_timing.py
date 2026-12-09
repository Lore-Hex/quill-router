"""A settle that states no timing records none.

An async-v1 settle's body carries no elapsed time. Read as a millisecond, it
recorded a thousand times the request's output tokens as its speed.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from typing import Any

import pytest

from clickhouse.benchmark_rows import normalise
from clickhouse.ingest_operational_outbox import OperationalOutboxRow, normalise_operational_event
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


@pytest.mark.parametrize("body", [{}, {"elapsed_seconds": None}, {"elapsed_seconds": 0.0}])
def test_no_stated_time_is_unknown(body: dict[str, Any]) -> None:
    settled = generation(body)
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
    [activity] = normalise_operational_event(OperationalOutboxRow(
        shard=0, commit_ts=dt.datetime.now(dt.UTC), event_kind="activity",
        event_id=settled.id, payload=json.dumps(activity_payload(settled)),
    ))
    assert activity.row["elapsed_milliseconds"] is None
    assert activity.row["speed_tokens_per_second"] == 0.0


def test_a_stated_time_is_kept() -> None:
    settled = generation({"elapsed_seconds": 2.5})
    assert settled.elapsed_milliseconds == 2500
    assert settled.speed_tokens_per_second == 200.0

    sample = ProviderBenchmarkSample.from_generation(settled)
    assert sample.elapsed_milliseconds == 2500
    assert sample.speed_tokens_per_second == 200.0
