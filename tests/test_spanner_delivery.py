from __future__ import annotations

import datetime as dt
import json
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from clickhouse.verify_spanner_delivery import (
    END_SHARDS,
    SpannerGenerationSource,
    verify_delivery,
)
from tests.conformance.spanner_ddl import DDL
from trusted_router.storage_gcp_generation_records import generation_record_body
from trusted_router.storage_gcp_operational_analytics_outbox import activity_payload
from trusted_router.storage_models import Generation
from trusted_router.types import UsageType


def _generation(generation_id: str = "gen-delivery-1") -> Generation:
    return Generation(
        id=generation_id,
        request_id="req-delivery-1",
        workspace_id="ws-private",
        key_hash="key-private",
        model="anthropic/claude-haiku-4.5",
        provider="anthropic",
        provider_name="Anthropic",
        app="Synthetic",
        tokens_prompt=10,
        tokens_completion=2,
        total_cost_microdollars=7,
        usage_type=UsageType.CREDITS,
        speed_tokens_per_second=8.0,
        finish_reason="stop",
        status="success",
        streamed=False,
        usage_estimated=False,
        created_at="2026-07-31T12:00:00.000Z",
    )


class FakeSource:
    def __init__(self, generations: list[Generation]) -> None:
        self.generations = generations
        self.calls: list[tuple[dt.datetime, dt.datetime, int]] = []

    def fetch(
        self,
        *,
        start: dt.datetime,
        end: dt.datetime,
        limit: int,
    ) -> list[Generation]:
        self.calls.append((start, end, limit))
        return self.generations[:limit]


class FakeClickHouse:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows
        self.requested_ids: list[str] = []

    def query(
        self,
        sql: str,
        *,
        input_bytes: bytes | None = None,
        external_ids: bool = False,
    ) -> str:
        assert "activity_generations" in sql
        assert external_ids is True
        assert input_bytes is not None
        self.requested_ids = input_bytes.decode().splitlines()
        return "\n".join(
            json.dumps(self.rows[generation_id])
            for generation_id in self.requested_ids
            if generation_id in self.rows
        )


def test_spanner_delivery_matches_content_free_generation_rows() -> None:
    generation = _generation()
    expected = activity_payload(generation)
    source = FakeSource([generation])
    clickhouse = FakeClickHouse({generation.id: expected})
    start = dt.datetime(2026, 7, 31, tzinfo=dt.UTC)
    end = start + dt.timedelta(days=1)

    result = verify_delivery(source, clickhouse, start=start, end=end, limit=100)

    assert result == {
        "sampled": 1,
        "found": 1,
        "missing": 0,
        "mismatched": 0,
        "duplicated": 0,
        "missing_ids": [],
        "mismatched_ids": [],
        "duplicated_ids": [],
        "mismatch_fields": {},
        "ok": True,
    }
    assert source.calls == [(start, end, 100)]
    assert clickhouse.requested_ids == [generation.id]


def test_spanner_delivery_normalizes_integral_float_json_values() -> None:
    generation = _generation()
    generation.speed_tokens_per_second = 1000.0
    actual = activity_payload(generation)
    actual["speed_tokens_per_second"] = 1000

    result = verify_delivery(
        FakeSource([generation]),
        FakeClickHouse({generation.id: actual}),
        start=dt.datetime(2026, 7, 31, tzinfo=dt.UTC),
        end=dt.datetime(2026, 8, 1, tzinfo=dt.UTC),
        limit=100,
    )

    assert result["ok"] is True
    assert result["mismatch_fields"] == {}


def test_spanner_delivery_matches_clickhouse_defaults_for_legacy_rows() -> None:
    generation = _generation()
    actual = activity_payload(generation)
    actual.update(
        {
            "gateway_request_id": "",
            "synthetic": 0,
            "client_source": "none",
            "client_sdk": "",
            "client_sdk_version": "",
            "client_lang": "",
            "client_runtime": "",
            "client_os": "",
            "client_arch": "",
            "client_prev_outcome": "",
            "client_prev_error_class": "",
            "client_prev_host": "",
        }
    )

    result = verify_delivery(
        FakeSource([generation]),
        FakeClickHouse({generation.id: actual}),
        start=dt.datetime(2026, 7, 31, tzinfo=dt.UTC),
        end=dt.datetime(2026, 8, 1, tzinfo=dt.UTC),
        limit=100,
    )

    assert result["ok"] is True
    assert result["mismatch_fields"] == {}


def test_spanner_delivery_normalizes_nullable_clickhouse_booleans() -> None:
    generation = _generation()
    generation.client_stream = False
    generation.client_failover_used = True
    actual = activity_payload(generation)
    actual["client_stream"] = 0
    actual["client_failover_used"] = 1

    result = verify_delivery(
        FakeSource([generation]),
        FakeClickHouse({generation.id: actual}),
        start=dt.datetime(2026, 7, 31, tzinfo=dt.UTC),
        end=dt.datetime(2026, 8, 1, tzinfo=dt.UTC),
        limit=100,
    )

    assert result["ok"] is True
    assert result["mismatch_fields"] == {}


