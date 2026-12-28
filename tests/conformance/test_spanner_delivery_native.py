"""SpannerGenerationSource.fetch on the native GoogleSQL emulator.

Holds the sharded tr_generation_by_end reader to the old
tr_generation_by_terminal_at statement on the same rows and order across equal
ends, a shard holding more rows than the limit, an empty shard, rows outside
the window, and a limit larger than all rows.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from google.cloud.spanner_v1 import KeySet, param_types

from clickhouse import verify_spanner_delivery
from clickhouse.verify_spanner_delivery import END_SHARDS, SpannerGenerationSource, _generation
from trusted_router.storage_gcp_generation_records import generation_record_body
from trusted_router.storage_models import Generation
from trusted_router.types import UsageType

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")

_OLD_INDEX_SQL = (
    "SELECT payload FROM "
    "tr_generation@{FORCE_INDEX=tr_generation_by_terminal_at} "
    "WHERE terminal_at >= @start AND terminal_at < @end "
    "ORDER BY terminal_at DESC, generation_id LIMIT @limit"
)
_LEGACY_LITERAL_SQL = (
    "SELECT payload FROM "
    "tr_generation@{FORCE_INDEX=tr_generation_by_terminal_at} "
    "WHERE terminal_at >= @start AND terminal_at < @end "
    "ORDER BY terminal_at DESC LIMIT @limit"
)


def _make_generation(generation_id: str, created_at: dt.datetime, cost: int) -> Generation:
    return Generation(
        id=generation_id,
        request_id=f"req-{generation_id}",
        workspace_id="ws-delivery-conformance",
        key_hash="kh-delivery-conformance",
        model="fixture-lab/model-v1",
        provider="fixture-provider",
        provider_name="Fixture Provider",
        app="conformance",
        tokens_prompt=100,
        tokens_completion=20,
        total_cost_microdollars=cost,
        usage_type=UsageType.CREDITS,
        speed_tokens_per_second=12.5,
        finish_reason="stop",
        status="success",
        streamed=False,
        usage_estimated=False,
        created_at=created_at.isoformat().replace("+00:00", "Z"),
    )


def _query_old(
    database: Any,
    sql: str,
    *,
    start: dt.datetime,
    end: dt.datetime,
    limit: int,
) -> list[Generation]:
    with database.snapshot() as snapshot:
        rows = snapshot.execute_sql(
            sql,
            params={"start": start, "end": end, "limit": limit},
            param_types={
                "start": param_types.TIMESTAMP,
                "end": param_types.TIMESTAMP,
                "limit": param_types.INT64,
            },
        )
        return [_generation(str(row[0])) for row in rows]


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_delivery_reader_matches_old_index_across_shards_ties_and_limits(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    unique: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _ = native_emulator_resources

    # Fixed historical window with no dependence on real time or other tests.
    # It begins and ends within a second, as the verifier's does.
    start = dt.datetime(2025, 1, 15, 10, 0, 0, 600007, tzinfo=dt.UTC)
    end = start + dt.timedelta(hours=1)
    us = dt.timedelta(microseconds=1)
    minute = dt.timedelta(minutes=1)

    # Ask the emulator itself for each candidate ID's end_shard so shard
    # placement is exact without reimplementing FarmHash in Python.
    # More are made until each shard has the ten that the busy one takes.
    by_shard: dict[int, list[str]] = {shard: [] for shard in range(END_SHARDS)}
    made = 0
    while any(len(ids) < 10 for ids in by_shard.values()):
        candidates = [f"gen-del-{unique}-{i:05d}" for i in range(made, made + 400)]
        made += len(candidates)
        with database.snapshot() as snapshot:
            for gen_id, shard in snapshot.execute_sql(
                "SELECT id, MOD(MOD(FARM_FINGERPRINT(id), @n) + @n, @n) FROM UNNEST(@ids) AS id",
                params={"ids": candidates, "n": END_SHARDS},
                param_types={
                    "ids": param_types.Array(param_types.STRING),
                    "n": param_types.INT64,
                },
            ):
                by_shard[int(shard)].append(str(gen_id))

    busy_shard = 0
    empty_shard = 1
    seeded: list[tuple[Generation, dt.datetime]] = []
    cost = 1

    def add(shard: int, terminal_at: dt.datetime) -> None:
        nonlocal cost
        gen_id = by_shard[shard].pop(0)
        gen = _make_generation(gen_id, terminal_at - dt.timedelta(seconds=5), cost)
        cost += 1
        seeded.append((gen, terminal_at))

    # Busy shard: 8 in-span rows (more than limits 1..7), including a 4-way
    # intra-shard tie at start+55m and a 3-way tie at start+50m (joining shards
    # 2..6), plus 2 out-of-span rows (one newer than end so it would steal
    # per-shard limit slots if the window predicate failed).
    add(busy_shard, start + 55 * minute)
    add(busy_shard, start + 55 * minute)
    add(busy_shard, start + 55 * minute)
    add(busy_shard, start + 55 * minute)
    add(busy_shard, start + 50 * minute)
    add(busy_shard, start + 50 * minute)
    add(busy_shard, start + 50 * minute)
    add(busy_shard, start + 10 * minute)
    add(busy_shard, start - us)
    add(busy_shard, end + 30 * dt.timedelta(seconds=1))

    # Empty shard (shard 1) gets no rows at all.

    # Cross-shard equal ends at start + 50m (joining busy_shard's 3 rows to make
    # an 8-way tie across 6 shards) and another tie group at start + 30m.
    for shard in (2, 3, 4, 5, 6):
        add(shard, start + 50 * minute)
    for shard in (7, 8, 9):
        add(shard, start + 30 * minute)

    # Distinct in-span rows across the remaining shards, including both exact
    # window boundaries: terminal_at == start (included) and end - 1us (newest).
    add(10, end - us)
    add(11, start + 45 * minute)
    add(12, start + 35 * minute)
    add(13, start + 25 * minute)
    add(14, start + 15 * minute)
    add(15, start)
    # Two ends an instant apart in two shards, whose IDs run against them.
    sooner, later = sorted((2, 3), key=lambda shard: by_shard[shard][0])
    add(sooner, start + 40 * minute)
    add(later, start + 40 * minute + us)

    # Rows outside the half-open [start, end) span across several shards.
    add(2, start - us)
    add(3, start - dt.timedelta(hours=1))
    add(4, end)
    add(5, end + us)
    add(6, end + dt.timedelta(hours=1))

    inserted_ids = [gen.id for gen, _ in seeded]

    def insert_rows(transaction: Any) -> None:
        # Omit end_shard on insert: Spanner computes it from generation_id.
        transaction.insert(
            "tr_generation",
            ("generation_id", "workspace_id", "key_hash", "created_at", "terminal_at", "payload"),
            [
                (
                    gen.id,
                    gen.workspace_id,
                    gen.key_hash,
                    dt.datetime.fromisoformat(gen.created_at.replace("Z", "+00:00")),
                    terminal_at,
                    generation_record_body(gen),
                )
                for gen, terminal_at in seeded
            ],
        )

    def delete_rows(transaction: Any) -> None:
        transaction.delete("tr_generation", KeySet(keys=[(gen_id,) for gen_id in inserted_ids]))

    database.run_in_transaction(insert_rows)
    try:
        # Verify the stored rows cover 15 shards, leave empty_shard empty, and
        # put 8 in-span rows in busy_shard.
        with database.snapshot(multi_use=True) as snapshot:
            active_shards = {
                int(shard)
                for (shard,) in snapshot.execute_sql(
                    "SELECT DISTINCT end_shard FROM tr_generation "
                    "WHERE generation_id IN UNNEST(@ids) AND terminal_at >= @start AND terminal_at < @end",
                    params={"ids": inserted_ids, "start": start, "end": end},
                    param_types={
                        "ids": param_types.Array(param_types.STRING),
                        "start": param_types.TIMESTAMP,
                        "end": param_types.TIMESTAMP,
                    },
                )
            }
            [(busy_count,)] = list(
                snapshot.execute_sql(
                    "SELECT COUNT(*) FROM tr_generation "
                    "WHERE generation_id IN UNNEST(@ids) AND end_shard = @shard "
                    "AND terminal_at >= @start AND terminal_at < @end",
                    params={"ids": inserted_ids, "shard": busy_shard, "start": start, "end": end},
                    param_types={
                        "ids": param_types.Array(param_types.STRING),
                        "shard": param_types.INT64,
                        "start": param_types.TIMESTAMP,
                        "end": param_types.TIMESTAMP,
                    },
                )
            )
        assert active_shards == set(range(END_SHARDS)) - {empty_shard}
        assert int(busy_count) == 8

        in_span = sorted(
            ((gen, terminal_at) for gen, terminal_at in seeded if start <= terminal_at < end),
            key=lambda item: (-(item[1] - start), item[0].id),
        )
        expected_all = [gen for gen, _ in in_span]
        assert len(expected_all) == 24

        # Made as the program makes it, with the emulator's database behind the client.
        with monkeypatch.context() as patched:
            patched.setattr(verify_spanner_delivery, "open_database", lambda *_: database)
            source = SpannerGenerationSource(project="a-project", instance="an-instance", database="a-database")

        # Limits cutting inside the intra-shard tie (3), across the cross-shard
        # tie (7), below busy_shard's 8 rows (1, 3, 7), above them (15), at the
        # exact count, and larger than all rows.
        for limit in (1, 3, 7, 15, len(expected_all), len(expected_all) + 50):
            got = source.fetch(start=start, end=end, limit=limit)
            old = _query_old(database, _OLD_INDEX_SQL, start=start, end=end, limit=limit)
            assert got == expected_all[:limit], f"limit={limit}"
            assert got == old, f"limit={limit}"

        # Distinct-timestamp sub-window: today's literal statement (without the
        # generation_id tie-breaker) also returns the exact same rows and order.
        distinct_start = start + 14 * minute
        distinct_end = start + 26 * minute
        got_distinct = source.fetch(start=distinct_start, end=distinct_end, limit=10)
        legacy_distinct = _query_old(
            database, _LEGACY_LITERAL_SQL, start=distinct_start, end=distinct_end, limit=10,
        )
        assert len(got_distinct) == 2
        assert got_distinct == legacy_distinct

        # Empty window returns no rows from either statement.
        empty_start = start - dt.timedelta(hours=5)
        empty_end = start - dt.timedelta(hours=4)
        assert source.fetch(start=empty_start, end=empty_end, limit=10) == []
        assert _query_old(database, _OLD_INDEX_SQL, start=empty_start, end=empty_end, limit=10) == []
    finally:
        database.run_in_transaction(delete_rows)
