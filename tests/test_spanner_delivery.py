from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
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
from tests.test_clickhouse_worker_role import BASH, FAKE_GCLOUD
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


START = dt.datetime(2025, 1, 15, 10, 0, tzinfo=dt.UTC)
END = START + dt.timedelta(hours=1)


class _Database:
    """Answers the reader's one statement with SQLite.

    A read of tr_generation by an index sees that index's own columns and no others, in a table that is
    ordered as the index is. A read without one sees the whole row, by its key.
    """

    def __init__(self, rows: list[tuple[str, int, dt.datetime]]) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE tr_generation (generation_id TEXT PRIMARY KEY, end_shard INT, terminal_at TEXT, payload TEXT) WITHOUT ROWID")
        self.db.execute(
            "CREATE TABLE tr_generation_by_end (end_shard INT, terminal_at TEXT, generation_id TEXT,"
            " PRIMARY KEY (end_shard, terminal_at DESC, generation_id)) WITHOUT ROWID")
        for name, shard, ended in rows:
            self.db.execute("INSERT INTO tr_generation VALUES (?, ?, ?, ?)", (name, shard, ended.isoformat(), generation_record_body(_generation(name))))
            self.db.execute("INSERT INTO tr_generation_by_end VALUES (?, ?, ?)", (shard, ended.isoformat(), name))
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    @contextmanager
    def snapshot(self) -> Any:
        yield self

    def _in_sqlite(self, sql: str) -> str:
        sql = " ".join(sql.split())
        read = re.compile(r"\btr_generation\s*@\s*\{([^}]*)\}", re.I)
        sql = read.sub(lambda hint: _hints(hint[1])["FORCE_INDEX"], sql)
        sql = re.sub(r"@\s*\{[^}]*\}", " ", sql)
        # SQLite takes an arm with an order and a limit of its own only as a table of its own.
        return re.sub(r"\(\s*SELECT\b((?:[^()]|\([^()]*\))*?)\)(?=\s*(?:UNION ALL|\)))", r"SELECT * FROM (SELECT\1)", sql, flags=re.I)

    def execute_sql(self, sql: str, *, params: dict[str, Any], param_types: dict[str, Any]) -> list[tuple[str]]:
        self.sent.append((sql, params, param_types))
        return list(self.db.execute(self._in_sqlite(sql), self._values(params)))

    @staticmethod
    def _values(params: dict[str, Any]) -> dict[str, Any]:
        return {name: value.isoformat() if isinstance(value, dt.datetime) else value for name, value in params.items()}

    def plan(self) -> list[str]:
        [(sql, params, _)] = self.sent
        return [row[3] for row in self.db.execute("EXPLAIN QUERY PLAN " + self._in_sqlite(sql), self._values(params))]


def _hints(text: str) -> dict[str, str]:
    return dict(re.fullmatch(r"\s*(\w+)\s*=\s*(\w+)\s*", part).groups() for part in text.split(","))  # type: ignore[union-attr]


def _ended(*rows: tuple[str, int, float]) -> list[tuple[str, int, dt.datetime]]:
    """Rows by their name, their shard and the minutes after START at which they ended."""
    return [(name, shard, START + dt.timedelta(minutes=minutes)) for name, shard, minutes in rows]


# More rows in one shard than most limits, equal ends within a shard and across shards, a shard for each
# number, the first instant of the hour, and rows before it, at its end and after it.
ROWS = _ended(
    *((f"busy-{at}", 0, 55 if at < 4 else 50) for at in range(8)),
    *((f"other-{shard:02d}", shard, 50 if shard < 7 else 60 - shard * 3) for shard in range(1, END_SHARDS)),
    ("first", 5, 0), ("before", 3, -0.01), ("at-the-end", 0, 60), ("after", 9, 61),
)


@pytest.mark.parametrize("limit", [1, 3, 4, 5, 9, 14, 23, 24, 25, 1000])
def test_the_reader_takes_the_newest_of_the_hour_from_every_shard(limit: int) -> None:
    database = _Database(ROWS)
    source = SpannerGenerationSource.from_database(database)

    got = source.fetch(start=START, end=END, limit=limit)

    hour = sorted((row for row in ROWS if START <= row[2] < END), key=lambda row: (END - row[2], row[0]))
    assert len(hour) == 24
    assert [item.id for item in got] == [name for name, _, _ in hour][:limit]
    [(_, params, types)] = database.sent
    assert params == {"start": START, "end": END, "limit": limit}
    assert types == {"start": source._pt.TIMESTAMP, "end": source._pt.TIMESTAMP, "limit": source._pt.INT64}


