from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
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
from tests.conformance.spanner_emulator import sql_code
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


START = dt.datetime(2025, 1, 15, 10, 0, tzinfo=dt.UTC)
END = START + dt.timedelta(hours=1)


class _Database:
    """Answers the reader's one statement with SQLite, and counts the work.

    A read of tr_generation by an index sees that index's own columns and no others, in a table that is
    ordered as the index is. A read without one is by the whole rows, and each that it touches is written
    down. A join that Spanner is told to keep in its order stays in it here too.

    unasked: the order that a query gives none for is the other way round. ties: how the index has the rows
    of one shard that ended at one time. A right answer is the same with either of either.
    """

    def __init__(self, rows: list[tuple[str, int, dt.datetime]], *, unasked: bool = False, ties: str = "ASC") -> None:
        self.touched: list[str] = []
        self.steps = 0
        self.db = sqlite3.connect(":memory:")
        self.db.create_function("touch", 1, self._touch)
        self.db.execute(f"PRAGMA reverse_unordered_selects = {int(unasked)}")
        self.db.execute(
            "CREATE TABLE whole_rows (generation_id TEXT PRIMARY KEY, end_shard INT, terminal_at TEXT, payload TEXT)"
            " WITHOUT ROWID")
        self.db.execute("CREATE VIEW tr_generation AS SELECT * FROM whole_rows WHERE touch(generation_id)")
        self.db.execute(
            "CREATE TABLE tr_generation_by_end (end_shard INT, terminal_at TEXT, generation_id TEXT,"
            f" PRIMARY KEY (end_shard, terminal_at DESC, generation_id {ties})) WITHOUT ROWID")
        for name, shard, ended in rows:
            self.db.execute("INSERT INTO whole_rows VALUES (?, ?, ?, ?)", (name, shard, ended.isoformat(), generation_record_body(_generation(name))))
            self.db.execute("INSERT INTO tr_generation_by_end VALUES (?, ?, ?)", (shard, ended.isoformat(), name))
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def _touch(self, name: str) -> bool:
        self.touched.append(name)
        return True

    def _step(self) -> None:
        self.steps += 1

    @contextmanager
    def snapshot(self) -> Any:
        yield self

    @staticmethod
    def _in_sqlite(sql: str) -> str:
        sql = " ".join(sql_code(sql).split())  # A hint in a comment is none.
        read = re.compile(r"\btr_generation\s*@\s*\{([^}]*)\}", re.I)
        sql = read.sub(lambda hint: {"_BASE_TABLE": "tr_generation"}.get(name := _hints(hint[1])["FORCE_INDEX"], name), sql)
        # From the few names to their rows, one at a time. Else the optimizer may take the other way round.
        kept = {"JOIN_METHOD": "APPLY_JOIN", "FORCE_JOIN_ORDER": "TRUE"}
        for hint in re.findall(r"\bJOIN\b\s*(?:@\s*\{([^}]*)\})?", sql, re.I):
            assert _hints(hint) == kept, "a join whose way is left to the optimizer"
        sql = re.sub(r"\bJOIN\s*@\s*\{[^}]*\}", "CROSS JOIN", sql, flags=re.I)
        # A join promises no order, so the names come to it in one that the answer may not have.
        sql = re.sub(r"\bFROM (\w+) CROSS JOIN\b", r"FROM (SELECT * FROM \1 ORDER BY generation_id DESC LIMIT -1) AS \1 CROSS JOIN", sql, flags=re.I)
        # SQLite takes an arm with an order and a limit of its own only as a table of its own. The limit of
        # none around it keeps SQLite from carrying the limit that follows into an arm that has none.
        return re.sub(r"\(\s*SELECT\b((?:[^()]|\([^()]*\))*?)\)(?=\s*(?:UNION ALL|\)))", r"SELECT * FROM (SELECT * FROM (SELECT\1) LIMIT -1)", sql, flags=re.I)

    def execute_sql(self, sql: str, *, params: dict[str, Any], param_types: dict[str, Any]) -> list[tuple[str]]:
        self.sent.append((sql, params, param_types))
        values = {name: value.isoformat() if isinstance(value, dt.datetime) else value for name, value in params.items()}
        self.db.set_progress_handler(self._step, 1)
        try:
            return list(self.db.execute(self._in_sqlite(sql), values))
        finally:
            self.db.set_progress_handler(None, 1)


