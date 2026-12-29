"""Precompute small public analytics payloads from bounded ClickHouse data."""

# ruff: noqa: S608
# Client rollup cutoffs are rendered only from typed UTC datetimes; every
# table name and limit is a module constant.

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import statistics
import subprocess
import sys
from typing import Any

from trusted_router.apps import aggregate_apps
from trusted_router.catalog import MODELS, endpoints_for_model
from trusted_router.client_reliability import build_client_reliability
from trusted_router.encrypted_ai import aggregate_encrypted_ai
from trusted_router.provider_contracts import PEANUT_ID
from trusted_router.storage_models import (
    ProviderBenchmarkSample,
    SyntheticProbeSample,
    SyntheticRollup,
)
from trusted_router.synthetic.leaderboard import (
    PEANUT_CUTOVER,
    PUBLIC_THROUGHPUT_MIN_TOKENS,
    SuccessfulStarts,
    aggregate_leaderboard,
    current_leaderboard_samples,
)
from trusted_router.synthetic.video_leaderboard import aggregate_video_leaderboard

SAMPLE_LIMIT = 10_000
PER_PROVIDER_LIMIT = 500
STATUS_SAMPLES_PER_DIMENSION = 30
STATUS_LIVE_SAMPLE_LIMIT = 5_000
STATUS_HOUR_ROLLUP_LIMIT = 5_000
STATUS_MONTH_ROLLUP_LIMIT = 5_000
VIDEO_SAMPLE_LIMIT = 5_000
CLIENT_ROLLUP_LIMIT = 100_000
# Published rows and calibration rows are fetched by separate queries, each
# with its own CLIENT_ROLLUP_LIMIT, so neither scope can truncate the other.
CLIENT_ROLLUP_SCOPES = ("fleet", "fleet_all")
# The encrypted AI directory sums 30 days of generations; a quarter-hourly
# rebuild is plenty for a weekly ranking (the reader accepts an hour's age).
# Rebuilt when the published one is older than this, not on a clock minute:
# the one-minute timer drifts, so an exact-minute gate fires by luck.
ENCRYPTED_AI_REBUILD_SECONDS = 14 * 60
ENCRYPTED_AI_ROW_LIMIT = 20_000
ENCRYPTED_AI_MAX_EXECUTION_SECONDS = 60
MODEL_ROUTING_REBUILD_SECONDS = 6 * 3600

# Successful streamed Credits calls only: these are timings, not an error-rate
# estimate. Independent provider availability and live health remain in force.
MODEL_ROUTING_SQL = """
SELECT model, provider,
  multiIf(tokens_prompt <= 4096, 0, tokens_prompt <= 32768, 1,
          tokens_prompt <= 131072, 2, 3) AS input_bucket,
  count() AS ttft_samples,
  toUInt64(round(quantileExact(0.5)(first_token_milliseconds))) AS ttft_ms,
  countIf(tokens_completion >= 64 AND speed_tokens_per_second > 0
          AND speed_tokens_per_second <= 1000000) AS throughput_samples,
  if(throughput_samples >= 25,
     toNullable(toUInt64(round(1000 * quantileExactIf(0.5)(speed_tokens_per_second,
       tokens_completion >= 64 AND speed_tokens_per_second > 0
       AND speed_tokens_per_second <= 1000000)))), NULL) AS tps_milli
FROM activity_generations FINAL
WHERE created_at >= {start_at:DateTime64(3)} AND created_at < {end_at:DateTime64(3)}
  AND synthetic = 0 AND status = 'success' AND streamed = 1 AND usage_type = 'Credits'
  AND tokens_prompt > 0 AND first_token_milliseconds > 0
  AND first_token_milliseconds <= 3600000
GROUP BY model, provider, input_bucket
HAVING ttft_samples >= 25
ORDER BY model, provider, input_bucket
LIMIT 20001
SETTINGS max_execution_time=30, max_memory_usage=1073741824,
  read_overflow_mode='throw', group_by_overflow_mode='throw',
  timeout_overflow_mode='throw', result_overflow_mode='throw'
FORMAT JSONEachRow
"""