def test_each_shard_is_read_by_its_own_seek_and_no_further_than_the_limit() -> None:
    database = _Database(ROWS)
    SpannerGenerationSource.from_database(database).fetch(start=START, end=END, limit=25)

    # One seek of each shard's hour in the index, and one of each payload by its key.
    plan = database.plan()
    seeks = [step for step in plan if "tr_generation_by_end" in step]
    assert len(seeks) == END_SHARDS
    assert all(re.search(r"^SEARCH .*\(end_shard=\? AND terminal_at>\? AND terminal_at<\?\)$", step) for step in seeks), seeks
    [by_key] = [step for step in plan if re.match(r"(SEARCH|SCAN) g\b", step)]
    assert re.search(r"\(generation_id=\?\)$", by_key), by_key
    # Each arm has the limit, and so has what they come to together.
    [(sql, _, _)] = database.sent
    assert len(re.findall(r"\bLIMIT\s+@limit\b", sql, re.I)) == END_SHARDS + 1
    # The join goes from the few names to their rows, one at a time, whatever the optimizer would choose.
    joins = [_hints(hint) for hint in re.findall(r"\bJOIN\s*@\s*\{([^}]*)\}", sql, re.I)]
    assert joins == [{"JOIN_METHOD": "APPLY_JOIN", "FORCE_JOIN_ORDER": "TRUE"}]


@pytest.mark.parametrize("ready", [True, False])
def test_the_check_ships_only_once_its_index_can_be_read(tmp_path: Path, ready: bool) -> None:
    """clickhouse_live_ingestion.sh puts the delivery check on the node, where a timer runs it."""
    scripts = tmp_path / "repo/scripts/deploy"
    scripts.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "scripts/deploy"
    for name in ("clickhouse_live_ingestion.sh", "_clickhouse_bundle.sh", "_clickhouse_publisher.sh"):
        shutil.copy(source / name, scripts / name)
    log = tmp_path / "steps.log"
    # Each migration writes down its name, its arguments and the database that it is given. The bundle
    # is not this test's, so the run ends there with a code of its own.
    for migration in source.glob("migrate_*.sh"):
        ends = 0 if ready or migration.name != "migrate_generation_records.sh" else 3
        (scripts / migration.name).write_text(
            f'#!/bin/sh\necho "{migration.name} $* $GCP_PROJECT_ID/$SPANNER_INSTANCE_ID/$SPANNER_DATABASE_ID" >> "{log}"\nexit {ends}\n')
        (scripts / migration.name).chmod(0o755)
    with (scripts / "_clickhouse_bundle.sh").open("a") as bundle:
        bundle.write(f'\nbuild_clickhouse_bundle() {{ echo "the bundle" >> "{log}"; exit 7; }}\n')
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "gcloud").write_text(FAKE_GCLOUD)
    (fake / "gcloud").chmod(0o755)
    (fake / "instances.json").write_text(json.dumps({
        "tr-clickhouse-1": {"role": "publisher", "status": "RUNNING"},
        "tr-clickhouse-2": {"role": "standby", "status": "RUNNING"},
        "tr-clickhouse-3": {"role": "standby", "status": "RUNNING"},
    }))
    (fake / "gcloud.jsonl").write_text("")

    run = subprocess.run(  # noqa: S603 - the script under test
        [BASH, str(scripts / "clickhouse_live_ingestion.sh")],
        env={"PATH": f"{fake}:{os.environ['PATH']}", "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "FAKE_DIR": str(fake)},
        capture_output=True, text=True, check=False)

    steps = log.read_text().splitlines()
    made = "migrate_generation_records.sh --apply quill-cloud-proxy/trusted-router-nam6/trusted-router"
    assert made in steps, run.stderr
    if ready:
        assert run.returncode == 7 and steps[-1] == "the bundle"
    else:
        assert run.returncode == 3 and steps[-1] == made
    sent = [json.loads(line)["argv"] for line in (fake / "gcloud.jsonl").read_text().splitlines()]
    assert not [argv for argv in sent if argv[:2] == ["compute", "ssh"]]