def test_spanner_delivery_reports_missing_and_mismatched_rows() -> None:
    missing = _generation("gen-missing")
    mismatched = _generation("gen-mismatched")
    wrong = activity_payload(mismatched)
    wrong["total_cost_microdollars"] = 999

    result = verify_delivery(
        FakeSource([missing, mismatched]),
        FakeClickHouse({mismatched.id: wrong}),
        start=dt.datetime(2026, 7, 31, tzinfo=dt.UTC),
        end=dt.datetime(2026, 8, 1, tzinfo=dt.UTC),
        limit=100,
    )

    assert result["ok"] is False
    assert result["missing"] == 1
    assert result["mismatched"] == 1
    assert result["missing_ids"] == [missing.id]
    assert result["mismatched_ids"] == [mismatched.id]
    assert result["mismatch_fields"] == {"total_cost_microdollars": 1}


def test_spanner_delivery_allows_an_empty_quiet_window() -> None:
    result = verify_delivery(
        FakeSource([]),
        FakeClickHouse({}),
        start=dt.datetime(2026, 7, 31, tzinfo=dt.UTC),
        end=dt.datetime(2026, 8, 1, tzinfo=dt.UTC),
        limit=100,
    )

    assert result["sampled"] == 0
    assert result["ok"] is True


# G6 in docs/design/clickhouse-high-availability.md: the lookup reads every
# stored copy of each generation (through the by_generation_id projection), so a
# generation stored under two sort keys is reported instead of hidden behind
# whichever row FINAL returned last.


class MultiRowClickHouse:
    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.rows = rows
        self.sql: list[str] = []

    def query(
        self,
        sql: str,
        *,
        input_bytes: bytes | None = None,
        external_ids: bool = False,
    ) -> str:
        assert external_ids is True and input_bytes is not None
        self.sql.append(sql)
        lines = []
        for generation_id in input_bytes.decode().splitlines():
            lines.extend(json.dumps(row) for row in self.rows.get(generation_id, []))
        return "\n".join(lines)


def test_a_generation_stored_under_two_sort_keys_is_reported_as_duplicated() -> None:
    twice = _generation("gen-twice")
    once = _generation("gen-once")
    shifted = activity_payload(twice)
    shifted["created_at"] = "2026-07-30T08:00:00.000Z"
    clickhouse = MultiRowClickHouse(
        {
            twice.id: [activity_payload(twice), shifted],
            once.id: [activity_payload(once)],
        }
    )

    result = verify_delivery(
        FakeSource([twice, once]),
        clickhouse,
        start=dt.datetime(2026, 7, 31, tzinfo=dt.UTC),
        end=dt.datetime(2026, 8, 1, tzinfo=dt.UTC),
        limit=100,
    )

    assert result["ok"] is False
    assert result["duplicated_ids"] == ["gen-twice"]
    assert result["duplicated"] == 1
    # It is neither missing nor compared as a mismatch; the other row passes.
    assert result["missing"] == 0 and result["mismatched"] == 0
    assert result["found"] == 2


def test_the_lookup_finds_sort_keys_by_generation_then_reads_rows_by_key() -> None:
    generation = _generation()
    clickhouse = MultiRowClickHouse({generation.id: [activity_payload(generation)]})

    verify_delivery(
        FakeSource([generation]),
        clickhouse,
        start=dt.datetime(2026, 7, 31, tzinfo=dt.UTC),
        end=dt.datetime(2026, 8, 1, tzinfo=dt.UTC),
        limit=100,
    )

    [sql] = clickhouse.sql
    # The outer read is by the full sort key, so the primary index serves it;
    # the inner lookup is what the by_generation_id projection serves.
    assert "FROM activity_generations FINAL WHERE (tenant_id, created_at, generation_id) IN (" in sql
    assert "SELECT tenant_id, created_at, generation_id FROM activity_generations WHERE generation_id IN (SELECT id FROM wanted)" in sql


@pytest.mark.parametrize("variant", ["023_replicated", "024_single_node"])
def test_the_projection_migration_matches_the_lookup(variant: str) -> None:
    number, topology = variant.split("_", 1)
    migration = (
        Path(__file__).resolve().parents[1]
        / f"clickhouse/{number}_activity_generation_id_projection_{topology}.sql"
    ).read_text()
    assert "MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild'" in migration
    assert (
        "ADD PROJECTION IF NOT EXISTS by_generation_id\n"
        "    (SELECT generation_id, tenant_id, created_at ORDER BY generation_id)"
    ) in migration
    assert "MATERIALIZE PROJECTION by_generation_id" in migration
    # Each migration must target the database and topology its applier uses.
    statements = [line for line in migration.splitlines() if line.startswith("ALTER TABLE")]
    target = (
        "ALTER TABLE tr.activity_generations ON CLUSTER trustedrouter"
        if topology == "replicated"
        else "ALTER TABLE activity_generations"
    )
    assert statements and all(line == target for line in statements)