def _query(
    password: str,
    sql: str,
    *,
    input_bytes: bytes | None = None,
    params: dict[str, str] | None = None,
) -> str:
    env = os.environ.copy()
    env["CLICKHOUSE_PASSWORD"] = password
    command = [
        "/usr/bin/clickhouse-client",
        "--user",
        "tr",
        "--database",
        "tr",
        "--query",
        sql,
    ]
    for key, value in sorted((params or {}).items()):
        command.append(f"--param_{key}={value}")
    result = subprocess.run(  # noqa: S603 - fixed executable and fixed SQL.
        command,
        input=input_bytes,
        env=env,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace")[:1000]
        raise RuntimeError(f"ClickHouse public snapshot query failed: {detail}")
    return result.stdout.decode()


def _dataclass_rows(cls: type[Any], output: str) -> list[Any]:
    allowed = {field.name for field in dataclasses.fields(cls)}
    rows: list[Any] = []
    for line in output.splitlines():
        raw = json.loads(line)
        if not isinstance(raw, dict):
            continue
        payload = {key: value for key, value in raw.items() if key in allowed}
        for key in ("streamed", "connection_reused", "output_match"):
            if payload.get(key) is not None:
                payload[key] = bool(payload[key])
        if cls is SyntheticRollup and payload.get("target_region") == "":
            payload["target_region"] = None
        for key in ("created_at", "period_start", "updated_at", "last_checked_at"):
            if payload.get(key) is not None:
                value = str(payload[key]).replace(" ", "T")
                payload[key] = value if value.endswith("Z") else value + "Z"
        rows.append(cls(**payload))
    return rows


def _clickhouse_string_array(values: list[str]) -> str:
    return (
        "["
        + ",".join("'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'" for value in values)
        + "]"
    )


def _samples(password: str) -> list[ProviderBenchmarkSample]:
    output = _query(
        password,
        """
SELECT * EXCEPT (ingest_version, provider_rank)
FROM
(
  SELECT *, row_number() OVER (
    PARTITION BY provider ORDER BY created_at DESC, id DESC
  ) AS provider_rank
  FROM provider_benchmark_samples FINAL
  WHERE created_at >= now64(3) - INTERVAL 24 HOUR
)
WHERE provider_rank <= 500
ORDER BY created_at DESC, id DESC
LIMIT 10000
FORMAT JSONEachRow
""",
    )
    return _dataclass_rows(ProviderBenchmarkSample, output)


def _encrypted_ai_rows(password: str) -> list[dict[str, Any]]:
    """Tokens and requests per (app, referer domain, provider, model), summed
    over the last 1, 7 and 30 days. Names, domains and counts only."""
    output = _query(
        password,
        f"""
SELECT
  app,
  domain(coalesce(http_referer, '')) AS ref,
  provider,
  model,
  groupUniqArrayArray(8)(app_categories) AS categories,
  sumIf(tokens_prompt + tokens_completion, created_at >= now64(3) - INTERVAL 1 DAY) AS t1,
  countIf(created_at >= now64(3) - INTERVAL 1 DAY) AS r1,
  sumIf(tokens_prompt + tokens_completion, created_at >= now64(3) - INTERVAL 7 DAY) AS t7,
  countIf(created_at >= now64(3) - INTERVAL 7 DAY) AS r7,
  sum(tokens_prompt + tokens_completion) AS t30,
  count() AS r30
FROM activity_generations FINAL
WHERE created_at >= now64(3) - INTERVAL 30 DAY AND synthetic = 0
GROUP BY app, ref, provider, model
ORDER BY t30 DESC
LIMIT {ENCRYPTED_AI_ROW_LIMIT}
SETTINGS max_execution_time = {ENCRYPTED_AI_MAX_EXECUTION_SECONDS}
FORMAT JSONEachRow
""",
    )
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def _encrypted_ai_age_seconds(password: str, *, now: dt.datetime) -> float | None:
    """Seconds since the published encrypted_ai snapshot, None if none."""
    output = _query(
        password,
        """
SELECT toUnixTimestamp64Milli(max(generated_at)) AS ms
FROM public_analytics_snapshots
WHERE name = 'encrypted_ai'
FORMAT JSONEachRow
""",
    )
    line = next((line for line in output.splitlines() if line.strip()), "")
    ms = json.loads(line).get("ms") if line else None
    # max() over no rows is the epoch, not NULL.
    if not ms or int(ms) <= 0:
        return None
    return now.timestamp() - int(ms) / 1000


def _publish_encrypted_ai(password: str, *, now: dt.datetime, generated_at: str) -> None:
    """Build and insert the encrypted AI snapshot on its own.

    Runs after the core snapshots are inserted, and nothing it does can stop
    them: any failure leaves the last snapshot to the reader's freshness bound.
    """
    try:
        age = _encrypted_ai_age_seconds(password, now=now)
        if age is not None and 0 <= age < ENCRYPTED_AI_REBUILD_SECONDS:
            return
        payload = aggregate_encrypted_ai(_encrypted_ai_rows(password), generated_at=generated_at)
        _insert_snapshots(password, {"encrypted_ai": payload}, now=now, generated_at=generated_at)
    except Exception as exc:  # noqa: BLE001 - isolation is the point; see docstring.
        print(json.dumps({"event": "encrypted_ai_build_failed", "error": type(exc).__name__}), file=sys.stderr)


def _publish_model_routing(password: str, *, now: dt.datetime, generated_at: str) -> None:
    from trusted_router.model_ranking import validate_evidence

    try:
        output = _query(password, """
SELECT toUnixTimestamp64Milli(max(generated_at)) AS ms
FROM public_analytics_snapshots WHERE name = 'model_routing_evidence'
FORMAT JSONEachRow
""")
        stamps = [json.loads(line) for line in output.splitlines() if line.strip()]
        stamp = int(stamps[0].get("ms") or 0) if stamps else 0
        if stamp and 0 <= now.timestamp() - stamp / 1000 < MODEL_ROUTING_REBUILD_SECONDS:
            return
        output = _query(password, MODEL_ROUTING_SQL, params={
            "start_at": (now - dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "end_at": now.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        })
        rows = [json.loads(line) for line in output.splitlines() if line.strip()]
        if not rows:
            raise ValueError("empty model routing evidence")
        for row in rows:
            for field in ("input_bucket", "ttft_samples", "ttft_ms", "throughput_samples", "tps_milli"):
                if row[field] is not None:
                    row[field] = int(row[field])
        payload = {
            "version": 1, "window": "7d", "generated_at": generated_at,
            "source": "ClickHouse successful streamed prepaid generations; GCP",
            "routes": rows,
        }
        validate_evidence(payload)
        _insert_snapshots(password, {"model_routing_evidence": payload}, now=now, generated_at=generated_at)
    except Exception as exc:  # noqa: BLE001 - optional research must not interrupt health publication.
        print(json.dumps({"event": "model_routing_evidence_build_failed", "error": type(exc).__name__}), file=sys.stderr)


# One pass over disjoint age bands. Keep exact timing distributions and
# classify failures in Python, just as for individual samples. No provider
# or raw-row LIMIT may discard a quieter route before aggregation.
LEADERBOARD_SQL = """
WITH {end_at:DateTime64(3)} AS until,
     status = 'success' AND source != 'synthetic_throughput' AS ordinary
SELECT provider, model,
       multiIf(created_at >= until - INTERVAL 1 DAY, 1,
               created_at >= until - INTERVAL 7 DAY, 7, 30) AS band,
       max(created_at) AS newest, countIf(ordinary) AS successes,
       groupArrayIf(first_token_milliseconds, ordinary) AS ttft,
       groupArrayIf(ttfb_milliseconds, ordinary) AS ttfb,
       groupArrayIf(tuple(source, status, usage_type, first_token_milliseconds,
                          ttfb_milliseconds, elapsed_milliseconds, output_tokens,
                          speed_tokens_per_second, error_type, error_status,
                          error_message, created_at), NOT ordinary) AS details
FROM provider_benchmark_samples FINAL
WHERE created_at >= until - INTERVAL 30 DAY AND created_at < until
  AND NOT (provider IN ('hixtube', 'trustedrouter') AND model = {peanut:String}
           AND created_at < {cutover:DateTime64(3)})
GROUP BY provider, model, band
SETTINGS max_execution_time=15, max_memory_usage=1073741824, max_threads=2,
         max_result_rows=30000, max_result_bytes=67108864,
         result_overflow_mode='throw', group_by_overflow_mode='throw',
         read_overflow_mode='throw', timeout_overflow_mode='throw'
FORMAT JSONEachRow
"""

Observation = ProviderBenchmarkSample | SuccessfulStarts


def _leaderboard_bands(password: str, now: dt.datetime) -> dict[int, list[Observation]]:
    output = _query(password, LEADERBOARD_SQL, params={
        "end_at": now.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "peanut": PEANUT_ID,
        "cutover": PEANUT_CUTOVER.strftime("%Y-%m-%d %H:%M:%S"),
    })
    bands: dict[int, list[Observation]] = {1: [], 7: [], 30: []}
    for line in output.splitlines():
        row = json.loads(line)
        provider, model = row["provider"], row["model"]
        band = bands[row["band"]]
        if count := int(row["successes"]):
            band.append(SuccessfulStarts(
                provider, model, row["newest"].replace(" ", "T") + "Z",
                count, row["ttft"], row["ttfb"],
            ))
        for (source, status, usage, first, ttfb, elapsed, tokens, speed,
             error_type, error_status, message, created) in row["details"]:
            band.append(ProviderBenchmarkSample(
                id="", model=model, provider=provider, provider_name=provider,
                source=source, status=status, usage_type=usage, streamed=first is not None,
                first_token_milliseconds=first, ttfb_milliseconds=ttfb,
                elapsed_milliseconds=elapsed, output_tokens=tokens, speed_tokens_per_second=speed,
                error_type=error_type, error_status=error_status, error_message=message,
                created_at=created.replace(" ", "T") + "Z",
            ))
    return bands


def _video_samples(password: str) -> list[ProviderBenchmarkSample]:
    model_ids = sorted(model.id for model in MODELS.values() if model.supports_video)
    if not model_ids:
        return []
    output = _query(
        password,
        """
SELECT * EXCEPT ingest_version
FROM provider_benchmark_samples FINAL
WHERE created_at >= now64(3) - INTERVAL 30 DAY
  AND model IN {models:Array(String)}
ORDER BY created_at DESC, id DESC
LIMIT 5000
FORMAT JSONEachRow
""",
        params={"models": _clickhouse_string_array(model_ids)},
    )
    return _dataclass_rows(ProviderBenchmarkSample, output)


def _status_inputs(
    password: str,
) -> tuple[list[SyntheticProbeSample], list[SyntheticRollup]]:
    samples = _dataclass_rows(
        SyntheticProbeSample,
        _query(
            password,
            f"""
SELECT * EXCEPT (ingest_version, probe_rank)
FROM
(
  SELECT *, row_number() OVER (
    PARTITION BY monitor_region, target, probe_type, target_region
    ORDER BY created_at DESC, id DESC
  ) AS probe_rank
  FROM synthetic_probe_samples FINAL
  WHERE created_at >= now64(3) - INTERVAL 1 HOUR
)
WHERE probe_rank <= {STATUS_SAMPLES_PER_DIMENSION}
ORDER BY created_at DESC, id DESC
LIMIT {STATUS_LIVE_SAMPLE_LIMIT}
FORMAT JSONEachRow
""",
        ),
    )
    rollups = _dataclass_rows(
        SyntheticRollup,
        _query(
            password,
            f"""
SELECT * EXCEPT ingest_version
FROM synthetic_status_rollups FINAL
WHERE (period = 'hour' AND period_start >= toStartOfHour(now()) - INTERVAL 48 HOUR)
   OR (period = 'month' AND period_start >= toStartOfMonth(now()) - INTERVAL 23 MONTH)
ORDER BY period_start DESC, id DESC
LIMIT {STATUS_HOUR_ROLLUP_LIMIT + STATUS_MONTH_ROLLUP_LIMIT}
FORMAT JSONEachRow
""",
        ),
    )
    if len(rollups) >= STATUS_HOUR_ROLLUP_LIMIT + STATUS_MONTH_ROLLUP_LIMIT:
        raise RuntimeError("public status rollup limit reached; refusing partial history")
    return samples, rollups


def _client_reliability_rows(
    password: str,
    *,
    now: dt.datetime,
    scope: str = "fleet",
) -> list[dict[str, Any]]:
    if scope not in CLIENT_ROLLUP_SCOPES:
        raise ValueError(f"unsupported client rollup scope: {scope}")
    cutoff_48h = (now - dt.timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_7d = (now - dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_30d = (now - dt.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    output = _query(
        password,
        f"""
SELECT * EXCEPT computed_at
FROM client_availability_rollups FINAL
WHERE scope = '{scope}'
  AND (
    (period = '5m' AND period_start >= toDateTime('{cutoff_48h}', 'UTC'))
    OR (period = 'hour' AND period_start >= toDateTime('{cutoff_7d}', 'UTC'))
    OR (period = 'day' AND period_start >= toDateTime('{cutoff_30d}', 'UTC'))
  )
ORDER BY period_start DESC, period, id
LIMIT {CLIENT_ROLLUP_LIMIT}
FORMAT JSONEachRow
""",
    )
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def _client_reliability_signals(password: str, *, now: dt.datetime) -> dict[str, Any]:
    _ = now
    output = _query(
        password,
        """
SELECT
  maxIf(received_at, synthetic = 1)                                        AS canary_last_received_at,
  countIf(synthetic = 1 AND received_at >= now() - INTERVAL 24 HOUR)       AS canary_last_24h,
  max(received_at)                                                         AS newest_received_at
FROM client_minute_counters
WHERE received_at >= now() - INTERVAL 48 HOUR
FORMAT JSONEachRow
""",
    )
    for line in output.splitlines():
        if line.strip():
            row = json.loads(line)
            return row if isinstance(row, dict) else {}
    return {}


def _client_rows_by_window(
    rows: list[dict[str, Any]],
    *,
    now: dt.datetime,
) -> dict[str, list[dict[str, Any]]]:
    def parsed(row: dict[str, Any]) -> dt.datetime:
        value = dt.datetime.fromisoformat(
            str(row["period_start"]).replace(" ", "T").replace("Z", "+00:00")
        )
        return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)

    definitions = {
        "5m": ("5m", dt.timedelta(minutes=5)),
        "1h": ("5m", dt.timedelta(hours=1)),
        "24h": ("hour", dt.timedelta(hours=24)),
        "7d": ("hour", dt.timedelta(days=7)),
        "30d": ("day", dt.timedelta(days=30)),
        # Private alerting input: the three most recent buckets per host are
        # selected by the pure builder, even when delivery skipped a bucket.
        "watch_15m": ("5m", dt.timedelta(hours=48)),
    }
    return {
        name: [row for row in rows if row.get("period") == period and parsed(row) >= now - lookback]
        for name, (period, lookback) in definitions.items()
    }


def _board(samples: list[Observation], generated_at: str, window: str) -> dict[str, Any]:
    board = aggregate_leaderboard(
        samples, min_samples=1, model_rank_min_samples=10,
        provider_rank_min_samples=30, rank_min_ttft_samples=3,
        min_throughput_tokens=PUBLIC_THROUGHPUT_MIN_TOKENS,
    )
    board.update(
        min_throughput_tokens=PUBLIC_THROUGHPUT_MIN_TOKENS,
        generated_at=generated_at,
        sample_window_count=sum(s.ordinary_successes if isinstance(s, SuccessfulStarts) else 1 for s in samples),
        window=window,
        window_label={"24h": "24-hour window", "7d": "7-day window", "30d": "30-day window"}[window],
        rank_minimums={"model_availability_samples": 10, "provider_availability_samples": 30, "ttft_samples": 3},
    )
    if window != "7d":
        return board
    # Keep sustained calls out of uptime and the latency leaderboard. Their
    # own first-token observations can still fill gaps in the picker, without
    # a second probe or another ClickHouse query.
    starts: dict[tuple[str, str], list[int]] = {}
    for sample in samples:
        if isinstance(sample, SuccessfulStarts):
            continue
        first = sample.first_token_milliseconds
        if (
            sample.source == "synthetic_throughput" and sample.status == "success"
            and sample.usage_type == "Credits" and sample.output_tokens >= PUBLIC_THROUGHPUT_MIN_TOKENS
            and first and 0 < first <= (sample.elapsed_milliseconds or 0)
        ):
            starts.setdefault((sample.provider, sample.model), []).append(first)
    for row in board["models"]:
        times = starts.get((row["provider"], row["model"]), [])
        if len(times) >= 2:
            row["p50_probe_ttft_ms"] = statistics.median(times)
            row["probe_ttft_sample_count"] = len(times)
    return board


def build_snapshots(
    samples: list[ProviderBenchmarkSample],
    *,
    generated_at: str,
    video_samples: list[ProviderBenchmarkSample] | None = None,
    status_samples: list[SyntheticProbeSample] | None = None,
    status_rollups: list[SyntheticRollup] | None = None,
    evidence_samples: list[ProviderBenchmarkSample] | None = None,
    leaderboard_bands: dict[int, list[Observation]] | None = None,
    client_reliability_rows: list[dict[str, Any]] | None = None,
    client_reliability_signals: dict[str, Any] | None = None,
    client_reliability_all_traffic_rows: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    if leaderboard_bands is not None:
        day, week, month = (leaderboard_bands[n] for n in (1, 7, 30))
        boards = {
            "leaderboard": _board(day, generated_at, "24h"),
            "leaderboard_evidence": _board(day + week, generated_at, "7d"),
            "leaderboard_month": _board(day + week + month, generated_at, "30d"),
        }
    else:
        # A bounded fallback for today only; never publish it as a full window.
        today = _board(list(current_leaderboard_samples(samples)), generated_at, "24h")
        today.update(sample_limit=SAMPLE_LIMIT, window_label=f"rolling benchmark set of up to {SAMPLE_LIMIT:,} samples")
        boards = {"leaderboard": today}
        boards["leaderboard_evidence"] = _board(
            list(current_leaderboard_samples(evidence_samples or [])), generated_at, "7d"
        )
    apps = aggregate_apps(samples)
    apps["generated_at"] = generated_at
    video_rows = video_samples or []
    configured_video_routes = {
        (endpoint.provider, model.id)
        for model in MODELS.values()
        if model.supports_video
        for endpoint in endpoints_for_model(model.id)
    }
    video = aggregate_video_leaderboard(
        video_rows,
        configured_routes=configured_video_routes,
    )
    video.update(
        {
            "generated_at": generated_at,
            "sample_window_count": len(video_rows),
            "sample_limit": VIDEO_SAMPLE_LIMIT,
            "window_label": (f"rolling video benchmark set of up to {VIDEO_SAMPLE_LIMIT:,} jobs"),
        }
    )
    status_inputs = {
        "generated_at": generated_at,
        "samples": [dataclasses.asdict(sample) for sample in status_samples or []],
        "rollups": [dataclasses.asdict(rollup) for rollup in status_rollups or []],
    }
    snapshot_now = dt.datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    client_reliability = build_client_reliability(
        _client_rows_by_window(client_reliability_rows or [], now=snapshot_now),
        snapshot_now,
        signals=client_reliability_signals,
        all_traffic_rows_by_window=(
            _client_rows_by_window(client_reliability_all_traffic_rows, now=snapshot_now)
            if client_reliability_all_traffic_rows is not None
            else None
        ),
    )
    return {
        **boards,
        "apps": apps,
        "video_leaderboard": video,
        "status_inputs": status_inputs,
        "client_reliability": client_reliability,
    }


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def main() -> int:
    password = os.environ.get("CH_PASSWORD", "")
    if not password:
        raise SystemExit("CH_PASSWORD is required")
    now = _utcnow()
    generated_at = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    status_samples, status_rollups = _status_inputs(password)
    bands = None
    try:
        bands = _leaderboard_bands(password, now)
    except (RuntimeError, KeyError, TypeError, ValueError):
        # A bounded research view must not stop current health publication.
        # Leave its last snapshot untouched so the normal freshness check expires it.
        print(json.dumps({"event": "leaderboard_evidence_build_failed"}), file=sys.stderr)
    snapshots = build_snapshots(
        _samples(password),
        generated_at=generated_at,
        video_samples=_video_samples(password),
        status_samples=status_samples,
        status_rollups=status_rollups,
        leaderboard_bands=bands,
        client_reliability_rows=_client_reliability_rows(password, now=now),
        client_reliability_signals=_client_reliability_signals(password, now=now),
        client_reliability_all_traffic_rows=_client_reliability_rows(
            password, now=now, scope="fleet_all"
        ),
    )
    if bands is None:
        snapshots.pop("leaderboard_evidence")
    _insert_snapshots(password, snapshots, now=now, generated_at=generated_at)
    print(json.dumps({"snapshots": len(snapshots), "generated_at": generated_at}))
    _publish_encrypted_ai(password, now=now, generated_at=generated_at)
    _publish_model_routing(password, now=now, generated_at=generated_at)
    return 0


def _insert_snapshots(
    password: str, snapshots: dict[str, dict[str, Any]], *, now: dt.datetime, generated_at: str
) -> None:
    rows = [
        {
            "name": name,
            "generated_at": generated_at,
            "payload": json.dumps(payload, separators=(",", ":"), sort_keys=True),
            "ingest_version": now.isoformat(timespec="microseconds"),
        }
        for name, payload in snapshots.items()
    ]
    body = "\n".join(json.dumps(row, separators=(",", ":")) for row in rows).encode()
    _query(
        password,
        "INSERT INTO public_analytics_snapshots FORMAT JSONEachRow",
        input_bytes=body,
    )


if __name__ == "__main__":
    raise SystemExit(main())
