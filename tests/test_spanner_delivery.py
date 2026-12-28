from __future__ import annotations

import datetime as dt
import inspect
import json
import re
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from google.cloud.spanner_v1 import KeyRange, KeySet
from google.cloud.spanner_v1.snapshot import Snapshot

from clickhouse.verify_spanner_delivery import (
    END_SHARDS,
    SpannerGenerationSource,
    verify_delivery,
)
from tests.conformance.spanner_ddl import DDL
from tests.test_migrate_generation_records import EXPECTED_TABLE_DDL, _words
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
    """Production's schema says how many there are. That fastpath.sql and the script that adds the
    column say the same is held where the statements are taken apart (tests/test_migrate_generation_records.py)."""
    [table] = [statement for statement in map(_words, DDL) if statement.startswith("CREATE TABLE tr_generation (")]
    assert table == EXPECTED_TABLE_DDL
    [shards] = re.findall(
        r"end_shard INT64 AS \( MOD \( MOD \( FARM_FINGERPRINT \( generation_id \) , (\d+) \) \+ (\d+) , (\d+) \) \)", table)
    assert {int(number) for number in shards} == {END_SHARDS}


# The verifier's hour begins and ends within a second.
START = dt.datetime(2025, 1, 15, 10, 0, 0, 600007, tzinfo=dt.UTC)
END = START + dt.timedelta(hours=1)


class _Database:
    """tr_generation and its index by the end, read as Spanner reads them: by keys and by ranges of keys.

    A read by the index sees that index's own columns and no others, in its order: the newest first, and
    rows that ended at one time by their ID. What each read gives is written down.
    """

    def __init__(self, rows: list[tuple[str, int, dt.datetime]]) -> None:
        self.whole = {name: {"generation_id": name, "end_shard": shard, "terminal_at": ended,
                             "payload": generation_record_body(_generation(name))} for name, shard, ended in rows}
        self.by_index: list[list[str]] = []
        self.by_key: list[list[str]] = []
        self.tables: set[str] = set()
        self.snapshots = 0

    @contextmanager
    def snapshot(self, *, multi_use: bool = False) -> Iterator[Any]:
        self.snapshots += 1
        assert self.snapshots == 1, "a row could change between two snapshots"
        yield _Snapshot(self, multi_use)


class _Snapshot:
    def __init__(self, database: _Database, multi_use: bool) -> None:
        self.database, self.reads_left = database, 1000 if multi_use else 1

    def read(self, table: str, columns: Any, keyset: KeySet, index: str = "", limit: int = 0, **how: Any) -> list[tuple[Any, ...]]:
        """`how` is what the client takes besides, which changes no row: a priority, a time limit."""
        self.reads_left -= 1
        assert self.reads_left >= 0, "a snapshot of one read was asked twice"
        assert set(how) <= set(inspect.signature(Snapshot.read).parameters) - {"partition"}
        self.database.tables.add(table)
        if table != "tr_generation":
            return []
        assert not keyset.all_
        rows, key, seen = {
            "": (self.database.whole.values(), ("generation_id",), self.database.by_key),
            "tr_generation_by_end": (
                [{name: row[name] for name in ("end_shard", "terminal_at", "generation_id")} for row in self.database.whole.values()],
                ("end_shard", "terminal_at", "generation_id"), self.database.by_index),
        }[index]
        found = [row for row in rows if any(_within(row, key, one) for one in keyset.ranges)
                 or [row[name] for name in key] in [list(one) for one in keyset.keys]]
        found.sort(key=lambda row: [_place(name, row[name]) for name in key])
        found = found[:limit or None]
        seen.append([row["generation_id"] for row in found])
        return [tuple(row[name] for name in columns) for row in found]