@pytest.mark.parametrize("variant", ["023_replicated", "024_single_node"])
def test_the_projection_migration_leaves_lightweight_deletes_refused(variant: str) -> None:
    # 'rebuild' let projection reads return a deleted row until the next merge,
    # and 'drop' left the touched part without its projection (26.7.1.1315).
    # Deletions on this table use ALTER TABLE ... DELETE instead.
    number, topology = variant.split("_", 1)
    migration = (
        Path(__file__).resolve().parents[1]
        / f"clickhouse/{number}_activity_generation_id_projection_{topology}.sql"
    ).read_text()
    sql = "\n".join(line for line in migration.splitlines() if not line.lstrip().startswith("--"))
    assert "lightweight_mutation_projection_mode" not in sql
    assert "ALTER TABLE ... DELETE" in migration


def test_the_readers_shards_are_those_of_the_column() -> None:
    pattern = (
        r"end_shard\s+INT64\s+AS\s*\(\s*"
        r"MOD\(\s*MOD\(\s*FARM_FINGERPRINT\(generation_id\),\s*(\d+)\s*\)\s*"
        r"\+\s*(\d+),\s*(\d+)\s*\)\s*\)"
    )
    root = Path(__file__).resolve().parents[1]

    (table_ddl,) = [stmt for stmt in DDL if stmt.startswith("CREATE TABLE tr_generation ")]
    ddl_match = re.search(pattern, table_ddl)
    assert ddl_match is not None
    assert {int(value) for value in ddl_match.groups()} == {END_SHARDS}

    fastpath_sql = (root / "fastpath/schema/fastpath.sql").read_text(encoding="utf-8")
    fastpath_match = re.search(pattern, fastpath_sql)
    assert fastpath_match is not None
    assert {int(value) for value in fastpath_match.groups()} == {END_SHARDS}

    migration_sh = (root / "scripts/deploy/migrate_generation_records.sh").read_text(encoding="utf-8")
    migration_matches = re.findall(pattern, migration_sh)
    assert len(migration_matches) == 2
    for groups in migration_matches:
        assert {int(value) for value in groups} == {END_SHARDS}


def test_spanner_generation_source_reads_each_shard_once_via_new_index() -> None:
    recorded: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    first = _generation("gen-a")
    second = _generation("gen-b")

    class _FakeSnapshot:
        def execute_sql(
            self,
            sql: str,
            *,
            params: dict[str, Any],
            param_types: dict[str, Any],
        ) -> list[tuple[str]]:
            recorded.append((sql, params, param_types))
            return [(generation_record_body(first),), (generation_record_body(second),)]

    class _FakeDatabase:
        @contextmanager
        def snapshot(self) -> Any:
            yield _FakeSnapshot()

    start = dt.datetime(2025, 1, 15, 10, 0, tzinfo=dt.UTC)
    end = dt.datetime(2025, 1, 15, 11, 0, tzinfo=dt.UTC)
    source = SpannerGenerationSource.from_database(_FakeDatabase())

    got = source.fetch(start=start, end=end, limit=25)

    assert [item.id for item in got] == ["gen-a", "gen-b"]
    assert len(recorded) == 1
    sql, params, types = recorded[0]
    assert params == {"start": start, "end": end, "limit": 25}
    assert types == {
        "start": source._pt.TIMESTAMP,
        "end": source._pt.TIMESTAMP,
        "limit": source._pt.INT64,
    }
    assert "tr_generation_by_terminal_at" not in sql

    # Parse the union arms inside WITH shards AS (...).
    shards_cte = re.search(r"WITH\s+shards\s+AS\s*\((.*)\),\s*recent\s+AS\s*\(", sql, re.S)
    assert shards_cte is not None
    arms = shards_cte.group(1).split(" UNION ALL ")
    assert len(arms) == END_SHARDS

    seen_shards: list[int] = []
    for arm in arms:
        assert "tr_generation@{FORCE_INDEX=tr_generation_by_end}" in arm
        assert "terminal_at >= @start AND terminal_at < @end" in arm
        assert "ORDER BY terminal_at DESC, generation_id LIMIT @limit" in arm
        match = re.search(r"\bend_shard\s*=\s*(\d+)\b", arm)
        assert match is not None, arm
        seen_shards.append(int(match.group(1)))
    assert len(seen_shards) == END_SHARDS
    assert sorted(seen_shards) == list(range(END_SHARDS))

    # Outer merge limits across all shards, then reads payloads by primary key.
    tail = sql[shards_cte.end():]
    assert "SELECT generation_id, terminal_at FROM shards ORDER BY terminal_at DESC, generation_id LIMIT @limit" in tail
    assert "SELECT g.payload FROM recent JOIN@{JOIN_METHOD=APPLY_JOIN, FORCE_JOIN_ORDER=TRUE} tr_generation AS g ON g.generation_id = recent.generation_id ORDER BY recent.terminal_at DESC, recent.generation_id" in tail