def _hints(text: str) -> dict[str, str]:
    """Neither a hint's name nor its value minds the letter case."""
    return dict(re.findall(r"(\w+)\s*=\s*(\w+)", text.upper()))


def _ended(*rows: tuple[str, int, float]) -> list[tuple[str, int, dt.datetime]]:
    """Rows by their name, their shard and the minutes after START at which they ended."""
    return [(name, shard, START + dt.timedelta(minutes=minutes)) for name, shard, minutes in rows]


# More rows in one shard than most limits, equal ends within a shard and across shards (there the later
# shard has the earlier name), a shard for each number, the first instant of the hour, and rows before it,
# at its end and after it.
ROWS = _ended(
    *((f"busy-{at}", 0, 55 if at < 4 else 50) for at in range(8)),
    *((f"other-{END_SHARDS - shard:02d}", shard, 50 if shard < 7 else 60 - shard * 3) for shard in range(1, END_SHARDS)),
    ("first", 5, 0), ("before", 3, -0.01), ("at-the-end", 0, 60), ("after", 9, 61),
)


@pytest.mark.parametrize("ties", ["ASC", "DESC"])
@pytest.mark.parametrize("unasked", [False, True])
@pytest.mark.parametrize("limit", [1, 3, 4, 5, 9, 14, 23, 24, 25, 1000])
def test_the_reader_takes_the_newest_of_the_hour_from_every_shard(limit: int, unasked: bool, ties: str) -> None:
    database = _Database(ROWS, unasked=unasked, ties=ties)
    source = SpannerGenerationSource.from_database(database)

    got = source.fetch(start=START, end=END, limit=limit)

    hour = sorted((row for row in ROWS if START <= row[2] < END), key=lambda row: (END - row[2], row[0]))
    assert len(hour) == 24
    assert [item.id for item in got] == [name for name, _, _ in hour][:limit]
    [(_, params, types)] = database.sent
    assert params == {"start": START, "end": END, "limit": limit}
    assert types == {"start": source._pt.TIMESTAMP, "end": source._pt.TIMESTAMP, "limit": source._pt.INT64}


def test_only_the_rows_that_it_returns_are_read_whole() -> None:
    for limit in (1, 5, 24, 1000):
        database = _Database(ROWS)
        got = SpannerGenerationSource.from_database(database).fetch(start=START, end=END, limit=limit)
        assert sorted(database.touched) == sorted(item.id for item in got)


@pytest.mark.parametrize(("limit", "where", "minutes"), [
    # Each shard has more than the limit, so none of them comes to its end.
    (5, "older ones of the hour", 20), (5, "before the hour", -20), (5, "after it", 80),
    # Each shard comes to the end of the hour.
    (1000, "before the hour", -20), (1000, "after it", 80),
])
def test_the_work_does_not_grow_with_the_rows_that_it_leaves_out(limit: int, where: str, minutes: int) -> None:
    steps = []
    for left_out in (1, 50):
        taken = [(f"new-{shard:02d}-{at}", shard, 50 - at) for shard in range(END_SHARDS) for at in range(6)]
        others = [(f"other-{shard:02d}-{at}", shard, minutes) for shard in range(END_SHARDS) for at in range(left_out)]
        database = _Database(_ended(*taken, *others))
        got = SpannerGenerationSource.from_database(database).fetch(start=START, end=END, limit=limit)
        assert len(got) == min(limit, len(taken)) and all(item.id.startswith("new-") for item in got)
        steps.append(database.steps)
    assert steps[0] == steps[1] > 0, where