def delivery_source(monkeypatch: pytest.MonkeyPatch, database: Any) -> SpannerGenerationSource:
    """The reader as the program makes it, with this database behind the client."""
    class Client:
        def __init__(self, **_: Any) -> None: ...

        def instance(self, _: str) -> Client:
            return self

        def database(self, _: str, **__: Any) -> Any:
            return database

    with monkeypatch.context() as patched:
        patched.setattr("google.cloud.spanner.Client", Client)
        return SpannerGenerationSource(project="a-project", instance="an-instance", database="a-database")


def _place(name: str, value: Any) -> Any:
    """Where a value stands in its key: the index has a later end first."""
    return END - value if name == "terminal_at" else value


def _within(row: dict[str, Any], key: tuple[str, ...], one: KeyRange) -> bool:
    """A bound of fewer columns than the key is of all the rows that begin with it."""
    def beside(bound: Any) -> tuple[list[Any], list[Any]]:
        names = key[: len(bound)]
        return [_place(name, row[name]) for name in names], [_place(name, value) for name, value in zip(names, bound, strict=True)]

    first, last = beside(one.start_open or one.start_closed or []), beside(one.end_open or one.end_closed or [])
    return (first[0] > first[1] if one.start_open else first[0] >= first[1]) and (
        last[0] < last[1] if one.end_open else last[0] <= last[1])


def _ended(*rows: tuple[str, int, float]) -> list[tuple[str, int, dt.datetime]]:
    """Rows by their name, their shard and the minutes after START at which they ended."""
    return [(name, shard, START + dt.timedelta(minutes=minutes)) for name, shard, minutes in rows]


# A microsecond, in minutes.
INSTANT = 1 / 60_000_000
# More rows in one shard than most limits (it alone has the newest five), equal ends within a shard and across shards (there the later
# shard has the earlier name), a shard for each number, two ends an instant apart whose names run against
# them, the first and the last instant of the hour, and rows just before it, at its end and after it.
ROWS = _ended(
    *((f"busy-{at}", 0, 55 if at < 4 else 50) for at in range(8)),
    *((f"other-{END_SHARDS - shard:02d}", shard, 50 if shard < 7 else 60 - shard * 3) for shard in range(1, END_SHARDS)),
    ("a-sooner", 2, 53), ("b-later", 3, 53 + INSTANT), ("first", 5, 0), ("last", 0, 60 - INSTANT), ("before", 3, -INSTANT), ("at-the-end", 0, 60), ("after", 9, 61),
)


@pytest.mark.parametrize("limit", [1, 3, 4, 5, 6, 12, 17, 26, 27, 28, 1000])
def test_the_reader_takes_the_newest_of_the_hour_from_every_shard(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    got = delivery_source(monkeypatch, _Database(ROWS)).fetch(start=START, end=END, limit=limit)

    hour = sorted((row for row in ROWS if START <= row[2] < END), key=lambda row: (END - row[2], row[0]))
    assert len(hour) == 27
    assert [item.id for item in got] == [name for name, _, _ in hour][:limit]


def test_only_the_rows_that_it_returns_are_read_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    for limit in (1, 5, 9, 27, 1000):
        database = _Database(ROWS)
        got = delivery_source(monkeypatch, database).fetch(start=START, end=END, limit=limit)
        assert sorted(name for read in database.by_key for name in read) == sorted(item.id for item in got)


@pytest.mark.parametrize("limit", [1, 3, 5, 1000])
def test_a_shard_gives_no_more_than_the_limit_and_none_from_outside_the_hour(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    database = _Database(ROWS)
    delivery_source(monkeypatch, database).fetch(start=START, end=END, limit=limit)
    shard_of = {name: shard for name, shard, ended in ROWS if START <= ended < END}
    read = [name for names in database.by_index for name in names]
    assert set(read) <= set(shard_of)
    assert max(Counter(shard_of[name] for name in read).values()) <= limit


def test_an_hour_without_a_row_gives_none(monkeypatch: pytest.MonkeyPatch) -> None:
    database = _Database(_ended(("before", 3, -1), ("after", 9, 61)))
    assert delivery_source(monkeypatch, database).fetch(start=START, end=END, limit=10) == []
